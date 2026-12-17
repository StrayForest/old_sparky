from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

TOOL = Path(__file__).parents[1] / "tools" / "platform_p12_sidecar_disposition.py"
SPEC = importlib.util.spec_from_file_location("p12_sidecar_disposition", TOOL)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def marker(status="archived", write="true"):
    p = MODULE.P12
    return (
        f"RELEASE_SYSTEMD_SIDECAR schema=1 status={status} write_performed={write} reason=committed_p12_resume "
        f"source_sha={p['source_sha']} run_id={p['deploy_run_id']} run_attempt={p['deploy_run_attempt']} "
        f"release_slug={p['release_slug']} recovery_run_id=7001 recovery_run_attempt=1 "
        f"install_operation_id={p['install_operation_id']} gate_operation_id={p['gate_operation_id']} "
        f"observed_pre_resume_transaction_sha256={p['observed_pre_resume_transaction_sha256']} "
        f"sidecar_sha256={p['sidecar_sha256']} disposition_sha256={'a' * 64}\n"
    )


def provenance():
    keys = MODULE.FIELDS
    excluded = set(MODULE.P12) | {"schema", "kind", "status", "write_performed", "reason", "action", "disposition_sha256"}
    values = {key: "1" for key in keys if key not in excluded}
    values.update(recovery_source_sha="c" * 40, recovery_run_id="7001", recovery_run_attempt="1", action="retire_committed_systemd_sidecar",
                  confirmation="RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR", workflow_conclusion_attested="false",
                  baseline_evidence_artifact_id="99", baseline_evidence_artifact_sha256="b" * 64,
                  baseline_evidence_artifact_name="platform-p12-baseline-evidence-7001-1")
    return values


