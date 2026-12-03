"""Fast fail-closed input contracts for the isolated candidate QA fixture."""

from __future__ import annotations

import os
import json
import tempfile
import unittest
import hashlib
from pathlib import Path
from unittest.mock import patch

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
            "redis://127.0.0.1:6379/0",
            "redis://user:secret@127.0.0.1:6379/15",
            "rediss://127.0.0.1:6379/15",
        )
        for value in cases:
            with self.subTest(redis_url=value), patch.dict(os.environ, {"PLATFORM_REDIS_URL": value}):
                with self.assertRaises(fixtures.FixtureError):
                    fixtures._candidate_redis_url()

    def test_fixture_owner_ids_are_deterministic_unique_and_role_scoped(self) -> None:
        first = [fixtures._marker_id("123456789-1", role) for role in fixtures.ROLES]
        second = [fixtures._marker_id("123456789-1", role) for role in fixtures.ROLES]
        other_run = [fixtures._marker_id("123456790-1", role) for role in fixtures.ROLES]
        self.assertEqual(len(first), 14)
        self.assertEqual(first, second)
        self.assertEqual(len(set(first)), 14)
        self.assertTrue(set(first).isdisjoint(other_run))

    def test_identity_digest_uses_canonical_object_order(self) -> None:
        self.assertEqual(
            fixtures._identity_digest({"database": "platformdb_candidate", "schema": "platform"}),
            fixtures._identity_digest({"schema": "platform", "database": "platformdb_candidate"}),
        )

    def test_postgres_server_address_must_be_loopback(self) -> None:
        for address in ("127.0.0.1", "::1"):
            with self.subTest(address=address):
                self.assertTrue(fixtures._is_loopback_address(address))
        for address in ("10.0.0.2", "example.invalid", None):
            with self.subTest(address=address):
                self.assertFalse(fixtures._is_loopback_address(address))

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
                "sessions": 14,
                "player_profiles": 14,
                "deadlock_profiles": 14,
                "tournaments": 4,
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

    def test_final_report_fails_closed_for_nonzero_absence_or_present_session(self) -> None:
        for failure in ("absence", "session"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                receipt_path, report_path, session, source_sha, marker = self._valid_finalization_inputs(root)
                if failure == "absence":
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    receipt["cleanup"]["absence_counts"]["users"] = 1
                    self._write_private(receipt_path, receipt)
                else:
                    self._write_private(session, {"ephemeral": True})
                with patch.dict(os.environ, {
                    "PLATFORM_CANDIDATE_SOURCE_SHA": source_sha,
                    "PLATFORM_CANDIDATE_RUN_ID": marker,
                }):
                    fixtures.finalize_report(receipt_path, report_path, session, source_sha, marker)
                self.assertEqual(json.loads(report_path.read_text(encoding="utf-8"))["status"], "failed")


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
