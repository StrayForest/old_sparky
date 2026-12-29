from __future__ import annotations

import asyncio
import json
import os
import unittest
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from traceback import extract_tb
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.main import create_app
from apps.platform_api.app.services import tournament_workflow, tournament_write_serialization
from apps.platform_api.app.services.tournament_workflow import transition_locked_tournament_status
from apps.platform_api.app.services import tournament_profile_access
from apps.platform_api.app.services.profile_read_models import profile_read_model_key
from apps.platform_api.app.services.tournament_read_models import read_model_key
from apps.platform_api.app.services.user_account_read_models import user_account_read_model_key
from python_packages.platform_domain.tournaments import TournamentWorkflowError
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.csrf import csrf_cookie_name
from python_packages.platform_infra.db import dispose_engine, engine, session_factory
from python_packages.platform_infra.models import (
    AuditLog,
    DeadlockProfile,
    PreprodTestRun,
    Role,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentInvite,
    TournamentParticipant,
    TournamentParticipantSlot,
    User,
    UserRole,
    UserSession,
    new_uuid,
)
from python_packages.platform_infra.redis import redis_client
from python_packages.platform_infra.security import session_token_digest
from tests.platform_async_case import (
    PlatformIsolatedAsyncioTestCase,
    next_test_asgi_peer,
    same_origin_request_headers,
)
from tests.platform_integration_password import (
    INTEGRATION_PASSWORD,
    patch_integration_registration_hash,
)
from tools.platform_test_runner import validate_test_resource_configuration

INACTIVE_PARTICIPANT_STATUSES = ("withdrawn", "disqualified")


class PlatformTournamentConcurrencyIntegrationTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        validate_test_resource_configuration(get_settings())
        self.prefix = f"it-as03-{uuid4().hex[:8]}"
        self.password = INTEGRATION_PASSWORD
        self.base_url = "https://testserver"
        self.app = create_app()
        self.clients = AsyncExitStack()
        await self._cleanup_test_data()

    async def asyncTearDown(self) -> None:
        await self.clients.aclose()
        await self._cleanup_test_data()
        await dispose_engine()

    async def _cleanup_test_data(self) -> None:
        async with session_factory()() as db_session:
            user_ids = list(
                (
                    await db_session.scalars(
                        select(User.id).where(
                            User.email.like(f"{self.prefix}-%@example.com")
                        )
                    )
                ).all()
            )
            if user_ids:
                await db_session.execute(
                    delete(AuditLog).where(AuditLog.actor_user_id.in_(user_ids))
                )
            await db_session.execute(
                delete(Tournament).where(Tournament.slug.like(f"{self.prefix}%"))
            )
            if user_ids:
                await db_session.execute(delete(User).where(User.id.in_(user_ids)))
            await db_session.commit()

    async def _new_client(self) -> httpx.AsyncClient:
        return await self.clients.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=next_test_asgi_peer()),
                base_url=self.base_url,
            )
        )

    def _assert_status(
        self,
        response: httpx.Response,
        expected_status: int,
    ) -> dict:
        self.assertEqual(response.status_code, expected_status, response.text)
        if not response.content:
            return {}
        return response.json()

    async def _register_user(self, label: str) -> dict[str, object]:
        client = await self._new_client()
        email = f"{self.prefix}-{label}@example.com"
        with patch_integration_registration_hash():
            payload = self._assert_status(
                await client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": email,
                        "password": self.password,
                        "display_name": f"as03-{label}"[:15],
                    },

                    headers=same_origin_request_headers(client),
                ),
                201,
            )
        return {
            "client": client,
            "user_id": payload["user"]["id"],
            "email": email,
        }

    async def _seed_tournament(
        self,
        *,
        organizer_user_id: str,
        suffix: str,
        visibility: str = "public",
        status: str = "registration_open",
        max_participants: int | None = None,
    ) -> tuple[str, str]:
        async with session_factory()() as db_session:
            tournament = Tournament(
                slug=f"{self.prefix}-{suffix}",
                name=f"{self.prefix} {suffix}",
                visibility=visibility,
                status=status,
                format_slug="solo",
                allowed_ranks=[],
                max_participants=max_participants,
                organizer_user_id=organizer_user_id,
            )
            db_session.add(tournament)
            await db_session.commit()
            return tournament.slug, tournament.id

    async def _participant_count(self, slug: str) -> int:
        async with session_factory()() as db_session:
            tournament_id = await db_session.scalar(
                select(Tournament.id).where(Tournament.slug == slug)
            )
            self.assertIsNotNone(tournament_id)
            return int(
                await db_session.scalar(
                    select(func.count(TournamentParticipant.id)).where(
                        TournamentParticipant.tournament_id == tournament_id
                    )
                )
                or 0
            )

    async def _create_open_private_tournament(
        self,
        organizer: dict[str, object],
        label: str,
        *,
        max_participants: int | None = None,
    ) -> tuple[dict, dict]:
        tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-{label}",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "max_participants": max_participants,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        invites = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug}/invites"
            ),
            200,
        )
        self.assertEqual(len(invites), 1)
        return tournament, invites[0]

    async def _create_invite(
        self,
        organizer: dict[str, object],
        slug: str,
        *,
        max_uses: int = 1,
    ) -> dict:
        return self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/invites",
                json={"max_uses": max_uses},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

    async def _claim_invite(
        self,
        player: dict[str, object],
        code: str,
    ) -> httpx.Response:
        return await player["client"].post(
            "/api/v1/tournaments/invites/claim",
            json={
                "code": code,
                "entry_type": "solo",
                "team_name": None,
            },
            headers=same_origin_request_headers(player["client"]),
        )

    async def _join(
        self,
        player: dict[str, object],
        slug: str,
        invite_code: str | None = None,
    ) -> httpx.Response:
        return await player["client"].post(
            f"/api/v1/tournaments/{slug}/join",
            json={"entry_type": "solo", "invite_code": invite_code},
            headers=same_origin_request_headers(player["client"]),
        )

    async def _seed_published_roster(
        self,
        *,
        organizer_user_id: str,
        suffix: str,
    ) -> tuple[str, str, str]:
        """Create the smallest persisted roster graph used by lock races."""

        now = datetime.now(UTC)
        slug, _ = await self._seed_tournament(
            organizer_user_id=organizer_user_id,
            suffix=suffix,
            status="registration_open",
        )
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(
                select(Tournament).where(Tournament.slug == slug)
            )
            self.assertIsNotNone(tournament)
            ready_round = TournamentDeadlockReadyRound(
                tournament_id=tournament.id,
                status="closed",
                eligible_user_ids=[],
                initiated_by_user_id=organizer_user_id,
                closed_at=now,
            )
            db_session.add(ready_round)
            await db_session.flush()
            captain_round = TournamentDeadlockCaptainRound(
                tournament_id=tournament.id,
                source_ready_round_id=ready_round.id,
                teams_count=2,
                status="finalized",
                initiated_by_user_id=organizer_user_id,
                closed_at=now,
                finalized_at=now,
            )
            db_session.add(captain_round)
            await db_session.flush()
            run = TournamentDeadlockAssignmentRun(
                id=new_uuid(),
                tournament_id=tournament.id,
                source_captain_round_id=captain_round.id,
                source_ready_round_id=ready_round.id,
                created_by_user_id=organizer_user_id,
                status="published",
                published_at=now,
                published_by_user_id=organizer_user_id,
                summary_text="Two-session roster lock race fixture.",
                result_snapshot={"teams": []},
                candidate_pool_user_ids=[],
                leftover_user_ids=[],
            )
            db_session.add(run)
            await db_session.commit()
            return slug, tournament.id, run.id

    async def _close_and_lock_roster(
        self,
        *,
        tournament_id: str,
        run_id: str,
        acquired: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        """Use the production parent-row lock order for a tiny roster handoff."""

        async with session_factory()() as db_session:
            tournament = await db_session.scalar(
                select(Tournament)
                .where(Tournament.id == tournament_id)
                .with_for_update()
            )
            self.assertIsNotNone(tournament)
            run = await db_session.scalar(
                select(TournamentDeadlockAssignmentRun)
                .where(
                    TournamentDeadlockAssignmentRun.id == run_id,
                    TournamentDeadlockAssignmentRun.tournament_id == tournament_id,
                )
                .with_for_update()
            )
            self.assertIsNotNone(run)
            transition = await transition_locked_tournament_status(
                db_session,
                tournament=tournament,
                next_status="registration_closed",
                now=datetime.now(UTC),
                actor_user_id=tournament.organizer_user_id,
                audit_action="test.tournament.close_before_roster_lock",
                expected_status="registration_open",
            )
            run.status = "locked"
            run.locked_at = datetime.now(UTC)
            run.locked_by_user_id = tournament.organizer_user_id
            await db_session.flush()
            if acquired is not None:
                acquired.set()
            if release is not None:
                await release.wait()
            await db_session.commit()
            self.assertEqual(transition.to_status, "registration_closed")

    async def test_private_ready_fixture_cleanup_and_durable_replay(self) -> None:
        control = User(
            email=f"{self.prefix}-control@example.com",
            display_name="Control",
            email_verified_at=datetime.now(UTC),
        )
        async with session_factory()() as db:
            db.add(control)
            await db.commit()
        for lost_response in (False, True):
            with self.subTest(lost_response=lost_response), TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                report_path = root / "gha-12345" / "external-vote" / "external-vote.json"
                try:
                    try:
                        await self._exercise_private_ready(control, report_path, lost_response)
                    finally:
                        await self._remove_private_ready_test_data(report_path)
                except Exception as exc:
                    # Do not let request bodies, SQL parameters or credential files
                    # escape into CI diagnostics, even on a failed assertion.
                    frames = extract_tb(exc.__traceback__)
                    frame = next(f for f in reversed(frames) if f.filename == __file__)
                    raise AssertionError(
                        f"Private fixture {type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}"
                    ) from None

    @staticmethod
    def _private_ready_keys(ids: list[str], tournament: Tournament) -> list[str]:
        keys = [key(uid) for uid in ids for key in (profile_read_model_key, user_account_read_model_key)]
        keys.extend([
            tournament_profile_access.profile_access_key(tournament.slug),
            tournament_profile_access.profile_roster_key(tournament.slug),
            tournament_profile_access.profile_viewers_key(tournament.slug),
        ])
        keys.extend(read_model_key(tournament.id, kind) for kind in (
            "teams", "workspace_detail", "bracket_summary", "bracket_full",
        ))
        return keys

    async def _remove_private_ready_test_data(self, report_path: Path) -> None:
        # Also remove the exact synthetic scope if setup or a pre-clean assertion failed.
        async with session_factory()() as db:
            run = await db.scalar(select(PreprodTestRun).where(PreprodTestRun.report_path == str(report_path)))
            if run is None:
                return
            emails = [f"{run.marker}-{label}@example.com" for label in (
                "organizer", *(f"p{i:05d}" for i in range(1, 14)),
            )]
            ids = list(await db.scalars(select(User.id).where(User.email.in_(emails))))
            tournaments = await db.scalars(select(Tournament).where(Tournament.organizer_user_id.in_(ids)))
            for tournament in tournaments:
                await redis_client(shared=True).delete(*self._private_ready_keys(ids, tournament))
                await db.execute(delete(Tournament).where(Tournament.id == tournament.id))
            await db.execute(delete(AuditLog).where(AuditLog.actor_user_id.in_(ids)))
            await db.execute(delete(User).where(User.id.in_(ids)))
            await db.delete(run)
            await db.commit()

    async def _prepare_private_ready(self, fixture, args, control: User, lost_response: bool) -> dict:
        run_root = args.report_path.parent.parent
        run_root.mkdir(mode=0o700)
        intent_path = run_root / "private-ready-attempt.json"
        intents = []
        created = False

        def capture_intent(_conn, _cursor, statement, *_args):
            if "insert into platform.preprod_test_runs " in statement.lower():
                self.assertEqual(intent_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(args.report_path.parent.stat().st_mode & 0o777, 0o700)
                intents.append(json.loads(intent_path.read_text()))

        async def after_response(response: httpx.Response) -> None:
            nonlocal created
            if response.request.url.path == "/api/v1/tournaments" and response.status_code == 201:
                created = True
                if lost_response:
                    raise httpx.ReadError("Dropped successful creation response")

        async def asgi_client(qa, origin):
            self.assertEqual(origin, fixture.LOCAL_API_ORIGIN)
            qa.request_origin = get_settings().platform_web_origin
            client = await self._new_client()
            client.base_url = f"{self.base_url}/api/v1"
            client.event_hooks["response"].append(after_response)
            return client

        # Scope the CLI identity checks to this module and the test runner's UID.
        # Never change host permissions or the application settings.
        local_os = SimpleNamespace(**(vars(os) | {"geteuid": lambda: 0, "environ": {}}))
        stdin = SimpleNamespace(buffer=BytesIO(f"{control.email}\n".encode("ascii")))
        with (
            patch.object(fixture, "os", local_os),
            patch.object(fixture, "_private_owner", lambda metadata: metadata.st_uid == os.geteuid()),
            patch.object(fixture, "sys", SimpleNamespace(stdin=stdin)),
            patch.object(fixture.ProductionQa, "new_client", asgi_client),
        ):
            sync_engine = engine().sync_engine
            event.listen(sync_engine, "before_cursor_execute", capture_intent)
            try:
                if lost_response:
                    with self.assertRaises(httpx.ReadError):
                        await fixture._prepare(args)
                else:
                    await fixture._prepare(args)
            finally:
                event.remove(sync_engine, "before_cursor_execute", capture_intent)
        self.assertTrue(created)
        self.assertEqual(len(intents), 1)
        return intents[0]

    async def _exercise_private_ready(self, control: User, report_path: Path, lost_response: bool) -> None:
        from tools import platform_cleanup_retained_matrix as cleanup
        from tools import platform_cleanup_retained_orphan as orphan
        from tools import platform_prepare_external_vote_fixture as fixture

        root = report_path.parents[2]
        args = SimpleNamespace(
            private_ready=["12345", "1", "b" * 64], tournament_count=1, users_per_tournament=14,
            concurrency=2, http_timeout=30, origin=fixture.PUBLIC_ORIGIN, local_origin=fixture.LOCAL_API_ORIGIN,
            runner_sha="a" * 40, env_file=root / "unused", report_path=report_path,
            manifest_path=report_path.with_name("manifest.json"),
        )
        with patch.object(fixture.lifecycle, "ROOT", root), patch.object(orphan, "RUN_ROOT_BASE", root):
            intent = await self._prepare_private_ready(fixture, args, control, lost_response)
            async with session_factory()() as db:
                run_query = select(PreprodTestRun).where(PreprodTestRun.report_path == str(report_path))
                run = (await db.scalars(run_query)).one()
                self.assertTrue(intent == {
                    "schema": 1, "fixture_kind": "external_ready_private_v1",
                    "external_run_id": "12345", "external_run_attempt": "1", "input_handoff_sha256": "b" * 64,
                    "runner_sha": args.runner_sha, "app_target_sha": args.runner_sha, "source_binding_sha256": None,
                    "marker": run.marker, "report_path": str(report_path), "tournament_count": 1, "users_per_tournament": 14,
                    "control_user_id": control.id, "preprod_run_id": run.id,
                })
                self.assertTrue(run.report == json.loads(report_path.read_text()))
                self.assertEqual(run.status, "failed" if lost_response else "passed")
                ids = run.report["user_ids"]
                self.assertEqual(len(set(ids)), 14)
                users = (await db.scalars(select(User).where(User.id.in_(ids)))).all()
                by_email = {user.email: user.id for user in users}
                labels = ["organizer", *(f"p{i:05d}" for i in range(1, 14))]
                self.assertTrue(ids == [by_email[f"{run.marker}-{label}@example.com"] for label in labels])
                self.assertTrue(all(u.public_tournament_credits == u.private_tournament_credits == 0 for u in users))
                roles = await db.execute(select(UserRole.user_id, Role.slug).join(Role).where(UserRole.user_id.in_(ids)))
                self.assertTrue(set(roles) == {(uid, role) for uid in ids for role in ("authenticated_user", "player")})
                sessions = (await db.scalars(select(UserSession).where(UserSession.user_id.in_(ids)))).all()
                self.assertEqual(len(sessions), 14)
                self.assertTrue({s.user_id for s in sessions} == set(ids))
                tournament = (await db.scalars(select(Tournament).where(Tournament.organizer_user_id.in_(ids)))).one()
                tid = tournament.id
                self.assertTrue(tournament.organizer_user_id == ids[0])
                self.assertEqual(tournament.visibility, "invite_only")
                self.assertTrue(tournament.slug == f"wb01-{run.marker[-10:]}-exter")
                self.assertTrue(run.report["tournament_ids"] == ([] if lost_response else [tid]))
                invite = (await db.scalars(select(TournamentInvite).where(TournamentInvite.tournament_id == tid))).one()
                self.assertTrue(args.manifest_path.exists() == (not lost_response))
                public_receipts = report_path.read_text() + report_path.with_name("fixture-timing.json").read_text()
                if not lost_response:
                    manifest = json.loads(args.manifest_path.read_text())
                    self.assertTrue([item["user_id"] for item in manifest["users"]] == ids)
                    self.assertTrue([item["id"] for item in manifest["tournaments"]] == [tid])
                    self.assertTrue({s.user_id: s.token_digest for s in sessions} == {
                        item["user_id"]: session_token_digest(item["session_token"]) for item in manifest["users"]
                    })
                    self.assertTrue(all(item[key] not in public_receipts for item in manifest["users"]
                                        for key in ("session_token", "csrf_token")))
                    public_receipts += args.manifest_path.read_text()
                    ready = (await db.scalars(select(TournamentDeadlockReadyRound).where(
                        TournamentDeadlockReadyRound.tournament_id == tid,
                    ))).one()
                    self.assertTrue(ready.status == "active" and set(ready.eligible_user_ids) == set(ids))
                    self.assertEqual(await db.scalar(select(func.count()).select_from(TournamentParticipantSlot).where(
                        TournamentParticipantSlot.tournament_id == tid, TournamentParticipantSlot.participant_id.is_not(None),
                    )), 14)
                self.assertTrue(invite.code not in public_receipts and control.email not in public_receipts)
                audit_ids = list(await db.scalars(select(AuditLog.id).where(AuditLog.actor_user_id.in_(ids))))
                self.assertTrue(audit_ids)

            anonymous = await self._new_client()
            listing = await anonymous.get("/api/v1/tournaments", params={"search": tournament.name})
            self.assertEqual(listing.status_code, 200)
            self.assertTrue(all(item["slug"] != tournament.slug for item in listing.json()))
            redis = redis_client(shared=True)
            keys = self._private_ready_keys(ids, tournament)
            self.assertEqual(len(set(keys)), 35)
            if lost_response:
                await redis.delete(*keys)
            else:
                await redis.mset(dict.fromkeys(keys, "fixture"))
            expected_deleted = 0 if lost_response else 35
            self.assertEqual(await redis.exists(*keys), expected_deleted)
            bridge = SimpleNamespace(platform_environment="production", platform_web_origin=cleanup.EXPECTED_ORIGIN)
            for replay in (False, True):
                async with session_factory()() as db:
                    current = (await db.scalars(run_query)).one()
                    durable = orphan.build_durable_manifest(
                        current, load_run_id="12345", control_email=control.email, allow_already_cleaned=replay,
                    )
                with (
                    patch.object(cleanup, "get_settings", return_value=bridge),
                    patch.object(cleanup, "validate_platform_settings", lambda _: validate_test_resource_configuration(get_settings())),
                ):
                    result = await cleanup.cleanup_manifest(durable)
                self.assertIs(result.get("already_cleaned", False), replay)
                self.assertEqual(result["users_deleted"], 0 if replay else 14)
                self.assertEqual(result["tournaments_deleted"], 0 if replay else 1)
                self.assertEqual(result["read_models"], {
                    "keys_expected": 35, "keys_deleted": 0 if replay else expected_deleted, "keys_remaining": 0,
                })
                self.assertEqual(await redis.exists(*keys), 0)
                async with session_factory()() as db:
                    cleaned = (await db.scalars(run_query)).one()
                    self.assertTrue(cleaned.status == "cleaned" and cleaned.report == run.report)
                    self.assertTrue(cleaned.cleanup_state["private_ready_owned"] == {tid: tournament.slug})
                    self.assertEqual(cleaned.cleanup_state["read_models"]["keys_deleted"], expected_deleted)
                    self.assertTrue((await db.get(User, control.id)).email == control.email)
                    for column, values in (
                        (User.id, ids), (UserSession.user_id, ids), (UserRole.user_id, ids),
                        (AuditLog.id, audit_ids), (Tournament.id, [tid]), (TournamentInvite.tournament_id, [tid]),
                        (TournamentParticipant.tournament_id, [tid]), (TournamentParticipantSlot.tournament_id, [tid]),
                        (TournamentDeadlockReadyRound.tournament_id, [tid]),
                    ):
                        self.assertIsNone(await db.scalar(select(column).where(column.in_(values)).limit(1)))

    async def test_join_waits_for_close_and_cannot_commit_after_registration_closes(
        self,
    ) -> None:
        organizer = await self._register_user("join-close-organizer")
        player = await self._register_user("join-close-player")
        slug, _ = await self._seed_tournament(
            organizer_user_id=organizer["user_id"],
            suffix="join-close",
            status="registration_open",
        )

        join_lock_called = asyncio.Event()
        close_lock_called = asyncio.Event()
        close_lock_acquired = asyncio.Event()
        close_release = asyncio.Event()
        original_dependency_lock = tournament_write_serialization._lock_tournament
        original_workflow_lock = tournament_workflow.lock_tournament_for_workflow

        async def gated_dependency_lock(*args: Any, **kwargs: Any):
            if kwargs.get("slug") == slug:
                join_lock_called.set()
            return await original_dependency_lock(*args, **kwargs)

        async def gated_workflow_lock(*args: Any, **kwargs: Any):
            close_lock_called.set()
            tournament = await original_workflow_lock(*args, **kwargs)
            close_lock_acquired.set()
            await close_release.wait()
            return tournament

        async with session_factory()() as blocker:
            tournament_id = await blocker.scalar(
                select(Tournament.id).where(Tournament.slug == slug)
            )
            self.assertIsNotNone(tournament_id)
            await blocker.execute(
                select(Tournament.id)
                .where(Tournament.id == tournament_id)
                .with_for_update()
            )
            close_task: asyncio.Task[httpx.Response] | None = None
            join_task: asyncio.Task[httpx.Response] | None = None
            try:
                with (
                    patch.object(
                        tournament_write_serialization,
                        "_lock_tournament",
                        side_effect=gated_dependency_lock,
                    ),
                    patch.object(
                        tournament_workflow,
                        "lock_tournament_for_workflow",
                        side_effect=gated_workflow_lock,
                    ),
                ):
                    close_task = asyncio.create_task(
                        organizer["client"].patch(
                            f"/api/v1/tournaments/{slug}/status",
                            json={"status": "registration_closed"},

                            headers=same_origin_request_headers(organizer["client"]),
                        )
                    )
                    await asyncio.wait_for(close_lock_called.wait(), timeout=5)
                    await blocker.commit()
                    await asyncio.wait_for(close_lock_acquired.wait(), timeout=5)
                    # The close transaction now owns Tournament.  Start the
                    # join only after that ownership is observed, making the
                    # winner deterministic rather than relying on lock waiter
                    # ordering.
                    join_task = asyncio.create_task(self._join(player, slug))
                    await asyncio.wait_for(join_lock_called.wait(), timeout=5)
                    close_release.set()
                    close_response, join_response = await asyncio.wait_for(
                        asyncio.gather(close_task, join_task),
                        timeout=5,
                    )
            finally:
                close_release.set()
                pending_tasks = [
                    task
                    for task in (close_task, join_task)
                    if task is not None and not task.done()
                ]
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)

        self.assertEqual(close_response.status_code, 200, close_response.text)
        self.assertEqual(join_response.status_code, 409, join_response.text)
        self.assertEqual(await self._participant_count(slug), 0)
        with self.subTest("private admission reads rank after waiting for the actor"):
            await self._check_ranked_join_after_actor_wait(organizer, player)

    async def _check_ranked_join_after_actor_wait(self, organizer: dict, player: dict) -> None:
        slug, tournament_id = await self._seed_tournament(
            organizer_user_id=organizer["user_id"], suffix="actor-wait",
            visibility="invite_only", max_participants=2,
        )
        user_id = player["user_id"]
        code = uuid4().hex[:24].upper()
        async with session_factory()() as db:
            tournament = await db.get(Tournament, tournament_id)
            tournament.allowed_ranks = ["Oracle"]
            db.add(TournamentInvite(tournament_id=tournament_id, code=code))
            await db.merge(DeadlockProfile(
                user_id=user_id, rank="Oracle", subrank=3, playtime="1001-1500",
                roles=["Carry"], pool=["Abrams"],
            ))
            await db.commit()

        legacy_code = f"{code[:12]}-{code[12:]}".lower()

        async def join(invite: str = legacy_code) -> httpx.Response:
            return await player["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo", "invite_code": invite},
                headers={
                    **same_origin_request_headers(player["client"]),
                    "Idempotency-Key": "private-actor-wait",
                },
            )

        # A supplied body may exceed the stored VARCHAR(24) length. Never
        # truncate an extra character into a successful legacy code match.
        self._assert_status(await join(code + "X"), 403)
        async with session_factory()() as blocker:
            await blocker.get(User, user_id, with_for_update=True)
            profile = await blocker.get(DeadlockProfile, user_id)
            profile.rank = "Phantom"
            await blocker.flush()
            task = asyncio.create_task(join())
            try:
                # Observe the actual row-lock wait before committing the new
                # rank, so a pre-lock rank snapshot would wrongly admit it.
                async with asyncio.timeout(5):
                    while not await blocker.scalar(text("""
                        SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted
                            AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))
                    """)):
                        if task.done():
                            self.fail(f"join never waited for actor: {(await task).status_code}")
                        await asyncio.sleep(0.01)
                    await blocker.commit()
                    rejected = await task
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self.assertIn("outside", self._assert_status(rejected, 409)["detail"])
            self.assertEqual(await self._participant_count(slug), 0)
            profile.rank = "Oracle"
            await blocker.commit()

        stages = []

        def capture(_conn, _cursor, statement, *_args):
            sql = " ".join(statement.lower().split())
            if "from platform.users" in sql and "for update" in sql:
                stages.append("preflight+actor" if "existing_participant_status" in sql else "actor")
            elif "from platform.tournament_invites" in sql and "revoked_at" in sql:
                stages.append("invite+rank" if "deadlock_profiles.rank" in sql else "invite")
            elif sql.startswith("select platform.deadlock_profiles.rank"):
                stages.append("rank")
            elif "insert into platform.tournament_participants " in sql:
                fused = "update platform.tournament_participant_slots" in sql
                stages.append("insert+slot" if fused else "insert")
            elif sql.startswith("update platform.tournament_participant_slots"):
                stages.append("slot")

        sync_engine = engine().sync_engine
        event.listen(sync_engine, "before_cursor_execute", capture)
        try:
            joined = self._assert_status(await join(), 201)
            self.assertEqual(stages, ["preflight+actor", "invite+rank", "insert+slot"])
            stages.clear()
            self.assertEqual(self._assert_status(await join(), 201), joined)
            self.assertEqual(stages, ["preflight+actor"])
        finally:
            event.remove(sync_engine, "before_cursor_execute", capture)
            await tournament_profile_access.delete_tournament_profile_access_state(slug)

        async with session_factory()() as db:
            tournament = await db.get(Tournament, tournament_id, with_for_update=True)
            self.assertEqual(tournament.profile_access_generation, 1)
            self.assertEqual(await db.scalar(
                select(TournamentInvite.use_count).where(TournamentInvite.tournament_id == tournament_id)
            ), 0)
            self.assertEqual(await db.scalar(
                select(TournamentParticipantSlot.slot_number)
                .where(TournamentParticipantSlot.participant_id == joined["id"])
            ), 1)
            # A duplicate direct insert must leave the second slot unlocked,
            # even before the writer rolls back.
            with self.assertRaisesRegex(TournamentWorkflowError, "already registered"):
                await tournament_routes.create_participant(
                    db, tournament=tournament, user=await db.get(User, user_id),
                    entry_type="solo", team_name=None,
                )
            async with session_factory()() as probe:
                self.assertEqual(await probe.scalar(
                    select(TournamentParticipantSlot.slot_number)
                    .where(
                        TournamentParticipantSlot.tournament_id == tournament_id,
                        TournamentParticipantSlot.participant_id.is_(None),
                    )
                    .with_for_update(nowait=True)
                ), 2)

    async def test_join_profile_access_cache_uses_db_generation_cas_and_leave_rejects_stale_delta(
        self,
    ) -> None:
        # Keep the real Secure cookie and Origin/CSRF contract while exercising
        # the production ASGI route, PostgreSQL trigger, and Redis Lua scripts.
        self.base_url = "https://testserver"
        organizer = await self._register_user("profile-cas-organizer")
        player = await self._register_user("profile-cas-player")
        for account in (organizer, player):
            token = account["client"].cookies.get(csrf_cookie_name(get_settings()))
            self.assertIsNotNone(token, "registration should issue a CSRF cookie")

        slug, tournament_id = await self._seed_tournament(
            organizer_user_id=organizer["user_id"],
            suffix="profile-cas",
            status="registration_open",
            max_participants=1,
        )
        await tournament_profile_access.delete_tournament_profile_access_state(slug)
        try:
            async with session_factory()() as db_session:
                initial_generation = await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == tournament_id
                    )
                )
            self.assertEqual(initial_generation, 0)

            initial_state = await tournament_profile_access.refresh_tournament_profile_access_state(
                slug
            )
            self.assertIsNotNone(initial_state)
            self.assertEqual(initial_state.profile_access_generation, 0)
            self.assertEqual(initial_state.viewer_user_ids, frozenset())

            redis = redis_client(decode_responses=False)
            try:
                warmed = json.loads(
                    await redis.get(tournament_profile_access.profile_access_key(slug))
                )
                self.assertEqual(warmed["profile_access_generation"], 0)
                self.assertEqual(warmed["viewer_count"], 0)
                self.assertEqual(warmed["roster_count"], 0)
            finally:
                await redis.aclose()

            async def keyed_join() -> httpx.Response:
                return await player["client"].post(
                    f"/api/v1/tournaments/{slug}/join",
                    json={"entry_type": "solo"},
                    headers={
                        **same_origin_request_headers(player["client"]),
                        "Idempotency-Key": "profile-cas-join",
                    },
                )

            # The last slot is visible to preflight but locked by another
            # transaction. Neither the insert nor the key may survive the miss.
            async with session_factory()() as blocker:
                slot_id = await blocker.scalar(
                    select(TournamentParticipantSlot.id)
                    .where(TournamentParticipantSlot.tournament_id == tournament_id)
                    .with_for_update()
                )
                self.assertIsNotNone(slot_id)
                self._assert_status(await asyncio.wait_for(keyed_join(), timeout=5), 409)
            self.assertEqual(await self._participant_count(slug), 0)

            with (
                patch.object(
                    tournament_profile_access,
                    "build_tournament_profile_access_state",
                    wraps=tournament_profile_access.build_tournament_profile_access_state,
                ) as full_builder,
                patch.object(
                    tournament_routes, "lock_user_for_participation",
                    wraps=tournament_routes.lock_user_for_participation,
                ) as user_lock,
                patch.object(
                    tournament_routes, "participant_join_preflight",
                    wraps=tournament_routes.participant_join_preflight,
                ) as preflight,
            ):
                joined = await keyed_join()
            self.assertEqual(joined.status_code, 201, joined.text)
            user_lock.assert_not_awaited()
            preflight.assert_awaited_once()
            full_builder.assert_not_awaited()
            self.assertEqual(self._assert_status(await keyed_join(), 201), joined.json())

            async with session_factory()() as db_session:
                self.assertEqual(
                    await db_session.scalar(
                        select(TournamentParticipantSlot.participant_id)
                        .where(TournamentParticipantSlot.id == slot_id)
                    ),
                    joined.json()["id"],
                )
                joined_generation = await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == tournament_id
                    )
                )
            self.assertEqual(joined_generation, 1)
            redis = redis_client(decode_responses=False)
            try:
                joined_access = json.loads(
                    await redis.get(tournament_profile_access.profile_access_key(slug))
                )
                self.assertEqual(joined_access["profile_access_generation"], 1)
                self.assertEqual(joined_access["viewer_count"], 1)
                self.assertEqual(
                    await redis.sismember(
                        tournament_profile_access.profile_viewers_key(slug),
                        player["user_id"],
                    ),
                    1,
                )
            finally:
                await redis.aclose()

            left = await player["client"].delete(f"/api/v1/tournaments/{slug}/join", headers=same_origin_request_headers(player["client"]))
            self.assertEqual(left.status_code, 204, left.text)
            async with session_factory()() as db_session:
                left_generation = await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == tournament_id
                    )
                )
            self.assertEqual(left_generation, 2)

            # An out-of-order join callback from generation zero must not
            # re-add a participant after the leave trigger/rebuild advanced
            # both DB and cache to generation two.
            accepted = await tournament_profile_access.add_joined_tournament_profile_viewer(
                slug,
                str(player["user_id"]),
                expected_generation=0,
            )
            self.assertFalse(accepted)
            redis = redis_client(decode_responses=False)
            try:
                current_access = json.loads(
                    await redis.get(tournament_profile_access.profile_access_key(slug))
                )
                self.assertEqual(current_access["profile_access_generation"], 2)
                self.assertEqual(current_access["viewer_count"], 0)
                self.assertEqual(
                    await redis.sismember(
                        tournament_profile_access.profile_viewers_key(slug),
                        player["user_id"],
                    ),
                    0,
                )
            finally:
                await redis.aclose()
        finally:
            await tournament_profile_access.delete_tournament_profile_access_state(slug)

        with self.subTest("first unkeyed organizer join claims exactly one of fourteen slots"):
            await self._check_first_organizer_join(organizer)

    async def _check_first_organizer_join(self, organizer: dict) -> None:
        tournament, _ = await self._create_open_private_tournament(
            organizer, "owner", max_participants=14,
        )
        slug = tournament["slug"]
        try:
            joined = self._assert_status(await self._join(organizer, slug), 201)
            self.assertEqual(joined["user_id"], organizer["user_id"])
            duplicate = self._assert_status(await self._join(organizer, slug), 409)
            self.assertIn("already registered", duplicate["detail"])
            self.assertEqual(await self._participant_count(slug), 1)
            async with session_factory()() as db:
                self.assertEqual(await db.scalar(
                    select(Tournament.profile_access_generation).where(Tournament.id == tournament["id"])
                ), 1)
                slots = await db.scalars(
                    select(TournamentParticipantSlot.participant_id)
                    .where(TournamentParticipantSlot.tournament_id == tournament["id"])
                    .order_by(TournamentParticipantSlot.slot_number)
                )
                self.assertEqual(slots.all(), [joined["id"]] + [None] * 13)
        finally:
            await tournament_profile_access.delete_tournament_profile_access_state(slug)

    async def test_leave_waits_for_close_and_serializes_after_registration_closes(
        self,
    ) -> None:
        organizer = await self._register_user("leave-close-organizer")
        player = await self._register_user("leave-close-player")
        slug, tournament_id = await self._seed_tournament(
            organizer_user_id=organizer["user_id"],
            suffix="leave-close",
            status="registration_open",
        )
        joined = await self._join(player, slug)
        self.assertEqual(joined.status_code, 201, joined.text)

        close_lock_called = asyncio.Event()
        close_lock_acquired = asyncio.Event()
        close_release = asyncio.Event()
        leave_lock_called = asyncio.Event()
        original_dependency_lock = tournament_write_serialization._lock_tournament
        original_workflow_lock = tournament_workflow.lock_tournament_for_workflow

        async def gated_dependency_lock(*args: Any, **kwargs: Any):
            if kwargs.get("slug") == slug:
                leave_lock_called.set()
            return await original_dependency_lock(*args, **kwargs)

        async def gated_workflow_lock(*args: Any, **kwargs: Any):
            close_lock_called.set()
            tournament = await original_workflow_lock(*args, **kwargs)
            close_lock_acquired.set()
            await close_release.wait()
            return tournament

        async with session_factory()() as blocker:
            await blocker.execute(
                select(Tournament.id)
                .where(Tournament.id == tournament_id)
                .with_for_update()
            )
            close_task: asyncio.Task[httpx.Response] | None = None
            leave_task: asyncio.Task[httpx.Response] | None = None
            try:
                with (
                    patch.object(
                        tournament_write_serialization,
                        "_lock_tournament",
                        side_effect=gated_dependency_lock,
                    ),
                    patch.object(
                        tournament_workflow,
                        "lock_tournament_for_workflow",
                        side_effect=gated_workflow_lock,
                    ),
                ):
                    close_task = asyncio.create_task(
                        organizer["client"].patch(
                            f"/api/v1/tournaments/{slug}/status",
                            json={"status": "registration_closed"},

                            headers=same_origin_request_headers(organizer["client"]),
                        )
                    )
                    await asyncio.wait_for(close_lock_called.wait(), timeout=5)
                    await blocker.commit()
                    await asyncio.wait_for(close_lock_acquired.wait(), timeout=5)
                    leave_task = asyncio.create_task(
                        player["client"].delete(f"/api/v1/tournaments/{slug}/join", headers=same_origin_request_headers(player["client"]))
                    )
                    await asyncio.wait_for(leave_lock_called.wait(), timeout=5)
                    close_release.set()
                    close_response, leave_response = await asyncio.wait_for(
                        asyncio.gather(close_task, leave_task),
                        timeout=5,
                    )
            finally:
                close_release.set()
                pending_tasks = [
                    task
                    for task in (close_task, leave_task)
                    if task is not None and not task.done()
                ]
                if pending_tasks:
                    await asyncio.gather(*pending_tasks, return_exceptions=True)

        self.assertEqual(close_response.status_code, 200, close_response.text)
        # Leaving remains an allowed withdrawal after registration closes, but
        # it must linearize after the close rather than racing its stale read.
        self.assertEqual(leave_response.status_code, 204, leave_response.text)
        self.assertEqual(await self._participant_count(slug), 0)

    async def test_join_waits_for_roster_close_and_lock_without_late_membership(self) -> None:
        organizer = await self._register_user("join-roster-organizer")
        player = await self._register_user("join-roster-player")
        slug, tournament_id, run_id = await self._seed_published_roster(
            organizer_user_id=organizer["user_id"],
            suffix="join-roster",
        )
        roster_acquired = asyncio.Event()
        roster_release = asyncio.Event()
        join_lock_called = asyncio.Event()
        original_dependency_lock = tournament_write_serialization._lock_tournament

        async def gated_dependency_lock(*args: Any, **kwargs: Any):
            if kwargs.get("slug") == slug:
                join_lock_called.set()
            return await original_dependency_lock(*args, **kwargs)

        roster_task = asyncio.create_task(
            self._close_and_lock_roster(
                tournament_id=tournament_id,
                run_id=run_id,
                acquired=roster_acquired,
                release=roster_release,
            )
        )
        try:
            await asyncio.wait_for(roster_acquired.wait(), timeout=5)
            with patch.object(
                tournament_write_serialization,
                "_lock_tournament",
                side_effect=gated_dependency_lock,
            ):
                join_task = asyncio.create_task(self._join(player, slug))
                await asyncio.wait_for(join_lock_called.wait(), timeout=5)
                roster_release.set()
                join_response, _ = await asyncio.wait_for(
                    asyncio.gather(join_task, roster_task),
                    timeout=5,
                )
        finally:
            roster_release.set()
            await asyncio.gather(roster_task, return_exceptions=True)

        self.assertEqual(join_response.status_code, 409, join_response.text)
        self.assertEqual(await self._participant_count(slug), 0)
        async with session_factory()() as db_session:
            persisted_run = await db_session.get(
                TournamentDeadlockAssignmentRun,
                run_id,
            )
            persisted_tournament = await db_session.get(Tournament, tournament_id)
        self.assertIsNotNone(persisted_run)
        self.assertEqual(persisted_run.status, "locked")
        self.assertIsNotNone(persisted_tournament)
        self.assertEqual(persisted_tournament.status, "registration_closed")

    async def test_leave_waits_for_roster_close_and_lock_without_losing_membership(self) -> None:
        organizer = await self._register_user("leave-roster-organizer")
        player = await self._register_user("leave-roster-player")
        slug, tournament_id, run_id = await self._seed_published_roster(
            organizer_user_id=organizer["user_id"],
            suffix="leave-roster",
        )
        joined = await self._join(player, slug)
        self.assertEqual(joined.status_code, 201, joined.text)

        roster_acquired = asyncio.Event()
        roster_release = asyncio.Event()
        leave_lock_called = asyncio.Event()
        original_dependency_lock = tournament_write_serialization._lock_tournament

        async def gated_dependency_lock(*args: Any, **kwargs: Any):
            if kwargs.get("slug") == slug:
                leave_lock_called.set()
            return await original_dependency_lock(*args, **kwargs)

        roster_task = asyncio.create_task(
            self._close_and_lock_roster(
                tournament_id=tournament_id,
                run_id=run_id,
                acquired=roster_acquired,
                release=roster_release,
            )
        )
        try:
            await asyncio.wait_for(roster_acquired.wait(), timeout=5)
            with patch.object(
                tournament_write_serialization,
                "_lock_tournament",
                side_effect=gated_dependency_lock,
            ):
                leave_task = asyncio.create_task(
                    player["client"].delete(f"/api/v1/tournaments/{slug}/join", headers=same_origin_request_headers(player["client"]))
                )
                await asyncio.wait_for(leave_lock_called.wait(), timeout=5)
                roster_release.set()
                leave_response, _ = await asyncio.wait_for(
                    asyncio.gather(leave_task, roster_task),
                    timeout=5,
                )
        finally:
            roster_release.set()
            await asyncio.gather(roster_task, return_exceptions=True)

        self.assertEqual(leave_response.status_code, 409, leave_response.text)
        self.assertEqual(await self._participant_count(slug), 1)
        async with session_factory()() as db_session:
            participant = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.tournament_id == tournament_id,
                    TournamentParticipant.user_id == player["user_id"],
                )
            )
        self.assertIsNotNone(participant)
        self.assertEqual(participant.status, "registered")

    async def test_concurrent_invite_claims_are_read_only(self) -> None:
        organizer = await self._register_user("invite-organizer")
        player_a = await self._register_user("invite-a")
        player_b = await self._register_user("invite-b")
        tournament, _automatic_invite = await self._create_open_private_tournament(
            organizer,
            "ir",
        )
        invite = await self._create_invite(
            organizer,
            tournament["slug"],
            max_uses=1,
        )

        async with session_factory()() as blocker:
            invite_id = await blocker.scalar(
                select(TournamentInvite.id).where(
                    TournamentInvite.code == invite["code"]
                )
            )
            self.assertIsNotNone(invite_id)
            await asyncio.wait_for(
                blocker.execute(
                    text(
                        "LOCK TABLE platform.tournament_invites "
                        "IN ACCESS EXCLUSIVE MODE"
                    )
                ),
                timeout=5.0,
            )

            query_boundary = asyncio.Event()
            invite_query_count = 0
            invite_query_completed = 0
            original_scalar = AsyncSession.scalar

            async def observe_invite_query(
                session: AsyncSession,
                statement: object,
                *args: object,
                **kwargs: object,
            ) -> object:
                nonlocal invite_query_completed, invite_query_count
                if "tournament_invites" in str(statement):
                    invite_query_count += 1
                    if invite_query_count == 2:
                        query_boundary.set()
                result = await original_scalar(session, statement, *args, **kwargs)
                if "tournament_invites" in str(statement):
                    invite_query_completed += 1
                return result

            tasks: list[asyncio.Task[httpx.Response]] = []
            responses: tuple[httpx.Response, httpx.Response]
            try:
                # The policy dependency's scalar SELECT is the first actual
                # database query for each claim.  The ACCESS EXCLUSIVE lock
                # makes both requests wait at that boundary, so coroutine
                # scheduling cannot produce a false concurrency proof.
                with patch.object(AsyncSession, "scalar", new=observe_invite_query):
                    tasks = [
                        asyncio.create_task(
                            self._claim_invite(player_a, invite["code"])
                        ),
                        asyncio.create_task(
                            self._claim_invite(player_b, invite["code"])
                        ),
                    ]
                    try:
                        await asyncio.wait_for(query_boundary.wait(), timeout=5.0)
                        self.assertEqual(invite_query_count, 2)
                        self.assertEqual(invite_query_completed, 0)
                        self.assertTrue(
                            all(not task.done() for task in tasks),
                            "both invite requests must remain blocked before lock release",
                        )
                        await asyncio.wait_for(blocker.commit(), timeout=5.0)
                        responses = await asyncio.wait_for(
                            asyncio.gather(*tasks),
                            timeout=5.0,
                        )
                    finally:
                        if blocker.in_transaction():
                            await blocker.rollback()
                        for task in tasks:
                            if not task.done():
                                task.cancel()
                        if tasks:
                            await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                if blocker.in_transaction():
                    await blocker.rollback()

        self.assertEqual(
            sorted(response.status_code for response in responses),
            [201, 201],
            [response.text for response in responses],
        )

        async with session_factory()() as db_session:
            stored_invite = await db_session.scalar(
                select(TournamentInvite).where(TournamentInvite.id == invite_id)
            )
            self.assertIsNotNone(stored_invite)
            self.assertEqual(stored_invite.use_count, 0)
            participant_count = await db_session.scalar(
                select(func.count(TournamentParticipant.id)).where(
                    TournamentParticipant.tournament_id == tournament["id"]
                )
            )
            self.assertEqual(participant_count, 0)

    async def test_last_participant_slot_serializes_self_join_and_organizer_add(
        self,
    ) -> None:
        organizer = await self._register_user("capacity-organizer")
        self_joiner = await self._register_user("capacity-self")
        managed_player = await self._register_user("capacity-managed")
        tournament, invite = await self._create_open_private_tournament(
            organizer,
            "cr",
            max_participants=1,
        )
        slug = tournament["slug"]
        self._assert_status(
            await self._claim_invite(self_joiner, invite["code"]),
            201,
        )
        managed_invite = await self._create_invite(organizer, slug)
        self._assert_status(
            await self._claim_invite(managed_player, managed_invite["code"]),
            201,
        )

        async with session_factory()() as blocker:
            await blocker.execute(
                select(Tournament.id)
                .where(Tournament.id == tournament["id"])
                .with_for_update()
            )
            await blocker.execute(
                text("LOCK TABLE platform.tournament_participants IN SHARE MODE")
            )

            lock_entered = asyncio.Event()
            lock_entry_count = 0
            lock_return_count = 0
            original_lock = tournament_write_serialization._lock_tournament

            async def observe_lock(*args: Any, **kwargs: Any):
                nonlocal lock_entry_count, lock_return_count
                target = kwargs.get("slug") == slug or str(
                    kwargs.get("tournament_id")
                ) == str(tournament["id"])
                if target:
                    lock_entry_count += 1
                    if lock_entry_count == 2:
                        lock_entered.set()
                result = await original_lock(*args, **kwargs)
                if target:
                    lock_return_count += 1
                return result

            tasks = [
                asyncio.create_task(self._join(self_joiner, slug, invite["code"])),
                asyncio.create_task(
                    organizer["client"].post(
                        f"/api/v1/tournaments/{slug}/participants/manage",
                        json={
                            "user_email": managed_player["email"],
                            "entry_type": "solo",
                            "team_name": None,
                        },

                        headers=same_origin_request_headers(organizer["client"]),
                    )
                ),
            ]
            try:
                with patch.object(
                    tournament_write_serialization,
                    "_lock_tournament",
                    side_effect=observe_lock,
                ):
                    # Both requests must enter the real lock helper, but no
                    # helper may return while the blocker owns the row lock.
                    await asyncio.wait_for(lock_entered.wait(), timeout=5)
                    self.assertEqual(lock_entry_count, 2)
                    self.assertEqual(lock_return_count, 0)
                    self.assertTrue(all(not task.done() for task in tasks))
                    await asyncio.wait_for(blocker.commit(), timeout=5)
                    responses = await asyncio.wait_for(
                        asyncio.gather(*tasks), timeout=5
                    )
                    self.assertEqual(lock_return_count, 2)
            finally:
                if blocker.in_transaction():
                    await asyncio.wait_for(blocker.rollback(), timeout=5)
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        self.assertEqual(
            sorted(response.status_code for response in responses),
            [201, 409],
            [response.text for response in responses],
        )

        async with session_factory()() as db_session:
            active_count = int(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentParticipant)
                    .where(
                        TournamentParticipant.tournament_id == tournament["id"],
                        TournamentParticipant.status.not_in(
                            INACTIVE_PARTICIPANT_STATUSES
                        ),
                    )
                )
                or 0
            )
            self.assertEqual(active_count, 1)

    async def test_inactive_participant_cannot_be_restored_over_capacity(self) -> None:
        organizer = await self._register_user("restore-organizer")
        player_a = await self._register_user("restore-a")
        player_b = await self._register_user("restore-b")
        tournament, invite_a = await self._create_open_private_tournament(
            organizer,
            "rc",
            max_participants=1,
        )
        slug = tournament["slug"]

        self._assert_status(await self._claim_invite(player_a, invite_a["code"]), 201)
        joined_a = self._assert_status(await self._join(player_a, slug, invite_a["code"]), 201)
        removed = await organizer["client"].delete(
            f"/api/v1/tournaments/{slug}/participants/{joined_a['id']}"
        ,
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(removed.status_code, 204, removed.text)

        invite_b = await self._create_invite(organizer, slug)
        self._assert_status(await self._claim_invite(player_b, invite_b["code"]), 201)
        self._assert_status(await self._join(player_b, slug, invite_b["code"]), 201)

        restore = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/participants/{joined_a['id']}/moderation",
            json={
                "status": "registered",
                "moderation_note": "Capacity regression.",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(restore.status_code, 409, restore.text)
        self.assertIn("participant limit", restore.json()["detail"].lower())

        async with session_factory()() as db_session:
            restored_status = await db_session.scalar(
                select(TournamentParticipant.status).where(
                    TournamentParticipant.id == joined_a["id"]
                )
            )
            self.assertEqual(restored_status, "disqualified")
            active_count = int(
                await db_session.scalar(
                    select(func.count())
                    .select_from(TournamentParticipant)
                    .where(
                        TournamentParticipant.tournament_id == tournament["id"],
                        TournamentParticipant.status.not_in(
                            INACTIVE_PARTICIPANT_STATUSES
                        ),
                    )
                )
                or 0
            )
            self.assertEqual(active_count, 1)


if __name__ == "__main__":
    unittest.main()
