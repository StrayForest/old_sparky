from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest import mock

from tests import platform_test_lock_support as lock_support
from tools import platform_candidate_acceptance_receipt as receipt
from tools import platform_candidate_host_smoke as candidate_host_smoke
from tools import platform_prepare_artifact_dir as prepare_artifact
from tools import platform_release_transaction as transaction
from tools import platform_release_systemd_state as systemd_state
from tools import platform_workflow_input_guard as input_guard
from tools import platform_nginx_public_gate as public_gate


REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_ROOT = REPO_ROOT / "platform" / "tools"


def _json_bytes(value: dict[str, object]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _closed_gate_fixture(
    *, app_dir: Path, candidate: Path, source_sha: str, artifact_sha: str,
    candidate_ci_sha: str, baseline_ci_sha: str, compatibility_sha: str,
    current_before: str | None, previous_before: str | None,
    quiesce_sha: str, operation_id: str,
) -> tuple[dict[str, object], bytes]:
    intent: dict[str, object] = {
        "schema_version": 2,
        "state": "closing",
        "operation": "install",
        "operation_id": operation_id,
        "app_dir": str(app_dir),
        "current_before": current_before,
        "previous_before": previous_before,
        "candidate_release": str(candidate),
        "candidate_source_sha": source_sha,
        "candidate_artifact_sha256": artifact_sha,
        "candidate_ci_receipt_sha256": candidate_ci_sha,
        "baseline_ci_receipt_sha256": baseline_ci_sha,
        "baseline_compatibility_receipt_sha256": compatibility_sha,
        "prior_open_receipt_sha256": None,
        "quiesce_state_sha256": quiesce_sha,
        "vhost_path": "/etc/nginx/sites-available/deadlock-platform",
        "vhost_before": {
            "sha256": "9" * 64, "device": 1, "inode": 2,
            "mode": 0o644, "owner": 0,
        },
        "gate_snippet_before": None,
        "maintenance_sha256": "a" * 64,
        "nginx_master_pid": 123,
        "old_workers": [],
        "nginx_generation_identity": {
            "control_group": "/system.slice/nginx.service",
            "root_device": 1, "root_inode": 2,
            "slice_device": 1, "slice_inode": 3,
            "group_device": 1, "group_inode": 4,
            "unit_sha256": "b" * 64, "master_pid": 123,
            "processes": [{"pid": 123, "start_time": 5}],
        },
        "drain_timeout_seconds": 120,
        "created_unix_ns": 1,
    }
    value = dict(intent)
    value.pop("nginx_generation_identity")
    value.update({
        "state": "closed",
        "closed_unix_ns": 2,
        "maintenance_vhost_identity": {"sha256": "c" * 64, "mode": 0o644, "owner": 0},
        "closed_receipt_sha256": hashlib.sha256(_json_bytes(intent)).hexdigest(),
        "gate_snippet_current_identity": {"sha256": "d" * 64, "mode": 0o644, "owner": 0},
        "nginx_generation_stop_proof": {
            "unit": "nginx.service", "unit_sha256": "e" * 64,
            "old_master_pid": 123, "stopped_control_group": "/system.slice/nginx.service",
            "generation_absent": True, "listeners_absent": [80, 443, 8443],
            "new_master_pid": 124, "verified_unix_ns": 2,
        },
    })
    return value, _json_bytes(value)


def _acceptance_receipt(source: str, slug: str, archive_sha: str, run: str, attempt: str) -> bytes:
    value: dict[str, object] = {
        "schema_version": 1,
        "kind": "platform-candidate-acceptance",
        "status": "passed",
        "source_sha": source,
        "release_slug": slug,
        "artifact_sha256": archive_sha,
        "outer_artifact_id": "9001",
        "outer_artifact_digest": "sha256:" + "c" * 64,
        "workflow_run_id": run,
        "workflow_run_attempt": attempt,
        "classifier_run_id": "9002",
        "classifier_run_attempt": "1",
        "security_provenance_digest": "d" * 64,
        "baseline_runtime_proof_digest": None,
        "public_source_id": receipt.PUBLIC_SOURCE,
        "public_fixture_manifest_sha256": "e" * 64,
        "journey_report_sha256": "f" * 64,
        "cleanup_receipt_sha256": "0" * 64,
        "journeys": list(receipt.EXPECTED_JOURNEYS),
        "test_counts": dict(receipt.EXPECTED_COUNTS),
        "checks": {key: "passed" for key in receipt.EXPECTED_CHECKS},
    }
    raw = _json_bytes(value)
    receipt.validate_receipt(raw, expected={
        "source_sha": source,
        "release_slug": slug,
        "archive_sha256": archive_sha,
        "outer_artifact_id": "9001",
        "outer_artifact_digest": "sha256:" + "c" * 64,
        "archive_origin_run_id": run,
        "archive_origin_run_attempt": attempt,
        "workflow_run_id": run,
        "workflow_run_attempt": attempt,
        "classifier_run_id": "9002",
        "classifier_run_attempt": "1",
        "security_provenance_digest": "d" * 64,
        "baseline_proof_digest": "none",
        "candidate_receipt_sha256": hashlib.sha256(raw).hexdigest(),
    })
    return raw


class CandidateDeployLifecycleTests(unittest.TestCase):
    """Exercise the real deploy controller through its pre-mutation gate."""

    def test_preopen_smoke_receipt_requires_complete_bound_private_results(self) -> None:
        with tempfile.TemporaryDirectory(prefix="preopen-smoke-contract-") as temporary:
            root = Path(temporary)
            app = root / "platform"
            candidate = app / "releases" / "candidate"
            candidate.mkdir(parents=True)
            (app / "current").symlink_to(candidate)
            checks = [
                {"name": name, "ok": True, "detail": {"fixture": "passed"}}
                for name in public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS
            ]
            payload = {"ok": True, "results": checks}
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
            completed = subprocess.CompletedProcess(["pinned-smoke"], 0, raw, b"")
            gate_module = {
                "PREOPEN_DEPLOY_SMOKE_CHECKS": public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS,
                "PREOPEN_DEPLOY_SMOKE_SCHEMA": public_gate.PREOPEN_DEPLOY_SMOKE_SCHEMA,
                "PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION": public_gate.PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION,
                "_origin_certificate_der": lambda: b"pinned-certificate",
                "_json_bytes": public_gate._json_bytes,
                "_sha256": public_gate._sha256,
            }
            with (
                mock.patch.object(candidate_host_smoke, "APP_DIR", app),
                mock.patch.object(candidate_host_smoke.subprocess, "run", return_value=completed) as run,
            ):
                receipt_value = candidate_host_smoke._run_preopen_deploy_smoke(
                    candidate,
                    gate_module,
                    operation_id="1" * 32,
                    source_sha="2" * 40,
                    artifact_sha256="3" * 64,
                    ci_receipt_sha256="4" * 64,
                    expected_csp_mode="enforce",
                    readiness_policy_sha256="5" * 64,
                )
            command = run.call_args.args[0]
            self.assertIn("--private-candidate-edge", command)
            self.assertNotIn("--edge-host", command)
            self.assertNotIn("--edge-insecure-loopback", command)
            self.assertEqual(command[command.index("--edge-origin") + 1], "https://old-sparky.com:8443")
            self.assertEqual(receipt_value["check_ids"], list(public_gate.PREOPEN_DEPLOY_SMOKE_CHECKS))
            self.assertEqual(receipt_value["result_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(receipt_value["private_edge"]["connect_address"], "127.0.0.1")
            self.assertEqual(receipt_value["private_edge"]["certificate_sha256"], hashlib.sha256(b"pinned-certificate").hexdigest())
            self.assertEqual(receipt_value["private_edge"]["readiness_policy_sha256"], "5" * 64)

            invalid_payloads = []
            extra_envelope = json.loads(raw)
            extra_envelope["unreviewed"] = True
            invalid_payloads.append(json.dumps(extra_envelope).encode("ascii"))
            extra_check_field = json.loads(raw)
            extra_check_field["results"][0]["unreviewed"] = True
            invalid_payloads.append(json.dumps(extra_check_field).encode("ascii"))
            unknown = json.loads(raw)
            unknown["results"][0]["name"] = "unexpected-check"
            invalid_payloads.append(json.dumps(unknown).encode("ascii"))
            missing = json.loads(raw)
            missing["results"].pop()
            invalid_payloads.append(json.dumps(missing).encode("ascii"))
            duplicate = json.loads(raw)
            duplicate["results"].append(dict(duplicate["results"][0]))
            invalid_payloads.append(json.dumps(duplicate).encode("ascii"))
            non_boolean = json.loads(raw)
            non_boolean["results"][0]["ok"] = 1
            invalid_payloads.append(json.dumps(non_boolean).encode("ascii"))
            invalid_payloads.append(raw.replace(b'{"ok":true,', b'{"ok":true,"ok":true,', 1))
            for bad_raw in invalid_payloads:
                bad_completed = subprocess.CompletedProcess(["pinned-smoke"], 0, bad_raw, b"")
                with (
                    mock.patch.object(candidate_host_smoke, "APP_DIR", app),
                    mock.patch.object(candidate_host_smoke.subprocess, "run", return_value=bad_completed),
                    self.assertRaises(candidate_host_smoke.HostSmokeError),
                ):
                    candidate_host_smoke._run_preopen_deploy_smoke(
                        candidate,
                        gate_module,
                        operation_id="1" * 32,
                        source_sha="2" * 40,
                        artifact_sha256="3" * 64,
                        ci_receipt_sha256="4" * 64,
                        expected_csp_mode="enforce",
                        readiness_policy_sha256="5" * 64,
                    )

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="candidate-deploy-lifecycle-", dir="/root")
        self.root = Path(self.temp.name)
        self.lock = lock_support.create_test_lock("candidate-deploy-lifecycle")
        self.app = self.root / "platform"
        self.shared = self.app / "shared"
        self.releases = self.app / "releases"
        self.shared.mkdir(parents=True)
        self.releases.mkdir()
        (self.shared / ".env.platform").write_text("PLATFORM_TESTING=1\n", encoding="ascii")
        (self.shared / ".env.platform").chmod(0o600)
        test_python = self.shared / "venv" / "bin" / "python"
        test_python.parent.mkdir(parents=True)
        test_python.write_text(
            "#!/usr/bin/env bash\nset -eu\n"
            "case \"$1\" in *platform_deploy_smoke.py) "
            "if [[ \"$*\" == *--edge-monitor-only* ]]; then "
            "printf 'edge-monitor\\n' >> \"$PLATFORM_TEST_EVENT_LOG\"; exit 17; "
            "else printf 'preopen-smoke\\n' >> \"$PLATFORM_TEST_EVENT_LOG\"; fi ;; "
            "*) exit 8 ;; esac\n",
            encoding="ascii",
        )
        test_python.chmod(0o755)
        self.tools = self.root / "trusted-tools"
        self.tools.mkdir()
        for name in (
            "platform_release_deploy.sh",
            "platform_release_transaction.py",
            "platform_release_systemd_state.py",
            "platform_release_timing.py",
            "platform_release_restore_runtime.sh",
            "platform_nginx_public_gate.py",
        ):
            shutil.copy2(TOOLS_ROOT / name, self.tools / name)
        lock_helper = (TOOLS_ROOT / "platform_release_lock.sh").read_text(encoding="utf-8")
        lock_helper = lock_helper.replace(
            "/run/lock/oldsparky-platform-release.lock", str(self.lock.path)
        )
        lock_path = self.tools / "platform_release_lock.sh"
        lock_path.write_text(lock_helper, encoding="utf-8")
        lock_path.chmod(0o755)
        self.preflight_log = self.root / "preflight-events.jsonl"
        preflight = self.tools / "platform_release_preflight.sh"
        preflight.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            f"printf '%s\\n' preflight >> {str(self.preflight_log)!r}\n"
            "exit 41\n",
            encoding="ascii",
        )
        preflight.chmod(0o755)

        self.target_sha = "a" * 40
        self.target_slug = f"gha-123-2-{self.target_sha[:12]}"
        self.baseline_sha = "b" * 40
        self.baseline_slug = f"gha-122-1-{self.baseline_sha[:12]}"
        baseline = self.releases / self.baseline_slug
        baseline.mkdir()
        (baseline / "RELEASE.json").write_text(
            json.dumps({"release_slug": self.baseline_slug, "source_git_commit": self.baseline_sha}),
            encoding="ascii",
        )
        (self.app / "current").symlink_to(baseline)
        self.archive = self.root / f"{self.target_slug}.tar.gz"
        self.archive.write_bytes(b"fixture archive; artifact validation is downstream of receipts\n")
        self.archive_sha = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        self.archive.with_name(f"{self.archive.name}.sha256").write_text(
            f"{self.archive_sha}  {self.archive.name}\n", encoding="ascii"
        )
        bootstrap_suffix = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:6]
        self.bootstrap_parent = Path(f"/tmp/old-sparky-release-bootstrap.{bootstrap_suffix}")
        self.bootstrap_parent.mkdir(mode=0o700)
        self.bootstrap_parent.chmod(0o700)
        self.bootstrap_release = self.bootstrap_parent / self.target_slug
        self.bootstrap_release.mkdir(mode=0o700)
        bootstrap_manifest = self.bootstrap_release / "RELEASE.json"
        bootstrap_manifest.write_text(
            json.dumps({"release_slug": self.target_slug, "source_git_commit": self.target_sha}),
            encoding="ascii",
        )
        bootstrap_manifest.chmod(0o444)

        self.candidate_receipt = self._store_receipt(
            f"candidate-acceptance/{self.target_slug}",
            _acceptance_receipt(self.target_sha, self.target_slug, self.archive_sha, "123", "2"),
        )
        baseline_archive_sha = "9" * 64
        self.baseline_receipt = self._store_receipt(
            f"candidate-acceptance/{self.baseline_slug}",
            _acceptance_receipt(self.baseline_sha, self.baseline_slug, baseline_archive_sha, "122", "1"),
        )
        def archive_identity(
            source: str, slug: str, archive_sha: str, run: str, attempt: str,
            artifact_id: str, outer_digest: str,
        ) -> dict[str, str]:
            return {
                "source_sha": source,
                "release_slug": slug,
                "artifact_sha256": archive_sha,
                "release_json_sha256": "6" * 64,
                "outer_artifact_id": artifact_id,
                "outer_artifact_digest": outer_digest,
                "run_id": run,
                "run_attempt": attempt,
            }

        compat_value = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-compatibility",
            "status": "passed",
            "baseline": archive_identity(
                self.baseline_sha, self.baseline_slug, baseline_archive_sha, "122", "1",
                "9000", "sha256:" + "b" * 64,
            ),
            "candidate": archive_identity(
                self.target_sha, self.target_slug, self.archive_sha, "123", "2",
                "9001", "sha256:" + "c" * 64,
            ),
            "alembic": {
                "baseline_head": "head_a", "candidate_head": "head_a",
                "baseline_revisions_sha256": "7" * 64,
                "candidate_revisions_sha256": "7" * 64,
                "revision_count": 1,
            },
            "checks": dict(input_guard.BASELINE_COMPATIBILITY_CHECKS),
        }
        compat_raw = _json_bytes(compat_value)
        input_guard.validate_baseline_compatibility_receipt(
            compat_value,
            hashlib.sha256(compat_raw).hexdigest(),
            baseline_archive=compat_value["baseline"],
            candidate_archive=compat_value["candidate"],
        )
        self.compat_receipt = self._store_receipt(
            f"baseline-compatibility/{self.baseline_slug}", compat_raw
        )

    def tearDown(self) -> None:
        self.lock.cleanup()
        if self.bootstrap_parent.is_dir() and not self.bootstrap_parent.is_symlink():
            shutil.rmtree(self.bootstrap_parent)
        self.temp.cleanup()

    def _store_receipt(self, relative_parent: str, raw: bytes) -> Path:
        digest = hashlib.sha256(raw).hexdigest()
        path = self.shared / relative_parent / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        path.chmod(0o600)
        return path

    def _environment(self, *, compatibility_sha: str | None = None) -> dict[str, str]:
        compat_digest = compatibility_sha or hashlib.sha256(self.compat_receipt.read_bytes()).hexdigest()
        return {
            "PLATFORM_CANDIDATE_SOURCE_SHA": self.target_sha,
            "PLATFORM_CANDIDATE_ARTIFACT_SHA256": self.archive_sha,
            "PLATFORM_CANDIDATE_CI_RECEIPT_PATH": str(self.candidate_receipt),
            "PLATFORM_CANDIDATE_CI_RECEIPT_SHA256": self.candidate_receipt.stem,
            "PLATFORM_BASELINE_SOURCE_SHA": self.baseline_sha,
            "PLATFORM_BASELINE_ARTIFACT_SHA256": "9" * 64,
            "PLATFORM_BASELINE_CI_RECEIPT_PATH": str(self.baseline_receipt),
            "PLATFORM_BASELINE_CI_RECEIPT_SHA256": self.baseline_receipt.stem,
            "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH": str(self.compat_receipt),
            "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256": compat_digest,
        }

    def _run(self, env: dict[str, str], *, resume: bool = False) -> subprocess.CompletedProcess[str]:
        child_env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": str(self.root),
            **env,
        }
        args = ["--resume", "--app-dir", str(self.app)] if resume else [
            "--artifact", str(self.archive), "--app-dir", str(self.app),
            "--bootstrap-release", str(self.bootstrap_release),
        ]
        return subprocess.run(
            [
                "/bin/bash", str(self.tools / "platform_release_deploy.sh"), *args,
            ],
            text=True,
            capture_output=True,
            env=child_env,
            timeout=60,
            check=False,
        )

    def test_missing_wrong_digest_and_skipped_compatibility_proof_fail_before_preflight(self) -> None:
        cases = (
            ("archive checksum mismatch", "archive-checksum-mismatch"),
            ("candidate receipt missing", "candidate-missing"),
            ("candidate receipt digest mismatch", "candidate-wrong-digest"),
            ("baseline receipt missing", "baseline-missing"),
            ("baseline receipt digest mismatch", "baseline-wrong-digest"),
            ("compatibility receipt missing", "compatibility-missing"),
            ("compatibility receipt digest mismatch", "compatibility-wrong-digest"),
            ("compatibility proof skipped", "compatibility-skipped"),
        )
        for label, variant in cases:
            with self.subTest(case=label):
                if self.preflight_log.exists():
                    self.preflight_log.unlink()
                env = self._environment()
                if variant == "candidate-missing":
                    env["PLATFORM_CANDIDATE_CI_RECEIPT_PATH"] = str(self.shared / "missing.json")
                elif variant == "archive-checksum-mismatch":
                    env["PLATFORM_CANDIDATE_ARTIFACT_SHA256"] = "0" * 64
                elif variant == "candidate-wrong-digest":
                    env["PLATFORM_CANDIDATE_CI_RECEIPT_SHA256"] = "0" * 64
                elif variant == "baseline-missing":
                    env["PLATFORM_BASELINE_CI_RECEIPT_PATH"] = str(self.shared / "missing.json")
                elif variant == "baseline-wrong-digest":
                    env["PLATFORM_BASELINE_CI_RECEIPT_SHA256"] = "0" * 64
                elif variant == "compatibility-missing":
                    env["PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH"] = str(self.shared / "missing.json")
                elif variant == "compatibility-wrong-digest":
                    env["PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256"] = "0" * 64
                elif variant == "compatibility-skipped":
                    env.pop("PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH", None)
                    env.pop("PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256", None)
                result = self._run(env)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("class=candidate_gate", result.stderr)
                expected_stage = (
                    "archive_checksum"
                    if variant == "archive-checksum-mismatch"
                    else "acceptance_binding"
                )
                self.assertIn(
                    f"RELEASE_DEPLOY_DIAG schema=1 status=failed stage={expected_stage}",
                    result.stderr,
                )
                self.assertFalse(self.preflight_log.exists(), result.stdout + result.stderr)
                self.assertEqual((self.app / "current").resolve(), self.releases / self.baseline_slug)
                self.assertFalse((self.shared / ".release-operation.json").exists())

    def test_exact_target_baseline_and_compatibility_receipts_reach_preflight_before_mutation(self) -> None:
        empty_app = self.root / "empty-preflight-app"
        empty_app.mkdir()
        diagnostic_fd_output = self.root / "preflight-phase.txt"
        preflight_probe = subprocess.run(
            [
                "/bin/bash",
                "-c",
                'exec 3>"$1"; shift; exec /bin/bash "$@"',
                "preflight-phase-capture",
                str(diagnostic_fd_output),
                str(TOOLS_ROOT / "platform_release_preflight.sh"),
                "--app-dir",
                str(empty_app),
                "--diagnostic-fd",
                "3",
            ],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(preflight_probe.returncode, 1, preflight_probe.stdout + preflight_probe.stderr)
        self.assertEqual(
            diagnostic_fd_output.read_text(encoding="ascii"),
            "RELEASE_PREFLIGHT_DIAG schema=1 status=failed phase=release_layout\n",
        )

        preflight = self.tools / "platform_release_preflight.sh"
        preflight.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            f"printf '%s\\n' preflight >> {str(self.preflight_log)!r}\n"
            "printf '%s\\n' 'RELEASE_PREFLIGHT_DIAG schema=1 status=failed phase=db_warmup' >&3\n"
            "printf '%s\\n' 'secret-sentinel-must-not-forward' >&2\n"
            "exit 41\n",
            encoding="ascii",
        )
        preflight.chmod(0o755)
        result = self._run(self._environment())
        self.assertEqual(result.returncode, 41, result.stdout + result.stderr)
        self.assertEqual(self.preflight_log.read_text(encoding="ascii"), "preflight\n")
        self.assertIn(
            "RELEASE_DEPLOY_DIAG schema=1 status=failed stage=quiet_preflight phase=db_warmup",
            result.stderr,
        )
        self.assertNotIn("secret-sentinel-must-not-forward", result.stdout + result.stderr)
        self.assertEqual((self.app / "current").resolve(), self.releases / self.baseline_slug)
        self.assertFalse((self.shared / ".release-operation.json").exists())

        self.preflight_log.unlink()
        preflight.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            f"printf '%s\\n' preflight >> {str(self.preflight_log)!r}\n"
            "printf '%s%0300d\\n' 'RELEASE_PREFLIGHT_DIAG schema=1 status=failed phase=db_warmup ' 0 >&3\n"
            "printf '%s\\n' 'RELEASE_PREFLIGHT_DIAG schema=1 status=failed phase=db_warmup' >&3\n"
            "printf '%s\\n' 'secret-sentinel-must-not-forward' >&2\n"
            "exit 41\n",
            encoding="ascii",
        )
        preflight.chmod(0o755)
        malformed_result = self._run(self._environment())
        self.assertEqual(malformed_result.returncode, 41, malformed_result.stdout + malformed_result.stderr)
        self.assertIn(
            "RELEASE_DEPLOY_DIAG schema=1 status=failed stage=quiet_preflight phase=unknown",
            malformed_result.stderr,
        )
        self.assertNotIn(
            "secret-sentinel-must-not-forward",
            malformed_result.stdout + malformed_result.stderr,
        )
        self.assertEqual((self.app / "current").resolve(), self.releases / self.baseline_slug)
        self.assertFalse((self.shared / ".release-operation.json").exists())

    def test_artifact_path_closes_before_quiesce_and_opens_only_after_host_pass(self) -> None:
        """Run the real controller from artifact through commit with host tools isolated."""
        events = self.root / "fresh-events.log"
        service_state = self.root / "services.json"
        health_started = max(1, time.monotonic_ns() // 1000 - 2_000_000)
        service_state.write_text(json.dumps({
            "active": {
                "deadlock-api": True, "deadlock-worker": True, "deadlock-web": True,
                "deadlock-cloudflare-ips.timer": True,
                "deadlock-operator-storage-retention.timer": False,
            },
            "enabled": {
                "deadlock-api": True, "deadlock-worker": True, "deadlock-web": True,
                "deadlock-cloudflare-ips.timer": True,
                "deadlock-operator-storage-retention.timer": False,
            },
            "health_monitor": {
                "service": {
                    "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                    "ExecMainCode": "1", "ExecMainStatus": "0", "MainPID": "0",
                    "ControlPID": "0", "InvocationID": "a" * 32,
                    "ExecMainStartTimestampMonotonic": str(health_started),
                    "ExecMainExitTimestampMonotonic": str(health_started + 1_000),
                    "ExecStart": (
                        "{ path=/opt/oldsparky/platform/shared/venv/bin/python ; "
                        "argv[]=/opt/oldsparky/platform/shared/venv/bin/python "
                        "/opt/oldsparky/platform/current/tools/platform_health_monitor.py "
                        "--disk-min-free-gib 5 --disk-max-used-percent 90 ; "
                        "ignore_errors=no ; start_time=[old] ; stop_time=[old] ; pid=0 ; "
                        "code=exited ; status=0 }"
                    ),
                    "Id": "deadlock-health-monitor.service",
                    "FragmentPath": "/etc/systemd/system/deadlock-health-monitor.service",
                    "DropInPaths": "", "NeedDaemonReload": "no", "LoadState": "loaded",
                    "UnitFileState": "static", "Type": "oneshot", "RemainAfterExit": "no",
                    "Restart": "no", "TimeoutStartUSec": "1min 30s",
                },
                "timer": {
                    "Id": "deadlock-health-monitor.timer",
                    "FragmentPath": "/etc/systemd/system/deadlock-health-monitor.timer",
                    "DropInPaths": "", "NeedDaemonReload": "no",
                    "Unit": "deadlock-health-monitor.service",
                    "ActiveState": "active", "SubState": "waiting",
                    "UnitFileState": "enabled", "LastTriggerUSecMonotonic": "0",
                    "NextElapseUSecMonotonic": str(health_started + 3_600_000_000) + "us",
                    "RandomizedDelayUSec": "30s", "AccuracyUSec": "15s",
                    "Persistent": "yes",
                },
            },
        }), encoding="ascii")

        # Redirect only calls whose real effects are host systemd, curl, the
        # installer and public-gate/Nginx. The controller and journal remain real.
        deploy = self.tools / "platform_release_deploy.sh"
        deploy_text = deploy.read_text(encoding="utf-8")
        systemctl = self.root / "systemctl-fixture"
        deploy_text = deploy_text.replace(
            'SYSTEMCTL_BIN="/usr/bin/systemctl"',
            f"SYSTEMCTL_BIN={shlex.quote(str(systemctl))}",
        )
        deploy_text = deploy_text.replace("/usr/bin/curl", str(self.root / "curl-fixture"))
        deploy.write_text(deploy_text, encoding="utf-8")
        deploy.chmod(0o755)

        def write_executable(path: Path, source: str) -> None:
            path.write_text(source, encoding="utf-8")
            path.chmod(0o755)

        systemctl_source = """#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
state_path = Path(__SERVICE_STATE_PATH__)
event_path = Path(__EVENT_LOG_PATH__)
state = json.loads(state_path.read_text())
args = sys.argv[1:]
with event_path.open('a', encoding='ascii') as out: out.write('systemd:' + ' '.join(args) + '\\n')
if args and args[0] == 'list-jobs':
    print('No jobs running.')
    raise SystemExit(0)
if args and args[0] == 'show':
    unit = args[2]
    if unit == 'deadlock-health-monitor.service':
        properties = dict(state['health_monitor']['service'])
    elif unit == 'deadlock-health-monitor.timer':
        properties = dict(state['health_monitor']['timer'])
        next_elapse = properties['NextElapseUSecMonotonic']
        properties['TimersMonotonic'] = [
            '{ OnBootUSec=5min; next_elapse=' + next_elapse + ' }',
            '{ OnUnitActiveUSec=5min; next_elapse=' + next_elapse + ' }',
        ]
    else:
        raise SystemExit(3)
    requested = args[-1].partition('=')[2].split(',')
    for key in requested:
        if key not in properties:
            raise SystemExit(4)
        values = properties[key] if key == 'TimersMonotonic' else [properties[key]]
        for value in values:
            print(key + '=' + value)
    raise SystemExit(0)
op, *units = args
status = 0
for unit in units:
    if op == 'is-active':
        value = state['active'].get(unit, False)
        print('active' if value else 'inactive')
        status = 0 if value else 3
    elif op == 'is-enabled':
        value = state['enabled'].get(unit, False)
        print('enabled' if value else 'disabled')
        status = 0 if value else 1
    elif op in ('start', 'restart'):
        state['active'][unit] = True
        if op == 'start' and unit == 'deadlock-health-monitor.service':
            started = time.monotonic_ns() // 1000
            health = state['health_monitor']['service']
            health.update({
                'ActiveState':'inactive', 'SubState':'dead', 'Result':'success',
                'ExecMainCode':'1', 'ExecMainStatus':'0', 'MainPID':'0', 'ControlPID':'0',
                'InvocationID':'b'*32,
                'ExecMainStartTimestampMonotonic':str(started),
                'ExecMainExitTimestampMonotonic':str(started + 1000),
                'ExecStart':(
                    '{ path=/opt/oldsparky/platform/shared/venv/bin/python ; '
                    'argv[]=/opt/oldsparky/platform/shared/venv/bin/python '
                    '/opt/oldsparky/platform/current/tools/platform_health_monitor.py '
                    '--disk-min-free-gib 5 --disk-max-used-percent 90 ; '
                    'ignore_errors=no ; start_time=[new] ; stop_time=[new] ; pid=0 ; '
                    'code=exited ; status=0 }'
                ),
            })
    elif op == 'stop': state['active'][unit] = False
    elif op == 'enable': state['enabled'][unit] = True
    elif op == 'disable': state['enabled'][unit] = False
state_path.write_text(json.dumps(state))
raise SystemExit(status)
"""
        for marker, fixture_path in (
            ("__SERVICE_STATE_PATH__", service_state),
            ("__EVENT_LOG_PATH__", events),
        ):
            systemctl_source = systemctl_source.replace(marker, repr(str(fixture_path)))
        write_executable(systemctl, systemctl_source)
        write_executable(self.root / "curl-fixture", """#!/usr/bin/env bash
printf 'ready\\n' >> "$PLATFORM_TEST_EVENT_LOG"
exit 0
""")

        preflight = self.tools / "platform_release_preflight.sh"
        write_executable(preflight, "#!/usr/bin/env bash\nprintf 'preflight\\n' >> \"$PLATFORM_TEST_EVENT_LOG\"\nexit 0\n")
        artifact_validator = self.tools / "platform_validate_release_artifact.py"
        write_executable(artifact_validator, f"""#!/usr/bin/env python3
import os, sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
if (args.get('--artifact') != {str(self.archive)!r}
        or args.get('--checksum') != {str(self.archive.with_name(f'{self.archive.name}.sha256'))!r}
        or args.get('--release-slug') != {self.target_slug!r}
        or args.get('--expected-source-commit') != {self.target_sha!r}):
    raise SystemExit(92)
with open(os.environ['PLATFORM_TEST_EVENT_LOG'], 'a') as out:
    out.write('artifact-validation\\n')
""")
        runtime = self.tools / "platform_live_qa_runtime_install.py"
        write_executable(runtime, """#!/usr/bin/env python3
import os, sys
with open(os.environ['PLATFORM_TEST_EVENT_LOG'], 'a') as out: out.write('runtime:' + sys.argv[1] + '\\n')
""")
        migration = self.tools / "platform_run_alembic.sh"
        shutil.copy2(TOOLS_ROOT / "platform_runtime_common.sh", self.tools)
        shutil.copy2(TOOLS_ROOT / "platform_safe_env_exec.py", self.tools)
        write_executable(migration, """#!/usr/bin/env bash
set -euo pipefail
TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$TOOLS_DIR/platform_runtime_common.sh"
if [[ "${1:-}" == "--controller-preflight" ]]; then
  platform_load_env_file
  [[ "${PLATFORM_RELEASE_CONTROLLER:-}" == "1" && "${PLATFORM_ENVIRONMENT:-}" == "production" ]] || {
    printf 'RELEASE_ALEMBIC_PREFLIGHT schema=1 status=failed reason=production_context\\n' >&2
    exit 1
  }
  printf 'RELEASE_ALEMBIC_PREFLIGHT schema=1 status=passed\\n'
  exit 0
fi
printf 'migration\\n' >> "$PLATFORM_TEST_EVENT_LOG"
exit 0
""")
        units = self.tools / "platform_install_systemd_units.sh"
        write_executable(units, "#!/usr/bin/env bash\nprintf 'unit-install\\n' >> \"$PLATFORM_TEST_EVENT_LOG\"\nexit 0\n")
        installer = self.tools / "platform_release_install.sh"
        write_executable(installer, f"""#!/usr/bin/env bash
set -eu
archive="$2"; app="$3"; slug="$(basename "$archive" .tar.gz)"
tool_dir="$(cd "$(dirname "$0")" && pwd)"
candidate="$app/releases/$slug"
printf 'stage\\n' >> "$PLATFORM_TEST_EVENT_LOG"
mkdir -p "$candidate/.rollback"
printf 'fixture\\n' > "$candidate/requirements-platform.freeze.txt"
chmod 0444 "$candidate/requirements-platform.freeze.txt"
printf '%s\\n' "$app/releases/{self.baseline_slug}" > "$candidate/.rollback/previous-release"
printf 'unchanged\\n' > "$candidate/.rollback/venv-transition"
sha256sum "$candidate/requirements-platform.freeze.txt" | awk '{{print $1}}' > "$candidate/.rollback/shared-freeze.sha256"
chmod 0600 "$candidate/.rollback/previous-release" "$candidate/.rollback/venv-transition" "$candidate/.rollback/shared-freeze.sha256"
printf '{{"release_slug":"{self.target_slug}","source_git_commit":"{self.target_sha}"}}\\n' > "$candidate/RELEASE.json"
/usr/bin/python3 -I "$tool_dir/platform_release_transaction.py" promote-quiesce --state "$app/shared/.release-operation.json" --candidate-release "$candidate" --shared-venv "$app/shared/venv" --peer "$app/shared/.venv-install-{self.target_slug}.none" --snapshot "$candidate/.rollback/shared-venv-before-install" --transition none
/usr/bin/python3 -I "$tool_dir/platform_release_transaction.py" phase --state "$app/shared/.release-operation.json" --expected prepared --phase venv-transitioned
/usr/bin/python3 -I "$tool_dir/platform_release_transaction.py" phase --state "$app/shared/.release-operation.json" --expected venv-transitioned --phase staged
""")

        # Fake gate command writes the exact private receipt schemas consumed
        # by the real transaction reader; close captures the durable journal
        # digest before any fake service stop happens.
        gate = self.tools / "platform_nginx_public_gate.py"
        write_executable(gate, """#!/usr/bin/env python3
import hashlib, json, os, runpy, sys
from pathlib import Path
def _validate_candidate_host_proof_contract(proof):
    return runpy.run_path('GATE_TOOLS_PATH')['_validate_candidate_host_proof_contract'](proof)
args = sys.argv[1:] if __name__ == '__main__' else ['__contract_import__', '--app-dir', '/tmp', '--transaction-state', '/tmp/state', '--receipt', '/tmp/receipt']
command = args[0]
opts = {}
index = 1
while index < len(args):
    if args[index] == '--diagnostic':
        index += 1
        continue
    if index + 1 >= len(args) or args[index + 1].startswith('--'):
        raise SystemExit(2)
    opts[args[index]] = args[index + 1]
    index += 2
shared = Path(opts['--app-dir']) / 'shared'
state_path = Path(opts['--transaction-state'])
gate_path = Path(opts['--receipt'])
events = Path(os.environ['PLATFORM_TEST_EVENT_LOG'])
def log(name):
    with events.open('a') as out: out.write(name + '\\n')
if command == 'close':
    state = json.loads(state_path.read_text())
    raw = state_path.read_bytes()
    intent = {'schema_version':2,'state':'closing','operation':'install',
      'operation_id':'a'*32,'app_dir':str(Path(opts['--app-dir']).resolve()),
      'current_before':state.get('current_before'),'previous_before':state.get('previous_before'),
      'candidate_release':state['candidate_release'],'candidate_source_sha':state['candidate_source_sha'],
      'candidate_artifact_sha256':state['candidate_artifact_sha256'],
      'candidate_ci_receipt_sha256':state['candidate_ci_receipt_sha256'],
      'baseline_compatibility_receipt_sha256':state['baseline_compatibility_receipt_sha256'],
      'baseline_ci_receipt_sha256':state['baseline_ci_receipt_sha256'],'prior_open_receipt_sha256':None,
      'quiesce_state_sha256':hashlib.sha256(raw).hexdigest(),
      'vhost_path':'/etc/nginx/sites-available/deadlock-platform',
      'vhost_before':{'sha256':'9'*64,'device':1,'inode':2,'mode':0o644,'owner':0},
      'gate_snippet_before':None,'maintenance_sha256':'a'*64,'nginx_master_pid':123,'old_workers':[],
      'nginx_generation_identity':{'control_group':'/system.slice/nginx.service',
        'root_device':1,'root_inode':2,'slice_device':1,'slice_inode':3,
        'group_device':1,'group_inode':4,'unit_sha256':'b'*64,'master_pid':123,
        'processes':[{'pid':123,'start_time':5}]},
      'drain_timeout_seconds':120,'created_unix_ns':1}
    value = dict(intent)
    value.pop('nginx_generation_identity')
    value.update({'state':'closed','closed_unix_ns':2,
      'maintenance_vhost_identity':{'sha256':'c'*64,'mode':0o644,'owner':0},
      'closed_receipt_sha256':hashlib.sha256((json.dumps(intent,sort_keys=True,separators=(',',':'))+'\\n').encode()).hexdigest(),
      'gate_snippet_current_identity':{'sha256':'d'*64,'mode':0o644,'owner':0},
      'nginx_generation_stop_proof':{'unit':'nginx.service','unit_sha256':'e'*64,
        'old_master_pid':123,'stopped_control_group':'/system.slice/nginx.service',
        'generation_absent':True,'listeners_absent':[80,443,8443],
        'new_master_pid':124,'verified_unix_ns':2}})
    gate_path.write_text(json.dumps(value,sort_keys=True,separators=(',',':'))+'\\n'); gate_path.chmod(0o600); log('close')
elif command == 'verify-closed':
    state = json.loads(state_path.read_text())
    log('verify-closed:' + state['phase'])
elif command == 'stage-candidate-public':
    state = json.loads(state_path.read_text()); gate = json.loads(gate_path.read_text())
    fields = {'candidate_vhost_sha256':'1'*64,'candidate_source_vhost_sha256':'2'*64,'candidate_renderer_sha256':'3'*64,'candidate_nginx_dependencies_sha256':'4'*64,'candidate_static_sha256':'5'*64,'public_listener_inventory_sha256':'6'*64,'candidate_unit_config_sha256':'7'*64,'candidate_unit_config_policy':'stable-config-v1'}
    value = {'schema_version':2,'kind':'platform-public-gate-stage','operation_id':gate['operation_id'],'closed_receipt_sha256':hashlib.sha256(gate_path.read_bytes()).hexdigest(),'candidate_release':state['candidate_release'],'candidate_source_sha':state['candidate_source_sha'],'candidate_artifact_sha256':state['candidate_artifact_sha256'],'candidate_ci_receipt_sha256':state['candidate_ci_receipt_sha256'],**fields}
    path = shared / '.release-public-gate-stage.json'; path.write_text(json.dumps(value,sort_keys=True,separators=(',',':'))+'\\n'); path.chmod(0o600); log('stage-public')
elif command == 'open':
    gate = json.loads(gate_path.read_text()); state = json.loads(state_path.read_text())
    proof_raw = (shared / '.candidate-host-gate.json').read_bytes()
    proof_digest = hashlib.sha256(proof_raw).hexdigest()
    if proof_digest != state['candidate_host_receipt_sha256']: raise SystemExit(10)
    gate['closing_intent_sha256'] = gate['closed_receipt_sha256']
    gate['closed_receipt_sha256'] = state['public_gate_receipt_sha256']
    gate['candidate_host_proof_sha256'] = proof_digest
    gate['state'] = 'opened'; gate['opened_unix_ns'] = 3
    gate['candidate_vhost_identity'] = {'sha256':'f'*64,'mode':0o644,'owner':0}
    gate['gate_snippet_open_identity'] = {'sha256':'0'*64,'mode':0o644,'owner':0}
    gate_path.write_text(json.dumps(gate,sort_keys=True,separators=(',',':'))+'\\n'); gate_path.chmod(0o600); log('open')
elif command == '__contract_import__': pass
else: raise SystemExit(9)
""")
        gate.write_text(gate.read_text(encoding="ascii").replace(
            "GATE_TOOLS_PATH", str(TOOLS_ROOT / "platform_nginx_public_gate.py")
        ), encoding="ascii")
        gate.chmod(0o755)
        host_smoke = self.tools / "platform_candidate_host_smoke.py"
        write_executable(host_smoke, """#!/usr/bin/env python3
import hashlib, json, os, runpy, sys
from pathlib import Path
args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
app=Path(args['--app-dir']); shared=app/'shared'; state=json.loads(Path(args['--transaction-state']).read_text())
gate_path=Path(args['--gate-receipt']); stage_path=Path(args['--stage-receipt']); gate=json.loads(gate_path.read_text()); stage=json.loads(stage_path.read_text())
gate_tools=runpy.run_path('GATE_TOOLS_PATH')
preopen={'schema_version':1,'kind':'platform-candidate-preopen-deploy-smoke','status':'passed',
 'operation_id':gate['operation_id'],'candidate_release':state['candidate_release'],
 'candidate_source_sha':state['candidate_source_sha'],'candidate_artifact_sha256':state['candidate_artifact_sha256'],
 'candidate_ci_receipt_sha256':state['candidate_ci_receipt_sha256'],'expected_csp_mode':'enforce',
 'check_set_version':gate_tools['PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION'],
 'check_ids':list(gate_tools['PREOPEN_DEPLOY_SMOKE_CHECKS']),
 'checks':{name:True for name in gate_tools['PREOPEN_DEPLOY_SMOKE_CHECKS']},'result_sha256':'a'*64,
 'private_edge':{'scheme':'https','host':'old-sparky.com','connect_address':'127.0.0.1','port':8443,
 'tls_server_name':'old-sparky.com','certificate_sha256':'b'*64,'readiness_policy_sha256':'c'*64}}
fields=('candidate_vhost_sha256','candidate_source_vhost_sha256','candidate_renderer_sha256','candidate_nginx_dependencies_sha256','candidate_static_sha256','public_listener_inventory_sha256','candidate_unit_config_sha256','candidate_unit_config_policy')
proof={'schema_version':3,'kind':'platform-candidate-host-gate','status':'passed','operation_id':gate['operation_id'],'gate_receipt_sha256':hashlib.sha256(gate_path.read_bytes()).hexdigest(),'candidate_release':state['candidate_release'],'candidate_source_sha':state['candidate_source_sha'],'candidate_artifact_sha256':state['candidate_artifact_sha256'],'candidate_ci_receipt_sha256':state['candidate_ci_receipt_sha256'],'current_before':state['current_before'],'previous_before':state['previous_before'],'checks':{name:True for name in gate_tools['REQUIRED_HOST_CHECKS']},'public_gate_stage_receipt_sha256':hashlib.sha256(stage_path.read_bytes()).hexdigest(),'baseline_compatibility_receipt_sha256':state['baseline_compatibility_receipt_sha256'],'baseline_ci_receipt_sha256':state['baseline_ci_receipt_sha256'],'preopen_deploy_smoke':preopen,'preopen_deploy_smoke_sha256':hashlib.sha256((json.dumps(preopen,sort_keys=True,separators=(',',':'))+'\\n').encode()).hexdigest()}
proof.update({name:stage[name] for name in fields}); out=Path(args['--output']); out.write_text(json.dumps(proof,sort_keys=True,separators=(',',':'))+'\\n'); out.chmod(0o600)
with open(os.environ['PLATFORM_TEST_EVENT_LOG'],'a') as stream: stream.write('preopen-smoke\\n')
with open(os.environ['PLATFORM_TEST_EVENT_LOG'],'a') as stream: stream.write('host-pass\\n')
""".replace("GATE_TOOLS_PATH", str(TOOLS_ROOT / "platform_nginx_public_gate.py")))
        venv_python = self.shared / "venv" / "bin" / "python"
        write_executable(venv_python, """#!/usr/bin/env python3
import os, sys
script = next((item for item in sys.argv[1:] if item.endswith('.py')), '')
name = script.split('/')[-1]
action = next((item for item in sys.argv[1:] if item in ('preflight','apply','reconcile')), '')
if name == 'platform_candidate_host_smoke.py':
    import runpy
    sys.argv = [script] + sys.argv[sys.argv.index(script) + 1:]
    runpy.run_path(script, run_name='__main__')
    raise SystemExit(0)
if name == 'platform_deploy_smoke.py':
    event = 'edge-monitor' if '--edge-monitor-only' in sys.argv else 'preopen-smoke'
    with open(os.environ['PLATFORM_TEST_EVENT_LOG'],'a') as out: out.write(event+'\\n')
    if '--edge-monitor-only' in sys.argv: raise SystemExit(17)
    raise SystemExit(0)
event = {'platform_install_nginx.py':'nginx-install',
         'platform_live_qa_runtime_install.py':'runtime:'+action}.get(name)
if event is None: raise SystemExit(8)
with open(os.environ['PLATFORM_TEST_EVENT_LOG'],'a') as out: out.write(event+'\\n')
""")

        (self.shared / ".env.platform").write_text(
            "PLATFORM_ENVIRONMENT=production\nPLATFORM_TESTING=1\n",
            encoding="ascii",
        )
        (self.shared / ".env.platform").chmod(0o600)
        result = self._run({
            **self._environment(),
            "PLATFORM_EXPECTED_TARGET_SHA": self.target_sha,
            "PLATFORM_TEST_EVENT_LOG": str(events),
            "PLATFORM_TEST_SERVICE_STATE": str(service_state),
            "PLATFORM_PUBLIC_EDGE_ORIGIN": "https://edge.invalid",
            # The real supervisor injects this bounded budget before invoking
            # the controller; this direct controller fixture supplies the same
            # contract with a short-lived monotonic deadline.
            "PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS": str(time.monotonic_ns() + 3600 * 1_000_000_000),
        })
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        opened_receipt = public_gate._load_receipt(self.shared / ".release-public-gate.json")
        self.assertEqual(opened_receipt["state"], "opened")
        self.assertEqual(len(opened_receipt["closing_intent_sha256"]), 64)
        self.assertTrue(all(character in "0123456789abcdef" for character in opened_receipt["closing_intent_sha256"]))
        stage_receipt = json.loads((self.shared / ".release-public-gate-stage.json").read_bytes())
        self.assertEqual(opened_receipt["closed_receipt_sha256"], stage_receipt["closed_receipt_sha256"])
        observed = events.read_text(encoding="ascii").splitlines()
        self.assertEqual(
            [event for event in observed if event.startswith("verify-closed:")],
            ["verify-closed:quiesce-pending", "verify-closed:staged"],
        )
        self.assertLess(observed.index("artifact-validation"), observed.index("close"))
        self.assertLess(
            observed.index("artifact-validation"),
            observed.index("systemd:stop deadlock-cloudflare-ips.timer"),
        )
        self.assertLess(
            observed.index("verify-closed:staged"), observed.index("migration"),
        )
        self.assertLess(observed.index("close"), observed.index("systemd:stop deadlock-cloudflare-ips.timer"))
        self.assertLess(observed.index("systemd:stop deadlock-api deadlock-worker deadlock-web"), observed.index("stage"))
        self.assertLess(observed.index("runtime:reconcile"), observed.index("nginx-install"))
        self.assertLess(observed.index("preopen-smoke"), observed.index("host-pass"))
        self.assertLess(observed.index("host-pass"), observed.index("open"))
        health_start = "systemd:start deadlock-health-monitor.service"
        self.assertEqual(observed.count(health_start), 1, observed)
        self.assertLess(observed.index("host-pass"), observed.index(health_start))
        self.assertLess(observed.index(health_start), observed.index("open"))
        self.assertLess(observed.index("open"), observed.index("edge-monitor"))
        open_index = observed.index("open")
        self.assertLess(observed.index("systemd:restart deadlock-api deadlock-worker deadlock-web"), open_index)
        readiness_events = [i for i, event in enumerate(observed) if event == "ready"]
        self.assertGreaterEqual(len(readiness_events), 2)
        self.assertLess(readiness_events[-1], open_index)
        self.assertFalse(any(event.startswith("systemd:") for event in observed[open_index + 1:]), observed)
        self.assertEqual((self.app / "current").resolve(), self.releases / self.target_slug)
        self.assertFalse((self.shared / ".release-operation.json").exists())
        marker = f"RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment release_slug={self.target_slug} source_sha={self.target_sha}"
        self.assertEqual(result.stdout.splitlines()[-1], marker)
        self.assertIn(
            f"RELEASE_EDGE_MONITOR schema=1 status=failed release_slug={self.target_slug} source_sha={self.target_sha}",
            result.stdout.splitlines(),
        )
        self.assertTrue(any(line.startswith("RELEASE_PHASE_TIMING schema=1 payload_b64=") for line in result.stdout.splitlines()[:-1]))

    def test_host_pass_blocks_api_death_and_resume_emits_final_candidate_marker(self) -> None:
        candidate = self.releases / self.target_slug
        candidate.mkdir()
        rollback = candidate / ".rollback"
        rollback.mkdir()
        freeze = candidate / "requirements-platform.freeze.txt"
        freeze.write_text("pip==fixture\n", encoding="ascii")
        freeze.chmod(0o444)
        (rollback / "previous-release").write_text(f"{self.releases / self.baseline_slug}\n", encoding="ascii")
        (rollback / "previous-release").chmod(0o600)
        (rollback / "venv-transition").write_text("unchanged\n", encoding="ascii")
        (rollback / "venv-transition").chmod(0o600)
        (rollback / "shared-freeze.sha256").write_text(
            hashlib.sha256(freeze.read_bytes()).hexdigest() + "\n", encoding="ascii"
        )
        (rollback / "shared-freeze.sha256").chmod(0o600)
        (candidate / "RELEASE.json").write_text(
            json.dumps({"release_slug": self.target_slug, "source_git_commit": self.target_sha}),
            encoding="ascii",
        )
        state = self.shared / ".release-operation.json"
        transaction.create_record(
            state,
            operation="install",
            app_dir=self.app,
            current_before=str(self.releases / self.baseline_slug),
            previous_before="",
            candidate_release=candidate,
            shared_venv=self.shared / "venv",
            peer=self.shared / f".venv-install-{self.target_slug}.0000",
            snapshot=rollback / "shared-venv-before-install",
            transition="none",
            remove_env_on_recovery=False,
        )
        transaction.set_phase(state, expected="prepared", phase="venv-transitioned")
        transaction.set_phase(state, expected="venv-transitioned", phase="staged")
        transaction.record_services(
            state,
            service_states=[
                "deadlock-api=active", "deadlock-worker=active", "deadlock-web=active",
            ],
            timer_active_before="active",
            service_enabled=[
                "deadlock-api=enabled", "deadlock-worker=enabled", "deadlock-web=enabled",
            ],
            timer_enabled_before="enabled",
        )
        record = transaction._load_record(state)
        operation_id = str(record["operation_id"])
        compatibility_sha = hashlib.sha256(self.compat_receipt.read_bytes()).hexdigest()
        gate_path = self.shared / ".release-public-gate.json"
        stage_path = self.shared / ".release-public-gate-stage.json"
        proof_path = self.shared / ".candidate-host-gate.json"
        fields = {
            "candidate_vhost_sha256": "1" * 64,
            "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64,
            "candidate_nginx_dependencies_sha256": "4" * 64,
            "candidate_static_sha256": "5" * 64,
            "public_listener_inventory_sha256": "6" * 64,
            "candidate_unit_config_sha256": "7" * 64,
            "candidate_unit_config_policy": "stable-config-v1",
        }
        quiesce_digest = "8" * 64
        _closed_gate, gate_raw = _closed_gate_fixture(
            app_dir=self.app,
            candidate=candidate,
            source_sha=self.target_sha,
            artifact_sha=self.archive_sha,
            candidate_ci_sha=self.candidate_receipt.stem,
            baseline_ci_sha=self.baseline_receipt.stem,
            compatibility_sha=compatibility_sha,
            current_before=str(self.releases / self.baseline_slug),
            previous_before=None,
            quiesce_sha=quiesce_digest,
            operation_id=operation_id,
        )
        gate_path.write_bytes(gate_raw)
        gate_path.chmod(0o600)
        gate_digest = hashlib.sha256(gate_raw).hexdigest()
        stage_raw = _json_bytes({
            "schema_version": 2,
            "kind": "platform-public-gate-stage",
            "operation_id": operation_id,
            "closed_receipt_sha256": gate_digest,
            "candidate_release": str(candidate),
            "candidate_source_sha": self.target_sha,
            "candidate_artifact_sha256": self.archive_sha,
            "candidate_ci_receipt_sha256": self.candidate_receipt.stem,
            **fields,
        })
        stage_path.write_bytes(stage_raw)
        stage_path.chmod(0o600)
        record.update({
            "phase": "nginx-pending",
            "candidate_source_sha": self.target_sha,
            "candidate_artifact_sha256": self.archive_sha,
            "candidate_ci_receipt_sha256": self.candidate_receipt.stem,
            "baseline_ci_receipt_sha256": self.baseline_receipt.stem,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
            "public_gate_operation_id": operation_id,
            "public_gate_receipt_sha256": gate_digest,
            "public_gate_quiesce_sha256": quiesce_digest,
        })
        transaction._write_record(state, transaction._record_for_write(record), creating=False)
        transaction.record_candidate_public_stage(state, stage_path=stage_path, gate_path=gate_path)
        preopen = {
            "schema_version": 1,
            "kind": "platform-candidate-preopen-deploy-smoke",
            "status": "passed",
            "operation_id": operation_id,
            "candidate_release": str(candidate),
            "candidate_source_sha": self.target_sha,
            "candidate_artifact_sha256": self.archive_sha,
            "candidate_ci_receipt_sha256": self.candidate_receipt.stem,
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
            "schema_version": 3,
            "kind": "platform-candidate-host-gate",
            "status": "passed",
            "operation_id": operation_id,
            "gate_receipt_sha256": gate_digest,
            "candidate_release": str(candidate),
            "candidate_source_sha": self.target_sha,
            "candidate_artifact_sha256": self.archive_sha,
            "candidate_ci_receipt_sha256": self.candidate_receipt.stem,
            "current_before": str(self.releases / self.baseline_slug),
            "previous_before": None,
            "checks": {name: True for name in public_gate.REQUIRED_HOST_CHECKS},
            "public_gate_stage_receipt_sha256": hashlib.sha256(stage_raw).hexdigest(),
            **fields,
            "baseline_ci_receipt_sha256": self.baseline_receipt.stem,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
            "preopen_deploy_smoke": preopen,
            "preopen_deploy_smoke_sha256": hashlib.sha256(_json_bytes(preopen)).hexdigest(),
        }
        proof_raw = _json_bytes(proof)
        proof_path.write_bytes(proof_raw)
        proof_path.chmod(0o600)
        transaction.record_candidate_host_pass(
            state, proof_path=proof_path, stage_path=stage_path, gate_path=gate_path
        )
        persisted = transaction._load_record(state)
        self.assertEqual(persisted["phase"], "host-smoke-passed")
        self.assertEqual(persisted["candidate_host_receipt_sha256"], hashlib.sha256(proof_raw).hexdigest())
        self.assertEqual(json.loads(gate_path.read_text(encoding="ascii"))["state"], "closed")

        baseline = self.releases / self.baseline_slug
        (self.app / "current").unlink()
        (self.app / "current").symlink_to(candidate)
        (self.app / "previous").symlink_to(baseline)
        snippet = self.root / "gate-snippet.conf"
        snippet.write_bytes(public_gate.PUBLIC_GATE_CLOSED_BYTES)
        snippet.chmod(0o644)
        def api_died_after_host_pass() -> None:
            raise public_gate.GateError("candidate API stopped after persisted host PASS")

        closed_receipt = dict(_closed_gate)

        with (
            mock.patch.object(public_gate, "_checked_absolute_directory", return_value=self.app),
            mock.patch.object(public_gate, "_checked_directory"),
            mock.patch.object(public_gate, "_canonical_release", return_value=candidate),
            mock.patch.object(public_gate, "_load_receipt", return_value=closed_receipt),
            mock.patch.object(public_gate, "_verify_staged_candidate"),
            mock.patch.object(public_gate, "_verify_bindings"),
            mock.patch.object(
                public_gate, "_pointer_target",
                side_effect=lambda _app, name: candidate if name == "current" else baseline,
            ),
            mock.patch.object(public_gate, "_parse_pointer_argument", return_value=baseline),
            mock.patch.object(public_gate, "_transaction_state", return_value=(persisted, b"fixture")),
            mock.patch.object(public_gate, "_closed_receipt_digest", return_value=gate_digest),
            mock.patch.object(public_gate, "_candidate_acceptance_receipt"),
            mock.patch.object(
                public_gate, "_read_regular",
                side_effect=lambda path, **_kwargs: (
                    (public_gate.PUBLIC_GATE_CLOSED_BYTES, snippet.stat())
                    if path == public_gate.PUBLIC_GATE_SNIPPET
                    else (proof_raw, proof_path.stat())
                ),
            ),
            mock.patch.object(
                public_gate, "_validate_stage_receipt_for_transaction",
                return_value=(json.loads(stage_raw), hashlib.sha256(stage_raw).hexdigest()),
            ),
            mock.patch.object(public_gate, "_validate_host_proof"),
            mock.patch.object(public_gate, "_run") as run_nginx,
            mock.patch.object(public_gate, "_local_probes", side_effect=api_died_after_host_pass),
        ):
            with self.assertRaisesRegex(
                public_gate.GateError, "API stopped after persisted host PASS"
            ):
                public_gate.open_gate(
                    app_dir=self.app,
                    expected_current=str(baseline),
                    expected_previous="none",
                    candidate_release=candidate,
                    transaction_state_path=state,
                    receipt_path=gate_path,
                    candidate_pass_receipt=proof_path,
                )
        self.assertEqual(run_nginx.call_args_list[0].args[0], [public_gate.NGINX_BIN, "-t"])
        self.assertFalse(any("reload" in call.args[0] for call in run_nginx.call_args_list))
        self.assertEqual(snippet.read_bytes(), public_gate.PUBLIC_GATE_CLOSED_BYTES)
        self.assertEqual(json.loads(gate_path.read_text(encoding="ascii"))["state"], "closed")
        self.assertEqual(transaction._load_record(state)["phase"], "host-smoke-passed")

        events = self.root / "resume-events.log"
        systemctl = self.root / "resume-systemctl-fixture"
        systemctl_calls = self.root / "resume-systemctl-calls.log"
        health_state = self.root / "resume-health-monitor-state.json"
        health_started = max(1, time.monotonic_ns() // 1000 - 2_000_000)
        health_state.write_text(json.dumps({
            "service": {
                "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                "ExecMainCode": "1", "ExecMainStatus": "0", "MainPID": "0",
                "ControlPID": "0", "InvocationID": "a" * 32,
                "ExecMainStartTimestampMonotonic": str(health_started),
                "ExecMainExitTimestampMonotonic": str(health_started + 1_000),
            },
            "timer": {
                "LastTriggerUSecMonotonic": "0",
                "NextElapseUSecMonotonic": str(health_started + 3_600_000_000) + "us",
            },
        }), encoding="ascii")
        systemctl_source = """#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
calls = Path(__SYSTEMCTL_CALLS_PATH__)
health_path = Path(__HEALTH_STATE_PATH__)
event_path = Path(__EVENT_LOG_PATH__)
args = sys.argv[1:]
with calls.open('a', encoding='ascii') as stream:
    stream.write(' '.join(args) + '\\n')
if args[0] == 'list-jobs':
    print('No jobs running.')
    raise SystemExit(0)
if args[0] == 'show':
    unit = args[2]
    health = json.loads(health_path.read_text())
    next_elapse = health['timer']['NextElapseUSecMonotonic']
    if unit == 'deadlock-health-monitor.service':
        properties = dict(health['service'])
        properties.update({
            'Id':'deadlock-health-monitor.service',
            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.service',
            'DropInPaths':'', 'NeedDaemonReload':'no', 'LoadState':'loaded',
            'UnitFileState':'static', 'Type':'oneshot', 'RemainAfterExit':'no',
            'Restart':'no', 'TimeoutStartUSec':'1min 30s',
            'ExecStart':(
                '{ path=/opt/oldsparky/platform/shared/venv/bin/python ; '
                'argv[]=/opt/oldsparky/platform/shared/venv/bin/python '
                '/opt/oldsparky/platform/current/tools/platform_health_monitor.py '
                '--disk-min-free-gib 5 --disk-max-used-percent 90 ; '
                'ignore_errors=no ; start_time=[old] ; stop_time=[old] ; pid=0 ; '
                'code=exited ; status=0 }'
            ),
        })
    elif unit == 'deadlock-health-monitor.timer':
        properties = dict(health['timer'])
        properties.update({
            'Id':'deadlock-health-monitor.timer',
            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.timer',
            'DropInPaths':'', 'NeedDaemonReload':'no',
            'Unit':'deadlock-health-monitor.service', 'ActiveState':'active',
            'SubState':'waiting', 'UnitFileState':'enabled',
            'NextElapseUSecMonotonic':next_elapse,
            'RandomizedDelayUSec':'30s', 'AccuracyUSec':'15s', 'Persistent':'yes',
            'TimersMonotonic':[
                '{ OnBootUSec=5min; next_elapse=' + next_elapse + ' }',
                '{ OnUnitActiveUSec=5min; next_elapse=' + next_elapse + ' }',
            ],
        })
    else:
        raise SystemExit(3)
    requested = args[-1].partition('=')[2].split(',')
    for key in requested:
        if key not in properties:
            raise SystemExit(4)
        values = properties[key] if key == 'TimersMonotonic' else [properties[key]]
        for value in values:
            print(key + '=' + value)
    raise SystemExit(0)
if args[:2] == ['start', 'deadlock-health-monitor.service']:
    health = json.loads(health_path.read_text())
    started = time.monotonic_ns() // 1000
    health['service'].update({
        'InvocationID': 'b'*32,
        'ExecMainStartTimestampMonotonic': str(started),
        'ExecMainExitTimestampMonotonic': str(started + 1000),
    })
    health_path.write_text(json.dumps(health, sort_keys=True))
    with event_path.open('a', encoding='ascii') as stream:
        stream.write('health-start\\n')
    raise SystemExit(0)
raise SystemExit(0)
"""
        for marker, fixture_path in (
            ("__SYSTEMCTL_CALLS_PATH__", systemctl_calls),
            ("__HEALTH_STATE_PATH__", health_state),
            ("__EVENT_LOG_PATH__", events),
        ):
            systemctl_source = systemctl_source.replace(marker, repr(str(fixture_path)))
        systemctl.write_text(systemctl_source, encoding="ascii")
        systemctl.chmod(0o755)
        deploy = self.tools / "platform_release_deploy.sh"
        deploy_text = deploy.read_text(encoding="utf-8")
        self.assertIn('SYSTEMCTL_BIN="/usr/bin/systemctl"', deploy_text)
        deploy.write_text(
            deploy_text.replace(
                'SYSTEMCTL_BIN="/usr/bin/systemctl"',
                f"SYSTEMCTL_BIN={shlex.quote(str(systemctl))}",
                1,
            ),
            encoding="utf-8",
        )
        deploy.chmod(0o755)
        fake_gate = self.tools / "platform_nginx_public_gate.py"
        fake_gate.write_text(
            "import hashlib, json, os, re, sys\n"
            "if len(sys.argv) < 2 or sys.argv[1] != 'open': raise SystemExit(9)\n"
            "args = dict(zip(sys.argv[2::2], sys.argv[3::2]))\n"
            "path = args['--receipt']; value = json.load(open(path))\n"
            "state_path = args['--transaction-state']; transaction = json.load(open(state_path))\n"
            "proof_path = os.path.join(os.path.dirname(path), '.candidate-host-gate.json')\n"
            "proof_digest = hashlib.sha256(open(proof_path, 'rb').read()).hexdigest()\n"
            "if proof_digest != transaction['candidate_host_receipt_sha256']: raise SystemExit(10)\n"
            "if value.get('state') == 'opened':\n"
            "    if (value.get('closed_receipt_sha256') != transaction['public_gate_receipt_sha256']\n"
            "            or value.get('candidate_host_proof_sha256') != proof_digest\n"
            "            or not re.fullmatch(r'[0-9a-f]{64}', value.get('closing_intent_sha256', ''))): raise SystemExit(11)\n"
            "    event = 'open-replay'\n"
            "else:\n"
            "    if value.get('state') != 'closed': raise SystemExit(12)\n"
            "    value['closing_intent_sha256'] = value['closed_receipt_sha256']\n"
            "    value['closed_receipt_sha256'] = transaction['public_gate_receipt_sha256']\n"
            "    value['candidate_host_proof_sha256'] = proof_digest\n"
            "    value['state'] = 'opened'; value['opened_unix_ns'] = 3\n"
            "    value['candidate_vhost_identity'] = {'sha256':'f'*64,'mode':0o644,'owner':0}\n"
            "    value['gate_snippet_open_identity'] = {'sha256':'0'*64,'mode':0o644,'owner':0}\n"
            "    open(path,'w').write(json.dumps(value,sort_keys=True,separators=(',',':'))+'\\n')\n"
            "    event = 'open'\n"
            "with open(os.environ['PLATFORM_TEST_EVENT_LOG'], 'a', encoding='ascii') as stream:\n"
            "    stream.write(event + '\\n')\n",
            encoding="ascii",
        )
        (self.tools / "platform_deploy_smoke.py").write_text("# controlled smoke boundary\n", encoding="ascii")
        resume_record_raw = state.read_bytes()
        resumed = self._run(
            {
                **self._environment(),
                "PLATFORM_TEST_EVENT_LOG": str(events),
            },
            resume=True,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        opened_receipt = public_gate._load_receipt(gate_path)
        self.assertEqual(opened_receipt["state"], "opened")
        self.assertEqual(opened_receipt["closing_intent_sha256"], closed_receipt["closed_receipt_sha256"])
        self.assertEqual(opened_receipt["closed_receipt_sha256"], gate_digest)
        self.assertEqual(opened_receipt["candidate_host_proof_sha256"], hashlib.sha256(proof_raw).hexdigest())
        self.assertEqual(
            events.read_text(encoding="ascii").splitlines(),
            ["health-start", "open", "edge-monitor"],
        )
        systemctl_commands = systemctl_calls.read_text(encoding="ascii").splitlines()
        self.assertEqual(
            systemctl_commands.count("start deadlock-health-monitor.service"), 1,
            systemctl_commands,
        )
        self.assertIn(
            "show --all deadlock-health-monitor.service --no-pager --property="
            + ",".join(systemd_state.HEALTH_MONITOR_PROPERTIES),
            systemctl_commands,
        )
        self.assertIn(
            "show --all deadlock-health-monitor.timer --no-pager --property="
            + ",".join(systemd_state.HEALTH_MONITOR_TIMER_PROPERTIES),
            systemctl_commands,
        )
        self.assertIn("list-jobs --no-pager --all", systemctl_commands)
        self.assertIn(
            f"RELEASE_EDGE_MONITOR schema=1 status=failed release_slug={self.target_slug} source_sha={self.target_sha}",
            resumed.stdout.splitlines(),
        )
        marker = (
            f"RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment "
            f"release_slug={self.target_slug} source_sha={self.target_sha}"
        )
        self.assertEqual(resumed.stdout.splitlines()[-1], marker)
        self.assertTrue(
            any(line.startswith("RELEASE_PHASE_TIMING schema=1 payload_b64=")
                for line in resumed.stdout.splitlines()[:-1]),
            resumed.stdout,
        )
        self.assertFalse((self.shared / ".release-operation.json").exists())
        self.assertFalse((self.shared / ".systemctl-events.log").exists())

        # Replay the same durable host-pass transaction after the public gate
        # opened but before the phase write. The shell reader must accept the
        # exact opened v2 receipt without repeating the health-monitor start.
        state.write_bytes(resume_record_raw)
        state.chmod(0o600)
        events.write_text("", encoding="ascii")
        systemctl_calls.write_text("", encoding="ascii")
        opened_resume = self._run(
            {
                **self._environment(),
                "PLATFORM_TEST_EVENT_LOG": str(events),
            },
            resume=True,
        )
        self.assertEqual(opened_resume.returncode, 0, opened_resume.stdout + opened_resume.stderr)
        replayed_receipt = public_gate._load_receipt(gate_path)
        self.assertEqual(replayed_receipt["state"], "opened")
        self.assertEqual(replayed_receipt["closing_intent_sha256"], closed_receipt["closed_receipt_sha256"])
        self.assertEqual(events.read_text(encoding="ascii").splitlines(), ["open-replay", "edge-monitor"])
        self.assertNotIn("start deadlock-health-monitor.service", systemctl_calls.read_text(encoding="ascii"))
        replay_marker = (
            f"RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment "
            f"release_slug={self.target_slug} source_sha={self.target_sha}"
        )
        self.assertEqual(opened_resume.stdout.splitlines()[-1], replay_marker)
        self.assertFalse(state.exists())

    def test_real_supervisor_accepts_nineteen_args_and_skips_legacy_restarts_after_open_proof(self) -> None:
        run_id = str(os.getpid())
        artifact_dir = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
        if artifact_dir.exists() or artifact_dir.is_symlink():
            run_id = str(os.getpid() + 1)
            artifact_dir = Path(f"/tmp/old-sparky-platform-artifact-{run_id}-1")
        release_lock = lock_support.create_test_lock("candidate-supervisor-release")
        retained_lock = lock_support.create_test_lock("candidate-supervisor-retained")
        try:
            target_sha = "c" * 40
            baseline_sha = "b" * 40
            previous_sha = "d" * 40
            target_slug = f"gha-{run_id}-1-{target_sha[:12]}"
            baseline_slug = f"gha-122-1-{baseline_sha[:12]}"
            previous_slug = f"gha-121-1-{previous_sha[:12]}"
            baseline = self.releases / baseline_slug
            previous = self.releases / previous_slug
            previous.mkdir()
            (self.app / "previous").symlink_to(previous)

            systemctl_log = self.root / "supervisor-systemctl.log"
            systemctl = self.root / "systemctl-fixture"
            systemctl.write_text(
                "#!/usr/bin/env bash\nset -eu\n"
                "printf '%s\\n' \"$*\" >> \"$PLATFORM_TEST_SYSTEMCTL_LOG\"\n"
                "case \"$1\" in is-active) printf 'active\\n' ;; is-enabled) printf 'enabled\\n' ;; *) exit 0 ;; esac\n",
                encoding="ascii",
            )
            systemctl.chmod(0o755)
            nginx = self.root / "nginx-fixture"
            nginx.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="ascii")
            nginx.chmod(0o755)
            curl = self.root / "supervisor-curl-fixture"
            curl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="ascii")
            curl.chmod(0o755)

            host_tools_sha = "e" * 40
            host_tools_dir = self.shared / "host-tools" / host_tools_sha
            host_tools_dir.mkdir(parents=True)
            required_helpers = (
                "platform_workflow_remote_dispatch.py", "platform_workflow_input_guard.py",
                "platform_prepare_artifact_dir.py", "platform_retained_load_export_executor.py",
                "platform_cpu_diagnostic_plan.py", "platform_release_preflight.sh",
                "platform_validate_release_artifact.py", "platform_safe_env_exec.py",
                "platform_render_service_envs.py", "platform_validate_edge_policy.py",
                "platform_update_cloudflare_ips.py", "platform_configure_shared_env.py",
                "platform_storage_evidence_summary.py", "platform_release_deploy.sh",
                "platform_release_rollback.sh", "platform_release_install.sh",
                "platform_release_transaction.py", "platform_release_systemd_state.py",
                "platform_release_restore_runtime.sh", "platform_release_timing.py",
                "platform_release_venv_capacity.py", "platform_validate_wheelhouse.py",
                "platform_verify_venv_reuse.py", "platform_install_nginx.py",
                "platform_deploy_smoke.py", "platform_deploy_smoke_impl.py",
                "platform_install_systemd_units.sh", "platform_prepare_service_user.sh",
                "platform_install_logging.sh", "platform_live_qa_runtime_install.py",
                "platform_nginx_public_gate.py", "platform_candidate_host_smoke.py",
                "platform_api_worker_service_recovery.py", "platform_candidate_acceptance_receipt.py",
                "platform_release_active_artifact_proof.py", "platform_release_recovery_shim.sh",
                "platform_release_lock_exec.sh", "platform_run_alembic.sh",
                "platform_release_capture_probe.py", "platform_runtime_common.sh",
                "platform_release_migration_guard.py", "platform_production_deploy_supervisor.sh",
            )
            for name in required_helpers:
                destination = host_tools_dir / name
                shutil.copyfile(TOOLS_ROOT / name, destination)
                destination.chmod(0o555)
            lock_helper = (TOOLS_ROOT / "platform_release_lock.sh").read_text(encoding="utf-8")
            lock_helper = lock_helper.replace(
                "/run/lock/oldsparky-platform-release.lock", str(release_lock.path)
            ).replace(
                "/run/lock/oldsparky-retained-load-matrix.lock", str(retained_lock.path)
            )
            lock_path = host_tools_dir / "platform_release_lock.sh"
            lock_path.write_text(lock_helper, encoding="utf-8")
            lock_path.chmod(0o555)
            fake_preflight_log = self.root / "supervisor-preflight.log"
            preflight = host_tools_dir / "platform_release_preflight.sh"
            preflight.write_text(
                "#!/usr/bin/env bash\n"
                f"printf '%s\\n' preflight >> {str(fake_preflight_log)!r}\n"
                "exit 0\n",
                encoding="ascii",
            )
            preflight.chmod(0o555)
            validator = host_tools_dir / "platform_validate_release_artifact.py"
            validator.write_text(
                "import json, sys\n"
                "from pathlib import Path\n"
                "args = dict(zip(sys.argv[1::2], sys.argv[2::2]))\n"
                "bootstrap = Path(args['--extract-bootstrap-to'])\n"
                "slug = args['--release-slug']\n"
                "release = bootstrap / slug\n"
                "release.mkdir(mode=0o755)\n"
                "payload = {'release_slug': slug, 'source_git_commit': args['--expected-source-commit']}\n"
                "release_json = release / 'RELEASE.json'\n"
                "release_json.write_text(json.dumps(payload, sort_keys=True), encoding='ascii')\n"
                "release_json.chmod(0o444)\n",
                encoding="ascii",
            )
            validator.chmod(0o555)
            controller_events = self.root / "supervisor-controller-events.log"
            bootstrap_argument = self.root / "supervisor-bootstrap-release.json"
            controller = host_tools_dir / "platform_release_deploy.sh"
            controller.write_text(
                "#!/usr/bin/env bash\nset -eu\n"
                "bootstrap_release=''\n"
                "while [[ $# -gt 0 ]]; do\n"
                "  case \"$1\" in\n"
                "    --artifact|--app-dir) shift 2 ;;\n"
                "    --bootstrap-release) bootstrap_release=\"$2\"; shift 2 ;;\n"
                "    *) exit 91 ;;\n"
                "  esac\n"
                "done\n"
                "[[ -n \"$bootstrap_release\" && -d \"$bootstrap_release\" && ! -L \"$bootstrap_release\" ]]\n"
                "[[ -f \"$bootstrap_release/RELEASE.json\" && ! -L \"$bootstrap_release/RELEASE.json\" ]]\n"
                "/usr/bin/python3 - \"$bootstrap_release\" \"$(dirname \"$0\")\" \"$PLATFORM_TEST_BOOTSTRAP_ARGUMENT\" <<'PY'\n"
                "import json, re, sys\n"
                "from pathlib import Path\n"
                "release, tools, output = map(Path, sys.argv[1:])\n"
                "payload = json.loads((release / 'RELEASE.json').read_text(encoding='ascii'))\n"
                "if release.resolve(strict=True) != release or release.parent.parent != Path('/tmp'):\n"
                "    raise SystemExit(92)\n"
                "if re.fullmatch(r'old-sparky-release-bootstrap\\.[A-Za-z0-9]{6}', release.parent.name) is None:\n"
                "    raise SystemExit(93)\n"
                "if tools in release.parents or release.name != payload.get('release_slug'):\n"
                "    raise SystemExit(94)\n"
                "output.write_text(json.dumps({'bootstrap_release': str(release), 'tools_dir': str(tools), **payload}, sort_keys=True), encoding='ascii')\n"
                "PY\n"
                "printf 'controller\\n' >> \"$PLATFORM_TEST_CONTROLLER_EVENTS\"\n"
                f"printf '%s\\n' 'RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment release_slug={target_slug} source_sha={target_sha}'\n",
                encoding="ascii",
            )
            controller.chmod(0o555)
            verifier = host_tools_dir / "platform_candidate_acceptance_receipt.py"
            verifier.write_text(
                "import json, os, sys\n"
                "args = dict(zip(sys.argv[2::2], sys.argv[3::2]))\n"
                "with open(os.environ['PLATFORM_TEST_CONTROLLER_EVENTS'], 'a', encoding='ascii') as stream: stream.write('verify-opened\\n')\n"
                "print(json.dumps({'state':'opened','source_sha':args['--expected-source-sha'],'release_slug':args['--expected-release-slug'],'artifact_sha256':args['--expected-archive-sha256'],'candidate_receipt_sha256':args['--expected-candidate-receipt-sha256'],'baseline_ci_receipt_sha256':args['--expected-baseline-receipt-sha256'],'baseline_compatibility_receipt_sha256':args['--expected-baseline-compatibility-receipt-sha256'],'candidate_unit_config_sha256':'5'*64,'candidate_unit_config_policy':'stable-config-v1','operation_id':'a'*32,'closed_receipt_sha256':'b'*64}, separators=(',',':')))\n",
                encoding="ascii",
            )
            verifier.chmod(0o555)
            supervisor = host_tools_dir / "platform_production_deploy_supervisor.sh"
            supervisor_text = supervisor.read_text(encoding="utf-8")
            supervisor_text = supervisor_text.replace("/opt/oldsparky/platform", str(self.app))
            supervisor_text = supervisor_text.replace('SYSTEMCTL_BIN="/usr/bin/systemctl"', f'SYSTEMCTL_BIN="{systemctl}"')
            supervisor_text = supervisor_text.replace('NGINX_BIN="/usr/sbin/nginx"', f'NGINX_BIN="{nginx}"')
            supervisor_text = supervisor_text.replace("curl --fail", f"{curl} --fail")
            supervisor.write_text(supervisor_text, encoding="utf-8")
            supervisor.chmod(0o555)
            host_tools_dir.chmod(0o555)

            prepare_artifact.prepare(str(artifact_dir))
            archive = artifact_dir / f"{target_slug}.tar.gz"
            archive_buffer = io.BytesIO()
            with tarfile.open(fileobj=archive_buffer, mode="w:gz") as bundle:
                release_json = json.dumps({
                    "release_slug": target_slug, "source_git_commit": target_sha,
                }).encode("ascii")
                member = tarfile.TarInfo(f"{target_slug}/RELEASE.json")
                member.size = len(release_json)
                member.mode = 0o444
                bundle.addfile(member, io.BytesIO(release_json))
            archive.write_bytes(archive_buffer.getvalue())
            archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            (artifact_dir / f"{target_slug}.tar.gz.sha256").write_text(
                f"{archive_sha}  {target_slug}.tar.gz\n", encoding="ascii"
            )
            (artifact_dir / "RELEASE.provenance.json").write_text(
                json.dumps({
                    "schema": 1,
                    "artifact_file": f"{target_slug}.tar.gz",
                    "artifact_sha256": archive_sha,
                    "source_git_commit": target_sha,
                }),
                encoding="ascii",
            )

            target_receipt_raw = _acceptance_receipt(
                target_sha, target_slug, archive_sha, run_id, "1"
            )
            candidate_receipt_sha = hashlib.sha256(target_receipt_raw).hexdigest()
            candidate_receipt_path = self.shared / f"candidate-acceptance/{target_slug}/{candidate_receipt_sha}.json"
            candidate_receipt_path.parent.mkdir(parents=True, exist_ok=True)
            candidate_receipt_path.write_bytes(target_receipt_raw)
            candidate_receipt_path.chmod(0o600)
            baseline_archive_sha = "9" * 64
            baseline_receipt_sha = self.baseline_receipt.stem
            baseline_receipt_path = self.baseline_receipt
            baseline_identity = {
                "source_sha": baseline_sha,
                "release_slug": baseline_slug,
                "artifact_sha256": baseline_archive_sha,
                "release_json_sha256": "6" * 64,
                "outer_artifact_id": "9001",
                "outer_artifact_digest": "sha256:" + "c" * 64,
                "run_id": "122",
                "run_attempt": "1",
            }
            candidate_identity = {
                "source_sha": target_sha,
                "release_slug": target_slug,
                "artifact_sha256": archive_sha,
                "release_json_sha256": hashlib.sha256(release_json).hexdigest(),
                "outer_artifact_id": "9001",
                "outer_artifact_digest": "sha256:" + "c" * 64,
                "run_id": run_id,
                "run_attempt": "1",
            }
            compat_value = {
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
            compat_raw = _json_bytes(compat_value)
            input_guard.validate_baseline_compatibility_receipt(
                compat_value, hashlib.sha256(compat_raw).hexdigest(),
                baseline_archive=baseline_identity, candidate_archive=candidate_identity,
            )
            compatibility_sha = hashlib.sha256(compat_raw).hexdigest()
            compatibility_path = self.shared / f"baseline-compatibility/{baseline_slug}/{compatibility_sha}.json"
            compatibility_path.parent.mkdir(parents=True, exist_ok=True)
            compatibility_path.write_bytes(compat_raw)
            compatibility_path.chmod(0o600)

            args = [
                target_sha, target_slug, "deploy", str(artifact_dir), "baseline",
                host_tools_sha, "4" * 64, "5" * 64, "",
                str(candidate_receipt_path),
                candidate_receipt_sha, archive_sha,
                str(baseline_receipt_path),
                baseline_receipt_sha, baseline_archive_sha, baseline_sha, baseline_slug,
                str(compatibility_path),
                compatibility_sha,
            ]
            result = subprocess.run(
                ["/bin/bash", str(supervisor), *args],
                text=True,
                capture_output=True,
                env={
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "HOME": str(self.root),
                    "PLATFORM_TEST_SYSTEMCTL_LOG": str(systemctl_log),
                    "PLATFORM_TEST_CONTROLLER_EVENTS": str(controller_events),
                    "PLATFORM_TEST_BOOTSTRAP_ARGUMENT": str(bootstrap_argument),
                },
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("deployment input is invalid", result.stderr)
            self.assertIn(
                f"RELEASE_DEPLOY schema=1 status=passed class=deployment release_slug={target_slug} source_sha={target_sha}",
                result.stdout,
            )
            self.assertEqual(fake_preflight_log.read_text(encoding="ascii"), "preflight\npreflight\n")
            self.assertTrue(systemctl_log.exists())
            self.assertTrue(all("is-active" in line for line in systemctl_log.read_text().splitlines()))
            self.assertEqual(controller_events.read_text(encoding="ascii").splitlines(), ["controller", "verify-opened"])
            bootstrap_proof = json.loads(bootstrap_argument.read_text(encoding="ascii"))
            bootstrap_path = Path(bootstrap_proof["bootstrap_release"])
            self.assertRegex(
                str(bootstrap_path),
                rf"^/tmp/old-sparky-release-bootstrap\.[A-Za-z0-9]{{6}}/{target_slug}$",
            )
            self.assertNotEqual(bootstrap_proof["tools_dir"], str(bootstrap_path))
            self.assertNotIn(Path(bootstrap_proof["tools_dir"]), bootstrap_path.parents)
            self.assertEqual(bootstrap_proof["release_slug"], target_slug)
            self.assertEqual(bootstrap_proof["source_git_commit"], target_sha)
            self.assertEqual((self.app / "current").resolve(), baseline)
            self.assertEqual((self.app / "previous").resolve(), previous)
            self.assertFalse(artifact_dir.exists())
        finally:
            if artifact_dir.is_dir() and not artifact_dir.is_symlink():
                shutil.rmtree(artifact_dir)
            retained_lock.cleanup()
            release_lock.cleanup()


if __name__ == "__main__":
    unittest.main()
