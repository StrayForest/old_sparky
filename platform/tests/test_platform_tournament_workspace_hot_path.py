from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy.dialects import postgresql
from starlette.requests import Request
from starlette.responses import Response

from apps.platform_api.app.api.routes import tournaments as tournament_routes
from apps.platform_api.app.services import (
    tournament_workspace_access as workspace_access,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class PlatformTournamentWorkspaceHotPathTests(PlatformIsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        tournament_routes._public_workspace_snapshot_cache.clear()

    def test_serialized_model_response_uses_json_payload_and_etag(self) -> None:
        class Payload(BaseModel):
            value: int

        response = tournament_routes._serialized_model_response(
            Payload(value=7),
            etag='"revision"',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(response.headers["etag"], '"revision"')
        self.assertEqual(response.body, b'{"value":7}')

    async def test_single_tournament_count_statement_uses_correlated_counts(self) -> None:
        statement = tournament_routes.tournament_with_counts_stmt()
        sql = str(statement.compile())

        self.assertIn("SELECT count(", sql)
        self.assertNotIn("GROUP BY", sql)

        # Membership/capacity stay scoped to the locked tournament. A rank
        # restriction is evaluated separately after the user lock.
        session = AsyncMock()
        session.execute.return_value = SimpleNamespace(first=lambda: None)
        await tournament_routes.participant_join_preflight(session, slug="scope", user_id="viewer")
        query = session.execute.await_args.args[0]
        sql = " ".join(str(query.compile(dialect=postgresql.dialect())).split())
        self.assertIn("tournament_participants.status", sql)
        self.assertIn("tournament_participant_slots.participant_id IS NULL", sql)
        self.assertNotIn("deadlock_profiles", sql)

        await tournament_routes.claim_participant_slot(
            session, tournament_id="scope", max_participants=500, participant_id="viewer",
        )
        session.scalar.assert_awaited_once()
        claim = session.scalar.await_args.args[0]
        sql = " ".join(str(claim.compile(dialect=postgresql.dialect())).split())
        self.assertIn("UPDATE platform.tournament_participant_slots", sql)
        self.assertIn("slot_number ASC LIMIT", sql)
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertIn("RETURNING", sql)

        session.execute.return_value = SimpleNamespace(first=lambda: ("match", None))
        match = await tournament_routes.match_and_latest_other_round_or_404(
            session, tournament_id="scope", match_id="match",
        )
        self.assertEqual(match, ("match", 0))
        query = session.execute.await_args.args[0]
        sql = " ".join(str(query.compile(dialect=postgresql.dialect())).split())
        self.assertIn("round_number DESC LIMIT", sql)
        self.assertNotIn("count(", sql)

    def test_active_participant_workspace_does_not_echo_invite_code(self) -> None:
        active_participant = SimpleNamespace(status="registered")

        self.assertIsNone(
            tournament_routes.validated_workspace_invite_code(
                invite_code_record=SimpleNamespace(code="ABCDEFGHIJ"),
                has_valid_invite_code=True,
                workspace_visible=True,
                participant_record=active_participant,
            )
        )

    def test_workspace_echoes_only_the_presented_validated_invite(self) -> None:
        self.assertEqual(
            tournament_routes.validated_workspace_invite_code(
                invite_code_record=SimpleNamespace(code="ABCDEFGHIJ"),
                has_valid_invite_code=True,
                workspace_visible=True,
                participant_record=None,
            ),
            "ABCDEFGHIJ",
        )
        self.assertIsNone(
            tournament_routes.validated_workspace_invite_code(
                invite_code_record=SimpleNamespace(code="ABCDEFGHIJ"),
                has_valid_invite_code=False,
                workspace_visible=True,
                participant_record=None,
            )
        )

    def test_workspace_etag_includes_viewer_ready_choice(self) -> None:
        common = {
            "tournament_id": "tournament-1",
            "tournament_state_version": 12,
            "workspace_view": "detail",
            "participants_limit": 0,
            "participants_offset": 0,
            "include_current_user": False,
            "user_id": "user-1",
            "bracket_revision": 3,
            "ready_check_state_version": 77,
            "ready_round_id": 11,
        }

        self.assertNotEqual(
            tournament_routes._workspace_etag_from_values(
                **common,
                ready_check_current_user_choice=None,
            ),
            tournament_routes._workspace_etag_from_values(
                **common,
                ready_check_current_user_choice="yes",
            ),
        )

    def test_deferred_membership_preserves_closed_active_status_policy(self) -> None:
        decide = tournament_routes.private_tournament_read_membership_is_active
        for active_status in ("registered", "confirmed", "checked_in"):
            self.assertTrue(
                decide(
                    visibility="invite_only",
                    organizer_user_id="organizer-1",
                    user_id="viewer-1",
                    participant_status=active_status,
                )
            )
        for inactive_or_unknown in ("withdrawn", "banned", "future_status"):
            self.assertFalse(
                decide(
                    visibility="invite_only",
                    organizer_user_id="organizer-1",
                    user_id="viewer-1",
                    participant_status=inactive_or_unknown,
                )
            )
        self.assertTrue(
            decide(
                visibility="invite_only",
                organizer_user_id="viewer-1",
                user_id="viewer-1",
                participant_status="withdrawn",
            )
        )
        self.assertTrue(
            decide(
                visibility="invite_only",
                organizer_user_id="organizer-1",
                user_id="viewer-1",
                participant_status=None,
            )
        )
        self.assertTrue(
            decide(
                visibility="public",
                organizer_user_id="organizer-1",
                user_id="viewer-1",
                participant_status="withdrawn",
            )
        )

    def test_workspace_conditional_preflight_statement_is_one_read_shape(self) -> None:
        statement = tournament_routes.workspace_conditional_preflight_stmt()
        sql = str(statement.compile())

        # Count SQL keywords and scalar-subquery forms separately so a column
        # such as captain_selection_starts_at cannot affect the query shape.
        self.assertTrue(sql.lstrip().upper().startswith("SELECT "))
        self.assertEqual(sql.upper().count("(SELECT"), 6)
        self.assertIn("platform.tournaments.visibility", sql)
        self.assertIn("platform.tournaments.organizer_user_id", sql)
        self.assertIn("platform.tournaments.bracket_revision", sql)
        self.assertNotIn("platform.tournaments.name", sql)
        self.assertNotIn("platform.tournaments.description", sql)
        self.assertIn("tournament_deadlock_ready_votes", sql)
        self.assertIn("tournament_deadlock_ready_vote_count_shards", sql)
        self.assertNotIn("JOIN platform.users", sql)

    async def test_conditional_detail_membership_read_defers_only_exact_candidate(self) -> None:
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="viewer-1"),
            role_slugs=frozenset(),
        )

        def request_for(query: bytes, headers: list[tuple[bytes, bytes]]) -> Request:
            return Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/api/v1/tournaments/night-cup/workspace",
                    "headers": headers,
                    "query_string": query,
                    "scheme": "https",
                    "server": ("testserver", 443),
                    "client": ("testclient", 1),
                }
            )

        candidate = request_for(
            b"workspace_view=detail&participants_limit=0&participants_offset=0&"
            b"include_current_user=false",
            [(b"if-none-match", b'"etag"')],
        )
        database = AsyncMock()
        await workspace_access.ensure_workspace_private_membership(
            candidate,
            auth_session=auth_session,
            db_session=database,
        )
        self.assertTrue(candidate.state.workspace_membership_preflight_pending)
        database.execute.assert_not_awaited()

        fallback_requests = (
            request_for(
                b"workspace_view=detail&participants_limit=0&participants_limit=0&"
                b"include_current_user=false",
                [(b"if-none-match", b'"etag"')],
            ),
            request_for(
                b"workspace_view=detail&participants_limit=-1&include_current_user=false",
                [(b"if-none-match", b'"etag"')],
            ),
            request_for(
                b"workspace_view=detail&participants_limit=0&include_current_user=false&"
                b"invite_code=",
                [(b"if-none-match", b'"etag"')],
            ),
            request_for(
                b"workspace_view=detail&participants_limit=0&include_current_user=false",
                [(b"if-none-match", b"  ")],
            ),
            request_for(
                b"workspace_view=detail&participants_limit=0&include_current_user=0",
                [(b"if-none-match", b'"etag"')],
            ),
        )
        for fallback in fallback_requests:
            with self.subTest(
                query=fallback.url.query,
                headers=list(fallback.headers.items()),
            ):
                with patch.object(
                    workspace_access,
                    "ensure_private_tournament_read_membership_is_active",
                    new=AsyncMock(),
                ) as original_check:
                    await workspace_access.ensure_workspace_private_membership(
                        fallback,
                        auth_session=auth_session,
                        db_session=database,
                    )
                original_check.assert_awaited_once()
                self.assertFalse(
                    getattr(
                        fallback.state,
                        "workspace_membership_preflight_pending",
                        False,
                    )
                )

    def test_workspace_base_preflight_statement_includes_viewer_access(self) -> None:
        statement = tournament_routes.workspace_base_preflight_stmt()
        sql = str(statement.compile())

        self.assertIn("workspace_tournament_id", sql)
        self.assertIn("workspace_tournament_profile_access_generation", sql)
        self.assertIn("workspace_participant_status", sql)
        self.assertIn("workspace_ready_round_id", sql)
        self.assertNotIn("SELECT platform.tournaments.id, platform.tournaments.slug", sql)
        self.assertIn("JOIN platform.users", sql)
        self.assertIn("LEFT OUTER JOIN platform.player_profiles", sql)
        self.assertNotIn(", platform.users, platform.player_profiles", sql)
        self.assertIn("tournament_participants", sql)
        self.assertIn("player_tournament_commitments", sql)
        self.assertIn("tournament_deadlock_ready_rounds", sql)
        self.assertIn("tournament_deadlock_ready_vote_count_shards", sql)
        self.assertIn("tournament_deadlock_ready_votes", sql)
        self.assertIn("workspace_base_user_id", statement.compile().params)
        self.assertIn("workspace_base_slug", statement.compile().params)

        board = tournament_routes.workspace_base_preflight_stmt(include_ready_check=False)
        board_sql = str(board.compile())
        self.assertIn("workspace_participant_status", board_sql)
        self.assertIn("workspace_tournament_profile_access_generation", board_sql)
        self.assertIn("player_tournament_commitments", board_sql)
        self.assertIn("workspace_base_user_id", board.compile().params)
        self.assertIn("workspace_base_slug", board.compile().params)
        self.assertNotIn("tournament_deadlock_ready_", board_sql)

    async def test_authenticated_workspace_reuses_base_preflight_access(self) -> None:
        created_at = datetime(2026, 9, 2, tzinfo=timezone.utc)
        tournament = SimpleNamespace(
            id="tournament-1",
            slug="night-cup",
            visibility="public",
            status="registration_closed",
            format_slug="solo",
            organizer_user_id="organizer-1",
            updated_at=created_at,
            created_at=created_at,
            bracket_revision=0,
        )
        participant = SimpleNamespace(status="registered")
        base_snapshot = tournament_routes.WorkspaceBasePreflight(
            tournament=tournament,
            organizer_display_name="Organizer",
            organizer_avatar_asset_id=None,
            participant_count=500,
            locked_roster_count=0,
            participant_record=participant,
            active_commitment=None,
            ready_check=tournament_routes.WorkspaceReadyCheckPreflight(
                round=None,
                ready_count=0,
                declined_count=0,
                current_user_choice=None,
            ),
        )
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="user-1"),
            role_slugs=frozenset(),
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/night-cup/workspace",
                "headers": [],
                "query_string": b"workspace_view=bracket_summary&include_current_user=false",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("testclient", 1),
            }
        )
        await tournament_routes.ensure_workspace_private_membership(
            request,
            auth_session=auth_session,
            db_session=AsyncMock(),
        )
        self.assertTrue(request.state.workspace_membership_preflight_pending)

        with (
            patch.object(
                tournament_routes,
                "workspace_base_preflight",
                AsyncMock(return_value=base_snapshot),
            ) as base_lookup,
            patch.object(
                tournament_routes,
                "workspace_access_for_user",
                AsyncMock(side_effect=AssertionError("base preflight owns access read")),
            ),
            patch.object(
                tournament_routes,
                "tournament_media_descriptors",
                AsyncMock(return_value=(None, None)),
            ),
            patch.object(
                tournament_routes,
                "serialize_tournament",
                return_value=tournament_routes.TournamentResponse(
                    id="tournament-1",
                    slug="night-cup",
                    name="Night Cup",
                    description=None,
                    visibility="public",
                    status="registration_closed",
                    format_slug="solo",
                    organizer_user_id="organizer-1",
                    created_at=created_at,
                ),
            ),
            patch.object(
                tournament_routes,
                "can_view_tournament_workspace_data",
                return_value=True,
            ),
            patch.object(
                tournament_routes,
                "build_tournament_workspace_bracket_summary_response",
                return_value=tournament_routes.TournamentBracketResponse(
                    tournament_id="tournament-1",
                    tournament_status="registration_closed",
                    status="pending",
                ),
            ),
            patch.object(tournament_routes, "_workspace_response_etag", return_value='"base"'),
            patch.object(tournament_routes, "_conditional_response", return_value=None),
            patch.object(
                tournament_routes,
                "_serialized_model_response",
                return_value=Response(status_code=200),
            ),
        ):
            result = await tournament_routes.get_tournament_workspace(
                slug="night-cup",
                request=request,
                response=Response(),
                participants_limit=0,
                participants_offset=0,
                workspace_view="bracket_summary",
                include_current_user=False,
                invite_code=None,
                auth_session=auth_session,
                db_session=AsyncMock(),
        )

        self.assertEqual(result.status_code, 200)
        base_lookup.assert_awaited_once()
        self.assertEqual(
            base_lookup.await_args.kwargs,
            {"slug": "night-cup", "user_id": "user-1", "include_ready_check": True},
        )

    async def test_workspace_deferred_membership_uses_snapshot_and_denies_inactive_private_member(self) -> None:
        tournament = SimpleNamespace(
            id="tournament-1",
            slug="night-cup",
            visibility="invite_only",
            status="registration_closed",
            format_slug="solo",
            organizer_user_id="organizer-1",
            updated_at=datetime(2026, 9, 2, tzinfo=timezone.utc),
            created_at=datetime(2026, 9, 2, tzinfo=timezone.utc),
            bracket_revision=0,
        )
        snapshot = tournament_routes.WorkspaceBasePreflight(
            tournament=tournament,
            organizer_display_name="Organizer",
            organizer_avatar_asset_id=None,
            participant_count=1,
            locked_roster_count=0,
            participant_record=SimpleNamespace(status="withdrawn"),
            active_commitment=None,
            ready_check=tournament_routes.WorkspaceReadyCheckPreflight(
                round=None,
                ready_count=0,
                declined_count=0,
                current_user_choice=None,
            ),
        )
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="user-1"),
            role_slugs=frozenset(),
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/night-cup/workspace",
                "headers": [],
                "query_string": b"workspace_view=bracket",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("testclient", 1),
            }
        )
        tournament_routes._set_public_workspace_snapshot_cache(
            "night-cup",
            tournament_id="tournament-1",
            tournament_updated_at=tournament.updated_at,
            response=tournament_routes.TournamentWorkspaceResponse.model_construct(
                tournament=tournament_routes.TournamentResponse.model_construct(
                    id="tournament-1", slug="night-cup", visibility="public"
                )
            ),
        )
        await tournament_routes.ensure_workspace_private_membership(
            request,
            auth_session=auth_session,
            db_session=AsyncMock(),
        )
        base_lookup = AsyncMock(return_value=snapshot)
        current_tournament = SimpleNamespace(
            id="tournament-1",
            slug="night-cup",
            visibility="invite_only",
            status="registration_closed",
            organizer_user_id="organizer-1",
            updated_at=tournament.updated_at,
        )
        db_session = AsyncMock()
        db_session.scalar = AsyncMock(return_value=current_tournament)
        with (
            patch.object(tournament_routes, "workspace_base_preflight", base_lookup),
            patch.object(
                tournament_routes,
                "_get_public_workspace_snapshot_cache",
                return_value=tournament_routes._get_public_workspace_snapshot_cache("night-cup"),
            ),
        ):
            for view in ("detail", "bracket_board"):
                with self.subTest(view=view):
                    base_lookup.reset_mock()
                    with self.assertRaises(HTTPException) as raised:
                        await tournament_routes.get_tournament_workspace(
                            slug="night-cup",
                            request=request,
                            response=Response(),
                            participants_limit=0,
                            participants_offset=0,
                            workspace_view=view,
                            include_current_user=False,
                            invite_code=None,
                            auth_session=auth_session,
                            db_session=db_session,
                        )
                    self.assertEqual(raised.exception.status_code, 403)
                    base_lookup.assert_awaited_once_with(
                        ANY,
                        slug="night-cup",
                        user_id="user-1",
                        include_ready_check=view == "detail",
                    )

        await self._check_workspace_invite_retry(tournament, request, auth_session)

    async def _check_workspace_invite_retry(self, tournament, request, auth_session):
        tournament.bracket_revision = 3
        invite = SimpleNamespace(code="ABCDEFGHIJ", revoked_at=None, expires_at=None)
        expired = SimpleNamespace(
            code=invite.code, revoked_at=None, expires_at=datetime.min.replace(tzinfo=timezone.utc),
        )
        response = Response()
        session = AsyncMock()
        session.execute.return_value = SimpleNamespace(
            first=lambda: (tournament, "Organizer", None, 1, 0), all=lambda: [],
        )
        session.scalar.side_effect = [invite, expired, invite]
        params = dict(
            slug=tournament.slug, request=request, response=response,
            participants_limit=0, participants_offset=0, workspace_view="detail",
            include_current_user=False, invite_code=invite.code, auth_session=None, db_session=session,
        )
        with (
            patch.object(tournament_routes, "get_optional_authenticated_session", return_value=None),
            patch.object(tournament_routes, "_get_public_workspace_snapshot_cache") as get_public,
            patch.object(tournament_routes, "_set_public_workspace_snapshot_cache") as set_public,
            patch.object(tournament_routes, "tournament_media_descriptors", return_value=(None, None)),
            patch.object(tournament_routes, "serialize_tournament", return_value=tournament_routes.TournamentResponse(
                id=tournament.id, slug=tournament.slug, name="Cup", description=None,
                visibility=tournament.visibility, status=tournament.status, format_slug="solo",
                organizer_user_id=tournament.organizer_user_id, created_at=tournament.created_at,
            )),
            patch.object(
                tournament_routes, "read_model_read_or_build", side_effect=tournament_routes.TournamentViewChanged,
            ) as shared,
        ):
            with self.assertRaises(HTTPException) as denied:
                await tournament_routes.get_tournament_workspace(**params)
            self.assertEqual(denied.exception.status_code, 401)
            self.assertNotIn("etag", response.headers)
            get_public.assert_not_called()
            set_public.assert_not_called()
            shared.assert_awaited_once()

            # The last fallback must neither consume nor publish shared
            # participant, bracket or ready-check data from another revision.
            params.update(auth_session=auth_session, participants_limit=10, use_read_model_cache=False)
            with (
                patch.object(tournament_routes, "workspace_access_for_user",
                             return_value=(SimpleNamespace(status="confirmed"), None)),
                patch.object(tournament_routes, "load_tournament_team_state", return_value=([], [])),
                patch.object(tournament_routes, "_get_participant_page_cache") as get_page,
                patch.object(tournament_routes, "_set_participant_page_cache") as set_page,
                patch.object(tournament_routes, "_get_ready_check_state_cache") as get_ready,
                patch.object(tournament_routes, "_set_ready_check_state_cache") as set_ready,
                patch.object(tournament_routes, "deadlock_ready_state_response_for_tournament",
                             return_value=None) as ready,
            ):
                result = await tournament_routes._render_tournament_workspace(**params)
            self.assertEqual(json.loads(result.body)["bracket"]["revision"], 3)
            shared.assert_awaited_once()
            ready.assert_awaited_once()
            for cache in (get_page, set_page, get_ready, set_ready):
                cache.assert_not_called()

    async def test_workspace_membership_fallback_keeps_blank_headers_and_invites_on_old_guard(self) -> None:
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="user-1"),
            role_slugs=frozenset(),
        )
        cases = (
            (auth_session, [], b"invite_code="),
            (auth_session, [], b"invite_code=ABCDEFGHIJ&invite_code=KLMNOPQRST"),
            (auth_session, [(b"if-none-match", b"")], b""),
            (None, [], b""),
            (SimpleNamespace(user=auth_session.user, role_slugs=frozenset({"admin"})), [], b""),
        )
        for current_auth, headers, query_string in cases:
            request = Request(
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/tournaments/night-cup/workspace",
                    "headers": headers,
                    "query_string": query_string,
                    "scheme": "http",
                    "server": ("testserver", 80),
                    "client": ("testclient", 1),
                }
            )
            with self.subTest(headers=headers, query_string=query_string, auth=current_auth), patch.object(
                workspace_access,
                "ensure_private_tournament_read_membership_is_active",
                AsyncMock(),
            ) as original_guard:
                await tournament_routes.ensure_workspace_private_membership(
                    request,
                    auth_session=current_auth,
                    db_session=AsyncMock(),
                )
                original_guard.assert_awaited_once()
                self.assertFalse(
                    hasattr(request.state, "workspace_membership_preflight_pending")
                )

    async def test_authenticated_workspace_reuses_combined_ready_check_preflight(self) -> None:
        created_at = datetime(2026, 9, 2, tzinfo=timezone.utc)
        tournament = SimpleNamespace(
            id="tournament-1",
            slug="night-cup",
            visibility="public",
            status="registration_closed",
            format_slug="solo",
            organizer_user_id="organizer-1",
            updated_at=created_at,
            created_at=created_at,
            bracket_revision=0,
        )
        ready_round = SimpleNamespace(
            id=11,
            tournament_id="tournament-1",
            status="active",
            eligible_user_ids=["user-1"],
            initiated_by_user_id="organizer-1",
            created_at=created_at,
            closed_at=None,
        )
        base_snapshot = tournament_routes.WorkspaceBasePreflight(
            tournament=tournament,
            organizer_display_name="Organizer",
            organizer_avatar_asset_id=None,
            participant_count=500,
            locked_roster_count=0,
            participant_record=SimpleNamespace(status="registered"),
            active_commitment=None,
            ready_check=tournament_routes.WorkspaceReadyCheckPreflight(
                round=ready_round,
                ready_count=37,
                declined_count=4,
                current_user_choice="yes",
            ),
        )
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="user-1"),
            role_slugs=frozenset(),
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/night-cup/workspace",
                "headers": [],
                "query_string": b"workspace_view=bracket&include_current_user=false",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("testclient", 1),
            }
        )
        serialized = Mock(return_value=Response(status_code=200))

        with (
            patch.object(
                tournament_routes,
                "workspace_base_preflight",
                AsyncMock(return_value=base_snapshot),
            ),
            patch.object(
                tournament_routes,
                "workspace_access_for_user",
                AsyncMock(side_effect=AssertionError("base preflight owns access read")),
            ),
            patch.object(
                tournament_routes,
                "tournament_media_descriptors",
                AsyncMock(return_value=(None, None)),
            ),
            patch.object(
                tournament_routes,
                "serialize_tournament",
                return_value=tournament_routes.TournamentResponse(
                    id="tournament-1",
                    slug="night-cup",
                    name="Night Cup",
                    description=None,
                    visibility="public",
                    status="registration_closed",
                    format_slug="solo",
                    organizer_user_id="organizer-1",
                    created_at=created_at,
                ),
            ),
            patch.object(
                tournament_routes,
                "can_view_tournament_workspace_data",
                return_value=True,
            ),
            patch.object(
                tournament_routes,
                "build_tournament_bracket_response",
                AsyncMock(
                    return_value=tournament_routes.TournamentBracketResponse(
                        tournament_id="tournament-1",
                        tournament_status="registration_closed",
                        status="pending",
                    )
                ),
            ),
            patch.object(
                tournament_routes,
                "build_deadlock_ready_check_state_response",
                AsyncMock(side_effect=AssertionError("combined preflight owns Ready Check read")),
            ),
            patch.object(tournament_routes, "_workspace_response_etag", return_value='"base"'),
            patch.object(tournament_routes, "_conditional_response", return_value=None),
            patch.object(tournament_routes, "_serialized_model_response", serialized),
        ):
            result = await tournament_routes.get_tournament_workspace(
                slug="night-cup",
                request=request,
                response=Response(),
                participants_limit=0,
                participants_offset=0,
                workspace_view="bracket",
                include_current_user=False,
                invite_code=None,
                auth_session=auth_session,
                db_session=AsyncMock(),
            )

        self.assertEqual(result.status_code, 200)
        workspace_response = serialized.call_args.args[0]
        self.assertEqual(workspace_response.ready_check.active_round.ready_count, 37)
        self.assertEqual(workspace_response.ready_check.active_round.declined_count, 4)
        self.assertEqual(workspace_response.ready_check.active_round.current_user_choice, "yes")
        self.assertEqual(workspace_response.ready_check.latest_round.id, 11)

    async def test_conditional_detail_returns_304_from_one_preflight_query(self) -> None:
        updated_at = datetime(2026, 9, 2, tzinfo=timezone.utc)
        tournament = SimpleNamespace(
            id="tournament-1",
            slug="night-cup",
            visibility="public",
            status="registration_closed",
            format_slug="solo",
            organizer_user_id="organizer-1",
            updated_at=updated_at,
            created_at=updated_at,
            bracket_revision=0,
        )
        db_session = AsyncMock()
        db_session.execute.return_value = Mock(
            mappings=Mock(
                return_value=Mock(
                    first=Mock(
                        return_value={
                            "tournament_id": tournament.id,
                            "organizer_user_id": tournament.organizer_user_id,
                            "visibility": tournament.visibility,
                            "format_slug": tournament.format_slug,
                            "updated_at": tournament.updated_at,
                            "created_at": tournament.created_at,
                            "bracket_revision": tournament.bracket_revision,
                            "participant_status": "registered",
                            "participant_count": 500,
                            "ready_round_id": 11,
                            "ready_count": 0,
                            "declined_count": 0,
                            "current_user_choice": None,
                        }
                    )
                )
            )
        )
        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="user-1"),
            role_slugs=frozenset(),
        )
        etag = tournament_routes._workspace_etag_from_values(
            tournament_id="tournament-1",
            tournament_state_version=tournament_routes.tournament_state_version(
                tournament,
                participant_count=500,
            ),
            workspace_view="detail",
            participants_limit=0,
            participants_offset=0,
            include_current_user=False,
            user_id="user-1",
            bracket_revision=0,
            ready_check_state_version=11_000_000,
            ready_round_id=11,
            ready_check_current_user_choice=None,
        )
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/night-cup/workspace",
                "headers": [(b"if-none-match", etag.encode("ascii"))],
                "query_string": (
                    b"participants_limit=0&participants_offset=0&"
                    b"workspace_view=detail&include_current_user=false"
                ),
                "scope": {"route": SimpleNamespace(path="/{slug}/workspace")},
            }
        )
        response = Response()

        old_membership_guard = AsyncMock()
        with patch.object(
            workspace_access,
            "ensure_private_tournament_read_membership_is_active",
            old_membership_guard,
        ):
            await tournament_routes.ensure_workspace_private_membership(
                request,
                auth_session=auth_session,
                db_session=db_session,
            )
        old_membership_guard.assert_not_awaited()
        self.assertTrue(request.state.workspace_membership_preflight_pending)

        with (
            patch.object(
                tournament_routes,
                "tournament_media_descriptors",
                AsyncMock(side_effect=AssertionError("304 must skip workspace build")),
            ),
            patch.object(
                tournament_routes,
                "workspace_access_for_user",
                AsyncMock(side_effect=AssertionError("preflight owns access read")),
            ),
            patch.object(
                tournament_routes,
                "build_tournament_workspace_detail_bracket_response",
                AsyncMock(side_effect=AssertionError("304 must skip bracket build")),
            ),
        ):
            result = await tournament_routes.get_tournament_workspace(
                slug="night-cup",
                request=request,
                response=response,
                participants_limit=0,
                participants_offset=0,
                workspace_view="detail",
                include_current_user=False,
                invite_code=None,
                auth_session=auth_session,
                db_session=db_session,
            )

        self.assertEqual(result.status_code, 304)
        self.assertEqual(result.headers["etag"], etag)
        db_session.execute.assert_awaited_once()

    async def test_registration_open_detail_does_not_query_assignment_state(self) -> None:
        published_lookup = AsyncMock(return_value=None)
        tournament = SimpleNamespace(
            id="tournament-1",
            status="registration_open",
            format_slug="solo",
            bracket_revision=0,
        )

        with patch.object(
            tournament_routes,
            "deadlock_published_auto_assignment_run_for_tournament",
            published_lookup,
        ):
            response = await tournament_routes.build_tournament_workspace_detail_bracket_response(
                AsyncMock(),
                tournament=tournament,
                can_manage=False,
            )

        published_lookup.assert_not_awaited()
        self.assertEqual(response.status, "pending")
        self.assertEqual(response.teams, [])
        self.assertEqual(response.matches, [])

    async def test_explicit_missing_avatar_does_not_repeat_profile_lookup(self) -> None:
        db_session = AsyncMock()
        tournament = SimpleNamespace(
            organizer_user_id="organizer-1",
            banner_asset_id=None,
        )

        with patch.object(
            tournament_routes,
            "load_media_descriptors",
            AsyncMock(return_value={}),
        ) as load_media:
            cover_media, organizer_avatar_media = await tournament_routes.tournament_media_descriptors(
                db_session,
                tournament,
                organizer_avatar_asset_id=None,
            )

        db_session.scalar.assert_not_awaited()
        load_media.assert_awaited_once_with(db_session, (None, None))
        self.assertIsNone(cover_media)
        self.assertIsNone(organizer_avatar_media)

    async def test_unversioned_ready_state_loads_round_and_counts_in_one_query(self) -> None:
        created_at = datetime.now(timezone.utc)
        round_row = SimpleNamespace(
            id=11,
            tournament_id="tournament-1",
            status="active",
            eligible_user_ids=["user-1"],
            initiated_by_user_id="organizer-1",
            created_at=created_at,
            closed_at=None,
        )
        db_session = AsyncMock()
        db_session.execute.return_value = Mock(
            first=Mock(return_value=(round_row, 1, 0, "yes"))
        )

        state = await tournament_routes.deadlock_ready_state_response_for_tournament(
            db_session,
            tournament_id="tournament-1",
            current_user_id="user-1",
        )

        db_session.execute.assert_awaited_once()
        self.assertEqual(state.active_round.ready_count, 1)
        self.assertEqual(state.active_round.current_user_choice, "yes")
        self.assertEqual(state.latest_round.id, 11)

    async def test_public_workspace_snapshot_serves_without_rebuilding_workspace(self) -> None:
        created_at = datetime.now(timezone.utc)
        tournament_response = tournament_routes.TournamentResponse(
            id="tournament-1",
            slug="public-cup",
            name="Public Cup",
            description=None,
            visibility="public",
            status="registration_open",
            format_slug="solo",
            organizer_user_id="organizer-1",
            created_at=created_at,
        )
        snapshot_response = tournament_routes.TournamentWorkspaceResponse(
            tournament=tournament_response,
            server_time=created_at,
        )
        tournament_routes._set_public_workspace_snapshot_cache(
            "public-cup",
            tournament_id="tournament-1",
            tournament_updated_at=created_at,
            response=snapshot_response,
        )
        current_tournament = SimpleNamespace(
            id="tournament-1",
            slug="public-cup",
            visibility="public",
            status="registration_open",
            organizer_user_id="organizer-1",
            updated_at=created_at,
        )
        db_session = AsyncMock()
        db_session.scalar = AsyncMock(return_value=current_tournament)
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/public-cup/workspace",
                "headers": [],
                "query_string": b"",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("testclient", 1),
            }
        )

        server_time_before = datetime.now(timezone.utc)
        response = await tournament_routes.get_tournament_workspace(
            "public-cup",
            request,
            Response(),
            participants_limit=0,
            participants_offset=0,
            workspace_view="detail",
            include_current_user=False,
            invite_code=None,
            auth_session=None,
            db_session=db_session,
        )
        server_time_after = datetime.now(timezone.utc)

        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.body)
        self.assertEqual(payload["tournament"]["participant_count"], 0)
        server_time = datetime.fromisoformat(payload["server_time"].replace("Z", "+00:00"))
        self.assertGreaterEqual(server_time, server_time_before)
        self.assertLessEqual(server_time, server_time_after)
        db_session.scalar.assert_awaited_once()
        db_session.execute.assert_not_awaited()

        auth_session = SimpleNamespace(
            user=SimpleNamespace(id="viewer-1"),
            role_slugs=frozenset(),
        )
        authenticated_request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/tournaments/public-cup/workspace",
                "headers": [],
                "query_string": b"",
                "scheme": "http",
                "server": ("testserver", 80),
                "client": ("testclient", 1),
            }
        )
        await tournament_routes.ensure_workspace_private_membership(
            authenticated_request,
            auth_session=auth_session,
            db_session=AsyncMock(),
        )
        authenticated_db = AsyncMock()
        authenticated_db.scalar = AsyncMock(return_value=current_tournament)
        with (
            patch.object(
                tournament_routes,
                "workspace_access_for_user",
                AsyncMock(return_value=(None, None)),
            ) as membership_lookup,
            patch.object(
                tournament_routes,
                "workspace_base_preflight",
                AsyncMock(side_effect=AssertionError("fresh public cache should return")),
            ),
        ):
            authenticated_response = await tournament_routes.get_tournament_workspace(
                "public-cup",
                authenticated_request,
                Response(),
                participants_limit=0,
                participants_offset=0,
                workspace_view="detail",
                include_current_user=False,
                invite_code=None,
                auth_session=auth_session,
                db_session=authenticated_db,
            )
        self.assertEqual(authenticated_response.status_code, 200)
        membership_lookup.assert_awaited_once_with(
            authenticated_db,
            tournament_id=current_tournament.id,
            user_id="viewer-1",
        )

    def test_runtime_invalidation_removes_public_snapshot(self) -> None:
        snapshot_response = tournament_routes.TournamentWorkspaceResponse.model_construct()
        tournament_routes._set_public_workspace_snapshot_cache(
            "public-cup",
            tournament_id="tournament-1",
            tournament_updated_at=None,
            response=snapshot_response,
        )

        tournament_routes.invalidate_tournament_runtime_caches("tournament-1")

        self.assertIsNone(
            tournament_routes._get_public_workspace_snapshot_cache("public-cup")
        )


if __name__ == "__main__":
    unittest.main()
