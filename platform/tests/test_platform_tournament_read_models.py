from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import ANY, AsyncMock, patch

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request
from starlette.responses import Response

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.services import tournament_read_models as read_models
from apps.platform_api.app.services import tournament_workspace_access as workspace_access
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class _FakeRedis:
    def __init__(self, store: dict[str, bytes], *, failure: Exception | None = None) -> None:
        self.store = store
        self.failure = failure
        self.closed = False

    async def get(self, key: str) -> bytes | None:
        if self.failure is not None:
            raise self.failure
        return self.store.get(key)

    async def eval(
        self,
        _script: str,
        _key_count: int,
        key: str,
        revision: str,
        payload: bytes,
        _ttl: str,
    ) -> int:
        if self.failure is not None:
            raise self.failure
        current = read_models._decode_envelope(self.store.get(key))
        if current is None or current.revision <= int(revision):
            self.store[key] = payload
            return 1
        return 0

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.store.pop(key, None)

    async def aclose(self) -> None:
        self.closed = True


class _Projection(BaseModel):
    value: str
    validations: ClassVar[int] = 0

    @classmethod
    def model_validate_json(cls, json_data, *args, **kwargs):
        cls.validations += 1
        return super().model_validate_json(json_data, *args, **kwargs)


class TournamentReadModelTests(PlatformIsolatedAsyncioTestCase):
    def test_serializes_pydantic_lists_as_json_objects(self) -> None:
        class Team(BaseModel):
            id: str

        self.assertEqual(
            read_models._serialize_payload([Team(id="team-1")]),
            b'[{"id":"team-1"}]',
        )

    async def test_revision_matching_hit_does_not_rebuild(self) -> None:
        store: dict[str, bytes] = {}
        clients: list[_FakeRedis] = []

        def client_factory(*, decode_responses: bool, shared: bool) -> _FakeRedis:
            self.assertFalse(decode_responses)
            self.assertTrue(shared)
            client = _FakeRedis(store)
            clients.append(client)
            return client

        _Projection.validations = 0
        built = _Projection(value="teams")
        builder = AsyncMock(return_value=built)
        with patch.object(read_models, "redis_client", side_effect=client_factory):
            first = await read_models.read_model_read_or_build(
                tournament_id="tournament-1",
                model="teams",
                revision=7,
                response_model=_Projection,
                builder=builder,
            )
            self.assertIs(first, built)
            self.assertEqual(_Projection.validations, 0)
            second = await read_models.read_model_read_or_build(
                tournament_id="tournament-1",
                model="teams",
                revision=7,
                response_model=_Projection,
                builder=builder,
            )

        self.assertEqual(first.model_dump_json(), second.model_dump_json())
        self.assertEqual(_Projection.validations, 1)
        cached = read_models._decode_envelope(
            store[read_models.read_model_key("tournament-1", "teams")]
        )
        assert cached is not None
        self.assertEqual(cached.payload, first.model_dump_json().encode("utf-8"))
        builder.assert_awaited_once()
        self.assertFalse(any(client.closed for client in clients))

        # A burst on the next revision shares one build. Waiters release
        # their connection and receive independent validated DTOs.
        started = asyncio.Event()
        finish = asyncio.Event()
        waiting = asyncio.Event()

        async def fill():
            started.set()
            await finish.wait()
            return _Projection(value="updated")

        owner_builder = AsyncMock(side_effect=fill)
        follower_builder = AsyncMock()
        waiter_session = AsyncMock()
        waiter_session.close.side_effect = waiting.set

        def read(builder, session=None):
            return read_models.read_model_read_or_build(
                tournament_id="tournament-1", model="teams", revision=8,
                response_model=_Projection, builder=builder, read_session=session,
            )

        with patch.object(read_models, "redis_client", side_effect=client_factory):
            owner = asyncio.create_task(read(owner_builder))
            await asyncio.wait_for(started.wait(), timeout=2)
            cancelled = asyncio.create_task(read(follower_builder, waiter_session))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            waiting.clear()
            follower = asyncio.create_task(read(follower_builder, waiter_session))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            finish.set()
            cold, simultaneous = await asyncio.gather(owner, follower)
            warm = await read(follower_builder)
        self.assertEqual(cold.value, "updated")
        self.assertEqual(simultaneous, cold)
        self.assertIsNot(simultaneous, cold)
        self.assertEqual(warm, cold)
        owner_builder.assert_awaited_once()
        follower_builder.assert_not_awaited()
        self.assertFalse(read_models._viewer_reads)

    async def test_corrupt_matching_cache_payload_still_fails_validation(self) -> None:
        store = {
            read_models.read_model_key("tournament-1", "teams"):
                read_models._encode_envelope(
                    revision=7,
                    payload=b'{"other":"bad"}',
                )
        }
        builder = AsyncMock(return_value=_Projection(value="unused"))

        with patch.object(
            read_models,
            "redis_client",
            side_effect=lambda **_: _FakeRedis(store),
        ):
            with self.assertRaises(ValidationError):
                await read_models.read_model_read_or_build(
                    tournament_id="tournament-1",
                    model="teams",
                    revision=7,
                    response_model=_Projection,
                    builder=builder,
                )

        builder.assert_not_awaited()

    async def test_stale_revision_cannot_overwrite_newer_projection(self) -> None:
        store: dict[str, bytes] = {}

        with patch.object(
            read_models,
            "redis_client",
            side_effect=lambda **_: _FakeRedis(store),
        ):
            newer, _ = await read_models._redis_set_if_newer(
                tournament_id="tournament-1",
                model="bracket_full",
                revision=20,
                payload=b"new",
            )
            older, _ = await read_models._redis_set_if_newer(
                tournament_id="tournament-1",
                model="bracket_full",
                revision=19,
                payload=b"old",
            )

        self.assertTrue(newer)
        self.assertFalse(older)
        envelope = read_models._decode_envelope(
            store[read_models.read_model_key("tournament-1", "bracket_full")]
        )
        assert envelope is not None
        self.assertEqual(envelope.revision, 20)
        self.assertEqual(envelope.payload, b"new")

        # Crossing a score commit or deletion mid-build must not publish
        # bytes under the preflight revision, even with an empty cache.
        store.clear()
        session = AsyncMock()
        advanced = SimpleNamespace(updated_at=datetime.now(UTC), bracket_revision=2)
        session.execute.side_effect = [
            SimpleNamespace(first=lambda: advanced),
            SimpleNamespace(first=lambda: None),
        ]
        with patch.object(read_models, "redis_client", return_value=_FakeRedis(store)):
            for deleted in (False, True):
                read = read_models.read_model_read_or_build(
                    tournament_id="tournament-1", model="bracket_full", revision=20,
                    response_model=_Projection, read_session=session,
                    builder=AsyncMock(return_value=_Projection(value="crossed")),
                )
                if deleted:
                    with self.assertRaises(HTTPException) as exc:
                        await read
                    self.assertEqual(exc.exception.status_code, 404)
                else:
                    with self.assertRaises(read_models.TournamentViewChanged):
                        await read
                self.assertEqual(store, {})
                self.assertFalse(read_models._viewer_reads)

        for repeated_change in (False, True):
            with self.subTest(repeated_change=repeated_change):
                await self._check_concurrent_score_read(repeated_change)

        # A concurrent score can also overtake the eager roster refresh.
        refresh_session = AsyncMock()
        refresh_session.__aenter__.return_value = refresh_session
        refresh_session.scalar.return_value = SimpleNamespace(
            id="tournament-1", updated_at=advanced.updated_at, bracket_revision=1,
        )
        refresh_session.execute.return_value = SimpleNamespace(first=lambda: advanced)
        with (
            patch.object(read_models, "session_factory", return_value=lambda: refresh_session),
            patch.object(
                read_models, "_build_selected_read_models_from_authoritative_db",
                return_value={"bracket_summary": _Projection(value="crossed")},
            ),
            patch.object(read_models, "_redis_set_if_newer") as write,
        ):
            await read_models.refresh_tournament_read_models("tournament-1", ("bracket_summary",))
        refresh_session.execute.assert_awaited_once()
        write.assert_not_awaited()

    async def _check_concurrent_score_read(self, repeated_change: bool) -> None:
        updated_at = datetime.now(UTC)
        old, fresh, latest = (
            SimpleNamespace(
                id="tournament-1", slug="cup", visibility="invite_only",
                status="in_progress", organizer_user_id="owner",
                updated_at=updated_at, bracket_revision=revision,
            )
            for revision in (1, 2, 3)
        )
        final = latest if repeated_change else fresh
        store: dict[str, bytes] = {}
        viewers = [SimpleNamespace(user=SimpleNamespace(id=str(i)), role_slugs=()) for i in range(3)]
        sessions = [AsyncMock() for _ in viewers]
        responses = [Response() for _ in viewers]
        waiting = [asyncio.Event(), asyncio.Event()]
        retry_waiting = asyncio.Event()
        inactive = SimpleNamespace(status="withdrawn")

        def etag(tournament):
            return tournament_routes._representation_etag(
                "bracket", tournament.id, updated_at, tournament.bracket_revision, "summary",
            )

        async def read(index):
            session = sessions[index]
            revoked = index == 2
            headers = [(b"if-none-match", etag(fresh).encode())] if revoked else []
            request = Request({
                "type": "http", "method": "GET", "path": "/cup/bracket",
                "route": SimpleNamespace(path="/{slug}/bracket"), "path_params": {"slug": "cup"},
                "headers": headers, "query_string": b"invite_code=ABCDEFGHIJ",
            })
            session.scalar.side_effect = [
                "valid", old, inactive, "valid",
                fresh, inactive, None if revoked else "valid",
                latest, inactive, "valid",
            ]

            def released():
                if index and session.connection.await_count == 0:
                    waiting[index - 1].set()
                if not revoked and session.connection.await_count == 1:
                    retry_waiting.set()

            session.close.side_effect = released
            await tournament_routes.ensure_private_tournament_read_membership_is_active(
                request, auth_session=viewers[index], db_session=session,
            )
            return await tournament_routes.get_tournament_bracket(
                slug="cup", request=request, response=responses[index],
                auth_session=viewers[index], db_session=session,
                teams_view="summary", invite_code="ABCDEFGHIJ",
            )

        async def build(session, **kwargs):
            # Keep each fill pending until followers have released their connections.
            if not session.connection.await_count:
                await asyncio.gather(*(event.wait() for event in waiting))
            elif session.connection.await_count == 1:
                await retry_waiting.wait()
            return []

        async def authenticate(request, session):
            if session.connection.await_count == 2:
                session.execute.assert_awaited_once()
                self.assertEqual(
                    str(session.execute.await_args.args[0]),
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
                )
            return viewers[sessions.index(session)]

        version = tournament_routes.tournament_state_version
        with (
            patch.object(workspace_access, "check_invite_rate_limit") as charge,
            patch.object(tournament_routes, "get_optional_authenticated_session", side_effect=authenticate),
            patch.object(tournament_routes, "tournament_matches_in_order", side_effect=build) as matches,
            patch.object(tournament_routes, "load_tournament_team_state", return_value=([], [])),
            patch.object(read_models, "redis_client", return_value=_FakeRedis(store)) as redis,
            patch.object(read_models, "_current_version", side_effect=[version(fresh), version(final)]),
        ):
            results = await asyncio.wait_for(
                asyncio.gather(*(read(i) for i in range(3)), return_exceptions=True), timeout=3,
            )
        for index in (0, 1):
            self.assertEqual(results[index].revision, final.bracket_revision)
            self.assertFalse(results[index].can_manage)
            self.assertEqual(responses[index].headers["etag"], etag(final))
        self.assertIsInstance(results[2], HTTPException)
        self.assertEqual(results[2].status_code, 403)
        self.assertNotIn("etag", responses[2].headers)
        self.assertEqual(charge.await_count, 3)
        self.assertFalse(read_models._viewer_reads)
        if repeated_change:
            self.assertEqual(matches.await_count, 4)  # two shared fills, two private snapshots
            self.assertEqual(redis.call_count, 2)  # only the shared misses
            self.assertFalse(store)
        else:
            self.assertEqual(matches.await_count, 2)
            envelope = read_models._decode_envelope(
                store[read_models.read_model_key(old.id, "bracket_summary")]
            )
            assert envelope is not None
            self.assertEqual(envelope.revision, version(fresh))
            self.assertNotIn(b"ABCDEFGHIJ", envelope.payload)

    async def test_delete_removes_all_selected_projections(self) -> None:
        tournament_id = "tournament-1"
        models = ("teams", "workspace_detail", "bracket_summary", "bracket_full")
        store = {
            read_models.read_model_key(tournament_id, model): b"projection"
            for model in models
        }
        client = _FakeRedis(store)

        with patch.object(read_models, "redis_client", return_value=client):
            await read_models.delete_tournament_read_models(tournament_id, models)

        self.assertEqual(store, {})
        self.assertFalse(client.closed)

    async def test_redis_outage_returns_authoritative_builder_payload(self) -> None:
        client = _FakeRedis({}, failure=RedisConnectionError("redis unavailable"))
        built = _Projection(value="ready")
        builder = AsyncMock(return_value=built)

        with patch.object(read_models, "redis_client", return_value=client):
            payload = await read_models.read_model_read_or_build(
                tournament_id="tournament-1",
                model="workspace_detail",
                revision=3,
                response_model=_Projection,
                builder=builder,
            )

        self.assertIs(payload, built)
        builder.assert_awaited_once()
        self.assertFalse(client.closed)

        with patch.object(read_models, "redis_client", return_value=client):
            started, waiting = asyncio.Event(), asyncio.Event()

            async def interrupted_build():
                started.set()
                await asyncio.Event().wait()

            session = AsyncMock()
            session.close.side_effect = waiting.set
            args = dict(
                tournament_id="tournament-1", model="workspace_detail", revision=3,
                response_model=_Projection,
            )
            owner = asyncio.create_task(
                read_models.read_model_read_or_build(**args, builder=interrupted_build)
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            waiter = asyncio.create_task(read_models.read_model_read_or_build(
                **args, builder=builder, read_session=session,
            ))
            await asyncio.wait_for(waiting.wait(), timeout=2)
            owner.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await owner
            with self.assertRaises(read_models.TournamentViewChanged):
                await asyncio.wait_for(waiter, timeout=2)
            self.assertFalse(read_models._viewer_reads)
            retry = await read_models.read_model_read_or_build(
                tournament_id="tournament-1", model="workspace_detail", revision=3,
                response_model=_Projection, builder=builder,
            )
        self.assertIs(retry, built)

    async def test_summary_refresh_does_not_load_members_or_profiles(self) -> None:
        tournament = SimpleNamespace(
            id="tournament-1",
            status="in_progress",
            bracket_revision=4,
        )
        team_loader = AsyncMock(return_value=([], []))
        match_loader = AsyncMock(return_value=[])
        profile_loader = AsyncMock()

        with (
            patch(
                "apps.platform_api.app.services.tournament_teams.load_tournament_team_state",
                team_loader,
            ),
            patch(
                "apps.platform_api.app.api.routes.tournaments.tournament_matches_in_order",
                match_loader,
            ),
            patch(
                "apps.platform_api.app.api.routes.tournaments.deadlock_assignment_member_profiles",
                profile_loader,
            ),
        ):
            values = await read_models._build_selected_read_models_from_authoritative_db(
                AsyncMock(),
                tournament=tournament,
                selected=("bracket_summary",),
            )

        team_loader.assert_awaited_once_with(
            ANY,
            tournament_id="tournament-1",
            include_members=False,
        )
        match_loader.assert_awaited_once_with(
            ANY,
            tournament_id="tournament-1",
        )
        profile_loader.assert_not_awaited()
        self.assertEqual(values["bracket_summary"].teams, [])

        tournament.visibility = "invite_only"
        tournament.organizer_user_id = "organizer"
        tournament.updated_at = datetime.now(UTC)
        manager = SimpleNamespace(user=SimpleNamespace(id="organizer"), role_slugs=())
        session = AsyncMock()
        session.execute.return_value = SimpleNamespace(first=lambda: tournament)
        store: dict[str, bytes] = {}
        team_loader.reset_mock()
        match_loader.reset_mock()

        async def viewer(*, invite: bool):
            return await tournament_routes.build_tournament_bracket_response(
                session, tournament=tournament, auth_session=None,
                has_valid_invite_code=invite, include_team_members=False,
            )

        with (
            patch.object(read_models, "redis_client", return_value=_FakeRedis(store)),
            patch.object(tournament_routes, "load_tournament_team_state", team_loader),
            patch.object(tournament_routes, "tournament_matches_in_order", match_loader),
            patch.object(tournament_routes, "deadlock_assignment_member_profiles", profile_loader),
        ):
            cold = await viewer(invite=True)
            warm = await viewer(invite=True)
            self.assertEqual(warm, cold)
            self.assertFalse(warm.can_manage)
            with self.assertRaises(HTTPException) as denied:
                await viewer(invite=False)
            self.assertEqual(denied.exception.status_code, 403)
            team_loader.assert_awaited_once_with(
                session, tournament_id=tournament.id, include_members=False,
            )
            match_loader.assert_awaited_once()
            session.execute.assert_awaited_once()
            managed = await tournament_routes.build_tournament_bracket_response(
                session, tournament=tournament, auth_session=manager,
                has_participant_record=False, include_team_members=False,
            )
            self.assertTrue(managed.can_manage)
            self.assertEqual(match_loader.await_count, 2)
            self.assertFalse((await viewer(invite=True)).can_manage)
            tournament.bracket_revision += 1
            self.assertEqual((await viewer(invite=True)).revision, 5)
            self.assertEqual(match_loader.await_count, 3)
            profile_loader.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
