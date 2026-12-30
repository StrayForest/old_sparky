from __future__ import annotations

from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import delete, select, update

from apps.platform_api.app.api.routes import profiles as profile_routes
from apps.platform_api.app.main import create_app
from apps.platform_api.app.services import media as media_service_helpers
from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.media.repository import MediaRepository, VariantRecord
from python_packages.platform_infra.media.service import MediaService
from python_packages.platform_infra.media.source_store import MediaSourceStore
from python_packages.platform_infra.models import (
    AuditLog,
    MediaAsset,
    MediaVariant,
    PlayerProfile,
    User,
    UserSession,
    new_uuid,
)
from tests.platform_async_case import (
    PlatformIsolatedAsyncioTestCase,
    next_test_asgi_peer,
    same_origin_request_headers,
)
from tools.platform_cleanup_live_user_qa import _validate_media_scope


class PlatformProfilesApiTests(PlatformIsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.prefix = f"it-profile-{uuid4().hex[:8]}"
        self.password = "integration-pass-123"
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
                await db_session.execute(
                    update(PlayerProfile)
                    .where(PlayerProfile.user_id.in_(user_ids))
                    .values(avatar_asset_id=None, banner_asset_id=None, team_avatar_asset_id=None)
                )
                await db_session.execute(
                    delete(MediaAsset).where(MediaAsset.owner_user_id.in_(user_ids))
                )
                await db_session.execute(delete(User).where(User.id.in_(user_ids)))
                await db_session.commit()

    async def _new_client(self) -> httpx.AsyncClient:
        return await self.clients.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app, client=next_test_asgi_peer()),
                base_url="https://testserver",
            )
        )

    async def _register(self, label: str) -> httpx.AsyncClient:
        client = await self._new_client()
        response = await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{self.prefix}-{label}@example.com",
                "password": self.password,
                "display_name": f"test-{label}"[:15],
            },
            headers=same_origin_request_headers(client),
        )
        self.assertEqual(response.status_code, 201, response.text)
        return client

    async def test_registration_rejects_nickname_longer_than_fifteen_characters(self) -> None:
        client = await self._new_client()
        response = await client.post(
            "/api/v1/auth/register",
            json={
                "email": f"{self.prefix}-long-name@example.com",
                "password": self.password,
                "display_name": "x" * 16,
            },
            headers=same_origin_request_headers(client),
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_public_profile_hides_email_and_exposes_non_auth_contacts(self) -> None:
        owner = await self._register("owner")
        handle = f"{self.prefix}-player"
        account_response = await owner.put(
            "/api/v1/profiles/me",
            json={
                "handle": handle,
                "contact_email": "private@example.com",
                "discord_account": "private-discord",
                "region": "Private region",
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(account_response.status_code, 200, account_response.text)
        deadlock_response = await owner.put(
            "/api/v1/profiles/me/deadlock",
            json={
                "rank": "Oracle",
                "subrank": 4,
                "playtime": "1001-1500",
                "roles": ["Carry"],
                "pool": ["Yamato", "Abrams", "The Doorman", "Doorman"],
                "captain_priority": "neutral",
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(deadlock_response.status_code, 200, deadlock_response.text)

        anonymous = await self._new_client()
        response = await anonymous.get(f"/api/v1/profiles/public/{handle}")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["handle"], handle)
        self.assertEqual(payload["deadlock_profile"]["rank"], "Oracle")
        self.assertEqual(payload["deadlock_profile"]["pool"], ["Yamato", "Abrams", "The Doorman"])
        self.assertNotIn("contact_email", payload)
        self.assertNotIn("steam_id", payload)
        self.assertNotIn("steam_linked", payload)
        self.assertEqual(payload["discord_account"], "private-discord")
        self.assertEqual(payload["region"], "Private region")

    async def test_contact_opt_out_survives_partial_saves_and_legacy_discord_reads(self) -> None:
        owner = await self._register("privacy")
        anonymous = await self._new_client()
        handle = f"{self.prefix}-privacy"
        owner_id = (await owner.get("/api/v1/profiles/me")).json()["user_id"]
        editor = {"X-Profile-Owner": owner_id}

        async def edit(**fields):
            response = await owner.put(
                "/api/v1/profiles/me", json=fields, headers=same_origin_request_headers(owner, extra=editor)
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        async def public_contacts():
            response = await anonymous.get(f"/api/v1/profiles/public/{handle}")
            self.assertEqual(response.status_code, 200, response.text)
            public = response.json()
            for key in ("show_discord", "show_telegram", "hidden_discord_account"):
                self.assertNotIn(key, public)
            return public["discord_account"], public["telegram_account"]

        saved = await edit(handle=handle, discord_account=" gamer ", telegram_account=" @player ")
        self.assertTrue(saved["show_discord"])
        self.assertTrue(saved["show_telegram"])
        self.assertEqual(await public_contacts(), ("gamer", "@player"))
        with patch.object(
            profile_routes, "refresh_tournament_list_read_models_for_organizer_after_commit"
        ) as refresh_catalog:
            await edit(show_discord=False)
            refresh_catalog.assert_not_awaited()
        self.assertEqual(await public_contacts(), (None, "@player"))
        await edit(discord_account="revised", show_telegram=False)
        await edit(region="EU")
        self.assertEqual(await public_contacts(), (None, None))
        for suffix in ("", "/workspace", "/bootstrap"):
            result = await owner.get(f"/api/v1/profiles/me{suffix}")
            self.assertEqual(result.status_code, 200, result.text)
            profile = result.json()["profile"] if suffix else result.json()
            self.assertEqual(profile["discord_account"], "revised")
            self.assertEqual(profile["telegram_account"], "@player")
            self.assertFalse(profile["show_discord"])
            self.assertFalse(profile["show_telegram"])
            self.assertNotIn("hidden_discord_account", profile)

        async with session_factory()() as db:
            row = await db.get(PlayerProfile, saved["user_id"])
            self.assertIsNone(row.discord_account)
            self.assertEqual(row.hidden_discord_account, "revised")
            audits = await db.scalars(select(AuditLog.payload).where(
                AuditLog.actor_user_id == saved["user_id"], AuditLog.action == "profile.update"
            ))
            for payload in audits:
                self.assertNotIn("discord_account", payload)
                self.assertNotIn("telegram_account", payload)

        await edit(show_discord=True)
        self.assertEqual(await public_contacts(), ("revised", None))
        await edit(show_telegram=True, telegram_account="  ", discord_account=None)
        self.assertEqual(await public_contacts(), (None, None))

        # A stale tab may retry with a new session's valid CSRF token. None of
        # the editor mutations may apply to that account, including uploads.
        other = await self._register("new-session")
        base = "/api/v1/profiles/me"
        before = (await other.get(f"{base}/workspace")).json()
        stale = same_origin_request_headers(other, extra=editor)
        for suffix, payload in (
            ("", {"discord_account": "other-player", "show_discord": False}),
            ("/deadlock", {"rank": "Oracle", "subrank": 4, "playtime": "1001-1500", "roles": ["Carry"]}),
            ("/captain", {"captain_team_name": "Other", "slots": []}),
        ):
            rejected = await other.put(f"{base}{suffix}", json=payload, headers=stale)
            self.assertEqual(rejected.status_code, 409, rejected.text)
            self.assertEqual(rejected.json()["detail"], "Profile owner changed. Reload the page before saving.")
        with patch.object(profile_routes, "api_media_service") as service:
            for purpose in ("avatar", "banner", "team-avatar"):
                media = f"{base}/{purpose}"
                upload = await other.post(
                    media, files={"file": ("profile.png", b"stale", "image/png")}, headers=stale
                )
                self.assertEqual(upload.status_code, 409, upload.text)
                unlink = await other.delete(media, headers=stale)
                self.assertEqual(unlink.status_code, 409, unlink.text)
            service.assert_not_called()
        self.assertEqual((await other.get(f"{base}/workspace")).json(), before)

        for invalid in (
            {"show_telegram": "true"}, {"show_discord": None}, {"display_name": " a "},
            {"telegram_account": "x" * 65}, {"hidden_discord_account": "bypass"},
            {"team_avatar_asset_id": new_uuid()}, {"banner_removed": True},
        ):
            rejected = await owner.put(
                "/api/v1/profiles/me", json=invalid, headers=same_origin_request_headers(owner)
            )
            self.assertEqual(rejected.status_code, 422, rejected.text)

    async def test_profile_rejects_manual_steam_identity(self) -> None:
        owner = await self._register("manual-steam")
        response = await owner.put(
            "/api/v1/profiles/me",
            json={"steam_id": "76561198000000000"},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_unknown_profile_is_not_resolvable(self) -> None:
        owner = await self._register("known")
        handle = f"{self.prefix}-known"
        response = await owner.put(
            "/api/v1/profiles/me",
            json={"handle": handle},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(response.status_code, 200, response.text)

        anonymous = await self._new_client()
        known_response = await anonymous.get(f"/api/v1/profiles/public/{handle}")
        missing_response = await anonymous.get(f"/api/v1/profiles/public/{self.prefix}-missing")
        self.assertEqual(known_response.status_code, 200, known_response.text)
        self.assertEqual(missing_response.status_code, 404, missing_response.text)

    async def test_captain_team_name_is_saved_on_profile(self) -> None:
        owner = await self._register("captain")
        response = await owner.put(
            "/api/v1/profiles/me",
            json={"captain_team_name": "Alpha Team"},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["captain_team_name"], "Alpha Team")

        loaded = await owner.get("/api/v1/profiles/me")
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()["captain_team_name"], "Alpha Team")

        cleared = await owner.put(
            "/api/v1/profiles/me",
            json={"captain_team_name": ""},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertIsNone(cleared.json()["captain_team_name"])

    async def test_explicit_null_clears_nullable_profile_fields_and_is_audited(self) -> None:
        owner = await self._register("clear-fields")
        initial = await owner.put(
            "/api/v1/profiles/me",
            json={
                "handle": f"{self.prefix}-clear",
                "bio": "Retained bio",
                "contact_email": "private@example.com",
                "region": "EU",
                "discord_account": "old-discord",
                "captain_team_name": "Old Team",
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(initial.status_code, 200, initial.text)

        cleared = await owner.put(
            "/api/v1/profiles/me",
            json={
                "handle": None,
                "bio": None,
                "contact_email": None,
                "region": None,
                "discord_account": None,
                "captain_team_name": None,
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        payload = cleared.json()
        for field in (
            "handle",
            "bio",
            "contact_email",
            "region",
            "discord_account",
            "captain_team_name",
        ):
            with self.subTest(field=field):
                self.assertIsNone(payload[field])

        async with session_factory()() as db_session:
            user = await db_session.scalar(
                select(User).where(
                    User.email == f"{self.prefix}-clear-fields@example.com"
                )
            )
            self.assertIsNotNone(user)
            profile = await db_session.scalar(
                select(PlayerProfile).where(PlayerProfile.user_id == user.id)
            )
            self.assertIsNotNone(profile)
            for field in (
                "handle",
                "bio",
                "contact_email",
                "region",
                "discord_account",
                "captain_team_name",
            ):
                with self.subTest(db_field=field):
                    self.assertIsNone(getattr(profile, field))
            audit = await db_session.scalar(
                select(AuditLog)
                .where(
                    AuditLog.actor_user_id == user.id,
                    AuditLog.action == "profile.update",
                )
                .order_by(AuditLog.id.desc())
            )
            self.assertIsNotNone(audit)
            self.assertIsNone(audit.payload["contact_email"])
            self.assertNotIn("display_name", audit.payload)

    async def test_omitted_profile_fields_are_unchanged_and_display_name_null_is_rejected(self) -> None:
        owner = await self._register("omit-fields")
        saved = await owner.put(
            "/api/v1/profiles/me",
            json={
                "handle": f"{self.prefix}-omit",
                "bio": "Keep this bio",
                "contact_email": "keep@example.com",
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(saved.status_code, 200, saved.text)

        omitted = await owner.put(
            "/api/v1/profiles/me",
            json={"region": None},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(omitted.status_code, 200, omitted.text)
        self.assertEqual(omitted.json()["handle"], f"{self.prefix}-omit")
        self.assertEqual(omitted.json()["bio"], "Keep this bio")
        self.assertEqual(omitted.json()["contact_email"], "keep@example.com")

        invalid = await owner.put(
            "/api/v1/profiles/me",
            json={"display_name": None},
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(invalid.status_code, 422, invalid.text)

    async def test_profile_update_rejects_arbitrary_media_urls(self) -> None:
        owner = await self._register("media-url")
        response = await owner.put(
            "/api/v1/profiles/me",
            json={
                "avatar_url": "https://attacker.invalid/avatar.png",
                "banner_url": "https://attacker.invalid/banner.png",
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(response.status_code, 422, response.text)

        profile = await owner.get("/api/v1/profiles/me")
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertIsNone(profile.json()["avatar_url"])
        self.assertIsNone(profile.json()["banner_url"])

    async def test_ready_profile_media_is_serialized_from_database_metadata(self) -> None:
        owner = await self._register("ready-media")
        me = await owner.get("/api/v1/users/me")
        self.assertEqual(me.status_code, 200, me.text)
        user_id = me.json()["id"]
        asset_id = new_uuid()
        handle = f"{self.prefix}-ready"
        object_key = f"public/avatars/{user_id}/{asset_id}/avatar-256.webp"

        async with session_factory()() as db_session:
            db_session.add(
                MediaAsset(
                    id=asset_id,
                    owner_user_id=user_id,
                    purpose="profile_avatar",
                    status="ready",
                    source_mime="image/png",
                    source_bytes=68,
                    source_sha256="a" * 64,
                    version_id=new_uuid(),
                    attempt_count=1,
                )
            )
            await db_session.flush()
            db_session.add(
                MediaVariant(
                    id=new_uuid(),
                    asset_id=asset_id,
                    variant_name="avatar-256",
                    object_key=object_key,
                    mime_type="image/webp",
                    width=256,
                    height=256,
                    byte_size=1234,
                    sha256="b" * 64,
                )
            )
            profile = await db_session.scalar(
                select(PlayerProfile).where(PlayerProfile.user_id == user_id)
            )
            profile.handle = handle
            profile.avatar_asset_id = asset_id
            profile.avatar_url = None
            await db_session.commit()

        settings = SimpleNamespace(
            platform_media_public_base_url="https://media.example.test"
        )
        with patch.object(media_service_helpers, "get_settings", return_value=settings):
            response = await owner.get("/api/v1/profiles/me")
            self.assertEqual(response.status_code, 200, response.text)
            expected_url = f"https://media.example.test/{object_key}"
            self.assertEqual(response.json()["avatar_url"], expected_url)
            self.assertEqual(
                response.json()["avatar_media"]["variants"][0]["url"],
                expected_url,
            )

            anonymous = await self._new_client()
            public = await anonymous.get(f"/api/v1/profiles/public/{handle}")
            self.assertEqual(public.status_code, 200, public.text)
            self.assertEqual(public.json()["avatar_url"], expected_url)
            self.assertFalse(public.json()["banner_removed"])
            self.assertFalse(response.json()["banner_removed"])

            # Deleting the bundled banner is meaningful even without a media row.
            with patch.object(
                profile_routes, "api_media_service",
                side_effect=lambda db: MediaService(
                    db_session=db, source_store=object(), processor=object(), storage=object(),
                ),
            ):
                for _ in range(2):
                    deleted = await owner.delete(
                        "/api/v1/profiles/me/banner",
                        headers=same_origin_request_headers(owner, extra={"X-Profile-Owner": user_id}),
                    )
                    self.assertEqual(deleted.status_code, 202, deleted.text)
                    self.assertEqual(deleted.json(), {"asset_id": None, "status": "deleted"})
            for suffix in ("", "/workspace", "/bootstrap"):
                result = await owner.get(f"/api/v1/profiles/me{suffix}")
                self.assertEqual(result.status_code, 200, result.text)
                profile = result.json()["profile"] if suffix else result.json()
                self.assertTrue(profile["banner_removed"])
                self.assertIsNone(profile["banner_media"])
                self.assertEqual(profile["avatar_url"], expected_url)
            public = await anonymous.get(f"/api/v1/profiles/public/{handle}")
            self.assertTrue(public.json()["banner_removed"])
            self.assertIsNone(public.json()["banner_url"])

            owned_status = await owner.get(f"/api/v1/media/{asset_id}/status")
            self.assertEqual(owned_status.status_code, 200, owned_status.text)
            self.assertEqual(owned_status.json()["variants"][0]["url"], expected_url)

    async def test_account_password_change_requires_current_password_and_revokes_other_sessions(self) -> None:
        owner = await self._register("security")
        email = f"{self.prefix}-security@example.com"
        second_session = await self._new_client()
        login = await second_session.post(
            "/api/v1/auth/login",
            json={"email": email, "password": self.password},
            headers=same_origin_request_headers(second_session),
        )
        self.assertEqual(login.status_code, 200, login.text)

        new_password = "new-integration-pass-456"
        rejected = await owner.patch(
            "/api/v1/auth/account",
            json={
                "current_password": "wrong-password",
                "new_password": new_password,
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(rejected.status_code, 401, rejected.text)

        updated = await owner.patch(
            "/api/v1/auth/account",
            json={
                "current_password": self.password,
                "new_password": new_password,
            },
            headers=same_origin_request_headers(owner),
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["email"], email)
        synced_profile = await owner.get("/api/v1/profiles/me")
        self.assertEqual(synced_profile.status_code, 200, synced_profile.text)
        self.assertEqual(synced_profile.json()["contact_email"], email)

        current_session = await owner.get("/api/v1/users/me")
        self.assertEqual(current_session.status_code, 200, current_session.text)
        self.assertEqual(current_session.json()["email"], email)
        revoked_session = await second_session.get("/api/v1/users/me")
        self.assertEqual(revoked_session.status_code, 401, revoked_session.text)

        fresh = await self._new_client()
        old_login = await fresh.post(
            "/api/v1/auth/login",
            json={"email": email, "password": self.password},
            headers=same_origin_request_headers(fresh),
        )
        self.assertEqual(old_login.status_code, 401, old_login.text)
        new_login = await fresh.post(
            "/api/v1/auth/login",
            json={"email": email, "password": new_password},
            headers=same_origin_request_headers(fresh),
        )
        self.assertEqual(new_login.status_code, 200, new_login.text)

        async with session_factory()() as db_session:
            active_sessions = list(
                (
                    await db_session.scalars(
                        select(UserSession).where(
                            UserSession.user_id == updated.json()["id"],
                            UserSession.invalidated_at.is_(None),
                        )
                    )
                ).all()
            )
            self.assertEqual(len(active_sessions), 2)

    async def test_unlinked_team_avatar_cannot_be_restored_by_inflight_worker(self) -> None:
        owner = await self._register("late-avatar")
        user_id = (await owner.get("/api/v1/profiles/me")).json()["user_id"]
        asset_id = new_uuid()
        now = datetime.now(UTC)
        async with session_factory()() as worker:
            repo = MediaRepository(worker)
            repo.add_pending_asset(
                asset_id=asset_id, owner_user_id=user_id, tournament_id=None,
                purpose="profile_team_avatar", source_mime="image/png",
                source_bytes=68, source_sha256="b" * 64,
            )
            await worker.commit()
            claimed = await repo.claim_for_processing(
                asset_id, now=now, stale_before=now - timedelta(minutes=5), max_attempts=3
            )
            await worker.commit()
            async with session_factory()() as writer:
                unlinked = await MediaRepository(writer).unlink_active_asset(
                    purpose="profile_team_avatar", owner_id=user_id,
                    now=now, cleanup_grace=timedelta(days=1),
                )
                self.assertEqual(unlinked, asset_id)
                await writer.commit()

            self.assertEqual(claimed.status, "processing")
            variant = VariantRecord(
                variant_name="avatar-256",
                object_key=f"public/avatars/{user_id}/{asset_id}/avatar-256.webp",
                mime_type="image/webp", width=256, height=256, byte_size=100, sha256="a" * 64,
            )
            with self.assertRaisesRegex(RuntimeError, "not in processing state"):
                await repo.finalize_ready(asset_id, (variant,), now=now, cleanup_grace=timedelta(days=1))
            await worker.rollback()
        async with session_factory()() as check:
            self.assertIsNone((await check.get(PlayerProfile, user_id)).team_avatar_asset_id)
            self.assertEqual((await check.get(MediaAsset, asset_id)).status, "replaced")

    async def test_avatar_upload_is_staged_owner_safe_and_replaces_inflight_media(self) -> None:
        owner = await self._register("avatar")
        outsider = await self._register("avatar-outsider")
        profile = await owner.get("/api/v1/profiles/me")
        self.assertEqual(profile.status_code, 200, profile.text)
        self.assertEqual(profile.json()["account_email"], f"{self.prefix}-avatar@example.com")

        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
            b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
            b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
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
                patch.object(profile_routes, "api_media_service", side_effect=service_factory),
                patch.object(
                    profile_routes,
                    "enqueue_media_asset",
                    side_effect=lambda asset_id: queued.append(asset_id),
                ),
            ):
                gif_rejected = await owner.post(
                    "/api/v1/profiles/me/avatar",
                    files={"file": ("avatar.gif", b"GIF89a", "image/gif")},
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(gif_rejected.status_code, 415, gif_rejected.text)
                self.assertEqual(gif_rejected.json()["detail"]["code"], "unsupported_media_type")

                oversized = b"\x89PNG\r\n\x1a\n" + b"0" * settings.platform_media_max_input_bytes
                too_large = await owner.post(
                    "/api/v1/profiles/me/avatar",
                    files={"file": ("avatar.png", oversized, "image/png")},
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(too_large.status_code, 413, too_large.text)
                self.assertEqual(too_large.json()["detail"]["code"], "media_too_large")

                first = await owner.post(
                    "/api/v1/profiles/me/avatar",
                    files={"file": ("avatar.png", tiny_png, "image/png")},
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(first.status_code, 202, first.text)
                first_asset_id = first.json()["asset_id"]
                self.assertEqual(first.json()["status"], "pending")
                self.assertEqual(queued, [first_asset_id])

                owned_status = await owner.get(first.json()["status_url"])
                self.assertEqual(owned_status.status_code, 200, owned_status.text)
                self.assertEqual(owned_status.json()["status"], "pending")
                hidden_status = await outsider.get(first.json()["status_url"])
                self.assertEqual(hidden_status.status_code, 404, hidden_status.text)

                team = await owner.post(
                    "/api/v1/profiles/me/team-avatar",
                    files={"file": ("team.png", tiny_png, "image/png")},
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(team.status_code, 202, team.text)
                team_id = team.json()["asset_id"]
                self.assertEqual(queued, [first_asset_id, team_id])
                self.assertEqual((await outsider.get(team.json()["status_url"])).status_code, 404)
                self.assertEqual((await owner.get(first.json()["status_url"])).json()["status"], "pending")
                owner_id = profile.json()["user_id"]
                outsider_id = (await outsider.get("/api/v1/profiles/me")).json()["user_id"]
                now = datetime.now(UTC)
                async with session_factory()() as db:
                    repo = MediaRepository(db)
                    claimed = await repo.claim_for_processing(
                        team_id, now=now, stale_before=now - timedelta(minutes=5), max_attempts=3
                    )
                    self.assertEqual(claimed.purpose, "profile_team_avatar")
                    variant = VariantRecord(
                        variant_name="avatar-256",
                        object_key=f"public/avatars/{owner_id}/{team_id}/avatar-256.webp",
                        mime_type="image/webp", width=256, height=256, byte_size=100, sha256="a" * 64,
                    )
                    await repo.finalize_ready(team_id, (variant,), now=now, cleanup_grace=timedelta(days=1))
                    await db.commit()
                    # The cleanup guard must detect even a reference from a
                    # profile that is not listed in the fixture inventory.
                    await db.execute(update(PlayerProfile).where(
                        PlayerProfile.user_id == outsider_id
                    ).values(team_avatar_asset_id=team_id))
                    with self.assertRaisesRegex(RuntimeError, "outside its liveqa profile owner"):
                        await _validate_media_scope(db, {owner_id}, set(), {first_asset_id, team_id})
                    await db.rollback()

                media_settings = SimpleNamespace(platform_media_public_base_url="https://media.example.test")
                with patch.object(media_service_helpers, "get_settings", return_value=media_settings):
                    loaded = (await owner.get("/api/v1/profiles/me/bootstrap")).json()["profile"]
                    self.assertIsNone(loaded["avatar_media"])
                    self.assertIsNone(loaded["banner_media"])
                    self.assertEqual(loaded["team_avatar_media"]["asset_id"], team_id)
                    self.assertEqual(
                        loaded["team_avatar_media"]["variants"][0]["url"],
                        f"https://media.example.test/{variant.object_key}",
                    )

                second = await owner.post(
                    "/api/v1/profiles/me/avatar",
                    files={"file": ("avatar.png", tiny_png, "image/png")},
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(second.status_code, 202, second.text)
                replaced_status = await owner.get(first.json()["status_url"])
                self.assertEqual(replaced_status.json()["status"], "replaced")

                deleted = await owner.delete(
                    "/api/v1/profiles/me/avatar",
                    headers=same_origin_request_headers(owner),
                )
                self.assertEqual(deleted.status_code, 202, deleted.text)
                self.assertEqual(deleted.json()["status"], "cleanup_pending")
                second_status = await owner.get(second.json()["status_url"])
                self.assertEqual(second_status.json()["status"], "replaced")
                team_delete = await owner.delete(
                    "/api/v1/profiles/me/team-avatar", headers=same_origin_request_headers(owner)
                )
                self.assertEqual(team_delete.status_code, 202, team_delete.text)
                self.assertEqual(team_delete.json()["asset_id"], team_id)
                self.assertEqual((await owner.get(team.json()["status_url"])).json()["status"], "replaced")
                self.assertIsNone((await owner.get("/api/v1/profiles/me")).json()["team_avatar_media"])

        owner_record = await owner.get("/api/v1/users/me")
        self.assertEqual(owner_record.status_code, 200, owner_record.text)
        async with session_factory()() as db_session:
            audit_actions = set(
                await db_session.scalars(
                    select(AuditLog.action).where(
                        AuditLog.actor_user_id == owner_record.json()["id"]
                    )
                )
            )
        self.assertIn("profile.avatar.upload.accepted", audit_actions)
        self.assertIn("profile.avatar.delete.accepted", audit_actions)
        self.assertIn("profile.team_avatar.upload.accepted", audit_actions)
        self.assertIn("profile.team_avatar.delete.accepted", audit_actions)
