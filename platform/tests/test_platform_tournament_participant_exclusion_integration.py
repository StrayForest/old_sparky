from __future__ import annotations

import unittest
from contextlib import AsyncExitStack
from uuid import uuid4

import httpx
from sqlalchemy import delete, select

from apps.platform_api.app.main import create_app
from apps.platform_api.app.services.admin_tournament_test import active_human_user_ids
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.models import (
    AuditLog,
    Role,
    Tournament,
    TournamentDeadlockReadyRound,
    TournamentMatch,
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


class PlatformTournamentParticipantExclusionIntegrationTests(
    PlatformIsolatedAsyncioTestCase
):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-exclude-{uuid4().hex[:8]}"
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
                        "display_name": f"exclude-{label}"[:15],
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

    async def _create_open_private_tournament(
        self,
        organizer: dict[str, object],
        label: str,
    ) -> tuple[dict, dict]:
        tournament = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-{label}"[:25],
                    "visibility": "invite_only",
                    "format_slug": "solo",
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

    async def _grant_admin(self, user_id: str) -> None:
        async with session_factory()() as db_session:
            role = await db_session.scalar(select(Role).where(Role.slug == "admin"))
            self.assertIsNotNone(role, "Admin role is missing.")
            existing = await db_session.scalar(
                select(UserRole).where(
                    UserRole.user_id == user_id,
                    UserRole.role_id == role.id,
                )
            )
            if existing is None:
                db_session.add(UserRole(user_id=user_id, role_id=role.id))
                await db_session.commit()

    async def _grant_private_tournament_credits(
        self,
        user_id: str,
        credits: int,
    ) -> None:
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == user_id))
            self.assertIsNotNone(user, "Tournament organizer is missing.")
            user.private_tournament_credits = credits
            await db_session.commit()

    async def test_organizer_remove_retains_disqualification_and_blocks_rejoin(
        self,
    ) -> None:
        organizer = await self._register_user("organizer-a")
        other_organizer = await self._register_user("organizer-b")
        player = await self._register_user("player")

        tournament_a, invite_a = await self._create_open_private_tournament(
            organizer,
            "a",
        )
        slug_a = tournament_a["slug"]

        self._assert_status(
            await player["client"].post(
                "/api/v1/tournaments/invites/claim",
                json={
                    "code": invite_a["code"],
                    "entry_type": "solo",
                    "team_name": None,
                },
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        joined = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{slug_a}/join",
                json={"entry_type": "solo", "invite_code": invite_a["code"]},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        participant_id = joined["id"]

        removed = await organizer["client"].delete(
            f"/api/v1/tournaments/{slug_a}/participants/{participant_id}",
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(removed.status_code, 204, removed.text)
        self.assertEqual(removed.content, b"")

        async with session_factory()() as db_session:
            retained = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == participant_id
                )
            )
            self.assertIsNotNone(retained)
            self.assertEqual(retained.status, "disqualified")
            self.assertEqual(
                retained.moderated_by_user_id,
                organizer["user_id"],
            )
            self.assertIsNotNone(retained.moderated_at)

        active_roster = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug_a}/participants"
            ),
            200,
        )
        self.assertEqual(active_roster, [])

        management_roster = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug_a}/participants/manage"
            ),
            200,
        )
        self.assertEqual(len(management_roster), 1)
        self.assertEqual(management_roster[0]["id"], participant_id)
        self.assertEqual(management_roster[0]["status"], "disqualified")

        invites_before_retry = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug_a}/invites"
            ),
            200,
        )
        self.assertEqual(invites_before_retry[0]["use_count"], 0)

        rejected_claim = await player["client"].post(
            "/api/v1/tournaments/invites/claim",
            json={
                "code": invite_a["code"],
                "entry_type": "solo",
                "team_name": None,
            },
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(rejected_claim.status_code, 403, rejected_claim.text)
        self.assertIn("Inactive", rejected_claim.json()["detail"])

        invites_after_retry = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug_a}/invites"
            ),
            200,
        )
        self.assertEqual(invites_after_retry[0]["use_count"], 0)

        rejected_rejoin = await player["client"].post(
            f"/api/v1/tournaments/{slug_a}/join",
            json={"entry_type": "solo", "invite_code": invite_a["code"]},
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(rejected_rejoin.status_code, 403, rejected_rejoin.text)
        self.assertIn("Inactive participants", rejected_rejoin.json()["detail"])

        denied_workspace = await player["client"].get(
            f"/api/v1/tournaments/{slug_a}/workspace"
        )
        self.assertEqual(denied_workspace.status_code, 403, denied_workspace.text)

        tournament_b, invite_b = await self._create_open_private_tournament(
            other_organizer,
            "b",
        )
        slug_b = tournament_b["slug"]
        self._assert_status(
            await player["client"].post(
                "/api/v1/tournaments/invites/claim",
                json={
                    "code": invite_b["code"],
                    "entry_type": "solo",
                    "team_name": None,
                },
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        joined_b = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{slug_b}/join",
                json={"entry_type": "solo", "invite_code": invite_b["code"]},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        self.assertEqual(joined_b["user_id"], player["user_id"])

        restored = self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug_a}/participants/{participant_id}/moderation",
                json={
                    "status": "registered",
                    "moderation_note": "Restored by organizer.",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self.assertEqual(restored["status"], "registered")

        restored_roster = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{slug_a}/participants"
            ),
            200,
        )
        self.assertEqual(len(restored_roster), 1)
        self.assertEqual(restored_roster[0]["user_id"], player["user_id"])

        restored_workspace = await player["client"].get(
            f"/api/v1/tournaments/{slug_a}/workspace"
        )
        self.assertEqual(restored_workspace.status_code, 200, restored_workspace.text)

    async def test_admin_participant_management_uses_stable_id_and_retains_history(
        self,
    ) -> None:
        organizer = await self._register_user("admin-manage-organizer")
        admin = await self._register_user("admin-manage-admin")
        player = await self._register_user("admin-manage-player")
        await self._grant_admin(admin["user_id"])
        tournament, _invite = await self._create_open_private_tournament(
            organizer,
            "admin-manage",
        )

        denied = await player["client"].get(
            f"/api/v1/admin/tournaments/{tournament['slug']}/participants"
        )
        self.assertEqual(denied.status_code, 403, denied.text)

        added = self._assert_status(
            await admin["client"].post(
                f"/api/v1/admin/tournaments/{tournament['slug']}/participants",
                json={
                    "user_id": player["user_id"],
                    "entry_type": "solo",
                    "team_name": None,
                    "note": "Admitted by platform operations.",
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            201,
        )
        participant_id = added["id"]
        selected = self._assert_status(
            await admin["client"].get(
                f"/api/v1/admin/tournaments/{tournament['slug']}/participants",
                params={"participant_id": participant_id, "limit": 1, "offset": 0},
            ),
            200,
        )
        self.assertEqual(selected["total"], 1)
        self.assertEqual(selected["items"][0]["id"], participant_id)
        self.assertEqual(selected["items"][0]["user_id"], player["user_id"])
        self.assertIn("confirmed", selected["items"][0]["available_statuses"])

        confirmed = self._assert_status(
            await admin["client"].patch(
                f"/api/v1/admin/tournaments/{tournament['slug']}/participants/{participant_id}",
                json={
                    "status": "confirmed",
                    "moderation_note": "Confirmed by platform operations.",
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertEqual(confirmed["status"], "confirmed")

        removed = self._assert_status(
            await admin["client"].request(
                "DELETE",
                f"/api/v1/admin/tournaments/{tournament['slug']}/participants/{participant_id}",
                json={"note": "Removed by platform operations."},
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertEqual(removed["status"], "disqualified")
        self.assertEqual(removed["id"], participant_id)

        async with session_factory()() as db_session:
            retained = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == participant_id
                )
            )
        self.assertIsNotNone(retained)
        self.assertEqual(retained.status, "disqualified")

    async def test_global_ban_preserves_locked_and_terminal_history_and_blocks_reentry(
        self,
    ) -> None:
        organizer = await self._register_user("ban-organizer")
        # This scenario creates four private tournaments for one organizer.
        # The account's one monthly allowance covers the first; fund the three
        # additional fixture creations with explicit private credits.
        await self._grant_private_tournament_credits(organizer["user_id"], 3)
        admin = await self._register_user("ban-admin")
        player = await self._register_user("ban-player")
        await self._grant_admin(admin["user_id"])

        ready_tournament, ready_invite = await self._create_open_private_tournament(
            organizer,
            "ban-ready",
        )
        ready_slug = ready_tournament["slug"]
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{ready_slug}/join",
                json={"entry_type": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        joined_ready = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{ready_slug}/join",
                json={"entry_type": "solo", "invite_code": ready_invite["code"]},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{ready_slug}/status",
                json={"status": "registration_closed"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{ready_slug}/deadlock/ready-check/start",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )

        matched_tournament, matched_invite = await self._create_open_private_tournament(
            organizer,
            "ban-matched",
        )
        matched_slug = matched_tournament["slug"]
        joined_matched = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{matched_slug}/join",
                json={"entry_type": "solo", "invite_code": matched_invite["code"]},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        async with session_factory()() as db_session:
            db_session.add(
                TournamentMatch(
                    tournament_id=matched_tournament["id"],
                    round_number=1,
                    sequence_number=1,
                    home_label="Home",
                    away_label="Away",
                    status="scheduled",
                )
            )
            await db_session.commit()

        completed_tournament, completed_invite = await self._create_open_private_tournament(
            organizer,
            "ban-completed",
        )
        completed_join = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{completed_tournament['slug']}/join",
                json={
                    "entry_type": "solo",
                    "invite_code": completed_invite["code"],
                },
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        async with session_factory()() as db_session:
            completed = await db_session.scalar(
                select(Tournament).where(Tournament.id == completed_tournament["id"])
            )
            self.assertIsNotNone(completed)
            completed.status = "completed"
            await db_session.commit()

        reason = "Restricted for repeated tournament abuse."
        preview = self._assert_status(
            await admin["client"].get(
                f"/api/v1/admin/users/{player['user_id']}/tournament-ban"
            ),
            200,
        )
        self.assertEqual(preview["active_participation_count"], 2)
        self.assertEqual(
            [item["slug"] for item in preview["planned_participations"]],
            [ready_slug],
        )
        self.assertEqual(
            [item["slug"] for item in preview["remaining_participations"]],
            [matched_slug],
        )
        rejected_confirmation = await admin["client"].post(
            f"/api/v1/admin/users/{player['user_id']}/tournament-ban",
            json={
                "reason": reason,
                "preview_token": preview["preview_token"],
                "confirmed": False,
            },
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(rejected_confirmation.status_code, 422, rejected_confirmation.text)
        self.assertEqual(
            rejected_confirmation.json()["detail"]["code"],
            "tournament_ban_confirmation_required",
        )

        banned = self._assert_status(
            await admin["client"].post(
                f"/api/v1/admin/users/{player['user_id']}/tournament-ban",
                json={
                    "reason": reason,
                    "preview_token": preview["preview_token"],
                    "confirmed": True,
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertTrue(banned["active"])
        self.assertTrue(banned["requires_confirmation"])
        self.assertEqual(
            banned["capabilities"]["blocked_reason_code"], "ban_already_active"
        )
        self.assertEqual(banned["changed_participations"], 1)
        self.assertEqual(banned["active_participation_count"], 1)
        self.assertEqual(
            [item["slug"] for item in banned["remaining_participations"]],
            [matched_slug],
        )

        rejected_duplicate_ban = await admin["client"].post(
            f"/api/v1/admin/users/{player['user_id']}/tournament-ban",
            json={
                "reason": reason,
                "preview_token": banned["preview_token"],
                "confirmed": True,
            },
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(rejected_duplicate_ban.status_code, 409, rejected_duplicate_ban.text)
        self.assertEqual(
            rejected_duplicate_ban.json()["detail"]["code"],
            "tournament_ban_already_active",
        )

        retained_admin_view = self._assert_status(
            await admin["client"].get(
                f"/api/v1/admin/tournaments/{matched_slug}/participants"
                f"?participant_id={joined_matched['id']}"
            ),
            200,
        )
        self.assertEqual(
            retained_admin_view["items"][0]["capabilities"]["blocked_reason_code"],
            "global_tournament_ban",
        )

        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == player["user_id"]))
            ready_participant = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == joined_ready["id"]
                )
            )
            matched_participant = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == joined_matched["id"]
                )
            )
            completed_participant = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == completed_join["id"]
                )
            )
            ban_audit = await db_session.scalar(
                select(AuditLog)
                .where(
                    AuditLog.action == "admin.user.tournament_ban",
                    AuditLog.subject_id == player["user_id"],
                )
                .order_by(AuditLog.id.desc())
                .limit(1)
            )
            ready_round = await db_session.scalar(
                select(TournamentDeadlockReadyRound).where(
                    TournamentDeadlockReadyRound.tournament_id == ready_tournament["id"]
                )
            )
            automatic_test_human_ids = await active_human_user_ids(
                db_session,
                matched_tournament["id"],
            )
        self.assertEqual(user.status, "active")
        self.assertEqual(user.tournament_ban_reason, reason)
        self.assertEqual(ready_participant.status, "disqualified")
        self.assertEqual(matched_participant.status, "registered")
        self.assertEqual(completed_participant.status, "registered")
        self.assertIsNotNone(ban_audit)
        self.assertEqual(ban_audit.actor_kind, "user")
        self.assertNotIn(player["user_id"], automatic_test_human_ids)
        self.assertNotIn(player["user_id"], ready_round.eligible_user_ids)

        vote_after_ban = await player["client"].post(
            f"/api/v1/tournaments/{ready_slug}/deadlock/ready-check/vote",
            json={"choice": "no"},
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(vote_after_ban.status_code, 403, vote_after_ban.text)

        public_roster = await player["client"].get(
            f"/api/v1/tournaments/{matched_slug}/participants"
        )
        self.assertEqual(public_roster.status_code, 200, public_roster.text)
        self.assertNotIn(reason, public_roster.text)
        self.assertNotIn("tournament_participation_ban", public_roster.text)

        future_tournament, future_invite = await self._create_open_private_tournament(
            organizer,
            "ban-future",
        )
        rejected_join = await player["client"].post(
            f"/api/v1/tournaments/{future_tournament['slug']}/join",
            json={"entry_type": "solo", "invite_code": future_invite["code"]},
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(rejected_join.status_code, 403, rejected_join.text)
        rejected_admin_add = await admin["client"].post(
            f"/api/v1/admin/tournaments/{future_tournament['slug']}/participants",
            json={"user_id": player["user_id"], "entry_type": "solo"},
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(rejected_admin_add.status_code, 403, rejected_admin_add.text)
        rejected_restore = await admin["client"].patch(
            f"/api/v1/admin/tournaments/{ready_slug}/participants/{joined_ready['id']}",
            json={"status": "registered", "moderation_note": "Restore request."},
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(rejected_restore.status_code, 403, rejected_restore.text)

        unban_preview = self._assert_status(
            await admin["client"].get(
                f"/api/v1/admin/users/{player['user_id']}/tournament-ban"
            ),
            200,
        )
        unbanned = self._assert_status(
            await admin["client"].request(
                "DELETE",
                f"/api/v1/admin/users/{player['user_id']}/tournament-ban",
                json={
                    "reason": "Restriction review completed.",
                    "preview_token": unban_preview["preview_token"],
                    "confirmed": True,
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertFalse(unbanned["active"])
        self.assertTrue(unbanned["requires_confirmation"])

        no_longer_banned_preview = self._assert_status(
            await admin["client"].get(
                f"/api/v1/admin/users/{player['user_id']}/tournament-ban"
            ),
            200,
        )
        rejected_duplicate_unban = await admin["client"].request(
            "DELETE",
            f"/api/v1/admin/users/{player['user_id']}/tournament-ban",
            json={
                "reason": "Duplicate clear should be rejected.",
                "preview_token": no_longer_banned_preview["preview_token"],
                "confirmed": True,
            },
            headers=same_origin_request_headers(admin["client"]),
        )
        self.assertEqual(rejected_duplicate_unban.status_code, 409, rejected_duplicate_unban.text)
        self.assertEqual(
            rejected_duplicate_unban.json()["detail"]["code"],
            "tournament_ban_not_active",
        )

        async with session_factory()() as db_session:
            ready_participant_after_unban = await db_session.scalar(
                select(TournamentParticipant).where(
                    TournamentParticipant.id == joined_ready["id"]
                )
            )
        self.assertEqual(ready_participant_after_unban.status, "disqualified")


if __name__ == "__main__":
    unittest.main()
