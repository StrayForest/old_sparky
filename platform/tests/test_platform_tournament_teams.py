from __future__ import annotations

import asyncio
import gc
import json
import unittest
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import ARRAY, Select, any_, delete, event, exists, func, select, update
from sqlalchemy.exc import IntegrityError

from apps.platform_api.app.api.routes.tournaments import (
    build_tournament_bracket_response,
    build_tournament_workspace_detail_bracket_response,
    publish_deadlock_auto_assignment_run,
)
from apps.platform_api.app.services import tournament_workflow
from apps.platform_api.app.services.player_commitments import activate_materialized_assignment
from apps.platform_api.app.services.tournament_teams import (
    TournamentTeamMaterializationError,
    load_tournament_team_state,
    materialize_assignment_run_teams,
)
from apps.platform_api.app.services.tournament_workflow import (
    finalize_deadlock_assignment_with_commitments,
    generate_deadlock_auto_assignment_run_for_tournament,
)
from python_packages.platform_domain.tournaments import TournamentWorkflowError
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.models import (
    DeadlockDreamSlot,
    DeadlockProfile,
    PlayerProfile,
    PlayerTournamentCommitment,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainEntry,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentMatch,
    TournamentParticipant,
    TournamentTeam,
    TournamentTeamMember,
    User,
    new_uuid,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


# Reference queries from 95553c96, used only in the comparison arm.
def _original_available_players(tournament_id: str, source_ready_round_id: int) -> Select:
    return (
        select(
            TournamentDeadlockReadyVote.user_id.label("user_id"),
            func.coalesce(PlayerProfile.display_name, User.display_name).label("username"),
            DeadlockProfile.rank,
            DeadlockProfile.subrank,
            DeadlockProfile.playtime,
            DeadlockProfile.pool,
            DeadlockProfile.roles,
        )
        .select_from(TournamentDeadlockReadyVote)
        .join(User, User.id == TournamentDeadlockReadyVote.user_id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == TournamentDeadlockReadyVote.user_id)
        .join(DeadlockProfile, DeadlockProfile.user_id == TournamentDeadlockReadyVote.user_id)
        .join(
            TournamentParticipant,
            (TournamentParticipant.tournament_id == tournament_id)
            & (TournamentParticipant.user_id == TournamentDeadlockReadyVote.user_id),
        )
        .where(
            TournamentDeadlockReadyVote.round_id == source_ready_round_id,
            TournamentDeadlockReadyVote.choice == "yes",
            TournamentParticipant.status.not_in(tournament_workflow.INACTIVE_PARTICIPANT_STATUSES),
            User.tournament_banned_at.is_(None),
            ~exists(
                select(1).where(
                    PlayerTournamentCommitment.user_id == TournamentDeadlockReadyVote.user_id,
                    PlayerTournamentCommitment.released_at.is_(None),
                )
            ),
        )
    )


async def _original_ready_ids(
    db_session,
    *,
    tournament_id: str,
    round_id: int,
) -> tuple[str, ...]:
    user_ids = (
        await db_session.scalars(
            select(TournamentDeadlockReadyVote.user_id)
            .join(User, User.id == TournamentDeadlockReadyVote.user_id)
            .join(
                TournamentParticipant,
                (TournamentParticipant.tournament_id == tournament_id)
                & (TournamentParticipant.user_id == TournamentDeadlockReadyVote.user_id),
            )
            .where(
                TournamentDeadlockReadyVote.round_id == round_id,
                TournamentDeadlockReadyVote.choice == "yes",
                TournamentParticipant.status.not_in(tournament_workflow.INACTIVE_PARTICIPANT_STATUSES),
                User.tournament_banned_at.is_(None),
            )
            .order_by(TournamentDeadlockReadyVote.user_id.asc())
        )
    ).all()
    return tuple(str(user_id) for user_id in user_ids)


def _array_ready_users(tournament_id, round_id):
    ready = tournament_workflow._active_ready_ids(tournament_id, round_id)
    ids = func.array(ready.scalar_subquery(), type_=ARRAY(User.id.type))
    return select(User.id.label("user_id")).where(
        User.tournament_banned_at.is_(None), User.id == any_(ids)
    )


def _array_available_players(tournament_id, source_ready_round_id):
    active = select(PlayerTournamentCommitment.id).where(
        PlayerTournamentCommitment.user_id == User.id,
        PlayerTournamentCommitment.released_at.is_(None),
    )
    return (
        _array_ready_users(tournament_id, source_ready_round_id)
        .add_columns(
            func.coalesce(PlayerProfile.display_name, User.display_name).label("username"),
            DeadlockProfile.rank, DeadlockProfile.subrank, DeadlockProfile.playtime,
            DeadlockProfile.pool, DeadlockProfile.roles,
        )
        .join(DeadlockProfile, DeadlockProfile.user_id == User.id)
        .outerjoin(PlayerProfile, PlayerProfile.user_id == User.id)
        .where(active.scalar_subquery().is_(None))
    )


@contextmanager
def _selection_variant(arm):
    if arm == "sets":
        yield
        return
    if arm == "array":
        with (
            patch.object(tournament_workflow, "_ready_users", _array_ready_users),
            patch.object(tournament_workflow, "_available_assignment_players", _array_available_players),
        ):
            yield
        return
    with (
        patch.object(tournament_workflow, "_available_assignment_players", _original_available_players),
        patch.object(tournament_workflow, "deadlock_ready_user_ids_for_round", _original_ready_ids),
    ):
        yield


async def _read_selection(session, tournament_id, round_id):
    ready = await tournament_workflow.deadlock_ready_user_ids_for_round(
        session, tournament_id=tournament_id, round_id=round_id
    )
    current = tournament_workflow._available_assignment_players(tournament_id, round_id)
    players = (await session.execute(current.add_columns(
        DeadlockProfile.captain_priority, PlayerProfile.captain_team_name
    ).order_by(User.id))).mappings().all()
    return ready, players


@contextmanager
def _observe_pauses():
    # Both tasks share the loop. A pause can overlap both measurements.
    loop = asyncio.get_running_loop()
    metrics = {"gc_ms": 0.0, "max_loop_lag_ms": 0.0}
    started = 0.0

    def observe_gc(phase, _info):
        nonlocal started
        if phase == "start":
            started = perf_counter()
        elif started:
            metrics["gc_ms"] += (perf_counter() - started) * 1000
            started = 0.0

    def tick():
        nonlocal timer
        lag = (loop.time() - timer.when()) * 1000
        metrics["max_loop_lag_ms"] = max(metrics["max_loop_lag_ms"], lag)
        timer = loop.call_later(0.01, tick)

    timer = loop.call_later(0.01, tick)
    gc.callbacks.append(observe_gc)
    try:
        yield metrics
    finally:
        gc.callbacks.remove(observe_gc)
        timer.cancel()


@asynccontextmanager
async def _measure_selection(session, probes):
    connection = (await session.connection()).sync_connection
    timings = []
    started = 0.0

    def before(*_args):
        nonlocal started
        started = perf_counter()

    def after(_conn, _cursor, statement, parameters, _context, many):
        elapsed = (perf_counter() - started) * 1000
        sql = statement.lower()
        if many or not sql.startswith("select ") or "platform.tournament_deadlock_ready_votes" not in sql:
            raise AssertionError("Unexpected statement in selection measurement")
        role = "eligible" if "platform.deadlock_profiles" in sql else "ready"
        timings.append((role, elapsed))
        probes[role] = (statement, parameters)

    event.listen(connection, "before_cursor_execute", before)
    event.listen(connection, "after_cursor_execute", after)
    try:
        yield timings
    finally:
        event.remove(connection, "before_cursor_execute", before)
        event.remove(connection, "after_cursor_execute", after)


async def _prepared_counts(connection, probes):
    # PostgreSQL keeps these counters per prepared statement per connection.
    # Bind the driver text verbatim, and return only cumulative counts.
    counts = {}
    for role in ("ready", "eligible"):
        try:
            row = (await connection.exec_driver_sql(
                "SELECT count(*), coalesce(sum(generic_plans), 0)::bigint, "
                "coalesce(sum(custom_plans), 0)::bigint "
                "FROM pg_catalog.pg_prepared_statements WHERE statement = $1::text",
                (probes[role][0],),
            )).one()
        except Exception:
            raise AssertionError(f"Unable to read {role} plan counts") from None
        for key, value in zip(("cached", "generic", "custom"), row, strict=True):
            counts[f"{role}_{key}"] = value
    return counts


_RELATIONS = {
    "tournament_deadlock_ready_votes": "votes", "tournament_participants": "participants",
    "users": "users", "player_profiles": "profile", "deadlock_profiles": "game",
    "player_tournament_commitments": "commitments",
}
_INDEXES = {
    "pk_users", "users_pkey", "pk_player_profiles", "pk_deadlock_profiles",
    "uq_tournament_deadlock_ready_votes_round_user", "ix_tournament_deadlock_ready_votes_round_choice",
    "ix_tournament_deadlock_ready_votes_user_id", "ix_tournament_deadlock_ready_votes_round_id",
    "uq_tournament_participants_tournament_user", "ix_tournament_participants_active_tournament",
    "ix_tournament_participants_user_active_tournament",
    "ix_tournament_participants_tournament_id", "ix_tournament_participants_user_id",
    "uq_player_tournament_commitments_active_user", "ix_player_tournament_commitments_user_id",
}


def _plan_node(node, parent):
    def allowed(key, values):
        value = node.get(key)
        return value if value is None or value in values else "other"

    return {
        "parent": parent,
        "edge": allowed("Parent Relationship", {"Inner", "Outer", "SubPlan", "InitPlan", "Member"}),
        "op": allowed("Node Type", {
            "Nested Loop", "Hash Join", "Merge Join", "SetOp", "Sort", "Append", "Limit",
            "Hash", "Index Scan", "Index Only Scan", "Seq Scan", "Bitmap Heap Scan",
            "Bitmap Index Scan", "Subquery Scan", "Memoize", "Materialize",
        }),
        "join": allowed("Join Type", {"Inner", "Left", "Right", "Semi", "Anti"}),
        "unique": node.get("Inner Unique"),
        "relation": _RELATIONS.get(node.get("Relation Name")),
        "index": allowed("Index Name", _INDEXES),
        "estimate": node["Plan Rows"], "rows": node["Actual Rows"], "loops": node["Actual Loops"],
        "filtered": node.get("Rows Removed by Filter", 0),
        "rejected": node.get("Rows Removed by Join Filter", 0),
        "hits": node["Shared Hit Blocks"],
    }


async def _probe_lock_sql(session, arm, probes):
    # Replay only captured synthetic SELECTs with the original asyncpg
    # binds. The caller rolls back the containing transaction. Never
    # publish query text, user data, binds or unfiltered plan strings.
    for role in ("ready", "eligible"):
        statement, parameters = probes[role]
        connection = await session.connection()
        try:
            result = await connection.exec_driver_sql(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + statement, parameters
            )
            report = result.scalar_one()
            plan = (json.loads(report) if isinstance(report, str) else report)[0]
        except Exception:
            raise AssertionError(f"Unable to profile {arm} {role}") from None
        root = plan["Plan"]
        stats = Counter()
        nodes = []
        pending = [(-1, root)]
        while pending:
            parent, node = pending.pop()
            pending.extend((len(nodes), child) for child in reversed(node.get("Plans", [])))
            nodes.append(_plan_node(node, parent))
            loops = node["Actual Loops"]
            stats["max_loops"] = max(stats["max_loops"], loops)
            stats["join_rejections"] += loops * node.get("Rows Removed by Join Filter", 0)
            stats["filter_rejections"] += loops * node.get("Rows Removed by Filter", 0)
            if node["Node Type"] == "Seq Scan":
                stats["seq_rows"] += loops * (node["Actual Rows"] + node.get("Rows Removed by Filter", 0))
        stats.update({
            "planning_ms": plan["Planning Time"], "execution_ms": plan["Execution Time"],
            "hits": root["Shared Hit Blocks"], "reads": root["Shared Read Blocks"],
            "jit_ms": plan.get("JIT", {}).get("Timing", {}).get("Total", 0),
        })
        print(f"roster_plan {arm} {role}", json.dumps({k: round(v, 3) for k, v in stats.items()}))
        print(f"roster_nodes {arm} {role}", json.dumps(nodes, separators=(",", ":")))


@asynccontextmanager
async def _capture_roster_sql(db_session):
    statements = []

    def capture(_conn, _cursor, statement, parameters, _context, executemany):
        statements.append((" ".join(statement.lower().split()), len(parameters), executemany))

    connection = (await db_session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", capture)


class PlatformTournamentTeamMaterializationTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-team-state-{uuid4().hex[:8]}"
        await self._cleanup()

    async def asyncTearDown(self) -> None:
        await self._cleanup()
        await dispose_engine()

    async def _cleanup(self) -> None:
        async with session_factory()() as db_session:
            await db_session.execute(
                delete(Tournament).where(Tournament.slug.like(f"{self.prefix}%"))
            )
            await db_session.execute(
                delete(User).where(User.email.like(f"{self.prefix}-%@example.com"))
            )
            await db_session.commit()

    async def _seed_materialized_run(
        self, *, generate: bool = False, wave: str = ""
    ) -> tuple[str, str, list[str]]:
        now = datetime.now(UTC)
        teams_count = 64 if wave else (2 if generate else 1)
        user_ids = [new_uuid() for _ in range(500 if wave else teams_count * 7)]
        async with session_factory()() as db_session:
            db_session.add_all(
                User(
                    id=user_id,
                    email=f"{self.prefix}-{wave}{index}@example.com",
                    display_name=f"Team player {index}",
                )
                for index, user_id in enumerate(user_ids)
            )
            await db_session.flush()
            tournament = Tournament(
                slug=f"{self.prefix}-cup{wave}",
                name=f"{self.prefix} Cup{wave}",
                visibility="public",
                status="registration_closed",
                format_slug="solo",
                teams_count=teams_count,
                organizer_user_id=user_ids[0],
            )
            db_session.add(tournament)
            await db_session.flush()
            ready_round = TournamentDeadlockReadyRound(
                tournament_id=tournament.id,
                status="closed",
                eligible_user_ids=user_ids,
                initiated_by_user_id=user_ids[0],
                closed_at=now,
            )
            db_session.add(ready_round)
            await db_session.flush()
            captain_round = TournamentDeadlockCaptainRound(
                tournament_id=tournament.id,
                source_ready_round_id=ready_round.id,
                teams_count=teams_count,
                status="finalized",
                initiated_by_user_id=user_ids[0],
                closed_at=now,
                finalized_at=now,
            )
            db_session.add(captain_round)
            await db_session.flush()
            if generate:
                db_session.add_all([
                    PlayerProfile(
                        user_id=user_ids[0], display_name="Captain", captain_team_name="Orbit"
                    ),
                    DeadlockDreamSlot(user_id=user_ids[0], slot_number=1, desired_heroes=["Abrams"]),
                ])
                for index, user_id in enumerate(user_ids):
                    if wave and index:
                        db_session.add(PlayerProfile(user_id=user_id, display_name=f"Player {index}"))
                    db_session.add_all([
                        DeadlockProfile(
                            user_id=user_id,
                            rank="Eternus" if index < teams_count else "Phantom",
                            subrank=6,
                            playtime="1501-2000",
                            captain_priority="yes" if index < teams_count else None,
                            roles=["Carry", "Semi-Carry", "Support", "Semi-Support"],
                            pool=["Abrams", "Kelvin", "Seven"],
                        ),
                        TournamentParticipant(
                            tournament_id=tournament.id, user_id=user_id, status="checked_in"
                        ),
                        TournamentDeadlockReadyVote(
                            round_id=ready_round.id, user_id=user_id, choice="yes", responded_at=now
                        ),
                    ])
                run_row = await generate_deadlock_auto_assignment_run_for_tournament(
                    db_session, tournament=tournament, actor_user_id=user_ids[0]
                )
                async with _capture_roster_sql(db_session) as statements:
                    await publish_deadlock_auto_assignment_run(
                        tournament.slug,
                        run_row.id,
                        auth_session=SimpleNamespace(user=SimpleNamespace(id=user_ids[0]), now=now),
                        db_session=db_session,
                    )
                for table in ("tournament_teams", "tournament_team_members"):
                    inserts = [
                        sql for sql, _, _ in statements if sql.startswith(f"insert into platform.{table} ")
                    ]
                    self.assertEqual(len(inserts), 1)
                    self.assertIn("), (", inserts[0])
                    self.assertFalse(any(
                        sql.startswith(f"delete from platform.{table} ") for sql, _, _ in statements
                    ))
                return tournament.id, run_row.id, user_ids

            run_row = TournamentDeadlockAssignmentRun(
                tournament_id=tournament.id,
                source_captain_round_id=captain_round.id,
                source_ready_round_id=ready_round.id,
                created_by_user_id=user_ids[0],
                status="published",
                published_at=now,
                published_by_user_id=user_ids[0],
                summary_text="Normalized team state fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": "1",
                            "team_name": "The Normalized Five",
                            "starter_strength": 5900.0,
                            "starter_average_strength": 1180.0,
                            "captain": {
                                "user_id": user_ids[0],
                                "rank": "Oracle",
                                "subrank": 3,
                                "strength": 1200.0,
                                "assigned_role": "Carry",
                            },
                            "starter_slots": [
                                {
                                    "slot_number": index,
                                    "assigned_role": "Support",
                                    "assigned_player": {
                                        "user_id": user_id,
                                        "rank": "Ascendant",
                                        "subrank": 2,
                                        "strength": 1100.0 + index,
                                    },
                                }
                                for index, user_id in enumerate(user_ids[1:6], start=1)
                            ],
                            "reserve_slot": {
                                "assigned_player": {
                                    "user_id": user_ids[6],
                                    "rank": "Phantom",
                                    "subrank": 1,
                                    "strength": 900.0,
                                }
                            },
                        }
                    ],
                    "optimization_summary": {"source": "fixture"},
                    "preference_metrics": {"starter_slots_total": 5},
                },
                candidate_pool_user_ids=user_ids,
                leftover_user_ids=[],
            )
            db_session.add(run_row)
            await db_session.flush()
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=now,
            )
            await db_session.commit()
            return tournament.id, run_row.id, user_ids

    async def test_materialization_preserves_snapshot_and_live_api_uses_rows(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(run_row)
            self.assertIsNotNone(tournament)
            team_rows, member_rows = await load_tournament_team_state(
                db_session,
                tournament_id=tournament_id,
                include_members=True,
            )
            self.assertEqual(len(team_rows), 1)
            self.assertEqual(len(member_rows), 7)
            self.assertEqual(team_rows[0].team_key, "1")
            self.assertEqual(team_rows[0].name, "The Normalized Five")
            self.assertEqual(team_rows[0].captain_user_id, user_ids[0])
            self.assertEqual(team_rows[0].starter_strength, 5900.0)
            self.assertEqual(team_rows[0].starter_average_strength, 1180.0)
            self.assertEqual(
                [(member.roster_role, member.slot_number) for member in member_rows],
                [
                    ("captain", 0),
                    ("starter", 1),
                    ("starter", 2),
                    ("starter", 3),
                    ("starter", 4),
                    ("starter", 5),
                    ("substitute", 6),
                ],
            )
            self.assertEqual(member_rows[0].assigned_role, "Carry")
            self.assertEqual(member_rows[0].strength, 1200.0)
            self.assertEqual(member_rows[0].rank, "Oracle")
            self.assertEqual(member_rows[0].subrank, 3)
            self.assertEqual(member_rows[1].assigned_role, "Support")
            self.assertEqual(member_rows[1].strength, 1101.0)
            self.assertEqual(member_rows[-1].strength, 900.0)
            self.assertEqual(member_rows[-1].rank, "Phantom")
            self.assertEqual(
                {member.user_id for member in member_rows},
                set(user_ids),
            )
            self.assertEqual(run_row.result_snapshot["teams"][0]["team_name"], "The Normalized Five")

            changed_snapshot = dict(run_row.result_snapshot)
            changed_snapshot["teams"] = [
                {**changed_snapshot["teams"][0], "team_name": "Historical Rewrite"}
            ]
            run_row.result_snapshot = changed_snapshot
            await db_session.commit()

            tournament = await db_session.get(Tournament, tournament_id)
            bracket = await build_tournament_bracket_response(
                db_session,
                tournament=tournament,
                auth_session=None,
                include_team_members=True,
            )
            self.assertEqual(bracket.teams[0].id, "1")
            self.assertEqual(bracket.teams[0].name, "The Normalized Five")
            self.assertEqual(bracket.teams[0].captain_id, user_ids[0])
            self.assertEqual(len(bracket.teams[0].members), 7)
            self.assertTrue(bracket.teams[0].members[-1].is_substitute)

            workspace_bracket = await build_tournament_workspace_detail_bracket_response(
                db_session,
                tournament=tournament,
                can_manage=False,
            )
            self.assertEqual(workspace_bracket.teams[0].name, "The Normalized Five")

    async def test_materialization_is_idempotent_without_duplicate_rows(self) -> None:
        tournament_id, run_id, _ = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            tournament = await db_session.get(Tournament, tournament_id)
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(tournament)
            self.assertIsNotNone(run_row)
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=run_row,
                now=datetime.now(UTC),
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeam).where(
                        TournamentTeam.tournament_id == tournament_id
                    )
                ),
                1,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeamMember).where(
                        TournamentTeamMember.tournament_id == tournament_id
                    )
                ),
                7,
            )

        await self._cleanup()
        await self._check_published_roster_handoff()
        await self._cleanup()
        await self._compare_concurrent_locks()

    async def _published_wave(self, key):
        tournament_id, run_id, users = await self._seed_materialized_run(generate=True, wave=key)
        # Inspect the published roster outside the measured sessions so they
        # start without preloaded team/member objects in the identity map.
        async with session_factory()() as session:
            teams, members = await load_tournament_team_state(session, tournament_id=tournament_id)
            self.assertEqual((len(teams), len(members)), (64, 448))
            by_id = {team.id: team for team in teams}
            expected = {(m.user_id, by_id[m.team_id].team_key, by_id[m.team_id].name) for m in members}
            return tournament_id, run_id, users, expected

    async def _check_selection_parity(self, fixtures, order):
        (tournament_id, run_id, users, _), (other_id, other_run, _, _) = fixtures
        now = datetime.now(UTC)
        async with session_factory()() as session:
            run = await session.get(TournamentDeadlockAssignmentRun, run_id)
            round_id = run.source_ready_round_id
            # One no vote with a yes elsewhere in the same tournament, two
            # inactive players with active memberships in a different one.
            await session.execute(update(TournamentDeadlockReadyVote).where(
                TournamentDeadlockReadyVote.round_id == round_id,
                TournamentDeadlockReadyVote.user_id == users[1],
            ).values(choice="no"))
            other_round = TournamentDeadlockReadyRound(
                tournament_id=tournament_id, status="closed", closed_at=now,
                eligible_user_ids=[users[1]], initiated_by_user_id=users[0],
            )
            session.add(other_round)
            await session.flush()
            session.add(TournamentDeadlockReadyVote(
                round_id=other_round.id, user_id=users[1], choice="yes", responded_at=now,
            ))
            for uid, state in zip(users[2:4], ("withdrawn", "disqualified"), strict=True):
                await session.execute(update(TournamentParticipant).where(
                    TournamentParticipant.tournament_id == tournament_id,
                    TournamentParticipant.user_id == uid,
                ).values(status=state))
                session.add(TournamentParticipant(tournament_id=other_id, user_id=uid, status="checked_in"))
            await session.execute(update(User).where(User.id == users[4]).values(
                tournament_banned_at=now, tournament_ban_reason="Fixture exclusion"
            ))
            await session.execute(delete(DeadlockProfile).where(DeadlockProfile.user_id == users[5]))
            await session.execute(delete(PlayerProfile).where(PlayerProfile.user_id == users[6]))
            for uid, released in zip(users[7:9], (False, True), strict=True):
                session.add(PlayerTournamentCommitment(
                    user_id=uid, tournament_id=other_id, assignment_run_id=other_run,
                    team_id="1", team_name="Other", activated_at=now,
                    released_at=now if released else None,
                    release_reason="team_eliminated" if released else None,
                ))
            await session.flush()
            ready, players = await _read_selection(session, tournament_id, round_id)
            self.assertTrue(set(ready) == set(users) - set(users[1:5]))
            by_id = {row["user_id"]: row for row in players}
            self.assertTrue(set(by_id) == set(ready) - {users[5], users[7]})
            self.assertEqual(by_id[users[6]]["username"], "Team player 6")
            self.assertIsNone(by_id[users[6]]["captain_team_name"])
            for arm in order:
                with _selection_variant(arm):
                    if arm != "sets":
                        comparison = await _read_selection(session, tournament_id, round_id)
                        self.assertTrue(comparison == (ready, players), arm)
                    # The other round has one yes vote on the same roster.
                    ids, rows = await _read_selection(session, tournament_id, other_round.id)
                    self.assertTrue(ids == (users[1],) and [r["user_id"] for r in rows] == [users[1]])
            for excluded in ([], [users[0], users[6]]):
                direct = await tournament_workflow.deadlock_ready_player_rows_for_assignment(
                    session, tournament_id=tournament_id, source_ready_round_id=round_id,
                    exclude_user_ids=excluded,
                )
                expected = {
                    uid: {k: v for k, v in row.items() if k not in {"captain_priority", "captain_team_name"}}
                    for uid, row in by_id.items() if uid not in excluded
                }
                self.assertEqual(len(direct), len(expected))
                self.assertTrue({row["user_id"]: row for row in direct} == expected)
            await session.rollback()

    async def _compare_concurrent_locks(self):
        fixtures = [await self._published_wave(key) for key in ("a", "b")]
        order = ("original", "sets", "array")
        async with asyncio.timeout(90):
            await self._check_selection_parity(fixtures, order)
            await self._cross_selections(fixtures, order)
            barrier = asyncio.Barrier(2)
            async with asyncio.TaskGroup() as group:
                for fixture in fixtures:
                    group.create_task(self._check_handoff(fixture, barrier))

    async def _cross_selections(self, fixtures, order):
        # Pin both connections through warm-up (cycle 0), eight cycles and
        # replay. Swap cohorts every cycle and launch order every two.
        async with session_factory()() as left, session_factory()() as right:
            sessions = (left, right)
            connections = [await session.connection() for session in sessions]
            cohorts = []
            for tournament_id, run_id, users, _ in fixtures:
                run = await left.get(TournamentDeadlockAssignmentRun, run_id)
                cohorts.append((tournament_id, run.source_ready_round_id, set(users)))
            replays = {}
            for cycle in range(9):
                offset = cycle % len(order)
                first = (cycle // 2) % 2
                for arm in order[offset:] + order[:offset]:
                    with _selection_variant(arm):
                        async with asyncio.TaskGroup() as group:
                            pair = {}
                            for index in (first, 1 - first):
                                cohort = (index + cycle) % 2
                                pair[index] = group.create_task(
                                    self._measure_reads(sessions[index], cohorts[cohort])
                                )
                    for slot, (index, task) in enumerate(pair.items()):
                        cohort = (index + cycle) % 2
                        metrics, probes = task.result()
                        counts = await _prepared_counts(connections[index], probes)
                        sample = {"cycle": cycle, "cohort": cohort, "slot": slot, **metrics, **counts}
                        print(f"roster_cross {arm} {index}", json.dumps(sample))
                        if arm == "sets":
                            replays[index, cohort] = probes
            for (index, cohort), probes in replays.items():
                await _probe_lock_sql(sessions[index], f"sets_s{index}_c{cohort}", probes)
            for session in sessions:
                await session.rollback()

    async def _measure_reads(self, session, cohort):
        tournament_id, round_id, users = cohort
        probes = {}
        async with _measure_selection(session, probes) as timings:
            with _observe_pauses() as pauses:
                start = perf_counter()
                ready, players = await _read_selection(session, tournament_id, round_id)
                wall = (perf_counter() - start) * 1000
        self.assertEqual([role for role, ms in timings], ["ready", "eligible"])
        self.assertTrue(len(ready) == len(users) and set(ready) == users)
        self.assertTrue(tuple(row["user_id"] for row in players) == ready)
        return {
            "wall_ms": round(wall, 3),
            **{name: round(ms, 3) for name, ms in pauses.items()},
            **{f"{role}_ms": round(ms, 3) for role, ms in timings},
        }, probes

    async def _check_handoff(self, fixture, barrier):
        tournament_id, run_id, users, expected = fixture
        now = datetime.now(UTC)
        async with session_factory()() as session:
            tournament = await session.get(Tournament, tournament_id)
            run = await session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertEqual((run.status, tournament.bracket_revision), ("published", 0))
            generation = tournament.profile_access_generation
            await barrier.wait()
            outcome = await finalize_deadlock_assignment_with_commitments(
                session, tournament=tournament, run_row=run, actor_user_id=users[0], now=now
            )
            await session.flush()
            await barrier.wait()
            self.assertEqual(outcome, (False, ()))
            self.assertEqual((run.status, tournament.bracket_revision), ("locked", 1))
            self.assertEqual(await session.scalar(select(Tournament.profile_access_generation).where(
                Tournament.id == tournament_id
            )), generation)
            commitments = (await session.execute(select(
                PlayerTournamentCommitment.user_id, PlayerTournamentCommitment.team_id,
                PlayerTournamentCommitment.team_name,
            ).where(
                PlayerTournamentCommitment.assignment_run_id == run_id,
                PlayerTournamentCommitment.tournament_id == tournament_id,
                PlayerTournamentCommitment.released_at.is_(None),
                PlayerTournamentCommitment.activated_at == now,
            ))).all()
            self.assertEqual(len(commitments), 448)
            self.assertTrue(set(commitments) == expected, "Activation differs from published roster")
            self.assertEqual(await session.scalar(select(func.count()).select_from(TournamentMatch).where(
                TournamentMatch.tournament_id == tournament_id
            )), 63)
            await session.rollback()

    async def _check_published_roster_handoff(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run(generate=True)
        # Each fallback rolls back to the same published roster. Commit the
        # unchanged handoff last, then repeat it from an independent session.
        for case in ("team", "member", "partial", "wrong_run", "legacy", "stale", "slot", "fresh", "repeat"):
            with self.subTest(case=case):
                async with session_factory()() as db_session:
                    tournament = await db_session.get(Tournament, tournament_id)
                    run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
                    self.assertEqual(run_row.status, "locked" if case == "repeat" else "published")
                    generation = tournament.profile_access_generation
                    teams, members = await load_tournament_team_state(
                        db_session, tournament_id=tournament_id
                    )
                    self.assertEqual((len(teams), len(members)), (2, 14))
                    team_ids = {team.id for team in teams}
                    member_ids = {member.id for member in members}
                    strengths = {team.team_key: team.starter_strength for team in teams}
                    ranks = {member.user_id: member.rank for member in members}
                    if case == "team":
                        teams[0].starter_strength += 0.001
                    elif case == "member":
                        # Keep a stale ORM object in the identity map.
                        await db_session.execute(
                            update(TournamentTeamMember)
                            .where(TournamentTeamMember.id == members[-1].id)
                            .values(rank="Changed")
                            .execution_options(synchronize_session=False)
                        )
                    elif case == "partial":
                        await db_session.delete(members[-1])
                    elif case == "wrong_run":
                        old_run = TournamentDeadlockAssignmentRun(
                            tournament_id=tournament_id,
                            source_captain_round_id=run_row.source_captain_round_id,
                            source_ready_round_id=run_row.source_ready_round_id,
                            status="superseded",
                            summary_text="Old roster",
                        )
                        db_session.add(old_run)
                        await db_session.flush()
                        teams[0].source_assignment_run_id = old_run.id
                        await db_session.flush()
                        with self.assertRaisesRegex(TournamentWorkflowError, "does not match"):
                            await activate_materialized_assignment(
                                db_session, run_row=run_row, activated_at=datetime.now(UTC),
                                member_count=len(members),
                            )
                    elif case == "legacy":
                        snapshot = dict(run_row.result_snapshot)
                        snapshot.pop("input_fingerprint")
                        run_row.result_snapshot = snapshot
                    elif case == "stale":
                        profile = await db_session.get(DeadlockProfile, user_ids[-1])
                        profile.pool = ["Abrams", "Kelvin"]
                    elif case == "slot":
                        slot = await db_session.scalar(
                            select(DeadlockDreamSlot).where(DeadlockDreamSlot.user_id == user_ids[0])
                        )
                        await db_session.execute(
                            update(DeadlockDreamSlot)
                            .where(DeadlockDreamSlot.id == slot.id)
                            .values(desired_heroes=["Kelvin"])
                            .execution_options(synchronize_session=False)
                        )
                        self.assertEqual(slot.desired_heroes, ["Abrams"])

                    now = datetime.now(UTC)
                    async with _capture_roster_sql(db_session) as statements:
                        rebalanced, _ = await finalize_deadlock_assignment_with_commitments(
                            db_session,
                            tournament=tournament,
                            run_row=run_row,
                            actor_user_id=user_ids[0],
                            now=now,
                        )
                    self.assertEqual(rebalanced, case in {"stale", "slot"})
                    if case == "fresh":
                        self._assert_first_lock_sql(statements)
                        responded = await db_session.scalars(
                            select(TournamentDeadlockCaptainEntry.responded_at).where(
                                TournamentDeadlockCaptainEntry.round_id == run_row.source_captain_round_id,
                                TournamentDeadlockCaptainEntry.state == "assigned",
                            )
                        )
                        self.assertEqual(responded.all(), [now, now])
                    self.assertEqual((run_row.status, tournament.bracket_revision), ("locked", 1))
                    locked, roster = await load_tournament_team_state(
                        db_session, tournament_id=tournament_id
                    )
                    self.assertEqual({row.source_assignment_run_id for row in locked}, {run_id})
                    self.assertEqual({row.team_key: row.starter_strength for row in locked}, strengths)
                    self.assertEqual({row.user_id: row.rank for row in roster}, ranks)
                    if case == "fresh":
                        by_id = {team.id: team for team in locked}
                        committed = await db_session.execute(
                            select(
                                PlayerTournamentCommitment.user_id,
                                PlayerTournamentCommitment.team_id,
                                PlayerTournamentCommitment.team_name,
                                PlayerTournamentCommitment.activated_at,
                            ).where(PlayerTournamentCommitment.assignment_run_id == run_id)
                        )
                        self.assertCountEqual(
                            committed.all(),
                            [
                                (row.user_id, by_id[row.team_id].team_key, by_id[row.team_id].name, now)
                                for row in roster
                            ],
                        )
                        self.assertEqual(
                            await activate_materialized_assignment(
                                db_session, run_row=run_row, activated_at=now,
                                member_count=len(roster),
                            ),
                            0,
                        )
                    current_generation = await db_session.scalar(
                        select(Tournament.profile_access_generation).where(Tournament.id == tournament_id)
                    )
                    if case in {"fresh", "repeat"}:
                        self.assertEqual(current_generation, generation)
                        self.assertEqual({row.id for row in locked}, team_ids)
                        self.assertEqual({row.id for row in roster}, member_ids)
                        await db_session.commit()
                    else:
                        self.assertGreater(current_generation, generation)
                        self.assertTrue(team_ids.isdisjoint(row.id for row in locked))
                        self.assertTrue(member_ids.isdisjoint(row.id for row in roster))
                        await db_session.rollback()

        async with session_factory()() as db_session:
            committed = await db_session.scalars(
                select(PlayerTournamentCommitment.user_id).where(
                    PlayerTournamentCommitment.assignment_run_id == run_id,
                    PlayerTournamentCommitment.released_at.is_(None),
                )
            )
            self.assertCountEqual(committed.all(), user_ids)
            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentMatch).where(
                        TournamentMatch.tournament_id == tournament_id
                    )
                ),
                1,
            )

    def _assert_first_lock_sql(self, statements) -> None:
        self.assertEqual(sum("platform.deadlock_profiles" in sql for sql, _, _ in statements), 1)
        self.assertEqual(sum("from platform.tournament_teams " in sql for sql, _, _ in statements), 1)
        captain_updates = [
            many for sql, _, many in statements
            if sql.startswith("update platform.tournament_deadlock_captain_entries ")
        ]
        self.assertEqual(captain_updates, [False])
        activation = [
            (sql, binds) for sql, binds, _ in statements
            if "insert into platform.player_tournament_commitments " in sql
        ]
        self.assertEqual(len(activation), 1)
        sql, binds = activation[0]
        self.assertIn("platform.tournament_team_members", sql)
        self.assertIn("gen_random_uuid()", sql)
        self.assertLessEqual(binds, 4)

    async def test_invalid_materialization_rolls_back_as_one_transaction(self) -> None:
        tournament_id, run_id, _ = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            current_run = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            tournament = await db_session.get(Tournament, tournament_id)
            self.assertIsNotNone(current_run)
            self.assertIsNotNone(tournament)
            current_run.status = "superseded"
            await db_session.commit()

            bad_run = TournamentDeadlockAssignmentRun(
                tournament_id=tournament_id,
                source_captain_round_id=current_run.source_captain_round_id,
                source_ready_round_id=current_run.source_ready_round_id,
                created_by_user_id=current_run.created_by_user_id,
                status="published",
                published_at=datetime.now(UTC),
                published_by_user_id=current_run.created_by_user_id,
                summary_text="Invalid normalized team fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": "1",
                            "team_name": "Should Not Commit",
                            "captain": {"user_id": new_uuid()},
                            "starter_slots": [],
                            "reserve_slot": None,
                        }
                    ]
                },
                candidate_pool_user_ids=[],
                leftover_user_ids=[],
            )
            db_session.add(bad_run)
            await db_session.flush()
            with self.assertRaises(TournamentTeamMaterializationError):
                await materialize_assignment_run_teams(
                    db_session,
                    tournament=tournament,
                    run_row=bad_run,
                    now=datetime.now(UTC),
                )
            await db_session.rollback()

            teams, members = await load_tournament_team_state(
                db_session,
                tournament_id=tournament_id,
                include_members=True,
            )
            self.assertEqual([(team.team_key, team.name) for team in teams], [("1", "The Normalized Five")])
            self.assertEqual(len(members), 7)

    async def test_database_rejects_duplicate_slot_and_cross_team_user(self) -> None:
        tournament_id, run_id, user_ids = await self._seed_materialized_run()

        async with session_factory()() as db_session:
            team = await db_session.scalar(
                select(TournamentTeam).where(
                    TournamentTeam.tournament_id == tournament_id,
                    TournamentTeam.team_key == "1",
                )
            )
            run_row = await db_session.get(TournamentDeadlockAssignmentRun, run_id)
            self.assertIsNotNone(team)
            self.assertIsNotNone(run_row)
            spare_user = User(
                email=f"{self.prefix}-spare@example.com",
                display_name="Spare player",
            )
            db_session.add(spare_user)
            await db_session.flush()
            db_session.add(
                TournamentTeamMember(
                    tournament_id=tournament_id,
                    team_id=team.id,
                    user_id=spare_user.id,
                    slot_number=1,
                    roster_role="starter",
                    strength=1.0,
                )
            )
            with self.assertRaises(IntegrityError):
                await db_session.flush()
            await db_session.rollback()

            second_team = TournamentTeam(
                tournament_id=tournament_id,
                source_assignment_run_id=run_id,
                team_key="2",
                name="Second team",
                starter_strength=0.0,
                starter_average_strength=0.0,
            )
            db_session.add(second_team)
            await db_session.commit()
            db_session.add(
                TournamentTeamMember(
                    tournament_id=tournament_id,
                    team_id=second_team.id,
                    user_id=user_ids[0],
                    slot_number=0,
                    roster_role="captain",
                    strength=1.0,
                )
            )
            with self.assertRaises(IntegrityError):
                await db_session.flush()
            await db_session.rollback()

            self.assertEqual(
                await db_session.scalar(
                    select(func.count()).select_from(TournamentTeamMember).where(
                        TournamentTeamMember.tournament_id == tournament_id
                    )
                ),
                7,
            )

    def test_schema_defines_roster_invariants_and_migration_backfill(self) -> None:
        team_constraint_names = {
            constraint.name for constraint in TournamentTeam.__table__.constraints
        }
        member_constraint_names = {
            constraint.name for constraint in TournamentTeamMember.__table__.constraints
        }
        self.assertIn("uq_tournament_teams_tournament_team_key", team_constraint_names)
        self.assertIn("uq_tournament_team_members_team_slot", member_constraint_names)
        self.assertIn("uq_tournament_team_members_tournament_user", member_constraint_names)
        self.assertTrue(
            any(name.endswith("roster_role_slot_consistent") for name in member_constraint_names)
        )
        captain_index = next(
            index
            for index in TournamentTeamMember.__table__.indexes
            if index.name == "uq_tournament_team_members_team_captain"
        )
        self.assertTrue(captain_index.unique)
        self.assertIn("roster_role = 'captain'", str(captain_index.dialect_options["postgresql"]["where"]))

        migration = (
            Path(__file__).resolve().parents[1]
            / "alembic"
            / "versions"
            / "20260831_0049_tournament_teams.py"
        ).read_text(encoding="utf-8")
        self.assertIn("WHERE run.status IN ('published', 'locked')", migration)
        self.assertIn("jsonb_array_elements", migration)
        self.assertIn("INSERT INTO platform.tournament_teams", migration)
        self.assertIn("INSERT INTO platform.tournament_team_members", migration)


if __name__ == "__main__":
    unittest.main()
