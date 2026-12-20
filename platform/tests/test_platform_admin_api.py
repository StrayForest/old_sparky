from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, event, func, or_, select, text, update

from apps.platform_api.app.main import create_app
from apps.platform_api.app.services.tournament_teams import (
    materialize_assignment_run_teams,
)
from python_packages.platform_infra.csrf import csrf_cookie_name
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.db import dispose_engine, engine, session_factory
from python_packages.platform_infra.models import (
    AdminTournamentTestFixture,
    AdminTournamentTestPlayer,
    AuditLog,
    DeadlockProfile,
    MediaAsset,
    PreprodTestRun,
    Role,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentInvite,
    TournamentMatch,
    TournamentParticipant,
    TournamentTeam,
    TournamentTeamMember,
    User,
    UserRole,
    UserSession,
)
from tests.platform_async_case import (
    PlatformIsolatedAsyncioTestCase,
    next_test_asgi_peer,
    same_origin_request_headers,
)
from tests.platform_integration_password import (
    INTEGRATION_PASSWORD,
    INTEGRATION_PASSWORD_HASH,
    patch_integration_registration_hash,
)


class PlatformAdminApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-admin-{uuid4().hex[:8]}"
        self.base_url = "https://testserver"
        self.use_distinct_fixture_client_ips = False
        self.fixture_client_ip_index = 1
        self.app = create_app()
        self.clients = AsyncExitStack()
        await self._cleanup_test_data()

    async def asyncTearDown(self) -> None:
        await self.clients.aclose()
        await self._cleanup_test_data()
        await dispose_engine()

    async def _cleanup_test_data(self) -> None:
        async with session_factory()() as db_session:
            fixture_rows = (await db_session.execute(
                select(AdminTournamentTestFixture.id, AdminTournamentTestFixture.tournament_id)
                .join(Tournament, Tournament.id == AdminTournamentTestFixture.tournament_id)
                .where(Tournament.name.like(f"%{self.prefix}%"))
            )).all()
            fixture_ids = [row.id for row in fixture_rows]
            fixture_tournament_ids = [row.tournament_id for row in fixture_rows]
            fixture_user_ids = list((await db_session.scalars(
                select(AdminTournamentTestPlayer.user_id).where(
                    AdminTournamentTestPlayer.fixture_id.in_(fixture_ids or ["-"])
                )
            )).all())
            user_ids = list(
                (
                    await db_session.scalars(
                        select(User.id).where(
                            or_(
                                User.email.like(f"{self.prefix}-%"),
                                User.display_name.like(f"{self.prefix}-%"),
                            )
                        )
                    )
                ).all()
            )
            if user_ids:
                await db_session.execute(
                    delete(AuditLog).where(
                        or_(
                            AuditLog.actor_user_id.in_(user_ids),
                            AuditLog.subject_id.in_(user_ids),
                        )
                    )
                )
                await db_session.execute(
                    delete(MediaAsset).where(MediaAsset.owner_user_id.in_(user_ids))
                )
            await db_session.execute(delete(Tournament).where(Tournament.slug.like(f"{self.prefix}%")))
            if fixture_tournament_ids:
                await db_session.execute(delete(Tournament).where(Tournament.id.in_(fixture_tournament_ids)))
            await db_session.execute(delete(PreprodTestRun).where(PreprodTestRun.marker.like(f"{self.prefix}%")))
            all_user_ids = set(user_ids) | set(fixture_user_ids)
            if all_user_ids:
                await db_session.execute(delete(User).where(User.id.in_(all_user_ids)))
            await db_session.commit()

    async def _new_client(self) -> httpx.AsyncClient:
        transport_kwargs = {}
        if self.use_distinct_fixture_client_ips:
            if self.fixture_client_ip_index > 6:
                raise AssertionError("admin-delete fixture exhausted its synthetic client IPs")
            transport_kwargs["client"] = (
                f"127.0.0.{self.fixture_client_ip_index}",
                12345,
            )
            self.fixture_client_ip_index += 1
        else:
            transport_kwargs["client"] = next_test_asgi_peer()
        return await self.clients.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, **transport_kwargs),
                base_url=self.base_url,
            )
        )

    def _assert_status(self, response: httpx.Response, expected_status: int) -> dict:
        self.assertEqual(response.status_code, expected_status, response.text)
        if not response.content:
            return {}
        return response.json()

    async def _register_user(self, label: str) -> dict[str, object]:
        client = await self._new_client()
        email = f"{self.prefix}-{label}@example.com"
        display_name = f"test-{label}"[:15]
        with patch_integration_registration_hash():
            payload = self._assert_status(
                await client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": email,
                        "password": INTEGRATION_PASSWORD,
                        "display_name": display_name,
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

    async def test_integration_password_fixture_is_scoped_and_production_valid(self) -> None:
        """The fixture shortcut never replaces the production hash/verify path."""

        from apps.platform_api.app.api.routes import registration as registration_routes
        from python_packages.platform_infra import security

        original_registration_hash = registration_routes.hash_password
        self.assertIs(original_registration_hash, security.hash_password)
        stale_dispatcher = None

        with self.assertRaises(RuntimeError):
            with patch_integration_registration_hash():
                self.assertIsNot(registration_routes.hash_password, security.hash_password)
                self.assertEqual(
                    registration_routes.hash_password(INTEGRATION_PASSWORD),
                    INTEGRATION_PASSWORD_HASH,
                )
                with patch_integration_registration_hash():
                    self.assertEqual(
                        registration_routes.hash_password(INTEGRATION_PASSWORD),
                        INTEGRATION_PASSWORD_HASH,
                    )
                with self.assertRaises(AssertionError):
                    registration_routes.hash_password("a-different-password")
                stale_dispatcher = registration_routes.hash_password
                raise RuntimeError("exercise fixture dispatcher restoration")

        self.assertIs(registration_routes.hash_password, original_registration_hash)
        self.assertIs(registration_routes.hash_password, security.hash_password)
        self.assertIsNotNone(stale_dispatcher)
        stale_hash = stale_dispatcher(INTEGRATION_PASSWORD)
        self.assertNotEqual(stale_hash, INTEGRATION_PASSWORD_HASH)
        self.assertTrue(security.verify_password(INTEGRATION_PASSWORD, stale_hash))

        def external_hash(_password: str) -> str:
            return "external-test-symbol"

        with self.assertRaisesRegex(RuntimeError, "changed during fixture scope"):
            with patch_integration_registration_hash():
                registration_routes.hash_password = external_hash
        self.assertIs(registration_routes.hash_password, original_registration_hash)
        self.assertIs(registration_routes.hash_password, security.hash_password)
        self.assertTrue(
            security.verify_password(INTEGRATION_PASSWORD, INTEGRATION_PASSWORD_HASH)
        )
        self.assertFalse(
            security.verify_password("wrong-integration-password", INTEGRATION_PASSWORD_HASH)
        )

        # Keep one real production hash call in this contract so a future
        # fixture refactor cannot make the test pass with a fake verifier.
        generated_hash = security.hash_password(INTEGRATION_PASSWORD)
        self.assertTrue(security.verify_password(INTEGRATION_PASSWORD, generated_hash))

    async def test_integration_password_fixture_rejects_copied_context_worker(self) -> None:
        """A copied authorization context cannot shortcut a no-loop worker thread."""

        from contextvars import copy_context

        from apps.platform_api.app.api.routes import registration as registration_routes
        from python_packages.platform_infra import security

        original_registration_hash = registration_routes.hash_password

        with patch.object(
            security.password_hasher,
            "hash",
            wraps=security.password_hasher.hash,
        ) as production_hash:
            with patch_integration_registration_hash():
                fixed_hash = registration_routes.hash_password(INTEGRATION_PASSWORD)
                copied_context = copy_context()
                worker_hash = await asyncio.to_thread(
                    copied_context.run,
                    registration_routes.hash_password,
                    INTEGRATION_PASSWORD,
                )
            self.assertEqual(production_hash.call_count, 1)

        self.assertEqual(fixed_hash, INTEGRATION_PASSWORD_HASH)
        self.assertNotEqual(worker_hash, INTEGRATION_PASSWORD_HASH)
        self.assertTrue(security.verify_password(INTEGRATION_PASSWORD, worker_hash))
        self.assertIs(registration_routes.hash_password, original_registration_hash)

        def open_without_loop() -> bool:
            try:
                with patch_integration_registration_hash():
                    return False
            except RuntimeError:
                return True

        self.assertTrue(await asyncio.to_thread(open_without_loop))

    async def test_integration_password_dispatcher_is_task_local_under_concurrency(self) -> None:
        """A fixture task cannot shortcut a concurrent foreign registration."""

        from apps.platform_api.app.api.routes import registration as registration_routes
        from python_packages.platform_infra import security

        dispatcher_ready = asyncio.Event()
        overlap_ready = asyncio.Event()
        allow_patched_request = asyncio.Event()
        release_overlap = asyncio.Event()

        async def patched_request() -> str:
            with patch_integration_registration_hash():
                dispatcher_ready.set()
                await allow_patched_request.wait()
                return registration_routes.hash_password(INTEGRATION_PASSWORD)

        async def overlapping_fixture_request() -> str:
            await dispatcher_ready.wait()
            with patch_integration_registration_hash():
                overlap_dispatcher = registration_routes.hash_password
                overlap_ready.set()
                await release_overlap.wait()
                self.assertIs(registration_routes.hash_password, overlap_dispatcher)
                return registration_routes.hash_password(INTEGRATION_PASSWORD)

        async def unpatched_same_password_request() -> str:
            await dispatcher_ready.wait()
            await overlap_ready.wait()
            value = registration_routes.hash_password(INTEGRATION_PASSWORD)
            allow_patched_request.set()
            release_overlap.set()
            return value

        async def unpatched_different_password_request() -> str:
            await dispatcher_ready.wait()
            await overlap_ready.wait()
            return registration_routes.hash_password("concurrent-different-password")

        with patch.object(
            security.password_hasher,
            "hash",
            wraps=security.password_hasher.hash,
        ) as production_hash:
            (
                patched_hash,
                overlapping_hash,
                same_password_hash,
                different_password_hash,
            ) = await asyncio.gather(
                patched_request(),
                overlapping_fixture_request(),
                unpatched_same_password_request(),
                unpatched_different_password_request(),
            )

        self.assertEqual(patched_hash, INTEGRATION_PASSWORD_HASH)
        self.assertEqual(overlapping_hash, INTEGRATION_PASSWORD_HASH)
        self.assertNotEqual(same_password_hash, INTEGRATION_PASSWORD_HASH)
        self.assertNotEqual(different_password_hash, INTEGRATION_PASSWORD_HASH)
        self.assertEqual(production_hash.call_count, 2)
        self.assertTrue(security.verify_password(INTEGRATION_PASSWORD, same_password_hash))
        self.assertTrue(
            security.verify_password(
                "concurrent-different-password",
                different_password_hash,
            )
        )
        self.assertIs(registration_routes.hash_password, security.hash_password)

    async def _grant_role(self, user_id: str, role_slug: str) -> None:
        async with session_factory()() as db_session:
            role = await db_session.scalar(select(Role).where(Role.slug == role_slug))
            self.assertIsNotNone(role, f"Role {role_slug} is missing.")
            existing = await db_session.scalar(
                select(UserRole).where(
                    UserRole.user_id == user_id,
                    UserRole.role_id == role.id,
                )
            )
            if existing is None:
                db_session.add(UserRole(user_id=user_id, role_id=role.id))
                await db_session.commit()

    async def _lock_deadlock_roster(self, slug: str, organizer_user_id: str) -> None:
        now = datetime.now(UTC)
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(select(Tournament).where(Tournament.slug == slug))
            self.assertIsNotNone(tournament, f"Tournament {slug} is missing.")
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
            assignment_run = TournamentDeadlockAssignmentRun(
                tournament_id=tournament.id,
                source_captain_round_id=captain_round.id,
                source_ready_round_id=ready_round.id,
                created_by_user_id=organizer_user_id,
                status="locked",
                published_at=now,
                published_by_user_id=organizer_user_id,
                locked_at=now,
                locked_by_user_id=organizer_user_id,
                summary_text="Test locked Deadlock roster.",
                result_snapshot={"teams": [{"team_id": "1"}, {"team_id": "2"}]},
                candidate_pool_user_ids=[],
                leftover_user_ids=[],
            )
            db_session.add(assignment_run)
            await db_session.flush()
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=assignment_run,
                now=now,
            )
            await db_session.commit()

    async def test_admin_override_can_freeze_then_restore_organizer_match_control(self) -> None:
        organizer = await self._register_user("organizer")
        admin_user = await self._register_user("admin")
        await self._grant_role(admin_user["user_id"], "admin")

        forbidden_list = await organizer["client"].get("/api/v1/admin/tournaments")
        self.assertEqual(forbidden_list.status_code, 403, forbidden_list.text)
        self.assertIn("Admin role is required.", forbidden_list.json()["detail"])

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Manual admin intervention recovery checks",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament_payload["slug"]

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_deadlock_roster(slug, str(organizer["user_id"]))
        created_match = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Admin recovery opener",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 2",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        forced_completion = self._assert_status(
            await admin_user["client"].patch(
                f"/api/v1/admin/tournaments/{slug}",
                json={
                    "status": "completed",
                    "note": "Freeze organizer workflow while a disputed result is reviewed.",
                },
                headers=same_origin_request_headers(admin_user["client"]),
            ),
            200,
        )
        self.assertEqual(forced_completion["status"], "completed")
        self.assertEqual(forced_completion["match_count"], 1)
        self.assertEqual(forced_completion["latest_round_number"], 1)
        self.assertEqual(forced_completion["unfinished_match_count"], 1)
        self.assertEqual(forced_completion["completed_match_count"], 0)
        self.assertEqual(forced_completion["cancelled_match_count"], 0)
        self.assertIn("1 match(es) are still unresolved", forced_completion["admin_override_warning"])
        self.assertIn("Reopen the tournament to in_progress", forced_completion["admin_recovery_hint"])

        frozen_match_update = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{created_match['id']}/status",
            json={"status": "live"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_match_update.status_code, 409, frozen_match_update.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_match_update.json()["detail"],
        )

        admin_listing = self._assert_status(
            await admin_user["client"].get("/api/v1/admin/tournaments"),
            200,
        )
        listed_tournament = next(
            tournament for tournament in admin_listing if tournament["slug"] == slug
        )
        self.assertEqual(listed_tournament["match_count"], 1)
        self.assertEqual(listed_tournament["latest_round_number"], 1)
        self.assertEqual(listed_tournament["unfinished_match_count"], 1)
        self.assertIn("Reopen the tournament to in_progress", listed_tournament["admin_recovery_hint"])
        self.assertIn("unfinished_matches", listed_tournament["attention_reasons"])
        self.assertEqual(listed_tournament["attention_severity"], "critical")

        filtered_response = await admin_user["client"].get(
            "/api/v1/admin/tournaments",
            params={
                "search": slug,
                "status": "completed",
                "visibility": "invite_only",
                "attention": "true",
                "limit": 1,
                "offset": 0,
            },
        )
        filtered_listing = self._assert_status(filtered_response, 200)
        self.assertEqual([row["slug"] for row in filtered_listing], [slug])
        self.assertEqual(filtered_response.headers["X-Total-Count"], "1")
        self.assertEqual(filtered_response.headers["X-Limit"], "1")
        self.assertEqual(filtered_response.headers["X-Offset"], "0")
        self.assertEqual(filtered_response.headers["X-Has-More"], "false")

        overview = self._assert_status(
            await admin_user["client"].get("/api/v1/admin/overview"),
            200,
        )
        self.assertGreaterEqual(overview["tournaments_attention_total"], 1)
        analytics = overview["analytics"]
        self.assertGreaterEqual(analytics["tournaments_critical_attention_total"], 1)
        self.assertEqual(analytics["users_total"], overview["users_total"])
        self.assertEqual(analytics["tournaments_total"], overview["tournaments_total"])
        self.assertGreaterEqual(analytics["matches_total"], 1)
        self.assertGreaterEqual(analytics["completed_matches"], 0)
        self.assertEqual(len(analytics["activity"]), 14)
        self.assertTrue(any(
            bucket["key"] == "completed"
            for bucket in analytics["tournament_status_distribution"]
        ))

        reopened = self._assert_status(
            await admin_user["client"].patch(
                f"/api/v1/admin/tournaments/{slug}",
                json={
                    "status": "in_progress",
                    "note": "Return organizer control after dispute review completes.",
                },
                headers=same_origin_request_headers(admin_user["client"]),
            ),
            200,
        )
        self.assertEqual(reopened["status"], "in_progress")
        self.assertEqual(reopened["unfinished_match_count"], 1)
        self.assertIn("Organizer-side match reporting", reopened["admin_recovery_hint"])

        live_match = self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{created_match['id']}/status",
                json={"status": "live"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(live_match["status"], "live")

        completed_match = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{created_match['id']}/report",
                json={
                    "home_score": 2,
                    "away_score": 0,
                    "note": "Organizer control restored after admin reopen.",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(completed_match["status"], "completed")
        self.assertEqual(completed_match["winner_side"], "home")

    async def test_admin_tournament_filters_apply_before_pagination(self) -> None:
        organizer = await self._register_user("filter-organizer")
        admin_user = await self._register_user("filter-admin")
        await self._grant_role(admin_user["user_id"], "admin")

        async with session_factory()() as db_session:
            db_session.add_all([
                Tournament(
                    slug=f"{self.prefix}-public",
                    name="Admin Public Cup",
                    visibility="public",
                    status="registration_closed",
                    format_slug="solo",
                    organizer_user_id=str(organizer["user_id"]),
                ),
                Tournament(
                    slug=f"{self.prefix}-target",
                    name="Admin Target Invitational",
                    visibility="invite_only",
                    status="registration_closed",
                    format_slug="solo",
                    organizer_user_id=str(organizer["user_id"]),
                ),
                Tournament(
                    slug=f"{self.prefix}-completed",
                    name="Admin Completed Cup",
                    visibility="public",
                    status="completed",
                    format_slug="solo",
                    organizer_user_id=str(organizer["user_id"]),
                ),
            ])
            await db_session.commit()

        search_response = await admin_user["client"].get(
            "/api/v1/admin/tournaments",
            params={"search": "Target Invitational", "limit": 1, "offset": 0},
        )
        search_rows = self._assert_status(search_response, 200)
        self.assertEqual(search_response.headers["X-Total-Count"], "1")
        self.assertEqual([row["slug"] for row in search_rows], [f"{self.prefix}-target"])

        filtered_response = await admin_user["client"].get(
            "/api/v1/admin/tournaments",
            params={
                "search": self.prefix,
                "status": "registration_closed",
                "visibility": "invite_only",
                "attention": "true",
                "limit": 1,
                "offset": 0,
            },
        )
        filtered_rows = self._assert_status(filtered_response, 200)
        self.assertEqual(filtered_response.headers["X-Total-Count"], "1")
        self.assertEqual([row["slug"] for row in filtered_rows], [f"{self.prefix}-target"])
        self.assertEqual(filtered_rows[0]["attention_reasons"], ["invite_only_visibility"])
        self.assertEqual(filtered_rows[0]["attention_severity"], "informational")

        attention_rows = self._assert_status(
            await admin_user["client"].get(
                "/api/v1/admin/tournaments",
                params={"search": self.prefix, "attention": "true", "limit": 3},
            ),
            200,
        )
        severities = [row["attention_severity"] for row in attention_rows]
        self.assertIn("critical", severities)
        self.assertIn("informational", severities)
        self.assertEqual(severities[0], "critical")
        self.assertEqual(severities[-1], "informational")

        overview = self._assert_status(
            await admin_user["client"].get("/api/v1/admin/overview"),
            200,
        )
        self.assertGreaterEqual(overview["tournaments_total"], 3)
        self.assertGreaterEqual(overview["tournaments_attention_total"], 1)

        invalid_status = await admin_user["client"].get(
            "/api/v1/admin/tournaments",
            params={"status": "draft"},
        )
        self.assertEqual(invalid_status.status_code, 422, invalid_status.text)

    async def test_admin_overview_exposes_rank_and_activity_analytics(self) -> None:
        organizer = await self._register_user("analytics-organizer")
        player_one = await self._register_user("analytics-player-one")
        player_two = await self._register_user("analytics-player-two")
        admin_user = await self._register_user("analytics-admin")
        await self._grant_role(admin_user["user_id"], "admin")

        async with session_factory()() as db_session:
            tournament = Tournament(
                slug=f"{self.prefix}-analytics",
                name="Admin analytics fixture",
                visibility="public",
                status="registration_closed",
                format_slug="solo",
                organizer_user_id=organizer["user_id"],
            )
            db_session.add(tournament)
            await db_session.flush()
            db_session.add_all(
                [
                    TournamentParticipant(
                        tournament_id=tournament.id,
                        user_id=player_one["user_id"],
                        status="registered",
                        entry_type="solo",
                    ),
                    TournamentParticipant(
                        tournament_id=tournament.id,
                        user_id=player_two["user_id"],
                        status="withdrawn",
                        entry_type="solo",
                    ),
                    DeadlockProfile(
                        user_id=player_one["user_id"],
                        rank="Oracle",
                        subrank=2,
                        playtime="1001-1500",
                        roles=["Carry"],
                        pool=["Abrams"],
                        captain_priority="neutral",
                    ),
                    DeadlockProfile(
                        user_id=player_two["user_id"],
                        rank="Phantom",
                        subrank=3,
                        playtime="501-1000",
                        roles=["Support"],
                        pool=["Ivy"],
                        captain_priority="neutral",
                    ),
                ]
            )
            await db_session.commit()

        response = await admin_user["client"].get("/api/v1/admin/overview")
        overview = self._assert_status(response, 200)
        analytics = overview["analytics"]
        rank_counts = {item["key"]: item["count"] for item in analytics["rank_distribution"]}
        active_rank_counts = {
            item["key"]: item["count"]
            for item in analytics["active_participant_rank_distribution"]
        }
        self.assertGreaterEqual(rank_counts.get("Oracle", 0), 1)
        self.assertGreaterEqual(rank_counts.get("Phantom", 0), 1)
        self.assertGreaterEqual(active_rank_counts.get("Oracle", 0), 1)
        self.assertEqual(len(analytics["activity"]), 14)
        self.assertGreaterEqual(analytics["active_participants"], 1)
        self.assertGreaterEqual(analytics["unassigned_participants"], 1)

    async def test_admin_visibility_override_requires_note_and_reapplies_workspace_access(self) -> None:
        organizer = await self._register_user("organizer")
        outsider = await self._register_user("outsider")
        admin_user = await self._register_user("admin")
        await self._grant_role(admin_user["user_id"], "admin")
        anonymous = await self._new_client()

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Admin visibility override regression coverage",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament_payload["slug"]

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_deadlock_roster(slug, str(organizer["user_id"]))
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Visibility override opener",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 2",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        initial_listing = self._assert_status(await anonymous.get("/api/v1/tournaments"), 200)
        self.assertNotIn(slug, {tournament["slug"] for tournament in initial_listing})

        blocked_matches = await outsider["client"].get(f"/api/v1/tournaments/{slug}/matches")
        self.assertEqual(blocked_matches.status_code, 403, blocked_matches.text)
        self.assertIn(
            "Tournament roster, bracket, and match data require a valid invite code, active membership, the organizer role, or a platform admin role.",
            blocked_matches.json()["detail"],
        )

        missing_note = await admin_user["client"].patch(
            f"/api/v1/admin/tournaments/{slug}",
            json={"visibility": "public"},
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(missing_note.status_code, 422, missing_note.text)
        self.assertIn(
            "Provide an audit note before applying an admin override.",
            missing_note.json()["detail"],
        )

        public_override = self._assert_status(
            await admin_user["client"].patch(
                f"/api/v1/admin/tournaments/{slug}",
                json={
                    "visibility": "public",
                    "note": "Expose bracket reads during temporary public review.",
                },
                headers=same_origin_request_headers(admin_user["client"]),
            ),
            200,
        )
        self.assertEqual(public_override["visibility"], "public")
        self.assertIsNone(public_override["admin_override_warning"])

        public_listing = self._assert_status(await anonymous.get("/api/v1/tournaments"), 200)
        self.assertIn(slug, {tournament["slug"] for tournament in public_listing})

        visible_matches = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/matches"),
            200,
        )
        self.assertEqual(len(visible_matches), 1)
        self.assertEqual(visible_matches[0]["title"], "Visibility override opener")

        visible_participants = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/participants"),
            200,
        )
        self.assertEqual(visible_participants, [])

        restored_private = self._assert_status(
            await admin_user["client"].patch(
                f"/api/v1/admin/tournaments/{slug}",
                json={
                    "visibility": "invite_only",
                    "note": "Restore scoped reads after public review completes.",
                },
                headers=same_origin_request_headers(admin_user["client"]),
            ),
            200,
        )
        self.assertEqual(restored_private["visibility"], "invite_only")
        self.assertIn("Invite-only visibility removes the tournament", restored_private["admin_override_warning"])

        private_listing = self._assert_status(await anonymous.get("/api/v1/tournaments"), 200)
        self.assertNotIn(slug, {tournament["slug"] for tournament in private_listing})

        reblocked_matches = await outsider["client"].get(f"/api/v1/tournaments/{slug}/matches")
        self.assertEqual(reblocked_matches.status_code, 403, reblocked_matches.text)
        self.assertIn(
            "Tournament roster, bracket, and match data require a valid invite code, active membership, the organizer role, or a platform admin role.",
            reblocked_matches.json()["detail"],
        )

    async def test_admin_credits_roles_and_audit_log_are_managed_with_notes(self) -> None:
        regular_admin = await self._register_user("regular-admin")
        superadmin = await self._register_user("superadmin")
        managed_user = await self._register_user("managed")
        await self._grant_role(regular_admin["user_id"], "admin")
        await self._grant_role(superadmin["user_id"], "superadmin")

        quota_update = self._assert_status(
            await regular_admin["client"].patch(
                f"/api/v1/admin/users/{managed_user['user_id']}/tournament-credits",
                json={
                    "public_tournament_credits": 3,
                    "private_tournament_credits": 5,
                    "note": "Approved expanded organizer capacity.",
                },
                headers=same_origin_request_headers(regular_admin["client"]),
            ),
            200,
        )
        self.assertEqual(quota_update["public_tournament_credits"], 3)
        self.assertEqual(quota_update["private_tournament_credits"], 5)

        blocked_role_update = await regular_admin["client"].patch(
            f"/api/v1/admin/users/{managed_user['user_id']}/admin-role",
            json={
                "is_admin": True,
                "note": "Regular admins cannot grant admin access.",
            },
            headers=same_origin_request_headers(regular_admin["client"]),
        )
        self.assertEqual(blocked_role_update.status_code, 403, blocked_role_update.text)

        role_update = self._assert_status(
            await superadmin["client"].patch(
                f"/api/v1/admin/users/{managed_user['user_id']}/admin-role",
                json={
                    "is_admin": True,
                    "note": "Add a second platform administrator.",
                },
                headers=same_origin_request_headers(superadmin["client"]),
            ),
            200,
        )
        self.assertIn("admin", role_update["roles"])

        regular_user_detail = self._assert_status(
            await regular_admin["client"].get(
                f"/api/v1/admin/users/{managed_user['user_id']}"
            ),
            200,
        )
        superadmin_user_detail = self._assert_status(
            await superadmin["client"].get(
                f"/api/v1/admin/users/{managed_user['user_id']}"
            ),
            200,
        )
        self.assertFalse(regular_user_detail["capabilities"]["can_change_admin_role"])
        self.assertTrue(superadmin_user_detail["capabilities"]["can_change_admin_role"])
        filtered_users_response = await superadmin["client"].get(
            "/api/v1/admin/users",
            params={
                "search": managed_user["user_id"],
                "status": "active",
                "role": "admin",
                "tournament_banned": "false",
                "limit": 1,
                "offset": 0,
            },
        )
        filtered_users = self._assert_status(filtered_users_response, 200)
        self.assertEqual([user["id"] for user in filtered_users], [managed_user["user_id"]])
        self.assertEqual(filtered_users_response.headers["x-total-count"], "1")
        self.assertEqual(filtered_users_response.headers["x-has-more"], "false")

        audit_page_response = await superadmin["client"].get(
            "/api/v1/admin/audit-logs",
            params={
                "action": "admin.user.admin_role",
                "actor_id": superadmin["user_id"],
                "subject_id": managed_user["user_id"],
                "limit": 1,
                "offset": 0,
            },
        )
        audit_rows = self._assert_status(audit_page_response, 200)
        self.assertEqual(audit_page_response.headers["x-total-count"], "1")
        self.assertEqual(len(audit_rows), 1)
        quota_audit = next(
            row for row in self._assert_status(
                await superadmin["client"].get(
                    "/api/v1/admin/audit-logs",
                    params={
                        "action": "admin.user.tournament_credits",
                        "actor_id": regular_admin["user_id"],
                        "subject_id": managed_user["user_id"],
                    },
                ),
                200,
            )
            if row["action"] == "admin.user.tournament_credits"
            and row["subject_id"] == managed_user["user_id"]
        )
        self.assertEqual(quota_audit["actor_email"], regular_admin["email"])
        self.assertEqual(
            quota_audit["payload"]["note"],
            "Approved expanded organizer capacity.",
        )
        self.assertEqual(quota_audit["payload"]["public_tournament_credits"], 3)
        self.assertEqual(quota_audit["payload"]["private_tournament_credits"], 5)
        role_audit = next(
            row for row in audit_rows
            if row["action"] == "admin.user.admin_role"
            and row["subject_id"] == managed_user["user_id"]
        )
        self.assertEqual(role_audit["actor_email"], superadmin["email"])
        self.assertEqual(role_audit["actor_kind"], "user")
        self.assertEqual(role_audit["before"], {"is_admin": False})
        self.assertEqual(role_audit["after"], {"is_admin": True})
        role_detail = self._assert_status(
            await superadmin["client"].get(
                f"/api/v1/admin/audit-logs/{role_audit['id']}"
            ),
            200,
        )
        self.assertEqual(role_detail["id"], role_audit["id"])
        audit_export = self._assert_status(
            await superadmin["client"].get(
                "/api/v1/admin/audit-logs/export",
                params={
                    "format": "json",
                    "action": "admin.user.admin_role",
                    "subject_id": managed_user["user_id"],
                },
            ),
            200,
        )
        self.assertEqual(audit_export["total"], 1)
        self.assertNotIn("actor_email", audit_export["items"][0])
        self.assertEqual(audit_export["items"][0]["after"], {"is_admin": True})

        formula_action = "=SUM(1,1)"
        async with session_factory()() as db_session:
            db_session.add(
                AuditLog(
                    actor_user_id=superadmin["user_id"],
                    actor_kind="user",
                    action=formula_action,
                    subject_type="user",
                    subject_id=managed_user["user_id"],
                    payload={
                        "before": {"email": "person@example.invalid", "status": "active"},
                        "after": {"password": "synthetic-secret", "status": "suspended"},
                    },
                )
            )
            await db_session.commit()
        safe_export = self._assert_status(
            await superadmin["client"].get(
                "/api/v1/admin/audit-logs/export",
                params={"format": "json", "action": formula_action},
            ),
            200,
        )
        self.assertEqual(safe_export["items"][0]["before"], {"status": "active"})
        self.assertEqual(safe_export["items"][0]["after"], {"status": "suspended"})
        csv_export = await superadmin["client"].get(
            "/api/v1/admin/audit-logs/export",
            params={"format": "csv", "action": formula_action},
        )
        self.assertEqual(csv_export.status_code, 200, csv_export.text)
        self.assertIn("'=SUM(1,1)", csv_export.text)
        self.assertNotIn("person@example.invalid", csv_export.text)
        self.assertNotIn("synthetic-secret", csv_export.text)

    async def test_admin_user_list_includes_retained_qa_email_domains(self) -> None:
        admin_user = await self._register_user("qa-list-admin")
        await self._grant_role(admin_user["user_id"], "admin")
        qa_email = f"{self.prefix}-retained@oldsparky.invalid"
        async with session_factory()() as db_session:
            db_session.add(User(email=qa_email, display_name="Retained QA"))
            await db_session.commit()

        users = self._assert_status(
            await admin_user["client"].get("/api/v1/admin/users"),
            200,
        )
        self.assertIn(qa_email, {user["email"] for user in users})

    async def test_admin_user_list_serializes_steam_only_user_without_email(self) -> None:
        admin_user = await self._register_user("steam-list-admin")
        await self._grant_role(admin_user["user_id"], "admin")
        display_name = f"{self.prefix}-steam-only"
        async with session_factory()() as db_session:
            steam_user = User(
                email=None,
                display_name=display_name,
                status="active",
                email_verified_at=None,
            )
            db_session.add(steam_user)
            await db_session.commit()

        users = self._assert_status(
            await admin_user["client"].get("/api/v1/admin/users"),
            200,
        )
        serialized = next(user for user in users if user["display_name"] == display_name)
        self.assertIsNone(serialized["email"])

    async def test_superadmin_can_cleanup_tracked_preprod_test_data(self) -> None:
        regular_admin = await self._register_user("cleanup-admin")
        superadmin = await self._register_user("cleanup-superadmin")
        synthetic_owner = await self._register_user("cleanup-owner")
        await self._grant_role(regular_admin["user_id"], "admin")
        await self._grant_role(superadmin["user_id"], "superadmin")

        marker = f"{self.prefix}-preprod"
        async with session_factory()() as db_session:
            tournament = Tournament(
                slug=f"{self.prefix}-preprod",
                name=f"{self.prefix}-preprod",
                description="Tracked synthetic tournament.",
                visibility="public",
                status="registration_closed",
                format_slug="solo",
                organizer_user_id=synthetic_owner["user_id"],
            )
            db_session.add(tournament)
            await db_session.flush()
            db_session.add(
                PreprodTestRun(
                    marker=marker,
                    status="passed",
                    origin="http://testserver",
                    requested_users=1,
                    created_users=1,
                    tournaments_created=1,
                    report={
                        "user_ids": [synthetic_owner["user_id"]],
                        "tournament_ids": [tournament.id],
                    },
                    started_at=datetime.now(UTC),
                    finished_at=datetime.now(UTC),
                )
            )
            db_session.add_all(
                [
                    TournamentParticipant(
                        tournament_id=tournament.id,
                        user_id=synthetic_owner["user_id"],
                        entry_type="solo",
                        status="registered",
                    ),
                    TournamentMatch(
                        tournament_id=tournament.id,
                        round_number=1,
                        sequence_number=1,
                        home_label="Synthetic home",
                        away_label="Synthetic away",
                        status="scheduled",
                    ),
                    AuditLog(
                        actor_user_id=synthetic_owner["user_id"],
                        actor_kind="user",
                        action="admin.preprod.synthetic",
                        subject_type="tournament",
                        subject_id=tournament.id,
                        payload={},
                    ),
                ]
            )
            await db_session.commit()
            tournament_id = tournament.id

        blocked = await regular_admin["client"].post(
            f"/api/v1/admin/preprod-test-runs/{marker}/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Only superadmins may clean test data.",
                "scope_fingerprint": "0" * 64,
            },
            headers=same_origin_request_headers(regular_admin["client"]),
        )
        self.assertEqual(blocked.status_code, 403, blocked.text)

        preview = self._assert_status(
            await superadmin["client"].post(
                "/api/v1/admin/preprod-test-runs/cleanup/preview",
                json={"scope": "marker", "marker": marker},
                headers=same_origin_request_headers(superadmin["client"]),
            ),
            200,
        )
        self.assertTrue(preview["capabilities"]["can_cleanup"])
        self.assertEqual(preview["runs_count"], 1)
        self.assertEqual(preview["markers"], [marker])
        self.assertEqual(preview["users_count"], 1)
        self.assertEqual(preview["tournaments_count"], 1)
        self.assertEqual(preview["participants_count"], 1)
        self.assertEqual(preview["active_participants_count"], 1)
        self.assertEqual(preview["matches_count"], 1)
        self.assertEqual(preview["audit_logs_count"], 2)
        detail = self._assert_status(
            await superadmin["client"].get(f"/api/v1/admin/preprod-test-runs/{marker}"),
            200,
        )
        self.assertEqual(detail["marker"], marker)
        cleaned = self._assert_status(
            await superadmin["client"].post(
                f"/api/v1/admin/preprod-test-runs/{marker}/cleanup",
                json={
                    "confirm": "DELETE_TEST_DATA",
                    "note": "Remove inspected synthetic data.",
                    "scope_fingerprint": preview["scope_fingerprint"],
                },
                headers=same_origin_request_headers(superadmin["client"]),
            ),
            200,
        )
        self.assertTrue(cleaned["ok"])
        self.assertEqual(cleaned["users_deleted"], 1)
        self.assertEqual(cleaned["tournaments_deleted"], 1)
        self.assertEqual(cleaned["audit_logs_deleted"], 2)
        self.assertEqual(cleaned["remaining_users"], 0)
        self.assertEqual(cleaned["remaining_tournaments"], 0)

        async with session_factory()() as db_session:
            self.assertIsNone(await db_session.get(User, synthetic_owner["user_id"]))
            self.assertIsNone(await db_session.get(Tournament, tournament_id))
            run = await db_session.scalar(select(PreprodTestRun).where(PreprodTestRun.marker == marker))
            self.assertIsNotNone(run)
            self.assertEqual(run.status, "cleaned")
            self.assertTrue(run.cleanup_state["ok"])

    async def test_preprod_cleanup_rejects_malformed_inventory_and_external_memberships(self) -> None:
        superadmin = await self._register_user("scope-guard-superadmin")
        synthetic_user = await self._register_user("scope-guard-user")
        await self._grant_role(superadmin["user_id"], "superadmin")
        malformed_marker = f"{self.prefix}-malformed-inventory"
        external_membership_marker = f"{self.prefix}-external-membership"
        external_tournament_id = str(uuid4())
        async with session_factory()() as db_session:
            db_session.add(
                Tournament(
                    id=external_tournament_id,
                    slug=f"{self.prefix}-outside-preprod-scope",
                    name="Tournament outside PREPROD cleanup scope",
                    format_slug="solo",
                    organizer_user_id=superadmin["user_id"],
                    visibility="public",
                    status="registration_open",
                )
            )
            db_session.add_all(
                [
                    PreprodTestRun(
                        marker=malformed_marker,
                        status="passed",
                        report={"tournament_ids": [[]]},
                    ),
                    PreprodTestRun(
                        marker=external_membership_marker,
                        status="passed",
                        report={"user_ids": [synthetic_user["user_id"]]},
                    ),
                    TournamentParticipant(
                        tournament_id=external_tournament_id,
                        user_id=synthetic_user["user_id"],
                        entry_type="solo",
                        status="registered",
                    ),
                ]
            )
            await db_session.commit()

        malformed = await superadmin["client"].post(
            "/api/v1/admin/preprod-test-runs/cleanup/preview",
            json={"scope": "marker", "marker": malformed_marker},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(malformed.status_code, 409, malformed.text)
        self.assertEqual(malformed.json()["detail"]["code"], "preprod_inventory_incomplete")

        external_preview = await superadmin["client"].post(
            "/api/v1/admin/preprod-test-runs/cleanup/preview",
            json={"scope": "marker", "marker": external_membership_marker},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(external_preview.status_code, 409, external_preview.text)
        self.assertEqual(
            external_preview.json()["detail"]["code"],
            "preprod_user_memberships_outside_scope",
        )
        self.assertEqual(external_preview.json()["detail"]["participant_memberships"], 1)

        cleanup = await superadmin["client"].post(
            f"/api/v1/admin/preprod-test-runs/{external_membership_marker}/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Reject participant history outside scope.",
                "scope_fingerprint": "0" * 64,
            },
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(cleanup.status_code, 409, cleanup.text)
        self.assertEqual(
            cleanup.json()["detail"]["code"],
            "preprod_user_memberships_outside_scope",
        )
        async with session_factory()() as db_session:
            self.assertIsNotNone(await db_session.get(User, synthetic_user["user_id"]))
            self.assertIsNotNone(await db_session.get(Tournament, external_tournament_id))
            self.assertIsNotNone(
                await db_session.scalar(
                    select(TournamentParticipant.id).where(
                        TournamentParticipant.tournament_id == external_tournament_id,
                        TournamentParticipant.user_id == synthetic_user["user_id"],
                    )
                )
            )

    async def test_preprod_cleanup_refuses_manual_fixture_and_owned_fake_atomically(self) -> None:
        superadmin = await self._register_user("fixture-cleanup-superadmin")
        await self._grant_role(superadmin["user_id"], "superadmin")
        marker = f"{self.prefix}-fixture-cleanup"
        fake_user_id: str
        fixture_id: str
        tournament_id: str
        missing_owner_marker = f"{marker}-missing-owner"
        async with session_factory()() as db_session:
            tournament = Tournament(
                slug=f"{self.prefix}-fixture-cleanup",
                name=f"{self.prefix} fixture cleanup",
                visibility="invite_only",
                status="registration_open",
                format_slug="solo",
                allowed_ranks=[],
                organizer_user_id=superadmin["user_id"],
                admin_test_fixture=True,
            )
            db_session.add(tournament)
            await db_session.flush()
            fixture = AdminTournamentTestFixture(
                tournament_id=tournament.id,
                creator_user_id=superadmin["user_id"],
            )
            fake = User(email=None, display_name=f"{self.prefix} fake", status="active")
            db_session.add_all([fixture, fake])
            await db_session.flush()
            db_session.add(AdminTournamentTestPlayer(
                fixture_id=fixture.id,
                user_id=fake.id,
                prepared_ready=True,
            ))
            db_session.add(PreprodTestRun(
                marker=marker,
                status="passed",
                origin="http://testserver",
                requested_users=1,
                created_users=1,
                tournaments_created=1,
                report={"user_ids": [fake.id], "tournament_ids": [tournament.id]},
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            ))
            marker_only_tournament = Tournament(
                slug=f"{self.prefix}-fixture-marker-only",
                name=f"{self.prefix} fixture marker only",
                visibility="invite_only",
                status="registration_open",
                format_slug="solo",
                allowed_ranks=[],
                organizer_user_id=superadmin["user_id"],
                admin_test_fixture=True,
            )
            marker_only_user = User(
                email=f"{self.prefix}-marker-target@example.com",
                display_name=f"{self.prefix} marker target",
                status="active",
            )
            db_session.add_all([marker_only_tournament, marker_only_user])
            await db_session.flush()
            db_session.add(PreprodTestRun(
                marker=missing_owner_marker,
                status="passed",
                origin="http://testserver",
                requested_users=1,
                created_users=1,
                tournaments_created=1,
                report={"user_ids": [marker_only_user.id], "tournament_ids": [marker_only_tournament.id]},
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            ))
            await db_session.commit()
            fixture_id, fake_user_id, tournament_id = fixture.id, fake.id, tournament.id
            marker_only_tournament_id, marker_only_user_id = marker_only_tournament.id, marker_only_user.id

        response = await superadmin["client"].post(
            f"/api/v1/admin/preprod-test-runs/{marker}/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Must preserve owned fixture data.",
                "scope_fingerprint": "0" * 64,
            },
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"]["code"], "manual_test_fixture_requires_fixture_cleanup")
        marker_only_response = await superadmin["client"].post(
            f"/api/v1/admin/preprod-test-runs/{missing_owner_marker}/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Must preserve marker-only fixture data.",
                "scope_fingerprint": "0" * 64,
            },
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(marker_only_response.status_code, 409, marker_only_response.text)
        self.assertEqual(marker_only_response.json()["detail"]["code"], "manual_test_fixture_requires_fixture_cleanup")
        async with session_factory()() as db_session:
            self.assertIsNotNone(await db_session.get(Tournament, tournament_id))
            self.assertIsNotNone(await db_session.get(AdminTournamentTestFixture, fixture_id))
            self.assertIsNotNone(await db_session.get(AdminTournamentTestPlayer, (fixture_id, fake_user_id)))
            self.assertIsNotNone(await db_session.get(User, fake_user_id))
            run = await db_session.scalar(select(PreprodTestRun).where(PreprodTestRun.marker == marker))
            self.assertIsNotNone(run)
            self.assertEqual(run.status, "passed")
            self.assertEqual(run.cleanup_state, {})
            self.assertIsNotNone(await db_session.get(Tournament, marker_only_tournament_id))
            self.assertIsNotNone(await db_session.get(User, marker_only_user_id))
            marker_only_run = await db_session.scalar(select(PreprodTestRun).where(
                PreprodTestRun.marker == missing_owner_marker
            ))
            self.assertIsNotNone(marker_only_run)
            self.assertEqual(marker_only_run.status, "passed")
            self.assertEqual(marker_only_run.cleanup_state, {})

    async def test_preprod_cleanup_requires_scope_bound_preview_and_matching_confirmation(self) -> None:
        superadmin = await self._register_user("scope-cleanup-superadmin")
        owner = await self._register_user("scope-cleanup-owner")
        await self._grant_role(superadmin["user_id"], "superadmin")
        marker = f"{self.prefix}-scope-cleanup"
        async with session_factory()() as db_session:
            db_session.add(
                PreprodTestRun(
                    marker=marker,
                    status="passed",
                    report={"user_ids": [owner["user_id"]]},
                )
            )
            await db_session.commit()

        preview = self._assert_status(
            await superadmin["client"].post(
                "/api/v1/admin/preprod-test-runs/cleanup/preview",
                json={"scope": "marker", "marker": marker},
                headers=same_origin_request_headers(superadmin["client"]),
            ),
            200,
        )
        self.assertEqual(preview["users_count"], 1)
        self.assertEqual(len(preview["scope_fingerprint"]), 64)

        async with session_factory()() as db_session:
            run = await db_session.scalar(
                select(PreprodTestRun).where(PreprodTestRun.marker == marker)
            )
            self.assertIsNotNone(run)
            run.report = {"user_ids": []}
            await db_session.commit()

        stale = await superadmin["client"].post(
            f"/api/v1/admin/preprod-test-runs/{marker}/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Reject stale cleanup scope.",
                "scope_fingerprint": preview["scope_fingerprint"],
            },
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertEqual(stale.json()["detail"]["code"], "preprod_cleanup_scope_changed")

        wrong_scope_confirmation = await superadmin["client"].post(
            "/api/v1/admin/preprod-test-runs/cleanup",
            json={
                "confirm": "DELETE_TEST_DATA",
                "note": "Reject selected-run confirmation.",
                "scope_fingerprint": preview["scope_fingerprint"],
            },
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(wrong_scope_confirmation.status_code, 422, wrong_scope_confirmation.text)
        async with session_factory()() as db_session:
            self.assertIsNotNone(await db_session.get(User, owner["user_id"]))
            run = await db_session.scalar(
                select(PreprodTestRun).where(PreprodTestRun.marker == marker)
            )
            self.assertEqual(run.status, "passed")

    async def test_admin_manual_test_fixture_stages_and_safe_fake_cleanup(self) -> None:
        admin = await self._register_user("manual-test-admin")
        await self._grant_role(admin["user_id"], "admin")
        headers = same_origin_request_headers(admin["client"])
        headers["Idempotency-Key"] = f"{self.prefix}-manual-create"
        fixture = self._assert_status(
            await admin["client"].post(
                "/api/v1/admin/tournament-tests",
                json={"name": f"{self.prefix}-manual", "visibility": "invite_only"},
                headers=headers,
            ),
            201,
        )
        self.assertEqual(fixture["stage"], "registration_open")
        self.assertEqual(fixture["status"], "registration_open")
        self.assertTrue(fixture["join_code"])

        async with session_factory()() as db_session:
            tournament_id = await db_session.scalar(select(Tournament.id).where(Tournament.slug == fixture["slug"]))
            db_session.add(TournamentParticipant(
                tournament_id=tournament_id,
                user_id=admin["user_id"],
                entry_type="solo",
                status="registered",
            ))
            await db_session.commit()

        started = self._assert_status(
            await admin["client"].post(
                f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/start",
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertEqual(started["stage"], "ready_check_active")
        closed = self._assert_status(
            await admin["client"].post(
                f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/close",
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertEqual(closed["stage"], "ready_check_closed")
        self.assertIn("human_profiles_missing", {blocker["code"] for blocker in closed["blockers"]})
        self.assertFalse(closed["capabilities"]["can_generate_teams"])
        missing_profile_generate = await admin["client"].post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/teams/generate",
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(missing_profile_generate.status_code, 409, missing_profile_generate.text)
        self.assertEqual(missing_profile_generate.json()["detail"]["code"], "human_profiles_missing")

        add_headers = same_origin_request_headers(admin["client"])
        add_headers["Idempotency-Key"] = f"{self.prefix}-manual-add"
        with_fake = self._assert_status(
            await admin["client"].post(
                f"/api/v1/admin/tournament-tests/{fixture['id']}/players",
                json={"count": 1}, headers=add_headers,
            ),
            200,
        )
        self.assertEqual(with_fake["counts"]["fake_total"], 1)
        self.assertEqual(with_fake["counts"]["fake_ready_yes"], 1)
        async with session_factory()() as db_session:
            fake_id = await db_session.scalar(select(AdminTournamentTestPlayer.user_id).where(
                AdminTournamentTestPlayer.fixture_id == fixture["id"]
            ))
            self.assertIsNotNone(fake_id)
            votes = await db_session.scalar(select(func.count()).select_from(TournamentDeadlockReadyVote).where(
                TournamentDeadlockReadyVote.user_id == fake_id
            ))
            self.assertEqual(votes, 0, "Post-close fake readiness must not forge a ready-check vote.")

        delete_headers = same_origin_request_headers(admin["client"])
        delete_headers["Idempotency-Key"] = f"{self.prefix}-manual-delete"
        confirmation = with_fake["name"]
        deleted = await admin["client"].request(
            "DELETE", f"/api/v1/admin/tournament-tests/{fixture['id']}",
            json={"confirmation_name": confirmation}, headers=delete_headers,
        )
        self.assertEqual(deleted.status_code, 204, deleted.text)
        repeated = await admin["client"].request(
            "DELETE", f"/api/v1/admin/tournament-tests/{fixture['id']}",
            json={"confirmation_name": confirmation}, headers=delete_headers,
        )
        self.assertEqual(repeated.status_code, 204, repeated.text)
        async with session_factory()() as db_session:
            self.assertIsNone(await db_session.get(User, fake_id))
            self.assertIsNotNone(await db_session.get(User, admin["user_id"]))

    async def test_manual_test_fake_additions_serialize_at_the_fifty_player_cap(self) -> None:
        admin = await self._register_user("manual-race-admin")
        await self._grant_role(admin["user_id"], "admin")
        client = admin["client"]
        create_headers = same_origin_request_headers(client)
        create_headers["Idempotency-Key"] = f"{self.prefix}-race-create"
        fixture = self._assert_status(await client.post(
            "/api/v1/admin/tournament-tests",
            json={"name": f"{self.prefix}-race", "visibility": "public", "format_slug": "solo"},
            headers=create_headers,
        ), 201)

        async with session_factory()() as db_session:
            tournament_id = await db_session.scalar(select(Tournament.id).where(Tournament.slug == fixture["slug"]))
            db_session.add(TournamentParticipant(
                tournament_id=tournament_id,
                user_id=admin["user_id"],
                entry_type="solo",
                status="registered",
            ))
            await db_session.commit()

        self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/start",
            headers=same_origin_request_headers(client),
        ), 200)
        self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/close",
            headers=same_origin_request_headers(client),
        ), 200)

        initial_headers = same_origin_request_headers(client)
        initial_headers["Idempotency-Key"] = f"{self.prefix}-race-initial"
        initial = self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/players",
            json={"count": 20}, headers=initial_headers,
        ), 200)
        self.assertEqual(initial["counts"]["fake_total"], 20)

        async def add(count: int, key: str):
            headers = same_origin_request_headers(client)
            headers["Idempotency-Key"] = key
            return await client.post(
                f"/api/v1/admin/tournament-tests/{fixture['id']}/players",
                json={"count": count}, headers=headers,
            )

        concurrent = await asyncio.gather(
            add(20, f"{self.prefix}-race-20"),
            add(30, f"{self.prefix}-race-30"),
        )
        self.assertEqual(sorted(response.status_code for response in concurrent), [200, 422])
        async with session_factory()() as db_session:
            actual_total = int(await db_session.scalar(select(func.count()).select_from(AdminTournamentTestPlayer).where(
                AdminTournamentTestPlayer.fixture_id == fixture["id"]
            )) or 0)
            self.assertGreaterEqual(actual_total, 40)
            self.assertLessEqual(actual_total, 50)

    async def test_manual_test_cleanup_waits_for_cross_tournament_user_reference(self) -> None:
        admin = await self._register_user("manual-cleanup-race-admin")
        await self._grant_role(admin["user_id"], "admin")
        client = admin["client"]
        create_headers = same_origin_request_headers(client)
        create_headers["Idempotency-Key"] = f"{self.prefix}-cleanup-race-create"
        fixture = self._assert_status(await client.post(
            "/api/v1/admin/tournament-tests",
            json={"name": f"{self.prefix}-cleanup-race", "visibility": "public", "format_slug": "solo"},
            headers=create_headers,
        ), 201)

        async with session_factory()() as db_session:
            target_tournament = await db_session.scalar(select(Tournament).where(Tournament.slug == fixture["slug"]))
            target_tournament_id = target_tournament.id
            db_session.add(TournamentParticipant(
                tournament_id=target_tournament_id,
                user_id=admin["user_id"],
                entry_type="solo",
                status="registered",
            ))
            external_tournament = Tournament(
                slug=f"{self.prefix}-external",
                name=f"{self.prefix} external fixture",
                visibility="invite_only",
                status="registration_open",
                format_slug="solo",
                organizer_user_id=admin["user_id"],
            )
            db_session.add(external_tournament)
            await db_session.commit()
            external_tournament_id = external_tournament.id

        self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/start",
            headers=same_origin_request_headers(client),
        ), 200)
        self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/ready-check/close",
            headers=same_origin_request_headers(client),
        ), 200)
        add_headers = same_origin_request_headers(client)
        add_headers["Idempotency-Key"] = f"{self.prefix}-cleanup-race-add"
        added = self._assert_status(await client.post(
            f"/api/v1/admin/tournament-tests/{fixture['id']}/players",
            json={"count": 1}, headers=add_headers,
        ), 200)
        async with session_factory()() as db_session:
            fake_id = await db_session.scalar(select(AdminTournamentTestPlayer.user_id).where(
                AdminTournamentTestPlayer.fixture_id == fixture["id"]
            ))
            self.assertIsNotNone(fake_id)

        async with session_factory()() as writer:
            await writer.begin()
            external_participant = TournamentParticipant(
                tournament_id=external_tournament_id,
                user_id=fake_id,
                entry_type="solo",
                status="registered",
            )
            writer.add(external_participant)
            await writer.flush()  # Holds the FK's KEY SHARE lock on the synthetic User row.

            delete_headers = same_origin_request_headers(client)
            delete_headers["Idempotency-Key"] = f"{self.prefix}-cleanup-race-delete"
            delete_request = asyncio.create_task(client.request(
                "DELETE", f"/api/v1/admin/tournament-tests/{fixture['id']}",
                json={"confirmation_name": added["name"]}, headers=delete_headers,
            ))
            deadline = asyncio.get_running_loop().time() + 5
            lock_wait_observed = False
            while asyncio.get_running_loop().time() < deadline and not delete_request.done():
                async with session_factory()() as observer:
                    lock_wait_observed = bool(await observer.scalar(text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname = current_database() AND state = 'active' "
                        "AND wait_event_type = 'Lock' AND query ILIKE '%users%' "
                        "AND query ILIKE '%for update%')"
                    )))
                if lock_wait_observed:
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(
                lock_wait_observed,
                "Fixture cleanup must wait on its deterministic User FOR UPDATE lock before scanning external refs.",
            )
            await writer.commit()

        deleted = await asyncio.wait_for(delete_request, timeout=5)
        self.assertEqual(deleted.status_code, 409, deleted.text)
        self.assertEqual(deleted.json()["detail"]["code"], "fake_users_have_external_references")
        async with session_factory()() as db_session:
            self.assertIsNotNone(await db_session.get(User, fake_id))
            self.assertIsNotNone(await db_session.get(Tournament, target_tournament_id))
            self.assertIsNotNone(await db_session.get(Tournament, external_tournament_id))
            self.assertIsNotNone(await db_session.scalar(select(TournamentParticipant.id).where(
                TournamentParticipant.tournament_id == external_tournament_id,
                TournamentParticipant.user_id == fake_id,
            )))

    async def test_opening_registration_requires_a_new_future_workflow_schedule(self) -> None:
        organizer = await self._register_user("schedule-organizer")
        admin_user = await self._register_user("schedule-admin")
        await self._grant_role(admin_user["user_id"], "admin")

        tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-s",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]

        missing_schedule = await admin_user["client"].patch(
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "status": "registration_open",
                "note": "Reopen registration after schedule review.",
            },
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(missing_schedule.status_code, 422, missing_schedule.text)
        self.assertIn("Opening registration requires new", missing_schedule.text)

        now = datetime.now(UTC)
        registration_close = now + timedelta(hours=2)
        ready_start = registration_close + timedelta(hours=1)
        ready_end = ready_start + timedelta(minutes=30)
        captain_start = ready_end + timedelta(minutes=10)
        tournament_start = captain_start + timedelta(hours=1)
        reopened = self._assert_status(
            await admin_user["client"].patch(
                f"/api/v1/admin/tournaments/{slug}",
                json={
                    "status": "registration_open",
                    "registration_closes_at": registration_close.isoformat(),
                    "ready_check_starts_at": ready_start.isoformat(),
                    "ready_check_ends_at": ready_end.isoformat(),
                    "captain_selection_starts_at": captain_start.isoformat(),
                    "starts_at": tournament_start.isoformat(),
                    "note": "Reopen registration with a completely new workflow schedule.",
                },
                headers=same_origin_request_headers(admin_user["client"]),
            ),
            200,
        )
        self.assertEqual(reopened["status"], "registration_open")
        self.assertEqual(reopened["registration_closes_at"], registration_close.isoformat().replace("+00:00", "Z"))
        self.assertIsNone(reopened["automation_ready_check_started_at"])

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_deadlock_roster(slug, str(organizer["user_id"]))
        locked_reopen = await admin_user["client"].patch(
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "status": "registration_open",
                "registration_closes_at": registration_close.isoformat(),
                "ready_check_starts_at": ready_start.isoformat(),
                "ready_check_ends_at": ready_end.isoformat(),
                "captain_selection_starts_at": captain_start.isoformat(),
                "starts_at": tournament_start.isoformat(),
                "note": "Attempt reopening a locked roster.",
            },
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(locked_reopen.status_code, 409, locked_reopen.text)

    async def test_admin_can_delete_any_tournament_with_dependencies_and_retained_audit(self) -> None:
        organizer = await self._register_user("delete-organizer")
        admin_user = await self._register_user("delete-admin")
        await self._grant_role(admin_user["user_id"], "admin")

        tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-delete",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        tournament_id = tournament["id"]
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_deadlock_roster(slug, str(organizer["user_id"]))
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Delete dependency match",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 2",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        wrong_confirmation = await admin_user["client"].request(
            "DELETE",
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "confirmation_name": "wrong",
                "note": "Verify exact-name deletion guard.",
            },
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(wrong_confirmation.status_code, 422, wrong_confirmation.text)

        media_asset_id = str(uuid4())
        async with session_factory()() as db_session:
            db_session.add(
                MediaAsset(
                    id=media_asset_id,
                    tournament_id=tournament_id,
                    purpose="tournament_banner",
                    status="ready",
                    source_mime="image/png",
                    source_bytes=128,
                    source_sha256="0" * 64,
                    version_id=str(uuid4()),
                )
            )
            await db_session.commit()

        media_blocked = await admin_user["client"].request(
            "DELETE",
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "confirmation_name": tournament["name"],
                "note": "Do not orphan a prepared R2 banner.",
            },
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(media_blocked.status_code, 409, media_blocked.text)
        self.assertEqual(
            media_blocked.json()["detail"]["code"],
            "tournament_media_cleanup_required",
        )

        async with session_factory()() as db_session:
            await db_session.execute(
                update(MediaAsset)
                .where(MediaAsset.id == media_asset_id)
                .values(status="deleted")
            )
            await db_session.commit()

        deleted = await admin_user["client"].request(
            "DELETE",
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "confirmation_name": tournament["name"],
                "note": "Remove obsolete tournament and all scoped data.",
            },
            headers=same_origin_request_headers(admin_user["client"]),
        )
        self.assertEqual(deleted.status_code, 204, deleted.text)

        async with session_factory()() as db_session:
            self.assertIsNone(await db_session.get(Tournament, tournament_id))
            self.assertIsNone(await db_session.get(MediaAsset, media_asset_id))
            for model in (
                TournamentInvite,
                TournamentParticipant,
                TournamentMatch,
                TournamentDeadlockAssignmentRun,
                TournamentDeadlockCaptainRound,
                TournamentDeadlockReadyRound,
            ):
                remaining = await db_session.scalar(
                    select(model).where(model.tournament_id == tournament_id).limit(1)
                )
                self.assertIsNone(remaining, model.__name__)
            audit = await db_session.scalar(
                select(AuditLog).where(
                    AuditLog.action == "admin.tournament.delete",
                    AuditLog.subject_id == tournament_id,
                )
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit.payload["slug"], slug)

    async def test_superadmin_user_delete_enforces_boundaries_and_invalidates_cache(self) -> None:
        # These synthetic fixture registrations exercise the admin delete
        # boundary. Keep the real origin check and limiter; give each signup a
        # distinct loopback ASGI peer address so this six-account fixture does
        # not trip the per-IP registration window before the scenario begins.
        # The configured __Host- session cookie is Secure, so this scenario's
        # ASGI clients use HTTPS and submit their own issued CSRF token per request.
        self.base_url = "https://testserver"
        self.use_distinct_fixture_client_ips = True

        async def register_authenticated_fixture(label: str) -> dict[str, object]:
            account = await self._register_user(label)
            client = account["client"]
            token = client.cookies.get(csrf_cookie_name(get_settings()))
            self.assertIsNotNone(token, "registration should issue a CSRF cookie")
            return account

        regular_admin = await register_authenticated_fixture("user-delete-admin")
        superadmin = await register_authenticated_fixture("user-delete-superadmin")
        target = await register_authenticated_fixture("user-delete-target")
        target_superadmin = await register_authenticated_fixture(
            "user-delete-target-superadmin"
        )
        target_owner = await register_authenticated_fixture("user-delete-owner")
        target_media = await register_authenticated_fixture("user-delete-media")
        await self._grant_role(regular_admin["user_id"], "admin")
        await self._grant_role(superadmin["user_id"], "superadmin")
        await self._grant_role(target_superadmin["user_id"], "superadmin")

        forbidden = await regular_admin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{target['user_id']}",
            json={"confirmation": target["email"], "note": "Not allowed."},
            headers=same_origin_request_headers(regular_admin["client"]),
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)

        self_delete = await superadmin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{superadmin['user_id']}",
            json={"confirmation": superadmin["email"], "note": "Do not self delete."},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(self_delete.status_code, 409, self_delete.text)

        protected_role = await superadmin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{target_superadmin['user_id']}",
            json={"confirmation": target_superadmin["email"], "note": "Protect superadmin."},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(protected_role.status_code, 409, protected_role.text)

        wrong_confirmation = await superadmin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{target['user_id']}",
            json={"confirmation": "wrong", "note": "Check exact confirmation."},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(wrong_confirmation.status_code, 422, wrong_confirmation.text)

        async with session_factory()() as db_session:
            owner = await db_session.scalar(select(User).where(User.id == target_owner["user_id"]))
            self.assertIsNotNone(owner)
            owner.public_tournament_credits = 1
            db_session.add(
                MediaAsset(
                    id=str(uuid4()),
                    owner_user_id=target_media["user_id"],
                    purpose="profile_avatar",
                    status="ready",
                    source_mime="image/png",
                    source_bytes=128,
                    source_sha256="1" * 64,
                    version_id=str(uuid4()),
                )
            )
            await db_session.commit()

        owned_tournament = self._assert_status(
            await target_owner["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-owned",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(target_owner["client"]),
            ),
            201,
        )
        blocked_owner = await superadmin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{target_owner['user_id']}",
            json={"confirmation": target_owner["email"], "note": "Owned tournament must block."},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(blocked_owner.status_code, 409, blocked_owner.text)
        self.assertEqual(blocked_owner.json()["detail"]["code"], "user_owns_tournaments")
        self.assertTrue(owned_tournament["id"])

        blocked_media = await superadmin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{target_media['user_id']}",
            json={"confirmation": target_media["email"], "note": "Active media must block."},
            headers=same_origin_request_headers(superadmin["client"]),
        )
        self.assertEqual(blocked_media.status_code, 409, blocked_media.text)
        self.assertEqual(blocked_media.json()["detail"]["code"], "user_media_cleanup_required")

        cascade_tournament_id = str(uuid4())
        move_target_tournament_id = str(uuid4())
        cascade_participant_id = str(uuid4())
        second_cascade_participant_id = str(uuid4())
        async with session_factory()() as db_session:
            for tournament_id, suffix in (
                (cascade_tournament_id, "cascade-membership"),
                (move_target_tournament_id, "moved-membership"),
            ):
                db_session.add(
                    Tournament(
                        id=tournament_id,
                        slug=f"{self.prefix}-{suffix}",
                        name=f"{self.prefix}-{suffix}",
                        format_slug="solo",
                        organizer_user_id=superadmin["user_id"],
                        visibility="public",
                        status="registration_open",
                    )
                )
            db_session.add(
                TournamentParticipant(
                    id=cascade_participant_id,
                    tournament_id=cascade_tournament_id,
                    user_id=target["user_id"],
                    entry_type="solo",
                    status="registered",
                )
            )
            await db_session.commit()
            generation_before_user_cascade = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
        self.assertIsNotNone(generation_before_user_cascade)
        self.assertEqual(generation_before_user_cascade, 1)

        async with session_factory()() as db_session:
            participant = await db_session.get(
                TournamentParticipant, cascade_participant_id
            )
            self.assertIsNotNone(participant)
            participant.status = "checked_in"
            await db_session.commit()
            cascade_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
            self.assertEqual(cascade_generation, 2)

            # Same-value DML must not invalidate an otherwise-current
            # projection; this exercises the database trigger's semantic
            # no-op check rather than SQLAlchemy dirty-state detection.
            await db_session.execute(
                update(TournamentParticipant)
                .where(TournamentParticipant.id == cascade_participant_id)
                .values(status="checked_in")
            )
            await db_session.commit()
            cascade_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
            self.assertEqual(cascade_generation, 2)

            await db_session.execute(
                update(TournamentParticipant)
                .where(TournamentParticipant.id == cascade_participant_id)
                .values(status="withdrawn")
            )
            await db_session.rollback()
            cascade_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
            self.assertEqual(cascade_generation, 2)

            # Use SQL after rollback: the ORM object was expired by rollback,
            # and this checks the database trigger on a direct row mutation.
            await db_session.execute(
                update(TournamentParticipant)
                .where(TournamentParticipant.id == cascade_participant_id)
                .values(tournament_id=move_target_tournament_id)
            )
            await db_session.commit()
            moved_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == move_target_tournament_id
                )
            )
            self.assertEqual(moved_generation, 1)
            cascade_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
            self.assertEqual(cascade_generation, 3)

            # The target remains a participant in two tournaments. This makes
            # the destructive admin path prove it locks both aggregates in
            # canonical ID order before it locks User.
            db_session.add(
                TournamentParticipant(
                    id=second_cascade_participant_id,
                    tournament_id=cascade_tournament_id,
                    user_id=target["user_id"],
                    entry_type="solo",
                    status="registered",
                )
            )
            await db_session.commit()
            cascade_generation = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == cascade_tournament_id
                )
            )
            self.assertEqual(cascade_generation, 4)

            tournament = await db_session.get(
                Tournament, move_target_tournament_id
            )
            self.assertIsNotNone(tournament)
            tournament.organizer_user_id = regular_admin["user_id"]
            await db_session.commit()
            generation_before_user_cascade = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == move_target_tournament_id
                )
            )
            self.assertEqual(generation_before_user_cascade, 2)

        await self._lock_deadlock_roster(
            f"{self.prefix}-moved-membership", superadmin["user_id"]
        )
        await self._lock_deadlock_roster(
            f"{self.prefix}-cascade-membership", superadmin["user_id"]
        )
        async with session_factory()() as db_session:
            team_id = await db_session.scalar(
                select(TournamentTeam.id).where(
                    TournamentTeam.tournament_id == move_target_tournament_id
                )
            )
            second_team_id = await db_session.scalar(
                select(TournamentTeam.id).where(
                    TournamentTeam.tournament_id == cascade_tournament_id
                )
            )
            self.assertIsNotNone(team_id)
            self.assertIsNotNone(second_team_id)
            db_session.add(
                TournamentTeamMember(
                    id=str(uuid4()),
                    tournament_id=move_target_tournament_id,
                    team_id=team_id,
                    user_id=target["user_id"],
                    slot_number=0,
                    roster_role="captain",
                    assigned_role="Carry",
                    strength=1.0,
                    rank="Seeker",
                    subrank=1,
                )
            )
            await db_session.commit()
            generation_before_user_cascade = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == move_target_tournament_id
                )
            )
            self.assertEqual(generation_before_user_cascade, 3)
            await db_session.execute(
                update(TournamentTeamMember)
                .where(
                    TournamentTeamMember.tournament_id == move_target_tournament_id,
                    TournamentTeamMember.user_id == target["user_id"],
                )
                .values(user_id=regular_admin["user_id"])
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == move_target_tournament_id
                    )
                ),
                4,
            )
            await db_session.execute(
                update(TournamentTeamMember)
                .where(
                    TournamentTeamMember.tournament_id == move_target_tournament_id,
                    TournamentTeamMember.user_id == regular_admin["user_id"],
                )
                .values(user_id=target["user_id"])
            )
            await db_session.commit()
            await db_session.execute(
                update(TournamentTeamMember)
                .where(
                    TournamentTeamMember.tournament_id == move_target_tournament_id,
                    TournamentTeamMember.user_id == target["user_id"],
                )
                .values(
                    tournament_id=cascade_tournament_id,
                    team_id=second_team_id,
                )
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == move_target_tournament_id
                    )
                ),
                6,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == cascade_tournament_id
                    )
                ),
                5,
            )
            await db_session.execute(
                update(TournamentTeamMember)
                .where(
                    TournamentTeamMember.tournament_id == cascade_tournament_id,
                    TournamentTeamMember.user_id == target["user_id"],
                )
                .values(
                    tournament_id=move_target_tournament_id,
                    team_id=team_id,
                )
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == move_target_tournament_id
                    )
                ),
                7,
            )
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == cascade_tournament_id
                    )
                ),
                6,
            )
            await db_session.execute(
                delete(TournamentTeamMember).where(
                    TournamentTeamMember.tournament_id == move_target_tournament_id,
                    TournamentTeamMember.user_id == target["user_id"],
                )
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == move_target_tournament_id
                    )
                ),
                8,
            )
            db_session.add(
                TournamentTeamMember(
                    id=str(uuid4()),
                    tournament_id=move_target_tournament_id,
                    team_id=team_id,
                    user_id=target["user_id"],
                    slot_number=0,
                    roster_role="captain",
                    assigned_role="Carry",
                    strength=1.0,
                    rank="Seeker",
                    subrank=1,
                )
            )
            await db_session.commit()
            generation_before_user_cascade = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == move_target_tournament_id
                )
            )
            self.assertEqual(generation_before_user_cascade, 9)
            await db_session.execute(
                update(Tournament).where(Tournament.id == move_target_tournament_id).values(
                    organizer_user_id=regular_admin["user_id"]
                )
            )
            await db_session.commit()
            generation_after_noop_organizer = await db_session.scalar(
                select(Tournament.profile_access_generation).where(
                    Tournament.id == move_target_tournament_id
                )
            )
            self.assertEqual(
                generation_after_noop_organizer,
                generation_before_user_cascade,
            )
            await db_session.execute(
                update(Tournament)
                .where(Tournament.id == move_target_tournament_id)
                .values(profile_access_generation=0)
            )
            await db_session.commit()
            self.assertEqual(
                await db_session.scalar(
                    select(Tournament.profile_access_generation).where(
                        Tournament.id == move_target_tournament_id
                    )
                ),
                generation_before_user_cascade + 1,
            )
            generation_before_user_cascade += 1

        # Simulate a membership committed between the initial scope read and
        # the User lock. The endpoint must abort rather than take User->T lock.
        with patch(
            "apps.platform_api.app.api.routes.admin_user_delete.tournament_ids_for_profile_access",
            side_effect=[
                {cascade_tournament_id},
                {cascade_tournament_id, move_target_tournament_id},
            ],
        ):
            expanded_scope = await superadmin["client"].request(
                "DELETE",
                f"/api/v1/admin/users/{target['user_id']}",
                json={"confirmation": target["email"], "note": "Exercise expanded lock scope."},
                headers=same_origin_request_headers(superadmin["client"]),
            )
        self.assertEqual(expanded_scope.status_code, 409, expanded_scope.text)
        self.assertTrue(expanded_scope.json()["detail"].startswith("Удаление заблокировано"))

        async with session_factory()() as db_session:
            db_session.add_all(
                [
                    AuditLog(
                        actor_user_id=target["user_id"],
                        actor_kind="user",
                        action="admin.test.deleted-author",
                        subject_type="user",
                        subject_id=regular_admin["user_id"],
                        payload={"email": target["email"], "password": "synthetic-secret"},
                    ),
                    AuditLog(
                        actor_user_id=None,
                        actor_kind=None,
                        action="admin.test.legacy-unknown",
                        subject_type="user",
                        subject_id=regular_admin["user_id"],
                        payload={},
                    ),
                    AuditLog(
                        actor_user_id=None,
                        actor_kind="system",
                        action="admin.test.system-author",
                        subject_type="user",
                        subject_id=regular_admin["user_id"],
                        payload={},
                    ),
                ]
            )
            await db_session.commit()

        lock_sql: list[str] = []

        def capture_lock_sql(
            _conn: object,
            _cursor: object,
            statement: str,
            _parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            normalized = statement.lower()
            if "for update" in normalized and (
                "platform.tournaments" in normalized
                or "platform.users" in normalized
            ):
                lock_sql.append(normalized)

        sync_engine = engine().sync_engine
        event.listen(sync_engine, "before_cursor_execute", capture_lock_sql)
        try:
            blocked_history = await superadmin["client"].request(
                "DELETE",
                f"/api/v1/admin/users/{target['user_id']}",
                json={"confirmation": target["email"], "note": "Protect locked tournament history."},
                headers=same_origin_request_headers(superadmin["client"]),
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", capture_lock_sql)
        tournament_lock_indexes = [
            index for index, statement in enumerate(lock_sql)
            if "platform.tournaments" in statement
        ]
        user_lock_indexes = [
            index for index, statement in enumerate(lock_sql)
            if "platform.users" in statement
        ]
        self.assertTrue(tournament_lock_indexes, lock_sql)
        self.assertTrue(user_lock_indexes, lock_sql)
        self.assertLess(max(tournament_lock_indexes), min(user_lock_indexes), lock_sql)
        self.assertIn("order by", lock_sql[tournament_lock_indexes[0]], lock_sql)
        self.assertEqual(blocked_history.status_code, 409, blocked_history.text)
        self.assertEqual(
            blocked_history.json()["detail"]["code"],
            "user_has_locked_tournament_history",
        )

        async with session_factory()() as db_session:
            self.assertIsNotNone(await db_session.get(User, target["user_id"]))
            self.assertIsNotNone(
                await db_session.scalar(
                    select(TournamentParticipant.id).where(
                        TournamentParticipant.tournament_id == cascade_tournament_id,
                        TournamentParticipant.user_id == target["user_id"],
                    )
                )
            )
            self.assertIsNotNone(
                await db_session.scalar(
                    select(TournamentTeamMember.id).where(
                        TournamentTeamMember.tournament_id == move_target_tournament_id,
                        TournamentTeamMember.user_id == target["user_id"],
                    )
                )
            )
            # Remove the synthetic tournaments through their explicit test
            # teardown path, then verify ordinary account deletion separately.
            await db_session.execute(
                delete(Tournament).where(
                    Tournament.id.in_({cascade_tournament_id, move_target_tournament_id})
                )
            )
            await db_session.commit()

        with patch(
            "apps.platform_api.app.api.routes.admin_user_delete.invalidate_user_session_cache"
        ) as invalidate_cache:
            deleted = await superadmin["client"].request(
                "DELETE",
                f"/api/v1/admin/users/{target['user_id']}",
                json={"confirmation": target["email"], "note": "Remove the approved account."},
                headers=same_origin_request_headers(superadmin["client"]),
            )
        self.assertEqual(deleted.status_code, 204, deleted.text)
        invalidate_cache.assert_called_once_with(target["user_id"])

        deleted_author_rows = self._assert_status(
            await superadmin["client"].get(
                "/api/v1/admin/audit-logs",
                params={"action": "admin.test.deleted-author", "actor_kind": "deleted_user"},
            ),
            200,
        )
        self.assertEqual(len(deleted_author_rows), 1)
        self.assertEqual(deleted_author_rows[0]["actor_kind"], "deleted_user")
        self.assertIsNone(deleted_author_rows[0]["actor_user_id"])
        self.assertIsNone(deleted_author_rows[0]["actor_email"])
        self.assertNotIn("email", deleted_author_rows[0]["payload"])
        self.assertNotIn("password", deleted_author_rows[0]["payload"])
        unknown_rows = self._assert_status(
            await superadmin["client"].get(
                "/api/v1/admin/audit-logs",
                params={"action": "admin.test.legacy-unknown", "actor_kind": "unknown"},
            ),
            200,
        )
        system_rows = self._assert_status(
            await superadmin["client"].get(
                "/api/v1/admin/audit-logs",
                params={"action": "admin.test.system-author", "actor_kind": "system"},
            ),
            200,
        )
        self.assertEqual(unknown_rows[0]["actor_kind"], "unknown")
        self.assertEqual(system_rows[0]["actor_kind"], "system")

        async with session_factory()() as db_session:
            self.assertIsNone(await db_session.get(User, target["user_id"]))
            self.assertIsNone(
                await db_session.scalar(
                    select(TournamentParticipant.id).where(
                        TournamentParticipant.tournament_id == move_target_tournament_id,
                        TournamentParticipant.user_id == target["user_id"],
                    )
                )
            )
            self.assertIsNone(
                await db_session.scalar(
                    select(TournamentTeamMember.id).where(
                        TournamentTeamMember.tournament_id == move_target_tournament_id,
                        TournamentTeamMember.user_id == target["user_id"],
                    )
                )
            )
            self.assertEqual(
                await db_session.scalar(
                    select(UserSession.id).where(UserSession.user_id == target["user_id"])
                ),
                None,
            )
            audit = await db_session.scalar(
                select(AuditLog)
                .where(
                    AuditLog.action == "admin.user.delete",
                    AuditLog.subject_id == target["user_id"],
                )
                .order_by(AuditLog.id.desc())
            )
            self.assertIsNotNone(audit)
            self.assertEqual(audit.payload["note"], "Remove the approved account.")
