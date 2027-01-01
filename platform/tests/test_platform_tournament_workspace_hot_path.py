from __future__ import annotations

import gzip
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
    bracket_transport,
    player_commitments,
    tournament_participant_capacity as capacity,
    tournament_workspace_access as workspace_access,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


class PlatformTournamentWorkspaceHotPathTests(PlatformIsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        tournament_routes._public_workspace_snapshot_cache.clear()

    async def _check_registration_preview(self) -> None:
        rows = [(f"user-{index}", f"avatar-{index}") for index in range(6)]
        db = AsyncMock()
        db.execute.return_value = SimpleNamespace(all=lambda: rows)
        avatar = SimpleNamespace(status="ready", variants=[
            SimpleNamespace(name="avatar-128", url="/small"),
            SimpleNamespace(name="avatar-512", url="/large"),
        ])
        for participant, count in ((None, 5), ("user-5", 5), ("user-2", 6)):
            with self.subTest(participant=participant), patch.object(
                tournament_routes, "load_media_descriptors", return_value={"avatar-0": avatar},
            ) as load:
                preview = await tournament_routes.registration_preview(
                    db, "cup", expected_generation=13, participant_user_id=participant,
                )
                self.assertEqual([p.user_id for p in preview], [row[0] for row in rows[:count]])
                self.assertEqual(preview[0].model_dump(), {"user_id": "user-0", "avatar_url": "/small"})
                self.assertIsNone(preview[1].avatar_url)
                load.assert_awaited_once_with(db, tuple(row[1] for row in rows[:count]))
                sql = str(db.execute.await_args.args[0].compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
                ))
                self.assertIn("tournament_id = 'cup'", sql)
                self.assertIn("platform.tournaments.id = 'cup'", sql)
                self.assertIn("platform.tournaments.profile_access_generation = 13", sql)
                self.assertIn("status NOT IN ('withdrawn', 'disqualified')", sql)
                self.assertIn("ORDER BY platform.tournament_participants.created_at, platform.tournament_participants.id", sql)
                self.assertIn(f"LIMIT {6 if participant else 5}", sql)
                self.assertLess(sql.index("LIMIT"), sql.index("LEFT OUTER JOIN"))
                self.assertNotIn("contact", sql)

    async def _check_registration_preview_retry(self, before: int, after: int) -> None:
        now = datetime.now(timezone.utc)
        cup = tournament_routes.TournamentResponse(
            id="cup", slug="public-cup", name="Cup", description=None, visibility="public",
            status="registration_open", format_slug="solo", organizer_user_id="owner", created_at=now,
        )

        def base(generation, count):
            tournament = SimpleNamespace(**cup.model_dump())
            tournament.updated_at = now
            tournament.bracket_revision = 0
            tournament.profile_access_generation = generation
            return SimpleNamespace(first=lambda: (tournament, "Owner", None, count, 0))

        db = AsyncMock()
        # A concurrent join/withdrawal invalidates the first statement's
        # generation, even when both reads see the same timestamp.
        results = [base(12, before), SimpleNamespace(all=lambda: []), base(13, after)]
        if after:
            results.append(SimpleNamespace(all=lambda: [(f"user-{i}", None) for i in range(after)]))
        db.execute.side_effect = results
        request = Request({"type": "http", "headers": [], "query_string": b""})
        with (
            patch.object(tournament_routes, "get_optional_authenticated_session", return_value=None) as auth,
            patch.object(tournament_routes, "tournament_media_descriptors", return_value=(None, None)),
            patch.object(tournament_routes, "load_media_descriptors", return_value={}) as media,
            patch.object(tournament_routes, "_set_public_workspace_snapshot_cache") as publish,
            patch.object(tournament_routes, "serialize_tournament", side_effect=[
                cup.model_copy(update={"participant_count": count}) for count in (before, after)
            ]),
        ):
            result = await tournament_routes.get_tournament_workspace(
                cup.slug, request, Response(), participants_limit=0, participants_offset=0,
                workspace_view="detail", include_current_user=False, invite_code=None, auth_session=None, db_session=db,
            )
        auth.assert_awaited_once()
        self.assertEqual(db.execute.await_count, len(results))
        for generation, call in enumerate(db.execute.await_args_list[1::2], start=12):
            sql = str(call.args[0].compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
            self.assertIn(f"platform.tournaments.profile_access_generation = {generation}", sql)
        self.assertEqual(media.await_count, int(after > 0))
        publish.assert_called_once()
        snapshot = publish.call_args.kwargs["response"]
        self.assertEqual(snapshot.tournament.participant_count, after)
        self.assertEqual(len(snapshot.registration_preview), after)
        payload = json.loads(result.body)
        self.assertEqual(payload["participants_total"], after)
        self.assertEqual([p["user_id"] for p in payload["registration_preview"]], [f"user-{i}" for i in range(after)])

    async def _check_selected_team(self) -> None:
        tournament = SimpleNamespace(
            id="cup", status="in_progress", visibility="invite_only", organizer_user_id="owner",
            updated_at=datetime.now(timezone.utc), bracket_revision=2,
        )
        db = AsyncMock()
        db.scalar.return_value = tournament
        db.execute.side_effect = [
            [("5", "Five", "captain", 123, 42, "team-row")],
            [("team-row", "captain", "captain", "Oracle", 2, "player", None, "User", None)],
            [],
        ]

        async def read(team, validator=None):
            headers = [] if not validator else [(b"if-none-match", validator.encode())]
            response = Response()
            payload = await tournament_routes.get_tournament_bracket(
                slug="cup", request=Request({"type": "http", "headers": headers}),
                response=response, auth_session=None, db_session=db,
                teams_view="full", team_id=team, invite_code="ABCDEFGHIJ",
            )
            return payload, response.headers.get("etag")

        with (
            patch.object(tournament_routes, "valid_invite_code_for_tournament", return_value=True) as invite,
            patch.object(tournament_routes, "ensure_current_tournament_version") as version,
            patch.object(tournament_routes, "read_model_read_or_build") as shared,
        ):
            payload, etag = await read("5")
            self.assertEqual((payload.revision, payload.matches, payload.can_manage), (2, [], False))
            self.assertEqual([t.id for t in payload.teams], ["5"])
            self.assertIsNone(payload.teams[0].seed)
            member = payload.teams[0].members[0]
            self.assertEqual((member.handle, member.rank, member.is_captain), ("player", "Oracle", True))
            self.assertTrue({"roles", "heroes"}.isdisjoint(member.model_dump()))
            version.assert_awaited_once_with(db, "cup", tournament_routes.tournament_state_version(tournament))
            for view in ("summary", "full"):
                self.assertNotEqual(etag, tournament_routes._representation_etag(
                    "bracket", "cup", tournament.updated_at, 2, view,
                ))
            unchanged, _ = await read("5", etag)
            self.assertEqual(unchanged.status_code, 304)
            missing, other_etag = await read("6", etag)
            self.assertNotEqual(etag, other_etag)
            self.assertEqual(missing.teams, [])
            invite.return_value = False
            with self.assertRaises(HTTPException) as denied:
                await read("5", etag)
            self.assertEqual(denied.exception.status_code, 401)
            shared.assert_not_awaited()
        self.assertEqual(db.execute.await_count, 3)
        for call, column, value in zip(db.execute.await_args_list, ("team_key", "team_id", "team_key"), ("5", "team-row", "6")):
            statement, params = call.args
            self.assertEqual(params, {"summary_tournament_id": "cup"})
            sql = str(statement)
            self.assertIn(f".{column} =", sql)
            self.assertIn(value, statement.compile().params.values())
            self.assertNotIn("tournament_matches", sql)
            self.assertNotIn("contact", sql)

        # A stale optional-auth admin must not grant gameplay via a bearer.
        stale = SimpleNamespace(user=SimpleNamespace(id="viewer"), role_slugs={"admin"})
        fresh = SimpleNamespace(user=stale.user, role_slugs=set())
        participant = SimpleNamespace(status="confirmed")
        base = ("team-row", "reserve", "substitute", "Oracle", 2, "player", None, "User", None)
        team = [("5", "Five", "captain", 123, 42, "team-row")]
        db.execute.side_effect = [
            team, [(*base, ["Support"], ["Kelvin"])],
            team, [(*base, ["Support"], ["Kelvin"])],
            team, [(*base, ["Carry"], ["Seven"])],
            team, [base],
            team, [base],
        ]

        async def selected(tag=""):
            return await tournament_routes.get_tournament_bracket(
                slug="cup", request=Request({"type": "http", "headers": [(b"if-none-match", tag.encode())]}),
                response=Response(), auth_session=stale, db_session=db,
                teams_view="full", team_id="5", invite_code="ABCDEFGHIJ",
            )

        with (
            patch.object(tournament_routes, "load_tournament_read_session", return_value=fresh),
            patch.object(tournament_routes, "participant_for_user", return_value=participant),
            patch.object(tournament_routes, "valid_invite_code_for_tournament", return_value=True) as invite,
            patch.object(tournament_routes, "ensure_current_tournament_version"),
            patch.object(tournament_routes, "read_model_read_or_build") as shared,
        ):
            result = await selected(etag)
            member = json.loads(result.body)["teams"][0]["members"][0]
            self.assertEqual((member["roles"], member["heroes"], member["is_substitute"]),
                             (["Support"], ["Kelvin"], True))
            sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
            for name in ("profile_snapshot", "source_ready_round_id", "tournament_deadlock_ready_votes",
                         "deadlock_profiles.roles", "deadlock_profiles.pool", "tournament_team_members.team_id ="):
                self.assertIn(name, sql)
            for name in ("contact", "dream_slots", "playtime", "email"):
                self.assertNotIn(name, sql)
            tag = result.headers["etag"]
            self.assertNotEqual(tag, etag)
            self.assertEqual((await selected(tag)).status_code, 304)
            changed = await selected(tag)
            self.assertNotEqual(changed.headers["etag"], tag)
            participant.status = "withdrawn"
            redacted = await selected(changed.headers["etag"])
            self.assertEqual(redacted.status_code, 200)
            self.assertTrue({"roles", "heroes"}.isdisjoint(json.loads(redacted.body)["teams"][0]["members"][0]))
            self.assertNotIn("profile_snapshot", str(db.execute.await_args.args[0]))
            # Direct builder callers can omit the prechecked membership.
            fresh.role_slugs = {"moderator"}
            direct = await tournament_routes.build_tournament_bracket_response(
                db, tournament=tournament, auth_session=fresh, has_valid_invite_code=True, team_key="5",
            )
            self.assertTrue({"roles", "heroes"}.isdisjoint(direct.teams[0].members[0].model_dump()))
            self.assertNotIn("profile_snapshot", str(db.execute.await_args.args[0]))
            invite.return_value = False
            with self.assertRaises(HTTPException) as denied:
                await selected(tag)
            self.assertEqual(denied.exception.status_code, 403)
            shared.assert_not_awaited()

    async def _check_compact_detail(self) -> None:
        db = AsyncMock()
        db.execute.return_value = [("5", "Five", "captain", 123, 42)]
        cup = SimpleNamespace(id="cup", status="in_progress", bracket_revision=2)
        detail = await tournament_routes.build_tournament_workspace_detail_bracket_response(
            db, tournament=cup, can_manage=False, summary=True, use_read_model_cache=False,
        )
        self.assertEqual([(t.id, t.members) for t in detail.teams], [("5", [])])
        self.assertEqual(detail.matches, [])
        db.execute.assert_awaited_once()
        sql = str(db.execute.await_args.args[0])
        for table in ("player_profiles", "tournament_team_members", "tournament_matches"):
            self.assertNotIn(table, sql)

    def _check_summary_encoding(self) -> None:
        for values, expected in (
            ([], "identity"),
            ([""], "identity"),
            (["br, deflate"], "identity"),
            (["gzip;q=0, *"], "identity"),
            (["gzip", "gzip;q=0"], "identity"),
            (["gzip;q=0.5, identity;q=0.8"], "identity"),
            (["gzip;q=invalid"], "identity"),
            (["br, GZip; Q=0.800"], "gzip"),
            (["*"], "gzip"),
            (["identity;q=0", "gzip"], "gzip-only"),
            (["*;q=0, gzip"], "gzip-only"),
            (["identity;q=0, gzip;q=0"], None),
            (["*;q=0"], None),
        ):
            request = Request({
                "type": "http",
                "headers": [(b"accept-encoding", value.encode()) for value in values],
            })
            with self.subTest(values=values):
                if expected is None:
                    with self.assertRaises(HTTPException) as error:
                        bracket_transport.summary_encoding(request)
                    self.assertEqual(error.exception.status_code, 406)
                else:
                    self.assertEqual(bracket_transport.summary_encoding(request), expected)

    def _check_summary_compression(self) -> None:
        cache = bracket_transport._compress_public
        cache.cache_clear()
        self.addCleanup(cache.cache_clear)
        graph = tournament_routes.TournamentBracketResponse(
            tournament_id="cup", tournament_status="in_progress", status="ready", revision=3,
        )

        def encode(*, public=True, encoding="gzip"):
            result = bracket_transport.encoded_bracket_summary(
                graph, encoding=encoding, public=public, headers={},
            )
            self.assertEqual(int(result.headers["content-length"]), len(result.body))
            if "content-encoding" in result.headers:
                self.assertEqual(gzip.decompress(result.body), graph.model_dump_json().encode())
            return result

        self.assertNotIn("content-encoding", encode().headers)
        self.assertEqual(encode(public=False, encoding="gzip-only").headers["content-encoding"], "gzip")
        graph.teams = [
            tournament_routes.TournamentBracketTeamResponse(id=str(i), name=f"Team {i}")
            for i in range(64)
        ]
        self.assertNotIn("content-encoding", encode(encoding="identity").headers)
        self.assertEqual(encode().headers["content-encoding"], "gzip")
        encode()
        graph.revision += 1
        encode()
        encode(public=False)
        graph.can_manage = True
        encode()
        graph.can_manage = False
        graph.teams *= 16
        encode()
        self.assertEqual(cache.cache_info().hits, 1)
        self.assertEqual(cache.cache_info().misses, 2)

    async def _check_manager_summary_projection(self) -> None:
        tournament = SimpleNamespace(
            id="cup", status="in_progress", visibility="invite_only", organizer_user_id="owner",
            updated_at=datetime.now(timezone.utc), bracket_revision=2,
            match_format="bo1", semifinal_format="bo3", final_format="bo5",
        )
        viewer = SimpleNamespace(user=SimpleNamespace(id="owner"), role_slugs=())
        session = AsyncMock()
        session.scalar.return_value = tournament
        matches = [
            ("m1", 1, 1, "1", "2", "Team 1", "Team 2", None, "home", 2, 0,
             None, None, "completed", None, None, False),
            ("m3", 2, 1, "1", None, "Team 1", "Winner R1M2", None, None, None, None,
             "m1", "m2", "scheduled", None, None, False),
        ]
        teams = [(str(i), f"Team {i}", f"captain-{i}", i, i / 6) for i in range(1, 33)]
        session.execute.side_effect = [matches, teams, matches, teams]

        async def read(encoding, validator=None):
            headers = [(b"accept-encoding", encoding.encode())]
            if validator:
                headers.append((b"if-none-match", validator.encode()))
            response = Response()
            result = await tournament_routes.get_tournament_bracket(
                slug="cup", request=Request({"type": "http", "headers": headers}),
                response=response, auth_session=viewer, db_session=session,
                teams_view="summary", invite_code=None,
            )
            return result, response

        with (
            patch.object(tournament_routes, "participant_for_user", return_value=None) as membership,
            patch.object(tournament_routes, "read_model_read_or_build") as shared,
        ):
            identity, headers = await read("identity")
            compressed, _ = await read("gzip, br")
            self.assertEqual(gzip.decompress(compressed.body), identity.model_dump_json().encode())
            self.assertTrue(identity.capabilities.can_report_matches)
            self.assertEqual(identity.teams[0].id, "32")
            self.assertTrue(all(not team.members for team in identity.teams))
            self.assertEqual(identity.matches[0].winner_team_id, "1")
            self.assertEqual(identity.matches[0].match_format, "bo3")
            self.assertEqual(identity.matches[0].score_a, identity.matches[0].home_score)
            self.assertEqual(identity.matches[1].match_format, "bo5")
            self.assertEqual(identity.matches[1].home_source_match_id, "m1")
            self.assertFalse(identity.matches[1].ready)
            etag = compressed.headers["etag"]
            self.assertTrue(etag.startswith("W/"))
            self.assertEqual(headers.headers["etag"], etag)
            for encoding in ("gzip", "gzip;q=0"):
                unchanged, _ = await read(encoding, etag.removeprefix("W/"))
                self.assertEqual(unchanged.status_code, 304)
                self.assertEqual(unchanged.body, b"")
                self.assertNotIn("content-encoding", unchanged.headers)
                for response in (unchanged, compressed, headers):
                    self.assertEqual(response.headers["etag"], etag)
                    self.assertEqual(response.headers["vary"], "Cookie, Accept-Encoding")
                    self.assertEqual(response.headers["cache-control"], "private, no-cache")
            membership.assert_not_awaited()
            viewer.user.id = "outsider"
            for encoding in ("gzip", "*;q=0"):
                with self.assertRaises(HTTPException) as error:
                    await read(encoding, etag)
                self.assertEqual(error.exception.status_code, 403)
            self.assertEqual(membership.await_count, 2)
            shared.assert_not_awaited()
        self.assertEqual(session.execute.await_count, 4)
        for call in session.execute.await_args_list:
            statement, params = call.args
            self.assertEqual(params, {"summary_tournament_id": "cup"})
            sql = str(statement.compile(dialect=postgresql.dialect()))
            self.assertIn("tournament_id = %(summary_tournament_id)s", sql)
            for field in ("report_note", "reported_by_user_id", "source_assignment_run_id", "team_members"):
                self.assertNotIn(field, sql)

    async def test_serialized_model_response_uses_json_payload_and_etag(self) -> None:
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
        with self.subTest("summary encoding preferences"):
            self._check_summary_encoding()
        with self.subTest("compression of identical public viewer bytes"):
            self._check_summary_compression()
        with self.subTest("manager graph and private conditional access"):
            await self._check_manager_summary_projection()
        with self.subTest("scoped team projection checks current invite before 304"):
            await self._check_selected_team()
        with self.subTest("compact detail reads only team columns"):
            await self._check_compact_detail()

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
        self.assertIn("LEFT OUTER JOIN (SELECT platform.users.id", sql)
        self.assertEqual(sql.count("FROM platform.users"), 1)
        self.assertIn("FOR UPDATE) AS", sql)
        self.assertIn("anon_1.tournament_banned_at", sql.split("LEFT OUTER JOIN")[0])
        self.assertTrue(query.get_execution_options()["populate_existing"])
        self.assertNotIn("deadlock_profiles", sql)
        self.assertNotIn("tournament_invites", sql)
        session.execute.assert_awaited_once()
        self.assertEqual(session.execute.await_args.args[1], {"join_slug": "scope", "participation_user_id": "viewer"})
        ranked_invite = str(tournament_routes._JOIN_INVITE_WITH_RANK.compile(dialect=postgresql.dialect()))
        self.assertIn("tournament_invites.revoked_at", ranked_invite)
        self.assertIn("tournament_invites.expires_at", ranked_invite)
        self.assertIn("deadlock_profiles.rank", ranked_invite)
        self.assertNotIn("use_count", ranked_invite)
        self.assertNotIn("deadlock_profiles", str(tournament_routes._JOIN_INVITE))
        for preflight, expected in (
            (None, 404),
            (SimpleNamespace(locked_user=None), 403),
            (SimpleNamespace(locked_user=SimpleNamespace(tournament_banned_at=datetime.now(timezone.utc))), 403),
        ):
            with (
                patch.object(tournament_routes, "participant_join_preflight", return_value=preflight),
                self.assertRaises(HTTPException) as error,
            ):
                await tournament_routes.join_tournament(
                    slug="scope", payload=None, request=None,
                    auth_session=SimpleNamespace(user=SimpleNamespace(id="viewer")),
                    db_session=session,
                )
            self.assertEqual(error.exception.status_code, expected)
        session.execute.assert_awaited_once()

        await capacity.claim_participant_slot(
            session, tournament_id="scope", max_participants=500, participant_id="viewer",
        )
        session.scalar.assert_awaited_once()
        claim = session.scalar.await_args.args[0]
        sql = " ".join(str(claim.compile(dialect=postgresql.dialect())).split())
        self.assertIn("UPDATE platform.tournament_participant_slots", sql)
        self.assertIn("slot_number ASC LIMIT", sql)
        self.assertIn("FOR UPDATE SKIP LOCKED", sql)
        self.assertIn("RETURNING", sql)
        with self.subTest("join writes bind only the current participant and slot"):
            await self._check_participant_statements()
        with self.subTest("first-lock checks and activation share one roster"):
            self._check_assignment_activation_sql()

        for rounds, expected in (
            ((1,), 1), ((2, 1), 2), ((2, 2), 3), ((2, 2, 1), 3),
            ((2, 2, 2), None), ((3, 2, 2), 3),
        ):
            session.execute.return_value = SimpleNamespace(all=lambda slots=rounds: [("match", n) for n in slots])
            match = await tournament_routes.match_and_rounds_or_404(
                session, tournament_id="scope", match_id="match",
            )
            self.assertEqual(match, ("match", max(rounds), expected))
            ordered = [SimpleNamespace(round_number=n) for n in sorted(rounds)]
            self.assertEqual(tournament_routes.final_round_number(ordered), expected)
        query = session.execute.await_args.args[0]
        sql = " ".join(str(query.compile(dialect=postgresql.dialect())).split())
        self.assertIn("round_number DESC LIMIT", sql)
        self.assertIn(3, query.compile().params.values())
        self.assertNotIn("count(", sql)

    def _check_assignment_activation_sql(self) -> None:
        previous = None
        for key, size in (("first", 14), ("second", 448)):
            run = SimpleNamespace(id=f"run-{key}", tournament_id=f"cup-{key}")
            now = datetime.now(timezone.utc)
            statement = player_commitments._assignment_activation(run, activated_at=now, member_count=size)
            compiled = statement.compile(dialect=postgresql.dialect())
            sql = " ".join(str(compiled).split())
            self.assertEqual(statement.get_execution_options()["assignment_lock_stage"], "activate")
            self.assertEqual(sql.count("FROM platform.tournament_team_members"), 1)
            self.assertIn("roster AS MATERIALIZED", sql)
            self.assertIn("checks AS MATERIALIZED", sql)
            self.assertIn("count(distinct(", sql)
            self.assertIn("INTERSECT SELECT", sql)
            self.assertIn("released_at IS NULL", sql)
            self.assertIn("commitment_period &&", sql)
            self.assertIn("INSERT INTO platform.player_tournament_commitments", sql)
            self.assertIn("checks.roster_size =", sql)
            self.assertIn("NOT checks.has_overlap", sql)
            self.assertIn("RETURNING 1", sql)
            self.assertNotIn("ON CONFLICT", sql)
            self.assertNotIn("player_tournament_commitments.tournament_id !=", sql)
            self.assertCountEqual(compiled.params.values(), [run.tournament_id, run.id, now, size])
            if previous is not None:
                self.assertEqual(sql, previous)
            previous = sql

    async def _check_participant_statements(self) -> None:
        session = AsyncMock()
        previous = None
        for key, limit in (("first", 1), ("second", 1024)):
            user = SimpleNamespace(id=f"user-{key}", tournament_banned_at=None)
            tournament = SimpleNamespace(id=f"cup-{key}", max_participants=limit)
            participant = SimpleNamespace(id=f"member-{key}")
            session.scalar.return_value = user
            session.execute.return_value = SimpleNamespace(one_or_none=lambda: (participant, "slot"))
            with patch.object(capacity, "new_uuid", return_value=participant.id):
                result = await tournament_routes.create_participant(
                    session, tournament=tournament, user=user, entry_type="solo", team_name=None,
                )
            self.assertIs(result, participant)
            session.scalar.assert_awaited_once()
            session.execute.assert_awaited_once()
            lock, insert = session.scalar.await_args.args, session.execute.await_args.args
            self.assertEqual(lock[1], {"participation_user_id": user.id})
            self.assertIn("FOR UPDATE", str(lock[0].compile(dialect=postgresql.dialect())))
            self.assertTrue(lock[0].get_execution_options()["populate_existing"])
            self.assertIsInstance(insert[1]["slot_updated_at"], datetime)
            self.assertEqual(insert[1], {
                "id": participant.id, "tournament_id": tournament.id, "user_id": user.id,
                "entry_type": "solo", "team_name": None, "status": "registered",
                "slot_updated_at": ANY,
            })
            sql = " ".join(str(insert[0].compile(dialect=postgresql.dialect())).split())
            self.assertIn("ON CONFLICT ON CONSTRAINT uq_tournament_participants_tournament_user DO NOTHING", sql)
            self.assertEqual(
                sql.split("RETURNING ")[1].split(" )", 1)[0].split(", "),
                list(tournament_routes.TournamentParticipant.__table__.c.keys()),
            )
            choice, claim = sql.split("claimed AS (", 1)
            self.assertIn(
                "slot_choice AS MATERIALIZED ( SELECT inserted.id AS participant_id, "
                "candidate.id AS slot_id FROM inserted CROSS JOIN LATERAL",
                choice,
            )
            self.assertIn("tournament_id = inserted.tournament_id AND participant_id IS NULL", choice)
            self.assertIn("ORDER BY slot_number ASC LIMIT 1 FOR UPDATE SKIP LOCKED", choice)
            self.assertIn("UPDATE platform.tournament_participant_slots AS slot", claim)
            self.assertIn("SET participant_id = slot_choice.participant_id, claimed_at = NULL", claim)
            self.assertIn("FROM slot_choice WHERE slot.id = slot_choice.slot_id RETURNING", claim)
            self.assertNotIn("LATERAL", claim)
            self.assertIn("FROM inserted LEFT JOIN claimed", sql)
            current = (lock[0], insert[0])
            if previous is not None:
                for before, after in zip(previous, current, strict=True):
                    self.assertIs(before, after)
            previous = current
            session.scalar.reset_mock()
            session.execute.reset_mock()

        for row, error in ((None, "already registered"), ((participant, None), "participant limit")):
            session.execute.return_value = SimpleNamespace(one_or_none=Mock(return_value=row))
            with self.assertRaisesRegex(tournament_routes.TournamentWorkflowError, error):
                await tournament_routes.create_participant(
                    session, tournament=tournament, user=user, entry_type="solo", team_name=None,
                )
            session.scalar.assert_awaited_once()
            session.execute.assert_awaited_once()
            session.reset_mock()

        # Sparse tournaments can reuse free rows or allocate the next slot.
        for limit in (None, 1025):
            tournament.max_participants = limit
            session.scalar.side_effect = [user, participant, object()]
            result = await tournament_routes.create_participant(
                session, tournament=tournament, user=user, entry_type="solo", team_name=None,
            )
            self.assertIs(result, participant)
            self.assertEqual(session.scalar.await_count, 2 if limit is None else 3)
            session.execute.assert_not_awaited()
            if limit:
                claim = session.scalar.await_args.args[1]
                self.assertEqual(claim["slot_participant_id"], participant.id)
                self.assertEqual(claim["slot_tournament_id"], tournament.id)
            session.reset_mock()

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
            tournament_routes._workspace_etag_from_values(**common, active_commitment_id="busy"),
            tournament_routes._workspace_etag_from_values(**common, active_commitment_id=None),
        )
        team_etags = {
            tournament_routes._workspace_etag_from_values(
                **common, current_user_team_id=team, current_user_is_substitute=reserve,
            )
            for team, reserve in ((None, False), ("1", False), ("1", True), ("2", False))
        }
        self.assertEqual(len(team_etags), 4)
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
        # A unique participant join also scopes the viewer's roster lookup.
        self.assertEqual(sql.upper().count("(SELECT"), 6)
        self.assertIn("LEFT OUTER JOIN platform.tournament_participants", sql)
        self.assertIn("workspace_team_id", sql)
        self.assertIn("workspace_is_substitute", sql)
        self.assertIn("active_commitment_id", sql)
        self.assertIn("commitment_period && platform.tournaments.commitment_period", sql)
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
        self.assertIn("workspace_tournament_ends_on", sql)
        self.assertIn("commitment_period && platform.tournaments.commitment_period", sql)
        self.assertIn("workspace_participant_status", sql)
        self.assertIn("workspace_ready_round_id", sql)
        self.assertIn("json_array_length(", sql)
        self.assertIn("json_typeof(", sql)
        self.assertNotIn("eligible_user_ids AS workspace_ready_round_", sql)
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
        for projection in (sql, board_sql):
            self.assertIn("tournament_team_members.user_id = platform.tournament_participants.user_id", projection)
            self.assertIn("tournament_team_members.tournament_id = platform.tournament_participants.tournament_id", projection)
            self.assertIn("tournament_teams.team_key AS workspace_team_id", projection)
            self.assertIn("workspace_is_substitute", projection)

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
        participant = SimpleNamespace(status="registered", team_id="7", is_substitute=True)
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
            ) as serialized,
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
        workspace = serialized.call_args.args[0]
        self.assertEqual(workspace.tournament.current_user_team_id, "7")
        self.assertTrue(workspace.tournament.current_user_is_substitute)
        self.assertNotIn("current_user_team_id", workspace.bracket.model_dump())
        base_lookup.assert_awaited_once()
        self.assertEqual(
            base_lookup.await_args.kwargs,
            {"slug": "night-cup", "user_id": "user-1", "include_ready_check": False},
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
            for view in ("detail", "bracket", "bracket_summary", "bracket_board"):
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
                        include_ready_check=view in {"detail", "bracket"},
                    )

        await self._check_workspace_invite_retry(tournament, request, auth_session)

    async def _check_workspace_invite_retry(self, tournament, request, auth_session):
        tournament.bracket_revision = 3
        tournament.profile_access_generation = 12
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
            patch.object(tournament_routes, "registration_preview", return_value=[]),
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
                             return_value=(SimpleNamespace(status="confirmed", team_id="5", is_substitute=False), None)),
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
            viewer = json.loads(result.body)["tournament"]
            self.assertEqual(viewer["current_user_team_id"], "5")
            self.assertFalse(viewer["current_user_is_substitute"])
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
            eligible_participant_count=500,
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
            participant_record=SimpleNamespace(status="registered", team_id=None, is_substitute=False),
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
        self.assertEqual(workspace_response.ready_check.active_round.eligible_participant_count, 500)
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
                            "workspace_team_id": "5",
                            "workspace_is_substitute": True,
                            "active_commitment_id": "busy",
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
            active_commitment_id="busy",
            current_user_team_id="5",
            current_user_is_substitute=True,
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
        for before, after in ((1, 2), (6, 5), (1, 0)):
            with self.subTest("preview retries across participant changes", before=before, after=after):
                await self._check_registration_preview_retry(before, after)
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
        with self.subTest("registration preview batches ordered avatars and one local replacement"):
            await self._check_registration_preview()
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
        self.assertIsNone(payload["tournament"]["current_user_team_id"])
        self.assertFalse(payload["tournament"]["current_user_is_substitute"])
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
