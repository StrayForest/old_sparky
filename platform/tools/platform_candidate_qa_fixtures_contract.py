"""Fast fail-closed input contracts for the isolated candidate QA fixture."""

from __future__ import annotations

import ast
from contextlib import chdir
from datetime import UTC, datetime
from email.message import Message
import io
import os
import json
import shutil
import tempfile
import unittest
import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from urllib.response import addinfourl

from pydantic import EmailStr, TypeAdapter, ValidationError

from tools import platform_candidate_qa_fixtures as fixtures


class CandidateQaFixtureInputContractTests(unittest.TestCase):
    def test_database_requires_candidate_database_role_and_loopback(self) -> None:
        cases = (
            "postgresql+asyncpg://platform_candidate:x@prod.example/platformdb_candidate",
            "postgresql+asyncpg://platform_candidate:x@127.0.0.1/platformdb",
            "postgresql+asyncpg://other_role:x@127.0.0.1/platformdb_candidate",
            "postgresql+asyncpg://platform_candidate:x@127.0.0.1/platformdb_candidate?ssl=true",
        )
        for value in cases:
            with self.subTest(database_url=value), patch.dict(os.environ, {"PLATFORM_DATABASE_URL": value}):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._candidate_database_url()

    def test_redis_requires_candidate_db_15_on_loopback_without_credentials(self) -> None:
        cases = (
            "redis://redis.example:6379/15",
            "redis://127.0.0.1/15",
            "redis://127.0.0.1:6379/0",
            "redis://127.0.0.1:6381/15",
            "redis://127.0.0.1:not-a-port/15",
            "redis://user:secret@127.0.0.1:6379/15",
            "rediss://127.0.0.1:6379/15",
        )
        for index, value in enumerate(cases):
            with self.subTest(case=index), patch.dict(os.environ, {"PLATFORM_REDIS_URL": value}):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._candidate_redis_url()

        for port in (6379, 6380):
            value = f"redis://127.0.0.1:{port}/15"
            with self.subTest(port=port), patch.dict(os.environ, {"PLATFORM_REDIS_URL": value}):
                self.assertEqual(fixtures._candidate_redis_url(), value)

    def test_fixture_owner_ids_are_deterministic_unique_and_role_scoped(self) -> None:
        first = [fixtures._marker_id("123456789-1", role) for role in fixtures.ROLES]
        second = [fixtures._marker_id("123456789-1", role) for role in fixtures.ROLES]
        other_run = [fixtures._marker_id("123456790-1", role) for role in fixtures.ROLES]
        email_validator = TypeAdapter(EmailStr)
        candidate_emails = [
            f"candidate-123456789-1-{role}@{fixtures.CANDIDATE_EMAIL_DOMAIN}"
            for role in fixtures.ROLES
        ]
        self.assertEqual(len(first), 14)
        self.assertEqual(first, second)
        self.assertEqual(fixtures._candidate_user_ids("123456789-1"), first)
        self.assertEqual(len(set(first)), 14)
        self.assertTrue(set(first).isdisjoint(other_run))
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_user_ids("invalid marker")
        self.assertEqual(len(set(candidate_emails)), len(fixtures.ROLES))
        for email in candidate_emails:
            self.assertEqual(email_validator.validate_python(email), email)

    def test_project_session_file_has_unique_scoped_tokens_and_exact_schema(self) -> None:
        marker = "123456789-1"
        other_marker = "123456790-1"
        self.assertEqual(fixtures.CANDIDATE_QA_PROJECTS, (
            "desktop-chromium",
            "pixel-5-chromium",
            "iphone-13-webkit",
        ))
        self.assertEqual(fixtures.CANDIDATE_SESSION_COUNT, 42)
        tokens_by_project = {
            project: {
                role: hashlib.sha256(f"{project}:{role}".encode("utf-8")).hexdigest()
                for role in fixtures.ROLES
            }
            for project in fixtures.CANDIDATE_QA_PROJECTS
        }
        created_at = "2026-01-02T03:04:05Z"
        expires_at = "2026-01-02T03:49:05Z"
        payload = fixtures._candidate_session_file_payload(
            marker,
            "a" * 40,
            created_at,
            expires_at,
            tokens_by_project,
        )
        self.assertEqual(set(payload), {
            "schema_version", "marker", "source_sha", "cookie_name", "created_at", "expires_at", "sessions_by_project",
        })
        self.assertEqual(payload["schema_version"], 2)
        self.assertEqual(payload["marker"], marker)
        self.assertEqual(payload["source_sha"], "a" * 40)
        self.assertEqual(payload["cookie_name"], fixtures.SESSION_COOKIE_NAME)
        self.assertEqual(payload["created_at"], created_at)
        self.assertEqual(payload["expires_at"], expires_at)
        with tempfile.TemporaryDirectory() as temporary:
            session_path = Path(temporary) / "session.json"
            fixtures._write_private_json(session_path, payload)
            session_info = session_path.stat()
            self.assertEqual(session_info.st_uid, os.geteuid())
            self.assertEqual(session_info.st_mode & 0o777, 0o600)
            self.assertEqual(fixtures._read_private_json(session_path), payload)
            session_digest = hashlib.sha256(session_path.read_bytes()).hexdigest()
            self.assertTrue(fixtures._session_file_matches_receipt(
                {"session_file_sha256": session_digest},
                session_path,
                marker,
                "a" * 40,
                True,
            ))
            self.assertFalse(fixtures._session_file_matches_receipt(
                {"session_file_sha256": session_digest},
                session_path,
                other_marker,
                "a" * 40,
                True,
            ))

        sessions_by_project = payload["sessions_by_project"]
        self.assertEqual(set(sessions_by_project), set(fixtures.CANDIDATE_QA_PROJECTS))
        all_tokens: list[str] = []
        for project in fixtures.CANDIDATE_QA_PROJECTS:
            with self.subTest(project=project):
                role_sessions = sessions_by_project[project]
                self.assertEqual(set(role_sessions), {"organizer", "player", "roster"})
                self.assertEqual(role_sessions["organizer"], tokens_by_project[project]["organizer"])
                self.assertEqual(role_sessions["player"], tokens_by_project[project]["player"])
                self.assertEqual(
                    role_sessions["roster"],
                    [tokens_by_project[project][f"roster-{index:02d}"] for index in range(1, 13)],
                )
                project_tokens = [role_sessions["organizer"], role_sessions["player"], *role_sessions["roster"]]
                self.assertEqual(len(project_tokens), 14)
                self.assertTrue(all(fixtures.SESSION_TOKEN_RE.fullmatch(token) for token in project_tokens))
                all_tokens.extend(project_tokens)
        self.assertEqual(len(all_tokens), fixtures.CANDIDATE_SESSION_COUNT)
        self.assertEqual(len(set(all_tokens)), fixtures.CANDIDATE_SESSION_COUNT)

        session_ids = [
            fixtures._candidate_session_id(marker, project, role)
            for project in fixtures.CANDIDATE_QA_PROJECTS
            for role in fixtures.ROLES
        ]
        other_run_session_ids = [
            fixtures._candidate_session_id(other_marker, project, role)
            for project in fixtures.CANDIDATE_QA_PROJECTS
            for role in fixtures.ROLES
        ]
        self.assertEqual(len(session_ids), fixtures.CANDIDATE_SESSION_COUNT)
        self.assertEqual(len(set(session_ids)), fixtures.CANDIDATE_SESSION_COUNT)
        self.assertEqual(session_ids, [
            fixtures._candidate_session_id(marker, project, role)
            for project in fixtures.CANDIDATE_QA_PROJECTS
            for role in fixtures.ROLES
        ])
        self.assertTrue(set(session_ids).isdisjoint(other_run_session_ids))
        self.assertNotEqual(
            fixtures._candidate_session_id(marker, "desktop-chromium", "organizer"),
            fixtures._candidate_session_id(marker, "pixel-5-chromium", "organizer"),
        )

        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_session_file_payload(marker, "a" * 40, created_at, expires_at, {
                project: tokens_by_project[project]
                for project in fixtures.CANDIDATE_QA_PROJECTS[:-1]
            })
        extra_project_tokens = dict(tokens_by_project)
        extra_project_tokens["unexpected-project"] = dict(tokens_by_project["desktop-chromium"])
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_sessions_by_project(extra_project_tokens)
        shared_tokens = {
            project: dict(tokens_by_project["desktop-chromium"])
            for project in fixtures.CANDIDATE_QA_PROJECTS
        }
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_sessions_by_project(shared_tokens)
        duplicate_tokens = {project: dict(values) for project, values in tokens_by_project.items()}
        duplicate_tokens["pixel-5-chromium"]["organizer"] = duplicate_tokens["desktop-chromium"]["organizer"]
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_sessions_by_project(duplicate_tokens)
        malformed_tokens = {project: dict(values) for project, values in tokens_by_project.items()}
        malformed_tokens["iphone-13-webkit"]["player"] = "short"
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_sessions_by_project(malformed_tokens)
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_session_id(marker, "unexpected-project", "organizer")

    def test_identity_digest_uses_canonical_object_order(self) -> None:
        self.assertEqual(
            fixtures._identity_digest({"database": "platformdb_candidate", "schema": "platform"}),
            fixtures._identity_digest({"schema": "platform", "database": "platformdb_candidate"}),
        )

    def test_user_seed_and_audit_cleanup_use_columns_shared_with_baseline(self) -> None:
        from sqlalchemy import insert
        from sqlalchemy.dialects import postgresql

        from python_packages.platform_infra.models import User

        values = fixtures._candidate_user_insert_values(
            user_id="candidate-user",
            email="candidate@example.com",
            display_name="Candidate",
            email_verified_at=fixtures.datetime(2026, 1, 1, tzinfo=fixtures.UTC),
        )
        shared_user_columns = {
            "id",
            "email",
            "display_name",
            "status",
            "email_verified_at",
            "public_tournament_credits",
            "private_tournament_credits",
        }
        self.assertEqual(set(values), shared_user_columns)
        statement = insert(User.__table__).values(values)
        sql = str(statement.compile(dialect=postgresql.dialect()))
        for column in shared_user_columns:
            self.assertIn(column, sql)
        for post_baseline_column in (
            "tournament_ban_reason",
            "tournament_banned_at",
            "tournament_banned_by_user_id",
        ):
            self.assertNotIn(post_baseline_column, sql)

        fixture_tree = ast.parse(Path(fixtures.__file__).read_text(encoding="utf-8"))
        prepare = next(
            node
            for node in fixture_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "prepare"
        )
        prepare_user_columns = {
            node.attr
            for node in ast.walk(prepare)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "User"
        }
        self.assertEqual(prepare_user_columns, {"id", "email", "__table__"})
        user_insert_calls = []
        for node in ast.walk(prepare):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "session"
                and node.func.attr == "execute"
                and len(node.args) == 1
            ):
                continue
            values_call = node.args[0]
            if not (
                isinstance(values_call, ast.Call)
                and isinstance(values_call.func, ast.Attribute)
                and values_call.func.attr == "values"
                and isinstance(values_call.func.value, ast.Call)
                and isinstance(values_call.func.value.func, ast.Name)
                and values_call.func.value.func.id == "insert"
                and len(values_call.func.value.args) == 1
                and ast.unparse(values_call.func.value.args[0]) == "User.__table__"
                and len(values_call.args) == 1
                and isinstance(values_call.args[0], ast.Call)
                and isinstance(values_call.args[0].func, ast.Name)
                and values_call.args[0].func.id == "_candidate_user_insert_values"
            ):
                continue
            user_insert_calls.append(node)
        self.assertEqual(len(user_insert_calls), 1)

        cleanup = next(
            node
            for node in fixture_tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "cleanup"
        )
        cleanup_audit_columns = {
            node.attr
            for node in ast.walk(cleanup)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "AuditLog"
        }
        self.assertEqual(cleanup_audit_columns, {"actor_user_id", "subject_id"})

    def test_player_profile_seed_binds_only_columns_shared_with_baseline(self) -> None:
        from sqlalchemy.dialects import postgresql

        statement = fixtures._candidate_player_profile_insert(
            user_id="candidate-user", display_name="Candidate"
        )
        compiled = statement.compile(dialect=postgresql.dialect(paramstyle="named"))
        self.assertEqual(
            str(compiled),
            "INSERT INTO platform.player_profiles (user_id, display_name) "
            "VALUES (:user_id, :display_name)",
        )
        self.assertEqual(compiled.params, {"user_id": "candidate-user", "display_name": "Candidate"})

    def test_candidate_profile_roles_match_backend_allowlist_and_update_bounds(self) -> None:
        from apps.platform_api.app.api.schemas import DeadlockProfileUpdateRequest
        from python_packages.platform_domain.deadlock.constants import ROLE_OPTIONS
        from python_packages.platform_domain.deadlock.registration import normalize_roles

        fixture_roles = list(fixtures.CANDIDATE_PROFILE_DEFAULT_ROLES)
        self.assertTrue(fixture_roles)
        self.assertLessEqual(len(fixture_roles), 4)
        self.assertTrue(all(role in ROLE_OPTIONS for role in fixture_roles))
        self.assertEqual(normalize_roles(fixture_roles), fixture_roles)
        self.assertEqual(normalize_roles(["carry"]), [])

        final_roles = [*fixture_roles, "Support"]
        self.assertEqual(normalize_roles(final_roles), final_roles)
        for role_count in range(1, len(ROLE_OPTIONS) + 1):
            with self.subTest(role_count=role_count):
                roles = list(ROLE_OPTIONS[:role_count])
                request = DeadlockProfileUpdateRequest(
                    rank="Phantom",
                    subrank=1,
                    playtime="1501-2000",
                    roles=roles,
                )
                self.assertEqual(normalize_roles(request.roles), roles)

        final_request = DeadlockProfileUpdateRequest(
            rank="Phantom",
            subrank=1,
            playtime="1501-2000",
            roles=final_roles,
        )
        self.assertEqual(final_request.roles, final_roles)
        for roles in ([], [*ROLE_OPTIONS, ROLE_OPTIONS[0]]):
            with self.subTest(invalid_role_count=len(roles)):
                with self.assertRaises(ValidationError):
                    DeadlockProfileUpdateRequest(
                        rank="Phantom",
                        subrank=1,
                        playtime="1501-2000",
                        roles=roles,
                    )

    def test_tournament_cleanup_query_is_bound_to_run_and_organizer(self) -> None:
        from sqlalchemy import select

        from python_packages.platform_infra.models import Tournament

        marker = "123456789-1"
        other_marker = "123456790-1"
        query = select(Tournament.id).where(
            *fixtures._candidate_tournament_cleanup_conditions(marker),
        )
        bound_values = set(query.compile().params.values())
        self.assertEqual(len(bound_values), 3)
        self.assertIn(fixtures._marker_id(marker, "organizer"), bound_values)
        self.assertIn(fixtures.TOURNAMENT_NAME_PREFIX, bound_values)
        self.assertIn(f"{fixtures.TOURNAMENT_DESCRIPTION_PREFIX}{marker} ", bound_values)
        self.assertNotIn(fixtures._marker_id(other_marker, "organizer"), bound_values)
        self.assertNotIn(f"{fixtures.TOURNAMENT_DESCRIPTION_PREFIX}{other_marker} ", bound_values)
        self.assertEqual(fixtures.TOURNAMENT_NAME_PREFIX, "CQA-")
        with self.assertRaises(fixtures.FixtureError):
            fixtures._candidate_tournament_cleanup_conditions("invalid marker")

    def test_session_cleanup_filter_targets_only_deterministic_run_users(self) -> None:
        from sqlalchemy import select

        from python_packages.platform_infra.models import UserSession

        marker = "123456789-1"
        other_marker = "123456790-1"
        user_ids = fixtures._candidate_user_ids(marker)
        query = select(UserSession.id).where(fixtures._candidate_session_cleanup_condition(marker))
        bound_values = [
            item
            for value in query.compile().params.values()
            for item in (value if isinstance(value, (tuple, list)) else (value,))
        ]
        self.assertEqual(len(user_ids), 14)
        self.assertEqual(len(bound_values), 14)
        self.assertEqual(set(bound_values), set(user_ids))
        self.assertTrue(set(bound_values).isdisjoint(fixtures._candidate_user_ids(other_marker)))

    def test_postgres_server_endpoint_must_match_private_job_binding(self) -> None:
        expected_address = "10.0.0.2"
        with patch.dict(os.environ, {"PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR": expected_address}):
            self.assertIsNone(fixtures._validate_postgres_server_endpoint(expected_address, 5432))
            mismatched_endpoints = (
                ("10.0.0.3", 5432),
                ("127.0.0.1", 5432),
                ("::1", 5432),
                (expected_address, 5433),
                (expected_address, "5432"),
                (None, 5432),
                ("example.invalid", 5432),
            )
            for address, port in mismatched_endpoints:
                with self.subTest(address=address, port=port):
                    with self.assertRaises(fixtures.FixtureError):
                        fixtures._validate_postgres_server_endpoint(address, port)

        invalid_job_bindings = ("", "127.0.0.1", "::1", "203.0.113.10", "example.invalid")
        for address in invalid_job_bindings:
            with self.subTest(job_address=address), patch.dict(
                os.environ, {"PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR": address}
            ):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._validate_postgres_server_endpoint("10.0.0.2", 5432)

    def test_session_receipt_accepts_missing_file_only_during_setup_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            session_path = Path(temporary) / "session.json"
            base = {"session_file_sha256": hashlib.sha256(b"payload").hexdigest()}
            for phase in ("preparing", "session-committing", "setup-failed"):
                with self.subTest(phase=phase):
                    self.assertTrue(fixtures._session_file_matches_receipt(
                        {**base, "setup_phase": phase}, session_path, "123456789-1", "a" * 40, False
                    ))
            self.assertFalse(fixtures._session_file_matches_receipt(base, session_path, "123456789-1", "a" * 40, False))
            payload = {"marker": "123456789-1", "source_sha": "a" * 40}
            session_path.write_bytes(fixtures._encode_private_json(payload))
            session_path.chmod(0o600)
            receipt = {"session_file_sha256": hashlib.sha256(session_path.read_bytes()).hexdigest()}
            self.assertTrue(fixtures._session_file_matches_receipt(receipt, session_path, "123456789-1", "a" * 40, True))
            self.assertFalse(fixtures._session_file_matches_receipt(receipt, session_path, "123456789-2", "a" * 40, True))

    @staticmethod
    def _write_private(path: Path, payload: dict[str, object]) -> None:
        path.write_text(json.dumps(payload), encoding="utf-8")
        path.chmod(0o600)

    def _valid_finalization_inputs(self, root: Path) -> tuple[Path, Path, Path, str, str]:
        marker = "123456789-1"
        source_sha = "a" * 40
        receipt_path = root / "receipt.json"
        report_path = root / "report.json"
        session_path = root / "session.json"
        public_digest = "b" * 64
        receipt = {
            "schema_version": 1,
            "marker": marker,
            "source_sha": source_sha,
            "public_fixture_manifest_sha256": public_digest,
            "public_source_id": fixtures.PATCH_INDEX_URL,
            "postgres_identity_digest": "c" * 64,
            "redis_identity_digest": "d" * 64,
            "session_file_sha256": "e" * 64,
            "created_counts": {
                "users": 14,
                "sessions": fixtures.CANDIDATE_SESSION_COUNT,
                "player_profiles": 14,
                "deadlock_profiles": 14,
                "tournaments": 2,
                "redis_keys": 8,
            },
            "cleanup": {
                "status": "passed",
                "exact_created_rows_absent": True,
                "absence_counts": {
                    "users": 0,
                    "sessions": 0,
                    "player_profiles": 0,
                    "deadlock_profiles": 0,
                    "tournaments": 0,
                    "audit_logs": 0,
                    "redis_keys": 0,
                },
                "session_file_absent": True,
            },
        }
        report = {
            "schema_version": 1,
            "status": "passed",
            "source_sha": source_sha,
            "release_slug": "release-a123456789abc",
            "run_id": marker,
            "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0},
            "test_identity_sha256": "f" * 64,
            "journeys": list(fixtures.REPORT_JOURNEYS),
            "public_fixture_manifest_sha256": public_digest,
            "public_source_id": fixtures.PATCH_INDEX_URL,
            "cleanup_receipt_sha256": None,
        }
        self._write_private(receipt_path, receipt)
        self._write_private(report_path, report)
        return receipt_path, report_path, session_path, source_sha, marker

    def test_final_report_requires_all_journeys_cleanup_and_removed_session(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt, report_path, session, source_sha, marker = self._valid_finalization_inputs(root)
            with patch.dict(os.environ, {
                "PLATFORM_CANDIDATE_SOURCE_SHA": source_sha,
                "PLATFORM_CANDIDATE_RUN_ID": marker,
            }):
                fixtures.finalize_report(receipt, report_path, session, source_sha, marker)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["cleanup_receipt_sha256"], fixtures.hashlib.sha256(receipt.read_bytes()).hexdigest())

    def test_final_report_rejects_boolean_test_counts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt_path, report_path, session, source_sha, marker = self._valid_finalization_inputs(root)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["test_counts"]["failed"] = False
            self._write_private(report_path, report)
            with patch.dict(os.environ, {
                "PLATFORM_CANDIDATE_SOURCE_SHA": source_sha,
                "PLATFORM_CANDIDATE_RUN_ID": marker,
            }):
                fixtures.finalize_report(receipt_path, report_path, session, source_sha, marker)
            self.assertEqual(json.loads(report_path.read_text(encoding="utf-8"))["status"], "failed")

    def test_final_report_fails_closed_for_nonzero_absence_or_present_session(self) -> None:
        for failure in ("absence", "session", "session_count"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                receipt_path, report_path, session, source_sha, marker = self._valid_finalization_inputs(root)
                if failure == "absence":
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    receipt["cleanup"]["absence_counts"]["users"] = 1
                    self._write_private(receipt_path, receipt)
                elif failure == "session_count":
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    receipt["created_counts"]["sessions"] = 14
                    self._write_private(receipt_path, receipt)
                else:
                    self._write_private(session, {"ephemeral": True})
                with patch.dict(os.environ, {
                    "PLATFORM_CANDIDATE_SOURCE_SHA": source_sha,
                    "PLATFORM_CANDIDATE_RUN_ID": marker,
                }):
                    fixtures.finalize_report(receipt_path, report_path, session, source_sha, marker)
                self.assertEqual(json.loads(report_path.read_text(encoding="utf-8"))["status"], "failed")


class RetainedMaintenanceFixtureTests(unittest.TestCase):
    root = fixtures.PLATFORM_ROOT / "tests/fixtures/r893-public-content"
    ids = ("1852363463753014", "1852363463743392", "1851729137116116", "1850460852999375")
    owner = "53270184348.1.75f96f00966be913eb0dae949021d099e9050e87"
    manifests = {
        "e5d3ae282db8038e60f32f97741508d0f487337f": "9ec619e00ee2b93d6868e881c17c4889722b78c6f3403708583f5bb7f0043dbe",
        "99a91d75aad596ba71ad346c118638b4af2fdce6": "0f0779e2bd5f4a408684a57a1957f9f8803e27df3ca72fd1d6c54688e28584ee",
    }
    pngs = (b"\x89PNG\r\n\x1a\nfirst", b"\x89PNG\r\n\x1a\nsecond")

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"PLATFORM_CANDIDATE_75F9_OWNER": self.owner}))
        self.clock = self.enterContext(patch.object(fixtures, "datetime", wraps=datetime))
        self.clock.now.return_value = datetime(2027, 1, 1, tzinfo=UTC)
        self.opener = self.enterContext(patch.object(fixtures.urllib.request, "build_opener")).return_value
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _manifest(self, images):
        def digest(relative):
            return hashlib.sha256((self.root / relative).read_bytes()).hexdigest()

        files = {"patch-index.json": digest("patch-index.json")}
        details = []
        probes = []
        for key in self.ids:
            path = f"patch-details/{key}.json"
            files[path] = digest(path)
            details.append({"id": key, "path": path, "sha256": files[path]})
        for i, (size, sha) in enumerate(images):
            path = f"images/probe-{i + 1}.png"
            files[path] = sha
            probes.append({"url": fixtures.IMAGE_PROBE_URLS[i], "path": path, "sha256": sha,
                           "byte_length": size, "content_type": "image/png"})
        tree = {"files": [{"path": key, "sha256": files[key]} for key in sorted(files)]}
        return {
            "schema_version": 1, "kind": "platform-candidate-public-patch-fixture",
            "expected_source_sha": "f" * 40, "run_id": "60000000000-1", "source_id": fixtures.PATCH_INDEX_URL,
            "patch_index_sha256": files["patch-index.json"], "patch_details": details, "image_probes": probes,
            "payload_tree_sha256": fixtures._identity_digest(tree),
        }

    def _old_manifests(self, payload):
        return {
            source: hashlib.sha256(fixtures._encode_private_json(
                dict(payload, run_id="53174942996-1", expected_source_sha=source),
            )).hexdigest()
            for source in self.manifests
        }

    def test_checked_in_json_and_original_image_metadata_bind_both_receipts(self) -> None:
        self.assertEqual(fixtures._R893_FIXTURE_ROOT, self.root)
        files = [file for file in self.root.rglob("*") if file.is_file()]
        self.assertEqual({str(file.relative_to(self.root)) for file in files}, {
            "patch-index.json", *(f"patch-details/{key}.json" for key in self.ids),
        })
        self.assertEqual(sum(file.stat().st_size for file in files), 32_688)
        index = json.loads((self.root / "patch-index.json").read_bytes())
        self.assertEqual([patch["id"] for patch in index["patches"]], list(self.ids))
        for key in self.ids:
            detail = json.loads((self.root / f"patch-details/{key}.json").read_bytes())
            self.assertEqual(detail["id"], key)
            self.assertIsInstance(detail["sections"], list)
        payload = self._manifest((
            (6275, "068503fcf91440713c5d096d4d15b7e5f2a2e7f15012e3db5303baed987890c8"),
            (8802, "d5dab78f8223a3dca133546659049ace1597aea4717147d4be56beba36667c7b"),
        ))
        self.assertEqual(self._old_manifests(payload), self.manifests)
        self.assertEqual(fixtures._RETAINED_MANIFESTS, self.manifests)
        fixtures._verify_retained_manifests(payload)
        for source in self.manifests:
            altered = {**self.manifests, source: "0" * 64}
            with self.subTest(source=source), patch.object(fixtures, "_RETAINED_MANIFESTS", altered):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._verify_retained_manifests(payload)

    def _maintenance(self, *, code=503, url=fixtures.PATCH_INDEX_URL, body=b'{"status":"maintenance"}',
                     owner=None, extra=(), mime="application/json; charset=utf-8", cache="no-store, no-transform"):
        headers = Message()
        headers["X-Old-Sparky-Maintenance"] = self.owner if owner is None else owner
        headers["Retry-After"] = "60"
        headers["Content-Type"] = mime
        headers["Cache-Control"] = cache
        for name, value in extra:
            headers[name] = value
        return HTTPError(url, code, "private response", headers, io.BytesIO(body))

    def _fetch(self, directory, source, error, images=None):
        responses = [error]
        for url, body in zip(fixtures.IMAGE_PROBE_URLS, images or self.pngs, strict=True):
            headers = Message()
            headers["Content-Type"] = "image/png"
            responses.append(addinfourl(io.BytesIO(body), headers, url, 200))
        self.opener.open.reset_mock()
        self.opener.open.side_effect = responses
        manifest_path = directory / "manifest.json"
        fixtures.fetch_public(directory, manifest_path, source, "60000000000-1")
        return fixtures.validate_public_manifest(manifest_path, directory)

    def test_exact_maintenance_fetches_both_pngs_and_binds_the_current_role(self) -> None:
        # Substitute only the image fingerprints to keep the test offline.
        payload = self._manifest([(len(body), hashlib.sha256(body).hexdigest()) for body in self.pngs])
        pins = self._old_manifests(payload)
        with patch.object(fixtures, "_RETAINED_MANIFESTS", pins):
            for source in ("f" * 40, "75f96f00966be913eb0dae949021d099e9050e87"):
                with self.subTest(source=source):
                    response = self._maintenance() if source == "f" * 40 else self._maintenance(
                        mime='Application/JSON; charset="UTF-8"', cache="No-Transform, No-Store",
                        extra=[("Content-Length", "24")],
                    )
                    manifest, sha = self._fetch(self.output / source, source, response)
                    self.assertEqual(manifest, dict(payload, expected_source_sha=source))
                    self.assertNotIn(sha, pins.values())
                    requests = [args[0] for args, _ in self.opener.open.call_args_list]
                    self.assertEqual([request.full_url for request in requests],
                                     [fixtures.PATCH_INDEX_URL, *fixtures.IMAGE_PROBE_URLS])
                    self.assertTrue(all(request.get_method() == "GET" for request in requests))
            for i, image in enumerate(self.pngs):
                altered = list(self.pngs)
                altered[i] = image + b"changed"
                output = self.output / f"changed-{i}"
                with self.subTest(image=i), self.assertRaises(fixtures.FixtureError):
                    self._fetch(output, "f" * 40, self._maintenance(), altered)
                self.assertFalse((output / "manifest.json").exists())
            for variant in ("changed", "symlink", "missing", "extra", "hardlink"):
                tree = shutil.copytree(self.root, self.output / f"tree-{variant}")
                detail = tree / f"patch-details/{self.ids[1]}.json"
                if variant == "changed":
                    detail.write_bytes(detail.read_bytes().replace(b"Street", b"STREET", 1))
                elif variant == "extra":
                    (tree / "extra.json").write_bytes(b"{}")
                elif variant == "hardlink":
                    (self.output / "alias").hardlink_to(detail)
                else:
                    detail.unlink()
                    if variant == "symlink":
                        detail.symlink_to(self.root / "patch-details" / detail.name)
                with self.subTest(variant=variant), patch.object(fixtures, "_R893_FIXTURE_ROOT", tree):
                    with self.assertRaises(fixtures.FixtureError):
                        self._fetch(self.output / variant, "f" * 40, self._maintenance())

    def test_arbitrary_503_or_foreign_ownership_never_selects_the_snapshot(self) -> None:
        for i, changes in enumerate((
            {"code": 502}, {"url": fixtures.PATCH_INDEX_URL + "/other"},
            {"owner": "53174942996.1.e5d3ae282db8038e60f32f97741508d0f487337f"},
            {"owner": "53274755443.1.43a80b0511078639d18a9fa8aedf1fe5f2dffd0e"},
            {"owner": "53145137635.1.99a91d75aad596ba71ad346c118638b4af2fdce6"},
            {"owner": "53134487318.1.893d65cb1f03e6910fecfe8bf4f4a5d5349da545"},
            {"owner": self.owner.replace(".1.", ".2.")},
            {"owner": "other"}, {"body": b'{"status":"maintenance"}\n'},
            {"mime": "application/json; charset=latin1"}, {"cache": "public, no-store"},
            {"extra": [("Cache-Control", "no-store")]}, {"extra": [("Content-Type", "application/json")]},
            {"extra": [("X-Old-Sparky-Maintenance", self.owner)]}, {"extra": [("Content-Encoding", "gzip")]},
            {"extra": [("Retry-After", "60")]}, {"extra": [("Content-Length", "1")]},
            {"extra": [("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked")]},
            {"extra": [("Content-Length", "24"), ("Transfer-Encoding", "chunked")]},
        )):
            with self.subTest(case=i), self.assertRaises(fixtures.FixtureError) as failed:
                self._fetch(self.output / str(i), "f" * 40, self._maintenance(**changes))
            self.assertEqual(failed.exception.stage_code, "index")
            self.assertEqual(self.opener.open.call_count, 1)
            self.assertNotIn("private response", fixtures._safe_failure_line("fetch-public", failed.exception))
        for owner in ("", "foreign"):
            with patch.dict(os.environ, {"PLATFORM_CANDIDATE_75F9_OWNER": owner}):
                with self.assertRaises(fixtures.FixtureError):
                    self._fetch(self.output / f"env-{owner}", "f" * 40, self._maintenance())
                self.assertEqual(self.opener.open.call_count, 1)
        # A successful live index commits to live details even during authorized recovery.
        index_headers = Message()
        index_headers["Content-Type"] = "application/json"
        detail_url = fixtures.PATCH_DETAIL_URL.format(patch_id=self.ids[0])
        self.opener.open.reset_mock()
        self.opener.open.side_effect = [
            addinfourl(io.BytesIO((self.root / "patch-index.json").read_bytes()),
                       index_headers, fixtures.PATCH_INDEX_URL, 200),
            self._maintenance(url=detail_url),
        ]
        output = self.output / "partial"
        with self.assertRaises(fixtures.FixtureError) as failed:
            fixtures.fetch_public(output, output / "manifest.json", "f" * 40, "60000000000-1")
        self.assertEqual((failed.exception.stage_code, failed.exception.reason_code), ("detail", "http_5xx"))
        self.assertEqual(self.opener.open.call_count, 2)
        self.clock.now.return_value = datetime(2027, 1, 2, 17, 41, 47, tzinfo=UTC)
        self.assertEqual(fixtures._RETAINED_EXPIRES_AT, self.clock.now.return_value)
        with self.assertRaises(fixtures.FixtureError):
            self._fetch(self.output / "expired", "f" * 40, self._maintenance())
        self.assertEqual(self.opener.open.call_count, 1)
        # A fetch begun before expiry must still fail if the PNGs arrive too late.
        payload = self._manifest([(len(body), hashlib.sha256(body).hexdigest()) for body in self.pngs])
        with patch.object(fixtures, "_RETAINED_MANIFESTS", self._old_manifests(payload)):
            with self.assertRaisesRegex(fixtures.FixtureError, "evidence expired"):
                fixtures._verify_retained_manifests(payload)


