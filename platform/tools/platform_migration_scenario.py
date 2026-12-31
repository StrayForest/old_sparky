"""Exercise the current persistence migrations against populated legacy data."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import select, text, update

from python_packages.platform_infra.config import get_settings, validate_platform_settings
from python_packages.platform_infra.db import dispose_engine, engine, session_factory
from python_packages.platform_infra.models import (
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentListReadModel,
    TournamentParticipantSlot,
    TournamentTeam,
    TournamentTeamMember,
    User,
)
from tools.platform_tournament_list_read_model_recovery import (
    INDEX_SPECS,
    _BACKFILL_SQL,
    repair_indexes_async,
    validate_projection_async,
)
from tools.platform_migration_support import (
    MIGRATION_SUBPROCESS_TIMEOUT_SECONDS,
    MigrationCommandError,
    MigrationCommandTimeout,
    assert_single_head_state,
    record_migration_progress,
    run_migration_subprocess,
    select_reversible_range,
    source_head,
    validate_disposable_migration_target,
)
from tools.platform_verification_lock import VerificationLockError, verification_resource_lock


TARGET_REVISION = "20260821_0039"
MID_REVISION = "20260901_0050"
IRREVERSIBLE_REVISION = "20260829_0046"
IRREVERSIBLE_REFUSAL = "intentionally not restorable"


PARTIAL_PROJECTION_DDL = """
CREATE TABLE platform.tournament_list_read_models (
    id VARCHAR(36) NOT NULL,
    slug VARCHAR(140) NOT NULL,
    name VARCHAR(120) NOT NULL,
    description TEXT,
    cover_url VARCHAR(512),
    banner_asset_id VARCHAR(36),
    visibility VARCHAR(20) NOT NULL,
    status VARCHAR(20) NOT NULL,
    format_slug VARCHAR(64) NOT NULL,
    allowed_ranks JSONB NOT NULL,
    max_participants INTEGER,
    registration_starts_at TIMESTAMP WITH TIME ZONE,
    registration_closes_at TIMESTAMP WITH TIME ZONE,
    ready_check_starts_at TIMESTAMP WITH TIME ZONE,
    ready_check_ends_at TIMESTAMP WITH TIME ZONE,
    captain_selection_starts_at TIMESTAMP WITH TIME ZONE,
    starts_at TIMESTAMP WITH TIME ZONE,
    match_format VARCHAR(20) NOT NULL,
    final_format VARCHAR(20) NOT NULL,
    captain_response_deadline_minutes INTEGER,
    teams_count INTEGER,
    automation_ready_check_started_at TIMESTAMP WITH TIME ZONE,
    automation_ready_check_closed_at TIMESTAMP WITH TIME ZONE,
    automation_captain_round_started_at TIMESTAMP WITH TIME ZONE,
    automation_captain_round_finalized_at TIMESTAMP WITH TIME ZONE,
    automation_assignment_generated_at TIMESTAMP WITH TIME ZONE,
    automation_last_error TEXT,
    automation_failure_count INTEGER DEFAULT 0 NOT NULL,
    automation_retry_after TIMESTAMP WITH TIME ZONE,
    organizer_user_id VARCHAR(36) NOT NULL,
    organizer_display_name VARCHAR(40) NOT NULL,
    organizer_avatar_asset_id VARCHAR(36),
    participant_count INTEGER DEFAULT 0 NOT NULL,
    has_locked_deadlock_roster BOOLEAN DEFAULT FALSE NOT NULL,
    bracket_revision INTEGER DEFAULT 0 NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
    CONSTRAINT pk_tournament_list_read_models PRIMARY KEY (id),
    CONSTRAINT uq_tournament_list_read_models_slug UNIQUE (slug),
    CONSTRAINT fk_tournament_list_read_models_id_tournaments
        FOREIGN KEY (id) REFERENCES platform.tournaments(id) ON DELETE CASCADE
)
"""


CRITICAL_SCHEMA_COLUMNS: dict[str, tuple[str, ...]] = {
    "users": ("id", "email", "status"),
    "roles": ("slug",),
    "tournaments": (
        "id", "slug", "status", "organizer_user_id", "ends_on", "commitment_period", "semifinal_format",
    ),
    "tournament_matches": ("scheduled_at", "round_scheduled_at", "schedule_override"),
    "tournament_deadlock_ready_rounds": ("id", "profile_snapshot"),
    "player_tournament_commitments": ("user_id", "commitment_period"),
    "tournament_participants": ("tournament_id", "user_id", "status"),
    "patch_translations": ("patch_id", "source_hash", "status"),
    "external_identities": ("provider", "subject", "user_id"),
    "google_auth_flows": ("state_digest", "browser_grant_digest", "expires_at"),
    "tournament_list_read_models": ("id", "slug", "participant_count", "ends_on"),
}
CRITICAL_SCHEMA_INDEXES = (
    "ix_tournaments_organizer_user_id",
    "ix_tournament_participants_tournament_id",
    "ix_external_identities_user_id",
    "ix_patch_translations_status",
    "ix_google_auth_flows_cleanup",
    "ix_tournament_list_public_created_at_id",
    "ix_player_tournament_commitments_user_id",
    "ex_player_commitments_active_dates",
)


def _run_alembic(
    revision: str | None,
    *,
    expect_success: bool,
    operation: str = "upgrade",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    command_env = os.environ.copy()
    if extra_env:
        command_env.update(extra_env)
    command = [sys.executable, "-m", "alembic", operation]
    if operation == "current":
        command.append("--check-heads")
    elif revision is not None:
        command.append(revision)
    progress_prefix = f"alembic-{operation}"
    record_migration_progress(f"{progress_prefix}-started")
    try:
        result = run_migration_subprocess(
            command,
            label=f"alembic {operation}{f' {revision}' if revision else ''}".strip(),
            timeout_seconds=MIGRATION_SUBPROCESS_TIMEOUT_SECONDS,
            env=command_env,
        )
    except MigrationCommandTimeout:
        record_migration_progress(f"{progress_prefix}-timeout")
        raise
    except MigrationCommandError:
        record_migration_progress(f"{progress_prefix}-error")
        raise
    record_migration_progress(
        f"{progress_prefix}-finished", returncode=result.returncode
    )
    if (result.returncode == 0) != expect_success:
        raise MigrationCommandError(
            label=f"alembic {operation} {revision!r}",
            command=command,
            returncode=result.returncode,
            output=result.stdout,
        )
    if expect_success and operation == "upgrade" and revision == source_head():
        _run_alembic(None, expect_success=True, operation="current", extra_env=extra_env)
    return result


def _run_recovery(*, expect_success: bool, extra_env: dict[str, str] | None = None) -> str:
    command_env = os.environ.copy()
    if extra_env:
        command_env.update(extra_env)
    command = [
        sys.executable,
        "tools/platform_tournament_list_read_model_recovery.py",
        "--recover-partial",
    ]
    result = run_migration_subprocess(
        command,
        label="tournament catalog recovery",
        timeout_seconds=MIGRATION_SUBPROCESS_TIMEOUT_SECONDS,
        env=command_env,
    )
    if (result.returncode == 0) != expect_success:
        raise MigrationCommandError(
            label="tournament catalog recovery",
            command=command,
            returncode=result.returncode,
            output=result.stdout,
        )
    return result.stdout


async def _seed_legacy_rows() -> tuple[str, int, int]:
    prefix = f"migration-scenario-{uuid4().hex[:12]}"
    user_id = str(uuid4())
    tournament_id = str(uuid4())
    async with session_factory()() as db_session:
        # This fixture is seeded at TARGET_REVISION, which intentionally
        # predates current ORM columns. Keep the INSERTs on the historical
        # schema instead of using the current User mapper, which includes the
        # participation-ban columns added after this revision.
        await db_session.execute(
            text(
                "INSERT INTO platform.users (id, email, display_name, status) "
                "VALUES (:id, :email, :display_name, :status)"
            ),
            {
                "id": user_id,
                "email": f"{prefix}@example.test",
                "display_name": prefix,
                "status": "active",
            },
        )
        await db_session.execute(
            text(
                "INSERT INTO platform.tournaments "
                "(id, slug, name, description, visibility, status, format_slug, "
                "organizer_user_id, max_participants) "
                "VALUES (:id, :slug, :name, :description, :visibility, :status, "
                ":format_slug, :organizer_user_id, :max_participants)"
            ),
            {
                "id": tournament_id,
                "slug": prefix,
                "name": f"Migration scenario {prefix}",
                "description": "Disposable populated migration fixture.",
                "visibility": "private",
                "status": "registration_closed",
                "format_slug": "solo",
                "organizer_user_id": user_id,
                "max_participants": 16,
            },
        )
        # 0039 does not have the 0059 profile_snapshot column.
        ready_round_ids = await db_session.scalars(
            text(
                "INSERT INTO platform.tournament_deadlock_ready_rounds "
                "(tournament_id, status, eligible_user_ids, initiated_by_user_id) "
                "SELECT :tournament_id, 'active', '[]'::json, :user_id "
                "FROM generate_series(1, 2) RETURNING id"
            ),
            {"tournament_id": tournament_id, "user_id": user_id},
        )
        first_id, second_id = sorted(ready_round_ids)
        captain_round = TournamentDeadlockCaptainRound(
            tournament_id=tournament_id,
            source_ready_round_id=first_id,
            teams_count=1,
            status="finalized",
            initiated_by_user_id=user_id,
            finalized_at=datetime.now(UTC),
        )
        db_session.add(captain_round)
        await db_session.flush()
        now = datetime.now(UTC)
        db_session.add(
            TournamentDeadlockAssignmentRun(
                id=str(uuid4()),
                tournament_id=tournament_id,
                source_captain_round_id=captain_round.id,
                source_ready_round_id=first_id,
                created_by_user_id=user_id,
                status="locked",
                published_at=now,
                published_by_user_id=user_id,
                locked_at=now,
                locked_by_user_id=user_id,
                summary_text="Migration backfill fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": "1",
                            "team_name": "Backfilled Team",
                            "starter_strength": 1000.0,
                            "starter_average_strength": 1000.0,
                            "captain": {"user_id": user_id, "strength": 1000.0},
                            "starter_slots": [],
                            "reserve_slot": None,
                        }
                    ]
                },
                candidate_pool_user_ids=[user_id],
                leftover_user_ids=[],
            )
        )
        await db_session.commit()
        return tournament_id, int(first_id), int(second_id)


async def _repair_duplicate(tournament_id: str, round_id: int) -> None:
    async with session_factory()() as db_session:
        await db_session.execute(
            update(TournamentDeadlockReadyRound)
            .where(
                TournamentDeadlockReadyRound.tournament_id == tournament_id,
                TournamentDeadlockReadyRound.id == round_id,
            )
            .values(status="closed")
        )
        await db_session.commit()


async def _reset_disposable_schema() -> None:
    """Reset only the explicitly guarded platformdb_test schema.

    The migration history contains an intentionally irreversible revision, so
    a downgrade-to-base cannot be the scenario reset mechanism.  Recreating
    the schema keeps the test deterministic without weakening that migration's
    production rollback contract.
    """

    record_migration_progress("schema-reset-started")
    settings = get_settings()
    validate_platform_settings(settings)
    validate_disposable_migration_target(
        settings.platform_database_url,
        environment=settings.platform_environment,
        schema=settings.platform_db_schema,
    )
    async with session_factory()() as db_session:
        await db_session.execute(text("DROP SCHEMA IF EXISTS platform CASCADE"))
        await db_session.execute(text("CREATE SCHEMA platform"))
        await db_session.execute(text("DROP TABLE IF EXISTS public.alembic_version"))
        await db_session.commit()
    await dispose_engine()
    record_migration_progress("schema-reset-completed")


async def _assert_source_and_database_head(expected_revision: str | None = None) -> None:
    """Require one current/version row, matching source or a test target."""

    async with engine().connect() as db_connection:
        expected = None if expected_revision is None else (expected_revision,)
        await db_connection.run_sync(
            lambda connection: assert_single_head_state(
                connection,
                expected_database=expected,
            )
        )


async def _assert_critical_schema_invariants() -> None:
    """Check the compact schema contract through PostgreSQL catalogs."""

    async with engine().connect() as db_connection:
        table_rows = await db_connection.scalars(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'platform' AND table_type = 'BASE TABLE'"
            )
        )
        present_tables = {str(value) for value in table_rows}
        missing_tables = sorted(set(CRITICAL_SCHEMA_COLUMNS) - present_tables)
        if missing_tables:
            raise RuntimeError(
                "critical migration tables are missing: " + ", ".join(missing_tables)
            )

        for table_name, columns in CRITICAL_SCHEMA_COLUMNS.items():
            placeholders = ", ".join(
                f":column_{index}" for index in range(len(columns))
            )
            parameters = {f"column_{index}": column for index, column in enumerate(columns)}
            rows = await db_connection.scalars(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'platform' AND table_name = :table_name "
                    f"AND column_name IN ({placeholders})"
                ),
                {"table_name": table_name, **parameters},
            )
            present_columns = {str(value) for value in rows}
            missing_columns = sorted(set(columns) - present_columns)
            if missing_columns:
                raise RuntimeError(
                    f"critical migration columns missing from {table_name}: "
                    + ", ".join(missing_columns)
                )

        index_placeholders = ", ".join(
            f":index_{index}" for index in range(len(CRITICAL_SCHEMA_INDEXES))
        )
        index_parameters = {
            f"index_{index}": index_name
            for index, index_name in enumerate(CRITICAL_SCHEMA_INDEXES)
        }
        index_rows = (
            await db_connection.execute(
                text(
                    "SELECT c.relname, i.indisvalid, i.indisready, i.indislive "
                    "FROM pg_catalog.pg_class AS c "
                    "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                    "JOIN pg_catalog.pg_index AS i ON i.indexrelid = c.oid "
                    "WHERE n.nspname = 'platform' AND c.relkind = 'i' "
                    f"AND c.relname IN ({index_placeholders})"
                ),
                index_parameters,
            )
        ).mappings()
        indexes = {str(row["relname"]): row for row in index_rows}
        missing_indexes = sorted(set(CRITICAL_SCHEMA_INDEXES) - set(indexes))
        if missing_indexes:
            raise RuntimeError(
                "critical migration indexes are missing: " + ", ".join(missing_indexes)
            )
        invalid_indexes = sorted(
            index_name
            for index_name, row in indexes.items()
            if row["indisvalid"] is not True
            or row["indisready"] is not True
            or row["indislive"] is not True
        )
        if invalid_indexes:
            raise RuntimeError(
                "critical migration indexes are not valid/ready/live: "
                + ", ".join(invalid_indexes)
            )


async def _create_partial_projection() -> None:
    """Recreate the exact committed 0051 table/data state for retry tests."""

    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        await db_connection.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    async with engine().connect() as db_connection:
        async with db_connection.begin():
            await db_connection.execute(text(PARTIAL_PROJECTION_DDL))
            await db_connection.execute(_BACKFILL_SQL)


async def _create_prior_projection_indexes(index_count: int) -> None:
    """Seed indexes before a selected concurrent build failure point."""

    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        for index_spec in INDEX_SPECS[:index_count]:
            await db_connection.execute(
                text(
                    index_spec.create_sql.replace(
                        "CREATE INDEX CONCURRENTLY",
                        "CREATE INDEX",
                        1,
                    )
                )
            )


async def _install_index_failure_trigger(index_name: str) -> tuple[str, str]:
    """Install a disposable PostgreSQL event trigger for one index build."""

    trigger_name = f"migration_fail_{uuid4().hex}"
    function_name = f"migration_fail_{uuid4().hex}"
    function_sql = f"""