class P12SidecarDispositionTests(unittest.TestCase):
    def _assert_p12_execstart_contract(self):
        from tools import platform_maintenance_failure_evidence as maintenance

        timer_values = {
            "Id": maintenance.TIMER,
            "FragmentPath": str(maintenance.P12_TIMER_FRAGMENT),
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "LoadState": "loaded",
            "ActiveState": "active",
            "SubState": "waiting",
            "Unit": maintenance.UNIT,
            "UnitFileState": "enabled",
            "Persistent": "yes",
            "RandomizedDelayUSec": "30min",
            "AccuracyUSec": "1min",
            "TimersCalendar": "{ OnCalendar=*-*-* 04:15:00 ; next_elapse=Fri 2026-12-18 04:21:35 EET }",
            "NextElapseUSecMonotonic": "0",
        }
        service_values = {
            "Id": maintenance.UNIT,
            "FragmentPath": str(maintenance.P12_SERVICE_FRAGMENT),
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "LoadState": "loaded",
            "UnitFileState": "static",
        }
        service_values["ExecStart"] = (
            f"{{ path={maintenance.P12_SERVICE_EXEC_ARGV[0]} ; argv[]="
            f"{shlex.join(maintenance.P12_SERVICE_EXEC_ARGV)} ; ignore_errors=no ; "
            "start_time=[Thu 2026-12-17 00:00:00 EET] ; "
            "stop_time=[Thu 2026-12-17 00:00:01 EET] ; pid=12345 ; "
            "code=exited ; status=1 }"
        )

        def property_result(values, names):
            stdout = "".join(
                f"{name}={values[name]}\n" for name in names if name in values
            ).encode("utf-8")
            return subprocess.CompletedProcess(
                args=["systemctl", "show"], returncode=0, stdout=stdout, stderr=b"",
            )

        timer_result = property_result(timer_values, maintenance.P12_TIMER_CONFIG_PROPERTIES)

        def assert_contract(service):
            service_result = property_result(service, maintenance.P12_SERVICE_CONFIG_PROPERTIES)
            with mock.patch.object(maintenance, "_run", side_effect=[timer_result, service_result]), \
                    mock.patch.object(maintenance, "_p12_unit_fragment_sha256"):
                maintenance._require_p12_timer_contract()

        # This matches the sampled ` ; ` systemd delimiters; dynamic values
        # are sanitized while the exact command and tuple shape stay fixed.
        assert_contract(service_values)
        self.assertTrue(maintenance._p12_exec_start_contract_valid(service_values["ExecStart"]))

        invalid_cases = {
            "altered command argv": {
                **service_values,
                "ExecStart": service_values["ExecStart"].replace("--backup-keep 1", "--backup-keep 2"),
            },
            "altered service unit path": {
                **service_values,
                "FragmentPath": "/etc/systemd/system/unexpected-maintenance.service",
            },
            "missing canonical delimiter": {
                **service_values,
                "ExecStart": service_values["ExecStart"].replace("] ; stop_time=", "] stop_time="),
            },
        }
        for label, service in invalid_cases.items():
            with self.subTest(execstart_case=label), self.assertRaises(maintenance.EvidenceError):
                assert_contract(service)

    def test_p12_recovery_route_stays_signed_non_deployable_and_cumulative_noop(self):
        from tools import platform_ci_classifier as classifier
        from tools import platform_deploy_baseline as baseline
        from tools import platform_production_classifier_artifact as artifact_classifier
        self._assert_p12_execstart_contract()

        for name, count, digest in (
            (
                "RECOVERY_BOOTSTRAP_FILES",
                83,
                "600d0a31e0b23752e722fee061c4e20381317cefe0986f2f2f9dbf66d8b2c15a",
            ),
            (
                "RECOVERY_BOOTSTRAP_COMPANION_FILES",
                9,
                "ef588e4613d68ebb0b95d23ff9d5b340a060bf4eea0603d1584e7c71871ac828",
            ),
        ):
            source_paths = frozenset(getattr(classifier, name))
            artifact_paths = frozenset(getattr(artifact_classifier, name))
            self.assertEqual(source_paths, artifact_paths)
            self.assertEqual(len(source_paths), count)
            self.assertEqual(
                hashlib.sha256("\n".join(sorted(source_paths)).encode("ascii")).hexdigest(),
                digest,
            )
        self.assertTrue(
            classifier.RECOVERY_BOOTSTRAP_FILES.isdisjoint(
                classifier.RECOVERY_BOOTSTRAP_COMPANION_FILES
            )
        )
        self.assertFalse(
            classifier._is_recovery_bootstrap_only(
                sorted(classifier.RECOVERY_BOOTSTRAP_COMPANION_FILES)
            )
        )

        sidecar_path = "platform/tools/platform_release_systemd_sidecar_disposition.py"
        sidecar_route = classifier.classify(
            [sidecar_path], event="push", target_sha="b" * 40, branch="dev"
        )
        self.assertEqual(sidecar_route["reason"], classifier.RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(sidecar_route["deployable"])
        self.assertFalse(sidecar_route["fallback"])
        sidecar_cumulative = baseline.classify_cumulative_baseline(
            sidecar_route, [sidecar_path], expected_target_sha="b" * 40
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(sidecar_cumulative),
            {"no_op": True, "runtime_required": False},
        )

        # This is the exact changed-path shape for the P12 recovery follow-up.
        # It includes a real recovery-owned test/helper path plus CI-only
        # companions, so it selects signed recovery publication and cannot
        # fall through the host-tools candidate-packaging route.
        p12_recovery_paths = [
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tests/test_platform_p12_sidecar_disposition.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_maintenance_failure_evidence.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_test_catalog.py",
            "platform/tools/platform_verify.py",
        ]
        p12_recovery_route = classifier.classify(
            p12_recovery_paths, event="push", target_sha="d" * 40, branch="dev"
        )
        self.assertEqual(p12_recovery_route["reason"], classifier.RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(p12_recovery_route["deployable"])
        self.assertFalse(p12_recovery_route["fallback"])
        self.assertTrue(p12_recovery_route["runtime_sensitive"])
        self.assertFalse(classifier._is_host_tools_c_bootstrap_only(p12_recovery_paths))
        p12_cumulative = baseline.classify_cumulative_baseline(
            p12_recovery_route, p12_recovery_paths, expected_target_sha="d" * 40
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(p12_cumulative),
            {"no_op": True, "runtime_required": False},
        )

        # Exact follow-up range for the systemd serialization correction.
        p12_execstart_paths = [
            "platform/tools/platform_maintenance_failure_evidence.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tests/test_platform_p12_sidecar_disposition.py",
        ]
        p12_execstart_route = classifier.classify(
            p12_execstart_paths, event="push", target_sha="f" * 40, branch="dev"
        )
        self.assertEqual(p12_execstart_route["reason"], classifier.RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(p12_execstart_route["deployable"])
        self.assertFalse(p12_execstart_route["fallback"])
        p12_execstart_cumulative = baseline.classify_cumulative_baseline(
            p12_execstart_route, p12_execstart_paths, expected_target_sha="f" * 40
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(p12_execstart_cumulative),
            {"no_op": True, "runtime_required": False},
        )

        verifier_path = "platform/tools/platform_verify.py"
        self.assertNotIn(verifier_path, classifier.RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(verifier_path, classifier.RECOVERY_BOOTSTRAP_COMPANION_FILES)
        verifier_only = classifier.classify(
            [verifier_path], event="push", target_sha="e" * 40, branch="dev"
        )
        self.assertEqual(verifier_only["reason"], classifier.CANDIDATE_PACKAGING_REASON)
        self.assertFalse(verifier_only["deployable"])
        self.assertFalse(verifier_only["fallback"])

        mixed_cumulative = baseline.classify_cumulative_baseline(
            p12_recovery_route,
            p12_recovery_paths + ["platform/apps/platform_api/app/main.py"],
            expected_target_sha="d" * 40,
        )
        self.assertTrue(mixed_cumulative["manifest"]["deployable"])
        self.assertTrue(mixed_cumulative["manifest"]["runtime_sensitive"])
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(mixed_cumulative),
            {"no_op": False, "runtime_required": True},
        )

    def test_workflow_receipt_step_runs_with_closed_synthetic_inputs(self):
        workflow = Path(__file__).parents[2] / ".github/workflows/platform-production-release-recover.yml"
        lines = workflow.read_text(encoding="utf-8").splitlines()
        start = lines.index("      - name: Prepare closed P12 sidecar disposition receipt")
        next_step = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("      - name:"))
        env_lines = lines[start:next_step]
        self.assertIn("          RECOVERY_SOURCE_SHA: ${{ github.sha }}", env_lines)
        workflow_text = "\n".join(lines)
        self.assertNotIn("actions/checkout@", workflow_text)
        self.assertNotIn("GITHUB_WORKSPACE/recovery-source", workflow_text)
        run = next(index for index in range(start, len(lines)) if lines[index] == "        run: |")
        script_lines = []
        for line in lines[run + 1:]:
            if line and not line.startswith("          "):
                break
            script_lines.append(line[10:] if line.startswith("          ") else "")
        script = "\n".join(script_lines) + "\n"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            workspace = root / "workspace"
            workspace.mkdir()
            (runner_temp / "platform-p12-sidecar-marker.txt").write_text(marker(), encoding="ascii")
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            env.update({
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_RUN_ID": "7001", "GITHUB_RUN_ATTEMPT": "1",
                "RECOVERY_SOURCE_SHA": "c" * 40, "SECURITY_RUN_ID": "7002", "SECURITY_RUN_ATTEMPT": "1",
                "RECOVERY_BUILD_RUN_ID": "7003", "RECOVERY_BUILD_RUN_ATTEMPT": "2", "RECOVERY_BUILD_JOB_ID": "7004",
                "PUBLISHER_RUN_ID": "7005", "PUBLISHER_RUN_ATTEMPT": "1", "PUBLISHER_JOB_ID": "7006",
                "PUBLISHER_BUNDLE_ARTIFACT_ID": "7007", "PUBLISHER_BUNDLE_ARTIFACT_SHA256": "d" * 64,
                "RECOVERY_BUNDLE_NAME": "bundle.zip", "RECOVERY_BUNDLE_ARTIFACT_SHA256": "e" * 64,
                "BASELINE_EVIDENCE_ARTIFACT_ID": "7008", "BASELINE_EVIDENCE_ARTIFACT_SHA256": "f" * 64,
                "BASELINE_EVIDENCE_ARTIFACT_NAME": "platform-p12-baseline-evidence-7001-1",
            })
            completed = subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=workspace,
                                       env=env, text=True, capture_output=True, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            receipt_path = runner_temp / "platform-p12-sidecar-receipt/public-open-receipt.json"
            receipt = json.loads(receipt_path.read_text(encoding="ascii"))
            self.assertEqual(set(receipt), set(MODULE.FIELDS))
            expected_provenance = provenance()
            expected_provenance.update({
                "recovery_source_sha": "c" * 40,
                "security_run_id": "7002", "security_run_attempt": "1",
                "recovery_build_run_id": "7003", "recovery_build_run_attempt": "2", "recovery_build_job_id": "7004",
                "publisher_run_id": "7005", "publisher_run_attempt": "1", "publisher_job_id": "7006",
                "publisher_bundle_artifact_id": "7007", "publisher_bundle_artifact_sha256": "d" * 64,
                "bundle_name": "bundle.zip", "bundle_artifact_sha256": "e" * 64,
                "baseline_evidence_artifact_id": "7008", "baseline_evidence_artifact_sha256": "f" * 64,
                "baseline_evidence_artifact_name": "platform-p12-baseline-evidence-7001-1",
            })
            self.assertEqual(receipt, MODULE.build_receipt(marker(), expected_provenance))
            self.assertEqual(receipt["recovery_source_sha"], "c" * 40)
            self.assertEqual(receipt["recovery_build_run_id"], "7003")
            self.assertEqual(receipt["baseline_evidence_artifact_name"], "platform-p12-baseline-evidence-7001-1")
            self.assertEqual(receipt["workflow_conclusion_attested"], "false")

    def test_archived_and_idempotent_archive_are_eligible(self):
        for status, write in (("archived", "true"), ("already_archived", "false")):
            receipt = MODULE.build_receipt(marker(status, write), provenance())
            self.assertEqual(receipt["status"], status)
            self.assertEqual(receipt["write_performed"], write == "true")
            self.assertFalse(receipt["workflow_conclusion_attested"] != "false")

    def test_rejects_missing_duplicate_replayed_or_wrong_disposition(self):
        good = marker()
        for raw in ("", good + good, good.replace("run_id=49951423152", "run_id=1"), good.replace("disposition_sha256=", "disposition_sha256=BAD"), marker("archived", "false")):
            with self.subTest(raw=raw[:30]), self.assertRaises(ValueError):
                MODULE.build_receipt(raw, provenance())

    def test_rejects_action_confirmation_or_schema_drift(self):
        for mutate in (
            lambda p: p.update(action="recover_pending"),
            lambda p: p.update(confirmation="wrong"),
            lambda p: p.update(unexpected="field"),
            lambda p: p.update(workflow_conclusion_attested="true"),
            lambda p: p.update(baseline_evidence_artifact_name="platform-p12-baseline-evidence-7001-2"),
            lambda p: p.update(baseline_evidence_artifact_sha256="unknown"),
        ):
            p = provenance()
            mutate(p)
            with self.assertRaises(ValueError):
                MODULE.build_receipt(marker(), p)


if __name__ == "__main__":
    unittest.main()
