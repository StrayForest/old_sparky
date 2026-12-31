from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, func, select

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.main import create_app
from apps.platform_api.app.services import match_reports
from apps.platform_api.app.services.tournament_teams import (
    materialize_assignment_run_teams,
)
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.models import (
    AuditLog,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentMatch,
    User,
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


class PlatformMatchProgressionApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-bracket-{uuid4().hex[:8]}"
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
        }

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
                result_snapshot={
                    "teams": [
                        {"team_id": "1"},
                        {"team_id": "2"},
                        {"team_id": "3"},
                        {"team_id": "4"},
                    ]
                },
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

    async def test_match_progression_generates_next_round_from_completed_results(self) -> None:
        organizer = await self._register_user("organizer")
        spectator = await self._register_user("spectator")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Bracket progression helper",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo1",
                    "semifinal_format": "bo3",
                    "final_format": "bo5",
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

        semifinal_one = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 1",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 4",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        semifinal_two = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 2",
                    "round_number": 1,
                    "sequence_number": 2,
                    "home_label": "Team 2",
                    "away_label": "Team 3",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        async def bracket_formats():
            graph = self._assert_status(
                await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket?teams_view=summary"),
                200,
            )
            self.assertEqual(graph["tournament_status"], "registration_closed")
            return [match["match_format"] for match in graph["matches"]]

        self.assertEqual(await bracket_formats(), ["bo3", "bo3"])
        premature_win = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
            json={"home_score": 1, "away_score": 0},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(premature_win.status_code, 422, premature_win.text)
        self.assertIn("BO3", premature_win.json()["detail"])

        schedule_base = datetime.now(UTC) + timedelta(days=1)
        semifinal_one_start = schedule_base.replace(minute=0, second=0, microsecond=0)
        semifinal_two_start = semifinal_one_start + timedelta(hours=1)
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/schedule",
                json={"scheduled_at": semifinal_one_start.isoformat()},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/schedule",
                json={"scheduled_at": semifinal_two_start.isoformat()},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        spectator_schedule_attempt = await spectator["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/schedule",
            json={"scheduled_at": semifinal_one_start.isoformat()},
            headers=same_origin_request_headers(spectator["client"]),
        )
        self.assertEqual(spectator_schedule_attempt.status_code, 403, spectator_schedule_attempt.text)

        blocked_next_round = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/seed-next-round",
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_next_round.status_code, 409, blocked_next_round.text)
        self.assertIn("Complete every match", blocked_next_round.json()["detail"])

        # A second manager has already resolved the slug in its own session.
        # Its lock must replace the pre-score ORM state after the first commit.
        async with session_factory()() as second_manager:
            stale = await tournament_routes.get_tournament_or_404(second_manager, slug)
            previous_revision = stale.bracket_revision
            with patch.object(tournament_routes, "refresh_tournament_read_models") as eager:
                first_report = self._assert_status(
                    await organizer["client"].post(
                        f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
                        json={
                            "home_score": 2, "away_score": 0,
                            "note": "Semifinal one complete.",
                            "expected_revision": previous_revision,
                        },
                        headers=same_origin_request_headers(organizer["client"]),
                    ),
                    200,
                )
            eager.assert_not_awaited()
            self.assertEqual(first_report["winner_team_id"], semifinal_one["home_team_id"])
            self.assertEqual(first_report["available_next_statuses"], ["scheduled"])
            refreshed = await tournament_routes.lock_tournament_for_bracket(second_manager, stale.id)
            self.assertIs(refreshed, stale)
            self.assertEqual(refreshed.bracket_revision, previous_revision + 1)
            with self.assertRaises(tournament_routes.TournamentWorkflowError):
                tournament_routes.ensure_expected_revision(refreshed, previous_revision)
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/report",
                json={"home_score": 2, "away_score": 1, "note": "Semifinal two complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        premature_completion = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/status",
            json={"status": "completed"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(premature_completion.status_code, 422, premature_completion.text)
        self.assertIn(
            "Cannot move tournament from registration_closed to completed.",
            premature_completion.json()["detail"],
        )

        spectator_progression_attempt = await spectator["client"].post(
            f"/api/v1/tournaments/{slug}/matches/seed-next-round",
            headers=same_origin_request_headers(spectator["client"]),
        )
        self.assertEqual(spectator_progression_attempt.status_code, 403, spectator_progression_attempt.text)
        self.assertIn(
            "Only the organizer or a platform admin can manage this tournament.",
            spectator_progression_attempt.json()["detail"],
        )

        next_round_payload = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-next-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(len(next_round_payload), 1)
        self.assertEqual(next_round_payload[0]["round_number"], 2)
        self.assertEqual(next_round_payload[0]["sequence_number"], 1)
        self.assertEqual(next_round_payload[0]["title"], "Grand Final")
        self.assertEqual(next_round_payload[0]["home_label"], "Team 1")
        self.assertEqual(next_round_payload[0]["away_label"], "Team 2")
        self.assertEqual(await bracket_formats(), ["bo3", "bo3", "bo5"])

        final_match_id = next_round_payload[0]["id"]
        invalid_final_schedule = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{final_match_id}/schedule",
            json={"scheduled_at": (semifinal_two_start - timedelta(minutes=10)).isoformat()},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(invalid_final_schedule.status_code, 422, invalid_final_schedule.text)
        self.assertIn("cannot start before", invalid_final_schedule.json()["detail"])

        final_start = semifinal_two_start + timedelta(hours=1)
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{final_match_id}/schedule",
                json={"scheduled_at": final_start.isoformat()},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        invalid_source_reschedule = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/schedule",
            json={"scheduled_at": (final_start + timedelta(minutes=10)).isoformat()},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(invalid_source_reschedule.status_code, 422, invalid_source_reschedule.text)
        self.assertIn("cannot start after", invalid_source_reschedule.json()["detail"])

        idempotent_progression = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-next-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(idempotent_progression[0]["id"], next_round_payload[0]["id"])

        completed_graph = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{next_round_payload[0]['id']}/report",
                params={"return_bracket": "summary"},
                json={"home_score": 3, "away_score": 1, "note": "Grand final complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(completed_graph["tournament_status"], "completed")
        self.assertFalse(any(completed_graph["capabilities"].values()))
        self.assertEqual(
            completed_graph,
            self._assert_status(
                await organizer["client"].get(f"/api/v1/tournaments/{slug}/bracket?teams_view=summary"),
                200,
            ),
        )

        completed_tournament = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(completed_tournament["status"], "completed")

        completed_round_read = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/seed-next-round",
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(completed_round_read.status_code, 409, completed_round_read.text)
        self.assertIn(
            "Bracket progression is unavailable after the tournament is completed or cancelled.",
            completed_round_read.json()["detail"],
        )

        frozen_status_update = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{next_round_payload[0]['id']}/status",
            json={"status": "scheduled"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_status_update.status_code, 409, frozen_status_update.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_status_update.json()["detail"],
        )

        frozen_report_update = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/{next_round_payload[0]['id']}/report",
            json={"home_score": 4, "away_score": 0, "note": "Post-completion edit."},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_report_update.status_code, 409, frozen_report_update.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_report_update.json()["detail"],
        )

    async def test_two_team_final_auto_starts_before_completion(self) -> None:
        organizer = await self._register_user("two-team-organizer")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-2f",
                    "description": "Final lifecycle regression fixture",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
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

        final_match = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Grand Final",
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

        reported = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{final_match['id']}/report",
                json={"home_score": 3, "away_score": 1, "note": "Final complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(reported["status"], "completed")
        self.assertEqual(reported["available_next_statuses"], [])
        completed_tournament = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(completed_tournament["status"], "completed")

        async with session_factory()() as db_session:
            transitions = list(
                (
                    await db_session.scalars(
                        select(AuditLog)
                        .where(
                            AuditLog.subject_type == "tournament",
                            AuditLog.subject_id == tournament_payload["id"],
                            AuditLog.action.in_(
                                (
                                    "tournament.status.auto_start",
                                    "tournament.status.auto_complete",
                                )
                            ),
                        )
                        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
                    )
                ).all()
            )
        self.assertEqual(
            [entry.action for entry in transitions],
            [
                "tournament.status.auto_start",
                "tournament.status.auto_complete",
            ],
        )
        self.assertEqual(transitions[0].payload["from_status"], "registration_closed")
        self.assertEqual(transitions[0].payload["to_status"], "in_progress")
        self.assertEqual(transitions[1].payload["from_status"], "in_progress")
        self.assertEqual(transitions[1].payload["to_status"], "completed")

    async def test_manual_match_creation_respects_round_progression_guardrails(self) -> None:
        organizer = await self._register_user("organizer")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Manual bracket staging guardrails",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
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

        semifinal_one = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 1",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 4",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        premature_final = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches",
            json={
                "title": "Grand Final",
                "round_number": 2,
                "sequence_number": 1,
                "home_label": "Winner SF1",
                "away_label": "Winner SF2",
                "scheduled_at": None,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(premature_final.status_code, 409, premature_final.text)
        self.assertIn(
            "Complete every match in round 1 before staging round 2.",
            premature_final.json()["detail"],
        )

        semifinal_two = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 2",
                    "round_number": 1,
                    "sequence_number": 2,
                    "home_label": "Team 2",
                    "away_label": "Team 3",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "in_progress"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
                json={"home_score": 2, "away_score": 0, "note": "Semifinal one complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/report",
                json={"home_score": 2, "away_score": 1, "note": "Semifinal two complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        final_payload = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Grand Final",
                    "round_number": 2,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 2",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(final_payload["round_number"], 2)
        self.assertIsNone(final_payload["home_source_match_id"])
        self.assertIsNone(final_payload["away_source_match_id"])

        blocked_backfill = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches",
            json={
                "title": "Late semifinal",
                "round_number": 1,
                "sequence_number": 3,
                "home_label": "Team 5",
                "away_label": "Team 6",
                "scheduled_at": None,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_backfill.status_code, 409, blocked_backfill.text)
        self.assertIn(
            "Round 1 can no longer be staged after round 2 matches already exist.",
            blocked_backfill.json()["detail"],
        )

        skipped_round = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches",
            json={
                "title": "Skipped round",
                "round_number": 4,
                "sequence_number": 1,
                "home_label": "Winner Final",
                "away_label": "TBD",
                "scheduled_at": None,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(skipped_round.status_code, 409, skipped_round.text)
        self.assertIn(
            "Create round 3 before staging round 4.",
            skipped_round.json()["detail"],
        )

        await self._check_manual_final_qualifiers(
            organizer["client"], slug, semifinal_one["id"], final_payload["id"],
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{final_payload['id']}/report",
                json={"home_score": 3, "away_score": 1, "note": "Final complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        blocked_after_final = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches",
            json={
                "title": "Post-final round",
                "round_number": 3,
                "sequence_number": 1,
                "home_label": "Winner",
                "away_label": "TBD",
                "scheduled_at": None,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_after_final.status_code, 409, blocked_after_final.text)
        self.assertIn(
            "Matches cannot be added after the tournament is completed or cancelled.",
            blocked_after_final.json()["detail"],
        )

    async def _check_manual_final_qualifiers(
        self, client: httpx.AsyncClient, slug: str, semifinal_id: str, final_id: str,
    ) -> None:
        base = f"/api/v1/tournaments/{slug}"

        async def graph():
            return self._assert_status(await client.get(f"{base}/bracket?teams_view=summary"), 200)

        async def score(match_id, home, away, revision, status=200):
            return self._assert_status(
                await client.post(
                    f"{base}/matches/{match_id}/report?return_bracket=summary",
                    json={
                        "home_score": home, "away_score": away,
                        "expected_revision": revision, "series_score": True,
                    },
                    headers=same_origin_request_headers(client),
                ),
                status,
            )

        with (
            patch.object(
                match_reports, "reactivate_team_commitments", wraps=match_reports.reactivate_team_commitments,
            ) as reactivate,
            patch.object(
                match_reports, "release_active_commitments", wraps=match_reports.release_active_commitments,
            ) as release,
        ):
            before = await graph()
            for state in ("scheduled", "live"):
                if state == "live":
                    before = await score(final_id, 1, 0, before["revision"])
                self.assertEqual(before["matches"][-1]["status"], state)
                revision = before["revision"]
                for home, away in ((0, 2), (1, 0), (0, 0)):
                    rejected = await score(semifinal_id, home, away, revision, 409)
                    self.assertIn("Completed matches in round 1 cannot be reset", rejected["detail"])
                rejected = self._assert_status(
                    await client.patch(
                        f"{base}/matches/{semifinal_id}/status",
                        json={"status": "scheduled", "expected_revision": revision},
                        headers=same_origin_request_headers(client),
                    ),
                    409,
                )
                self.assertIn("Completed matches in round 1 cannot be reset", rejected["detail"])
                self.assertEqual(await graph(), before)

            corrected = await score(semifinal_id, 2, 1, before["revision"])
            self.assertEqual(corrected["revision"], before["revision"] + 1)
            self.assertEqual(corrected["matches"][0]["score_b"], 1)
            self.assertEqual(corrected["matches"][1:], before["matches"][1:])
            self.assertEqual(await graph(), corrected)
            reactivate.assert_not_awaited()
            release.assert_not_awaited()

    async def test_manual_match_creation_rejects_non_locked_team_ids(self) -> None:
        organizer = await self._register_user("locked-team-organizer")
        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-lt",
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

        for home_label, away_label in (
            ("Team 1", "Team 99"),
            ("team 1", "Team 2"),
            ("Team 1", " Team 1"),
        ):
            with self.subTest(home_label=home_label, away_label=away_label):
                response = await organizer["client"].post(
                    f"/api/v1/tournaments/{slug}/matches",
                    json={
                        "round_number": 1,
                        "sequence_number": 1,
                        "home_label": home_label,
                        "away_label": away_label,
                    },
                    headers=same_origin_request_headers(organizer["client"]),
                )
                self.assertIn(response.status_code, (409, 422), response.text)

        async with session_factory()() as db_session:
            match_count = await db_session.scalar(
                select(func.count()).select_from(TournamentMatch).where(
                    TournamentMatch.tournament_id == tournament_payload["id"]
                )
            )
            self.assertEqual(match_count, 0)

    async def test_latest_round_recovery_can_unwind_and_reseed_bracket(self) -> None:
        organizer = await self._register_user("organizer")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Latest-round recovery flow",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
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

        semifinal_one = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 1",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 4",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        semifinal_two = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 2",
                    "round_number": 1,
                    "sequence_number": 2,
                    "home_label": "Team 2",
                    "away_label": "Team 3",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "in_progress"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
                json={"home_score": 2, "away_score": 0, "note": "Original semifinal one."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/report",
                json={"home_score": 2, "away_score": 1, "note": "Original semifinal two."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        final_payload = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-next-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        final_match_id = final_payload[0]["id"]

        reopened_semifinal = self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/status",
                json={"status": "scheduled"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(reopened_semifinal["status"], "scheduled")
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
                json={"home_score": 2, "away_score": 0, "note": "Restored result."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{final_match_id}/report",
                json={"home_score": 3, "away_score": 0, "note": "Original final result."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        match_listing = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/matches"),
            200,
        )
        listed_final = next(match for match in match_listing if match["id"] == final_match_id)
        listed_semifinal_one = next(match for match in match_listing if match["id"] == semifinal_one["id"])
        self.assertEqual(listed_final["available_next_statuses"], [])
        self.assertEqual(listed_semifinal_one["available_next_statuses"], [])

        reset_final = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{final_match_id}/status",
            json={"status": "scheduled"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(reset_final.status_code, 409, reset_final.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            reset_final.json()["detail"],
        )

    async def test_cancelled_match_requires_reset_before_progression_and_completion(self) -> None:
        organizer = await self._register_user("organizer")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Cancelled match recovery guardrails",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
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

        semifinal_one = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 1",
                    "round_number": 1,
                    "sequence_number": 1,
                    "home_label": "Team 1",
                    "away_label": "Team 4",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        semifinal_two = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches",
                json={
                    "title": "Semifinal 2",
                    "round_number": 1,
                    "sequence_number": 2,
                    "home_label": "Team 2",
                    "away_label": "Team 3",
                    "scheduled_at": None,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "in_progress"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/status",
                json={"status": "cancelled"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_two['id']}/report",
                json={"home_score": 2, "away_score": 1, "note": "Other semifinal complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        blocked_next_round = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/seed-next-round",
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_next_round.status_code, 409, blocked_next_round.text)
        self.assertIn("Complete every match", blocked_next_round.json()["detail"])

        blocked_manual_final = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches",
            json={
                "title": "Grand Final",
                "round_number": 2,
                "sequence_number": 1,
                "home_label": "Winner SF1",
                "away_label": "Winner SF2",
                "scheduled_at": None,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_manual_final.status_code, 409, blocked_manual_final.text)
        self.assertIn(
            "Round 1 has cancelled matches. Reset them to scheduled before staging round 2.",
            blocked_manual_final.json()["detail"],
        )

        blocked_completion = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/status",
            json={"status": "completed"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(blocked_completion.status_code, 409, blocked_completion.text)
        self.assertIn(
            "Round 1 has cancelled matches. Reset them to scheduled before marking the tournament completed.",
            blocked_completion.json()["detail"],
        )

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/status",
                json={"status": "scheduled"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/{semifinal_one['id']}/report",
                json={"home_score": 2, "away_score": 0, "note": "Replay complete."},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        next_round_payload = self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/matches/seed-next-round",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(len(next_round_payload), 1)

    async def test_cancelled_tournament_freezes_match_admin_actions(self) -> None:
        organizer = await self._register_user("organizer")

        tournament_payload = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Terminal tournament match freeze",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "match_format": "bo3",
                    "final_format": "bo5",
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
                    "title": "Opening match",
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

        cancelled_tournament = self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "cancelled"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(cancelled_tournament["status"], "cancelled")

        frozen_status_update = await organizer["client"].patch(
            f"/api/v1/tournaments/{slug}/matches/{created_match['id']}/status",
            json={"status": "cancelled"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_status_update.status_code, 409, frozen_status_update.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_status_update.json()["detail"],
        )

        frozen_report_update = await organizer["client"].post(
            f"/api/v1/tournaments/{slug}/matches/{created_match['id']}/report",
            json={"home_score": 2, "away_score": 0, "note": "Should stay frozen."},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_report_update.status_code, 409, frozen_report_update.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_report_update.json()["detail"],
        )

        frozen_delete = await organizer["client"].delete(
            f"/api/v1/tournaments/{slug}/matches/{created_match['id']}",
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(frozen_delete.status_code, 409, frozen_delete.text)
        self.assertIn(
            "Match administration is unavailable after the tournament is completed or cancelled.",
            frozen_delete.json()["detail"],
        )
