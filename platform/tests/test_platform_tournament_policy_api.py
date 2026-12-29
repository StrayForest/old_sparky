from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, insert, select, update

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.main import create_app
from apps.platform_api.app.services.deadlock_automation import (
    advance_deadlock_tournament_automation,
)
from apps.platform_api.app.services.profile_read_models import delete_profile_read_model
from apps.platform_api.app.services.tournament_catalog_read_models import (
    refresh_tournament_list_read_model,
    refresh_tournament_list_read_models_for_organizer,
)
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.media.service import MediaService
from python_packages.platform_infra.media.source_store import MediaSourceStore
from python_packages.platform_infra.models import (
    AuditLog,
    DeadlockDreamSlot,
    MediaAsset,
    PlayerTournamentCommitment,
    Role,
    Tournament,
    TournamentDeadlockAssignmentRun,
    TournamentDeadlockCaptainRound,
    TournamentDeadlockReadyRound,
    TournamentDeadlockReadyVote,
    TournamentInvite,
    TournamentParticipant,
    TournamentTeam,
    TournamentTeamMember,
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


class PlatformTournamentPolicyApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-policy-{uuid4().hex[:8]}"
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
            tournament_ids = tuple(
                await db_session.scalars(
                    select(Tournament.id).where(Tournament.slug.like(f"{self.prefix}%"))
                )
            )
            if tournament_ids:
                await db_session.execute(
                    update(Tournament)
                    .where(Tournament.id.in_(tournament_ids), Tournament.banner_asset_id.is_not(None))
                    .values(banner_asset_id=None)
                )
                await db_session.execute(
                    delete(MediaAsset).where(MediaAsset.tournament_id.in_(tournament_ids))
                )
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
        with patch_integration_registration_hash():
            payload = self._assert_status(
                await client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": email,
                        "password": INTEGRATION_PASSWORD,
                        "display_name": f"test-{label}"[:15],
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

    async def _grant_public_creation(self, user_id: str) -> None:
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == user_id))
            self.assertIsNotNone(user)
            user.public_tournament_credits = 100
            await db_session.commit()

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

    async def _put_deadlock_profile(self, user: dict[str, object], rank: str) -> None:
        self._assert_status(
            await user["client"].put(
                "/api/v1/profiles/me/deadlock",
                json={
                    "rank": rank,
                    "subrank": 3,
                    "playtime": "1001-1500",
                    "roles": ["Carry"],
                    "pool": ["Abrams"],
                    "captain_priority": "neutral" if rank in {"Eternus", "Ascendant"} else None,
                },
                headers=same_origin_request_headers(user["client"]),
            ),
            200,
        )

    async def _advance_tournament_automation(self, slug: str, now: datetime) -> dict[str, int]:
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(select(Tournament).where(Tournament.slug == slug))
            self.assertIsNotNone(tournament)
            result = await advance_deadlock_tournament_automation(
                db_session,
                tournament=tournament,
                now=now,
            )
            return result.as_dict()

    async def test_tournament_reference_fields_validate_and_future_registration_opens(self) -> None:
        organizer = await self._register_user("reference-organizer")
        await self._grant_public_creation(str(organizer["user_id"]))

        remote_cover = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-remote",
                "visibility": "public",
                "format_slug": "solo",
                "cover_url": "https://attacker.invalid/cover.png",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(remote_cover.status_code, 422, remote_cover.text)

        now = datetime.now(UTC).replace(microsecond=0)
        registration_start = now + timedelta(minutes=20)
        registration_close = registration_start + timedelta(minutes=10)
        ready_start = registration_close + timedelta(minutes=10)
        ready_end = ready_start + timedelta(minutes=15)
        captain_start = ready_end + timedelta(minutes=5)
        tournament_start = captain_start + timedelta(minutes=30)
        ends_on = (tournament_start.date() + timedelta(days=3)).isoformat()

        invalid_response = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-a",
                "description": "Date order validation",
                "visibility": "public",
                "format_slug": "solo",
                "registration_starts_at": registration_start.isoformat(),
                "registration_closes_at": registration_close.isoformat(),
                "ready_check_starts_at": ready_start.isoformat(),
                "ready_check_ends_at": ready_end.isoformat(),
                "captain_selection_starts_at": captain_start.isoformat(),
                "starts_at": ready_start.isoformat(),
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(invalid_response.status_code, 422, invalid_response.text)

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-b",
                    "description": "Future registration smoke",
                    "visibility": "public",
                    "format_slug": "solo",
                    "registration_starts_at": registration_start.isoformat(),
                    "registration_closes_at": registration_close.isoformat(),
                    "ready_check_starts_at": ready_start.isoformat(),
                    "ready_check_ends_at": ready_end.isoformat(),
                    "captain_selection_starts_at": captain_start.isoformat(),
                    "starts_at": tournament_start.isoformat(),
                    "ends_on": ends_on,
                    "match_format": "bo1",
                    "final_format": "bo5",
                    "teams_count": 129,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(created["status"], "registration_closed")
        self.assertEqual(created["match_format"], "bo1")
        self.assertEqual(created["final_format"], "bo5")
        self.assertEqual(created["teams_count"], 256)
        self.assertEqual(created["ends_on"], ends_on)
        self.assertEqual(
            datetime.fromisoformat(created["registration_starts_at"].replace("Z", "+00:00")),
            registration_start,
        )
        self.assertEqual(
            datetime.fromisoformat(created["registration_closes_at"].replace("Z", "+00:00")),
            registration_close,
        )
        slug = created["slug"]
        self.assertIsNone(created["cover_url"])

        automation_result = await self._advance_tournament_automation(slug, registration_start)
        self.assertGreaterEqual(automation_result["registration_opened"], 1)
        updated = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(updated["status"], "registration_open")
        self.assertEqual(updated["ends_on"], ends_on)

        close_result = await self._advance_tournament_automation(slug, registration_close)
        self.assertGreaterEqual(close_result["registration_closed"], 1)
        updated = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}"),
            200,
        )
        self.assertEqual(updated["status"], "registration_closed")

    async def test_calendar_dates_follow_moscow_and_admin_reopen_preserves_duration(self) -> None:
        admin = await self._register_user("date-admin")
        await self._grant_role(str(admin["user_id"]), "admin")
        invalidate_user_session_cache(str(admin["user_id"]))
        client = admin["client"]
        headers = same_origin_request_headers(client)
        start = (datetime.now(UTC) + timedelta(days=3)).replace(hour=21, minute=0)
        body = {"name": f"{self.prefix}-dates", "visibility": "public", "starts_at": start.isoformat()}
        for invalid in (
            {"ends_on": start.date().isoformat()},
            {"ends_on": start.isoformat()},
            {"starts_at": None, "ends_on": start.date().isoformat()},
        ):
            self._assert_status(await client.post(
                "/api/v1/tournaments", json={**body, **invalid}, headers=headers
            ), 422)

        one_day = self._assert_status(await client.post(
            "/api/v1/tournaments", json=body, headers=headers
        ), 201)
        self.assertEqual(one_day["ends_on"], (start.date() + timedelta(days=1)).isoformat())
        url = f"/api/v1/admin/tournaments/{one_day['slug']}"
        end = (start.date() + timedelta(days=4)).isoformat()
        for partial in ({"ends_on": end}, {"starts_at": start.isoformat()}):
            self._assert_status(await client.patch(
                url, json={"note": "Incomplete schedule", **partial}, headers=headers
            ), 422)

        async def reopen(when: datetime, **dates) -> dict:
            return self._assert_status(await client.patch(
                url,
                json={
                    "status": "registration_open",
                    "note": "Reschedule tournament",
                    "registration_closes_at": (when - timedelta(hours=4)).isoformat(),
                    "ready_check_starts_at": (when - timedelta(hours=3)).isoformat(),
                    "ready_check_ends_at": (when - timedelta(hours=2)).isoformat(),
                    "captain_selection_starts_at": (when - timedelta(hours=1)).isoformat(),
                    "starts_at": when.isoformat(),
                    **dates,
                },
                headers=headers,
            ), 200)

        self.assertEqual((await reopen(start, ends_on=end))["ends_on"], end)
        closed = self._assert_status(await client.patch(
            url, json={"status": "registration_closed", "note": "Close registration"}, headers=headers
        ), 200)
        self.assertEqual(closed["ends_on"], end)
        moved = await reopen(start + timedelta(days=7))
        self.assertEqual(moved["ends_on"], (start.date() + timedelta(days=11)).isoformat())

    async def test_frozen_card_and_overlap_warning_are_viewer_scoped(self) -> None:
        owner = await self._register_user("card-owner")
        player = await self._register_user("card-player")
        outsider = await self._register_user("card-out")
        await self._put_deadlock_profile(player, "Phantom")
        owner_id, user_id = str(owner["user_id"]), str(player["user_id"])
        start = (datetime.now(UTC) + timedelta(days=5)).replace(hour=12)
        slug = f"{self.prefix}-cup"
        async with session_factory()() as db:
            tournament = Tournament(
                slug=slug, name=slug, visibility="public", status="registration_closed",
                format_slug="solo", organizer_user_id=owner_id,
                starts_at=start, ends_on=start.date() + timedelta(days=1),
            )
            db.add(tournament)
            await db.flush()
            tournament_id = tournament.id
            ready = TournamentDeadlockReadyRound(
                tournament_id=tournament_id, status="active", eligible_user_ids=[user_id],
            )
            db.add(ready)
            await db.flush()
            round_id = ready.id
            db.add_all([
                TournamentParticipant(tournament_id=tournament_id, user_id=user_id, status="checked_in"),
                TournamentDeadlockReadyVote(round_id=round_id, user_id=user_id, choice="yes"),
                DeadlockDreamSlot(user_id=user_id, slot_number=1, desired_heroes=["Kelvin"]),
            ])
            await db.commit()
        client = owner["client"]
        self._assert_status(await client.post(
            f"/api/v1/tournaments/{slug}/deadlock/ready-check/close",
            headers=same_origin_request_headers(client),
        ), 200)
        player_client = player["client"]
        await self._put_deadlock_profile(player, "Oracle")
        self._assert_status(await player_client.put(
            "/api/v1/profiles/me",
            json={
                "display_name": "CurrentName", "discord_account": "current_contact",
                "telegram_account": "private_telegram", "show_telegram": False,
            },
            headers=same_origin_request_headers(player_client),
        ), 200)
        async with session_factory()() as db:
            # Materialize only the roster rows needed for the real authorization
            # query and give this player an active substitute commitment.
            captain = TournamentDeadlockCaptainRound(
                tournament_id=tournament_id, source_ready_round_id=round_id, teams_count=2, status="finalized",
            )
            db.add(captain)
            await db.flush()
            run = TournamentDeadlockAssignmentRun(
                tournament_id=tournament_id, source_ready_round_id=round_id, source_captain_round_id=captain.id,
                status="locked", summary_text="Scoped card fixture",
            )
            db.add(run)
            await db.flush()
            team = TournamentTeam(
                tournament_id=tournament_id, team_key="1", source_assignment_run_id=run.id, name="Card team",
            )
            db.add(team)
            await db.flush()
            db.add_all([
                TournamentTeamMember(
                    tournament_id=tournament_id, team_id=team.id, user_id=user_id, slot_number=6,
                    roster_role="substitute",
                ),
                PlayerTournamentCommitment(
                    user_id=user_id, tournament_id=tournament_id, assignment_run_id=run.id,
                    team_id=team.team_key, team_name=team.name,
                ),
            ])
            for offset in (1, 2):
                db.add(Tournament(
                    slug=f"{self.prefix}-next-{offset}", name=f"{self.prefix} next {offset}",
                    visibility="public", status="registration_open", format_slug="solo",
                    organizer_user_id=owner_id, starts_at=start + timedelta(days=offset),
                ))
            await db.commit()

        card_url = f"/api/v1/tournaments/{slug}/profiles/{user_id}"
        await delete_profile_read_model(user_id)
        self._assert_status(await outsider["client"].get(card_url), 403)
        for viewer, lookups in ((client, 0), (player_client, 1)):
            with patch.object(
                tournament_routes, "resolve_cached_tournament_profile",
                wraps=tournament_routes.resolve_cached_tournament_profile,
            ) as standalone_lookup:
                card = self._assert_status(await viewer.get(card_url), 200)
            self.assertEqual(standalone_lookup.await_count, lookups)
            self.assertTrue(card["gameplay_frozen"])
            self.assertEqual(card["deadlock_profile"]["rank"], "Phantom")
            self.assertEqual(card["profile"]["display_name"], "CurrentName")
            self.assertEqual(card["profile"]["discord_account"], "current_contact")
            self.assertIsNone(card["profile"]["telegram_account"])
            self.assertNotIn("contact_email", card["profile"])
            self.assertNotIn("dream_slots", card["deadlock_profile"])
        self._assert_status(await player_client.put(
            "/api/v1/profiles/me",
            json={"show_discord": False, "show_telegram": True},
            headers=same_origin_request_headers(player_client),
        ), 200)
        changed = self._assert_status(await client.get(card_url), 200)
        self.assertTrue(changed["gameplay_frozen"])
        self.assertIsNone(changed["profile"]["discord_account"])
        self.assertEqual(changed["profile"]["telegram_account"], "private_telegram")
        current = self._assert_status(await player_client.get("/api/v1/profiles/me/deadlock"), 200)
        self.assertEqual(current["rank"], "Oracle")

        async def warning(viewer, offset: int) -> dict | None:
            workspace = self._assert_status(await viewer.get(
                f"/api/v1/tournaments/{self.prefix}-next-{offset}/workspace",
                params={"participants_limit": 0, "workspace_view": "detail", "include_current_user": "false"},
            ), 200)
            return workspace["current_user_active_commitment"]

        self.assertEqual((await warning(player_client, 1))["tournament_id"], tournament_id)
        self.assertIsNone(await warning(outsider["client"], 1))
        self.assertIsNone(await warning(player_client, 2))
        self._assert_status(await player_client.post(
            f"/api/v1/tournaments/{self.prefix}-next-1/join", json={"entry_type": "solo"},
            headers=same_origin_request_headers(player_client),
        ), 201)
        await self._grant_role(owner_id, "admin")
        invalidate_user_session_cache(owner_id)
        self._assert_status(await client.patch(
            f"/api/v1/admin/tournaments/{slug}",
            json={
                "status": "registration_open",
                "registration_closes_at": (start - timedelta(hours=4)).isoformat(),
                "ready_check_starts_at": (start - timedelta(hours=3)).isoformat(),
                "ready_check_ends_at": (start - timedelta(hours=2)).isoformat(),
                "captain_selection_starts_at": (start - timedelta(hours=1)).isoformat(),
                "starts_at": start.isoformat(),
                "ends_on": (start.date() + timedelta(days=4)).isoformat(),
                "note": "Attempt to move a locked roster",
            },
            headers=same_origin_request_headers(client),
        ), 409)
        self.assertIsNone(await warning(player_client, 2))

        # A vote without a snapshot (legacy fixture) and a snapshot without
        # a yes vote must both leave the live row visible on a cold build.
        for missing in ("vote", "snapshot"):
            async with session_factory()() as db:
                await db.execute(
                    update(TournamentDeadlockReadyVote)
                    .where(
                        TournamentDeadlockReadyVote.round_id == round_id,
                        TournamentDeadlockReadyVote.user_id == user_id,
                    )
                    .values(choice="no" if missing == "vote" else "yes")
                )
                if missing == "snapshot":
                    await db.execute(
                        update(TournamentDeadlockReadyRound)
                        .where(TournamentDeadlockReadyRound.id == round_id)
                        .values(profile_snapshot=None)
                    )
                await db.commit()
            await delete_profile_read_model(user_id)
            card = self._assert_status(await player_client.get(card_url), 200)
            self.assertNotIn("gameplay_frozen", card)
            self.assertEqual(card["deadlock_profile"]["rank"], "Oracle")
            self.assertIsNone(card["profile"]["discord_account"])
            self.assertEqual(card["profile"]["telegram_account"], "private_telegram")

    async def test_tournament_banner_upload_is_manager_only_staged_and_deletable(self) -> None:
        organizer = await self._register_user("cover-organizer")
        outsider = await self._register_user("cover-outsider")
        await self._grant_public_creation(str(organizer["user_id"]))

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "description": "Cover upload smoke",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = created["slug"]
        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
            b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
            b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        forbidden = await outsider["client"].post(
            f"/api/v1/tournaments/{slug}/cover",
            files={"file": ("cover.png", tiny_png, "image/png")},
            headers=same_origin_request_headers(outsider["client"]),
        )
        self.assertEqual(forbidden.status_code, 403, forbidden.text)
        settings = get_settings()
        queued: list[str] = []
        with TemporaryDirectory() as temporary:
            source_store = MediaSourceStore(
                Path(temporary) / "private",
                max_input_bytes=settings.platform_media_max_input_bytes,
            )

            def service_factory(db_session):
                return MediaService(
                    db_session=db_session,
                    source_store=source_store,
                    processor=object(),
                    storage=object(),
                )
            with (
                patch.object(tournament_routes, "api_media_service", side_effect=service_factory),
                patch.object(
                    tournament_routes,
                    "enqueue_media_asset",
                    side_effect=lambda asset_id: queued.append(asset_id),
                ),
            ):
                invalid_type = await organizer["client"].post(
                    f"/api/v1/tournaments/{slug}/banner",
                    files={"file": ("cover.txt", b"not an image", "text/plain")},
                    headers=same_origin_request_headers(organizer["client"]),
                )
                self.assertEqual(invalid_type.status_code, 415, invalid_type.text)

                invalid_content = await organizer["client"].post(
                    f"/api/v1/tournaments/{slug}/banner",
                    files={"file": ("cover.png", b"not a png", "image/png")},
                    headers=same_origin_request_headers(organizer["client"]),
                )
                self.assertEqual(invalid_content.status_code, 415, invalid_content.text)

                oversized = (
                    b"\x89PNG\r\n\x1a\n"
                    + b"0" * settings.platform_media_max_input_bytes
                )
                too_large = await organizer["client"].post(
                    f"/api/v1/tournaments/{slug}/banner",
                    files={"file": ("cover.png", oversized, "image/png")},
                    headers=same_origin_request_headers(organizer["client"]),
                )
                self.assertEqual(too_large.status_code, 413, too_large.text)

                await self._grant_role(str(outsider["user_id"]), "admin")
                invalidate_user_session_cache(str(outsider["user_id"]))
                uploaded = self._assert_status(
                    await outsider["client"].post(
                        f"/api/v1/tournaments/{slug}/banner",
                        files={"file": ("cover.png", tiny_png, "image/png")},
                        headers=same_origin_request_headers(outsider["client"]),
                    ),
                    202,
                )
                self.assertEqual(uploaded["status"], "pending")
                self.assertEqual(queued, [uploaded["asset_id"]])

                organizer_status = await organizer["client"].get(uploaded["status_url"])
                self.assertEqual(organizer_status.status_code, 200, organizer_status.text)
                deleted = self._assert_status(
                    await organizer["client"].delete(
                        f"/api/v1/tournaments/{slug}/banner",
                        headers=same_origin_request_headers(organizer["client"]),
                    ),
                    202,
                )
                self.assertEqual(deleted["asset_id"], uploaded["asset_id"])
                self.assertEqual(deleted["status"], "cleanup_pending")

        async with session_factory()() as db_session:
            audit_actions = set(
                await db_session.scalars(
                    select(AuditLog.action).where(
                        AuditLog.subject_id == created["id"]
                    )
                )
            )
        self.assertIn("tournament.banner.upload.accepted", audit_actions)
        self.assertIn("tournament.banner.delete.accepted", audit_actions)

    async def test_regular_player_private_create_quota_auto_invite_and_format_blocks(self) -> None:
        organizer = await self._register_user("organizer")

        current_user = self._assert_status(await organizer["client"].get("/api/v1/users/me"), 200)
        self.assertEqual(current_user["private_tournament_monthly_remaining"], 1)
        self.assertEqual(current_user["private_tournament_monthly_limit"], 1)

        public_attempt = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-a",
                "visibility": "public",
                "format_slug": "solo",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(public_attempt.status_code, 403, public_attempt.text)

        standard_attempt = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-b",
                "visibility": "invite_only",
                "format_slug": "standard_bracket",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(standard_attempt.status_code, 422, standard_attempt.text)

        legacy_solo_attempt = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-legacy",
                "visibility": "invite_only",
                "format_slug": "solo_balanced_deadlock",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(legacy_solo_attempt.status_code, 422, legacy_solo_attempt.text)

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-c",
                    "description": "Default private policy",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(created["visibility"], "invite_only")
        self.assertEqual(created["format_slug"], "solo")

        current_user = self._assert_status(await organizer["client"].get("/api/v1/users/me"), 200)
        self.assertEqual(current_user["private_tournament_monthly_remaining"], 0)

        invites = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{created['slug']}/invites"),
            200,
        )
        self.assertEqual(len(invites), 1)
        self.assertTrue(invites[0]["is_active"])
        async with session_factory()() as db_session:
            exhausted_invite = await db_session.scalar(
                select(TournamentInvite).where(TournamentInvite.id == invites[0]["id"])
            )
            self.assertIsNotNone(exhausted_invite)
            exhausted_invite.use_count = exhausted_invite.max_uses
            await db_session.commit()
        exhausted_payload = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{created['slug']}/invites"),
            200,
        )[0]
        self.assertEqual(exhausted_payload["remaining_uses"], 0)
        self.assertTrue(exhausted_payload["is_active"])

        second_private = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-d",
                "visibility": "invite_only",
                "format_slug": "solo",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(second_private.status_code, 409, second_private.text)
        self.assertIn("monthly private tournament", second_private.json()["detail"])
        self.assertIn("no additional private tournament credits", second_private.json()["detail"])

        month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        async with session_factory()() as db_session:
            tournament = await db_session.scalar(select(Tournament).where(Tournament.id == created["id"]))
            self.assertIsNotNone(tournament)
            tournament.created_at = month_start - timedelta(seconds=1)
            await db_session.commit()

        current_user = self._assert_status(await organizer["client"].get("/api/v1/users/me"), 200)
        self.assertEqual(current_user["private_tournament_monthly_remaining"], 1)
        next_month_private = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-nm",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(next_month_private["visibility"], "invite_only")

    async def test_tournament_schedule_must_be_in_the_future_without_consuming_allowance(self) -> None:
        organizer = await self._register_user("future-schedule")
        now = datetime.now(UTC)

        past_schedule = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-past",
                "visibility": "invite_only",
                "format_slug": "solo",
                "starts_at": (now - timedelta(minutes=1)).isoformat(),
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(past_schedule.status_code, 422, past_schedule.text)
        self.assertIn("Tournament start must be in the future", past_schedule.json()["detail"])

        future_schedule = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-future",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "registration_closes_at": (now + timedelta(hours=1)).isoformat(),
                    "ready_check_starts_at": (now + timedelta(hours=1)).isoformat(),
                    "ready_check_ends_at": (now + timedelta(hours=1, minutes=30)).isoformat(),
                    "captain_selection_starts_at": (now + timedelta(hours=1, minutes=30)).isoformat(),
                    "starts_at": (now + timedelta(hours=2)).isoformat(),
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(future_schedule["status"], "registration_open")

    async def test_public_credit_is_consumed_once_across_concurrent_creates(self) -> None:
        organizer = await self._register_user("concurrent-credit")
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == organizer["user_id"]))
            self.assertIsNotNone(user)
            user.public_tournament_credits = 1
            await db_session.commit()

        responses = await asyncio.gather(
            organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-ca",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-cb",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
        )
        self.assertEqual(sorted(response.status_code for response in responses), [201, 403])
        current_user = self._assert_status(await organizer["client"].get("/api/v1/users/me"), 200)
        self.assertEqual(current_user["public_tournament_credits"], 0)

    async def test_public_name_policy_handles_private_overlap_and_concurrent_public_creates(self) -> None:
        organizer = await self._register_user("name-policy")
        await self._grant_role(str(organizer["user_id"]), "admin")
        async with session_factory()() as db_session:
            user = await db_session.scalar(select(User).where(User.id == organizer["user_id"]))
            self.assertIsNotNone(user)
            user.private_tournament_credits = 1
            await db_session.commit()

        shared_name = f"{self.prefix}-same"
        first_private = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={"name": shared_name, "visibility": "invite_only", "format_slug": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        second_private = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={"name": shared_name, "visibility": "invite_only", "format_slug": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertNotEqual(first_private["slug"], second_private["slug"])

        public_with_private_name = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={"name": shared_name.upper(), "visibility": "public", "format_slug": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(public_with_private_name["visibility"], "public")

        duplicate_public = await organizer["client"].post(
            "/api/v1/tournaments",
            json={"name": shared_name, "visibility": "public", "format_slug": "solo"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(duplicate_public.status_code, 409, duplicate_public.text)

        private_after_public = await organizer["client"].post(
            "/api/v1/tournaments",
            json={"name": shared_name, "visibility": "invite_only", "format_slug": "solo"},
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(private_after_public.status_code, 409, private_after_public.text)

        concurrent_name = f"{self.prefix}-race"
        concurrent_responses = await asyncio.gather(
            organizer["client"].post(
                "/api/v1/tournaments",
                json={"name": concurrent_name, "visibility": "public", "format_slug": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            organizer["client"].post(
                "/api/v1/tournaments",
                json={"name": concurrent_name.upper(), "visibility": "public", "format_slug": "solo"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
        )
        self.assertEqual(sorted(response.status_code for response in concurrent_responses), [201, 409])

    async def test_public_permission_allows_public_create_and_team_join_is_blocked(self) -> None:
        organizer = await self._register_user("organizer")
        player = await self._register_user("player")
        admin = await self._register_user("admin")
        await self._grant_role(admin["user_id"], "admin")

        permission = self._assert_status(
            await admin["client"].patch(
                f"/api/v1/admin/users/{organizer['user_id']}/tournament-credits",
                json={
                    "public_tournament_credits": 2,
                    "private_tournament_credits": 1,
                    "note": "Allow public event smoke coverage.",
                },
                headers=same_origin_request_headers(admin["client"]),
            ),
            200,
        )
        self.assertTrue(permission["can_create_public_tournaments"])
        self.assertEqual(permission["public_tournament_credits"], 2)
        self.assertEqual(permission["private_tournament_credits"], 1)

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = created["slug"]
        self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-b",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        over_quota = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-c",
                "visibility": "public",
                "format_slug": "solo",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(over_quota.status_code, 403, over_quota.text)
        self.assertIn("no public tournament credits", over_quota.json()["detail"])

        first_private = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-pb",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(first_private["visibility"], "invite_only")
        extra_private = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-pe",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(extra_private["visibility"], "invite_only")
        exhausted_private = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-px",
                "visibility": "invite_only",
                "format_slug": "solo",
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(exhausted_private.status_code, 409, exhausted_private.text)
        current_user = self._assert_status(await organizer["client"].get("/api/v1/users/me"), 200)
        self.assertEqual(current_user["public_tournament_credits"], 0)
        self.assertEqual(current_user["private_tournament_credits"], 0)

        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        team_attempt = await player["client"].post(
            f"/api/v1/tournaments/{slug}/join",
            json={"entry_type": "team", "team_name": "No Teams"},
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(team_attempt.status_code, 422, team_attempt.text)

    async def test_create_tournament_rechecks_requested_invite_code(self) -> None:
        organizer = await self._register_user("invite-code-organizer")
        await self._grant_public_creation(organizer["user_id"])

        suggestion = self._assert_status(
            await organizer["client"].get("/api/v1/tournaments/invites/suggest-code"),
            200,
        )
        invite_code = suggestion["code"]
        self.assertTrue(suggestion["available"])

        availability = self._assert_status(
            await organizer["client"].get(
                "/api/v1/tournaments/invites/code-status",
                params={"code": invite_code.lower()},
            ),
            200,
        )
        self.assertEqual(availability["code"], invite_code)
        self.assertTrue(availability["available"])

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "visibility": "public",
                    "format_slug": "solo",
                    "invite_code": invite_code,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(created["visibility"], "public")

        async with session_factory()() as db_session:
            invite = await db_session.scalar(
                select(TournamentInvite).where(TournamentInvite.code == invite_code)
            )
            self.assertIsNotNone(invite)

        unavailable = self._assert_status(
            await organizer["client"].get(
                "/api/v1/tournaments/invites/code-status",
                params={"code": invite_code},
            ),
            200,
        )
        self.assertFalse(unavailable["available"])

        duplicate = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-b",
                "visibility": "public",
                "format_slug": "solo",
                "invite_code": invite_code,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(duplicate.status_code, 409, duplicate.text)

    async def test_create_rejects_raw_invite_codes_before_persistence(self) -> None:
        organizer = await self._register_user("strict-code-organizer")
        invalid_codes = (
            "ABCDEFGHI-",
            "ABCDEFGHI J",
            "ABCDEFGHI\nJ",
            "АБВГДЕЖЗИЙ",
        )

        for index, raw_code in enumerate(invalid_codes):
            name = f"{self.prefix}-s{index}"
            with self.subTest(raw_code=raw_code):
                status_response = await organizer["client"].get(
                    "/api/v1/tournaments/invites/code-status",
                    params={"code": raw_code},
                )
                self.assertEqual(status_response.status_code, 422, status_response.text)
                self.assertNotIn(raw_code, status_response.text)

                response = await organizer["client"].post(
                    "/api/v1/tournaments",
                    json={
                        "name": name,
                        "visibility": "invite_only",
                        "format_slug": "solo",
                        "invite_code": raw_code,
                    },
                    headers=same_origin_request_headers(organizer["client"]),
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(raw_code, response.text)
                self.assertIn(
                    "Invite code must contain 10-24 ASCII letters or digits.",
                    response.text,
                )

                async with session_factory()() as db_session:
                    self.assertIsNone(
                        await db_session.scalar(
                            select(Tournament.id).where(Tournament.name == name)
                        )
                    )
                    self.assertIsNone(
                        await db_session.scalar(
                            select(TournamentInvite.id)
                            .join(Tournament, Tournament.id == TournamentInvite.tournament_id)
                            .where(Tournament.name == name)
                        )
                    )

        canonical = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-v",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                    "invite_code": f"{self.prefix[-8:]}ab".lower(),
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        stored_invites = self._assert_status(
            await organizer["client"].get(
                f"/api/v1/tournaments/{canonical['slug']}/invites"
            ),
            200,
        )
        self.assertEqual(stored_invites[0]["code"], f"{self.prefix[-8:]}AB".upper())

    async def test_legacy_standard_bracket_tournaments_are_hidden_from_player_lists(self) -> None:
        organizer = await self._register_user("organizer")
        legacy_slug = f"{self.prefix}-legacy-standard"
        supported_slug = f"{self.prefix}-supported-solo"

        async with session_factory()() as db_session:
            tournaments = [
                Tournament(
                    slug=legacy_slug,
                    name=f"{self.prefix} legacy standard",
                    visibility="public",
                    status="registration_closed",
                    format_slug="standard_bracket",
                    organizer_user_id=organizer["user_id"],
                ),
                Tournament(
                    slug=supported_slug,
                    name=f"{self.prefix} supported solo",
                    visibility="public",
                    status="registration_closed",
                    format_slug="solo",
                    organizer_user_id=organizer["user_id"],
                ),
            ]
            db_session.add_all(tournaments)
            await db_session.flush()
            for tournament in tournaments:
                await refresh_tournament_list_read_model(
                    tournament.id,
                    db_session=db_session,
                )
            await db_session.commit()

        public_slugs = {
            tournament["slug"]
            for tournament in self._assert_status(await organizer["client"].get("/api/v1/tournaments"), 200)
        }
        self.assertIn(supported_slug, public_slugs)
        self.assertNotIn(legacy_slug, public_slugs)

        mine_slugs = {
            tournament["slug"]
            for tournament in self._assert_status(await organizer["client"].get("/api/v1/tournaments/mine"), 200)
        }
        self.assertIn(supported_slug, mine_slugs)
        self.assertNotIn(legacy_slug, mine_slugs)

        await self._check_large_public_catalog(organizer["user_id"])

    async def _check_large_public_catalog(self, organizer_id: str) -> None:
        # Together with the original solo card, expose 10,000 public cards.
        # Leave capacity unset so seeding cards does not seed participant slots.
        anchor = datetime.now(UTC)
        async with session_factory()() as db_session:
            for start in range(0, 9_999, 500):
                await db_session.execute(
                    insert(Tournament),
                    [
                        {
                            "organizer_user_id": organizer_id,
                            "slug": f"{self.prefix}-{i}",
                            "name": f"{self.prefix}-{i}",
                            "visibility": "public",
                            "format_slug": "solo",
                            "status": "registration_closed" if i % 2 else "registration_open",
                            "created_at": anchor + timedelta(microseconds=10_000 - i),
                            # Ties span page boundaries in the nearest-date order.
                            "starts_at": anchor + timedelta(days=1, minutes=i % 5),
                        }
                        for i in range(start, min(start + 500, 9_999))
                    ],
                )
            await db_session.commit()
        projected = await refresh_tournament_list_read_models_for_organizer(organizer_id)
        self.assertEqual(projected, 10_001)  # Includes the hidden legacy card.

        guest = await self._new_client()
        path = "/api/v1/tournaments"
        # Test mode bypasses the public Redis cache. Keep first and repeat
        # ASGI round trips in order, outside fixture/validation time.
        samples: dict[str, list[float]] = {}
        for order, query, stride in (
            ("created", {}, 1),
            ("nearest", {"date_sort": "nearest"}, 5),
        ):
            for _ in range(5):
                params = {"limit": "9", **query}
                for page in range(2):
                    started = perf_counter()
                    response = await guest.get(path, params=params)
                    elapsed = (perf_counter() - started) * 1000
                    samples.setdefault(f"{order}_{page + 1}", []).append(round(elapsed, 3))
                    cards = self._assert_status(response, 200)
                    self.assertEqual(response.headers["X-Limit"], "9")
                    self.assertEqual(response.headers["X-Has-More"], "true")
                    self.assertNotIn("X-Total-Count", response.headers)
                    self.assertEqual(
                        [card["slug"] for card in cards],
                        [f"{self.prefix}-{stride * i}" for i in range(page * 9, page * 9 + 9)],
                    )
                    params["cursor"] = response.headers["X-Next-Cursor"]
            if order == "created":
                stale = await guest.get(path, params={**params, "date_sort": "nearest"})
                self.assertEqual(stale.status_code, 422)

        filtered = await guest.get(path, params={"limit": "9", "status": "registration_open"})
        self.assertEqual(
            [card["slug"] for card in self._assert_status(filtered, 200)],
            [f"{self.prefix}-{i}" for i in range(0, 18, 2)],
        )
        print("tournament_catalog_10000_asgi_ms", json.dumps(samples, sort_keys=True), flush=True)

    async def test_redeem_invite_finds_private_tournament_without_persisting_access(self) -> None:
        organizer = await self._register_user("organizer")
        player = await self._register_user("player")

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "visibility": "invite_only",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = created["slug"]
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

        redeemed = self._assert_status(
            await player["client"].post(
                "/api/v1/tournaments/invites/claim",
                json={"code": invites[0]["code"], "entry_type": "solo", "team_name": None},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        self.assertEqual(redeemed["tournament"]["slug"], slug)
        self.assertIsNone(redeemed["participant"])

        mine = self._assert_status(await player["client"].get("/api/v1/tournaments/mine"), 200)
        self.assertNotIn(slug, {tournament["slug"] for tournament in mine})

        participant = self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo", "invite_code": invites[0]["code"]},
                headers=same_origin_request_headers(player["client"]),
            ),
            201,
        )
        self.assertEqual(participant["user_id"], player["user_id"])

    async def test_ready_confirmed_participant_cannot_leave(self) -> None:
        organizer = await self._register_user("leave-organizer")
        player = await self._register_user("leave-player")
        await self._grant_public_creation(str(organizer["user_id"]))
        await self._put_deadlock_profile(player, "Phantom")

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-leave",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = created["slug"]
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo"},
                headers=same_origin_request_headers(player["client"]),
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
        self._assert_status(
            await organizer["client"].post(
                f"/api/v1/tournaments/{slug}/deadlock/ready-check/start",
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self._assert_status(
            await player["client"].post(
                f"/api/v1/tournaments/{slug}/deadlock/ready-check/vote",
                json={"choice": "yes"},
                headers=same_origin_request_headers(player["client"]),
            ),
            200,
        )

        leave_response = await player["client"].delete(
            f"/api/v1/tournaments/{slug}/join",
            headers=same_origin_request_headers(player["client"]),
        )
        self.assertEqual(leave_response.status_code, 409, leave_response.text)
        self.assertIn("Confirmed participants cannot leave", leave_response.json()["detail"])
        participants = self._assert_status(
            await organizer["client"].get(f"/api/v1/tournaments/{slug}/participants"),
            200,
        )
        self.assertEqual(len(participants), 1)

    async def test_participant_search_matches_nickname_and_hides_withdrawn_rows(self) -> None:
        organizer = await self._register_user("search-organizer")
        first_player = await self._register_user("search-one")
        second_player = await self._register_user("search-two")
        await self._grant_public_creation(str(organizer["user_id"]))
        await self._put_deadlock_profile(first_player, "Oracle")
        await self._put_deadlock_profile(second_player, "Phantom")

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-search",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        slug = created["slug"]
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        for player in (first_player, second_player):
            self._assert_status(
                await player["client"].post(
                    f"/api/v1/tournaments/{slug}/join",
                    json={"entry_type": "solo"},
                    headers=same_origin_request_headers(player["client"]),
                ),
                201,
            )

        search_response = await organizer["client"].get(
            f"/api/v1/tournaments/{slug}/participants?search=search-one"
        )
        search_rows = self._assert_status(search_response, 200)
        self.assertEqual(len(search_rows), 1)
        self.assertIn("search-one", search_rows[0]["display_name"])
        self.assertEqual(search_response.headers["x-total-count"], "1")

        self._assert_status(
            await second_player["client"].delete(
                f"/api/v1/tournaments/{slug}/join",
                headers=same_origin_request_headers(second_player["client"]),
            ),
            204,
        )
        participant_response = await organizer["client"].get(
            f"/api/v1/tournaments/{slug}/participants"
        )
        participant_rows = self._assert_status(participant_response, 200)
        self.assertEqual(len(participant_rows), 1)
        self.assertEqual(participant_rows[0]["user_id"], first_player["user_id"])
        self.assertEqual(participant_response.headers["x-total-count"], "1")

    async def test_rank_limits_and_max_participants_are_enforced(self) -> None:
        organizer = await self._register_user("organizer")
        oracle_player = await self._register_user("oracle")
        phantom_player = await self._register_user("phantom")
        await self._grant_public_creation(organizer["user_id"])
        await self._put_deadlock_profile(oracle_player, "Oracle")
        await self._put_deadlock_profile(phantom_player, "Phantom")

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-a",
                    "visibility": "public",
                    "format_slug": "solo",
                    "allowed_ranks": ["Oracle"],
                    "max_participants": 1,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(created["allowed_ranks"], ["Oracle"])
        self.assertEqual(created["max_participants"], 1)
        slug = created["slug"]
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{slug}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )

        self._assert_status(
            await oracle_player["client"].post(
                f"/api/v1/tournaments/{slug}/join",
                json={"entry_type": "solo"},
                headers=same_origin_request_headers(oracle_player["client"]),
            ),
            201,
        )
        capacity_blocked = await phantom_player["client"].post(
            f"/api/v1/tournaments/{slug}/join",
            json={"entry_type": "solo"},
            headers=same_origin_request_headers(phantom_player["client"]),
        )
        self.assertEqual(capacity_blocked.status_code, 409, capacity_blocked.text)
        self.assertIn("participant limit", capacity_blocked.json()["detail"])

        rank_only = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-b",
                    "visibility": "public",
                    "format_slug": "solo",
                    "allowed_ranks": ["Oracle"],
                    "max_participants": 2,
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self._assert_status(
            await organizer["client"].patch(
                f"/api/v1/tournaments/{rank_only['slug']}/status",
                json={"status": "registration_open"},
                headers=same_origin_request_headers(organizer["client"]),
            ),
            200,
        )
        rank_blocked = await phantom_player["client"].post(
            f"/api/v1/tournaments/{rank_only['slug']}/join",
            json={"entry_type": "solo"},
            headers=same_origin_request_headers(phantom_player["client"]),
        )
        self.assertEqual(rank_blocked.status_code, 409, rank_blocked.text)
        self.assertIn("outside this tournament", rank_blocked.json()["detail"])

    async def test_max_participants_accepts_nine_digit_cap_and_rejects_larger_values(self) -> None:
        organizer = await self._register_user("organizer")
        await self._grant_public_creation(organizer["user_id"])

        headers = same_origin_request_headers(organizer["client"])
        started = perf_counter()
        response = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-a",
                "visibility": "public",
                "format_slug": "solo",
                "max_participants": 999_999_999,
            },
            headers=headers,
        )
        elapsed_ms = (perf_counter() - started) * 1000
        created = self._assert_status(response, 201)
        self.assertEqual(created["max_participants"], 999_999_999)
        print("tournament_create_999999999_asgi_ms", round(elapsed_ms, 3), flush=True)

        rejected = await organizer["client"].post(
            "/api/v1/tournaments",
            json={
                "name": f"{self.prefix}-b",
                "visibility": "public",
                "format_slug": "solo",
                "max_participants": 1_000_000_000,
            },
            headers=same_origin_request_headers(organizer["client"]),
        )
        self.assertEqual(rejected.status_code, 422, rejected.text)

    async def test_tournament_name_requires_english_and_limits_length(self) -> None:
        organizer = await self._register_user("organizer")
        await self._grant_public_creation(organizer["user_id"])

        created = self._assert_status(
            await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": f"{self.prefix}-ok",
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            ),
            201,
        )
        self.assertEqual(created["name"], f"{self.prefix}-ok")

        for invalid_name in (f"{self.prefix}-К", f"{self.prefix}-abcdefghi"):
            rejected = await organizer["client"].post(
                "/api/v1/tournaments",
                json={
                    "name": invalid_name,
                    "visibility": "public",
                    "format_slug": "solo",
                },
                headers=same_origin_request_headers(organizer["client"]),
            )
            self.assertEqual(rejected.status_code, 422, rejected.text)
