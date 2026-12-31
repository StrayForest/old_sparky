from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, event, select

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
    TournamentParticipant,
    User,
    UserRole,
)
from tests.platform_async_case import (
    PlatformIsolatedAsyncioTestCase,
    next_test_asgi_peer,
    same_origin_request_headers,
)
from tests.platform_integration_password import (
    INTEGRATION_PASSWORD,
    patch_integration_registration_hash,
)


class PlatformBracketGraphApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-bg-{uuid4().hex[:8]}"
        self.password = INTEGRATION_PASSWORD
        self.app = create_app()
        self.clients = AsyncExitStack()
        await self._cleanup()

    async def asyncTearDown(self) -> None:
        await self.clients.aclose()
        await self._cleanup()
        await dispose_engine()

    async def _cleanup(self) -> None:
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

    async def _client(self) -> httpx.AsyncClient:
        return await self.clients.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=next_test_asgi_peer()),
                base_url="https://testserver",
            )
        )

    def _payload(self, response: httpx.Response, status_code: int):
        self.assertEqual(response.status_code, status_code, response.text)
        return response.json() if response.content else None

    async def _register(self, label: str) -> dict[str, object]:
        client = await self._client()
        with patch_integration_registration_hash():
            payload = self._payload(
                await client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": f"{self.prefix}-{label}@example.com",
                        "password": self.password,
                        "display_name": f"test-{label}"[:15],
                    },
                    headers=same_origin_request_headers(client),
                ),
                201,
            )
        return {"client": client, "user_id": payload["user"]["id"]}

    async def _grant_role(self, user_id: str, role_slug: str) -> None:
        async with session_factory()() as db_session:
            role = await db_session.scalar(
                select(Role).where(Role.slug == role_slug)
            )
            self.assertIsNotNone(role)
            db_session.add(UserRole(user_id=user_id, role_id=role.id))
            await db_session.commit()

    async def _grant_public_creation(self, user_id: str) -> None:
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == user_id))
            self.assertIsNotNone(user)
            user.public_tournament_credits = 100
            await db_session.commit()

    async def _lock_eight_team_roster(
        self,
        *,
        organizer_user_id: str,
        slug: str,
        reserve_user_id: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        strengths = (800, 700, 600, 500, 400, 300, 200, 100)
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
                teams_count=8,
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
                summary_text="Eight-team strength bracket fixture.",
                result_snapshot={
                    "teams": [
                        {
                            "team_id": str(index),
                            "starter_strength": strength,
                            "starter_average_strength": strength / 6,
                        }
                        for index, strength in enumerate(strengths, start=1)
                    ]
                },
                candidate_pool_user_ids=[],
                leftover_user_ids=[],
            )
            if reserve_user_id is not None:
                db_session.add(TournamentParticipant(
                    tournament_id=tournament.id, user_id=reserve_user_id, status="confirmed",
                ))
                assignment_run.result_snapshot["teams"][0]["reserve_slot"] = {
                    "assigned_player": {"user_id": reserve_user_id},
                }
            db_session.add(assignment_run)
            await db_session.flush()
            await materialize_assignment_run_teams(
                db_session,
                tournament=tournament,
                run_row=assignment_run,
                now=now,
            )
            await db_session.commit()

    async def test_full_graph_progression_recovery_and_revision(self) -> None:
        organizer = await self._register("organizer")
        admin = await self._register("admin")
        spectator = await self._register("spectator")
        await self._grant_role(str(admin["user_id"]), "admin")
        await self._grant_public_creation(str(organizer["user_id"]))

        tournament = self._payload(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-cup",
                    "description": "Full bracket graph integration fixture.",
                    "visibility": "public",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_eight_team_roster(
            organizer_user_id=str(organizer["user_id"]),
            slug=slug,
            reserve_user_id=str(spectator["user_id"]),
        )

        opening = self._payload(
            await admin["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-opening-round",
                headers=same_origin_request_headers(admin["client"]),
            ),
            201,
        )
        self.assertEqual(len(opening), 4)

        bracket = self._payload(
            await admin["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertTrue(bracket["can_manage"])
        self.assertEqual(bracket["revision"], 1)
        self.assertEqual(len(bracket["matches"]), 7)
        self.assertEqual(
            [
                (match["team_a_id"], match["team_b_id"])
                for match in bracket["matches"]
                if match["round_number"] == 1
            ],
            [("1", "8"), ("4", "5"), ("3", "6"), ("2", "7")],
        )
        self.assertEqual(
            [team["starter_strength"] for team in bracket["teams"]],
            [800, 700, 600, 500, 400, 300, 200, 100],
        )

        spectator_bracket = self._payload(
            await spectator["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertFalse(spectator_bracket["can_manage"])
        reorder_removed = await admin["client"].patch(
            f"/api/v1/tournaments/{slug}/bracket/rounds/1",
            json={
                "ordered_team_ids": ["1", "4", "8", "5", "3", "6", "2", "7"],
                "expected_revision": 1,
            },
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(reorder_removed.status_code, 404, reorder_removed.text)
        reset_removed = await admin["client"].post(
            f"/api/v1/tournaments/{slug}/bracket/rounds/1/reset",
            json={"expected_revision": 1},
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(reset_removed.status_code, 404, reset_removed.text)

        quarterfinals = [
            match for match in bracket["matches"] if match["round_number"] == 1
        ]
        score_path = f"/api/v1/tournaments/{slug}/matches/{quarterfinals[0]['id']}/report"
        score = {"home_score": 2, "away_score": 0, "expected_revision": 1}
        denied = await spectator["client"].post(
            score_path,
            params={"return_bracket": "summary"},
            json=score,
            headers=same_origin_request_headers(spectator["client"]),
        )
        self.assertEqual(denied.status_code, 403, denied.text)
        unacceptable = await admin["client"].post(
            score_path,
            params={"return_bracket": "summary"},
            json=score,
            headers={**same_origin_request_headers(admin["client"]), "Accept-Encoding": "*;q=0"},
        )
        self.assertEqual(unacceptable.status_code, 406, unacceptable.text)
        # A response failure after flush must not leave the score committed.
        with patch.object(tournament_routes, "encoded_bracket_summary", side_effect=HTTPException(503)):
            failed = await admin["client"].post(
                score_path,
                params={"return_bracket": "summary"},
                json=score,
                headers=same_origin_request_headers(admin["client"]),
            )
        self.assertEqual(failed.status_code, 503, failed.text)
        invalid_score = await admin["client"].post(
            f"/api/v1/tournaments/{slug}/matches/{quarterfinals[0]['id']}/report",
            json={
                "home_score": 1,
                "away_score": 0,
                "expected_revision": 1,
            },
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(invalid_score.status_code, 422, invalid_score.text)

        with patch.object(tournament_routes, "load_bracket_summary_rows") as summary:
            legacy = self._payload(
                await admin["client"].post(
                    score_path, json=score, headers=same_origin_request_headers(admin["client"]),
                ),
                200,
            )
        summary.assert_not_awaited()
        self.assertEqual(legacy["id"], quarterfinals[0]["id"])
        self.assertNotIn("matches", legacy)
        stale = await admin["client"].post(
            score_path,
            params={"return_bracket": "summary"},
            json=score,
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(stale.status_code, 409, stale.text)

        reopened = self._payload(
            await admin["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{quarterfinals[0]['id']}/status",
                json={"status": "scheduled", "expected_revision": 2},
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertEqual(reopened["status"], "scheduled")
        bracket = self._payload(
            await admin["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        semifinal = next(
            match
            for match in bracket["matches"]
            if match["round_number"] == 2 and match["match_order"] == 1
        )
        self.assertIsNone(semifinal["team_a_id"])

        self._payload(
            await admin["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{quarterfinals[0]['id']}/report",
                json={
                    "home_score": 0,
                    "away_score": 2,
                    "expected_revision": 3,
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        projection_sql = []
        build = tournament_routes.build_tournament_bracket_response

        async def capture_projection(db_session, **kwargs):
            connection = (await db_session.connection()).sync_connection

            def record(_conn, _cursor, statement, _params, _context, _many):
                projection_sql.append(statement)

            event.listen(connection, "before_cursor_execute", record)
            try:
                return await build(db_session, **kwargs)
            finally:
                event.remove(connection, "before_cursor_execute", record)

        with patch.object(tournament_routes, "build_tournament_bracket_response", capture_projection):
            response = await admin["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{quarterfinals[1]['id']}/report",
                params={"return_bracket": "summary"},
                json={"home_score": 2, "away_score": 1, "expected_revision": 4, "note": "Private report."},
                headers={
                    **same_origin_request_headers(admin["client"]),
                    "Accept-Encoding": "gzip, identity;q=0",
                    "If-None-Match": "*",
                },
            )
        reported = self._payload(response, 200)
        self.assertEqual(len(projection_sql), 2)
        self.assertIn("tournament_matches", projection_sql[0])
        self.assertIn("tournament_teams", projection_sql[1])
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertIn("no-store", response.headers["cache-control"])
        self.assertNotIn("etag", response.headers)
        self.assertNotIn("Private report.", response.text)
        self.assertTrue(all(not team["members"] for team in reported["teams"]))
        self.assertEqual(reported["revision"], 5)
        self.assertEqual(
            reported,
            self._payload(await admin["client"].get(f"/api/v1/tournaments/{slug}/bracket?teams_view=summary"), 200),
        )
        bracket = self._payload(
            await admin["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        semifinal = next(
            match
            for match in bracket["matches"]
            if match["round_number"] == 2 and match["match_order"] == 1
        )
        self.assertEqual(
            (semifinal["team_a_id"], semifinal["team_b_id"]),
            ("8", "4"),
        )

        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "in_progress"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._payload(
            await admin["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal['id']}/status",
                json={"status": "live", "expected_revision": 5},
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        blocked_recovery = await admin["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{quarterfinals[0]['id']}/status",
            json={"status": "scheduled", "expected_revision": 6},
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(blocked_recovery.status_code, 409, blocked_recovery.text)
        # Team 1 lost to team 8. Its reserve still has a roster shortcut,
        # even though there is no active date commitment for this user.
        guest = await self._client()
        for view in ("detail", "bracket_summary", "bracket_board"):
            path = (
                f"/api/v1/tournaments/{slug}/workspace?workspace_view={view}"
                "&include_current_user=false&participants_limit=0"
            )
            member = await spectator["client"].get(path)
            workspace = self._payload(member, 200)
            self.assertIsNone(workspace["current_user_active_commitment"])
            self.assertEqual(workspace["tournament"]["current_user_team_id"], "1")
            self.assertTrue(workspace["tournament"]["current_user_is_substitute"])
            self.assertNotIn("current_user_team_id", workspace["bracket"])
            validator = {"If-None-Match": member.headers["etag"]}
            self._payload(await spectator["client"].get(path, headers=validator), 304)
            anonymous = self._payload(await guest.get(path, headers=validator), 200)
            self.assertIsNone(anonymous["tournament"]["current_user_team_id"])
            self.assertFalse(anonymous["tournament"]["current_user_is_substitute"])

    async def test_score_report_advances_bracket_without_starting_match_or_tournament(self) -> None:
        organizer = await self._register("simple-organizer")
        await self._grant_public_creation(str(organizer["user_id"]))

        tournament = self._payload(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-simple-cup",
                    "description": "Simplified bracket report fixture.",
                    "visibility": "public",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "semifinal_format": "bo5",
                    "final_format": "bo1",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        await self._lock_eight_team_roster(
            organizer_user_id=str(organizer["user_id"]),
            slug=slug,
        )

        opening = self._payload(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-opening-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        scheduled = self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{opening[0]['id']}/schedule",
                json={
                    "scheduled_at": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                    "expected_revision": 1,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(scheduled["status"], "scheduled")

        current_bracket = self._payload(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertEqual(current_bracket["revision"], 2)

        stale_report = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/{opening[0]['id']}/report",
            json={
                "home_score": 2,
                "away_score": 0,
                "expected_revision": 1,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(stale_report.status_code, 409, stale_report.text)
        self.assertIn(
            "Bracket changed in another session", stale_report.json()["detail"]
        )

        reported = self._payload(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{opening[0]['id']}/report",
                json={
                    "home_score": 2,
                    "away_score": 0,
                    "expected_revision": current_bracket["revision"],
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(reported["status"], "completed")
        self.assertEqual(reported["winner_side"], "home")

        bracket = self._payload(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertEqual(bracket["status"], "ready")
        self.assertEqual(bracket["revision"], 3)
        semifinal = next(
            match
            for match in bracket["matches"]
            if match["round_number"] == 2 and match["match_order"] == 1
        )
        self.assertEqual(semifinal["team_a_id"], opening[0]["home_team_id"])
        self.assertEqual(tournament["semifinal_format"], "bo5")
        self.assertEqual([m["match_format"] for m in bracket["matches"]], ["bo3"] * 4 + ["bo5"] * 2 + ["bo1"])
        await self._exercise_inline_edits(slug, organizer["client"], bracket)

    async def _exercise_inline_edits(self, slug, owner, bracket):
        admin = await self._register("score-admin")
        await self._grant_role(str(admin["user_id"]), "admin")
        other = await self._register("other-org")
        await self._grant_role(str(other["user_id"]), "organizer")
        player = await self._register("player")
        guest = await self._client()
        base = f"/api/v1/tournaments/{slug}"
        ids = [m["id"] for m in bracket["matches"]]
        paths = [f"/matches/{match_id}/report?return_bracket=summary" for match_id in ids]
        schedule = f"/matches/{ids[1]}/schedule?return_bracket=summary"
        round_path = "/rounds/1/schedule"
        start = datetime.now(UTC) + timedelta(days=1)
        first = start.isoformat()
        second = (start + timedelta(hours=1)).isoformat()
        final = (start + timedelta(hours=2)).isoformat()
        revision = bracket["revision"]

        def write(client, path, body):
            return client.request(
                "POST" if "/report?" in path else "PATCH",
                base + path,
                json={**body, "expected_revision": revision},
                headers=same_origin_request_headers(client),
            )

        def series(home, away):
            return {"home_score": home, "away_score": away, "series_score": True}

        async def change(path, body, expected=200):
            nonlocal revision
            response = await write(owner, path, body)
            graph = self._payload(response, expected)
            if expected != 200:
                return
            revision += 1
            self.assertEqual(graph["revision"], revision)
            self.assertIn("no-store", response.headers["cache-control"])
            return graph["matches"]

        viewer_url = base + "/bracket?teams_view=summary"
        initial = await guest.get(viewer_url)
        self.assertFalse(self._payload(initial, 200)["can_manage"])
        for client, expected in ((guest, 401), (other["client"], 403), (player["client"], 403)):
            for path, body in (
                (round_path, {"scheduled_at": first}),
                (schedule, {"scheduled_at": first}),
                (paths[1], series(1, 0)),
            ):
                self._payload(await write(client, path, body), expected)

        # Two independent sessions race for one revision. Only one batch commits.
        raced = await asyncio.gather(
            write(owner, round_path, {"scheduled_at": first}),
            write(admin["client"], round_path, {"scheduled_at": second}),
        )
        self.assertEqual(sorted(r.status_code for r in raced), [200, 409])
        revision += 1
        fresh = await guest.get(viewer_url, headers={"If-None-Match": initial.headers["etag"]})
        refreshed = self._payload(fresh, 200)
        self.assertEqual(refreshed["revision"], revision)
        self.assertEqual(refreshed["matches"], next(r.json()["matches"] for r in raced if r.status_code == 200))
        opening = refreshed["matches"][:4]
        self.assertTrue(opening[0]["schedule_override"])
        self.assertEqual(opening[0]["scheduled_at"], bracket["matches"][0]["scheduled_at"])
        committed_time = first if raced[0].status_code == 200 else second
        for index, match in enumerate(opening):
            self.assertEqual(datetime.fromisoformat(match["round_scheduled_at"]), datetime.fromisoformat(committed_time))
            if index:
                self.assertFalse(match["schedule_override"])
                self.assertEqual(match["scheduled_at"], match["round_scheduled_at"])

        matches = await change(round_path, {"scheduled_at": first, "keep_overrides": False})
        for match in matches[:4]:
            self.assertFalse(match["schedule_override"])
            self.assertEqual(match["scheduled_at"], match["round_scheduled_at"])
            self.assertEqual(datetime.fromisoformat(match["scheduled_at"]), start)
        await change(schedule, {"scheduled_at": None})
        matches = await change(round_path, {"scheduled_at": second, "keep_overrides": True})
        self.assertTrue(matches[1]["schedule_override"])
        self.assertIsNone(matches[1]["scheduled_at"])
        self.assertEqual(matches[0]["scheduled_at"], matches[1]["round_scheduled_at"])
        matches = await change(schedule, {"inherit_round": True})
        self.assertFalse(matches[1]["schedule_override"])
        self.assertEqual(matches[1]["scheduled_at"], matches[0]["scheduled_at"])
        await change("/rounds/2/schedule", {"scheduled_at": first}, 422)
        await change("/rounds/2/schedule", {"scheduled_at": final})
        await change(round_path, {"scheduled_at": (start + timedelta(days=1)).isoformat()}, 422)
        await change(round_path, {"scheduled_at": (start - timedelta(days=2)).isoformat()}, 422)
        await change(schedule, {"scheduled_at": first})
        matches = await change(round_path, {"scheduled_at": None, "keep_overrides": False})
        self.assertTrue(all(m["scheduled_at"] is None and not m["schedule_override"] for m in matches[:4]))

        await change(paths[4], series(1, 1), 409)
        await change(paths[1], series(2, 2), 422)
        await change(paths[1], series(3, 0), 422)
        matches = await change(paths[1], series(1, 1))
        self.assertEqual(matches[1]["status"], "live")
        self.assertIsNone(matches[1]["winner_team_id"])
        self.assertIsNone(matches[4]["team_b_id"])
        matches = await change(paths[1], series(0, 0))
        self.assertEqual(matches[1]["status"], "scheduled")
        self.assertIsNone(matches[1]["score_a"])
        matches = await change(paths[0], series(0, 2))
        self.assertEqual(matches[4]["team_a_id"], matches[0]["team_b_id"])
        matches = await change(paths[0], series(1, 0))
        self.assertIsNone(matches[4]["team_a_id"])
        for path in paths[:4]:
            await change(path, series(2, 0))
        matches = await change(paths[4], series(2, 2))
        self.assertEqual(matches[4]["status"], "live")
        await change(paths[0], series(0, 2), 409)
        matches = await change(paths[0], series(2, 1))
        self.assertEqual((matches[4]["score_a"], matches[4]["score_b"]), (2, 2))
        for path in paths[4:6]:
            await change(path, series(3, 2))
        matches = await change(paths[6], series(0, 1))
        self.assertEqual(matches[6]["status"], "completed")
        await change(paths[6], series(1, 0), 409)
        await change(round_path, {"scheduled_at": first}, 409)

    async def test_bracket_contract_exposes_terminal_lifecycle_and_capabilities(self) -> None:
        organizer = await self._register("capability-organizer")
        await self._grant_public_creation(str(organizer["user_id"]))

        tournament = self._payload(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-cap-cup",
                    "description": "Bracket lifecycle capability fixture.",
                    "visibility": "public",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = tournament["slug"]
        for next_status in ("registration_open", "registration_closed"):
            self._payload(
                await organizer["client"].patch(
                    f"/api/v1/tournaments/{slug}/status",
                    json={"status": next_status},
                    headers=same_origin_request_headers(organizer["client"]),
                ),
                200,
            )
        await self._lock_eight_team_roster(
            organizer_user_id=str(organizer["user_id"]),
            slug=slug,
        )
        opening = self._payload(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-opening-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        bracket = self._payload(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertEqual(bracket["tournament_status"], "registration_closed")
        self.assertEqual(bracket["capabilities"], {
            "can_manage": True,
            "can_schedule_matches": True,
            "can_report_matches": True,
        })

        self._payload(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "cancelled"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        terminal_bracket = self._payload(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket"),
            200,
        )
        self.assertEqual(terminal_bracket["status"], "ready")
        self.assertEqual(terminal_bracket["tournament_status"], "cancelled")
        self.assertEqual(terminal_bracket["capabilities"], {
            "can_manage": False,
            "can_schedule_matches": False,
            "can_report_matches": False,
        })

        for path, payload in (
            (
                f"/api/v1/tournaments/{slug}/rounds/1/schedule",
                {"scheduled_at": None, "expected_revision": terminal_bracket["revision"]},
            ),
            (
                f"/api/v1/tournaments/{slug}/matches/{opening[0]['id']}/schedule",
                {"scheduled_at": None, "expected_revision": terminal_bracket["revision"]},
            ),
            (
                f"/api/v1/tournaments/{slug}/matches/{opening[0]['id']}/report",
                {"home_score": 2, "away_score": 0, "expected_revision": terminal_bracket["revision"]},
            ),
        ):
            method = "PATCH" if path.endswith("/schedule") else "POST"
            response = await organizer["client"].request(
                method,
                path,
                json=payload,
                headers=same_origin_request_headers(organizer["client"]),
            )
            self.assertEqual(response.status_code, 409, response.text)
