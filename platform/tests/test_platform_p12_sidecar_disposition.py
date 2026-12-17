from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr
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
    def _assert_reset_failure_diagnostic(self):
        from tools import platform_maintenance_failure_evidence as maintenance

        def fail_before_reset(**kwargs):
            kwargs["diagnostic_progress"].update(
                stage="acknowledgement_prepare",
                acknowledgement_may_exist=True,
                acknowledgement_write_started=True,
                reset_command_started=False,
            )
            raise maintenance.EvidenceError("maintenance reset preconditions changed")

        stderr = io.StringIO()
        reset_args = [
            "reset_maintenance_failed", "--app-dir", "/tmp/synthetic-app",
            "--source-sha", "a" * 40, "--bundle-sha", "b" * 64,
            "--evidence-sha256", "c" * 64, "--capture-run-id", "101",
            "--capture-run-attempt", "1", "--security-run-id", "102",
            "--security-run-attempt", "1",
        ]
        with (
            mock.patch.object(maintenance, "_durable_evidence_path", return_value=Path("/unused")),
            mock.patch.object(maintenance, "reset_failed", side_effect=fail_before_reset),
            redirect_stderr(stderr),
        ):
            status = maintenance.main(reset_args)
        self.assertEqual(status, 1)
        self.assertEqual(
            stderr.getvalue().strip(),
            "MAINTENANCE_RESET schema=1 status=diagnostic stage=acknowledgement_prepare "
            "error_code=preconditions_changed acknowledgement_may_exist=true "
            "acknowledgement_write_started=true "
            "reset_command_started=false private=true",
        )
        self.assertNotIn("maintenance reset preconditions changed", stderr.getvalue())
        self.assertNotIn("/tmp/synthetic-app", stderr.getvalue())

    def _assert_reset_workflow_diagnostics_and_fixed_argv(self):
        workflow = (
            Path(__file__).parents[2]
            / ".github/workflows/platform-production-recovery-bootstrap-abort.yml"
        ).read_text(encoding="utf-8")
        helper_parser = re.search(
            r"<<'PY_HELPER_DIAGNOSTIC'\n(.*?)\n          PY_HELPER_DIAGNOSTIC\n",
            workflow, re.DOTALL,
        )
        workflow_parser = re.search(
            r"<<'PY_RESET_DIAGNOSTIC'\n(.*?)\n          PY_RESET_DIAGNOSTIC\n",
            workflow, re.DOTALL,
        )
        self.assertIsNotNone(helper_parser)
        self.assertIsNotNone(workflow_parser)
        from tools import platform_maintenance_failure_evidence as maintenance

        def assigned_literal(script, name):
            tree = ast.parse(textwrap.dedent(script))
            for node in tree.body:
                if isinstance(node, ast.Assign) and any(
                    isinstance(target, ast.Name) and target.id == name
                    for target in node.targets
                ):
                    return ast.literal_eval(node.value)
            raise AssertionError(f"missing closed parser assignment: {name}")

        self.assertEqual(assigned_literal(helper_parser.group(1), "stages"), maintenance.RESET_DIAGNOSTIC_STAGES)
        self.assertEqual(assigned_literal(helper_parser.group(1), "codes"), maintenance.RESET_DIAGNOSTIC_CODES)
        self.assertEqual(assigned_literal(workflow_parser.group(1), "helper_stages"), maintenance.RESET_DIAGNOSTIC_STAGES)
        self.assertEqual(assigned_literal(workflow_parser.group(1), "helper_codes"), maintenance.RESET_DIAGNOSTIC_CODES)
        self.assertIn("source.read(4097)", helper_parser.group(1))
        self.assertIn("source.read(4097)", workflow_parser.group(1))
        self.assertIn(
            "MAINTENANCE_RESET_CLEANUP schema=1 status=diagnostic stage=runner_cleanup error_code=cleanup_failed private=true",
            workflow,
        )
        self.assertIn(
            "MAINTENANCE_RESET_CLEANUP schema=1 status=diagnostic stage=remote_cleanup error_code=cleanup_failed private=true",
            workflow,
        )
        fallback = (
            "MAINTENANCE_RESET schema=1 status=diagnostic stage=remote_transport "
            "error_code=diagnostic_unavailable acknowledgement_may_exist=unknown "
            "acknowledgement_write_started=unknown "
            "reset_command_started=unknown private=true"
        )
        valid = (
            "MAINTENANCE_RESET schema=1 status=diagnostic stage=acknowledgement_prepare "
            "error_code=preconditions_changed acknowledgement_may_exist=true "
            "acknowledgement_write_started=true "
            "reset_command_started=false private=true"
        )
        remote = (
            "MAINTENANCE_RESET schema=1 status=diagnostic stage=remote_bundle_validation "
            "error_code=bundle_validation_failed acknowledgement_may_exist=unknown "
            "acknowledgement_write_started=false "
            "reset_command_started=false private=true"
        )
        with tempfile.TemporaryDirectory(prefix="p12-reset-diagnostic-") as temporary:
            root = Path(temporary)
            stderr_path = root / "remote.stderr"

            def project(source, raw):
                stderr_path.write_bytes(raw)
                return subprocess.run(
                    [sys.executable, "-I", "-B", "-", str(stderr_path)],
                    input=textwrap.dedent(source), text=True, capture_output=True,
                    check=False, timeout=5,
                )

            for parser_source, rejected_output in (
                (helper_parser.group(1), "MAINTENANCE_RESET schema=1 status=diagnostic stage=helper_dispatch error_code=helper_diagnostic_unavailable acknowledgement_may_exist=unknown acknowledgement_write_started=unknown reset_command_started=unknown private=true"),
                (workflow_parser.group(1), fallback),
            ):
                accepted = project(parser_source, ("transport noise\n" + valid + "\n").encode("ascii"))
                self.assertEqual(accepted.returncode, 0, accepted.stderr)
                self.assertEqual(accepted.stdout.strip(), valid)
                rejected = project(
                    parser_source,
                    ("SECRET_SENTINEL private traceback\n" + valid + "\n" + remote + "\n").encode("ascii"),
                )
                self.assertEqual(rejected.returncode, 0, rejected.stderr)
                self.assertEqual(rejected.stdout.strip(), rejected_output)
                self.assertNotIn("SECRET_SENTINEL", rejected.stdout)
                oversized = project(parser_source, b"x" * 4097)
                self.assertEqual(oversized.returncode, 0, oversized.stderr)
                self.assertEqual(oversized.stdout.strip(), rejected_output)

            workflow_lines = workflow.splitlines()
            ssh_command = next(
                index for index, line in enumerate(workflow_lines)
                if "ACTION_CONFIRMATION" in line and "maintenance-action.stdout" in line
                and "<<'REMOTE'" in line
            )
            remote_end = next(
                index for index in range(ssh_command + 1, len(workflow_lines))
                if workflow_lines[index] == "          REMOTE"
            )
            remote_script = textwrap.dedent("\n".join(workflow_lines[ssh_command + 1:remote_end]))
            self.assertIn('generation="$app_dir/shared/.release-recovery/generations/$expected_sha"', remote_script)
            self.assertIn('"$payload/platform_release_lock.sh" --run /usr/bin/python3 -I -B', remote_script)
            self.assertIn('2>"$helper_stderr"', remote_script)
            self.assertIn('if [[ -n "$remote_pending_reset_diagnostic" ]]', remote_script)
            cleanup_stage = re.search(r"cleanup_stage\(\) \{(.*?)\n\s*\}", remote_script, re.DOTALL)
            self.assertIsNotNone(cleanup_stage)
            self.assertLess(
                cleanup_stage.group(1).find('remote_diagnostic_for_status "$status"'),
                cleanup_stage.group(1).find("MAINTENANCE_RESET_CLEANUP"),
            )
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_id = fake_bin / "id"
            fake_id.write_text("#!/bin/sh\nprintf '1000\\n'\n", encoding="ascii")
            fake_id.chmod(0o700)
            remote_args = [
                "/tmp/oldsparky-recovery-bootstrap.ABC123", "d" * 64, "e" * 40,
                "301", "1", "302", "2", "303", "f" * 40, "a" * 64,
                "reset_maintenance_failed", "b" * 64, "304", "1", "305", "1",
                "ACKNOWLEDGE-MAINTENANCE-CURRENT-STATE",
            ]
            remote_result = subprocess.run(
                ["/bin/bash", "-s", "--", *remote_args], input=remote_script,
                env={"PATH": str(fake_bin)}, text=True, capture_output=True,
                check=False, timeout=5,
            )
            self.assertEqual(remote_result.returncode, 1)
            self.assertEqual(remote_result.stdout, "")
            self.assertEqual(
                remote_result.stderr.strip(),
                "MAINTENANCE_RESET schema=1 status=diagnostic stage=remote_root_validation "
                "error_code=root_required acknowledgement_may_exist=unknown "
                "acknowledgement_write_started=false reset_command_started=false private=true",
            )

            command = next(
                line.strip()
                for line in workflow_lines
                if line.strip().startswith('"$payload/platform_release_lock.sh" --run /usr/bin/python3 -I -B')
                and " reset_maintenance_failed " in line
            )
            payload = root / "payload"
            generation = root / "generation"
            payload.mkdir()
            generation.mkdir()
            lock = payload / "platform_release_lock.sh"
            lock.write_text('#!/bin/sh\n[ "$1" = --run ] || exit 91\nshift\nexec "$@"\n', encoding="ascii")
            lock.chmod(0o700)
            capture_path = root / "argv.json"
            (generation / "platform_maintenance_failure_evidence.py").write_text(
                "import json, os, sys\nfrom pathlib import Path\n"
                "Path(os.environ['ARG_CAPTURE_PATH']).write_text(json.dumps(sys.argv[1:]))\n",
                encoding="ascii",
            )
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "ARG_CAPTURE_PATH": str(capture_path), "payload": str(payload),
                "generation": str(generation), "app_dir": str(root / "app"),
                "helper_stdout": str(root / "helper.stdout"),
                "helper_stderr": str(root / "helper.stderr"),
                "expected_sha": "d" * 64, "source_sha": "e" * 40,
                "evidence_sha": "f" * 64, "capture_run_id": "201",
                "capture_run_attempt": "1", "security_run_id": "202",
                "security_run_attempt": "2",
            }
            invoked = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", command], env=env,
                text=True, capture_output=True, check=False, timeout=5,
            )
            self.assertEqual(invoked.returncode, 0, invoked.stderr)
            self.assertEqual(
                json.loads(capture_path.read_text(encoding="ascii")),
                [
                    "reset_maintenance_failed", "--app-dir", str(root / "app"),
                    "--source-sha", "e" * 40, "--bundle-sha", "d" * 64,
                    "--evidence-sha256", "f" * 64, "--capture-run-id", "201",
                    "--capture-run-attempt", "1", "--security-run-id", "202",
                    "--security-run-attempt", "2",
                ],
            )

    def _assert_runner_early_failure_stderr_is_private(self):
        workflow = (
            Path(__file__).parents[2]
            / ".github/workflows/platform-production-recovery-bootstrap-abort.yml"
        ).read_text(encoding="utf-8")
        lines = workflow.splitlines()
        step_start = next(
            index for index, line in enumerate(lines)
            if line.strip() == "- name: Execute one exact signed recovery capability"
        )
        run_start = next(
            index for index in range(step_start, len(lines))
            if lines[index].strip() == "run: |"
        )
        step_end = next(
            index for index in range(run_start + 1, len(lines))
            if lines[index].startswith("      - name:")
        )
        runner_script = textwrap.dedent("\n".join(lines[run_start + 1:step_end]))
        with tempfile.TemporaryDirectory(prefix="p12-reset-runner-stderr-") as temporary:
            root = Path(temporary)
            runner_temp = root / "runner-temp"
            runner_temp.mkdir()
            ssh_dir = root / "ssh"
            ssh_dir.mkdir()
            fake_bin = root / "bin"
            fake_bin.mkdir()
            counter = root / "timeout-count"
            timeout_stub = fake_bin / "timeout"
            timeout_stub.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                "shift 2\n"
                "command_name=\"$1\"\n"
                "if [ \"$command_name\" = ssh ]; then\n"
                "  count=0\n"
                "  if [ -f \"$TIMEOUT_COUNT\" ]; then read -r count < \"$TIMEOUT_COUNT\"; fi\n"
                "  count=$((count + 1))\n"
                "  printf '%s\\n' \"$count\" > \"$TIMEOUT_COUNT\"\n"
                "  if [ \"$count\" -eq 1 ] && [ \"$FAIL_STAGE\" = ssh_stage ]; then\n"
                "    printf 'SENTINEL_PRIVATE_SSH_ERROR\\n' >&2\n"
                "    exit 255\n"
                "  fi\n"
                "  if [ \"$count\" -eq 2 ] && [ \"$FAIL_STAGE\" = bundle_destination ]; then\n"
                "    printf 'SENTINEL_PRIVATE_SSH_ERROR\\n' >&2\n"
                "    exit 255\n"
                "  fi\n"
                "  if [ \"$count\" -eq 1 ]; then printf '/tmp/oldsparky-recovery-bootstrap.ABC123\\n'; fi\n"
                "  exit 0\n"
                "fi\n"
                "if [ \"$command_name\" = scp ]; then\n"
                "  printf 'SENTINEL_PRIVATE_SCP_ERROR\\n' >&2\n"
                "  exit 1\n"
                "fi\n"
                "exit 97\n",
                encoding="ascii",
            )
            timeout_stub.chmod(0o700)
            base_environment = {
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "RUNNER_TEMP": str(runner_temp),
                "SSH_DIR": str(ssh_dir),
                "PROD_SSH_HOST": "synthetic.invalid",
                "PROD_SSH_USER": "synthetic",
                "BUNDLE": str(root / "synthetic-bundle.zip"),
                "BUNDLE_SHA": "a" * 64,
                "SOURCE_SHA": "b" * 40,
                "SECURITY_RUN_ID": "101",
                "SECURITY_RUN_ATTEMPT": "1",
                "RECOVERY_RUN_ID": "102",
                "RECOVERY_RUN_ATTEMPT": "1",
                "RECOVERY_JOB_ID": "103",
                "RECOVERY_WORKFLOW_SHA": "c" * 40,
                "ROUTE_DIGEST": "d" * 64,
                "ACTION": "reset_maintenance_failed",
                "ACTION_CONFIRMATION": "ACKNOWLEDGE-MAINTENANCE-CURRENT-STATE",
                "EVIDENCE_SHA256": "e" * 64,
                "CAPTURE_TRANSACTION_STATE": "p12_sidecar_only",
                "CAPTURE_SIDECAR_SHA256": "7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487",
                "CAPTURE_TIMER_CATCHUP_GUARD": "passed",
                "CAPTURE_RECEIPT_DIR": str(root / "capture-receipt"),
                "CAPTURE_RUN_ID": "104",
                "CAPTURE_RUN_ATTEMPT": "1",
                "ACTION_RUN_ID": "105",
                "ACTION_RUN_ATTEMPT": "1",
                "TIMEOUT_COUNT": str(counter),
            }
            expected_by_stage = {
                "ssh_stage": (
                    "MAINTENANCE_RESET schema=1 status=diagnostic stage=ssh_stage_create "
                    "error_code=remote_stage_unavailable acknowledgement_may_exist=unknown "
                    "acknowledgement_write_started=false reset_command_started=false private=true"
                ),
                "bundle_destination": (
                    "MAINTENANCE_RESET schema=1 status=diagnostic stage=bundle_destination "
                    "error_code=remote_stage_unavailable acknowledgement_may_exist=unknown "
                    "acknowledgement_write_started=false reset_command_started=false private=true"
                ),
                "bundle_transfer": (
                    "MAINTENANCE_RESET schema=1 status=diagnostic stage=bundle_transfer "
                    "error_code=bundle_transfer_failed acknowledgement_may_exist=unknown "
                    "acknowledgement_write_started=false reset_command_started=false private=true"
                ),
            }
            for fail_stage, expected_marker in expected_by_stage.items():
                counter.unlink(missing_ok=True)
                environment = {
                    **base_environment,
                    "FAIL_STAGE": fail_stage,
                }
                result = subprocess.run(
                    ["/bin/bash", "-euo", "pipefail", "-c", runner_script],
                    env=environment,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stderr.strip(), expected_marker)
                self.assertNotIn("SENTINEL_PRIVATE", result.stderr)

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
        self._assert_reset_failure_diagnostic()
        self._assert_reset_workflow_diagnostics_and_fixed_argv()
        self._assert_runner_early_failure_stderr_is_private()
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

        reset_diagnostic_paths = [
            ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_p12_sidecar_disposition.py",
            "platform/tools/platform_maintenance_failure_evidence.py",
        ]
        reset_diagnostic_route = classifier.classify(
            reset_diagnostic_paths, event="push", target_sha="9" * 40, branch="dev"
        )
        self.assertEqual(
            reset_diagnostic_route["reason"], classifier.RECOVERY_BOOTSTRAP_REASON
        )
        self.assertFalse(reset_diagnostic_route["deployable"])
        self.assertFalse(reset_diagnostic_route["fallback"])
        self.assertFalse(reset_diagnostic_route["runtime_sensitive"])
        reset_diagnostic_cumulative = baseline.classify_cumulative_baseline(
            reset_diagnostic_route,
            reset_diagnostic_paths,
            expected_target_sha="9" * 40,
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(reset_diagnostic_cumulative),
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
