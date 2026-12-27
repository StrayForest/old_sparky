from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, select

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.main import create_app
from apps.platform_api.app.services.tournament_teams import (
    materialize_assignment_run_teams,
)
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.models import (
    AuditLog,
    Role,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    User,
    UserRole,
)
from python_packages.platform_infra.security import invalidate_user_session_cache
from tests.platform_async_case import (
    PlatformIsolatedAsyncioTestCase,
    next_test_asgi_peer,
    same_origin_request_headers,
)
from tests.platform_integration_password import (
    INTEGRATION_PASSWORD,
    patch_integration_registration_hash,
)


class PlatformTournamentVisibilityApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-visibility-{uuid4().hex[:8]}"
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
                        select(User.id).where(User.email.like(f"{self.prefix}-%@example.com"))
                    )
                ).all()
            )
            if user_ids:
                await db_session.execute(delete(AuditLog).where(AuditLog.actor_user_id.in_(user_ids)))
            await db_session.execute(delete(Tournament).where(Tournament.slug.like(f"{self.prefix}%")))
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
                        "password": self.password,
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

    async def _set_admin_role(self, user_id: str, *, enabled: bool) -> None:
        async with session_factory()() as db_session:
            role = await db_session.scalar(select(Role).where(Role.slug == "admin"))
            self.assertIsNotNone(role, "Admin role is missing.")
            existing = await db_session.scalar(
                select(UserRole).where(
                    UserRole.user_id == user_id,
                    UserRole.role_id == role.id,
                )
            )
            if enabled:
                self.assertIsNone(existing)
                db_session.add(UserRole(user_id=user_id, role_id=role.id))
            else:
                self.assertIsNotNone(existing)
                await db_session.delete(existing)
            await db_session.commit()
        # Production role changes sign the user out. This SQL fixture keeps
        # the same session to exercise ETag changes, so refresh its roles.
        invalidate_user_session_cache(user_id)

    async def _grant_public_creation(self, user_id: str) -> None:
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == user_id))
            self.assertIsNotNone(user, f"User {user_id} is missing.")
            user.public_tournament_credits = 100
            await db_session.commit()

    async def _lock_deadlock_roster(self, slug: str, organizer_user_id: str) -> None:
        now = datetime.now(UTC)
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(select(Tournament).where(Tournament.slug == slug))
            self.assertIsNotNone(tournament, f"Tournament {slug} is missing.")
            second_captain = await db_session.scalar(
                select(User).where(User.email == f"{self.prefix}-second-captain@example.com")
            )
            if second_captain is None:
                second_captain = User(
                    email=f"{self.prefix}-second-captain@example.com",
                    display_name="Second Captain",
                )
                db_session.add(second_captain)
                await db_session.flush()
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
            captain_snapshot = {
                "user_id": organizer_user_id,
                "username": "Visibility Captain",
                "rank": "Oracle",
                "subrank": 3,
                "playtime": "1501-2000",
                "strength": 1000.0,
                "pool": ["Abrams"],
                "roles": ["Carry"],
                "assigned_role": "Carry",
            }
            second_captain_snapshot = {
                **captain_snapshot,
                "user_id": second_captain.id,
                "username": "Second Captain",
            }
            result_snapshot = {
                "teams": [
                    {
                        "team_id": "1",
                        "starter_strength": 1000.0,
                        "starter_average_strength": 1000.0,
                        "captain": captain_snapshot,
                        "starter_slots": [],
                        "reserve_slot": None,
                    },
                    {
                        "team_id": "2",
                        "starter_strength": 1000.0,
                        "starter_average_strength": 1000.0,
                        "captain": second_captain_snapshot,
                        "starter_slots": [],
                        "reserve_slot": None,
                    },
                ],
                "optimization_summary": {
                    "threshold": 0.0,
                    "spread_percent": 0.0,
                    "mad_percent": 0.0,
                    "std_percent": 0.0,
                    "candidate_pool_size": 0,
                    "selected_player_count": 0,
                    "source": "fixture",
                    "pool_step": None,
                    "role_rescue_used": False,
                    "accepted_swap_moves": 0,
                    "accepted_replacement_moves": 0,
                    "accepted_hierarchy_moves": 0,
                    "stage": None,
                },
                "preference_metrics": {
                    "starter_slots_total": 0,
                    "starter_preference_slots_total": 0,
                    "starter_role_restricted_slots_total": 0,
                    "starter_role_match_count": 0,
                    "starter_role_match_rate_percent": 0.0,
                    "starter_desired_slots_total": 0,
                    "starter_desired_slots_with_any_match": 0,
                    "starter_desired_slot_hit_rate_percent": 0.0,
                    "starter_desired_heroes_requested_total": 0,
                    "starter_desired_heroes_hit_total": 0,
                    "starter_desired_hero_hit_rate_percent": 0.0,
                    "starter_preference_slots_fully_honored": 0,
                    "starter_preference_slots_fully_honored_rate_percent": 0.0,
                    "reserve_slots_total": 0,
                    "reserve_desired_slots_total": 0,
                    "reserve_desired_slots_with_any_match": 0,
                },
            }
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
                result_snapshot=result_snapshot,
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

    async def test_public_hub_hides_invite_only_tournaments(self) -> None:
        organizer = await self._register_user("organizer")
        await self._grant_public_creation(str(organizer["user_id"]))
        anonymous = await self._new_client()

        public_tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Visible on the public hub",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        private_tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-b",
                    "description": "Should stay off the public hub",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        listing = self._assert_status(await anonymous.get("/api/v1/tournaments"), 200)
        slugs = {tournament["slug"] for tournament in listing}
        self.assertIn(public_tournament["slug"], slugs)
        self.assertNotIn(private_tournament["slug"], slugs)

    async def test_workspace_can_skip_current_user_without_changing_visibility(self) -> None:
        organizer = await self._register_user("organizer")
        outsider = await self._register_user("outsider")
        anonymous = await self._new_client()
        await self._grant_public_creation(str(organizer["user_id"]))

        public_tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-p",
                    "description": "Public workspace current-user toggle",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        private_tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-i",
                    "description": "Private workspace current-user toggle",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        workspace_params = {
            "participants_limit": 0,
            "workspace_view": "bracket_summary",
        }
        permission_workspace_params = {
            "participants_limit": 0,
            "workspace_view": "bracket",
        }

        # Compare the public wire representation to the same authenticated
        # read with the previous Ready Check projection forced on.
        summary_path = f"/api/v1/tournaments/{public_tournament['slug']}/workspace"
        summary_params = {**workspace_params, "include_current_user": False}
        base_preflight = tournament_routes.workspace_base_preflight

        async def with_ready(*args, **kwargs):
            self.assertFalse(kwargs["include_ready_check"])
            kwargs["include_ready_check"] = True
            return await base_preflight(*args, **kwargs)

        with patch.object(tournament_routes, "workspace_base_preflight", side_effect=with_ready) as full:
            previous = await organizer["client"].get(summary_path, params=summary_params)
        full.assert_awaited_once()
        current = await organizer["client"].get(summary_path, params=summary_params)
        expected = self._assert_status(previous, 200)
        actual = self._assert_status(current, 200)
        expected.pop("server_time")
        actual.pop("server_time")
        self.assertEqual(actual, expected)
        self.assertIsNone(actual["ready_check"])
        self.assertEqual(current.headers["etag"], previous.headers["etag"])
        conditional = await organizer["client"].get(
            summary_path, params=summary_params, headers={"If-None-Match": previous.headers["etag"]},
        )
        self.assertEqual(conditional.status_code, 304)

        default_public_workspace = self._assert_status(
            await outsider["client"].get(
                f"/api/v1/tournaments/{public_tournament['slug']}/workspace",
                params=workspace_params,
            ),
            200,
        )
        default_private_workspace = await outsider["client"].get(
            f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
            params=workspace_params,
        )
        self.assertEqual(default_private_workspace.status_code, 403, default_private_workspace.text)
        anonymous_private_workspace = await anonymous.get(
            f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
            params=workspace_params,
        )
        self.assertEqual(anonymous_private_workspace.status_code, 401, anonymous_private_workspace.text)
        unknown_workspace = await anonymous.get(
            "/api/v1/tournaments/unknown-workspace-slug/workspace",
            params=workspace_params,
        )
        self.assertEqual(unknown_workspace.status_code, 404, unknown_workspace.text)
        default_organizer_workspace = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{public_tournament['slug']}/workspace",
                params=permission_workspace_params,
            ),
            200,
        )
        organizer_private_workspace = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
                params={**permission_workspace_params, "workspace_view": "detail"},
            ),
            200,
        )
        expected_current_user = self._assert_status(
            await outsider["client"].get("/api/v1/users/me"),
            200,
        )
        expected_organizer_current_user = self._assert_status(
            await organizer["client"].get("/api/v1/users/me"),
            200,
        )
        self.assertEqual(default_public_workspace["current_user"], expected_current_user)
        self.assertEqual(
            default_organizer_workspace["current_user"],
            expected_organizer_current_user,
        )
        self.assertIsNone(default_public_workspace["tournament"]["invite_code"])
        self.assertIsNone(organizer_private_workspace["tournament"]["invite_code"])
        private_invites = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{private_tournament['slug']}/invites"
            ),
            200,
        )
        private_invite_code = private_invites[0]["code"]
        second_private_invite = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{private_tournament['slug']}/invites",
                json={"note": "Visibility A/B test", "max_uses": 1, "expires_at": None},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        private_with_code = self._assert_status(
            await outsider["client"].get(
                f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
                params={**workspace_params, "invite_code": private_invite_code},
            ),
            200,
        )
        anonymous_with_code = self._assert_status(
            await anonymous.get(
                f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
                params={**workspace_params, "invite_code": private_invite_code},
            ),
            200,
        )
        self.assertEqual(private_with_code["tournament"]["invite_code"], private_invite_code)
        self.assertEqual(anonymous_with_code["tournament"]["invite_code"], private_invite_code)
        anonymous_with_second_code = self._assert_status(
            await anonymous.get(
                f"/api/v1/tournaments/{private_tournament['slug']}/workspace",
                params={**workspace_params, "invite_code": second_private_invite["code"]},
            ),
            200,
        )
        self.assertEqual(
            anonymous_with_second_code["tournament"]["invite_code"],
            second_private_invite["code"],
        )

        board_path = f"/api/v1/tournaments/{private_tournament['slug']}/workspace"
        board_params = {"workspace_view": "bracket_board", "participants_limit": 0}
        first_board = await anonymous.get(
            board_path, params={**board_params, "invite_code": private_invite_code}
        )
        self.assertEqual(first_board.status_code, 200)
        second_board = await anonymous.get(
            board_path,
            params={**board_params, "invite_code": second_private_invite["code"]},
            headers={"If-None-Match": first_board.headers["etag"]},
        )
        self.assertEqual(second_board.status_code, 200)
        self.assertEqual(second_board.json()["tournament"]["invite_code"], second_private_invite["code"])
        self.assertNotEqual(first_board.headers["etag"], second_board.headers["etag"])

        with (
            patch.object(
                tournament_routes,
                "private_tournament_monthly_remaining",
                new_callable=AsyncMock,
            ) as monthly_remaining,
            patch.object(
                tournament_routes,
                "serialize_current_user",
                new_callable=AsyncMock,
            ) as serialize_current_user,
        ):
            lean_public_workspace = self._assert_status(
                await outsider["client"].get(
                    f"/api/v1/tournaments/{public_tournament['slug']}/workspace",
                    params={**workspace_params, "include_current_user": False},
                ),
                200,
            )
            lean_organizer_workspace = self._assert_status(
                await organizer["client"].get(
                    f"/api/v1/tournaments/{public_tournament['slug']}/workspace",
                    params={
                        **permission_workspace_params,
                        "include_current_user": False,
                    },
                ),
                200,
            )

        monthly_remaining.assert_not_awaited()
        serialize_current_user.assert_not_awaited()
        workspace_pairs = (
            (default_public_workspace, lean_public_workspace),
            (default_organizer_workspace, lean_organizer_workspace),
        )
        for default_workspace, lean_workspace in workspace_pairs:
            default_workspace_without_server_time = {
                **default_workspace,
            }
            lean_workspace_without_server_time = {
                **lean_workspace,
            }
            default_workspace_without_server_time.pop("server_time", None)
            lean_workspace_without_server_time.pop("server_time", None)
            self.assertEqual(
                lean_workspace_without_server_time,
                {**default_workspace_without_server_time, "current_user": None},
            )
            self.assertEqual(
                lean_workspace["tournament"],
                default_workspace["tournament"],
            )
            self.assertEqual(
                lean_workspace["tournament"]["current_user_participant_status"],
                default_workspace["tournament"]["current_user_participant_status"],
            )
            self.assertEqual(
                lean_workspace_without_server_time["bracket"],
                default_workspace_without_server_time["bracket"],
            )
            if lean_workspace["bracket"] is not None:
                self.assertEqual(
                    lean_workspace["bracket"]["can_manage"],
                    default_workspace["bracket"]["can_manage"],
                )
            self.assertEqual(
                lean_workspace["ready_check"],
                default_workspace["ready_check"],
            )
            self.assertEqual(
                lean_workspace["auto_assignment"],
                default_workspace["auto_assignment"],
            )
            self.assertEqual(
                lean_workspace["current_user_active_commitment"],
                default_workspace["current_user_active_commitment"],
            )
            self.assertEqual(
                lean_workspace["participants_available"],
                default_workspace["participants_available"],
            )

        self.assertTrue(default_public_workspace["participants_available"])
        self.assertTrue(private_with_code["participants_available"])
        self.assertTrue(anonymous_with_code["participants_available"])
        self.assertTrue(default_organizer_workspace["bracket"]["can_manage"])
        self.assertIsNotNone(default_organizer_workspace["ready_check"])
        self.assertIsNotNone(default_organizer_workspace["auto_assignment"])

    async def test_bracket_conditional_response_rechecks_private_access_after_revoke(self) -> None:
        organizer = await self._register_user("etag-organizer")
        active_member = await self._register_user("etag-member")
        outsider = await self._register_user("etag-outsider")
        admin = await self._register_user("etag-admin")
        anonymous = await self._new_client()
        await self._set_admin_role(admin["user_id"], enabled=True)

        tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-e",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        invite = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/invites"),
            200,
        )[0]
        code = invite["code"]

        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/participants/manage",
                json={
                    "user_email": active_member["email"],
                    "entry_type": "solo",
                    "team_name": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        initial = await anonymous.get(
            f"/api/v1/tournaments/{slug}/bracket",
            params={"invite_code": code},
        )
        self.assertEqual(initial.status_code, 200, initial.text)
        etag = initial.headers.get("etag")
        self.assertIsNotNone(etag)
        self.assertEqual(initial.headers.get("cache-control"), "private, no-cache")
        self.assertIn('"matches"', initial.text)

        board_path = f"/api/v1/tournaments/{slug}/workspace"
        board_params = {
            "workspace_view": "bracket_board",
            "participants_limit": 0,
            "include_current_user": False,
        }
        bearer_params = {**board_params, "invite_code": code}
        board = await anonymous.get(board_path, params=bearer_params)
        self.assertEqual(board.status_code, 200)
        self.assertFalse(board.json()["bracket"]["can_manage"])
        board_etag = board.headers["etag"]
        self.assertNotIn(code, board_etag)
        unchanged = await anonymous.get(
            board_path, params=bearer_params, headers={"If-None-Match": board_etag}
        )
        self.assertEqual(unchanged.status_code, 304)
        self.assertEqual(unchanged.content, b"")
        self.assertEqual(unchanged.headers["etag"], board_etag)
        for response in (board, unchanged):
            with self.subTest(status=response.status_code):
                self.assertEqual(response.headers["cache-control"], "private, no-cache")
                # CORS can add Origin to the application's Vary fields.
                vary = {field.strip().lower() for field in response.headers["vary"].split(",")}
                self.assertIn("cookie", vary)
                self.assertIn("accept-encoding", vary)

        self._assert_status(
            await organizer["client"].delete(
                f"/api/v1/tournaments/{slug}/invites/{invite['id']}",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            204,
        )

        # Losing the bearer grant must not turn the old validator into a
        # successful 304. The application must not attach the private
        # representation headers to these authorization failures.
        for client, expected_status, label in (
            (anonymous, 401, "anonymous"),
            (outsider["client"], 403, "authenticated-outsider"),
        ):
            denied = await client.get(
                board_path, params=bearer_params, headers={"If-None-Match": board_etag}
            )
            self.assertEqual(denied.status_code, expected_status)
            self.assertNotIn("etag", denied.headers)
            self.assertNotIn(code, denied.text)
            for code_label, params in (
                ("no-code", {}),
                ("same-revoked-code", {"invite_code": code}),
                ("old-code-case", {"invite_code": code.lower()}),
            ):
                for validator in (etag, "*"):
                    with self.subTest(
                        viewer=label,
                        code=code_label,
                        validator=validator,
                    ):
                        response = await client.get(
                            f"/api/v1/tournaments/{slug}/bracket",
                            params=params,
                            headers={"If-None-Match": validator},
                        )
                        self.assertEqual(response.status_code, expected_status, response.text)
                        self.assertNotEqual(response.status_code, 304)
                        self.assertNotIn("etag", response.headers)
                        self.assertNotIn("cache-control", response.headers)
                        self.assertNotIn(code, response.text)

        # Membership and platform-admin authority remain independent of the
        # revoked bearer. Both should receive the current representation, and
        # conditional requests are allowed to return 304 only after that
        # independent authorization succeeds.
        member_bracket = await active_member["client"].get(
            f"/api/v1/tournaments/{slug}/bracket"
        )
        self.assertEqual(member_bracket.status_code, 200, member_bracket.text)
        self.assertFalse(member_bracket.json()["can_manage"])
        self.assertEqual(member_bracket.headers.get("etag"), etag)

        admin_bracket = await admin["client"].get(
            f"/api/v1/tournaments/{slug}/bracket"
        )
        self.assertEqual(admin_bracket.status_code, 200, admin_bracket.text)
        self.assertTrue(admin_bracket.json()["can_manage"])
        self.assertEqual(admin_bracket.headers.get("etag"), etag)

        for client, expected_can_manage, label in (
            (active_member["client"], False, "active-member"),
            (admin["client"], True, "admin"),
        ):
            for validator in (etag, "*"):
                with self.subTest(viewer=label, validator=validator):
                    response = await client.get(
                        f"/api/v1/tournaments/{slug}/bracket",
                        headers={"If-None-Match": validator},
                    )
                    self.assertIn(response.status_code, (200, 304), response.text)
                    if response.status_code == 200:
                        self.assertEqual(response.json()["can_manage"], expected_can_manage)
                        self.assertIn('"matches"', response.text)
                    else:
                        self.assertEqual(response.content, b"")
                        self.assertEqual(response.headers.get("etag"), etag)
                        self.assertEqual(
                            response.headers.get("cache-control"),
                            "private, no-cache",
                        )

        member_board = await active_member["client"].get(board_path, params=board_params)
        self.assertEqual(member_board.status_code, 200)
        self.assertFalse(member_board.json()["bracket"]["capabilities"]["can_manage"])
        await self._set_admin_role(active_member["user_id"], enabled=True)
        promoted_board = await active_member["client"].get(
            board_path,
            params=board_params,
            headers={"If-None-Match": member_board.headers["etag"]},
        )
        self.assertEqual(promoted_board.status_code, 200)
        self.assertTrue(promoted_board.json()["bracket"]["capabilities"]["can_manage"])
        self.assertNotEqual(promoted_board.headers["etag"], member_board.headers["etag"])

        await self._set_admin_role(active_member["user_id"], enabled=False)
        demoted_board = await active_member["client"].get(
            board_path,
            params=board_params,
            headers={"If-None-Match": promoted_board.headers["etag"]},
        )
        self.assertEqual(demoted_board.status_code, 200)
        self.assertFalse(demoted_board.json()["bracket"]["capabilities"]["can_manage"])
        self.assertNotEqual(demoted_board.headers["etag"], promoted_board.headers["etag"])

    async def test_invite_only_summary_requires_auth_and_scopes_roster_reads(self) -> None:
        organizer = await self._register_user("organizer")
        outsider = await self._register_user("outsider")
        anonymous = await self._new_client()

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Invite-only visibility checks",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament_payload["slug"]

        anonymous_detail = await anonymous.get(f"/api/v1/tournaments/{slug}")
        self.assertEqual(anonymous_detail.status_code, 401, anonymous_detail.text)
        self.assertIn(
            "Authentication required to view invite-only tournaments.",
            anonymous_detail.json()["detail"],
        )

        summary_payload = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(summary_payload["slug"], slug)
        self.assertEqual(summary_payload["visibility"], "invite_only")

        blocked_participants = await outsider["client"].get(f"/api/v1/tournaments/{slug}/participants")
        self.assertEqual(blocked_participants.status_code, 403, blocked_participants.text)
        self.assertIn(
            "Tournament roster, bracket, and match data require a valid invite code, active membership, the organizer role, or a platform admin role.",
            blocked_participants.json()["detail"],
        )

        blocked_matches = await outsider["client"].get(f"/api/v1/tournaments/{slug}/matches")
        self.assertEqual(blocked_matches.status_code, 403, blocked_matches.text)
        self.assertIn(
            "Tournament roster, bracket, and match data require a valid invite code, active membership, the organizer role, or a platform admin role.",
            blocked_matches.json()["detail"],
        )
        blocked_bracket = await outsider["client"].get(f"/api/v1/tournaments/{slug}/bracket")
        self.assertEqual(blocked_bracket.status_code, 403, blocked_bracket.text)
        self.assertIn(
            "Tournament roster, bracket, and match data require a valid invite code, active membership, the organizer role, or a platform admin role.",
            blocked_bracket.json()["detail"],
        )
        scoped_workspace = await outsider["client"].get(f"/api/v1/tournaments/{slug}/workspace")
        self.assertEqual(scoped_workspace.status_code, 403, scoped_workspace.text)

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        invite_payload = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/invites",
                json={"note": "Visibility test", "max_uses": 1, "expires_at": None},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        anonymous_invite_result = self._assert_status(
            await anonymous.post(
                "/api/v1/tournaments/invites/claim",
                json={"code": invite_payload["code"], "entry_type": "solo", "team_name": None},
                headers=same_origin_request_headers(anonymous),
            ),
            201,
        )
        self.assertEqual(anonymous_invite_result["tournament"]["slug"], slug)
        self.assertEqual(anonymous_invite_result["tournament"]["invite_code"], invite_payload["code"])

        self._assert_status(
            await outsider["client"].post(
                "/api/v1/tournaments/invites/claim",
                json={"code": invite_payload["code"], "entry_type": "solo", "team_name": None},
                headers=same_origin_request_headers(outsider["client"]),
            ),
            201,
        )
        self._assert_status(
            await outsider["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo", "invite_code": invite_payload["code"]},
                headers=same_origin_request_headers(outsider["client"]),
            ),
            201,
        )

        participant_workspace = self._assert_status(
            await outsider["client"].get(
                f"/api/v1/tournaments/{slug}/workspace",
                params={"participants_limit": 0, "workspace_view": "bracket_summary"},
            ),
            200,
        )
        self.assertIsNone(participant_workspace["tournament"]["invite_code"])

        visible_participants = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/participants"),
            200,
        )
        self.assertEqual(len(visible_participants), 1)
        self.assertEqual(visible_participants[0]["user_id"], outsider["user_id"])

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
                    "title": "Invite opener",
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
        self.assertEqual(created_match["title"], "Invite opener")

        visible_matches = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/matches"),
            200,
        )
        self.assertEqual(len(visible_matches), 1)
        self.assertEqual(visible_matches[0]["title"], "Invite opener")
        visible_bracket = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertEqual(visible_bracket["status"], "ready")
        self.assertEqual(len(visible_bracket["matches"]), 1)
        visible_workspace = self._assert_status(
            await outsider["client"].get(f"/api/v1/tournaments/{slug}/workspace"),
            200,
        )
        self.assertTrue(visible_workspace["participants_available"])
        self.assertEqual(visible_workspace["participants_total"], 1)
        self.assertEqual(len(visible_workspace["participants"]), 1)
        self.assertEqual(visible_workspace["bracket"]["status"], "ready")
        self.assertEqual(len(visible_workspace["bracket"]["matches"]), 1)
        self.assertIsNone(visible_workspace["auto_assignment"])
        current_user = self._assert_status(
            await outsider["client"].get("/api/v1/users/me"),
            200,
        )
        self.assertEqual(visible_workspace["current_user"], current_user)

        detail_workspace = self._assert_status(
            await outsider["client"].get(
                f"/api/v1/tournaments/{slug}/workspace?participants_limit=0&workspace_view=detail"
            ),
            200,
        )
        self.assertTrue(detail_workspace["participants_available"])
        self.assertEqual(detail_workspace["participants_total"], 1)
        self.assertEqual(len(detail_workspace["participants"]), 0)
        self.assertEqual(detail_workspace["bracket"]["status"], "ready")
        self.assertEqual(detail_workspace["bracket"]["revision"], visible_workspace["bracket"]["revision"])
        self.assertEqual(detail_workspace["bracket"]["matches"], [])

        shell_workspace = self._assert_status(
            await outsider["client"].get(
                f"/api/v1/tournaments/{slug}/workspace?participants_limit=0&workspace_view=bracket_summary"
            ),
            200,
        )
        self.assertTrue(shell_workspace["participants_available"])
        self.assertEqual(shell_workspace["participants_total"], 1)
        self.assertEqual(shell_workspace["participants"], [])
        self.assertEqual(shell_workspace["bracket"]["status"], "ready")
        self.assertEqual(shell_workspace["bracket"]["revision"], visible_workspace["bracket"]["revision"])
        self.assertEqual(shell_workspace["bracket"]["teams"], [])
        self.assertEqual(shell_workspace["bracket"]["matches"], [])
        self.assertIsNone(shell_workspace["ready_check"])
        self.assertIsNone(shell_workspace["auto_assignment"])

        organizer_workspace = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/workspace"),
            200,
        )
        self.assertEqual(organizer_workspace["auto_assignment"]["published_run"]["status"], "locked")

        workspace_path = f"/api/v1/tournaments/{slug}/workspace"
        params = {"participants_limit": 0, "include_current_user": False}
        for viewer, manager in ((organizer["client"], True), (outsider["client"], False)):
            with self.subTest(manager=manager):
                full = await viewer.get(workspace_path, params=params)
                self.assertEqual(full.status_code, 200)
                expected = full.json()
                self.assertEqual(len(expected["bracket"]["matches"]), 1)
                self.assertEqual(len(expected["bracket"]["teams"]), 2)
                for team in expected["bracket"]["teams"]:
                    self.assertTrue(team["members"])
                    team["members"] = []

                with (
                    patch.object(tournament_routes, "deadlock_assignment_member_profiles") as profiles,
                    patch.object(tournament_routes, "deadlock_auto_assignment_state_runs_for_tournament") as runs,
                ):
                    board = await viewer.get(
                        workspace_path,
                        params={**params, "workspace_view": "bracket_board"},
                        headers={"If-None-Match": full.headers["etag"]},
                    )
                profiles.assert_not_awaited()
                runs.assert_not_awaited()
                self.assertEqual(board.status_code, 200)
                self.assertNotEqual(board.headers["etag"], full.headers["etag"])
                self.assertLess(len(board.content), len(full.content))
                actual = board.json()
                self.assertEqual(actual["bracket"]["capabilities"]["can_manage"], manager)
                self.assertEqual(actual["bracket"], expected["bracket"])
                self.assertEqual(actual["state_version"], expected["state_version"])
                self.assertEqual(actual["tournament"], expected["tournament"])
                self.assertIsNone(actual["ready_check"])
                self.assertIsNone(actual["auto_assignment"])

    async def test_admin_can_read_invite_only_roster_and_matches_without_joining(self) -> None:
        organizer = await self._register_user("organizer")
        managed_player = await self._register_user("player")
        admin_user = await self._register_user("admin")
        await self._set_admin_role(admin_user["user_id"], enabled=True)

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Admin visibility checks",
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
        invites = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/invites"),
            200,
        )
        self.assertEqual(len(invites), 1)
        self._assert_status(
            await managed_player["client"].post(
                "/api/v1/tournaments/invites/claim",
                json={
                    "code": invites[0]["code"],
                    "entry_type": "solo",
                    "team_name": None,
                },
                headers=same_origin_request_headers(managed_player["client"]),
            ),
            201,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/participants/manage",
                json={
                    "user_email": managed_player["email"],
                    "entry_type": "solo",
                    "team_name": None,
                },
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
                    "title": "Admin visible match",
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

        admin_summary = self._assert_status(
            await admin_user["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(admin_summary["slug"], slug)

        admin_participants = self._assert_status(
            await admin_user["client"].get(f"/api/v1/tournaments/{slug}/participants"),
            200,
        )
        self.assertEqual(len(admin_participants), 1)
        self.assertEqual(admin_participants[0]["user_id"], managed_player["user_id"])

        admin_matches = self._assert_status(
            await admin_user["client"].get(f"/api/v1/tournaments/{slug}/matches"),
            200,
        )
        self.assertEqual(len(admin_matches), 1)
        self.assertEqual(admin_matches[0]["title"], "Admin visible match")