CREATE FUNCTION platform."{function_name}"() RETURNS event_trigger
LANGUAGE plpgsql AS $$
DECLARE command record;
BEGIN
    FOR command IN SELECT * FROM pg_event_trigger_ddl_commands() LOOP
        IF command.command_tag = 'CREATE INDEX'
           AND command.object_identity = 'platform.{index_name}' THEN
            RAISE EXCEPTION 'Injected concurrent index failure for {index_name}';
        END IF;
    END LOOP;
END;
$$
"""
    async with engine().connect() as db_connection:
        async with db_connection.begin():
            is_superuser = await db_connection.scalar(
                text(
                    "SELECT rolsuper FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
            if not is_superuser:
                raise RuntimeError(
                    "Migration failure-injection requires the disposable PostgreSQL "
                    "role to be superuser; use a temporary test cluster or admin URL."
                )
            await db_connection.execute(text(function_sql))
            await db_connection.execute(
                text(
                    f'CREATE EVENT TRIGGER "{trigger_name}" '
                    "ON ddl_command_end "
                    f'EXECUTE FUNCTION platform."{function_name}"()'
                )
            )
    return trigger_name, function_name


async def _database_role_is_superuser() -> bool:
    async with engine().connect() as db_connection:
        return bool(
            await db_connection.scalar(
                text(
                    "SELECT rolsuper FROM pg_roles "
                    "WHERE rolname = current_user"
                )
            )
        )


async def _remove_index_failure_trigger(trigger_name: str, function_name: str) -> None:
    async with engine().connect() as db_connection:
        async with db_connection.begin():
            await db_connection.execute(
                text(f'DROP EVENT TRIGGER IF EXISTS "{trigger_name}"')
            )
            await db_connection.execute(
                text(f'DROP FUNCTION IF EXISTS platform."{function_name}"()')
            )


async def _reset_partial_projection() -> None:
    async with engine().connect() as db_connection:
        async with db_connection.begin():
            await db_connection.execute(
                text("DROP TABLE platform.tournament_list_read_models CASCADE")
            )
            await db_connection.execute(
                text(
                    "UPDATE public.alembic_version "
                    "SET version_num = :revision"
                ),
                {"revision": MID_REVISION},
            )


async def _create_wrong_preexisting_index(index_name: str) -> None:
    """Occupy an expected index name with a valid index on the wrong table."""

    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        await db_connection.execute(
            text(
                f'CREATE INDEX "{index_name}" '
                "ON platform.tournaments (id)"
            )
        )


async def _drop_wrong_preexisting_index(index_name: str) -> None:
    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        await db_connection.execute(
            text(f'DROP INDEX CONCURRENTLY platform."{index_name}"')
        )


async def _create_wrong_definition_index(index_name: str) -> None:
    """Create a valid index with the expected name but incompatible keys."""

    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        await db_connection.execute(
            text(
                f'CREATE INDEX "{index_name}" '
                "ON platform.tournament_list_read_models (id)"
            )
        )


async def _assert_preexisting_index_untouched(
    index_name: str,
    *,
    expected_rows: int | None,
    expected_table_name: str = "tournaments",
) -> None:
    async with engine().connect() as db_connection:
        version = await db_connection.scalar(
            text("SELECT version_num FROM public.alembic_version")
        )
        projection_exists = await db_connection.scalar(
            text("SELECT to_regclass('platform.tournament_list_read_models') IS NOT NULL")
        )
        row_count = None
        if projection_exists:
            row_count = await db_connection.scalar(
                text("SELECT count(*) FROM platform.tournament_list_read_models")
            )
        wrong_owner = (
            await db_connection.execute(
                text(
                    "SELECT i.indisvalid, n_table.nspname AS table_schema, "
                    "table_class.relname AS table_name "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "JOIN pg_index i ON i.indexrelid = c.oid "
                    "JOIN pg_class table_class ON table_class.oid = i.indrelid "
                    "JOIN pg_namespace n_table "
                    "ON n_table.oid = table_class.relnamespace "
                    "WHERE n.nspname = 'platform' AND c.relname = :index_name"
                ),
                {"index_name": index_name},
            )
        ).mappings().first()
    if version != MID_REVISION:
        raise RuntimeError("wrong preexisting index changed the partial migration state")
    if expected_rows is None and projection_exists:
        raise RuntimeError("wrong preexisting index changed the fresh migration state")
    if expected_rows is not None and (
        not projection_exists or int(row_count or 0) != expected_rows
    ):
        raise RuntimeError("wrong preexisting index changed the partial migration state")
    if (
        wrong_owner is None
        or not wrong_owner["indisvalid"]
        or wrong_owner["table_schema"] != "platform"
        or wrong_owner["table_name"] != expected_table_name
    ):
        raise RuntimeError("wrong preexisting index was not preserved for operator repair")


async def _assert_partial_index_failure(index_name: str, expected_rows: int) -> None:
    async with engine().connect() as db_connection:
        version = await db_connection.scalar(
            text("SELECT version_num FROM public.alembic_version")
        )
        row_count = await db_connection.scalar(
            text("SELECT count(*) FROM platform.tournament_list_read_models")
        )
        index_row = (
            await db_connection.execute(
                text(
                    "SELECT c.relkind, i.indisvalid, i.indisready, i.indislive "
                    "FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "LEFT JOIN pg_index i ON i.indexrelid = c.oid "
                    "WHERE n.nspname = 'platform' AND c.relname = :index_name"
                ),
                {"index_name": index_name},
            )
        ).mappings().first()
    if version != MID_REVISION:
        raise RuntimeError(f"failed migration stamped revision {version!r}")
    if int(row_count or 0) != expected_rows:
        raise RuntimeError("failed migration did not retain the projection backfill")
    if (
        index_row is None
        or (
            index_row["relkind"] not in {"i", b"i"}
            or index_row["indisvalid"] is not False
        )
    ):
        # A lock-timeout injection can fail before PostgreSQL allocates the
        # index relation; an event-trigger injection leaves an invalid one.
        if index_row is not None:
            raise RuntimeError(
                f"failed migration left an unexpected {index_name} index state"
            )


async def _fail_index_under_table_lock() -> None:
    """Force a real CREATE INDEX CONCURRENTLY lock-timeout without superuser."""

    async with engine().connect() as db_connection:
        table_oid = await validate_projection_async(db_connection)
    async with engine().connect() as lock_connection:
        lock_transaction = await lock_connection.begin()
        await lock_connection.execute(
            text(
                "LOCK TABLE platform.tournament_list_read_models "
                "IN ACCESS EXCLUSIVE MODE"
            )
        )
        try:
            async with engine().connect() as index_connection:
                index_connection = await index_connection.execution_options(
                    isolation_level="AUTOCOMMIT"
                )
                await index_connection.execute(text("SET lock_timeout = '100ms'"))
                try:
                    await repair_indexes_async(index_connection, table_oid)
                except Exception as exc:
                    if "lock timeout" not in str(exc).lower():
                        raise
                else:
                    raise RuntimeError("lock-timeout failure injection unexpectedly succeeded")
        finally:
            await lock_transaction.rollback()


async def _assert_projection_indexes_and_rows(expected_rows: int) -> None:
    async with engine().connect() as db_connection:
        table_oid = await validate_projection_async(db_connection)
        row_count = await db_connection.scalar(
            text("SELECT count(*) FROM platform.tournament_list_read_models")
        )
        if int(row_count or 0) != expected_rows:
            raise RuntimeError("projection backfill row count is not idempotent")
    async with engine().connect() as db_connection:
        db_connection = await db_connection.execution_options(
            isolation_level="AUTOCOMMIT"
        )
        # ``repair_indexes_async`` validates every catalog definition before
        # deciding that an already-valid index is a no-op.  Calling it here
        # therefore checks validity, key order, options, opclasses and the
        # partial predicate without hiding a missing index behind IF NOT EXISTS.
        await repair_indexes_async(db_connection, table_oid)


async def _run_retry_failure_injection_scenarios(expected_rows: int) -> None:
    """Fail each concurrent index build in PostgreSQL, then retry it."""

    is_superuser = await _database_role_is_superuser()
    for index_number, index_spec in enumerate(INDEX_SPECS):
        if index_number or not is_superuser:
            await _create_partial_projection()
            await _create_prior_projection_indexes(index_number)
        if is_superuser:
            trigger_name, function_name = await _install_index_failure_trigger(
                index_spec.name
            )
            try:
                if index_number == 0:
                    failed = _run_alembic(
                        "20260901_0051",
                        expect_success=False,
                    ).stdout
                else:
                    failed = _run_recovery(expect_success=False)
                if index_spec.name not in failed:
                    raise RuntimeError(
                        f"failure injection did not identify {index_spec.name}"
                    )
            finally:
                await _remove_index_failure_trigger(trigger_name, function_name)
        else:
            await _fail_index_under_table_lock()
        await _assert_partial_index_failure(index_spec.name, expected_rows)
        _run_recovery(expect_success=True)
        await _assert_projection_indexes_and_rows(expected_rows)
        if index_number != len(INDEX_SPECS) - 1:
            await _reset_partial_projection()


async def _run_wrong_preexisting_object_scenario(expected_rows: int) -> None:
    """Reject an expected index name that belongs to another table."""

    await _reset_partial_projection()
    index_name = INDEX_SPECS[0].name
    await _create_wrong_preexisting_index(index_name)
    try:
        failed = _run_recovery(expect_success=False)
        if "different table" not in failed.lower():
            raise RuntimeError(
                "recovery did not reject the valid index with the wrong owner table"
            )
        await _assert_preexisting_index_untouched(
            index_name,
            expected_rows=None,
        )
    finally:
        await _drop_wrong_preexisting_index(index_name)

    await _create_partial_projection()
    await _create_wrong_preexisting_index(index_name)
    try:
        failed = _run_recovery(expect_success=False)
        if "different table" not in failed.lower():
            raise RuntimeError(
                "recovery did not reject the valid index with the wrong owner table"
            )
        await _assert_preexisting_index_untouched(
            index_name,
            expected_rows=expected_rows,
        )
    finally:
        await _drop_wrong_preexisting_index(index_name)
    _run_recovery(expect_success=True)
    await _assert_projection_indexes_and_rows(expected_rows)

    await _reset_partial_projection()
    await _create_partial_projection()
    await _create_wrong_definition_index(index_name)
    try:
        failed = _run_recovery(expect_success=False)
        if "incompatible definition" not in failed.lower():
            raise RuntimeError(
                "recovery did not reject the valid index with the wrong definition"
            )
        await _assert_preexisting_index_untouched(
            index_name,
            expected_rows=expected_rows,
            expected_table_name="tournament_list_read_models",
        )
    finally:
        await _drop_wrong_preexisting_index(index_name)
    _run_recovery(expect_success=True)
    await _assert_projection_indexes_and_rows(expected_rows)


async def _assert_repaired_state(tournament_id: str) -> None:
    async with session_factory()() as db_session:
        tournament = await db_session.scalar(
            select(Tournament).where(Tournament.id == tournament_id)
        )
        if tournament is None or tournament.visibility != "invite_only":
            raise RuntimeError("legacy private visibility was not normalized")
        active_rounds = list(
            await db_session.scalars(
                select(TournamentDeadlockReadyRound).where(
                    TournamentDeadlockReadyRound.tournament_id == tournament_id,
                    TournamentDeadlockReadyRound.status == "active",
                )
            )
        )
        if len(active_rounds) != 1:
            raise RuntimeError(f"expected one active ready round, found {len(active_rounds)}")
        slot_count = len(
            list(
                await db_session.scalars(
                    select(TournamentParticipantSlot).where(
                        TournamentParticipantSlot.tournament_id == tournament_id
                    )
                )
            )
        )
        if slot_count != 16:
            raise RuntimeError(f"expected 16 participant capacity slots, found {slot_count}")
        team_rows = list(
            await db_session.scalars(
                select(TournamentTeam).where(TournamentTeam.tournament_id == tournament_id)
            )
        )
        member_rows = list(
            await db_session.scalars(
                select(TournamentTeamMember).where(
                    TournamentTeamMember.tournament_id == tournament_id
                )
            )
        )
        if len(team_rows) != 1 or team_rows[0].team_key != "1" or team_rows[0].name != "Backfilled Team":
            raise RuntimeError("published/locked assignment teams were not backfilled")
        if len(member_rows) != 1 or member_rows[0].roster_role != "captain":
            raise RuntimeError("published/locked assignment members were not backfilled")
        projection = await db_session.scalar(
            select(TournamentListReadModel).where(
                TournamentListReadModel.id == tournament_id
            )
        )
        organizer_name = await db_session.scalar(
            select(User.display_name).where(User.id == tournament.organizer_user_id)
        )
        if (
            projection is None
            or projection.slug != tournament.slug
            or projection.organizer_display_name != organizer_name
            or not projection.has_locked_deadlock_roster
        ):
            raise RuntimeError("tournament catalog read-model was not backfilled")


async def _assert_roster_generation_writes(revision: str) -> None:
    """Compare the same 64-team roster on both sides of the reversible edge."""

    row_triggers = revision == "20261220_0057"
    # Use only shared columns and roll back all fixture DML before Alembic
    # takes its next DDL lock. The transaction-local counters update immediately.
    async with engine().connect() as db:
        for statement in (
            """
            INSERT INTO platform.users (id, email, display_name)
            SELECT 'player-' || n, 'player-' || n || '@example.test', 'Player ' || n
            FROM generate_series(0, 448) AS n
            """,
            """
            INSERT INTO platform.tournaments
                (id, slug, name, status, format_slug, organizer_user_id)
            SELECT id, id, id, 'registration_closed', 'solo', 'player-448'
            FROM (VALUES ('roster-a'), ('roster-b')) AS fixtures(id)
            """,
            """
            INSERT INTO platform.tournament_deadlock_ready_rounds (tournament_id, status)
            VALUES ('roster-a', 'closed'), ('roster-b', 'closed')
            """,
            """
            INSERT INTO platform.tournament_deadlock_captain_rounds
                (tournament_id, source_ready_round_id, teams_count, status)
            SELECT tournament_id, id, 64, 'finalized'
            FROM platform.tournament_deadlock_ready_rounds
            WHERE tournament_id IN ('roster-a', 'roster-b')
            """,
            """
            INSERT INTO platform.tournament_deadlock_assignment_runs
                (id, tournament_id, source_ready_round_id, source_captain_round_id,
                 status, summary_text)
            SELECT tournament_id, tournament_id, source_ready_round_id, id,
                   'published', 'Roster generation fixture'
            FROM platform.tournament_deadlock_captain_rounds
            WHERE tournament_id IN ('roster-a', 'roster-b')
            """,
            """
            INSERT INTO platform.tournament_teams
                (id, tournament_id, source_assignment_run_id, team_key, name)
            SELECT id || '-' || n, tournament_id, id, n::text, 'Team ' || n
            FROM platform.tournament_deadlock_assignment_runs CROSS JOIN generate_series(0, 63) AS n
            WHERE tournament_id IN ('roster-a', 'roster-b')
            """,
            # A caller's temporary table cannot supply the transition rows.
            "CREATE TEMP TABLE changed_roster_members (tournament_id text)",
            "INSERT INTO changed_roster_members VALUES ('roster-b')",
        ):
            await db.execute(text(statement))

        snapshot = text(
            """
            SELECT (SELECT profile_access_generation FROM platform.tournaments WHERE id = 'roster-a'),
                   (SELECT profile_access_generation FROM platform.tournaments WHERE id = 'roster-b'),
                   n_tup_upd
            FROM pg_catalog.pg_stat_xact_user_tables
            WHERE relid = 'platform.tournaments'::regclass
            """
        )

        async def check(statement: str, a: int, b: int, writes: int) -> None:
            before = (await db.execute(snapshot)).one()
            await db.execute(text(statement))
            after = (await db.execute(snapshot)).one()
            actual = tuple(end - start for start, end in zip(before, after, strict=True))
            if actual != (a, b, writes):
                raise RuntimeError(
                    f"{revision} {statement.strip().splitlines()[0]} generation deltas and "
                    f"parent writes {actual}, expected {(a, b, writes)}"
                )

        insert_members = """
            INSERT INTO platform.tournament_team_members
                (id, tournament_id, team_id, user_id, slot_number, roster_role)
            SELECT 'member-' || n, 'roster-a', 'roster-a-' || (n / 7), 'player-' || n,
                   n % 7, CASE n % 7 WHEN 0 THEN 'captain' WHEN 6 THEN 'substitute' ELSE 'starter' END
            FROM generate_series(0, 447) AS n
        """
        delete_members = "DELETE FROM platform.tournament_team_members WHERE tournament_id = 'roster-a'"
        batch_writes = 448 if row_triggers else 1
        await check(insert_members, 448, 0, batch_writes)
        await check(insert_members + " ON CONFLICT DO NOTHING", 0, 0, 0)
        await check(delete_members, 448, 0, batch_writes)
        await check(delete_members, 0, 0, 0)
        await check(
            """
            INSERT INTO platform.tournament_team_members
                (id, tournament_id, team_id, user_id, slot_number, roster_role)
            VALUES ('b1', 'roster-b', 'roster-b-0', 'player-1', 1, 'starter'),
                   ('a1', 'roster-a', 'roster-a-0', 'player-1', 1, 'starter'),
                   ('b2', 'roster-b', 'roster-b-0', 'player-2', 2, 'starter'),
                   ('a3', 'roster-a', 'roster-a-0', 'player-3', 3, 'starter')
            """,
            2, 2, 4 if row_triggers else 2,
        )
        await check("UPDATE platform.tournament_team_members SET user_id = user_id", 0, 0, 0)
        await check(
            "UPDATE platform.tournament_team_members SET user_id = 'player-4' WHERE id = 'b2'",
            0, 1, 1,
        )
        await check(
            "UPDATE platform.tournament_team_members "
            "SET tournament_id = 'roster-b', team_id = 'roster-b-0' WHERE id = 'a3'",
            1, 1, 2,
        )
        await check("DELETE FROM platform.users WHERE id = 'player-1'", 1, 1, 2)
        await check(
            "DELETE FROM platform.tournament_teams WHERE id = 'roster-b-0'",
            0, 2, 2 if row_triggers else 1,
        )
        await check(
            "UPDATE platform.tournaments SET profile_access_generation = "
            "CASE id WHEN 'roster-a' THEN -1 ELSE 9223372036854775807 END "
            "WHERE id IN ('roster-a', 'roster-b')",
            1, 1, 2,
        )
        await check(
            "UPDATE platform.tournaments SET profile_access_generation = NULL WHERE id = 'roster-a'",
            1, 0, 1,
        )
        if not row_triggers:
            # Even the function owner cannot reuse the privileged trigger on
            # a different relation with the expected name and transition alias.
            await db.execute(text("CREATE TEMP TABLE roster_probe (tournament_id text)"))
            await db.execute(text(
                """
                CREATE TRIGGER trg_roster_generation_insert
                AFTER INSERT ON pg_temp.roster_probe
                REFERENCING NEW TABLE AS changed_roster_members
                FOR EACH STATEMENT
                EXECUTE FUNCTION platform.bump_roster_profile_generation()
                """
            ))
            await db.execute(text(
                """
                DO $probe$
                BEGIN
                  BEGIN
                    INSERT INTO pg_temp.roster_probe VALUES ('roster-a');
                  EXCEPTION WHEN raise_exception THEN
                    IF SQLERRM <> 'Unexpected roster generation trigger binding' THEN
                      RAISE;
                    END IF;
                    RETURN;
                  END;
                  RAISE EXCEPTION 'Roster generation accepted a foreign relation';
                END;
                $probe$
                """
            ))
        print(f"{revision} 448-member roster verified {batch_writes} parent writes per INSERT/DELETE")


async def _seed_legacy_commitments() -> None:
    """Keep 0058-style rows across upgrade, safe downgrade and retry."""
    async with engine().begin() as db:
        for statement in (
            """
            INSERT INTO platform.users (id, display_name)
            VALUES ('dates-user', 'Calendar'), ('dates-other', 'Unscheduled')
            """,
            """
            INSERT INTO platform.tournaments
                (id, slug, name, status, format_slug, organizer_user_id, starts_at)
            SELECT id, id, id, 'registration_closed', 'solo', 'dates-user', starts_at
            FROM (VALUES
              ('dates-a', timestamptz '2034-01-02 21:00:00+00'),
              ('dates-b', timestamptz '2034-01-03 21:00:00+00'),
              ('dates-c', NULL)
            ) AS fixtures(id, starts_at)
            """,
            """
            INSERT INTO platform.tournament_matches
                (id, tournament_id, round_number, sequence_number, home_label, away_label, scheduled_at)
            VALUES ('legacy-time', 'dates-a', 1, 1, 'Team A', 'Team B', timestamptz '2034-01-03 15:00:00+00')
            """,
            """
            INSERT INTO platform.tournament_deadlock_ready_rounds (tournament_id, status)
            VALUES ('dates-a', 'closed'), ('dates-b', 'closed'), ('dates-c', 'closed')
            """,
            """
            INSERT INTO platform.tournament_deadlock_captain_rounds
                (tournament_id, source_ready_round_id, teams_count, status)
            SELECT tournament_id, id, 2, 'finalized'
            FROM platform.tournament_deadlock_ready_rounds WHERE tournament_id LIKE 'dates-%'
            """,
            """
            INSERT INTO platform.tournament_deadlock_assignment_runs
                (id, tournament_id, source_ready_round_id, source_captain_round_id, status, summary_text)
            SELECT tournament_id, tournament_id, source_ready_round_id, id, 'locked', 'Calendar'
            FROM platform.tournament_deadlock_captain_rounds WHERE tournament_id LIKE 'dates-%'
            """,
            """
            INSERT INTO platform.player_tournament_commitments
                (id, user_id, tournament_id, assignment_run_id, team_id, team_name, released_at, release_reason)
            VALUES ('first', 'dates-user', 'dates-a', 'dates-a', 'A', 'A', NULL, NULL),
                   ('past', 'dates-user', 'dates-b', 'dates-b', 'B', 'B', now(), 'eliminated'),
                   ('unscheduled', 'dates-other', 'dates-c', 'dates-c', 'C', 'C', NULL, NULL)
            """,
        ):
            await db.execute(text(statement))


async def _assert_legacy_commitments() -> None:
    async with engine().connect() as db:
        matched = await db.scalar(text(
            """
            SELECT count(*) FROM platform.player_tournament_commitments AS c
            JOIN platform.tournament_deadlock_ready_rounds AS r USING (tournament_id)
            WHERE r.profile_snapshot IS NULL AND (
              (c.id = 'first' AND c.commitment_period = daterange('2034-01-03', '2034-01-04'))
              OR (c.id = 'past' AND c.commitment_period IS NULL)
              OR (c.id = 'unscheduled' AND c.commitment_period = daterange(NULL, NULL))
            )
            """
        ))
        if matched != 3:
            raise RuntimeError("Legacy Moscow dates, unbounded, released or snapshot state changed")
        legacy_schedule = await db.scalar(text(
            """
            SELECT t.semifinal_format IS NULL AND m.round_scheduled_at IS NULL
                   AND NOT m.schedule_override AND m.scheduled_at = timestamptz '2034-01-03 15:00:00+00'
            FROM platform.tournament_matches AS m
            JOIN platform.tournaments AS t ON t.id = m.tournament_id
            WHERE m.id = 'legacy-time'
            """
        ))
        if legacy_schedule is not True:
            raise RuntimeError("Legacy bracket schedule or format inheritance changed")


async def _assert_calendar_downgrade_refusal(base_revision: str, head_revision: str) -> None:
    # The previous application's INSERT omits the generated period.
    async with engine().begin() as db:
        await db.execute(text(
            """
            INSERT INTO platform.player_tournament_commitments
                (id, user_id, tournament_id, assignment_run_id, team_id, team_name)
            VALUES ('second', 'dates-user', 'dates-b', 'dates-b', 'B', 'B')
            """
        ))
    result = _run_alembic(base_revision, operation="downgrade", expect_success=False)
    if "Cannot downgrade populated tournament dates or ready snapshots" not in result.stdout:
        raise RuntimeError("Expected the downgrade to refuse two active disjoint rosters")
    await _assert_source_and_database_head(head_revision)
    async with engine().begin() as db:
        released = await db.scalar(text(
            """
            UPDATE platform.player_tournament_commitments
               SET released_at = now(), release_reason = 'eliminated'
             WHERE id = 'second' AND commitment_period = daterange('2034-01-04', '2034-01-05')
             RETURNING commitment_period IS NULL
            """
        ))
        if released is not True:
            raise RuntimeError("Legacy activation or release did not derive the expected period")


async def _assert_bracket_downgrade_refusal(base_revision: str, head_revision: str) -> None:
    # Clearing a round time must not erase a match's explicit opt-out from inheritance.
    async with engine().begin() as db:
        await db.execute(text(
            """
            INSERT INTO platform.tournament_matches
                (id, tournament_id, round_number, sequence_number, home_label, away_label,
                 scheduled_at, round_scheduled_at, schedule_override)
            VALUES ('cleared-time', 'dates-a', 1, 2, 'Team C', 'Team D', NULL, NULL, true)
            """
        ))
    result = _run_alembic(base_revision, operation="downgrade", expect_success=False)
    if "Independent bracket formats or round schedules are in use" not in result.stdout:
        raise RuntimeError("Expected the downgrade to refuse a cleared match time override")
    await _assert_source_and_database_head(head_revision)
    async with engine().begin() as db:
        preserved = await db.scalar(text(
            """
            DELETE FROM platform.tournament_matches WHERE id = 'cleared-time'
            RETURNING schedule_override AND scheduled_at IS NULL AND round_scheduled_at IS NULL
            """
        ))
        if preserved is not True:
            raise RuntimeError("Downgrade refusal lost the cleared match time override")


async def _run_reversible_range_scenario() -> tuple[str, str]:
    """Exercise one real disposable upgrade/downgrade edge selected safely."""

    base_revision, head_revision = select_reversible_range()
    await _reset_disposable_schema()
    if base_revision == "20261223_0058":
        _run_alembic("20261220_0057", expect_success=True)
        await _assert_roster_generation_writes("20261220_0057")
    _run_alembic(base_revision, expect_success=True)
    await _assert_source_and_database_head(base_revision)
    await _seed_legacy_commitments()
    _run_alembic(head_revision, expect_success=True)
    await _assert_source_and_database_head(head_revision)
    await _assert_critical_schema_invariants()
    await _assert_legacy_commitments()
    if head_revision == "20261231_0062":
        await _assert_bracket_downgrade_refusal(base_revision, head_revision)
    if base_revision == "20261223_0058":
        await _assert_calendar_downgrade_refusal(base_revision, head_revision)

    # The source inspection above excludes explicit refusal/no-op revisions;
    # PostgreSQL remains the authority for the actual reversible edge.
    _run_alembic(base_revision, operation="downgrade", expect_success=True)
    await _assert_source_and_database_head(base_revision)
    await _assert_roster_generation_writes(base_revision)
    _run_alembic(head_revision, expect_success=True)
    await _assert_source_and_database_head(head_revision)
    await _assert_critical_schema_invariants()
    await _assert_legacy_commitments()
    await _assert_roster_generation_writes(head_revision)
    return base_revision, head_revision


async def _run_irreversible_refusal_scenario() -> None:
    """Prove that revision 0046 refuses downgrade and keeps its head."""

    await _reset_disposable_schema()
    _run_alembic(IRREVERSIBLE_REVISION, expect_success=True)
    await _assert_source_and_database_head(IRREVERSIBLE_REVISION)
    refused = _run_alembic(
        "20260829_0045",
        operation="downgrade",
        expect_success=False,
    )
    if IRREVERSIBLE_REFUSAL not in refused.stdout:
        raise RuntimeError(
            "revision 0046 downgrade did not return its explicit refusal"
        )
    await _assert_source_and_database_head(IRREVERSIBLE_REVISION)


async def _migration_body() -> None:
    settings = get_settings()
    validate_platform_settings(settings)
    validate_disposable_migration_target(
        settings.platform_database_url,
        environment=settings.platform_environment,
        schema=settings.platform_db_schema,
    )
    record_migration_progress("scenario-target-validated")

    # The runner owns a disposable test database. Reset only its application
    # schema so local reruns and CI both exercise the same populated migration
    # states, including histories with irreversible downgrade revisions.
    source_revision = source_head()
    await _run_reversible_range_scenario()
    await _run_irreversible_refusal_scenario()

    await _reset_disposable_schema()
    _run_alembic(source_revision, expect_success=True)
    _run_alembic(source_revision, expect_success=True)
    await _assert_source_and_database_head()
    await _assert_critical_schema_invariants()

    # Exercise the historical populated-data repair path separately from the
    # 0051 retry cases below.
    await _reset_disposable_schema()
    _run_alembic(TARGET_REVISION, expect_success=True)
    tournament_id, _first_round_id, second_round_id = await _seed_legacy_rows()
    try:
        failed = _run_alembic(source_revision, expect_success=False)
        if "Repair the data before retrying" not in failed.stdout:
            raise RuntimeError("migration did not fail with the expected invariant message")
        await _repair_duplicate(tournament_id, second_round_id)
        _run_alembic(source_revision, expect_success=True)
        await _assert_source_and_database_head()
        await _assert_critical_schema_invariants()
        await _assert_repaired_state(tournament_id)

        # Start from 0050 with a committed projection and exercise every
        # concurrent-index failure boundary against PostgreSQL itself.  The
        # trigger raises after CREATE INDEX, leaving its catalog row invalid;
        # the retry must drop/rebuild it before stamping 0051.
        await _reset_disposable_schema()
        _run_alembic(TARGET_REVISION, expect_success=True)
        retry_tournament_id, _first_round_id, retry_second_round_id = await _seed_legacy_rows()
        await _repair_duplicate(retry_tournament_id, retry_second_round_id)
        _run_alembic(MID_REVISION, expect_success=True)
        await _run_retry_failure_injection_scenarios(expected_rows=1)
        await _run_wrong_preexisting_object_scenario(expected_rows=1)
        _run_alembic(source_revision, expect_success=True)
        _run_alembic(source_revision, expect_success=True)
        await _assert_source_and_database_head()
        await _assert_critical_schema_invariants()
        await _assert_repaired_state(retry_tournament_id)
        print(
            "Migration scenario passed: dynamic source-head checks, a real "
            "reversible range, explicit 0046 refusal, populated legacy repair, "
            "critical schema invariants, and every 0051 retry boundary passed."
        )
    finally:
        await dispose_engine()
    record_migration_progress("migration-completed")


async def _main() -> None:
    # The migration scenario resets and mutates the same host test resources
    # used by backend integration.  CI jobs have isolated service containers,
    # while local/canonical invocations must hold the shared contour lock.
    settings = get_settings()
    validate_platform_settings(settings)
    validate_disposable_migration_target(
        settings.platform_database_url,
        environment=settings.platform_environment,
        schema=settings.platform_db_schema,
    )
    try:
        with verification_resource_lock("migration"):
            primary_error: BaseException | None = None
            cleanup_error: BaseException | None = None
            try:
                await _migration_body()
            except BaseException as exc:  # preserve the migration failure verbatim
                primary_error = exc
            finally:
                try:
                    # This helper revalidates the exact test URL/schema before
                    # opening a connection, so a failed scenario can never
                    # turn cleanup into a production or platformdb mutation.
                    await _reset_disposable_schema()
                except BaseException as exc:
                    cleanup_error = exc

            if cleanup_error is not None:
                if primary_error is not None:
                    primary_error.add_note(
                        "migration fixture cleanup failed: "
                        f"{type(cleanup_error).__name__}: {cleanup_error}"
                    )
                else:
                    raise cleanup_error
            if primary_error is not None:
                raise primary_error
    except VerificationLockError as exc:
        raise SystemExit(f"LOCAL GATE BLOCKED: {exc}") from exc


if __name__ == "__main__":
    asyncio.run(_main())
