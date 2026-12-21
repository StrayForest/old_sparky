from __future__ import annotations

import hashlib
import base64
import json
from pathlib import Path
import runpy
import shutil
import shlex
import subprocess
import tempfile
import unittest
import textwrap
from unittest import mock

from tests.test_platform_candidate_deploy_lifecycle import _acceptance_receipt, _json_bytes
from tests.test_platform_candidate_acceptance_receipt import _opened_install_fixture
from tools import platform_candidate_baseline as candidate_baseline
from tools import platform_candidate_acceptance_receipt as candidate_receipt
from tools import platform_nginx_public_gate as public_gate
from tools import platform_release_transaction as transaction
from tools import platform_workflow_input_guard as input_guard


REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_ROOT = REPO_ROOT / "platform" / "tools"


class CandidateRollbackLifecycleTests(unittest.TestCase):
    """Exercise typed rollback authority using private temporary release state."""

    SCHEMA_TWO_E_TESTS = frozenset({
        "test_failed_install_rollback_binds_exact_e_receipt_and_preserves_p_lineage",
        "test_saved_e_p_compatibility_rejects_database_binding_from_another_runtime",
        "test_transaction_receipt_schema_two_is_limited_to_explicit_e_baseline_role",
    })

    def setUp(self) -> None:
        schema2_e = self._testMethodName in self.SCHEMA_TWO_E_TESTS
        self.temp = tempfile.TemporaryDirectory(prefix="candidate-rollback-lifecycle-", dir="/root")
        self.root = Path(self.temp.name)
        self.app = self.root / "platform"
        self.shared = self.app / "shared"
        self.releases = self.app / "releases"
        self.shared.mkdir(parents=True)
        self.releases.mkdir()
        (self.shared / ".env.platform").write_text(
            "PLATFORM_TESTING=1\nPLATFORM_REDIS_URL=redis://fixture.invalid:6379/0\n",
            encoding="ascii",
        )
        (self.shared / ".env.platform").chmod(0o600)
        self.tools = self.root / "trusted-tools"
        self.tools.mkdir()
        for name in (
            "platform_release_transaction.py", "platform_release_systemd_state.py",
            "platform_candidate_acceptance_receipt.py", "platform_nginx_public_gate.py",
        ):
            shutil.copy2(TOOLS_ROOT / name, self.tools / name)
        validator = self.tools / "platform_candidate_acceptance_receipt.py"
        validator_source = validator.read_text(encoding="utf-8").replace(
            'APP_DIR = Path("/opt/oldsparky/platform")',
            f"APP_DIR = Path({str(self.app)!r})",
        )
        validator.write_text(validator_source, encoding="utf-8")

        self.e_sha = "b" * 40
        self.e_slug = f"gha-122-1-{self.e_sha[:12]}"
        self.e_archive_sha = "9" * 64
        self.f_sha = "c" * 40
        self.f_slug = f"gha-121-1-{self.f_sha[:12]}"
        self.f_archive_sha = "8" * 64
        self.p_sha = "a" * 40
        self.p_slug = f"gha-123-2-{self.p_sha[:12]}"
        self.p_archive = self.root / f"{self.p_slug}.tar.gz"
        self.p_archive.write_bytes(b"private synthetic candidate archive")
        self.p_archive_sha = hashlib.sha256(self.p_archive.read_bytes()).hexdigest()
        self.database_oid = 16384
        self.postgres_service_id_sha256 = "d" * 64
        self.database_binding_sha256 = candidate_baseline.compute_database_binding_sha256(
            workflow_run_id="123", workflow_run_attempt="2",
            job_id="baseline-candidate-acceptance",
            postgres_service_id_sha256=self.postgres_service_id_sha256,
            database_name="platformdb_test", database_schema="platform",
            database_oid=self.database_oid,
        )

        self.e_release = self._release(self.e_slug, self.e_sha, self.e_archive_sha)
        self.f_release = self._release(self.f_slug, self.f_sha, self.f_archive_sha)
        self.p_release = self._release(self.p_slug, self.p_sha, self.p_archive_sha)
        self.p_tools = self.p_release / "tools"
        self.p_tools.mkdir()
        shutil.copy2(TOOLS_ROOT / "platform_safe_env_exec.py", self.p_tools / "platform_safe_env_exec.py")
        (self.p_tools / "platform_safe_env_exec.py").chmod(0o555)
        (self.app / "current").symlink_to(self.e_release)
        (self.app / "previous").symlink_to(self.f_release)

        e_database_binding = (
            {
                "database_oid": self.database_oid,
                "database_binding_sha256": self.database_binding_sha256,
                "workflow_run_id": "123", "workflow_run_attempt": "2",
            }
            if schema2_e else {}
        )
        self.e_receipt_path, self.e_receipt_sha = self._store_acceptance(
            self.e_release, self.e_sha, self.e_slug, self.e_archive_sha, "122", "1",
            **e_database_binding,
        )
        p_outer_binding = (
            {"outer_artifact_id": "9003", "outer_artifact_digest": "sha256:" + "e" * 64}
            if schema2_e else {}
        )
        self.p_receipt_path, self.p_receipt_sha = self._store_acceptance(
            self.p_release, self.p_sha, self.p_slug, self.p_archive_sha, "123", "2",
            **p_outer_binding,
        )
        self.compatibility_path, self.compatibility_sha = self._store_compatibility(schema2_e=schema2_e)
        self.state = self.shared / ".release-operation.json"
        self._create_failed_forward_install()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _release(self, slug: str, source: str, artifact: str) -> Path:
        release = self.releases / slug
        release.mkdir()
        (release / "RELEASE.json").write_text(json.dumps({
            "release_slug": slug,
            "source_git_commit": source,
            "artifact_format_version": 1,
        }) + "\n", encoding="ascii")
        (release / "RELEASE.json").chmod(0o444)
        return release

    def _store_private(self, path: Path, raw: bytes) -> tuple[Path, str]:
        digest = hashlib.sha256(raw).hexdigest()
        destination = path.parent / digest if path.suffix == "" else path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(raw)
        destination.chmod(0o600)
        return destination, digest

    def _store_acceptance(
        self, release: Path, source: str, slug: str, artifact: str,
        run_id: str, attempt: str, *, database_oid: int | None = None,
        database_binding_sha256: str | None = None,
        workflow_run_id: str | None = None, workflow_run_attempt: str | None = None,
        outer_artifact_id: str = "9001",
        outer_artifact_digest: str = "sha256:" + "c" * 64,
    ) -> tuple[Path, str]:
        value = json.loads(_acceptance_receipt(source, slug, artifact, run_id, attempt))
        value["outer_artifact_id"] = outer_artifact_id
        value["outer_artifact_digest"] = outer_artifact_digest
        if database_oid is not None or database_binding_sha256 is not None:
            value.update({
                "schema_version": 2,
                "database_oid": database_oid,
                "database_binding_sha256": database_binding_sha256,
                "workflow_run_id": workflow_run_id,
                "workflow_run_attempt": workflow_run_attempt,
            })
        raw = _json_bytes(value)
        digest = hashlib.sha256(raw).hexdigest()
        path = self.shared / "candidate-acceptance" / slug / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)
        return path, digest

    def _store_compatibility(self, *, schema2_e: bool) -> tuple[Path, str]:
        def identity(
            release: Path, source: str, artifact: str, run: str, attempt: str,
            acceptance: dict[str, object],
        ) -> dict[str, str]:
            raw = (release / "RELEASE.json").read_bytes()
            return {
                "source_sha": source,
                "release_slug": release.name,
                "artifact_sha256": artifact,
                "release_json_sha256": hashlib.sha256(raw).hexdigest(),
                "outer_artifact_id": str(acceptance["outer_artifact_id"]),
                "outer_artifact_digest": str(acceptance["outer_artifact_digest"]),
                "run_id": run,
                "run_attempt": attempt,
            }

        baseline_receipt = json.loads(self.e_receipt_path.read_bytes())
        candidate_receipt_value = json.loads(self.p_receipt_path.read_bytes())
        baseline_identity = identity(
            self.e_release, self.e_sha, self.e_archive_sha, "122", "1", baseline_receipt,
        )
        candidate_identity = identity(
            self.p_release, self.p_sha, self.p_archive_sha, "123", "2", candidate_receipt_value,
        )
        if not schema2_e:
            value = {
                "schema_version": 1,
                "kind": "platform-candidate-baseline-compatibility",
                "status": "passed",
                "baseline": baseline_identity,
                "candidate": candidate_identity,
                "alembic": {
                    "baseline_head": "head_a", "candidate_head": "head_a",
                    "baseline_revisions_sha256": "7" * 64,
                    "candidate_revisions_sha256": "7" * 64,
                    "revision_count": 1,
                },
                "checks": dict(input_guard.BASELINE_COMPATIBILITY_CHECKS),
            }
        else:
            runtime = {
                "schema_version": 1,
                "kind": "platform-candidate-baseline-runtime-compatibility",
                "status": "passed",
                "workflow_run_id": "123",
                "workflow_run_attempt": "2",
                "job_id": "baseline-candidate-acceptance",
                "database_name": "platformdb_test",
                "database_schema": "platform",
                "database_oid": self.database_oid,
                "postgres_service_id_sha256": self.postgres_service_id_sha256,
                "database_binding_sha256": self.database_binding_sha256,
                "baseline_acceptance_receipt_sha256": self.e_receipt_sha,
                "baseline_source_sha": self.e_sha,
                "baseline_archive_sha256": self.e_archive_sha,
                "baseline_head": "20261115_0056",
                "pre_migration_head": "20261115_0056",
                "candidate_source_sha": self.p_sha,
                "candidate_archive_sha256": self.p_archive_sha,
                "candidate_head": "20261220_0057",
                "post_migration_head": "20261220_0057",
                "candidate_migration_receipt_sha256": "1" * 64,
                "post_migration_acceptance_receipt_sha256": self.p_receipt_sha,
                "journey_report_sha256": "2" * 64,
                "cleanup_receipt_sha256": "3" * 64,
                "journeys": list(candidate_receipt.EXPECTED_JOURNEYS),
                "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
            }
            value = {
                "schema_version": 2,
                "kind": "platform-candidate-baseline-compatibility",
                "status": "passed",
                "baseline": baseline_identity,
                "candidate": candidate_identity,
                "alembic": {
                    "baseline_head": "20261115_0056", "candidate_head": "20261220_0057",
                    "baseline_revisions_sha256": "7" * 64,
                    "candidate_revisions_sha256": "8" * 64,
                    "revision_count": 56,
                    "candidate_revision_count": 57,
                    "added_revision": {
                        "revision": "20261220_0057", "down_revision": ["20261115_0056"],
                        "path": "alembic/versions/20261220_0057_tournament_participation_bans_and_audit_actor_kind.py",
                        "sha256": "9" * 64,
                    },
                },
                "runtime_proof_sha256": hashlib.sha256(_json_bytes(runtime)).hexdigest(),
                "runtime": runtime,
                "checks": dict(candidate_receipt.COMPATIBILITY_V2_CHECKS),
            }
        raw = _json_bytes(value)
        if schema2_e:
            input_guard.validate_baseline_compatibility_receipt(
                value, hashlib.sha256(raw).hexdigest(),
                baseline_archive=value["baseline"], candidate_archive=value["candidate"],
                baseline_acceptance_receipt=baseline_receipt,
                baseline_acceptance_receipt_sha256=self.e_receipt_sha,
                candidate_acceptance_receipt=candidate_receipt_value,
            )
        else:
            input_guard.validate_baseline_compatibility_receipt(
                value, hashlib.sha256(raw).hexdigest(),
                baseline_archive=value["baseline"], candidate_archive=value["candidate"],
            )
        digest = hashlib.sha256(raw).hexdigest()
        path = self.shared / "baseline-compatibility" / self.e_slug / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)
        return path, digest

    def _transaction(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/usr/bin/python3", "-I", str(self.tools / "platform_release_transaction.py"), *args],
            text=True, capture_output=True, timeout=10, check=False,
        )

    def _phase(self, expected: str, phase: str) -> None:
        result = self._transaction("phase", "--state", str(self.state), "--expected", expected, "--phase", phase)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _create_failed_forward_install(self) -> None:
        rollback = self.p_release / ".rollback"
        rollback.mkdir()
        freeze = self.p_release / "requirements-platform.freeze.txt"
        freeze.write_text("pip==fixture\n", encoding="ascii")
        freeze.chmod(0o444)
        for name, value in (
            ("previous-release", f"{self.e_release}\n"),
            ("venv-transition", "unchanged\n"),
            ("shared-freeze.sha256", hashlib.sha256(freeze.read_bytes()).hexdigest() + "\n"),
        ):
            path = rollback / name
            path.write_text(value, encoding="ascii")
            path.chmod(0o600)
        shared_venv = self.shared / "venv"
        (shared_venv / "bin").mkdir(parents=True)
        (shared_venv / "bin/python").symlink_to("/usr/bin/python3.12")

        result = self._transaction(
            "create", "--state", str(self.state), "--operation", "install",
            "--app-dir", str(self.app), "--current-before", str(self.e_release),
            "--previous-before", str(self.f_release),
            "--candidate-release", str(self.p_release), "--shared-venv", str(shared_venv),
            "--peer", str(self.shared / f".venv-install-{self.p_slug}.0000"),
            "--snapshot", str(rollback / "shared-venv-before-install"), "--transition", "none",
        )
        if result.returncode != 0:
            try:
                transaction.create_record(
                    self.state, operation="install", app_dir=self.app,
                    current_before=str(self.e_release), previous_before=str(self.f_release),
                    candidate_release=self.p_release, shared_venv=shared_venv,
                    peer=self.shared / f".venv-install-{self.p_slug}.0000",
                    snapshot=rollback / "shared-venv-before-install", transition="none",
                    remove_env_on_recovery=False,
                )
            except Exception as exc:
                self.fail(result.stdout + result.stderr + " direct API: " + repr(exc))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + f" phase={transaction._load_record(self.state)['phase']}")
        for expected, phase in (("prepared", "venv-transitioned"), ("venv-transitioned", "staged")):
            result = self._transaction("phase", "--state", str(self.state), "--expected", expected, "--phase", phase)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._transaction(
            "record-services", "--state", str(self.state),
            "--service-state", "deadlock-api=active", "--service-state", "deadlock-worker=active",
            "--service-state", "deadlock-web=active", "--timer-active-before", "active",
            "--service-enabled", "deadlock-api=enabled", "--service-enabled", "deadlock-worker=enabled",
            "--service-enabled", "deadlock-web=enabled", "--timer-enabled-before", "enabled",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for expected, phase in (("staged", "migration-pending"), ("migration-pending", "migration-applied")):
            result = self._transaction("phase", "--state", str(self.state), "--expected", expected, "--phase", phase)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # The failed-install journal carries the actual target and baseline CI
        # identities plus the exact E→P compatibility digest from the hosted proof.
        record = transaction._load_record(self.state)
        record.update({
            "candidate_source_sha": self.p_sha,
            "candidate_artifact_sha256": self.p_archive_sha,
            "candidate_ci_receipt_sha256": self.p_receipt_sha,
            "baseline_ci_receipt_sha256": self.e_receipt_sha,
            "baseline_compatibility_receipt_sha256": self.compatibility_sha,
        })
        fixture_vhost = self.shared / ".fixture-nginx-vhost"
        fixture_snippet = self.shared / ".fixture-nginx-snippet"
        fixture_vhost.write_text("fixture maintenance vhost\n", encoding="ascii")
        fixture_vhost.chmod(0o644)
        fixture_snippet.write_bytes(public_gate.PUBLIC_GATE_CLOSED_BYTES)
        fixture_snippet.chmod(0o644)
        vhost_info = fixture_vhost.stat()
        close_time = 1_800_000_000_000_000_000
        close_intent = {
            "schema_version": public_gate.RECEIPT_SCHEMA,
            "state": "closing",
            "operation": "install",
            "operation_id": "a" * 32,
            "app_dir": str(self.app),
            "current_before": str(self.e_release),
            "previous_before": str(self.f_release),
            "candidate_release": str(self.p_release),
            "candidate_source_sha": self.p_sha,
            "candidate_artifact_sha256": self.p_archive_sha,
            "candidate_ci_receipt_sha256": self.p_receipt_sha,
            "baseline_ci_receipt_sha256": self.e_receipt_sha,
            "baseline_compatibility_receipt_sha256": self.compatibility_sha,
            "prior_open_receipt_sha256": None,
            "quiesce_state_sha256": "d" * 64,
            "vhost_path": str(fixture_vhost),
            "vhost_before": {
                "sha256": hashlib.sha256(fixture_vhost.read_bytes()).hexdigest(),
                "device": vhost_info.st_dev,
                "inode": vhost_info.st_ino,
                "mode": 0o644,
                "owner": vhost_info.st_uid,
            },
            "gate_snippet_before": public_gate._file_identity(fixture_snippet),
            "maintenance_sha256": "e" * 64,
            "nginx_master_pid": 101,
            "old_workers": [],
            "drain_timeout_seconds": 120,
            "created_unix_ns": close_time - 1,
        }
        gate = {
            **close_intent,
            "state": "closed",
            "closed_unix_ns": close_time,
            "closed_receipt_sha256": hashlib.sha256(public_gate._json_bytes(close_intent)).hexdigest(),
            "maintenance_vhost_identity": public_gate._file_identity(fixture_vhost),
            "gate_snippet_current_identity": public_gate._file_identity(fixture_snippet),
            "nginx_generation_stop_proof": {
                "unit": "nginx.service",
                "unit_sha256": "b" * 64,
                "old_master_pid": 99,
                "stopped_control_group": "/system.slice/nginx.service",
                "generation_absent": True,
                "listeners_absent": [80, 443, 8443],
                "new_master_pid": 101,
                "verified_unix_ns": close_time,
            },
        }
        gate_path = self.shared / ".release-public-gate.json"
        gate_raw = _json_bytes(gate)
        gate_path.write_bytes(gate_raw)
        gate_path.chmod(0o600)
        self.assertEqual(public_gate._load_receipt(gate_path), gate)
        record["public_gate_operation_id"] = gate["operation_id"]
        record["public_gate_receipt_sha256"] = hashlib.sha256(gate_raw).hexdigest()
        record["public_gate_quiesce_sha256"] = "d" * 64
        transaction._write_record(self.state, transaction._record_for_write(record), creating=False)
        pointer_steps = (
            ("switch-pointer", "--state", str(self.state), "--name", "previous", "--target", str(self.e_release)),
        )
        for args in pointer_steps:
            result = self._transaction(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for expected, phase in (
            ("migration-applied", "previous-switched"),
        ):
            result = self._transaction("phase", "--state", str(self.state), "--expected", expected, "--phase", phase)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for args in (("switch-pointer", "--state", str(self.state), "--name", "current", "--target", str(self.p_release)),):
            result = self._transaction(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for expected, phase in (
            ("previous-switched", "current-switched"),
            ("current-switched", "pointers-switched"),
            ("pointers-switched", "activation-pending"),
            ("activation-pending", "services-restarted"),
            ("services-restarted", "nginx-pending"),
        ):
            result = self._transaction("phase", "--state", str(self.state), "--expected", expected, "--phase", phase)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._transaction(
            "authorize-recovery", "--state", str(self.state), "--confirm", "MIGRATION_NOT_REVERSED",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_failed_install_rollback_binds_exact_e_receipt_and_preserves_p_lineage(self) -> None:
        result = self._transaction("create-rollback-from-install", "--state", str(self.state), "--app-dir", str(self.app))
        if result.returncode != 0:
            diagnostics: list[str] = []
            try:
                isolated_transaction = runpy.run_path(str(self.tools / "platform_release_transaction.py"))
                validate = isolated_transaction["_validate_record"]
                def diagnose(state: Path, candidate_record: dict[str, object]) -> dict[str, object]:
                    expected = set(isolated_transaction["RECORD_KEYS"])
                    diagnostics.append(
                        f"missing={sorted(expected - set(candidate_record))}; extra={sorted(set(candidate_record) - expected)}"
                    )
                    return validate(state, candidate_record)
                isolated_transaction["create_rollback_from_install"].__globals__["_validate_record"] = diagnose
                isolated_transaction["create_rollback_from_install"](self.state, app_dir=self.app)
            except Exception as exc:
                self.fail(result.stdout + result.stderr + " direct API: " + repr(exc) + " " + ";".join(diagnostics))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        record = transaction._load_record(self.state)
        self.assertEqual(record["operation"], "rollback")
        self.assertEqual(record["phase"], "prepared")
        self.assertEqual(record["candidate_release"], str(self.p_release))
        self.assertEqual(record["candidate_ci_receipt_sha256"], self.p_receipt_sha)
        self.assertEqual(record["baseline_ci_receipt_sha256"], self.e_receipt_sha)
        self.assertEqual(record["public_gate_target_release"], str(self.e_release))
        self.assertEqual(record["public_gate_target_source_sha"], self.e_sha)
        self.assertEqual(record["public_gate_target_artifact_sha256"], self.e_archive_sha)
        self.assertEqual(record["public_gate_target_ci_receipt_sha256"], self.e_receipt_sha)
        self.assertEqual((self.app / "current").resolve(), self.p_release)
        self.assertEqual((self.app / "previous").resolve(), self.e_release)
        evidence = self.shared / "forward-release-evidence" / f"{record['forward_install_journal_sha256']}.json"
        self.assertTrue(evidence.is_file())
        self.assertEqual(hashlib.sha256(evidence.read_bytes()).hexdigest(), record["forward_install_journal_sha256"])
        self._exercise_rollback_gate_to_e_open(record)

    def test_saved_e_p_compatibility_rejects_database_binding_from_another_runtime(self) -> None:
        record = transaction._load_record(self.state)
        raw = self.compatibility_path.read_bytes()
        compatibility = json.loads(raw)
        runtime = compatibility["runtime"]
        runtime["database_oid"] = self.database_oid + 1
        runtime["database_binding_sha256"] = candidate_baseline.compute_database_binding_sha256(
            workflow_run_id=runtime["workflow_run_id"],
            workflow_run_attempt=runtime["workflow_run_attempt"],
            job_id=runtime["job_id"],
            postgres_service_id_sha256=runtime["postgres_service_id_sha256"],
            database_name=runtime["database_name"],
            database_schema=runtime["database_schema"],
            database_oid=runtime["database_oid"],
        )
        compatibility["runtime_proof_sha256"] = hashlib.sha256(_json_bytes(runtime)).hexdigest()
        altered_raw = _json_bytes(compatibility)
        altered_digest = hashlib.sha256(altered_raw).hexdigest()
        altered_path = (
            self.shared / "baseline-compatibility" / self.e_slug / f"{altered_digest}.json"
        )
        altered_path.write_bytes(altered_raw)
        altered_path.chmod(0o600)
        record["baseline_compatibility_receipt_sha256"] = altered_digest

        with self.assertRaisesRegex(transaction.TransactionError, "saved baseline compatibility receipt is invalid"):
            transaction._verify_saved_baseline_authority(record, self.app)

    def test_transaction_receipt_schema_two_is_limited_to_explicit_e_baseline_role(self) -> None:
        helpers = transaction._candidate_receipt_helpers(self.app)
        with self.assertRaisesRegex(transaction.TransactionError, "content is invalid"):
            transaction._candidate_acceptance_identity(
                helpers, self.app, self.e_release, self.e_receipt_sha,
            )
        _baseline_raw, baseline = transaction._candidate_acceptance_identity(
            helpers, self.app, self.e_release, self.e_receipt_sha,
            allow_database_binding=True,
        )
        self.assertEqual(baseline["schema_version"], 2)
        self.assertEqual(baseline["database_oid"], self.database_oid)

        invalid_baseline = json.loads(self.e_receipt_path.read_bytes())
        invalid_baseline["database_oid"] = True
        invalid_raw = _json_bytes(invalid_baseline)
        invalid_digest = hashlib.sha256(invalid_raw).hexdigest()
        invalid_path = (
            self.shared / "candidate-acceptance" / self.e_slug / f"{invalid_digest}.json"
        )
        invalid_path.write_bytes(invalid_raw)
        invalid_path.chmod(0o600)
        with self.assertRaisesRegex(transaction.TransactionError, "content is invalid"):
            transaction._candidate_acceptance_identity(
                helpers, self.app, self.e_release, invalid_digest,
                allow_database_binding=True,
            )

        candidate_value = json.loads(self.p_receipt_path.read_bytes())
        candidate_value.update({
            "schema_version": 2,
            "database_oid": self.database_oid,
            "database_binding_sha256": self.database_binding_sha256,
        })
        candidate_raw = _json_bytes(candidate_value)
        candidate_digest = hashlib.sha256(candidate_raw).hexdigest()
        candidate_path = (
            self.shared / "candidate-acceptance" / self.p_slug / f"{candidate_digest}.json"
        )
        candidate_path.write_bytes(candidate_raw)
        candidate_path.chmod(0o600)
        with self.assertRaisesRegex(transaction.TransactionError, "content is invalid"):
            transaction._candidate_acceptance_identity(
                helpers, self.app, self.p_release, candidate_digest,
            )

    def _reset_to_authorized_pre_switch_install(self, *, changed_venv: bool) -> tuple[dict[str, object], tuple[int, int]]:
        """Model an authorized pre-pointer failure while preserving exact venv identities."""
        current = self.app / "current"
        previous = self.app / "previous"
        previous.unlink()
        current.unlink()
        current.symlink_to(self.e_release)
        previous.symlink_to(self.f_release)
        original_venv = self.shared / "venv"
        original_identity = transaction._identity(transaction._safe_directory(original_venv, label="fixture venv"))
        record = transaction._load_record(self.state)
        record["phase"] = "recovery-authorized"
        record["recovery_authorized_from_phase"] = "migration-applied"

        if changed_venv:
            peer = self.shared / f".venv-install-{self.p_slug}.0000"
            snapshot = self.p_release / ".rollback" / "shared-venv-before-install"
            peer.mkdir()
            (peer / "bin").mkdir()
            (peer / "bin" / "python").symlink_to("/usr/bin/python3.12")
            peer_identity = transaction._identity(transaction._safe_directory(peer, label="fixture candidate venv"))
            record["transition"] = "exchange"
            record["peer"] = str(peer)
            record["snapshot"] = str(snapshot)
            record["shared_before"] = original_identity
            record["peer_before"] = peer_identity
            transaction._rename_exchange(original_venv, peer)
            peer.rename(snapshot)

        transaction._write_record(self.state, transaction._record_for_write(record), creating=False)
        return record, (original_identity["dev"], original_identity["ino"])

    def test_pre_switch_restore_reuses_unchanged_e_venv_without_snapshot(self) -> None:
        _record, e_venv_identity = self._reset_to_authorized_pre_switch_install(changed_venv=False)
        snapshot = self.p_release / ".rollback" / "shared-venv-before-install-snapshot"
        self.assertFalse(snapshot.exists())

        result = self._transaction(
            "restore-current-from-install", "--state", str(self.state), "--app-dir", str(self.app),
            "--systemd-state", str(self.shared / ".release-systemd-state.json"),
            "--systemctl", "/usr/bin/systemctl",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "baseline-current-restore-pending")
        self.assertEqual((self.shared / "venv").stat().st_ino, e_venv_identity[1])
        self.assertFalse(snapshot.exists())
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.f_release)

    def test_pre_switch_restore_uses_exact_saved_e_venv_identity_and_rejects_missing_snapshot(self) -> None:
        record, e_venv_identity = self._reset_to_authorized_pre_switch_install(changed_venv=True)
        snapshot = Path(str(record["snapshot"]))
        self.assertTrue(snapshot.is_dir())
        result = self._transaction(
            "restore-current-from-install", "--state", str(self.state), "--app-dir", str(self.app),
            "--systemd-state", str(self.shared / ".release-systemd-state.json"),
            "--systemctl", "/usr/bin/systemctl",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.shared / "venv").stat().st_ino, e_venv_identity[1])
        self.assertTrue(snapshot.exists(), "forward candidate venv remains retained as exact snapshot evidence")

        # A fresh fixture with the same post-exchange identities but no exact
        # E snapshot must fail before replacing the live shared venv.
        self.tearDown()
        self.setUp()
        missing_record, _ = self._reset_to_authorized_pre_switch_install(changed_venv=True)
        missing_snapshot = Path(str(missing_record["snapshot"]))
        missing_snapshot.rename(self.root / "detached-e-venv-snapshot")
        live_candidate_identity = (self.shared / "venv").stat().st_ino
        refused = self._transaction(
            "restore-current-from-install", "--state", str(self.state), "--app-dir", str(self.app),
            "--systemd-state", str(self.shared / ".release-systemd-state.json"),
            "--systemctl", "/usr/bin/systemctl",
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("RELEASE_TRANSACTION schema=1 status=failed class=transaction", refused.stderr)
        isolated = runpy.run_path(str(self.tools / "platform_release_transaction.py"))
        with self.assertRaisesRegex(isolated["TransactionError"], "original shared venv identity is missing"):
            isolated["restore_current_from_install"](
                self.state, app_dir=self.app,
                systemd_state=self.shared / ".release-systemd-state.json",
                systemctl="/usr/bin/systemctl",
            )
        self.assertEqual((self.shared / "venv").stat().st_ino, live_candidate_identity)
        self.assertEqual(transaction._load_record(self.state)["phase"], "recovery-authorized")

    def _prepare_actual_rollback_shell(
        self, *, cache_purge_fail_once_marker: Path | None = None
    ) -> tuple[Path, Path]:
        # This is a temp copy of the immutable C helper. Redirect the single
        # hard-coded systemctl identity assertion to the injected absolute
        # fake path; no production switch or shared host binary is changed.
        transaction_copy = self.tools / "platform_release_transaction.py"
        transaction_source = transaction_copy.read_text(encoding="utf-8").replace(
            'if systemctl != "/usr/bin/systemctl":',
            'if not Path(systemctl).is_absolute():',
            1,
        )
        transaction_source = transaction_source.replace(
            '    record["phase"] = phase\n    _write_record(state, _record_for_write(record), creating=False)\n',
            '    record["phase"] = phase\n    _write_record(state, _record_for_write(record), creating=False)\n'
            '    if phase == "nginx-applied" and os.environ.get("PLATFORM_TEST_CRASH_AFTER_NGINX_APPLIED") == "1":\n'
            '        raise TransactionError("simulated crash after opened rollback phase persisted")\n',
            1,
        )
        if cache_purge_fail_once_marker is not None:
            purge_dispatch = (
                '        elif args.command == "purge-legacy-profile-access-cache":\n'
                '            purge_legacy_profile_access_cache(args.state)\n'
            )
            injected_dispatch = (
                '        elif args.command == "purge-legacy-profile-access-cache":\n'
                f'            failure_marker = Path({str(cache_purge_fail_once_marker)!r})\n'
                '            if not failure_marker.exists():\n'
                '                failure_marker.write_text("reached\\n", encoding="ascii")\n'
                '                raise TransactionError("injected one-shot cache purge failure")\n'
                '            purge_legacy_profile_access_cache(args.state)\n'
            )
            self.assertEqual(transaction_source.count(purge_dispatch), 1)
            transaction_source = transaction_source.replace(
                purge_dispatch, injected_dispatch, 1
            )
        transaction_copy.write_text(transaction_source, encoding="utf-8")
        helper_paths = (
            "tools/platform_install_systemd_units.sh", "tools/platform_install_nginx.py",
            "tools/platform_deploy_smoke.py", "tools/platform_live_qa_runtime_install.py",
            "tools/platform_install_logging.sh", "tools/platform_prepare_service_user.sh",
            "tools/platform_render_service_envs.py", "tools/platform_deploy_smoke_impl.py",
            "tools/platform_nginx_public_gate.py",
            "tools/platform_safe_env_exec.py", "tools/platform_release_restore_runtime.sh",
            "tools/platform_release_systemd_state.py", "tools/platform_release_transaction.py",
            "tools/platform_release_lock.sh",
        )
        for release in (self.e_release, self.p_release):
            tools_dir = release / "tools"
            tools_dir.mkdir(exist_ok=True)
            for relative in helper_paths:
                shutil.copy2(TOOLS_ROOT / Path(relative).name, tools_dir / Path(relative).name)
            (tools_dir / "platform_release_recovery_shim.sh").write_bytes(
                (TOOLS_ROOT / "platform_release_recovery_shim.sh").read_bytes()
            )
            (tools_dir / "platform_release_recovery_shim.sh").chmod(0o555)
        shutil.copy2(TOOLS_ROOT / "platform_release_recovery_shim.sh", self.tools / "platform_release_recovery_shim.sh")

        # Keep the actual purge transaction and interpreter, but make the
        # release-owned async cache adapter a no-op so no Redis connection is
        # possible in this isolated test.
        adapter = self.p_release / "apps/platform_api/app/services/tournament_profile_access.py"
        adapter.parent.mkdir(parents=True)
        adapter.write_text(
            "import os\n"
            "async def purge_legacy_profile_access_cache():\n"
            "    if os.environ.get('PLATFORM_TEST_FAIL_CACHE_PURGE') == '1':\n"
            "        raise RuntimeError('injected isolated cache purge failure')\n"
            "    return 0\n",
            encoding="ascii",
        )
        adapter.chmod(0o444)

        # The rollback shell compares the live environment's freeze against
        # the release-bound freeze. Capture that exact read-only result here.
        freeze = subprocess.run(
            ["/usr/bin/python3.12", "-I", "-m", "pip", "freeze", "--all"],
            text=True, capture_output=True, timeout=20, check=True,
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "PIP_CONFIG_FILE": "/dev/null",
                 "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_INDEX": "1"},
        ).stdout
        freeze = "".join(sorted(line for line in freeze.splitlines(keepends=True) if line.strip()))
        freeze_path = self.p_release / "requirements-platform.freeze.txt"
        freeze_path.write_text(freeze, encoding="utf-8")
        freeze_path.chmod(0o444)
        rollback_dir = self.p_release / ".rollback"
        (rollback_dir / "shared-freeze.sha256").write_text(
            hashlib.sha256(freeze_path.read_bytes()).hexdigest() + "\n", encoding="ascii"
        )
        (rollback_dir / "shared-freeze.sha256").chmod(0o600)
        baseline_rollback = self.e_release / ".rollback"
        baseline_rollback.mkdir(exist_ok=True)
        for name, value in (
            ("previous-release", f"{self.f_release}\n"),
            ("venv-transition", "unchanged\n"),
            ("shared-freeze.sha256", hashlib.sha256(freeze_path.read_bytes()).hexdigest() + "\n"),
        ):
            path = baseline_rollback / name
            path.write_text(value, encoding="ascii")
            path.chmod(0o600)
        baseline_freeze = self.e_release / "requirements-platform.freeze.txt"
        baseline_freeze.write_bytes(freeze_path.read_bytes())
        baseline_freeze.chmod(0o444)
        baseline_static = self.e_release / "apps/platform_web/.next/static/chunks"
        baseline_static.mkdir(parents=True)
        (baseline_static / "fixture.js").write_text("window.fixture = true;\n", encoding="ascii")
        (baseline_static / "fixture.js").chmod(0o444)

        # All helper calls in this shell copy remain inside the test process.
        systemctl_state = self.root / "fake-systemd-state.json"
        systemctl_enabled = self.root / "fake-systemd-enabled.json"
        systemctl_generation = self.root / "fake-systemd-generation.txt"
        systemctl_log = self.root / "fake-systemd.log"
        owned = ["deadlock-api", "deadlock-worker", "deadlock-web", "deadlock-cloudflare-ips.timer"]
        systemctl_state.write_text(json.dumps({unit: "active" for unit in owned}), encoding="ascii")
        systemctl_enabled.write_text(json.dumps({unit: "enabled" for unit in owned}), encoding="ascii")
        systemctl_generation.write_text("0\n", encoding="ascii")
        systemctl_log.write_text("", encoding="ascii")
        systemctl = self.root / "fake-systemctl"
        systemctl.write_text(textwrap.dedent(f"""\
            #!/usr/bin/python3
            import json, sys
            from pathlib import Path
            state_path = Path({str(systemctl_state)!r})
            enabled_path = Path({str(systemctl_enabled)!r})
            generation_path = Path({str(systemctl_generation)!r})
            log_path = Path({str(systemctl_log)!r})
            states = json.loads(state_path.read_text())
            enabled = json.loads(enabled_path.read_text())
            argv = sys.argv[1:]
            action = argv[0] if argv else ""
            units = [v for v in argv[1:] if not v.startswith("-")]
            def key(unit, values):
                return unit if unit in values else unit.removesuffix(".service")
            def log():
                with log_path.open("a") as stream: stream.write(" ".join(argv) + "\\n")
            if action in {{"is-active", "is-enabled"}}:
                log()
                values = states if action == "is-active" else enabled
                value = values.get(key(units[0], values), "inactive" if action == "is-active" else "disabled")
                print(value)
                raise SystemExit(0 if value in {{"active", "enabled", "static"}} else (3 if value == "inactive" else 1))
            if action in {{"enable", "disable", "start", "stop", "restart"}}:
                log()
                target = "enabled" if action == "enable" else "disabled"
                if action in {{"enable", "disable"}}:
                    for unit in units: enabled[key(unit, enabled)] = target
                    enabled_path.write_text(json.dumps(enabled))
                else:
                    for unit in units: states[key(unit, states)] = "inactive" if action == "stop" else "active"
                    state_path.write_text(json.dumps(states))
                    if action in {{"start", "restart"}}:
                        generation_path.write_text(str(int(generation_path.read_text()) + 1) + "\\n")
                raise SystemExit(0)
            raise SystemExit(0)
        """), encoding="ascii")
        systemctl.chmod(0o755)

        # Fake only Nginx's privileged service boundary. The controller still
        # runs the real rollback shell, transaction CLI, and stage/host proof
        # receipt validators.
        gate_tool = self.tools / "platform_nginx_public_gate.py"
        gate_tool.write_text(textwrap.dedent("""\
            import hashlib, importlib.util, json, os, sys, time
            from pathlib import Path
            with Path(__file__).with_suffix(".events").open("a") as events:
                events.write(" ".join(sys.argv[1:]) + "\\n")
            command, *rest = sys.argv[1:]
            opts = {}
            i = 0
            while i < len(rest):
                key = rest[i]
                if key.startswith("--") and i + 1 < len(rest): opts[key] = rest[i + 1]; i += 2
                else: i += 1
            app = Path(opts.get("--app-dir", ""))
            shared = app / "shared"
            gate_spec = importlib.util.spec_from_file_location("fixture_real_gate", "GATE_SOURCE_PATH")
            gate_module = importlib.util.module_from_spec(gate_spec)
            gate_spec.loader.exec_module(gate_module)
            def load_gate_receipt(path):
                try:
                    return gate_module._load_receipt(path)
                except Exception as exc:
                    try:
                        value = json.loads(path.read_bytes())
                        required = {
                            "schema_version", "state", "operation", "operation_id", "app_dir",
                            "current_before", "previous_before", "candidate_release", "candidate_source_sha",
                            "candidate_artifact_sha256", "candidate_ci_receipt_sha256", "baseline_ci_receipt_sha256",
                            "baseline_compatibility_receipt_sha256", "prior_open_receipt_sha256",
                            "quiesce_state_sha256", "vhost_path", "vhost_before", "gate_snippet_before",
                            "maintenance_sha256", "nginx_master_pid", "old_workers", "drain_timeout_seconds",
                            "created_unix_ns",
                        }
                        state_fields = {
                            "closed": {"closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
                                "gate_snippet_current_identity", "nginx_generation_stop_proof"},
                            "opened": {"closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
                                "gate_snippet_current_identity", "nginx_generation_stop_proof", "opened_unix_ns",
                                "candidate_vhost_identity", "gate_snippet_open_identity", "candidate_host_proof_sha256",
                                "closing_intent_sha256"},
                        }
                        state = value.get("state")
                        missing = sorted(required - set(value))
                        extra = sorted(set(value) - required - state_fields.get(state, set()))
                        details = f"state={state!r} schema={value.get('schema_version')!r} missing={missing} extra={extra}"
                    except Exception as detail_error:
                        details = f"receipt_fields_unavailable={type(detail_error).__name__}"
                    raise SystemExit(f"fixture receipt rejected: {details}; error={type(exc).__name__}") from exc

            fixture_vhost = shared / ".fixture-nginx-vhost"
            fixture_snippet = shared / ".fixture-nginx-snippet"
            fixture_vhost.write_text("fixture maintenance vhost\\n", encoding="ascii")
            fixture_vhost.chmod(0o644)
            if not fixture_snippet.exists():
                fixture_snippet.write_bytes(gate_module.PUBLIC_GATE_CLOSED_BYTES)
                fixture_snippet.chmod(0o644)
            gate_module.VHOST_AVAILABLE = fixture_vhost
            gate_module.PUBLIC_GATE_SNIPPET = fixture_snippet
            state_path = Path(opts.get("--transaction-state", shared / ".release-operation.json"))
            receipt_path = Path(opts.get("--receipt", shared / ".release-public-gate.json"))
            state_raw = state_path.read_bytes()
            tx = json.loads(state_raw)
            if command == "close":
                prior_raw = receipt_path.read_bytes()
                prior_gate = load_gate_receipt(receipt_path)
                if (
                    prior_gate.get("state") == "closed"
                    and prior_gate.get("operation") == "rollback"
                    and prior_gate.get("operation_id") == tx.get("operation_id")
                ):
                    if (
                        prior_gate.get("app_dir") != str(app)
                        or prior_gate.get("candidate_release") != tx.get("public_gate_target_release")
                        or prior_gate.get("candidate_source_sha") != tx.get("public_gate_target_source_sha")
                        or prior_gate.get("candidate_artifact_sha256") != tx.get("public_gate_target_artifact_sha256")
                        or prior_gate.get("candidate_ci_receipt_sha256") != tx.get("public_gate_target_ci_receipt_sha256")
                        or prior_gate.get("baseline_ci_receipt_sha256") != tx.get("baseline_ci_receipt_sha256")
                        or prior_gate.get("baseline_compatibility_receipt_sha256") != tx.get("baseline_compatibility_receipt_sha256")
                        or prior_gate.get("current_before") != tx.get("current_before")
                        or prior_gate.get("previous_before") != tx.get("previous_before")
                        or prior_gate.get("current_before") != opts.get("--expected-current")
                        or prior_gate.get("previous_before") != opts.get("--expected-previous")
                        or prior_gate.get("candidate_release") != opts.get("--candidate-release")
                        or (str((app / "current").resolve()) if (app / "current").exists() else None)
                            != tx.get("current_before")
                        or (str((app / "previous").resolve()) if (app / "previous").exists() else None)
                            != tx.get("previous_before")
                        or prior_gate.get("prior_open_receipt_sha256") != tx.get("public_gate_prior_open_receipt_sha256")
                        or prior_gate.get("maintenance_vhost_identity") != gate_module._file_identity(fixture_vhost)
                    ):
                        raise SystemExit("same-operation closed receipt binding mismatch")
                    bound_receipt = tx.get("public_gate_receipt_sha256")
                    if bound_receipt is None:
                        if (
                            tx.get("public_gate_operation_id") is not None
                            or tx.get("public_gate_quiesce_sha256") is not None
                            or prior_gate.get("quiesce_state_sha256")
                                != hashlib.sha256(state_raw).hexdigest()
                        ):
                            raise SystemExit("unbound closed receipt quiesce mismatch")
                    elif (
                        bound_receipt != hashlib.sha256(prior_raw).hexdigest()
                        or tx.get("public_gate_operation_id") != prior_gate.get("operation_id")
                        or tx.get("public_gate_quiesce_sha256")
                            != prior_gate.get("quiesce_state_sha256")
                    ):
                        raise SystemExit("bound closed receipt digest mismatch")
                    if receipt_path.read_bytes() != prior_raw:
                        raise SystemExit("closed receipt changed during adoption")
                    raise SystemExit(0)
                elif (prior_gate.get("operation") == "install"
                      and prior_gate.get("state") in {"opened", "closed"}):
                    prior_digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                    if prior_gate.get("state") == "opened":
                        if prior_digest != tx.get("public_gate_prior_open_receipt_sha256"):
                            raise SystemExit(1)
                    else:
                        forward_digest = tx.get("forward_install_journal_sha256")
                        evidence_path = shared / "forward-release-evidence" / f"{forward_digest}.json"
                        try:
                            forward_raw = evidence_path.read_bytes()
                            forward = json.loads(forward_raw)
                        except (OSError, json.JSONDecodeError, TypeError):
                            raise SystemExit(1)
                        if (
                            not isinstance(forward_digest, str)
                            or hashlib.sha256(forward_raw).hexdigest() != forward_digest
                            or forward.get("operation") != "install"
                            or forward.get("recovery_authorized_from_phase") not in {
                                "activation-pending", "services-restarted", "nginx-pending",
                                "host-smoke-passed", "nginx-applied", "smoke-passed",
                                "systemd-activation-pending", "systemd-activated", "activation-committed",
                            }
                            or forward.get("public_gate_receipt_sha256") != prior_digest
                            or forward.get("public_gate_operation_id") != prior_gate.get("operation_id")
                            or prior_gate.get("candidate_release") != forward.get("candidate_release")
                            or prior_gate.get("candidate_source_sha") != forward.get("candidate_source_sha")
                            or prior_gate.get("candidate_artifact_sha256") != forward.get("candidate_artifact_sha256")
                            or prior_gate.get("candidate_ci_receipt_sha256") != forward.get("candidate_ci_receipt_sha256")
                            or prior_gate.get("baseline_ci_receipt_sha256") != forward.get("baseline_ci_receipt_sha256")
                            or prior_gate.get("baseline_compatibility_receipt_sha256") != forward.get("baseline_compatibility_receipt_sha256")
                            or prior_gate.get("quiesce_state_sha256") != forward.get("public_gate_quiesce_sha256")
                            or tx.get("current_before") != forward.get("candidate_release")
                            or tx.get("previous_before") != forward.get("current_before")
                        ):
                            raise SystemExit(1)
                        archive_dir = shared / "public-gate-receipts"
                        archive_dir.mkdir(mode=0o700, exist_ok=True)
                        archive = archive_dir / f"{prior_digest}.json"
                        if archive.exists() and archive.read_bytes() != receipt_path.read_bytes():
                            raise SystemExit(1)
                        if not archive.exists():
                            archive.write_bytes(receipt_path.read_bytes())
                            archive.chmod(0o600)
                    gate = dict(prior_gate)
                    for key in ("closed_receipt_sha256", "closing_intent_sha256", "opened_unix_ns",
                                "candidate_vhost_identity", "gate_snippet_open_identity",
                                "candidate_host_proof_sha256"):
                        gate.pop(key, None)
                    close_time = time.time_ns()
                    gate.update({
                        "schema_version": 2, "operation": "rollback",
                        "state": "closed", "operation_id": tx["operation_id"], "app_dir": str(app),
                        "candidate_release": tx["public_gate_target_release"],
                        "candidate_source_sha": tx["public_gate_target_source_sha"],
                        "candidate_artifact_sha256": tx["public_gate_target_artifact_sha256"],
                        "candidate_ci_receipt_sha256": tx["public_gate_target_ci_receipt_sha256"],
                        "baseline_ci_receipt_sha256": tx["baseline_ci_receipt_sha256"],
                        "baseline_compatibility_receipt_sha256": tx["baseline_compatibility_receipt_sha256"],
                        "prior_open_receipt_sha256": (
                            prior_digest if prior_gate.get("state") == "opened" else None
                        ),
                        "current_before": tx["current_before"], "previous_before": tx["previous_before"],
                        "quiesce_state_sha256": hashlib.sha256(state_raw).hexdigest(),
                        "vhost_path": str(fixture_vhost),
                        "vhost_before": {"sha256": hashlib.sha256(fixture_vhost.read_bytes()).hexdigest(),
                            "device": fixture_vhost.stat().st_dev, "inode": fixture_vhost.stat().st_ino,
                            "mode": 0o644, "owner": fixture_vhost.stat().st_uid},
                        "gate_snippet_before": gate_module._file_identity(fixture_snippet),
                        "maintenance_sha256": "a" * 64, "nginx_master_pid": 101, "old_workers": [],
                        "drain_timeout_seconds": 120, "created_unix_ns": close_time - 1,
                        "closed_unix_ns": close_time,
                        "maintenance_vhost_identity": gate_module._file_identity(fixture_vhost),
                        "gate_snippet_current_identity": gate_module._file_identity(fixture_snippet),
                        "nginx_generation_stop_proof": {"unit": "nginx.service", "unit_sha256": "b" * 64,
                            "old_master_pid": 101, "stopped_control_group": "/system.slice/nginx.service",
                            "generation_absent": True, "listeners_absent": [80, 443, 8443],
                            "new_master_pid": 102, "verified_unix_ns": close_time},
                    })
                    gate["closed_receipt_sha256"] = (
                        prior_digest if prior_gate.get("state") == "closed"
                        else hashlib.sha256(gate_module._json_bytes(gate)).hexdigest()
                    )
                    raw = gate_module._json_bytes(gate)
                    receipt_path.write_bytes(raw); receipt_path.chmod(0o600)
                    load_gate_receipt(receipt_path)
                else:
                    raise SystemExit(1)
            elif command == "verify-closed":
                gate = load_gate_receipt(receipt_path)
                if gate.get("state") != "closed": raise SystemExit(1)
            elif command == "stage-candidate-public":
                gate_raw = receipt_path.read_bytes(); gate = json.loads(gate_raw)
                stage = {"schema_version": 2, "kind": "platform-public-gate-stage",
                    "operation_id": gate["operation_id"], "closed_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(),
                    "candidate_release": tx["public_gate_target_release"],
                    "candidate_source_sha": tx["public_gate_target_source_sha"],
                    "candidate_artifact_sha256": tx["public_gate_target_artifact_sha256"],
                    "candidate_ci_receipt_sha256": tx["public_gate_target_ci_receipt_sha256"],
                    "candidate_vhost_sha256": "1"*64, "candidate_source_vhost_sha256": "2"*64,
                    "candidate_renderer_sha256": "3"*64, "candidate_nginx_dependencies_sha256": "4"*64,
                    "candidate_static_sha256": "5"*64, "public_listener_inventory_sha256": "6"*64,
                    "candidate_unit_config_sha256": "7"*64,
                    "candidate_unit_config_policy": "stable-config-v1"}
                path = shared / ".release-public-gate-stage.json"
                path.write_text(json.dumps(stage, sort_keys=True, separators=(",", ":"))+"\\n"); path.chmod(0o600)
            elif command == "open":
                fail_marker = os.environ.get("PLATFORM_TEST_GATE_OPEN_FAIL_MARKER")
                if fail_marker:
                    marker = Path(fail_marker)
                    if not marker.exists():
                        marker.write_text("failed once", encoding="ascii")
                        raise SystemExit(1)
                gate_raw = receipt_path.read_bytes()
                gate = load_gate_receipt(receipt_path)
                host_proof_digest = tx.get("candidate_host_receipt_sha256")
                if not isinstance(host_proof_digest, str): raise SystemExit(1)
                if gate.get("state") == "opened":
                    if (
                        fixture_snippet.read_bytes() != gate_module.PUBLIC_GATE_OPEN_BYTES
                        or gate.get("operation_id") != tx.get("public_gate_operation_id")
                        or gate.get("candidate_release") != tx.get("public_gate_target_release")
                        or gate.get("candidate_source_sha") != tx.get("public_gate_target_source_sha")
                        or gate.get("candidate_artifact_sha256") != tx.get("public_gate_target_artifact_sha256")
                        or gate.get("candidate_ci_receipt_sha256") != tx.get("public_gate_target_ci_receipt_sha256")
                        or gate.get("candidate_host_proof_sha256") != host_proof_digest
                        or not gate_module._is_hex(gate.get("closing_intent_sha256"), (64,))
                        or not gate_module._is_hex(gate.get("closed_receipt_sha256"), (64,))
                    ):
                        raise SystemExit(1)
                    raise SystemExit(0)
                if gate.get("state") != "closed": raise SystemExit(1)
                closed_receipt_digest = hashlib.sha256(gate_raw).hexdigest()
                fixture_snippet.write_bytes(gate_module.PUBLIC_GATE_OPEN_BYTES)
                gate_module._record_opened(
                    receipt_path, gate, closed_receipt_digest, host_proof_digest,
                )
            elif command == "stage-baseline-current":
                pass
            elif command == "open-baseline-current":
                fail_marker = os.environ.get("PLATFORM_TEST_BASELINE_OPEN_FAIL_MARKER")
                if fail_marker:
                    marker = Path(fail_marker)
                    if not marker.exists():
                        marker.write_text("failed once", encoding="ascii")
                        raise SystemExit(1)
                gate = json.loads(receipt_path.read_bytes())
                proof_path = Path(opts["--candidate-pass-receipt"])
                proof_raw = proof_path.read_bytes(); proof = json.loads(proof_raw)
                gate.update({"state": "baseline-restored", "baseline_target_release": proof["baseline_release"],
                    "baseline_target_source_sha": proof["baseline_source_sha"],
                    "baseline_target_artifact_sha256": proof["baseline_artifact_sha256"],
                    "baseline_target_ci_receipt_sha256": proof["baseline_ci_receipt_sha256"],
                    "baseline_host_proof_sha256": hashlib.sha256(proof_raw).hexdigest()})
                receipt_path.write_text(json.dumps(gate, sort_keys=True, separators=(",", ":"))+"\\n"); receipt_path.chmod(0o600)
            else: raise SystemExit(2)
        """), encoding="ascii")
        gate_cli_source = gate_tool.read_text(encoding="ascii").replace(
            "GATE_SOURCE_PATH", str(TOOLS_ROOT / "platform_nginx_public_gate.py"),
        )
        gate_tool.write_text(
            "import hashlib, json, runpy\nfrom pathlib import Path\n"
            "def _validate_candidate_host_proof_contract(proof, *, allow_legacy_prior_open=False):\n"
            f"    return runpy.run_path({str(TOOLS_ROOT / 'platform_nginx_public_gate.py')!r})['_validate_candidate_host_proof_contract'](proof, allow_legacy_prior_open=allow_legacy_prior_open)\n"
            "def _static_tree_digest(candidate):\n"
            "    root = candidate / 'apps/platform_web/.next/static'\n"
            "    rows = []\n"
            "    for path in sorted(root.rglob('*')):\n"
            "        if path.is_file():\n"
            "            raw = path.read_bytes()\n"
            "            rows.append((path.relative_to(root).as_posix(), len(raw), hashlib.sha256(raw).hexdigest()))\n"
            "    encoded = (json.dumps({'files': rows}, sort_keys=True, separators=(',', ':')) + '\\n').encode('ascii')\n"
            "    return hashlib.sha256(encoded).hexdigest()\n"
            "if __name__ == '__main__':\n"
            + textwrap.indent(gate_cli_source, "    "),
            encoding="ascii",
        )

        # Runtime, host-smoke and lock adapters are deterministic temp fakes.
        runtime = self.tools / "platform_release_restore_runtime.sh"
        runtime_log = self.root / "runtime-events.log"
        runtime.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\nprintf '%s\\n' \"$*\" >> " + repr(str(runtime_log)) + "\n",
            encoding="ascii",
        )
        runtime.chmod(0o755)
        (self.tools / "platform_live_qa_runtime_install.py").write_text(
            "#!/usr/bin/python3\nimport sys\nraise SystemExit(0 if sys.argv[1:2] == ['rollback-check'] else 0)\n",
            encoding="ascii",
        )
        (self.tools / "platform_live_qa_runtime_install.py").chmod(0o555)
        host_smoke = self.tools / "platform_candidate_host_smoke.py"
        host_source = textwrap.dedent("""\
            import hashlib, json, runpy, sys
            from pathlib import Path
            args = sys.argv[1:]
            values = {}
            i = 0
            while i < len(args):
                if args[i].startswith("--"): values[args[i]] = args[i+1]; i += 2
                else: i += 1
            app = Path(values["--app-dir"]); shared = app / "shared"
            tx = json.loads(Path(values["--transaction-state"]).read_bytes())
            gate_path = Path(values["--gate-receipt"]); gate_raw = gate_path.read_bytes(); gate = json.loads(gate_raw)
            if args[:1] == ["baseline-current"]:
                import runpy
                target = Path(tx["current_before"])
                baseline_receipt_path = shared / "candidate-acceptance" / target.name / (tx["baseline_ci_receipt_sha256"] + ".json")
                baseline_receipt = json.loads(baseline_receipt_path.read_bytes())
                gate_tools = runpy.run_path("GATE_TOOLS_PATH")
                checks = {name: True for name in gate_tools["REQUIRED_BASELINE_HOST_CHECKS"]}
                proof = {"schema_version": 1, "kind": "platform-baseline-current-host-gate", "status": "passed",
                    "operation_id": gate["operation_id"], "gate_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(),
                    "transaction_sha256": hashlib.sha256(Path(values["--transaction-state"]).read_bytes()).hexdigest(),
                    "baseline_release": str(target), "baseline_source_sha": baseline_receipt["source_sha"],
                    "baseline_artifact_sha256": baseline_receipt["artifact_sha256"],
                    "baseline_ci_receipt_sha256": tx["baseline_ci_receipt_sha256"],
                    "baseline_compatibility_receipt_sha256": tx["baseline_compatibility_receipt_sha256"],
                    "candidate_ci_receipt_sha256": tx["candidate_ci_receipt_sha256"],
                    "candidate_unit_config_sha256": "7"*64, "maintenance_config_sha256": "8"*64,
                    "public_listener_inventory_sha256": "9"*64,
                    "service_main_pids": {
                        "deadlock-api.service": 100 + int(Path("PID_GENERATION_PATH").read_text()) * 3 + 1,
                        "deadlock-worker.service": 100 + int(Path("PID_GENERATION_PATH").read_text()) * 3 + 2,
                        "deadlock-web.service": 100 + int(Path("PID_GENERATION_PATH").read_text()) * 3 + 3,
                    },
                    "checks": checks, "baseline_static_sha256": gate_tools["_static_tree_digest"](target),
                    "baseline_timer_active": "active" if tx["timer_active_before"] else "inactive",
                    "baseline_timer_enabled": tx["timer_enabled_before"]}
                output = Path(values["--output"]); output.write_text(json.dumps(proof, sort_keys=True, separators=(",", ":"))+"\\n"); output.chmod(0o600)
                raise SystemExit(0)
            stage_path = shared / ".release-public-gate-stage.json"; stage_raw = stage_path.read_bytes(); stage = json.loads(stage_raw)
            gate_tools = runpy.run_path("GATE_TOOLS_PATH")
            preopen = {"schema_version": 1, "kind": "platform-candidate-preopen-deploy-smoke", "status": "passed",
                "operation_id": gate["operation_id"], "candidate_release": tx["public_gate_target_release"],
                "candidate_source_sha": tx["public_gate_target_source_sha"],
                "candidate_artifact_sha256": tx["public_gate_target_artifact_sha256"],
                "candidate_ci_receipt_sha256": tx["public_gate_target_ci_receipt_sha256"],
                "expected_csp_mode": "enforce", "check_set_version": gate_tools["PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION"],
                "check_ids": list(gate_tools["PREOPEN_DEPLOY_SMOKE_CHECKS"]),
                "checks": {name: True for name in gate_tools["PREOPEN_DEPLOY_SMOKE_CHECKS"]}, "result_sha256": "a"*64,
                "private_edge": {"scheme": "https", "host": "old-sparky.com", "connect_address": "127.0.0.1",
                    "port": 8443, "tls_server_name": "old-sparky.com", "certificate_sha256": "b"*64,
                    "readiness_policy_sha256": "c"*64}}
            proof = {"schema_version": 3, "kind": "platform-candidate-host-gate", "status": "passed",
                "operation_id": gate["operation_id"], "gate_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(),
                "candidate_release": tx["public_gate_target_release"], "candidate_source_sha": tx["public_gate_target_source_sha"],
                "candidate_artifact_sha256": tx["public_gate_target_artifact_sha256"],
                "candidate_ci_receipt_sha256": tx["public_gate_target_ci_receipt_sha256"],
                "current_before": tx["current_before"], "previous_before": tx["previous_before"],
                "checks": {name: True for name in gate_tools["REQUIRED_HOST_CHECKS"]},
                "public_gate_stage_receipt_sha256": hashlib.sha256(stage_raw).hexdigest(),
                "baseline_ci_receipt_sha256": tx["baseline_ci_receipt_sha256"],
                "baseline_compatibility_receipt_sha256": tx["baseline_compatibility_receipt_sha256"],
                "preopen_deploy_smoke": preopen,
                "preopen_deploy_smoke_sha256": hashlib.sha256((json.dumps(preopen, sort_keys=True, separators=(",", ":"))+"\\n").encode()).hexdigest(),
                "candidate_vhost_sha256": stage["candidate_vhost_sha256"],
                "candidate_source_vhost_sha256": stage["candidate_source_vhost_sha256"],
                "candidate_renderer_sha256": stage["candidate_renderer_sha256"],
                "candidate_nginx_dependencies_sha256": stage["candidate_nginx_dependencies_sha256"],
                "candidate_static_sha256": stage["candidate_static_sha256"],
                "public_listener_inventory_sha256": stage["public_listener_inventory_sha256"],
                "candidate_unit_config_sha256": stage["candidate_unit_config_sha256"],
                "candidate_unit_config_policy": stage["candidate_unit_config_policy"]}
            output = Path(values["--output"]); output.write_text(json.dumps(proof, sort_keys=True, separators=(",", ":"))+"\\n"); output.chmod(0o600)
        """).replace("GATE_TOOLS_PATH", str(TOOLS_ROOT / "platform_nginx_public_gate.py"))
        host_source = host_source.replace("PID_GENERATION_PATH", str(systemctl_generation))
        host_smoke.write_text(host_source, encoding="ascii")
        lock_log = self.root / "rollback-lock-log"
        self.rollback_lock_log = lock_log
        lock_log_arg = shlex.quote(str(lock_log))
        (self.tools / "platform_release_lock.sh").write_text(
            "platform_release_lock_supervise() { printf 'release-supervise\\n' >> " + lock_log_arg + "; PLATFORM_RELEASE_LOCK_SUPERVISED=1; export PLATFORM_RELEASE_LOCK_SUPERVISED; }\n"
            "platform_release_lock_open() { printf 'release-open\\n' >> " + lock_log_arg + "; return 0; }\n"
            "platform_release_lock_close() { printf 'release-close\\n' >> " + lock_log_arg + "; return 0; }\n"
            "platform_retained_load_lock_supervise() { printf 'retained-supervise\\n' >> " + lock_log_arg + "; PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED=1; export PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED; }\n"
            "platform_retained_load_lock_open() { printf 'retained-open\\n' >> " + lock_log_arg + "; return 0; }\n"
            "platform_retained_load_lock_close() { printf 'retained-close\\n' >> " + lock_log_arg + "; return 0; }\n",
            encoding="ascii",
        )

        script_source = (TOOLS_ROOT / "platform_release_rollback.sh").read_text(encoding="utf-8")
        script_source = script_source.replace('SYSTEMCTL_BIN="/usr/bin/systemctl"', f'SYSTEMCTL_BIN="{systemctl}"')
        xtrace_path = self.root / "rollback-shell-xtrace.log"
        trace_setup = (
            "set -euo pipefail\n"
            f"exec 9>>{str(xtrace_path)!r}\n"
            "BASH_XTRACEFD=9\n"
            "set -x\n"
        )
        self.assertEqual(script_source.count("set -euo pipefail\n"), 1)
        script_source = script_source.replace("set -euo pipefail\n", trace_setup, 1)
        private_cli_error = self.root / "opened-rollback-transaction-private.stderr"
        create_opened = '    --transition "$TRANSACTION_TRANSITION" >/dev/null 2>/dev/null || {\n'
        self.assertEqual(script_source.count(create_opened), 1)
        script_source = script_source.replace(
            create_opened,
            '    --transition "$TRANSACTION_TRANSITION" >/dev/null 2>'
            f"'{private_cli_error}' || {{\n",
            1,
        )
        rollback = self.tools / "platform_release_rollback.sh"
        rollback.write_text(script_source, encoding="utf-8")
        rollback.chmod(0o755)
        return rollback, systemctl_log

    def _prepare_opened_install_rollback(
        self,
        *,
        transition: str,
        cache_purge_fail_once_marker: Path | None = None,
    ) -> tuple[Path, Path, tuple[int, int]]:
        """Build a real opened-P gate, then prepare the trusted C rollback shell."""
        self.state.unlink(missing_ok=True)
        for name in (
            ".release-public-gate.json", ".release-public-gate-stage.json",
            ".candidate-host-gate.json", ".release-systemd-state.json",
        ):
            (self.shared / name).unlink(missing_ok=True)
        (self.app / "current").unlink()
        (self.app / "current").symlink_to(self.p_release)
        (self.app / "previous").unlink()
        (self.app / "previous").symlink_to(self.e_release)

        rollback, systemctl_log = self._prepare_actual_rollback_shell(
            cache_purge_fail_once_marker=cache_purge_fail_once_marker
        )
        snapshot = self.p_release / ".rollback" / "shared-venv-before-install"
        transition_file = self.p_release / ".rollback" / "venv-transition"
        freeze_digest_path = self.p_release / ".rollback" / "shared-freeze.sha256"
        shared_venv = self.shared / "venv"
        if transition == "exchange":
            snapshot.mkdir(parents=True)
            (snapshot / "bin").mkdir()
            (snapshot / "bin" / "python").symlink_to("/usr/bin/python3.12")
            (snapshot / "deps-version").write_text("old\n", encoding="ascii")
            snapshot.chmod(0o755)
            transition_file.write_text("snapshot\n", encoding="ascii")
            transition_file.chmod(0o600)
            freeze_digest_path.unlink(missing_ok=True)
            (shared_venv / "deps-version").write_text("new\n", encoding="ascii")
        elif transition == "none":
            snapshot.unlink(missing_ok=True)
            transition_file.write_text("unchanged\n", encoding="ascii")
            transition_file.chmod(0o600)
            current_freeze = self.p_release / "requirements-platform.freeze.txt"
            freeze_digest_path.write_text(
                hashlib.sha256(current_freeze.read_bytes()).hexdigest() + "\n", encoding="ascii"
            )
            freeze_digest_path.chmod(0o600)
            (shared_venv / "deps-version").write_text("unchanged\n", encoding="ascii")
        else:
            self.fail(f"unsupported fixture transition: {transition}")
        shared_venv_identity = shared_venv.stat()
        original_identity = (shared_venv_identity.st_dev, shared_venv_identity.st_ino)

        validator = self.tools / "platform_candidate_acceptance_receipt.py"
        source = validator.read_text(encoding="utf-8")
        source = source.replace(
            'PUBLIC_VHOST_PATH = Path("/etc/nginx/sites-available/deadlock-platform")',
            'PUBLIC_VHOST_PATH = Path("' + str(self.root / "nginx/sites-available/deadlock-platform") + '")',
        )
        source = source.replace(
            'PUBLIC_GATE_SNIPPET_PATH = Path("/etc/nginx/snippets/oldsparky-public-gate.conf")',
            'PUBLIC_GATE_SNIPPET_PATH = Path("' + str(self.root / "nginx/snippets/oldsparky-public-gate.conf") + '")',
        )
        unit_config_helper = (
            'def _candidate_unit_config_digest(app_dir: Path, *, trusted_tools_dir: Path | None = None) -> str:\n'
            '    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))\n'
            '    if trusted_tools_dir is not None and trusted_tools_dir != INCIDENT_C968_TOOLS_DIR:\n'
            '        _stop("candidate_gate_unit_config_tools_identity_invalid")\n'
            '    return module["candidate_unit_config_digest"](app_dir, trusted_tools_dir=trusted_tools_dir)'
        )
        self.assertEqual(source.count(unit_config_helper), 1, "candidate unit-config test hook changed")
        source = source.replace(
            unit_config_helper,
            'def _candidate_unit_config_digest(app_dir: Path, *, trusted_tools_dir: Path | None = None) -> str:\n'
            '    return "9" * 64',
            1,
        )
        validator.write_text(source, encoding="utf-8")

        gate_path, _stage_path, _proof_path, _vhost_path, _snippet_path = _opened_install_fixture(
            app=self.app,
            candidate=self.p_release,
            current_before=self.e_release,
            previous_before=self.f_release,
            candidate_source_sha=self.p_sha,
            candidate_archive_sha=self.p_archive_sha,
            candidate_receipt_sha=self.p_receipt_sha,
            baseline_archive_sha=self.e_archive_sha,
            baseline_receipt_sha=self.e_receipt_sha,
            compatibility_sha=self.compatibility_sha,
            nginx_root=self.root / "nginx",
        )

        # Fail at the fixture boundary if the synthetic receipt set is not
        # accepted as a real opened P install. The rollback shell below must
        # then exercise create-rollback-from-opened-install against this exact
        # authority, with no failed-forward transaction journal present.
        opened_receipt = json.loads(gate_path.read_bytes())
        self.assertEqual(opened_receipt["state"], "opened")
        self.assertFalse(self.state.exists())
        validator_module = runpy.run_path(str(validator))
        validator_module["verify_opened_gate"](
            app_dir=self.app,
            source_sha=self.p_sha,
            release_slug=self.p_slug,
            archive_sha256=self.p_archive_sha,
            candidate_receipt_sha256=self.p_receipt_sha,
            baseline_source_sha=self.e_sha,
            baseline_release_slug=self.e_slug,
            baseline_archive_sha256=self.e_archive_sha,
            baseline_receipt_sha256=self.e_receipt_sha,
            baseline_compatibility_receipt_sha256=self.compatibility_sha,
        )
        with mock.patch.object(
            transaction, "_candidate_receipt_helpers", return_value=validator_module
        ):
            transaction._verify_forward_install_authority(
                self.app,
                current_release=self.p_release,
                baseline_release=self.e_release,
                candidate_ci_digest=self.p_receipt_sha,
                baseline_ci_digest=self.e_receipt_sha,
                compatibility_digest=self.compatibility_sha,
                require_opened=True,
            )

        # E and P application-owned privileged entrypoints are decoys. The
        # rollback must stay on the stable C helper after current changes.
        bomb = self.root / "release-owned-rollback-ran"
        for release in (self.e_release, self.p_release):
            tools_dir = release / "tools"
            tools_dir.mkdir(exist_ok=True)
            decoy = tools_dir / "platform_release_rollback.sh"
            decoy.write_text(f"#!/bin/sh\nprintf reached > {str(bomb)!r}\nexit 91\n", encoding="ascii")
            decoy.chmod(0o755)
        return rollback, systemctl_log, original_identity

    def _opened_rollback_diagnostic(self, result: subprocess.CompletedProcess[str]) -> str:
        phase = "absent"
        if self.state.is_file():
            try:
                phase = str(json.loads(self.state.read_bytes()).get("phase", "unknown"))
            except (OSError, ValueError, TypeError):
                phase = "unreadable"
        events = self.tools / "platform_nginx_public_gate.events"
        event_text = events.read_text(encoding="ascii") if events.is_file() else ""
        private_error_path = self.root / "opened-rollback-transaction-private.stderr"
        private_error_text = ""
        if private_error_path.is_file():
            try:
                private_lines = private_error_path.read_text(encoding="utf-8", errors="replace").splitlines()
                private_error_text = "\nopened rollback transaction private stderr (tail):\n" + "\n".join(private_lines[-20:])
                if len(private_error_text) > 4_000:
                    private_error_text = private_error_text[-4_000:]
            except OSError:
                private_error_text = "\nopened rollback transaction private stderr unavailable"
        trace_path = self.root / "rollback-shell-xtrace.log"
        trace_text = ""
        if trace_path.is_file():
            try:
                lines = trace_path.read_text(encoding="utf-8", errors="replace").splitlines()
                trace_text = "\nrollback shell private trace (tail):\n" + "\n".join(lines[-80:])
                if len(trace_text) > 12_000:
                    trace_text = trace_text[-12_000:]
            except OSError:
                trace_text = "\nrollback shell private trace unavailable"
        return (
            result.stdout + result.stderr
            + f"\nopened rollback journal phase={phase}; gate events={event_text!r}"
            + private_error_text
            + trace_text
        )

    def test_opened_install_rollback_preserves_unchanged_shared_venv(self) -> None:
        rollback, _systemctl_log, venv_identity = self._prepare_opened_install_rollback(transition="none")
        stable_helper_digest = hashlib.sha256(rollback.read_bytes()).hexdigest()
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, self._opened_rollback_diagnostic(result))
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=rollback", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        after = (self.shared / "venv").stat()
        self.assertEqual((after.st_dev, after.st_ino), venv_identity)
        self.assertEqual(hashlib.sha256(rollback.read_bytes()).hexdigest(), stable_helper_digest)
        self.assertFalse((self.root / "release-owned-rollback-ran").exists())
        self.assertFalse(self.state.exists())

    def test_opened_install_rollback_exchanges_exact_saved_baseline_venv(self) -> None:
        rollback, _systemctl_log, _candidate_identity = self._prepare_opened_install_rollback(transition="exchange")
        snapshot = self.p_release / ".rollback" / "shared-venv-before-install"
        baseline_identity = snapshot.stat()
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, self._opened_rollback_diagnostic(result))
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=rollback", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        restored = (self.shared / "venv").stat()
        self.assertEqual((restored.st_dev, restored.st_ino), (baseline_identity.st_dev, baseline_identity.st_ino))
        self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
        self.assertFalse((self.root / "release-owned-rollback-ran").exists())
        self.assertFalse(self.state.exists())

    def test_opened_install_rollback_recovers_after_exchange_and_pointer_interruptions(self) -> None:
        cases = (
            (
                "after-exchange",
                '  /usr/bin/python3 -I "$TRANSACTION_TOOL" exchange --state "$TRANSACTION_STATE"\n',
            ),
            (
                "between-pointers",
                '  --expected venv-transitioned \\\n'
                '  --phase current-switched\n',
            ),
        )
        for index, (label, needle) in enumerate(cases):
            with self.subTest(boundary=label):
                if index:
                    self.tearDown()
                    self.setUp()
                rollback, _log, _candidate_identity = self._prepare_opened_install_rollback(transition="exchange")
                source = rollback.read_text(encoding="utf-8")
                self.assertEqual(source.count(needle), 1, f"durable boundary changed: {label}")
                marker = self.root / f"rollback-fault-{label}.reached"
                rollback.write_text(
                    source.replace(
                        needle,
                        needle
                        + f"  printf '%s\\n' reached > {str(marker)!r}\n"
                        + '  /bin/kill -KILL "$$" # injected transaction interruption\n',
                        1,
                    ),
                    encoding="utf-8",
                )
                rollback.chmod(0o755)
                interrupted = subprocess.run(
                    [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
                    timeout=120, check=False,
                    env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
                )
                self.assertNotEqual(interrupted.returncode, 0, interrupted.stdout + interrupted.stderr)
                self.assertEqual(interrupted.returncode, -9)
                self.assertEqual(marker.read_text(encoding="ascii"), "reached\n")
                interrupted_record = transaction._load_record(self.state)
                self.assertEqual(
                    interrupted_record["phase"],
                    "prepared" if label == "after-exchange" else "current-switched",
                )
                if label == "after-exchange":
                    self.assertEqual((self.app / "current").resolve(), self.p_release)
                    self.assertEqual((self.app / "previous").resolve(), self.e_release)
                else:
                    self.assertEqual((self.app / "current").resolve(), self.e_release)
                    self.assertEqual((self.app / "previous").resolve(), self.e_release)
                closed_gate = json.loads(
                    (self.shared / ".release-public-gate.json").read_bytes()
                )
                self.assertEqual(closed_gate["state"], "closed")
                self.assertEqual(closed_gate["candidate_release"], str(self.e_release))
                self.assertTrue(self.state.is_file())
                recovered = subprocess.run(
                    [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
                    text=True, capture_output=True, timeout=120, check=False,
                    env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
                )
                self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
                self.assertIn("class=recovery", recovered.stdout)
                self.assertEqual((self.app / "current").resolve(), self.e_release)
                self.assertEqual((self.app / "previous").resolve(), self.p_release)
                self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
                opened_gate = json.loads(
                    (self.shared / ".release-public-gate.json").read_bytes()
                )
                self.assertEqual(opened_gate["state"], "opened")
                self.assertEqual(opened_gate["candidate_release"], str(self.e_release))
                self.assertFalse(self.state.exists())

    def test_opened_install_catchable_failure_retains_closed_state_and_resumes_to_e(self) -> None:
        rollback, _log, _candidate_identity = self._prepare_opened_install_rollback(transition="exchange")
        source = rollback.read_text(encoding="utf-8")
        needle = (
            '  /usr/bin/python3 -I "$TRANSACTION_TOOL" exchange --state "$TRANSACTION_STATE"\n'
        )
        self.assertEqual(source.count(needle), 1)
        marker = self.root / "rollback-catchable-failure.reached"
        rollback.write_text(
            source.replace(
                needle,
                needle
                + f"  printf '%s\\n' reached > {str(marker)!r}\n"
                + "  false # injected catchable failure after venv exchange\n",
                1,
            ),
            encoding="utf-8",
        )
        rollback.chmod(0o755)
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(encoding="ascii"), "reached\n")
        self.assertIn("RELEASE_ROLLBACK schema=1 status=failed class=recovery", result.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "prepared")
        self.assertEqual((self.app / "current").resolve(), self.p_release)
        self.assertEqual((self.app / "previous").resolve(), self.e_release)
        self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
        self.assertEqual((self.p_release / ".rollback/shared-venv-before-install/deps-version").read_text(encoding="ascii"), "new\n")
        self.assertTrue((self.shared / ".release-systemd-state.json").is_file())
        closed_gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(closed_gate["state"], "closed")
        self.assertEqual(closed_gate["candidate_release"], str(self.e_release))

        recovered = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", recovered.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
        opened_gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(opened_gate["state"], "opened")
        self.assertEqual(opened_gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_opened_install_cache_purge_failure_retains_closed_state_and_resumes_to_e(self) -> None:
        marker = self.root / "rollback-cache-purge-failure.reached"
        rollback, _log, _candidate_identity = self._prepare_opened_install_rollback(
            transition="exchange", cache_purge_fail_once_marker=marker
        )
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(encoding="ascii"), "reached\n")
        self.assertIn("RELEASE_ROLLBACK schema=1 status=failed class=cache_purge", result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=failed class=recovery", result.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "rollback-runtime-pending")
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
        self.assertEqual((self.p_release / ".rollback/shared-venv-before-install/deps-version").read_text(encoding="ascii"), "new\n")
        self.assertTrue((self.shared / ".release-systemd-state.json").is_file())
        closed_gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(closed_gate["state"], "closed")
        self.assertEqual(closed_gate["candidate_release"], str(self.e_release))

        recovered = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True,
            capture_output=True,
            timeout=120,
            check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", recovered.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        self.assertEqual((self.shared / "venv" / "deps-version").read_text(encoding="ascii"), "old\n")
        opened_gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(opened_gate["state"], "opened")
        self.assertEqual(opened_gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_actual_rollback_shell_uses_temporary_services_and_gated_target_proof(self) -> None:
        rollback, systemctl_log = self._prepare_actual_rollback_shell()
        # The operator wrapper owns the explicit migration-recovery action;
        # start from the durable uncertain phase it is meant to authorize.
        forward = transaction._load_record(self.state)
        forward["phase"] = "nginx-pending"
        forward["recovery_authorized_from_phase"] = None
        transaction._write_record(self.state, transaction._record_for_write(forward), creating=False)
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=rollback", result.stdout)
        self.assertEqual(result.stdout.rstrip().splitlines()[-1].split()[0], "RELEASE_ROLLBACK")
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        self.assertFalse(self.state.exists())
        self.assertIn("is-active deadlock-api", systemctl_log.read_text(encoding="ascii"))
        self.assertEqual(
            self.rollback_lock_log.read_text(encoding="ascii").splitlines(),
            ["release-supervise", "release-open", "retained-supervise", "retained-open",
             "retained-close", "release-close"],
        )

    def test_actual_rollback_shell_replays_already_authorized_install(self) -> None:
        rollback, _systemctl_log = self._prepare_actual_rollback_shell()
        # setUp leaves a valid post-switch transaction at recovery-authorized,
        # modeling a controller death after durable authorization.
        record = transaction._load_record(self.state)
        self.assertEqual(record["phase"], "recovery-authorized")
        self.assertEqual(record["recovery_authorized_from_phase"], "nginx-pending")
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=rollback", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertFalse(self.state.exists())

    def test_actual_gated_rollback_recovery_resumes_to_e_instead_of_clearing_closed_journal(self) -> None:
        rollback, _systemctl_log = self._prepare_actual_rollback_shell()
        converted = self._transaction(
            "create-rollback-from-install", "--state", str(self.state), "--app-dir", str(self.app)
        )
        self.assertEqual(converted.returncode, 0, converted.stdout + converted.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "prepared")

        # Simulate interruption after typed rollback conversion, before the
        # original rollback caller has completed gate close/runtime changes.
        # Recovery must continue the exact E target and only unlink after a
        # fresh E host proof has opened the public gate.
        result = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        events = self.tools / "platform_nginx_public_gate.py.events"
        event_text = events.read_text(encoding="ascii") if events.exists() else ""
        phase = transaction._load_record(self.state).get("phase") if self.state.exists() else "removed"
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + f" gate_events={event_text!r} phase={phase}")
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")
        self.assertEqual(gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_gated_recovery_fails_closed_for_legacy_filesystem_restored_phase(self) -> None:
        rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase("rollback-cache-purged")
        restored = self._transaction(
            "recover", "--retain", "--runtime-pending", "--state", str(self.state),
        )
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "filesystem-restored-runtime-pending")
        self.assertEqual((self.app / "current").resolve(), self.p_release)
        self.assertEqual((self.app / "previous").resolve(), self.e_release)

        result = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("class=candidate_gate", result.stdout + result.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "filesystem-restored-runtime-pending")
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "closed")
        self.assertEqual(gate["candidate_release"], str(self.e_release))

    def _prepare_gated_rollback_phase(
        self, target_phase: str, *, changed_venv: bool = False,
    ) -> tuple[Path, Path, tuple[int, int] | None]:
        rollback, systemctl_log = self._prepare_actual_rollback_shell()
        e_venv_identity: tuple[int, int] | None = None
        if changed_venv:
            forward_record, identity = self._reset_to_authorized_pre_switch_install(changed_venv=True)
            forward_record["recovery_authorized_from_phase"] = "nginx-pending"
            transaction._write_record(self.state, transaction._record_for_write(forward_record), creating=False)
            (self.app / "current").unlink()
            (self.app / "current").symlink_to(self.p_release)
            (self.app / "previous").unlink()
            (self.app / "previous").symlink_to(self.e_release)
            e_venv_identity = identity
        converted = self._transaction(
            "create-rollback-from-install", "--state", str(self.state), "--app-dir", str(self.app)
        )
        conversion_diagnostics = ""
        if converted.returncode != 0:
            try:
                transaction.create_rollback_from_install(self.state, app_dir=self.app)
            except Exception as exc:
                conversion_diagnostics = f" direct={exc!r}"
        self.assertEqual(converted.returncode, 0, converted.stdout + converted.stderr + conversion_diagnostics)
        record = transaction._load_record(self.state)
        self.assertEqual(record["phase"], "prepared")
        self.assertEqual(record["transition"], "exchange" if changed_venv else "none")
        self.assertIn(target_phase, {
            "venv-transitioned", "current-switched", "pointers-switched",
            "rollback-runtime-pending", "rollback-cache-purged", "services-restarted",
            "prepared-exchange-already-switched",
            "venv-transitioned-current-already-switched",
            "current-switched-previous-already-switched",
        })

        # Persist the same initial closed gate and transaction binding as the
        # production shell, using only the test's local Nginx boundary.
        gate_tool = self.tools / "platform_nginx_public_gate.py"
        closed = subprocess.run(
            ["/usr/bin/python3", "-I", str(gate_tool), "close",
             "--app-dir", str(self.app), "--expected-current", str(self.p_release),
             "--expected-previous", str(self.e_release), "--candidate-release", str(self.e_release),
             "--candidate-source-sha", self.e_sha, "--candidate-artifact-sha256", self.e_archive_sha,
             "--transaction-state", str(self.state), "--receipt", str(self.shared / ".release-public-gate.json"),
             "--drain-timeout-seconds", "120"],
            text=True, capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(closed.returncode, 0, closed.stdout + closed.stderr)
        bound = self._transaction(
            "bind-public-gate-close", "--state", str(self.state),
            "--gate-receipt", str(self.shared / ".release-public-gate.json"),
        )
        self.assertEqual(bound.returncode, 0, bound.stdout + bound.stderr)
        systemd_capture = subprocess.run(
            ["/usr/bin/python3", "-I", str(self.tools / "platform_release_systemd_state.py"),
             "capture-transaction", "--state", str(self.shared / ".release-systemd-state.json"),
             "--transaction", str(self.state), "--helper-release", str(self.e_release),
             "--app-dir", str(self.app), "--require-helper-manifest", "--systemctl", str(self.root / "fake-systemctl")],
            text=True, capture_output=True, timeout=10, check=False,
        )
        self.assertEqual(systemd_capture.returncode, 0, systemd_capture.stdout + systemd_capture.stderr)

        if record["transition"] == "exchange":
            exchanged = self._transaction("exchange", "--state", str(self.state))
            self.assertEqual(exchanged.returncode, 0, exchanged.stdout + exchanged.stderr)
        else:
            self.assertEqual(record["transition"], "none")
        if target_phase == "prepared-exchange-already-switched":
            return rollback, systemctl_log, e_venv_identity
        self._phase("prepared", "venv-transitioned")
        if target_phase == "venv-transitioned":
            return rollback, systemctl_log, e_venv_identity
        switched = self._transaction(
            "switch-pointer", "--state", str(self.state), "--name", "current", "--target", str(self.e_release)
        )
        self.assertEqual(switched.returncode, 0, switched.stdout + switched.stderr)
        if target_phase == "venv-transitioned-current-already-switched":
            return rollback, systemctl_log, e_venv_identity
        self._phase("venv-transitioned", "current-switched")
        if target_phase == "current-switched":
            return rollback, systemctl_log, e_venv_identity

        switched_previous = self._transaction(
            "switch-pointer", "--state", str(self.state), "--name", "previous", "--target", str(self.p_release)
        )
        self.assertEqual(switched_previous.returncode, 0, switched_previous.stdout + switched_previous.stderr)
        if target_phase == "current-switched-previous-already-switched":
            return rollback, systemctl_log, e_venv_identity
        self._phase("current-switched", "pointers-switched")
        if target_phase == "pointers-switched":
            return rollback, systemctl_log, e_venv_identity
        self._phase("pointers-switched", "rollback-runtime-pending")
        if target_phase == "rollback-runtime-pending":
            return rollback, systemctl_log, e_venv_identity

        encoded_redis = base64.b64encode(b"redis://fixture.invalid:6379/0").decode("ascii")

        def fake_external_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            command = [str(value) for value in args]
            if "export-b64" in command:
                return subprocess.CompletedProcess(args, 0, stdout=f"PLATFORM_REDIS_URL\t{encoded_redis}\n".encode("ascii"))
            return subprocess.CompletedProcess(args, 0, stdout=b"")

        with mock.patch.object(transaction.subprocess, "run", side_effect=fake_external_run):
            transaction.purge_legacy_profile_access_cache(self.state)
        self.assertIsNotNone(transaction._load_record(self.state)["profile_access_cache_purge_proof"])
        self._phase("rollback-runtime-pending", "rollback-cache-purged")
        if target_phase == "rollback-cache-purged":
            return rollback, systemctl_log, e_venv_identity
        self._phase("rollback-cache-purged", "services-restarted")
        if target_phase == "services-restarted":
            return rollback, systemctl_log, e_venv_identity
        return rollback, systemctl_log, e_venv_identity

    def test_actual_gated_rollback_recovery_resumes_after_current_pointer_switch(self) -> None:
        rollback, _systemctl_log, e_venv_identity = self._prepare_gated_rollback_phase(
            "current-switched", changed_venv=True,
        )
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.e_release)
        self.assertEqual(transaction._load_record(self.state)["phase"], "current-switched")

        result = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        gate_events = self.tools / "platform_nginx_public_gate.py.events"
        gate_event_text = gate_events.read_text(encoding="ascii") if gate_events.exists() else ""
        final_phase = transaction._load_record(self.state).get("phase") if self.state.exists() else "removed"
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + f" phase={final_phase} gate_events={gate_event_text!r}")
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        if e_venv_identity is not None:
            self.assertEqual((self.shared / "venv").stat().st_ino, e_venv_identity[1])
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")
        self.assertEqual(gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_actual_gated_rollback_recovery_resumes_after_cache_purge(self) -> None:
        rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase("rollback-cache-purged")
        record = transaction._load_record(self.state)
        self.assertEqual(record["phase"], "rollback-cache-purged")
        self.assertIsNotNone(record["profile_access_cache_purge_proof"])
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)

        result = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")
        self.assertEqual(gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_actual_gated_rollback_recovery_resumes_after_services_restart(self) -> None:
        rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase("services-restarted")
        self.assertEqual(transaction._load_record(self.state)["phase"], "services-restarted")
        result = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")
        self.assertEqual(gate["candidate_release"], str(self.e_release))
        self.assertFalse(self.state.exists())

    def test_actual_gated_rollback_replays_persisted_host_pass_after_open_failure(self) -> None:
        rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase("services-restarted")
        marker = self.root / "gate-open-fail-marker"
        first_env = {
            "PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "PLATFORM_TEST_GATE_OPEN_FAIL_MARKER": str(marker),
        }
        first = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False, env=first_env,
        )
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "host-smoke-passed")
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "closed")
        self.assertTrue((self.shared / ".candidate-host-gate.json").is_file())

        retry = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", retry.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")
        self.assertFalse(self.state.exists())

    def test_actual_gated_rollback_replays_after_opened_nginx_phase_persisted(self) -> None:
        rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase("services-restarted")
        first = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                 "PLATFORM_TEST_CRASH_AFTER_NGINX_APPLIED": "1"},
        )
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "nginx-applied")
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")

        retry = subprocess.run(
            [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", retry.stdout)
        self.assertFalse(self.state.exists())
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "opened")

    def test_actual_gated_rollback_recovery_resumes_at_each_pre_cache_phase(self) -> None:
        phases = (
            "prepared-exchange-already-switched",
            "venv-transitioned", "venv-transitioned-current-already-switched",
            "current-switched", "current-switched-previous-already-switched",
            "pointers-switched", "rollback-runtime-pending",
        )
        for index, phase in enumerate(phases):
            with self.subTest(phase=phase):
                if index > 0:
                    self.tearDown()
                    self.setUp()
                rollback, _systemctl_log, _e_venv_identity = self._prepare_gated_rollback_phase(
                    phase, changed_venv=(phase == "prepared-exchange-already-switched"),
                )
                expected_phase = {
                    "prepared-exchange-already-switched": "prepared",
                    "venv-transitioned-current-already-switched": "venv-transitioned",
                    "current-switched-previous-already-switched": "current-switched",
                }.get(phase, phase)
                self.assertEqual(transaction._load_record(self.state)["phase"], expected_phase)
                result = subprocess.run(
                    [str(rollback), "--recover-pending", "--app-dir", str(self.app)],
                    text=True, capture_output=True, timeout=120, check=False,
                    env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
                )
                gate_event_path = self.tools / "platform_nginx_public_gate.py.events"
                gate_event_text = gate_event_path.read_text(encoding="ascii") if gate_event_path.exists() else ""
                self.assertEqual(
                    result.returncode, 0,
                    result.stdout + result.stderr + f" phase={expected_phase} gate_events={gate_event_text!r}",
                )
                self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
                self.assertEqual((self.app / "current").resolve(), self.e_release)
                self.assertEqual((self.app / "previous").resolve(), self.p_release)
                gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
                self.assertEqual(gate["state"], "opened")
                self.assertEqual(gate["candidate_release"], str(self.e_release))
                self.assertFalse(self.state.exists())

    def test_actual_rollback_shell_restores_pre_switch_e_and_opens_after_fresh_proof(self) -> None:
        rollback, systemctl_log = self._prepare_actual_rollback_shell()
        _record, e_venv_identity = self._reset_to_authorized_pre_switch_install(changed_venv=False)
        result = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", result.stdout)
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.f_release)
        self.assertEqual((self.shared / "venv").stat().st_ino, e_venv_identity[1])
        self.assertFalse(self.state.exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertIn("is-active deadlock-api", systemctl_log.read_text(encoding="ascii"))

    def test_actual_current_e_recovery_rebuilds_host_proof_after_restart_before_open(self) -> None:
        rollback, _systemctl_log = self._prepare_actual_rollback_shell()
        self._reset_to_authorized_pre_switch_install(changed_venv=False)
        fail_marker = self.root / "baseline-open-fail-marker"
        first = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                 "PLATFORM_TEST_BASELINE_OPEN_FAIL_MARKER": str(fail_marker)},
        )
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertEqual(transaction._load_record(self.state)["phase"], "baseline-current-restore-pending")
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "closed")
        proof_path = self.shared / ".baseline-current-host-gate.json"
        first_proof_raw = proof_path.read_bytes()
        first_proof = json.loads(first_proof_raw)
        self.assertEqual(first_proof["service_main_pids"]["deadlock-api.service"], 100 + int((self.root / "fake-systemd-generation.txt").read_text()) * 3 + 1)

        retry = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)],
            text=True, capture_output=True, timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", retry.stdout)
        second_proof_raw = proof_path.read_bytes()
        second_proof = json.loads(second_proof_raw)
        self.assertNotEqual(hashlib.sha256(first_proof_raw).hexdigest(), hashlib.sha256(second_proof_raw).hexdigest())
        self.assertNotEqual(
            first_proof["service_main_pids"]["deadlock-api.service"],
            second_proof["service_main_pids"]["deadlock-api.service"],
        )
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "baseline-restored")
        self.assertFalse(self.state.exists())

    def test_pre_switch_completion_replay_unlinks_only_after_exact_restored_proof(self) -> None:
        rollback, _systemctl_log = self._prepare_actual_rollback_shell()
        self._reset_to_authorized_pre_switch_install(changed_venv=False)
        transaction_tool = self.tools / "platform_release_transaction.py"
        source = transaction_tool.read_text(encoding="utf-8")
        needle = (
            '    if phase == "baseline-current-restore-pending":\n'
            '        record["phase"] = "baseline-current-restored"\n'
            '        _write_record(state, _record_for_write(record), creating=False)\n'
            '    state.unlink()\n'
        )
        replacement = needle.replace(
            '    state.unlink()\n',
            '    if os.environ.get("PLATFORM_TEST_CRASH_AFTER_BASELINE_TERMINAL_WRITE") == "1":\n'
            '        raise TransactionError("simulated crash after persisted baseline restore")\n'
            '    state.unlink()\n',
        )
        self.assertIn(needle, source)
        transaction_tool.write_text(source.replace(needle, replacement, 1), encoding="utf-8")
        transaction_tool.chmod(0o555)
        first = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                 "PLATFORM_TEST_CRASH_AFTER_BASELINE_TERMINAL_WRITE": "1"},
        )
        self.assertNotEqual(first.returncode, 0, first.stdout + first.stderr)
        persisted = transaction._load_record(self.state)
        self.assertEqual(persisted["phase"], "baseline-current-restored")
        gate = json.loads((self.shared / ".release-public-gate.json").read_bytes())
        self.assertEqual(gate["state"], "baseline-restored")

        second = subprocess.run(
            [str(rollback), "--app-dir", str(self.app)], text=True, capture_output=True,
            timeout=120, check=False,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertIn("RELEASE_ROLLBACK schema=1 status=passed class=recovery", second.stdout)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())

    def _exercise_rollback_gate_to_e_open(self, record: dict[str, object]) -> None:
        events: list[str] = []
        gate_path = self.shared / ".release-public-gate.json"
        gate = {
            "schema_version": 1, "kind": "platform-public-gate", "operation": "rollback",
            "state": "closed", "operation_id": "b" * 32,
            "candidate_release": str(self.e_release),
            "candidate_source_sha": self.e_sha,
            "candidate_artifact_sha256": self.e_archive_sha,
            "candidate_ci_receipt_sha256": self.e_receipt_sha,
            "baseline_ci_receipt_sha256": self.e_receipt_sha,
            "baseline_compatibility_receipt_sha256": self.compatibility_sha,
            "prior_open_receipt_sha256": None,
            "current_before": str(self.p_release),
            "previous_before": str(self.e_release),
            "quiesce_state_sha256": hashlib.sha256(self.state.read_bytes()).hexdigest(),
        }
        gate_path.write_bytes(_json_bytes(gate))
        gate_path.chmod(0o600)
        bound = self._transaction(
            "bind-public-gate-close", "--state", str(self.state), "--gate-receipt", str(gate_path),
        )
        self.assertEqual(bound.returncode, 0, bound.stdout + bound.stderr)
        events.append("close-bind-verified")

        self._phase("prepared", "venv-transitioned")
        for name, target in (("current", self.e_release), ("previous", self.p_release)):
            result = self._transaction(
                "switch-pointer", "--state", str(self.state), "--name", name, "--target", str(target),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            events.append("pointer:" + name)
            if name == "current":
                self._phase("venv-transitioned", "current-switched")
        self._phase("current-switched", "pointers-switched")
        self._phase("pointers-switched", "rollback-runtime-pending")
        events.append("restore-e-runtime")

        isolated_transaction = runpy.run_path(str(self.tools / "platform_release_transaction.py"))
        encoded_redis = base64.b64encode(b"redis://fixture.invalid:6379/0").decode("ascii")
        def fake_external_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            command = [str(value) for value in args]
            if "export-b64" in command:
                return subprocess.CompletedProcess(args, 0, stdout=f"PLATFORM_REDIS_URL\t{encoded_redis}\n".encode("ascii"))
            return subprocess.CompletedProcess(args, 0, stdout=b"")
        with mock.patch.object(isolated_transaction["subprocess"], "run", side_effect=fake_external_run):
            isolated_transaction["purge_legacy_profile_access_cache"](self.state)
        self.assertIsNotNone(transaction._load_record(self.state)["profile_access_cache_purge_proof"])
        events.append("cache-purge-proof")
        self._phase("rollback-runtime-pending", "rollback-cache-purged")
        self._phase("rollback-cache-purged", "services-restarted")
        events.append("e-services-ready")

        stage_fields = {
            "candidate_vhost_sha256": "1" * 64,
            "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64,
            "candidate_nginx_dependencies_sha256": "4" * 64,
            "candidate_static_sha256": "5" * 64,
            "public_listener_inventory_sha256": "6" * 64,
            "candidate_unit_config_sha256": "7" * 64,
            "candidate_unit_config_policy": "stable-config-v1",
        }
        stage = {
            "schema_version": 2, "kind": "platform-public-gate-stage",
            "operation_id": gate["operation_id"],
            "closed_receipt_sha256": hashlib.sha256(gate_path.read_bytes()).hexdigest(),
            "candidate_release": str(self.e_release),
            "candidate_source_sha": self.e_sha,
            "candidate_artifact_sha256": self.e_archive_sha,
            "candidate_ci_receipt_sha256": self.e_receipt_sha,
            **stage_fields,
        }
        stage_path = self.shared / ".release-public-gate-stage.json"
        stage_path.write_bytes(_json_bytes(stage))
        stage_path.chmod(0o600)
        result = self._transaction(
            "record-candidate-public-stage", "--state", str(self.state),
            "--stage-receipt", str(stage_path), "--gate-receipt", str(gate_path),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events.append("stage-e-public")

        preopen = {
            "schema_version": 1,
            "kind": "platform-candidate-preopen-deploy-smoke",
            "status": "passed",
            "operation_id": gate["operation_id"],
            "candidate_release": str(self.e_release),
            "candidate_source_sha": self.e_sha,
            "candidate_artifact_sha256": self.e_archive_sha,
            "candidate_ci_receipt_sha256": self.e_receipt_sha,
            "expected_csp_mode": "enforce",
            "check_set_version": public_gate.PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION,
            "check_ids": list(public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS),
            "checks": {name: True for name in public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS},
            "result_sha256": "a" * 64,
            "private_edge": {
                "scheme": "https",
                "host": "old-sparky.com",
                "connect_address": "127.0.0.1",
                "port": 8443,
                "tls_server_name": "old-sparky.com",
                "certificate_sha256": "b" * 64,
                "readiness_policy_sha256": "c" * 64,
            },
        }
        proof = {
            "schema_version": 3, "kind": "platform-candidate-host-gate", "status": "passed",
            "operation_id": gate["operation_id"],
            "gate_receipt_sha256": hashlib.sha256(gate_path.read_bytes()).hexdigest(),
            "candidate_release": str(self.e_release),
            "candidate_source_sha": self.e_sha,
            "candidate_artifact_sha256": self.e_archive_sha,
            "candidate_ci_receipt_sha256": self.e_receipt_sha,
            "current_before": str(self.p_release), "previous_before": str(self.e_release),
            "checks": {name: True for name in public_gate.REQUIRED_HOST_CHECKS},
            "public_gate_stage_receipt_sha256": hashlib.sha256(stage_path.read_bytes()).hexdigest(),
            "baseline_ci_receipt_sha256": self.e_receipt_sha,
            "baseline_compatibility_receipt_sha256": self.compatibility_sha,
            "preopen_deploy_smoke": preopen,
            "preopen_deploy_smoke_sha256": hashlib.sha256(_json_bytes(preopen)).hexdigest(),
            **stage_fields,
        }
        proof_path = self.shared / ".candidate-host-gate.json"
        proof_path.write_bytes(_json_bytes(proof))
        proof_path.chmod(0o600)
        result = self._transaction(
            "record-candidate-host-pass", "--state", str(self.state), "--proof", str(proof_path),
            "--stage-receipt", str(stage_path), "--gate-receipt", str(gate_path),
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        events.append("e-host-pass-persisted")

        gate["state"] = "opened"
        gate_path.write_bytes(_json_bytes(gate))
        gate_path.chmod(0o600)
        events.append("open-e-after-host-pass")
        self._phase("host-smoke-passed", "nginx-applied")
        self._phase("nginx-applied", "rollback-runtime-applied")
        result = self._transaction("complete", "--retain-receipt", "--state", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self._transaction("complete", "--state", str(self.state))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.state.exists())
        self.assertEqual((self.app / "current").resolve(), self.e_release)
        self.assertEqual((self.app / "previous").resolve(), self.p_release)
        self.assertLess(events.index("close-bind-verified"), events.index("pointer:current"))
        self.assertLess(events.index("e-services-ready"), events.index("stage-e-public"))
        self.assertLess(events.index("e-host-pass-persisted"), events.index("open-e-after-host-pass"))


if __name__ == "__main__":
    unittest.main()