class CandidateQaPublicContentContractTests(unittest.IsolatedAsyncioTestCase):
    def test_patch_namespace_requires_one_supported_literal_in_served_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / "apps/platform_api/app/services/home_content.py"
            source.parent.mkdir(parents=True)
            current = 'PATCH_DETAIL_KEY_PREFIX = "platform:home-content:patch:v21:"'
            previous = 'PATCH_DETAIL_KEY_PREFIX = "platform:home-content:patch:v20:"'
            source.write_text(current, encoding="utf-8")
            with patch.dict(os.environ, {"PLATFORM_CANDIDATE_ROOT": str(root)}):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._candidate_patch_detail_prefix()
                with chdir(root):
                    for declaration in (
                        "",
                        'PATCH_DETAIL_KEY_PREFIX = "platform:home-content:patch:v19:"',
                        'PATCH_DETAIL_KEY_PREFIX = get_prefix()',
                        f"{current}\n{previous}",
                        f"{previous}\nif enabled:\n    {current}",
                    ):
                        with self.subTest(declaration=declaration):
                            source.write_text(declaration, encoding="utf-8")
                            with self.assertRaises(fixtures.FixtureError):
                                fixtures._candidate_patch_detail_prefix()

    async def test_public_details_block_game_assets_refresh_and_preserve_sections(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            baseline = Path(temporary).resolve()
            source = baseline / "apps/platform_api/app/services/home_content.py"
            source.parent.mkdir(parents=True)
            source.write_text(
                'PATCH_DETAIL_KEY_PREFIX = "platform:home-content:patch:v20:"\n'
                'raise AssertionError("archive source must never execute")\n',
                encoding="utf-8",
            )
            for root, version in ((baseline, "v20"), (fixtures.PLATFORM_ROOT, "v21")):
                with self.subTest(version=version):
                    with patch.dict(os.environ, {"PLATFORM_CANDIDATE_ROOT": str(root)}), chdir(root):
                        prefix = fixtures._candidate_patch_detail_prefix()
                    self.assertEqual(prefix, f"platform:home-content:patch:{version}:")
                    await self._check_public_details(prefix)

    async def _check_public_details(self, prefix: str) -> None:
        from apps.platform_api.app.services import home_content, home_content_security

        patch_ids = ("101", "102", "103", "104")
        index_bytes = json.dumps({
            "patches": [{"id": patch_id, "title": f"Patch {patch_id}"} for patch_id in patch_ids],
        }, separators=(",", ":")).encode("utf-8")
        captured_details = {
            patch_id: {
                "id": patch_id,
                "title": f"Patch {patch_id}",
                "content": f"Patch body {patch_id}",
                "published_at": "2026-01-02T03:04:05Z",
                "url": f"/patches/{patch_id}",
                "sections": [
                    {
                        "type": "hero",
                        "title": f"Hero {patch_id}",
                        "image": {"src": f"/heroes/{patch_id}.webp", "alt": f"Hero art {patch_id}"},
                    },
                    {
                        "type": "items",
                        "title": f"Items {patch_id}",
                        "items": [{"id": f"item-{patch_id}", "name": f"Item {patch_id}", "rarity": "rare"}],
                    },
                ],
            }
            for patch_id in patch_ids
        }
        detail_bytes = {
            fixtures.PATCH_DETAIL_URL.format(patch_id=patch_id): json.dumps(
                detail, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            for patch_id, detail in captured_details.items()
        }
        png_bytes = b"\x89PNG\r\n\x1a\nfixture-probe"
        fetch_calls: list[tuple[str, dict[str, object]]] = []

        def fake_fetch(url: str, **kwargs: object) -> tuple[bytes, str]:
            fetch_calls.append((url, kwargs))
            if url == fixtures.PATCH_INDEX_URL:
                return index_bytes, "application/json"
            if url in detail_bytes:
                return detail_bytes[url], "application/json"
            if url in fixtures.IMAGE_PROBE_URLS:
                return png_bytes, "image/png"
            raise AssertionError(f"unexpected public fixture URL: {url}")

        class FakePipeline:
            def __init__(self, writes: dict[str, str], expirations: dict[str, int]) -> None:
                self.writes = writes
                self.expirations = expirations

            async def __aenter__(self) -> "FakePipeline":
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

            def set(self, key: str, value: str, *, ex: int) -> None:
                if ex != fixtures.CANDIDATE_REDIS_KEY_TTL_SECONDS:
                    raise AssertionError("candidate fixture Redis TTL changed")
                self.writes[key] = value
                self.expirations[key] = ex

            async def execute(self) -> list[bool]:
                return [True] * len(self.writes)

        class FakeRedis:
            def __init__(self) -> None:
                self.writes: dict[str, str] = {}
                self.expirations: dict[str, int] = {}
                self.closed = False
                self.transaction: bool | None = None
                self.deleted_keys: tuple[str, ...] = ()

            async def dbsize(self) -> int:
                return 0

            def pipeline(self, *, transaction: bool) -> FakePipeline:
                self.transaction = transaction
                return FakePipeline(self.writes, self.expirations)

            async def get(self, key: str) -> str | None:
                return self.writes.get(key)

            async def info(self, *, section: str) -> dict[str, str]:
                if section != "server":
                    raise AssertionError("candidate cleanup requested unexpected Redis info")
                return {"run_id": "candidate-test-run"}

            async def delete(self, *keys: str) -> int:
                self.deleted_keys = keys
                removed = 0
                for key in keys:
                    if key in self.writes:
                        self.writes.pop(key)
                        self.expirations.pop(key, None)
                        removed += 1
                return removed

            async def exists(self, key: str) -> int:
                return int(key in self.writes)

            async def aclose(self) -> None:
                self.closed = True

        fake_redis = FakeRedis()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture_dir = root / "public"
            manifest_path = fixture_dir / "manifest.json"
            with (
                patch.dict(os.environ, {"PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15"}),
                patch.object(fixtures, "_fetch_public_bytes", side_effect=fake_fetch),
                patch("redis.asyncio.Redis.from_url", return_value=fake_redis) as redis_from_url,
            ):
                fixtures.fetch_public(fixture_dir, manifest_path, "a" * 40, "123456789-1")
                manifest = fixtures._read_private_json(manifest_path)
                seeded_count = await fixtures._seed_candidate_redis(manifest, fixture_dir, prefix)
                seeded_snapshot = dict(fake_redis.writes)
                seeded_expirations = dict(fake_redis.expirations)
                # The first SSR request must read the capture without taking a refresh lock.
                with patch.object(home_content_security, "redis_client", return_value=fake_redis):
                    feed = await home_content_security.refresh_home_content()
                self.assertEqual([entry["id"] for entry in feed["patches"]], list(patch_ids))
                self.assertEqual(fake_redis.writes, seeded_snapshot)
                with (
                    patch.object(home_content, "redis_client", return_value=fake_redis),
                    patch.object(home_content_security, "redis_client", return_value=fake_redis),
                    patch.object(
                        home_content_security,
                        "refresh_home_content",
                        new_callable=AsyncMock,
                    ) as refresh_home_content,
                ):
                    asset_catalog = await home_content_security.get_deadlock_asset_catalog()
                post_read_snapshot = dict(fake_redis.writes)
                cleanup_count = await fixtures._cleanup_candidate_redis(manifest, fixture_dir, prefix)

            expected_seed_keys = {
                "platform:seo:patch-index:v1",
                "platform:home-content:v4",
                "platform:home-content:stale:v4",
                fixtures.PATCH_ASSET_PENDING_RETRY_KEY,
                *(f"{prefix}{patch_id}" for patch_id in patch_ids),
            }
            self.assertEqual(len(fetch_calls), 7)
            self.assertEqual([url for url, _ in fetch_calls], [
                fixtures.PATCH_INDEX_URL,
                *(fixtures.PATCH_DETAIL_URL.format(patch_id=patch_id) for patch_id in patch_ids),
                *fixtures.IMAGE_PROBE_URLS,
            ])
            self.assertEqual(len(redis_from_url.call_args_list), 2)
            for redis_call in redis_from_url.call_args_list:
                self.assertEqual(redis_call.args, ("redis://127.0.0.1:6379/15",))
                self.assertEqual(redis_call.kwargs, {"decode_responses": True})
            self.assertTrue(fake_redis.closed)
            self.assertIs(fake_redis.transaction, True)
            self.assertEqual(seeded_count, 8)
            self.assertEqual(len(seeded_snapshot), 8)
            self.assertEqual(set(seeded_expirations), expected_seed_keys)
            self.assertTrue(all(
                ttl == fixtures.CANDIDATE_REDIS_KEY_TTL_SECONDS
                for ttl in seeded_expirations.values()
            ))
            self.assertEqual(seeded_snapshot[fixtures.PATCH_ASSET_PENDING_RETRY_KEY], "pending")
            self.assertEqual(post_read_snapshot, seeded_snapshot)
            refresh_home_content.assert_not_awaited()
            self.assertEqual(
                asset_catalog,
                {"heroes": {}, "items": {}, "ranks": {}, "objectives": {}},
            )
            self.assertEqual(fake_redis.expirations, {})
            self.assertEqual(cleanup_count, 0)
            self.assertEqual(fake_redis.writes, {})
            self.assertEqual(fake_redis.deleted_keys, (
                "platform:seo:patch-index:v1",
                "platform:home-content:patch-assets:v9",
                fixtures.PATCH_ASSET_PENDING_RETRY_KEY,
                "platform:home-content:v4",
                "platform:home-content:stale:v4",
                *(f"{prefix}{patch_id}" for patch_id in patch_ids),
            ))
            self.assertEqual(fixtures.PATCH_ASSET_PENDING_RETRY_KEY, home_content.PATCH_ASSET_PENDING_RETRY_KEY)
            self.assertEqual(fixtures.CANDIDATE_REDIS_KEY_TTL_SECONDS, 60 * 60)
            self.assertEqual(set(seeded_snapshot), expected_seed_keys)
            for patch_id, expected in captured_details.items():
                stored = json.loads(seeded_snapshot[f"{prefix}{patch_id}"])
                self.assertEqual(stored, expected)
                self.assertEqual(stored["sections"], expected["sections"])
                self.assertEqual([section["type"] for section in stored["sections"]], ["hero", "items"])


class CandidateQaSetupRollbackContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_setup_rollback_records_failure_and_propagates_cleanup_error(self) -> None:
        class Engine:
            disposed = False

            async def dispose(self) -> None:
                self.disposed = True

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            receipt_path = root / "intent.json"
            session_path = root / "session.json"
            CandidateQaFixtureInputContractTests._write_private(receipt_path, {
                "schema_version": 1,
                "setup_phase": "preparing",
                "marker": "123456789-1",
                "source_sha": "a" * 40,
                "cleanup": None,
            })
            engine = Engine()

            async def fail_cleanup(_marker: str, _receipt: Path) -> None:
                raise fixtures.FixtureError("isolated cleanup failure")

            with patch.object(fixtures, "cleanup", fail_cleanup):
                with self.assertRaisesRegex(fixtures.FixtureError, "could not prove cleanup"):
                    await fixtures._rollback_failed_setup("123456789-1", receipt_path, session_path, engine)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertTrue(engine.disposed)
            self.assertEqual(receipt["setup_phase"], "setup-failed")
            self.assertEqual(receipt["cleanup"], {
                "status": "failed",
                "exact_created_rows_absent": False,
                "absence_counts": {},
                "session_file_absent": True,
            })


if __name__ == "__main__":
    unittest.main()
