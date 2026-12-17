from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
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
