"""Pure origin contract tests. No network, service, database or production path I/O."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as Row
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from sqlalchemy.dialects.postgresql import dialect

from python_packages.platform_infra import retained_tournament_lifecycle as scope
from tools import platform_abort_retained_load as abort
from tools import platform_external_load_observer as observer
from tools import platform_prepare_external_vote_fixture as fixture


def fixture_report(count: int = 500) -> dict:
    return {
        "marker": "preprod261222000001abcd",
        "report_path": str(scope.ROOT / "gha-25/external-vote/external-vote.json"),
        "mode": "write-burst", "tournament_visibility": "invite_only",
        "origin_class": "production_origin",
        "user_ids": [str(UUID(int=i + 1)) for i in range(count)],
        "tournament_ids": [],
        "lifecycle": {
            "fixture_kind": scope.KIND, "external_run_id": "25", "external_run_attempt": "2",
            "source_git_sha": "a" * 40, "app_target_sha": "a" * 40,
            "source_binding_sha256": None, "input_handoff_sha256": "b" * 64,
        },
    }


def tournament(report: dict, index: int) -> Row:
    name = scope.cohort_name(report["marker"], index)
    return Row(
        name=name, slug=name.lower(), id=str(UUID(int=20_000 + index)),
        description=scope.description(report["marker"], index),
        organizer_user_id=report["user_ids"][500 * index], format_slug="solo",
        max_participants=500, teams_count=64, visibility="invite_only",
        admin_test_fixture=False, match_format="bo3", final_format="bo5",
        status="registration_open", bracket_revision=0,
    )


class LifecycleScopeTests(unittest.TestCase):
    def test_exact_identity_and_partial_marker_recovery(self) -> None:
        report = fixture_report(10_000)
        item = tournament(report, 12)
        self.assertEqual(scope.owned_tournaments(report, [item]), {item.id: 12})
        for field, value in (
            ("organizer_user_id", report["user_ids"][0]), ("visibility", "public"),
            ("description", scope.description(report["marker"], 11)),
            ("teams_count", 32), ("admin_test_fixture", True),
        ):
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                scope.owned_tournaments(report, [Row(**(vars(item) | {field: value}))])
        with self.assertRaises(RuntimeError):
            scope.owned_tournaments(report, [item, item])
        for change in ({"external_run_id": "26"}, {"external_run_attempt": 2},
                       {"app_target_sha": "f" * 40}, {"fixture_schedule": "override"}):
            with self.assertRaises(RuntimeError):
                scope.inventory({**report, "lifecycle": report["lifecycle"] | change})

    def test_create_timeout_drains_twenty_without_replay(self) -> None:
        report = fixture_report(10_000)
        first = fixture_report()
        db = AsyncMock()
        db.__aenter__.return_value = db
        db.scalar.side_effect = [1, None]
        db.scalars.return_value = Row(all=lambda: [
            Row(id=1, slug="authenticated_user"), Row(id=2, slug="player"),
        ])
        inserted = []
        db.add = Mock(side_effect=inserted.append)
        db.add_all = Mock(side_effect=inserted.extend)
        db.commit.side_effect = TimeoutError
        qa = Row(marker=first["marker"], report_path=Path(first["report_path"]),
                 session_tokens_by_user_id={})
        with (
            patch.object(fixture.sys, "stdin", Row(buffer=io.BytesIO(b"control@example.invalid\n"))),
            patch.object(fixture, "session_factory", return_value=lambda: db),
            patch.object(fixture, "get_settings", return_value=Row(platform_session_ttl_days=1)),
            self.assertRaises(TimeoutError),
        ):
            asyncio.run(fixture._seed_sessions(qa, first))
        db.commit.assert_awaited_once()
        run = inserted[0]
        seeded = [u for u in inserted if isinstance(u, fixture.m.User)]
        self.assertEqual(len(seeded), 500)
        self.assertTrue(all(not u.public_tournament_credits and not u.private_tournament_credits for u in seeded))
        self.assertEqual(run.report["user_ids"], [u.id for u in seeded])
        self.assertNotIn("session_token", json.dumps(run.report))
        self.assertFalse(any(isinstance(u, fixture.m.PasswordCredential) for u in inserted))
        self.assertEqual(sum(isinstance(u, fixture.m.UserSession) for u in inserted), 500)
        api = AsyncMock()
        calls = []

        async def request(client, user, method, path, *, expected, json_payload):
            calls.append((user["id"], method, path))
            if method == "POST":
                self.assertEqual(json_payload["visibility"], "invite_only")
                self.assertRegex(json_payload["invite_code"], "^[A-Z0-9]{24}$")
                if user["id"] == report["user_ids"][0]:
                    raise TimeoutError
                return {"id": user["id"], "slug": json_payload["name"].lower()}
            self.assertEqual((method, json_payload), ("PATCH", {"status": "registration_open"}))

        qa = Row(marker=report["marker"], new_client=AsyncMock(return_value=api), request_as=request)
        with self.assertRaises(RuntimeError):
            asyncio.run(fixture._open_cohorts(qa, [{"id": uid} for uid in report["user_ids"]]))
        self.assertEqual([uid for uid, method, _ in calls if method == "POST"], report["user_ids"][::500])
        self.assertEqual(len(calls), 39)
        api.aclose.assert_awaited_once()

    def test_worker_fence_retains_foreign_token_and_releases_only_owned_keys(self) -> None:
        async def run():
            client = AsyncMock()
            client.set.side_effect = [True, False]
            client.eval.return_value = 1
            with self.assertRaises(RuntimeError):
                async with scope.worker_fence(client, {"b", "a"}):
                    self.fail("active worker admitted")
            _, size, key, token = client.eval.await_args.args
            self.assertEqual((size, key), (1, "platform:deadlock-auto-assignment:run-lock:a"))
            self.assertEqual(token, client.set.await_args_list[0].args[1])
            self.assertEqual(client.set.await_args.kwargs, {"nx": True, "ex": 900})
            client.set.side_effect = [True]
            client.eval.return_value = 0
            with self.assertRaises(RuntimeError):
                async with scope.worker_fence(client, {"a"}):
                    pass
        asyncio.run(run())

    def test_persisted_bracket_checks_the_winner_at_every_edge(self) -> None:
        keys = [str(i) for i in range(64)]
        previous = [(None, key) for key in keys]
        matches = []
        for number in range(1, 7):
            current = []
            for (home, first), (away, second) in zip(previous[::2], previous[1::2]):
                row = Row(id=len(matches), round_number=number, home_team_id=first,
                          away_team_id=second, winner_side="home", winner_team_id=first,
                          home_source_match_id=home, away_source_match_id=away, status="completed")
                matches.append(row)
                current.append((row.id, first))
            previous = current
        scope.validate_bracket(matches, set(keys))
        users = list(range(500))
        teams = [Row(id=i, team_key=key, captain_user_id=i * 7, source_assignment_run_id=3)
                 for i, key in enumerate(keys)]
        graph = {
            "ready": [Row(id=1, status="closed", eligible_user_ids=users)],
            "captains": [Row(id=2, source_ready_round_id=1, status="finalized", teams_count=64)],
            "runs": [Row(id=3, source_ready_round_id=1, source_captain_round_id=2,
                         status="locked", published_at=1, locked_at=2)],
            "joins": [Row(user_id=i) for i in users],
            "votes": [Row(user_id=i, choice="yes") for i in users],
            "teams": teams,
            "members": [Row(user_id=i, team_id=i // 7, roster_role="starter" if i % 7 else "captain")
                        for i in range(448)],
            "commitments": [Row(user_id=i, team_id=keys[i // 7], assignment_run_id=3, released_at=3)
                            for i in range(448)],
            "matches": matches,
        }
        scope.validate_terminal(graph, set(users))
        graph["commitments"][0].released_at = None
        with self.assertRaises(RuntimeError):
            scope.validate_terminal(graph, set(users))
        matches[-1].home_source_match_id = 0
        with self.assertRaises(RuntimeError):
            scope.validate_bracket(matches, set(keys))

    def test_handoff_zero_joins_and_reverse_foreign_references(self) -> None:
        report = fixture_report(10_000)
        tournaments = [tournament(report, i) for i in range(20)]
        report["tournament_ids"] = [t.id for t in tournaments]
        users = [Row(id=uid, email=f"{report['marker']}-p{i:05d}@example.com",
                     status="active", private_tournament_credits=0, public_tournament_credits=0)
                 for i, uid in enumerate(report["user_ids"])]
        sessions = [Row(user_id=u.id, user_agent=scope.KIND, token_digest=u.id, invalidated_at=None,
                        expires_at=datetime.now(UTC) + timedelta(days=1)) for u in users]
        roles = [(u.id, role) for u in users for role in ("authenticated_user", "player")]
        invites = [Row(tournament_id=t.id, created_by_user_id=t.organizer_user_id, code=t.id,
                       max_uses=500, revoked_at=None, expires_at=None, use_count=0,
                       last_claimed_by_user_id=None) for t in tournaments]

        async def inspect(participants, stage, blocked=None):
            rows = iter([tournaments, users, sessions, participants, invites, [], [], [], [], [], [], []])
            references = iter([roles, [], []])
            locked = set()

            async def select_rows(statement):
                sql = str(statement.compile(dialect=dialect()))
                if "FOR UPDATE" in sql:
                    locked.add(statement.column_descriptions[0]["entity"].__tablename__)
                class Result(list):
                    def all(self):
                        return self
                return Result(next(rows))

            async def execute(statement):
                statement.compile(dialect=dialect())
                return next(references)

            async def scalar(statement):
                sql = " ".join(str(statement.compile(dialect=dialect())).split()).replace("platform.", "")
                if blocked == "auth" and "FROM steam_auth_flows " in sql:
                    self.assertIn("sessions", locked)
                    self.assertIn("steam_auth_flows.user_id = ANY", sql)
                    self.assertIn(" OR steam_auth_flows.session_id IN (SELECT sessions.id", sql)
                    self.assertIn("WHERE sessions.user_id = ANY", sql)
                    return "cross-user-or-session"
                if blocked in ("team", "slot"):
                    child, parent, edge = (
                        ("tournament_teams", "tournament_deadlock_assignment_runs", "source_assignment_run_id")
                        if blocked == "team" else
                        ("tournament_participant_slots", "tournament_participants", "participant_id")
                    )
                    if f"FROM {child} JOIN {parent} " in sql:
                        self.assertIn(parent, locked)
                        self.assertIn(f"ON {parent}.id = {child}.{edge}", sql)
                        self.assertIn(f"({child}.tournament_id IN ", sql)
                        self.assertIn(f" OR {parent}.tournament_id IN ", sql)
                        self.assertIn(f"AND {child}.tournament_id != {parent}.tournament_id", sql)
                        self.assertNotIn("captain_user_id", sql)
                        return "foreign-reference"
                return None

            db = Row(scalars=select_rows, execute=execute, scalar=scalar)
            return await scope.inspect_scope(
                db, report, stage=stage, session_digests={u.id: u.id for u in users},
                codes={t.id: t.id for t in tournaments},
            )
        self.assertEqual(len(asyncio.run(inspect([], "handoff"))[0]), 20)
        self.assertEqual(len(asyncio.run(inspect([], "cleanup"))[0]), 20)
        for blocked in ("auth", "team", "slot"):
            with self.subTest(blocked=blocked), self.assertRaises(RuntimeError):
                asyncio.run(inspect([], "cleanup", blocked))
        for stage, tid, uid in (
            ("handoff", tournaments[0].id, users[0].id),
            ("cleanup", tournaments[0].id, users[500].id),
            ("cleanup", tournaments[0].id, "foreign"),
            ("cleanup", "foreign", users[0].id),
        ):
            participant = Row(tournament_id=tid, user_id=uid, moderated_by_user_id=None)
            with self.subTest(stage=stage, tid=tid, uid=uid), self.assertRaises(RuntimeError):
                asyncio.run(inspect([participant], stage))

    def test_progress_requires_a_bound_attempt_and_exact_profile(self) -> None:
        kwargs = dict(source_sha="a" * 40, run_id="25", run_attempt="2", profile_id=abort.LIFECYCLE_PROFILE)
        observer._validate_progress_context(**kwargs)
        for change in ({"profile_id": "lifecycle"}, {"run_attempt": "1234567890"}):
            with self.assertRaises(ValueError):
                observer._validate_progress_context(**(kwargs | change))

    def test_private_finalize_requires_exact_holder_attempt_and_one_signal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run = root / "gha-25"
            private = run / "external-vote"
            private.mkdir(parents=True)
            run.chmod(0o700)
            manifest = private / "manifest.json"
            manifest.write_bytes(b"synthetic")
            release = root / "release"
            release.write_text(json.dumps({"source_git_commit": "a" * 40}))
            binding = {"fixture_kind": scope.KIND, "input_handoff_sha256": "b" * 64,
                       "fixture_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
            stat_result = run.stat()
            metadata = Row(st_uid=0, st_gid=0, st_mode=stat_result.st_mode,
                           st_dev=stat_result.st_dev, st_ino=stat_result.st_ino)
            with (
                patch.object(abort, "ACTIVE_TOOLS_ROOT", abort.SCRIPT_FILE.parent),
                patch.object(abort, "RUN_ROOT_BASE", root),
                patch.object(abort, "RELEASE_PATH", release),
                patch.object(abort.os, "geteuid", return_value=0),
                patch.object(abort.os, "fstat", return_value=metadata),
                patch.object(abort, "_diagnostic_abort_binding", return_value=binding),
                patch.object(abort, "_lifecycle_lock_owner", return_value=(1, 2, 3, 4)) as lock,
            ):
                args = ["a" * 40, "25", "2", "b" * 64]
                self.assertEqual(abort._finalize_lifecycle(args[:-1] + ["f" * 64]), 2)
                lock.side_effect = [(1, 2, 3, 4), (1, 2, 3, 5)]
                self.assertEqual(abort._finalize_lifecycle(args), 2)
                self.assertFalse((run / "lifecycle-stop-2").exists())
                lock.side_effect = None
                self.assertEqual(abort._finalize_lifecycle(args), 0)
                with self.assertRaises(FileExistsError):
                    abort._finalize_lifecycle(args)
                self.assertTrue((run / "lifecycle-stop-2").is_file())
                self.assertFalse((run / "complete").exists())
