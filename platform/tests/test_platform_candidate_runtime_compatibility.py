"""Pure contracts for the baseline runtime schema-compatibility runner."""

from __future__ import annotations

from argparse import Namespace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_ROOT / "tools"))

import platform_candidate_acceptance as acceptance  # noqa: E402


class CandidateRuntimeDatabaseBindingTests(unittest.TestCase):
    def test_binding_changes_with_service_identity_or_database_oid(self) -> None:
        args = Namespace(github_run_id="123456", github_run_attempt="2")
        context = acceptance._database_binding_context(args, "a" * 64)
        state = {
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": 54321,
        }
        expected = acceptance.candidate_baseline.compute_database_binding_sha256(
            **context,
            database_oid=54321,
        )

        self.assertEqual(acceptance._database_state_binding(state, context), expected)
        self.assertNotEqual(
            acceptance._database_state_binding({**state, "database_oid": 54322}, context),
            expected,
        )
        other_service = acceptance._database_binding_context(args, "b" * 64)
        self.assertNotEqual(acceptance._database_state_binding(state, other_service), expected)

    def test_database_probe_rejects_an_unbound_database_or_multiple_heads(self) -> None:
        valid = {
            "database_name": "platformdb_test",
            "database_oid": 54321,
            "database_schema": "platform",
            "version_rows": ["20261115_0056"],
        }
        def completed(value: dict[str, object]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["python"], returncode=0,
                stdout=json.dumps(value, sort_keys=True, separators=(",", ":")),
            )
        with mock.patch.object(acceptance.subprocess, "run", return_value=completed(valid)):
            self.assertEqual(
                acceptance._candidate_database_state(Path("/python"), cwd=Path("/app"), env={}),
                valid,
            )
        for invalid in (
            {**valid, "database_name": "platformdb"},
            {**valid, "database_schema": "public"},
            {**valid, "database_oid": True},
            {**valid, "version_rows": ["20261115_0056", "20261220_0057"]},
        ):
            with self.subTest(invalid=invalid), mock.patch.object(
                acceptance.subprocess, "run", return_value=completed(invalid)
            ), self.assertRaises(acceptance.CandidateError):
                acceptance._candidate_database_state(Path("/python"), cwd=Path("/app"), env={})


