from __future__ import annotations

import inspect
import unittest
from dataclasses import FrozenInstanceError, is_dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import make_transient_to_detached

from apps.platform_api.app.api.routes import profiles, tournaments
from apps.platform_api.app.services import deadlock_automation, player_commitments, tournament_workflow
from apps.platform_api.app.services.mutation_idempotency import (
    mutation_payload_fingerprint,
    request_idempotency_key,
)
from apps.platform_api.app.services.tournament_workflow import (
    ReadyVoteRoutePreflight,
    ReadyVoteRoundSnapshot,
    ReadyVoteTournamentSnapshot,
    ready_vote_preflight_snapshot,
    upsert_deadlock_ready_vote,
)
from python_packages.platform_infra import security
from python_packages.platform_infra.db import (
    get_db_session,
    get_lazy_db_session,
    ready_vote_db_session,
)
from python_packages.platform_infra.models import (
    TournamentDeadlockReadyVoteCountShard,
    TournamentMatch,
    TournamentParticipant,
    User,
    UserSession,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class _AsyncContext:
    def __init__(self, value):
        self.value = value
        self.exited = False

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        return False


class PersistenceConcurrencyRemediationTests(PlatformIsolatedAsyncioTestCase):
    def _check_auth_query(self, call, token: str, now: datetime, verify: bool) -> str:
        statement, params = call.args
        self.assertEqual(params, {"auth_token_digest": security.session_token_digest(token), "auth_now": now})
        compiled = statement.compile(dialect=postgresql.dialect())
        bound = compiled.construct_params(params)
        for key, column in (("auth_token_digest", UserSession.token_digest), ("auth_now", UserSession.expires_at)):
            self.assertIs(compiled.binds[key].type, column.type)
            self.assertTrue(compiled.binds[key].required)
            self.assertIsNone(compiled.params[key])
            self.assertEqual(bound[key], params[key])
        sql = " ".join(str(compiled).lower().split())
        self.assertIn("sessions.token_digest = %(auth_token_digest)s", sql)
        self.assertIn("sessions.invalidated_at is null", sql)
        self.assertIn("sessions.expires_at > %(auth_now)s", sql)
        self.assertIn("users.status =", sql)
        self.assertIn("active", bound.values())
        self.assertEqual("users.email is null or platform.users.email_verified_at is not null" in sql, verify)
        if " limit " in sql:
            self.assertIn(1, bound.values())
        return sql

    async def test_optional_read_auth_does_not_open_last_seen_transaction(self) -> None:
        request = Mock()
        db_session = Mock()
        resolved = SimpleNamespace()
        with patch.object(
            security,
            "_resolve_optional_authenticated_session",
            AsyncMock(return_value=resolved),
        ) as resolve:
            result = await security.get_optional_authenticated_session(request, db_session)

        self.assertIs(result, resolved)
        resolve.assert_awaited_once_with(
            request,
            db_session,
            touch_session=False,
        )

        settings = SimpleNamespace(platform_environment="test", platform_session_cookie_name="platform_session")
        db = Mock(execute=AsyncMock(), scalar=AsyncMock())
        shapes = {}
        with (
            patch.object(security, "get_settings", return_value=settings),
            patch.object(security, "datetime") as clock,
            patch.object(security, "_optional_auth_session_cache", {}) as cache,
            patch.object(security, "_optional_auth_cache_last_sweep_monotonic", 0.0),
            patch.object(security, "_touch_authenticated_session", new_callable=AsyncMock) as touch,
        ):
            request.cookies = {}
            self.assertIsNone(await security.get_optional_authenticated_session(request, db))
            db.execute.assert_not_awaited()
            db.scalar.assert_not_awaited()
            for i, verify in enumerate((True, False, True, False)):
                settings.platform_email_verification_required = verify
                token = f"test-session-{i}"
                request.cookies = {"platform_session": token}
                now = datetime(2026, 1, 1, i, tzinfo=UTC)
                clock.now.return_value = now
                user = User(id=f"viewer-{i}", status="active")
                session = UserSession(
                    id=f"session-{i}",
                    token_digest=security.session_token_digest(token),
                    expires_at=now + timedelta(hours=1),
                )
                db.execute.return_value = Mock(
                    all=Mock(return_value=[(session, user, "admin"), (session, user, "player")])
                )
                missed = await security.get_optional_authenticated_session(request, db)
                self.assertEqual(missed.role_slugs, {"admin", "player"})
                sql = self._check_auth_query(db.execute.await_args, token, now, verify)
                self.assertEqual(sql.count("left outer join"), 2)
                self.assertNotIn("limit", sql)
                roles = db.execute.await_args.args[0]
                self.assertEqual([col["name"] for col in roles.column_descriptions], ["UserSession", "User", "slug"])
                self.assertIs(roles, shapes.setdefault(("roles", verify), roles))
                await security._get_authenticated_session(request, db, load_roles=True, touch_session=False)
                self.assertIs(db.execute.await_args.args[0], roles)
                self._check_auth_query(db.execute.await_args, token, now, verify)

                db.execute.return_value = Mock(all=Mock(return_value=[(session, user)]))
                reduced = await security._get_authenticated_session(request, db, load_roles=False, touch_session=False)
                self.assertFalse(reduced.role_slugs)
                sql = self._check_auth_query(db.execute.await_args, token, now, verify)
                self.assertNotIn("roles", sql)
                self.assertNotIn("limit", sql)
                no_roles = db.execute.await_args.args[0]
                self.assertEqual([col["name"] for col in no_roles.column_descriptions], ["UserSession", "User"])
                self.assertIs(no_roles, shapes.setdefault(("no_roles", verify), no_roles))

                clock.now.return_value = now + timedelta(seconds=1)
                db.scalar.return_value = session.id
                hit = await security.get_optional_authenticated_session(request, db)
                self.assertEqual(hit.user.id, user.id)
                self.assertEqual(hit.role_slugs, missed.role_slugs)
                sql = self._check_auth_query(db.scalar.await_args, token, clock.now.return_value, verify)
                self.assertTrue(sql.startswith("select platform.sessions.id from "))
                self.assertNotIn("roles", sql)
                self.assertNotIn("limit", sql)
                current = db.scalar.await_args.args[0]
                self.assertIs(current, shapes.setdefault(("current", verify), current))
            self.assertEqual(db.execute.await_count, 12)
            self.assertEqual(db.scalar.await_count, 4)

            db.scalar.side_effect = [SQLAlchemyTimeoutError(), None]
            self.assertIsNone(await security.get_optional_authenticated_session(request, db))
            self.assertEqual(db.execute.await_count, 12)
            self.assertIn(security.session_token_digest(token), cache)
            clock.now.return_value = now + timedelta(seconds=2)
            db.execute.side_effect = SQLAlchemyTimeoutError()
            self.assertIsNone(await security.get_optional_authenticated_session(request, db))
            self.assertNotIn(security.session_token_digest(token), cache)
            self.assertIs(db.scalar.await_args.args[0], current)
            self.assertIs(db.execute.await_args.args[0], roles)
            for query in (db.scalar, db.execute):
                self._check_auth_query(query.await_args, token, clock.now.return_value, verify)
            touch.assert_not_awaited()

    async def test_ready_vote_auth_uses_passed_session_and_returns_detached_snapshot(self) -> None:
        request = Mock()
        request.cookies = {"platform_session": "token"}
        db_session = Mock()
        db_session.scalar = AsyncMock(return_value="user")
        settings = SimpleNamespace(
            platform_session_cookie_name="platform_session",
            platform_environment="test",
            platform_email_verification_required=False,
        )
        with patch.object(
            security,
            "get_settings",
            return_value=settings,
        ), patch.object(security, "session_factory") as session_factory:
            result = await security.authenticate_ready_vote(request, db_session)

        self.assertEqual(result.user_id, "user")
        self.assertIsNotNone(result.now)
        db_session.scalar.assert_awaited_once()
        session_factory.assert_not_called()

        self.assertTrue(is_dataclass(result))
        self.assertFalse(hasattr(result, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            result.user_id = "other-user"

    async def test_auth_bootstrap_auth_is_authoritative_without_last_seen_touch(self) -> None:
        request = Mock()
        db_session = Mock()
        request.cookies = {"platform_session": "token"}
        db_session.execute = AsyncMock(
            return_value=SimpleNamespace(
                all=lambda: [
                    SimpleNamespace(
                        user_id="user-1",
                        user_email="player@example.com",
                        user_display_name="Player",
                        user_status="active",
                        user_email_verified_at=None,
                        public_tournament_credits=2,
                        private_tournament_credits=4,
                        user_created_at=datetime(2026, 9, 2, tzinfo=UTC),
                        role_slug="player",
                    ),
                ],
            )
        )
        settings = SimpleNamespace(
            platform_session_cookie_name="platform_session",
            platform_environment="test",
            platform_email_verification_required=False,
        )
        with patch.object(security, "get_settings", return_value=settings):
            result = await security.get_authenticated_session_for_auth_bootstrap(
                request,
                db_session,
            )

        self.assertEqual(result.user.id, "user-1")
        self.assertEqual(result.role_slugs, frozenset({"player"}))
        self.assertEqual(result.user.display_name, "Player")
        db_session.execute.assert_awaited_once()

    async def test_ready_vote_auth_invalid_and_unverified_states_are_unauthorized(self) -> None:
        settings = SimpleNamespace(
            platform_session_cookie_name="platform_session",
            platform_environment="test",
            platform_email_verification_required=False,
        )
        for state in (
            "invalid-token",
            "expired-session",
            "invalidated-session",
            "inactive-user",
        ):
            with self.subTest(state=state):
                request = Mock()
                request.cookies = {"platform_session": state}
                db_session = Mock()
                db_session.scalar = AsyncMock(return_value=None)
                with (
                    patch.object(security, "get_settings", return_value=settings),
                    patch.object(security, "_touch_authenticated_session", new_callable=AsyncMock) as touch,
                ):
                    with self.assertRaises(HTTPException) as raised:
                        await security.authenticate_ready_vote(request, db_session)
                self.assertEqual(raised.exception.status_code, 401)
                touch.assert_not_awaited()

        request = Mock()
        request.cookies = {"platform_session": "unverified-session"}
        db_session = Mock()
        db_session.scalar = AsyncMock(return_value=None)
        verification_settings = SimpleNamespace(
            platform_session_cookie_name="platform_session",
            platform_environment="test",
            platform_email_verification_required=True,
        )
        with patch.object(security, "get_settings", return_value=verification_settings):
            with self.assertRaises(HTTPException) as raised:
                await security.authenticate_ready_vote(request, db_session)
        self.assertEqual(raised.exception.status_code, 401)

    async def test_ready_vote_auth_projection_is_primitive_and_verification_aware(self) -> None:
        request = Mock()
        db_session = Mock()
        db_session.scalar = AsyncMock()
        settings = SimpleNamespace(
            platform_session_cookie_name="platform_session",
            platform_environment="test",
            platform_email_verification_required=True,
        )
        with (
            patch.object(security, "get_settings", return_value=settings),
            patch.object(security, "_touch_authenticated_session", new_callable=AsyncMock) as touch,
            patch.object(security, "datetime") as clock,
        ):
            shapes = {}
            for i, verify in enumerate((False, True, False, True)):
                settings.platform_email_verification_required = verify
                token = f"vote-session-{i}"
                request.cookies = {"platform_session": token}
                db_session.scalar.return_value = f"user-{i}"
                now = datetime(2026, 1, 1, i, tzinfo=UTC)
                clock.now.return_value = now
                result = await security.authenticate_ready_vote(request, db_session)
                self.assertEqual((result.user_id, result.now), (f"user-{i}", now))
                sql = self._check_auth_query(db_session.scalar.await_args, token, now, verify)
                self.assertTrue(sql.startswith("select platform.sessions.user_id from "))
                self.assertIn(" limit ", sql)
                statement = db_session.scalar.await_args.args[0]
                self.assertIs(statement, shapes.setdefault(verify, statement))
            request.cookies = {}
            with self.assertRaises(HTTPException) as missing:
                await security.authenticate_ready_vote(request, db_session)
            self.assertEqual(missing.exception.status_code, 401)
            self.assertEqual(db_session.scalar.await_count, 4)

        # Auth stays a primitive session/user projection. Ready Vote
        # preflight owns the independent tournament lifecycle and eligibility
        # checks; merging them would be a semantic 3-to-2 query rewrite.
        self.assertNotIn("tournaments", sql)
        self.assertNotIn("tournament_participants", sql)
        self.assertNotIn("tournament_deadlock", sql)
        self.assertNotIn("roles", sql)
        self.assertNotIn("user_roles", sql)
        self.assertNotIn("last_seen", sql)
        touch.assert_not_awaited()

    async def test_ready_vote_database_scope_releases_session_after_commit_scope(self) -> None:
        db_session = Mock()
        db_session.connection = AsyncMock()
        db_session.commit = AsyncMock()
        context = _AsyncContext(db_session)
        factory = Mock(return_value=context)
        with (
            patch("python_packages.platform_infra.db.session_factory", return_value=factory),
            patch("python_packages.platform_infra.db.record_ready_vote_checkout") as checkout,
        ):
            async with ready_vote_db_session() as scoped_session:
                self.assertIs(scoped_session, db_session)
                db_session.connection.assert_awaited_once()
                await db_session.commit()
        self.assertTrue(context.exited)
        checkout.assert_called_once()

    async def test_ready_vote_database_scope_rolls_back_before_closing_on_error(self) -> None:
        db_session = Mock()
        db_session.connection = AsyncMock()
        db_session.rollback = AsyncMock()
        context = _AsyncContext(db_session)
        factory = Mock(return_value=context)
        with patch("python_packages.platform_infra.db.session_factory", return_value=factory):
            with self.assertRaisesRegex(RuntimeError, "preflight failed"):
                async with ready_vote_db_session():
                    raise RuntimeError("preflight failed")
        db_session.rollback.assert_awaited_once()
        self.assertTrue(context.exited)

    async def test_ready_vote_policy_session_does_not_eagerly_checkout(self) -> None:
        db_session = Mock()
        db_session.connection = AsyncMock()
        context = _AsyncContext(db_session)
        factory = Mock(return_value=context)
        request = SimpleNamespace(
            method="POST",
            scope={
                "route": SimpleNamespace(
                    path="/tournaments/{slug}/deadlock/ready-check/vote"
                )
            },
        )
        with patch("python_packages.platform_infra.db.session_factory", return_value=factory):
            session_generator = get_db_session(request)
            scoped_session = await anext(session_generator)
            self.assertIs(scoped_session, db_session)
            db_session.connection.assert_not_awaited()
            await session_generator.aclose()
        self.assertTrue(context.exited)

    async def test_lazy_read_session_does_not_eagerly_checkout(self) -> None:
        db_session = Mock()
        db_session.connection = AsyncMock()
        context = _AsyncContext(db_session)
        factory = Mock(return_value=context)
        with patch("python_packages.platform_infra.db.session_factory", return_value=factory):
            session_generator = get_lazy_db_session()
            scoped_session = await anext(session_generator)
            self.assertIs(scoped_session, db_session)
            db_session.connection.assert_not_awaited()
            await session_generator.aclose()
        self.assertTrue(context.exited)

    def test_ready_vote_route_has_no_request_scoped_database_dependency(self) -> None:
        parameters = inspect.signature(tournaments.vote_deadlock_ready_check).parameters
        self.assertNotIn("db_session", parameters)
        self.assertNotIn("auth_session", parameters)
        self.assertIn("request", parameters)
        self.assertEqual(
            list(inspect.signature(security.authenticate_ready_vote).parameters),
            ["request", "db_session"],
        )

    async def test_ready_vote_fast_path_validates_body_and_serializes_response(self) -> None:
        endpoint = AsyncMock(
            return_value=tournaments.TournamentDeadlockReadyVoteResponse(
                round_id=7,
                tournament_id="tournament",
                status="active",
                eligible_participant_count=2,
                current_user_choice="yes",
                changed=False,
                server_received_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        route = tournaments.ReadyVoteFastPathRoute(
            "/{slug}/deadlock/ready-check/vote",
            endpoint,
            response_model=tournaments.TournamentDeadlockReadyVoteResponse,
            methods={"POST"},
        )
        receive = AsyncMock(
            side_effect=[
                {"type": "http.request", "body": b'{"choice":"yes"}', "more_body": False}
            ]
        )
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/demo/deadlock/ready-check/vote",
                "headers": [(b"content-type", b"application/json")],
                "path_params": {"slug": "demo"},
            },
            receive,
        )

        response = await route.get_route_handler()(request)

        endpoint.assert_awaited_once()
        self.assertEqual(endpoint.await_args.kwargs["slug"], "demo")
        self.assertEqual(endpoint.await_args.kwargs["payload"].choice, "yes")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.body,
            b'{"round_id":7,"tournament_id":"tournament","status":"active",'
            b'"eligible_participant_count":2,"current_user_choice":"yes",'
            b'"changed":false,"server_received_at":"2026-01-01T00:00:00Z"}',
        )

    async def test_ready_vote_fast_path_keeps_body_validation_boundary(self) -> None:
        endpoint = AsyncMock()
        route = tournaments.ReadyVoteFastPathRoute(
            "/{slug}/deadlock/ready-check/vote",
            endpoint,
            response_model=tournaments.TournamentDeadlockReadyVoteResponse,
            methods={"POST"},
        )
        receive = AsyncMock(
            side_effect=[
                {"type": "http.request", "body": b'{"choice":"maybe"}', "more_body": False}
            ]
        )
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/demo/deadlock/ready-check/vote",
                "headers": [(b"content-type", b"application/json")],
                "path_params": {"slug": "demo"},
            },
            receive,
        )

        with self.assertRaises(RequestValidationError) as raised:
            await route.get_route_handler()(request)

        self.assertEqual(raised.exception.errors()[0]["loc"], ("body", "choice"))
        endpoint.assert_not_awaited()

    def test_ready_vote_tournament_snapshot_is_immutable_and_slot_based(self) -> None:
        snapshot = ReadyVoteTournamentSnapshot(
            id="tournament",
            slug="demo",
            format_slug="solo",
            status="registration_closed",
            admin_test_fixture=False,
            registration_closes_at=None,
            ready_check_starts_at=None,
            ready_check_ends_at=None,
            automation_ready_check_closed_at=None,
        )
        self.assertFalse(hasattr(snapshot, "__dict__"))
        with self.assertRaises(FrozenInstanceError):
            snapshot.status = "completed"

    async def test_ready_vote_preflight_uses_named_projection_flags(self) -> None:
        row = SimpleNamespace(
            id="tournament",
            slug="demo",
            format_slug="solo",
            status="registration_closed",
            admin_test_fixture=False,
            registration_closes_at=None,
            ready_check_starts_at=None,
            ready_check_ends_at=None,
            automation_ready_check_closed_at=None,
            has_participant=True,
            has_deadlock_profile=False,
            has_locked_roster=False,
            ready_round_id=None,
        )
        result = SimpleNamespace(first=Mock(return_value=row))
        db_session = Mock()
        db_session.execute = AsyncMock(return_value=result)

        preflight = await ready_vote_preflight_snapshot(
            db_session,
            slug="demo",
            user_id="user",
        )

        self.assertTrue(preflight.has_participant)
        self.assertFalse(preflight.has_deadlock_profile)
        self.assertFalse(preflight.has_locked_roster)

    async def test_manual_fixture_ready_vote_cannot_lazily_start_ready_check(self) -> None:
        now = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
        tournament = ReadyVoteTournamentSnapshot(
            id="test-fixture",
            slug="test-fixture",
            format_slug="solo",
            status="registration_closed",
            admin_test_fixture=True,
            registration_closes_at=None,
            ready_check_starts_at=now,
            ready_check_ends_at=now.replace(hour=13),
            automation_ready_check_closed_at=None,
        )
        snapshot = ReadyVoteRoutePreflight(
            tournament=tournament,
            active_round=None,
            has_participant=True,
            has_deadlock_profile=True,
            has_locked_roster=False,
        )
        db_session = Mock()
        db_session.add = Mock()
        db_session.scalars = AsyncMock()
        with (
            patch.object(tournament_workflow, "ready_vote_preflight_snapshot", AsyncMock(return_value=snapshot)),
            patch.object(tournament_workflow, "deadlock_ready_round_for_tournament", AsyncMock(return_value=None)) as active_round,
        ):
            with self.assertRaises(tournament_workflow.ReadyCheckVoteWindowError):
                await tournament_workflow.prepare_deadlock_ready_vote(
                    db_session,
                    slug=tournament.slug,
                    user_id="real-player",
                    choice="yes",
                    now=now,
                )
        active_round.assert_awaited_once_with(db_session, tournament_id=tournament.id, active_only=True)
        db_session.scalars.assert_not_awaited()
        db_session.add.assert_not_called()

    async def test_manual_fixture_with_active_ready_check_uses_existing_vote_round(self) -> None:
        now = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
        tournament = ReadyVoteTournamentSnapshot(
            id="test-fixture-active",
            slug="test-fixture-active",
            format_slug="solo",
            status="registration_closed",
            admin_test_fixture=True,
            registration_closes_at=None,
            ready_check_starts_at=now,
            ready_check_ends_at=now.replace(hour=13),
            automation_ready_check_closed_at=None,
        )
        active_round = ReadyVoteRoundSnapshot(
            id=17,
            tournament_id=tournament.id,
            status="active",
            eligible_participant_count=1,
            user_is_eligible=True,
        )
        snapshot = ReadyVoteRoutePreflight(
            tournament=tournament,
            active_round=active_round,
            has_participant=True,
            has_deadlock_profile=True,
            has_locked_roster=False,
        )
        db_session = Mock()
        db_session.scalars = AsyncMock()
        db_session.add = Mock()
        with (
            patch.object(tournament_workflow, "ready_vote_preflight_snapshot", AsyncMock(return_value=snapshot)),
            patch.object(tournament_workflow, "deadlock_ready_round_for_tournament", AsyncMock()) as lookup,
        ):
            result = await tournament_workflow.prepare_deadlock_ready_vote(
                db_session,
                slug=tournament.slug,
                user_id="real-player",
                choice="yes",
                now=now,
            )
        self.assertIs(result.active_round, active_round)
        lookup.assert_not_awaited()
        db_session.scalars.assert_not_awaited()
        db_session.add.assert_not_called()

    async def test_ready_vote_preflight_reuses_immutable_statement_shape(self) -> None:
        row = SimpleNamespace(
            id="tournament",
            slug="demo",
            format_slug="solo",
            status="registration_closed",
            admin_test_fixture=False,
            registration_closes_at=None,
            ready_check_starts_at=None,
            ready_check_ends_at=None,
            automation_ready_check_closed_at=None,
            has_participant=True,
            has_deadlock_profile=True,
            has_locked_roster=False,
            ready_round_id=None,
        )
        db_session = Mock()
        db_session.execute = AsyncMock(
            return_value=SimpleNamespace(first=Mock(return_value=row))
        )

        await ready_vote_preflight_snapshot(db_session, slug="one", user_id="user-1")
        await ready_vote_preflight_snapshot(db_session, slug="two", user_id="user-2")

        first_statement = db_session.execute.await_args_list[0].args[0]
        second_statement = db_session.execute.await_args_list[1].args[0]
        self.assertIs(first_statement, second_statement)
        self.assertEqual(
            db_session.execute.await_args_list[0].args[1],
            {"ready_vote_slug": "one", "ready_vote_user_id": "user-1"},
        )
        self.assertEqual(
            db_session.execute.await_args_list[1].args[1],
            {"ready_vote_slug": "two", "ready_vote_user_id": "user-2"},
        )

    async def test_ready_vote_upsert_uses_conditional_noop_conflict_update(self) -> None:
        db_session = Mock()
        db_session.scalar = AsyncMock(side_effect=[None, None])
        await upsert_deadlock_ready_vote(
            db_session,
            round_id=7,
            user_id="user",
            choice="yes",
            responded_at=datetime(2026, 8, 29, tzinfo=UTC),
        )
        await upsert_deadlock_ready_vote(
            db_session,
            round_id=8,
            user_id="other-user",
            choice="no",
            responded_at=datetime(2026, 8, 29, tzinfo=UTC),
        )
        statement = db_session.scalar.await_args_list[0].args[0]
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.assertIn("ON CONFLICT", sql)
        self.assertIn("WHERE", sql)
        self.assertIn("choice", sql)
        self.assertIn("RETURNING", sql)
        self.assertIsNotNone(statement._generate_cache_key())
        self.assertIs(statement, db_session.scalar.await_args_list[1].args[0])

    async def test_tournament_policy_auth_skips_ready_vote_route(self) -> None:
        request = Mock()
        request.method = "POST"
        request.scope = {"route": SimpleNamespace(path="/{slug}/deadlock/ready-check/vote")}

        result = await security.get_optional_authenticated_session_for_tournament_policy(
            request,
            Mock(),
        )

        self.assertIsNone(result)

    async def test_auth_touch_uses_isolated_session_transaction(self) -> None:
        settings = SimpleNamespace(
            platform_environment="test",
            platform_email_verification_required=True,
            platform_session_cookie_name="platform_session",
            platform_session_touch_interval_seconds=300,
        )
        request = Request({
            "type": "http",
            "method": "GET",
            "headers": [(b"cookie", b"platform_session=token")],
            "query_string": b"",
            "route": SimpleNamespace(path="/api/v1/tournaments/{slug}/profiles/{user_id}"),
            "path_params": {"slug": "cup", "user_id": "target"},
        })
        for route in (
            tournaments.get_deadlock_ready_check_state,
            tournaments.get_tournament_scoped_profile,
            tournaments.start_deadlock_ready_check,
        ):
            read_only = route is not tournaments.start_deadlock_ready_check
            authenticate = inspect.signature(route).parameters["auth_session"].default.dependency
            for stale in (True, False):
                with self.subTest(route=route.__name__, stale=stale):
                    last_seen = datetime(2020, 1, 1, tzinfo=UTC) if stale else datetime.now(UTC)
                    session = UserSession(
                        id="session", last_seen_at=last_seen, token_digest=security.session_token_digest("token"),
                    )
                    user = User(id="viewer", status="active")
                    # Attach loaded rows to a real, unbound session so close()
                    # must detach them and keep the loaded attributes usable.
                    db = AsyncSession()
                    self.addAsyncCleanup(db.close)
                    for row in (session, user):
                        make_transient_to_detached(row)
                        db.add(row)
                    rows = SimpleNamespace(all=lambda: [(session, user, "admin")])
                    touch = Mock(
                        execute=AsyncMock(return_value=SimpleNamespace(rowcount=1)),
                        commit=AsyncMock(),
                    )

                    def open_touch():
                        # A one-slot pool cannot serve a second checkout while
                        # the read still owns its membership/auth connection.
                        self.assertEqual(db.in_transaction(), not read_only)
                        return _AsyncContext(touch)

                    def remember(digest, auth):
                        self.assertEqual(digest, security.session_token_digest("token"))
                        if stale:
                            touch.commit.assert_awaited_once()
                        self.assertEqual(auth.session.last_seen_at, auth.now if stale else last_seen)

                    with (
                        patch.object(db, "execute", AsyncMock(return_value=rows)),
                        patch.object(security, "get_settings", return_value=settings),
                        patch.object(security, "session_factory", return_value=open_touch) as factory,
                        patch.object(
                            security, "remember_authenticated_session", side_effect=remember
                        ) as cache,
                    ):
                        auth = await authenticate(request, db)
                    cache.assert_called_once()
                    self.assertEqual(auth.user.id, "viewer")
                    self.assertEqual(auth.role_slugs, frozenset({"admin"}))
                    self.assertEqual(factory.call_count, int(stale))
                    self.assertEqual(db.in_transaction(), not read_only)
                    self.assertEqual(session in db, not read_only)

    async def test_profile_owner_lock_uses_for_update_query(self) -> None:
        db_session = Mock()
        db_session.scalar = AsyncMock(return_value="user")
        await profiles.lock_profile_owner(db_session, "user")
        statement = db_session.scalar.await_args.args[0]
        self.assertIsNotNone(statement._for_update_arg)

    async def test_commitment_reconciliation_locks_parent_tournaments_first(self) -> None:
        db_session = Mock()
        db_session.scalars = AsyncMock(
            side_effect=[
                SimpleNamespace(all=lambda: ["t2", "t1", "t1"]),
                SimpleNamespace(all=lambda: ["t1", "t2"]),
            ]
        )
        locked = await player_commitments.lock_active_commitment_tournaments(db_session)
        self.assertEqual(locked, ("t1", "t2"))
        lock_statement = db_session.scalars.await_args_list[1].args[0]
        self.assertIsNotNone(lock_statement._for_update_arg)

    def test_reconciliation_scopes_mutations_to_locked_tournaments(self) -> None:
        source = Path(player_commitments.__file__).read_text(encoding="utf-8")
        block = source.split("async def reconcile_player_commitments(", 1)[1]
        self.assertGreaterEqual(
            block.count("tournament_id.in_(locked_tournament_ids)"),
            3,
        )

    async def test_automation_failure_reload_reacquires_workflow_lock(self) -> None:
        tournament = SimpleNamespace(id="tournament")
        with patch.object(
            deadlock_automation,
            "lock_tournament_for_workflow",
            AsyncMock(return_value=tournament),
        ) as locked:
            result = await deadlock_automation._lock_tournament_for_failure_state(
                Mock(), "tournament"
            )
        self.assertIs(result, tournament)
        locked.assert_awaited_once()

    def test_persistent_domain_constraints_are_present_in_metadata(self) -> None:
        participant_constraints = {
            constraint.name for constraint in TournamentParticipant.__table__.constraints
        }
        self.assertIn("ck_tournament_participants_entry_type_solo", participant_constraints)
        self.assertIn("ck_tournament_participants_status_allowed", participant_constraints)

        match_constraints = {
            constraint.name for constraint in TournamentMatch.__table__.constraints
        }
        self.assertIn("ck_tournament_matches_status_allowed", match_constraints)
        self.assertIn(
            "ck_tournament_matches_completed_result_consistent", match_constraints
        )

        shard_constraints = {
            constraint.name
            for constraint in TournamentDeadlockReadyVoteCountShard.__table__.constraints
        }
        self.assertIn(
            "ck_tournament_deadlock_ready_vote_count_shards_vote_count_nonnegative",
            shard_constraints,
        )
        self.assertIn(
            "ck_tournament_deadlock_ready_vote_count_shards_shard_in_range",
            shard_constraints,
        )

    def test_idempotency_key_and_payload_fingerprint_are_stable(self) -> None:
        request = SimpleNamespace(headers={"Idempotency-Key": "retry-123"})
        self.assertEqual(request_idempotency_key(request), "retry-123")
        self.assertEqual(
            mutation_payload_fingerprint({"b": 2, "a": 1}),
            mutation_payload_fingerprint({"a": 1, "b": 2}),
        )

    def test_disqualified_self_leave_has_explicit_retention_guard(self) -> None:
        source = Path(tournaments.__file__).read_text(encoding="utf-8")
        leave_block = source.split('async def leave_tournament(', 1)[1].split(
            '@router.get("/{slug}/profiles/{user_id}"', 1
        )[0]
        # The route deliberately uses the shared inactive-status guard so both
        # retained disqualified and withdrawn rows remain organizer-owned.
        self.assertIn("participant.status in INACTIVE_PARTICIPANT_STATUSES", leave_block)
        self.assertIn("Inactive participant records cannot be changed by the participant", leave_block)
        self.assertIn("organizer must explicitly restore the participant first", leave_block)
        self.assertIn('INACTIVE_PARTICIPANT_STATUSES = ("withdrawn", "disqualified")', source)

    def test_historical_migration_no_longer_deletes_tournaments(self) -> None:
        migration = (
            Path(__file__).resolve().parents[1]
            / "alembic"
            / "versions"
            / "20260429_0011_drop_tournament_dream_slots.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("DELETE FROM platform.tournaments", migration)
        self.assertIn("will not delete tournament data", migration)


if __name__ == "__main__":
    unittest.main()