class CandidateRuntimeCompatibilityDispatchTests(unittest.TestCase):
    def test_same_head_keeps_the_existing_single_pass_acceptance_path(self) -> None:
        args = Namespace(role="baseline")
        with (
            mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
            mock.patch.object(
                acceptance,
                "_classify_baseline_candidate_archives",
                return_value=("same_head", "20261115_0056", "20261115_0056"),
            ),
            mock.patch.object(acceptance, "run_acceptance") as run_acceptance,
        ):
            acceptance.run_baseline_runtime_compatibility(args)
        run_acceptance.assert_called_once_with(args)

    def test_unsupported_revision_delta_fails_before_acceptance_or_migration(self) -> None:
        args = Namespace(role="baseline")
        failure = acceptance.CandidateError(
            "unsupported change",
            stage_code="database_migration",
            reason_code="migration_head_mismatch",
        )
        with (
            mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
            mock.patch.object(
                acceptance,
                "_classify_baseline_candidate_archives",
                side_effect=failure,
            ),
            mock.patch.object(acceptance, "run_acceptance") as run_acceptance,
            self.assertRaises(acceptance.CandidateError),
        ):
            acceptance.run_baseline_runtime_compatibility(args)
        run_acceptance.assert_not_called()

    def test_direct_child_migrates_with_p_then_replays_e_without_migration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="candidate-runtime-proof-") as temporary:
            root = Path(temporary)
            output_root = root / "outputs"
            output_root.mkdir(mode=0o700)
            baseline_receipt_path = output_root / "gate-receipt.json"
            proof_path = output_root / "runtime-proof.json"
            args = Namespace(
                role="baseline",
                receipt_output=baseline_receipt_path,
                runtime_proof_output=proof_path,
                github_run_id="123456",
                github_run_attempt="2",
                expected_source_sha="e" * 40,
                archive_sha256="b" * 64,
                release_slug="gha-100-1-eeeeeeeeeeee",
                outer_artifact_id="101",
                outer_artifact_digest="sha256:" + "c" * 64,
                compatibility_candidate_archive=root / "candidate.tar.gz",
                compatibility_candidate_archive_sha256="d" * 64,
                compatibility_candidate_source_sha="f" * 40,
                compatibility_candidate_release_slug="gha-200-1-ffffffffffff",
                compatibility_candidate_outer_artifact_id="201",
                compatibility_candidate_outer_artifact_digest="sha256:" + "a" * 64,
            )
            service_id = "9" * 64
            binding_context = acceptance._database_binding_context(args, service_id)
            binding_sha256 = acceptance.candidate_baseline.compute_database_binding_sha256(
                **binding_context,
                database_oid=54321,
            )
            pre_state = {
                "database_name": "platformdb_test",
                "database_schema": "platform",
                "database_oid": 54321,
                "version_rows": ["20261115_0056"],
            }
            post_state = {**pre_state, "version_rows": ["20261220_0057"]}
            first_result = {
                "receipt": {"test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}},
                "source_head": "20261115_0056",
                "database_oid": 54321,
                "database_binding_sha256": binding_sha256,
                "journey_report_sha256": "1" * 64,
                "cleanup_receipt_sha256": "2" * 64,
            }
            second_result = {
                "receipt": {"test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}},
                "source_head": None,
                "database_oid": 54321,
                "database_binding_sha256": binding_sha256,
                "journey_report_sha256": "3" * 64,
                "cleanup_receipt_sha256": "4" * 64,
            }

            def acceptance_side_effect(_args: Namespace, **kwargs: object) -> dict[str, object]:
                if kwargs.get("migration_mode") == "preserve":
                    receipt_path = kwargs["receipt_output_override"]
                    assert isinstance(receipt_path, Path)
                    receipt_path.write_bytes(b'{"status":"passed"}\n')
                    return second_result
                baseline_receipt_path.write_bytes(b'{"schema_version":2,"status":"passed"}\n')
                return first_result

            with (
                mock.patch.dict(os.environ, {
                    "RUNNER_TEMP": temporary,
                    "PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID": service_id,
                }),
                mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
                mock.patch.object(
                    acceptance,
                    "_classify_baseline_candidate_archives",
                    return_value=("single_direct_child", "20261115_0056", "20261220_0057"),
                ),
                mock.patch.object(acceptance, "_candidate_postgres_server_address", return_value="172.20.0.2"),
                mock.patch.object(
                    acceptance,
                    "_stage_compatibility_candidate",
                    return_value=(root / "candidate", root / "candidate/venv", ["20261220_0057"]),
                ),
                mock.patch.object(acceptance, "_candidate_database_state", side_effect=[pre_state, post_state]),
                mock.patch.object(acceptance, "_run") as run_command,
                mock.patch.object(acceptance, "run_acceptance", side_effect=acceptance_side_effect) as run_gate,
            ):
                acceptance.run_baseline_runtime_compatibility(args)

            self.assertEqual(run_command.call_count, 1)
            migration_command = run_command.call_args.args[0]
            self.assertEqual(
                migration_command[-5:],
                [str(root / "candidate/venv/bin/python"), "-m", "alembic", "upgrade", "head"],
            )
            self.assertEqual(run_gate.call_count, 2)
            self.assertEqual(run_gate.call_args_list[1].kwargs["migration_mode"], "preserve")
            self.assertEqual(run_gate.call_args_list[1].kwargs["expected_schema_head"], "20261220_0057")
            proof = json.loads(proof_path.read_bytes())
            self.assertEqual(proof["baseline_head"], "20261115_0056")
            self.assertEqual(proof["pre_migration_head"], "20261115_0056")
            self.assertEqual(proof["candidate_head"], "20261220_0057")
            self.assertEqual(proof["post_migration_head"], "20261220_0057")
            self.assertEqual(proof["database_binding_sha256"], binding_sha256)
            self.assertEqual(proof["test_counts"], {"total": 10, "passed": 10, "failed": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
