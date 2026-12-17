from __future__ import annotations

import ast
import base64
from contextlib import ExitStack
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tools import platform_recovery_bootstrap as recovery
from tools import platform_maintenance_failure_evidence as maintenance_evidence
from tools import platform_decrypt_maintenance_evidence as maintenance_decrypt
from tools import platform_release_systemd_sidecar_disposition as sidecar_disposition


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLATFORM_ROOT.parent
TOOLS = PLATFORM_ROOT / "tools"
SOURCE_SHA = "a" * 40

# This is the complete changed-file set of the recovery-bootstrap
# patch at the reviewed merge base. Keep the real set here so the route test
# exercises the exact pull-request and trusted-dev-push inputs, including the
# host-key scan contract that is easy to omit from one of the independent
# consumers. The patch also touched the candidate-owned live-QA installer and
# the app-owned external-load dispatcher; either now promotes a dev push to a
# deployable app route.
# The digest assertion below makes this a static merge-base contract: a
# missing owner/test path cannot be hidden by changing the fixture's count or
# by consulting the mutable checkout's git state at test time.
RECOVERY_BOOTSTRAP_PATCH_FILES = frozenset(
    {
        ".github/workflows/platform-production-autodeploy.yml",
        ".github/workflows/platform-production-deploy.yml",
        ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
        ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        ".github/workflows/platform-production-release-abort.yml",
        ".github/workflows/platform-production-release-recover.yml",
        ".github/workflows/platform-liveqa-payload-repair.yml",
        ".github/workflows/platform-production-retained-load-abort.yml",
        "platform/contracts/host_tools_pin.json",
        "platform/alembic/env.py",
        "platform/deploy/systemd/deadlock-cloudflare-ips.service",
        "platform/deploy/systemd/deadlock-health-monitor.service",
        "platform/docs/README.md",
        "platform/docs/adr/production-host-tools-provisioning.md",
        "platform/docs/adr/recovery-bootstrap-retained-abort.md",
        "platform/performance/README.md",
        "platform/docs/deployment-runbook.md",
        "platform/docs/release-state-machine.md",
        "platform/docs/test-suite-governance.md",
        "platform/tests/test_platform_live_qa_runtime_install.py",
        "platform/tests/test_platform_live_qa_wrappers.py",
        "platform/tests/test_platform_ci_classifier.py",
        "platform/tests/test_platform_cpu_profile.py",
        "platform/tests/test_platform_host_tools_bundle.py",
        "platform/tests/test_platform_db.py",
        "platform/tests/test_platform_recovery_bootstrap.py",
        "platform/tests/test_platform_p12_installed_tools.py",
        "platform/tests/test_platform_p12_sidecar_disposition.py",
        "platform/tests/test_platform_recovery_workflow_caller.py",
        "platform/tests/test_platform_secret_artifact_boundary.py",
        "platform/tests/test_platform_release_audit_hardening.py",
        "platform/tests/test_platform_release_build_contract.py",
        "platform/tests/test_platform_release_build_diagnostics.py",
        "platform/tests/test_platform_release_recovery_boundaries.py",
        "platform/tests/test_platform_release_retention.py",
        "platform/tests/test_platform_storage_maintenance.py",
        "platform/tests/test_platform_release_systemd_state.py",
        "platform/tests/test_platform_release_venv_rollback.py",
        "platform/tests/test_platform_ssh_host_key_scan.py",
        "platform/tests/test_platform_cloudflare_ips.py",
        "platform/tests/test_platform_install_nginx.py",
        "platform/tools/platform_abort_retained_only.sh",
        "platform/tools/platform_abort_retained_load.py",
        "platform/tools/platform_build_live_qa_runtime.py",
        "platform/tools/platform_install_nginx.py",
        "platform/tools/platform_install_logging.sh",
        "platform/tools/platform_install_systemd_units.sh",
        "platform/tools/platform_ci_classifier.py",
        "platform/tools/platform_live_qa_guard.py",
        "platform/tools/platform_live_qa_payload_bytecode_repair.py",
        "platform/tools/platform_live_qa_runtime_install.py",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tools/platform_recovery_bootstrap.py",
        "platform/tools/platform_maintenance_failure_evidence.py",
        "platform/tools/platform_p12_predecessor_attestation.py",
        "platform/tools/platform_p12_sidecar_disposition.py",
        "platform/tools/platform_decrypt_maintenance_evidence.py",
        "platform/tools/platform_release_retention.py",
        "platform/tools/platform_ssr_capacity_diagnostic.py",
        "platform/tools/platform_tournament_list_read_model_recovery.py",
        "platform/tools/platform_release_restore_runtime.sh",
        "platform/tools/platform_production_deploy_supervisor.sh",
        "platform/tools/platform_release_rollback.sh",
        "platform/tools/platform_release_deploy.sh",
        "platform/tools/platform_release_preflight.sh",
        "platform/tools/platform_release_systemd_state.py",
        "platform/tools/platform_recover_pending.sh",
        "platform/tools/platform_release_transaction.py",
        "platform/tools/platform_run_alembic.sh",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_verify_contract.py",
        "platform/tools/platform_workflow_input_guard.py",
        "platform/tools/platform_workflow_remote_dispatch.py",
        "platform/tools/platform_update_cloudflare_ips.py",
        "platform/tools/platform_deploy_smoke_impl.py",
        "platform/tools/platform_health_monitor.py",
        "platform/tools/platform_validate_edge_policy.py",
        "platform/python_packages/platform_infra/db.py",
    }
)
RECOVERY_BOOTSTRAP_PATCH_FILE_COUNT = 79
RECOVERY_BOOTSTRAP_PATCH_FILE_DIGEST = (
    "f5be0f9518cdbedcb66067dcc362ed4e95a8cece93f22bdfc1bc672ca97a8e73"
)

# These paths are deliberately present in the recovery route allowlist but are
# outside this historical patch fixture. The remaining allowlisted paths plus
# the documentation files below derive the complete committed patch fixture
# without consulting the mutable checkout's git history.
RECOVERY_BOOTSTRAP_ALLOWLIST_ONLY_FILES = frozenset(
    {
        "platform/tests/test_platform_live_qa_guard.py",
        "platform/tests/test_platform_evidence_privacy.py",
        "platform/tests/test_platform_noop_source_binding.py",
        "platform/tools/platform_release_lock.sh",
        "platform/tests/test_platform_workflow_provenance.py",
        "platform/tests/test_platform_backup_probe_workflow_contract.py",
        "platform/tests/test_platform_verification_contract.py",
        "platform/tools/platform_deploy_baseline.py",
        "platform/tools/platform_baseline_runtime_proof.py",
        "platform/tools/platform_host_tools_bundle.py",
        "platform/tools/platform_noop_source_binding.py",
        "platform/tests/test_platform_release_active_artifact_proof.py",
        "platform/tools/platform_release_active_artifact_proof.py",
        "platform/tools/platform_release_capture_probe.py",
        "platform/tools/platform_validate_release_artifact.py",
        "platform/tools/platform_release_systemd_sidecar_disposition.py",
        "platform/tools/platform_workflow_provenance.py",
        "platform/tools/platform_cpu_diagnostic_pair.py",
    }
)
RECOVERY_BOOTSTRAP_PATCH_DOCS = frozenset(
    {
        "platform/docs/README.md",
        "platform/docs/adr/production-host-tools-provisioning.md",
        "platform/docs/adr/recovery-bootstrap-retained-abort.md",
        "platform/docs/deployment-runbook.md",
        "platform/docs/release-state-machine.md",
        "platform/docs/test-suite-governance.md",
    }
)

# This is the exact topology/recovery patch delta reviewed independently from
# the complete merge-base fixture above. Keep it separate: the pin-only subset
# remains a no-op, while runtime supervisor/dispatcher changes deploy.
RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES = frozenset(
    {
        ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
        ".github/workflows/platform-production-deploy.yml",
        ".github/workflows/platform-production-recovery-bootstrap-build.yml",
        ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        ".github/workflows/platform-production-release-recover.yml",
        ".github/workflows/platform-production-autodeploy.yml",
        "platform/contracts/host_tools_pin.json",
        "platform/alembic/env.py",
        "platform/deploy/systemd/deadlock-cloudflare-ips.service",
        "platform/deploy/systemd/deadlock-health-monitor.service",
        "platform/docs/adr/production-host-tools-provisioning.md",
        "platform/docs/adr/recovery-bootstrap-retained-abort.md",
        "platform/docs/deployment-runbook.md",
        "platform/tests/test_platform_cloudflare_ips.py",
        "platform/tests/test_platform_install_nginx.py",
        "platform/tests/test_platform_live_qa_wrappers.py",
        "platform/tests/test_platform_recovery_bootstrap.py",
        "platform/tests/test_platform_db.py",
        "platform/tests/test_platform_release_audit_hardening.py",
        "platform/tests/test_platform_release_recovery_boundaries.py",
        "platform/tests/test_platform_release_retention.py",
        "platform/tests/test_platform_storage_maintenance.py",
        "platform/tools/platform_ci_classifier.py",
        "platform/tools/platform_install_nginx.py",
        "platform/tools/platform_install_logging.sh",
        "platform/tools/platform_install_systemd_units.sh",
        "platform/tools/platform_production_classifier_artifact.py",
        "platform/tools/platform_production_deploy_supervisor.sh",
        "platform/tools/platform_recover_pending.sh",
        "platform/tools/platform_recovery_bootstrap.py",
        "platform/tools/platform_maintenance_failure_evidence.py",
        "platform/tools/platform_decrypt_maintenance_evidence.py",
        "platform/tools/platform_release_retention.py",
        "platform/tools/platform_tournament_list_read_model_recovery.py",
        "platform/tools/platform_release_restore_runtime.sh",
        "platform/tools/platform_release_transaction.py",
        "platform/tools/platform_run_alembic.sh",
        "platform/tools/platform_release_preflight.sh",
        "platform/tools/platform_test_catalog.py",
        "platform/tools/platform_update_cloudflare_ips.py",
        "platform/tools/platform_deploy_smoke_impl.py",
        "platform/tools/platform_health_monitor.py",
        "platform/tools/platform_validate_edge_policy.py",
        "platform/python_packages/platform_infra/db.py",
        "platform/tools/platform_workflow_remote_dispatch.py",
    }
)
RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILE_COUNT = 45
RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILE_DIGEST = (
    "ad3678c7702a11388630cfbfca4474ce71d643ce853c65a596b8ba7fa8b43d03"
)


def provenance() -> dict[str, object]:
    return {
        "repository": "StrayForest/old_sparky",
        "workflow": "Platform security and build",
        "job": "Verification contract",
        "run_id": "12345",
        "run_attempt": "2",
        "recovery_workflow_sha": "c" * 40,
        "source_sha": SOURCE_SHA,
        "artifact_name": "platform-ci-route-12345-2",
        "artifact_sha256": "b" * 64,
        "deployable": False,
    }


class RecoveryBootstrapBundleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        (self.source / "platform" / "tools").mkdir(parents=True)
        for name in recovery.RECOVERY_FILES:
            source = TOOLS / name
            destination = self.source / "platform" / "tools" / name
            shutil.copy2(source, destination, follow_symlinks=False)
            destination.chmod(0o755 if name.endswith(".sh") else 0o644)
        self.bundle = self.root / "bundle.zip"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self) -> dict[str, object]:
        return recovery.build_bundle(
            self.source,
            source_sha=SOURCE_SHA,
            provenance=provenance(),
            output=self.bundle,
        )

    def test_build_is_closed_deterministic_and_digest_bound(self) -> None:
        self.assertIn("platform_release_retention.py", recovery.RECOVERY_FILES)
        for trusted_helper in (
            "platform_install_systemd_units.sh",
            "platform_install_nginx.py",
            "platform_install_logging.sh",
            "platform_prepare_service_user.sh",
            "platform_render_service_envs.py",
            "platform_release_lock_exec.sh",
            "platform_update_cloudflare_ips.py",
            "platform_deploy_smoke.py",
            "platform_deploy_smoke_impl.py",
            "platform_safe_env_exec.py",
        ):
            self.assertIn(trusted_helper, recovery.RECOVERY_FILES)
        first = self.build()
        original = self.bundle.read_bytes()
        second_bundle = self.root / "bundle-2.zip"
        second = recovery.build_bundle(
            self.source,
            source_sha=SOURCE_SHA,
            provenance=provenance(),
            output=second_bundle,
        )
        self.assertEqual(original, second_bundle.read_bytes())
        self.assertEqual(first["bundle_sha256"], second["bundle_sha256"])
        result = recovery.verify_bundle(
            self.bundle,
            expected_source_sha=SOURCE_SHA,
            expected_provenance=provenance(),
        )
        self.assertEqual(result["bundle_sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(set(result["members"]), set(recovery.RECOVERY_FILES) | {"manifest.json"})
        self.assertFalse(result["manifest"]["deployable"])
        self.assertEqual(
            result["manifest"]["capabilities"],
            [
                "abort_retained_only",
                "recover_pending",
                "quarantine_populated_quiesce",
                "prune_task_releases",
                "prune_quarantined_candidate",
                "capture_maintenance_failure",
                "reset_maintenance_failed",
                "retire_committed_systemd_sidecar",
            ],
        )

    def test_source_symlink_hardlink_and_special_file_are_rejected(self) -> None:
        target = self.source / "platform" / "tools" / recovery.RECOVERY_FILES[0]
        target.unlink()
        target.symlink_to(TOOLS / recovery.RECOVERY_FILES[0])
        with self.assertRaises(recovery.RecoveryBootstrapError):
            self.build()
        target.unlink()
        os_link = self.source / "hardlink"
        os_link.write_bytes(b"x")
        target.hardlink_to(os_link)
        with self.assertRaises(recovery.RecoveryBootstrapError):
            self.build()
        target.unlink()
        target.mkdir()
        with self.assertRaises(recovery.RecoveryBootstrapError):
            self.build()

    def test_archive_rejects_traversal_duplicate_and_wrong_modes(self) -> None:
        self.build()
        def rewrite(mutator):
            altered = self.root / "altered.zip"
            with zipfile.ZipFile(self.bundle) as source, zipfile.ZipFile(altered, "w") as output:
                for info in source.infolist():
                    data = source.read(info)
                    mutator(output, info, data)
            return altered

        def duplicate(output, info, data):
            output.writestr(info, data)
            if info.filename.endswith("/manifest.json"):
                output.writestr(info, data)

        duplicate_archive = rewrite(duplicate)
        with self.assertRaises(recovery.RecoveryBootstrapError):
            recovery.verify_bundle(duplicate_archive)

        def traversal(output, info, data):
            if info.filename.endswith("/platform_recovery_bootstrap.py"):
                info.filename = "platform-recovery-bootstrap/../escape"
            output.writestr(info, data)

        traversal_archive = rewrite(traversal)
        with self.assertRaises(recovery.RecoveryBootstrapError):
            recovery.verify_bundle(traversal_archive)

        def wrong_mode(output, info, data):
            if info.filename.endswith("/platform_abort_retained_only.sh"):
                info.external_attr = (stat.S_IFREG | 0o444) << 16
            output.writestr(info, data)

        wrong_mode_archive = rewrite(wrong_mode)
        with self.assertRaises(recovery.RecoveryBootstrapError):
            recovery.verify_bundle(wrong_mode_archive)

        aggregate_archive = self.root / "aggregate-limit.zip"
        with zipfile.ZipFile(self.bundle) as source, zipfile.ZipFile(aggregate_archive, "w") as output:
            for info in source.infolist():
                data = source.read(info)
                if info.filename.endswith("/manifest.json"):
                    manifest = json.loads(data.decode("ascii"))
                    manifest["limits"]["max_total_member_bytes"] = 1
                    data = recovery._canonical_json(manifest)
                output.writestr(info, data)
        with mock.patch.object(recovery, "MAX_TOTAL_MEMBER_BYTES", 1):
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.verify_bundle(aggregate_archive)

    def test_archive_replacement_between_path_check_and_open_fails_closed(self) -> None:
        self.build()
        replacement = self.root / "replacement.zip"
        shutil.copy2(self.bundle, replacement)
        original_open = recovery.os.open

        def replace_before_open(path, flags, *arguments):
            if Path(path) == self.bundle:
                self.bundle.unlink()
                self.bundle.symlink_to(replacement)
            return original_open(path, flags, *arguments)

        with mock.patch.object(recovery.os, "open", side_effect=replace_before_open):
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.verify_bundle(self.bundle)

    def test_manifest_duplicate_keys_and_provenance_schema_are_rejected(self) -> None:
        self.build()
        altered = self.root / "manifest-duplicate.zip"
        with zipfile.ZipFile(self.bundle) as source, zipfile.ZipFile(altered, "w") as output:
            for info in source.infolist():
                data = source.read(info)
                if info.filename.endswith("/manifest.json"):
                    data = data.replace(b'"schema":1', b'"schema":1,"schema":1')
                output.writestr(info, data)
        with self.assertRaises(recovery.RecoveryBootstrapError):
            recovery.verify_bundle(altered)

        bad = provenance()
        bad["deployable"] = True
        with self.assertRaises(recovery.RecoveryBootstrapError):
            recovery._provenance_schema(bad)

    def test_recovery_child_timeout_terminates_its_process_group(self) -> None:
        child = mock.Mock(pid=4321)
        child.wait.side_effect = [subprocess.TimeoutExpired(["helper"], 1), None]
        with (
            mock.patch.object(recovery.subprocess, "Popen", return_value=child) as popen,
            mock.patch.object(recovery.os, "killpg") as killpg,
        ):
            with self.assertRaises(recovery.RecoveryChildError) as raised:
                recovery._run_recovery_child(["helper"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(4321, recovery.signal.SIGTERM)
        self.assertEqual(raised.exception.stage, "recovery_child")
        self.assertEqual(raised.exception.outcome, "timeout")
        self.assertIsNone(raised.exception.child_exit)

    def test_recovery_child_diagnostic_is_closed_and_redacts_child_details(self) -> None:
        command = [
            "/usr/bin/python3",
            "-I",
            "/private/argv-path/platform_release_transaction.py",
            "restore-legacy-services",
            "--state",
            "/private/receipt-path/.release-operation.json",
        ]
        cases: tuple[tuple[str, int | None], ...] = (
            ("spawn_failed", None),
            ("timeout", None),
            ("child_exit", 17),
        )
        for outcome, child_exit in cases:
            with self.subTest(outcome=outcome):
                child = mock.Mock(pid=7890)
                if outcome == "spawn_failed":
                    popen_patch = mock.patch.object(
                        recovery.subprocess,
                        "Popen",
                        side_effect=OSError("PRIVATE_EXCEPTION /private/error-path"),
                    )
                elif outcome == "timeout":
                    child.wait.side_effect = [
                        subprocess.TimeoutExpired(command, 120),
                        None,
                    ]
                    popen_patch = mock.patch.object(
                        recovery.subprocess,
                        "Popen",
                        return_value=child,
                    )
                else:
                    child.wait.return_value = child_exit
                    popen_patch = mock.patch.object(
                        recovery.subprocess,
                        "Popen",
                        return_value=child,
                    )

                with popen_patch, mock.patch.object(recovery.os, "killpg"):
                    with self.assertRaises(recovery.RecoveryChildError) as raised:
                        recovery._run_recovery_child(
                            command,
                            stage="legacy_restore_services",
                        )

                error = raised.exception
                self.assertEqual(error.stage, "legacy_restore_services")
                self.assertEqual(error.outcome, outcome)
                self.assertEqual(error.child_exit, child_exit)
                self.assertEqual(
                    error.args,
                    ("retained recovery child did not complete",),
                )
                self.assertEqual(
                    set(error.__dict__),
                    {"stage", "outcome", "child_exit"},
                )
                self.assertNotIn("/private/", str(error))
                self.assertNotIn("PRIVATE_EXCEPTION", str(error))

                stderr = io.StringIO()
                with (
                    mock.patch.object(
                        recovery,
                        "abort_retained_only",
                        side_effect=error,
                    ),
                    mock.patch("sys.stderr", stderr),
                ):
                    status = recovery.main(
                        [
                            "abort_retained_only",
                            "--app-dir",
                            "/private/app-path",
                        ]
                    )
                self.assertEqual(status, 2)
                child_status = "none" if child_exit is None else str(child_exit)
                self.assertEqual(
                    stderr.getvalue(),
                    "RECOVERY_BOOTSTRAP_DIAGNOSTIC schema=1 "
                    f"stage=legacy_restore_services outcome={outcome} "
                    f"child_exit={child_status}\n"
                    "RECOVERY_BOOTSTRAP schema=1 status=failed "
                    "capability=abort_retained_only deployable=false\n",
                )
                self.assertNotIn("/private/", stderr.getvalue())
                self.assertNotIn("PRIVATE_EXCEPTION", stderr.getvalue())


class RecoveryBootstrapInstallTests(unittest.TestCase):
    def test_install_uses_digest_generation_and_is_atomic(self) -> None:
        if not hasattr(recovery.os, "geteuid") or recovery.os.geteuid() != 0:
            self.skipTest("install contract requires root")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            (source / "platform" / "tools").mkdir(parents=True)
            for name in recovery.RECOVERY_FILES:
                shutil.copy2(TOOLS / name, source / "platform" / "tools" / name)
            bundle = root / "bundle.zip"
            result = recovery.build_bundle(source, source_sha=SOURCE_SHA, provenance=provenance(), output=bundle)
            app = root / "app"
            (app / "shared").mkdir(parents=True)
            app.chmod(0o755)
            (app / "shared").chmod(0o755)
            installed = recovery.install_bundle(bundle, app_dir=app, expected_bundle_sha=result["bundle_sha256"])
            self.assertEqual(installed.name, result["bundle_sha256"])
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o555)
            for name in ("platform_release_systemd_state.py", "platform_release_transaction.py"):
                self.assertEqual(stat.S_IMODE((installed / name).stat().st_mode), 0o444)
            self.assertEqual(
                recovery.main(
                    [
                        "validate-generation",
                        "--generation",
                        str(installed),
                        "--bundle-sha",
                        result["bundle_sha256"],
                    ]
                ),
                0,
            )
            self.assertEqual(recovery.install_bundle(bundle, app_dir=app), installed)
            member = installed / "platform_recovery_bootstrap.py"
            member.chmod(0o644)
            tampered = member.read_bytes() + b"\n# tampered generation\n"
            member.write_bytes(tampered)
            member.chmod(0o444)
            manifest_path = installed / "manifest.json"
            manifest_path.chmod(0o644)
            manifest = json.loads(manifest_path.read_text(encoding="ascii"))
            for record in manifest["files"]:
                if record["path"] == member.name:
                    record["sha256"] = hashlib.sha256(tampered).hexdigest()
                    break
            manifest_path.write_bytes(recovery._canonical_json(manifest))
            manifest_path.chmod(0o444)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.install_bundle(bundle, app_dir=app)
            self.assertFalse(any(path.name.startswith(".") for path in (app / "shared" / ".release-recovery" / "generations").iterdir()))


class RecoveryLegacyReadinessTests(unittest.TestCase):
    @staticmethod
    def _record() -> dict[str, object]:
        return {
            "phase": "recovery-restored",
            "operation": "install",
            "candidate_path": Path("/private/nonexistent-candidate"),
            "service_state_before": {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
            "service_enabled_before": {
                "deadlock-api": "enabled",
                "deadlock-worker": "disabled",
                "deadlock-web": "enabled",
            },
            "timer_active_before": True,
            "timer_enabled_before": "enabled",
        }

    def _mark_patches(
        self,
        transaction: object,
        record: dict[str, object],
        *,
        time_module: object,
    ) -> tuple[tuple[object, ...], mock.Mock]:
        service_state = record["service_state_before"]
        service_enabled = record["service_enabled_before"]
        enabled = dict(service_enabled)
        enabled["deadlock-cloudflare-ips.timer"] = "enabled"
        states = dict(service_state)
        states["deadlock-cloudflare-ips.timer"] = "active"
        write_record = mock.Mock()
        return (
            (
                mock.patch.object(
                    transaction, "_systemctl_path", side_effect=lambda value: value
                ),
                mock.patch.object(transaction, "_load_record", return_value=record),
                mock.patch.object(transaction, "_validate_legacy_liveqa_recovery"),
                # This fixture targets the bounded readiness loop. The
                # release-transaction owners independently verify durable
                # purge-proof binding; model that prerequisite here so the
                # test reaches the readiness subprocess path.
                mock.patch.object(transaction, "_require_profile_access_cache_purge_proof"),
                mock.patch.object(
                    transaction,
                    "_read_systemctl_enabled",
                    side_effect=lambda _path, unit: enabled[unit],
                ),
                mock.patch.object(
                    transaction,
                    "_read_systemctl_state",
                    side_effect=lambda _path, unit: states[unit],
                ),
                mock.patch.object(
                    transaction, "_record_for_write", side_effect=lambda value: value
                ),
                mock.patch.object(transaction, "_write_record", new=write_record),
                mock.patch.object(transaction, "time", time_module),
            ),
            write_record,
        )

    def test_transient_readiness_failures_retry_api_then_web(self) -> None:
        from tools import platform_release_transaction as transaction

        record = self._record()
        calls: list[tuple[list[str], float]] = []
        returns = iter((22, 0, 22, 0))

        def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((command, kwargs["timeout"]))
            return subprocess.CompletedProcess(command, next(returns))

        clock = mock.Mock(monotonic=mock.Mock(return_value=0.0), sleep=mock.Mock())
        patches, write_record = self._mark_patches(transaction, record, time_module=clock)
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with mock.patch.object(transaction.subprocess, "run", side_effect=run):
                transaction.mark_legacy_services_restored(
                    Path("/private/state"), systemctl="/usr/bin/systemctl"
                )

        self.assertEqual(record["phase"], "legacy-services-restored")
        write_record.assert_called_once()
        self.assertEqual(
            [command[-1] for command, _timeout in calls],
            [
                "http://127.0.0.1:8010/api/v1/health/ready",
                "http://127.0.0.1:8010/api/v1/health/ready",
                "http://127.0.0.1:3000/",
                "http://127.0.0.1:3000/",
            ],
        )
        for command, timeout in calls:
            options = [command[index : index + 2] for index in range(len(command) - 1)]
            self.assertIn(["--max-time", "2"], options)
            self.assertLessEqual(timeout, 3.0)
        self.assertEqual(clock.sleep.call_args_list, [mock.call(1.0), mock.call(1.0)])

    def test_permanent_timeouts_share_one_bounded_budget_without_marking_phase(self) -> None:
        from tools import platform_release_transaction as transaction

        record = self._record()
        now = {"value": 0.0}
        timeouts: list[float] = []

        def monotonic() -> float:
            return now["value"]

        def sleep(seconds: float) -> None:
            now["value"] += seconds

        def run(command: list[str], **kwargs: object) -> None:
            timeout = kwargs["timeout"]
            timeouts.append(timeout)
            now["value"] += timeout
            raise subprocess.TimeoutExpired(command, timeout)

        clock = mock.Mock(monotonic=monotonic, sleep=sleep)
        patches, write_record = self._mark_patches(transaction, record, time_module=clock)
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with mock.patch.object(transaction.subprocess, "run", side_effect=run):
                with self.assertRaises(transaction.TransactionError):
                    transaction.mark_legacy_services_restored(
                        Path("/private/state"), systemctl="/usr/bin/systemctl"
                    )

        self.assertEqual(record["phase"], "recovery-restored")
        write_record.assert_not_called()
        self.assertEqual(now["value"], transaction.LEGACY_READINESS_TIMEOUT_SECONDS)
        self.assertEqual(timeouts, [3.0, 3.0, 3.0, 3.0, 3.0, 3.0, 3.0, 2.0])

    def test_readiness_success_at_deadline_is_rejected_without_marking_phase(self) -> None:
        from tools import platform_release_transaction as transaction

        record = self._record()
        record["service_state_before"] = {
            "deadlock-api": "active",
            "deadlock-worker": "inactive",
            "deadlock-web": "inactive",
        }
        now = iter((0.0, 0.0, transaction.LEGACY_READINESS_TIMEOUT_SECONDS))
        clock = mock.Mock(monotonic=mock.Mock(side_effect=lambda: next(now)), sleep=mock.Mock())
        patches, write_record = self._mark_patches(
            transaction,
            record,
            time_module=clock,
        )
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with mock.patch.object(
                transaction.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(["curl"], 0),
            ):
                with self.assertRaises(transaction.TransactionError):
                    transaction.mark_legacy_services_restored(
                        Path("/private/state"), systemctl="/usr/bin/systemctl"
                    )

        self.assertEqual(record["phase"], "recovery-restored")
        write_record.assert_not_called()
        clock.sleep.assert_not_called()

    def test_inactive_snapshot_skips_readiness_endpoints(self) -> None:
        from tools import platform_release_transaction as transaction

        clock = mock.Mock(monotonic=mock.Mock(return_value=0.0), sleep=mock.Mock())
        with (
            mock.patch.object(transaction, "time", clock),
            mock.patch.object(transaction.subprocess, "run") as run,
        ):
            transaction._verify_legacy_readiness(
                {
                    "service_state_before": {
                        "deadlock-api": "inactive",
                        "deadlock-worker": "inactive",
                        "deadlock-web": "inactive",
                    }
                }
            )
        run.assert_not_called()
        clock.sleep.assert_not_called()


class RecoveryBootstrapContractTests(unittest.TestCase):
    @staticmethod
    def _p12_sidecar_fixture(root: Path, *, bad_operation_id: bool = False) -> tuple[Path, bytes, dict[str, str], dict[str, str]]:
        app = root / "app"
        shared = app / "shared"
        releases = app / "releases"
        p12 = releases / sidecar_disposition.RELEASE_SLUG
        p9 = releases / sidecar_disposition.BASELINE_RELEASE_SLUG
        prior = releases / "gha-900002-1-eeeeeeeeeeee"
        for directory in (shared, p12, p9, prior):
            directory.mkdir(parents=True, exist_ok=True)
        (app / "current").symlink_to(Path("releases") / sidecar_disposition.RELEASE_SLUG)
        (app / "previous").symlink_to(Path("releases") / sidecar_disposition.BASELINE_RELEASE_SLUG)

        def identity(path: Path) -> dict[str, int]:
            info = path.stat()
            return {"dev": info.st_dev, "ino": info.st_ino}

        helper_digests = {"fixture-helper": "a" * 64}
        sidecar = {
            "schema": 1,
            "operation": "rollback",
            "operation_id": "0" * 32 if bad_operation_id else sidecar_disposition.INSTALL_OPERATION_ID,
            "app_dir": str(app),
            "current_before": str(p9),
            "previous_before": str(prior),
            "current_before_identity": identity(p9),
            "previous_before_identity": identity(prior),
            "helper_digests": {"current_before": helper_digests},
            "units": [
                {"name": name, "active": "active", "enabled": "enabled"}
                for name in sidecar_disposition.OWNED_UNITS
            ],
        }
        raw = (json.dumps(sidecar, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        if len(raw) > 2821:
            raise AssertionError("synthetic sidecar exceeds fixed fixture size")
        raw += b" " * (2821 - len(raw))
        path = shared / ".release-systemd-state.json"
        path.write_bytes(raw)
        os.chmod(path, 0o600)
        os.chown(path, 0, 0)
        expected = {
            "source_sha": sidecar_disposition.SOURCE_SHA,
            "run_id": sidecar_disposition.DEPLOY_RUN_ID,
            "run_attempt": sidecar_disposition.DEPLOY_RUN_ATTEMPT,
            "slug": sidecar_disposition.RELEASE_SLUG,
            "install_operation_id": sidecar_disposition.INSTALL_OPERATION_ID,
            "transaction_sha256": sidecar_disposition.OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
            "sidecar_sha256": __import__("hashlib").sha256(raw).hexdigest(),
            "gate_operation_id": sidecar_disposition.GATE_OPERATION_ID,
        }
        return app, raw, expected, helper_digests

    @staticmethod
    def _set_assignment(source: str, name: str) -> frozenset[str]:
        tree = ast.parse(source)
        assignments = [
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
        ]
        if len(assignments) != 1:
            raise AssertionError(f"expected one {name} assignment")
        value = assignments[0].value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "frozenset"
        ):
            if len(value.args) != 1 or value.keywords:
                raise AssertionError(f"{name} frozenset expression is malformed")
            value = value.args[0]
        parsed = ast.literal_eval(value)
        if not isinstance(parsed, (set, frozenset, list, tuple)):
            raise AssertionError(f"{name} is not a literal set")
        if not all(isinstance(item, str) for item in parsed):
            raise AssertionError(f"{name} contains a non-string path")
        return frozenset(parsed)

    @classmethod
    def _workflow_bundle_set(cls, source: str) -> frozenset[str]:
        marker = "          expected = {\n"
        start = source.index(marker)
        end = source.index("          }\n", start) + len("          }\n")
        return cls._set_assignment(textwrap.dedent(source[start:end]), "expected")

    @classmethod
    def _run_reset_capture_artifact_fetch_contract(cls, workflow: str) -> None:
        fetch = workflow.split(
            "- name: Fetch and validate exact maintenance receipt", 1
        )[1].split("\n      - name:", 1)[0]
        script = textwrap.dedent(fetch.split("run: |\n", 1)[1])
        env_line = next(
            line for line in fetch.splitlines() if line.strip().startswith("BUNDLE_SHA:")
        )
        reference = env_line.split("${{ steps.", 1)[1].split(" }}", 1)[0]
        step_name, output_name = reference.split(".outputs.", 1)

        source_sha = "a" * 40
        bundle_sha = "b" * 64
        evidence_sha = "c" * 64
        receipt = {
            "schema": 1,
            "kind": "maintenance_failure_receipt",
            "repository": "StrayForest/old_sparky",
            "workflow_path": ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            "capture_run_id": "56789",
            "capture_run_attempt": "1",
            "source_sha": source_sha,
            "bundle_sha256": bundle_sha,
            "security_run_id": "12345",
            "security_run_attempt": "1",
            "recovery_run_id": "23456",
            "recovery_run_attempt": "1",
            "publisher_run_id": "34567",
            "publisher_run_attempt": "1",
            "evidence_sha256": evidence_sha,
            "service_state": "failed",
            "invocation_bound": True,
            "timer_active": True,
            "timer_enabled": True,
            "queued_job_count": 0,
            "cgroup_member_count": 0,
            "host_bound": True,
            "historical_cause": "unknown",
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixtures = root / "fixtures"
            bin_dir = root / "bin"
            runner_temp = root / "runner-temp"
            for directory in (fixtures, bin_dir, runner_temp):
                directory.mkdir()
            run_record = {
                "id": 56789,
                "run_attempt": 1,
                "name": "Platform production recovery bootstrap abort",
                "path": receipt["workflow_path"],
                "head_branch": "dev",
                "head_sha": source_sha,
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
            }
            (fixtures / "run.json").write_text(
                json.dumps(run_record), encoding="utf-8"
            )
            archive_path = fixtures / "capture.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                member = zipfile.ZipInfo("receipt.json")
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(member, json.dumps(receipt, separators=(",", ":")).encode("ascii"))
            archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            artifact_listing = {
                "total_count": 1,
                "artifacts": [
                    {
                        "id": 901,
                        "name": "platform-maintenance-receipt-56789-1",
                        "expired": False,
                        "digest": f"sha256:{archive_digest}",
                        "size_in_bytes": archive_path.stat().st_size,
                        "workflow_run": {
                            "id": 56789,
                            "head_sha": source_sha,
                            "run_attempt": 1,
                        },
                    }
                ],
            }
            (fixtures / "artifacts.json").write_text(
                json.dumps(artifact_listing), encoding="utf-8"
            )
            curl = bin_dir / "curl"
            curl.write_text(
                "#!/usr/bin/env python3\n"
                "import os, shutil, sys\n"
                "args = sys.argv[1:]\n"
                "url = next(arg for arg in args if arg.startswith('https://'))\n"
                "output = args[args.index('--output') + 1]\n"
                "root = os.environ['CURL_FIXTURES']\n"
                "if url.endswith('/actions/runs/56789/attempts/1'):\n"
                "    source = os.path.join(root, 'run.json')\n"
                "elif url.endswith('/actions/runs/56789/artifacts?per_page=100&page=1'):\n"
                "    source = os.path.join(root, 'artifacts.json')\n"
                "elif url.endswith('/actions/artifacts/901/zip'):\n"
                "    source = os.path.join(root, 'capture.zip')\n"
                "else:\n"
                "    raise SystemExit('unexpected fake API path')\n"
                "shutil.copyfile(source, output)\n",
                encoding="utf-8",
            )
            curl.chmod(0o755)
            github_output = root / "github-output"
            github_output.touch(mode=0o600)
            github_summary = root / "github-summary"
            github_summary.touch(mode=0o600)
            step_outputs = {
                "evidence": {"source_sha": source_sha},
                "bundle": {"bundle_sha": bundle_sha},
            }
            bundle_output = step_outputs.get(step_name, {}).get(output_name, "")
            environment = {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CURL_FIXTURES": str(fixtures),
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(github_output),
                "GITHUB_STEP_SUMMARY": str(github_summary),
                "GITHUB_API_URL": "https://api.github.test",
                "REPOSITORY": "StrayForest/old_sparky",
                "GH_TOKEN": "fixture-token",
                "CAPTURE_RUN_ID": "56789",
                "CAPTURE_RUN_ATTEMPT": "1",
                "SOURCE_SHA": source_sha,
                "BUNDLE_SHA": bundle_output,
                "SECURITY_RUN_ID": "12345",
                "SECURITY_RUN_ATTEMPT": "1",
                "RECOVERY_RUN_ID": "23456",
                "RECOVERY_RUN_ATTEMPT": "1",
                "PUBLISHER_RUN_ID": "34567",
                "PUBLISHER_RUN_ATTEMPT": "1",
            }
            result = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-e", "-u", "-o", "pipefail", "-c", script],
                env=environment,
                cwd=root,
                capture_output=True,
                check=False,
                text=True,
            )
            if result.returncode != 0:
                raise AssertionError(
                    "extracted reset capture-artifact fetch failed: "
                    f"stdout={result.stdout!r} stderr={result.stderr!r}"
                )
            output_text = github_output.read_text(encoding="ascii")
            if reference != "bundle.outputs.bundle_sha" or "artifact_id=901\n" not in output_text or f"artifact_digest={archive_digest}\n" not in output_text or f"evidence_sha256={evidence_sha}\n" not in output_text:
                raise AssertionError("reset fetch did not bind the exact receipt, archive and host evidence digest")
            receipt = dict(receipt)
            receipt.update({
                "schema": 2,
                "transaction_state": "p12_sidecar_only",
                "sidecar_sha256": maintenance_evidence.P12_SIDECAR_SHA256,
                "timer_catchup_guard": "passed",
            })
            with zipfile.ZipFile(archive_path, "w") as archive:
                member = zipfile.ZipInfo("receipt.json")
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(member, json.dumps(receipt, separators=(",", ":")).encode("ascii"))
            archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
            artifact_listing["artifacts"][0]["digest"] = f"sha256:{archive_digest}"
            artifact_listing["artifacts"][0]["size_in_bytes"] = archive_path.stat().st_size
            (fixtures / "artifacts.json").write_text(json.dumps(artifact_listing), encoding="utf-8")
            p12_output = root / "github-output-p12"
            p12_output.touch(mode=0o600)
            p12_environment = dict(environment, GITHUB_OUTPUT=str(p12_output))
            p12_result = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-e", "-u", "-o", "pipefail", "-c", script],
                env=p12_environment, cwd=root, capture_output=True, check=False, text=True,
            )
            if p12_result.returncode != 0:
                raise AssertionError(
                    "reset fetch rejected exact P12 receipt: "
                    f"stdout={p12_result.stdout!r} stderr={p12_result.stderr!r}"
                )
            p12_text = p12_output.read_text(encoding="ascii")
            for binding in (
                "transaction_state=p12_sidecar_only\n",
                f"sidecar_sha256={maintenance_evidence.P12_SIDECAR_SHA256}\n",
                "timer_catchup_guard=passed\n",
            ):
                if binding not in p12_text:
                    raise AssertionError("reset fetch omitted a P12-only receipt binding")
            for index, mutation in enumerate(("unexpected_private_field", "wrong_source", "wrong_capture_run", "wrong_archive_digest")):
                changed = dict(receipt)
                if mutation == "unexpected_private_field":
                    changed["journal"] = "private diagnostic text"
                elif mutation == "wrong_source":
                    changed["source_sha"] = "f" * 40
                elif mutation == "wrong_capture_run":
                    changed["capture_run_id"] = "56790"
                with zipfile.ZipFile(archive_path, "w") as archive:
                    member = zipfile.ZipInfo("receipt.json")
                    member.create_system = 3
                    member.external_attr = (stat.S_IFREG | 0o600) << 16
                    archive.writestr(member, json.dumps(changed, separators=(",", ":")).encode("ascii"))
                changed_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
                if mutation != "wrong_archive_digest":
                    artifact_listing["artifacts"][0]["digest"] = f"sha256:{changed_digest}"
                else:
                    archive_path.write_bytes(archive_path.read_bytes() + b"tampered")
                    artifact_listing["artifacts"][0]["digest"] = f"sha256:{archive_digest}"
                (fixtures / "artifacts.json").write_text(json.dumps(artifact_listing), encoding="utf-8")
                bad_output = root / f"github-output-invalid-{index}"
                bad_output.touch(mode=0o600)
                invalid_environment = dict(environment, GITHUB_OUTPUT=str(bad_output))
                invalid = subprocess.run(
                    ["/bin/bash", "--noprofile", "--norc", "-e", "-u", "-o", "pipefail", "-c", script],
                    env=invalid_environment, cwd=root, capture_output=True, check=False, text=True,
                )
                if invalid.returncode == 0:
                    raise AssertionError(f"reset fetch accepted invalid receipt case {mutation}")

    def test_fixed_entrypoint_has_only_abort_retained_capability(self) -> None:
        script = (TOOLS / "platform_abort_retained_only.sh").read_text(encoding="utf-8")
        self.assertIn("abort_retained_only", script)
        self.assertNotIn("git checkout", script)
        self.assertNotIn("systemctl restart", script)
        self.assertNotIn("--downgrade", script)
        self.assertIn("--generation", script)

    def test_initial_receipt_stale_systemd_pair_is_retained_then_retryable(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("initial recovery contract requires root")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            releases = app / "releases"
            shared = app / "shared"
            candidate = releases / "initial-candidate"
            releases.mkdir(parents=True)
            shared.mkdir()
            candidate.mkdir()
            for path in (app, releases, shared, candidate):
                path.chmod(0o755)
            state = shared / ".release-operation.json"
            stale_systemd = shared / ".release-systemd-state.json"
            snapshot = {
                unit: {"active": "inactive", "enabled": "disabled"}
                for unit in recovery.INITIAL_SYSTEMD_UNITS
            }
            metadata = candidate.lstat()
            receipt = {
                "version": 2,
                "operation": "install",
                "operation_id": "a" * 32,
                "phase": "staged",
                "app_dir": str(app),
                "current_before": None,
                "previous_before": None,
                "candidate_release": str(candidate),
                "shared_venv": str(shared / "venv"),
                "peer": str(shared / ".venv-install-initial-candidate.none"),
                "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                "transition": "none",
                "shared_before": None,
                "peer_before": None,
                "current_before_identity": None,
                "previous_before_identity": None,
                "candidate_identity": {"dev": metadata.st_dev, "ino": metadata.st_ino},
                "remove_env_on_recovery": False,
                "service_state_before": {
                    "deadlock-api": "inactive",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "inactive",
                },
                "service_enabled_before": {
                    "deadlock-api": "disabled",
                    "deadlock-worker": "disabled",
                    "deadlock-web": "disabled",
                },
                "quiesced_services": [
                    "deadlock-api",
                    "deadlock-worker",
                    "deadlock-web",
                ],
                "timer_active_before": False,
                "timer_enabled_before": "disabled",
                "systemd_state_before": snapshot,
            }
            state.write_text(json.dumps(receipt, sort_keys=True) + "\n", encoding="ascii")
            state.chmod(0o600)
            stale_systemd.write_text("{}\n", encoding="ascii")
            stale_systemd.chmod(0o600)
            generation = root / ("b" * 64)

            with (
                mock.patch.object(recovery.os, "geteuid", return_value=0),
                mock.patch.object(recovery, "_validate_generation_tree"),
                mock.patch.object(recovery, "_run_recovery_child") as child,
            ):
                with self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery.abort_retained_only(app_dir=app, generation=generation)
                child.assert_not_called()
                self.assertTrue(state.exists())
                self.assertTrue(candidate.exists())
                self.assertTrue(stale_systemd.exists())

                stale_systemd.unlink()

                def complete_cleanup(command: list[str]) -> None:
                    if "complete-recovery" not in command:
                        return
                    if "--retain-receipt" in command:
                        candidate.rmdir()
                    else:
                        state.unlink()

                child.side_effect = complete_cleanup
                recovery.abort_retained_only(app_dir=app, generation=generation)

            commands = [call.args[0] for call in child.call_args_list]
            restore_index = next(
                index
                for index, command in enumerate(commands)
                if "restore-initial-systemd" in command
            )
            cleanup_index = next(
                index
                for index, command in enumerate(commands)
                if "complete-recovery" in command and "--retain-receipt" in command
            )
            self.assertLess(restore_index, cleanup_index)
            self.assertFalse(state.exists())
            self.assertFalse(candidate.exists())

    def test_build_workflow_is_trusted_default_branch_secret_free_and_non_deployable(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-build.yml").read_text(encoding="utf-8")
        publisher = (REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-publish.yml").read_text(encoding="utf-8")
        self.assertIn("github.event.workflow_run.head_branch == 'dev'", workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", workflow)
        self.assertIn('"deployable": False', workflow)
        self.assertNotIn("needs: build", workflow)
        self.assertNotIn("Upload closed recovery evidence", workflow)
        self.assertIn("workflow_run", publisher)
        self.assertIn("publisher-validate", publisher)
        self.assertIn("Upload closed recovery evidence", publisher)
        self.assertIn("PRODUCER_RUN_ID", publisher)
        self.assertIn("PUBLISHER_WORKFLOW_SHA", publisher)
        self.assertIn('row.get("status") == "in_progress"', publisher)
        self.assertIn('row.get("conclusion") is None', publisher)
        self.assertIn('--artifact-sha256 "$BUNDLE_ARTIFACT_SHA256"', publisher)
        self.assertIn('--provenance "$PROVENANCE_PATH"', publisher)
        self.assertIn('GH_TOKEN: ${{ github.token }}', publisher)
        self.assertIn("recovery producer", (TOOLS / "platform_recovery_bootstrap.py").read_text(encoding="utf-8"))
        self.assertIn("actions: read", workflow)
        self.assertNotIn("PROD_SSH_KEY", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("secrets.", publisher)

    def test_build_workflow_completed_trigger_gate_and_producer_handoff(self) -> None:
        workflow = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-build.yml"
        ).read_text(encoding="utf-8")
        gate_start = workflow.index("    if: >-", workflow.index("  build:"))
        gate_end = workflow.index("    runs-on:", gate_start)
        gate = workflow[gate_start:gate_end]
        eligible = {
            "ref": "refs/heads/dev",
            "conclusion": "success",
            "event": "push",
            "head_branch": "dev",
            "repository": "StrayForest/old_sparky",
            "name": "Platform security and build",
            "path": ".github/workflows/platform-security.yml",
        }
        ineligible = dict(eligible, conclusion="failure")

        def accepted(event: dict[str, str]) -> bool:
            return (
                event["ref"] == "refs/heads/dev"
                and event["conclusion"] == "success"
                and event["event"] == "push"
                and event["head_branch"] == "dev"
                and event["repository"] == "StrayForest/old_sparky"
                and event["name"] == "Platform security and build"
                and event["path"] == ".github/workflows/platform-security.yml"
            )

        self.assertTrue(accepted(eligible))
        self.assertFalse(accepted(ineligible))
        for condition in (
            "github.event.workflow_run.conclusion == 'success'",
            "github.event.workflow_run.event == 'push'",
            "github.event.workflow_run.head_branch == 'dev'",
            "github.event.workflow_run.head_repository.full_name == 'StrayForest/old_sparky'",
            "github.event.workflow_run.name == 'Platform security and build'",
            "github.event.workflow_run.path == '.github/workflows/platform-security.yml'",
        ):
            self.assertIn(condition, gate)
        self.assertIn("status\") == \"completed\"", workflow)
        self.assertIn("conclusion\") == \"success\"", workflow)

    def test_recovery_capability_evidence_consumers_match_canonical_closed_set(self) -> None:
        consumers = (
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml",
        )
        for path in consumers:
            source = path.read_text(encoding="utf-8")
            literals = re.findall(
                r'payload\.get\("capabilities"\)\s*!=\s*(\[[^\n]+?\])',
                source,
            )
            with self.subTest(workflow=path.name):
                self.assertTrue(literals, "closed capability predicate is missing")
                self.assertTrue(all(
                    json.loads(literal) == recovery.RECOVERY_CAPABILITIES
                    for literal in literals
                ))
                if path.name == "platform-production-recovery-bootstrap-abort.yml":
                    self.assertNotIn("retire-p12-orphaned", source)
                    inputs = source.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
                    self.assertNotIn("retire_committed_systemd_sidecar:", inputs)
                    self.assertIn("ACTION: ${{ inputs.action }}", source)
                    self.assertIn("default: abort_retained_only", inputs)
                self.assertIn("set(payload) !=", source)
                self.assertIn('payload.get("deployable") is not False', source)

    def test_manual_abort_validates_artifacts_before_secrets_and_uses_bundle_only(self) -> None:
        self._assert_runtime_child_private_capture_is_opt_in_bounded_and_runner_only()
        workflow = (REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-abort.yml").read_text(encoding="utf-8")
        self._run_reset_capture_artifact_fetch_contract(workflow)
        parser_match = re.search(
            r"<<'PY_DIAGNOSTIC'\n(.*?)\n          PY_DIAGNOSTIC\n",
            workflow,
            re.DOTALL,
        )
        self.assertIsNotNone(parser_match)
        diagnostic_parser = textwrap.dedent(parser_match.group(1))
        self.assertIn("len(raw) > 4096", diagnostic_parser)
        self.assertIn("len(lines) > 64", diagnostic_parser)
        self.assertIn("len(candidates) != 1", diagnostic_parser)
        self.assertIn("error_class=remote_diagnostic_unavailable", diagnostic_parser)
        self.assertNotIn('cat "$RUNNER_TEMP/maintenance-action.stderr"', workflow)
        valid_diagnostic = (
            "MAINTENANCE_EVIDENCE schema=1 status=diagnostic "
            "stage=systemd_properties error_code=unit_properties_unavailable private=true\n"
        )
        unavailable = (
            "MAINTENANCE_EVIDENCE schema=1 status=failed "
            "error_class=remote_diagnostic_unavailable"
        )
        with tempfile.TemporaryDirectory(prefix="platform-maintenance-diagnostic-") as temporary:
            diagnostic_file = Path(temporary) / "remote.stderr"

            def project(raw: bytes) -> subprocess.CompletedProcess[str]:
                diagnostic_file.write_bytes(raw)
                return subprocess.run(
                    [sys.executable, "-I", "-B", "-", str(diagnostic_file)],
                    input=diagnostic_parser,
                    capture_output=True,
                    text=True,
                    check=False,
                )

            accepted = project(valid_diagnostic.encode("ascii"))
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            self.assertEqual(accepted.stdout.strip(), valid_diagnostic.strip())
            noisy_but_valid = project(
                b"SENTINEL_PRIVATE_CAUSE credentials\n"
                + valid_diagnostic.encode("ascii")
                + b"transport noise\n"
            )
            self.assertEqual(noisy_but_valid.returncode, 0, noisy_but_valid.stderr)
            self.assertEqual(noisy_but_valid.stdout.strip(), valid_diagnostic.strip())
            self.assertNotIn("SENTINEL_PRIVATE_CAUSE", noisy_but_valid.stdout)
            generic_helper = project(
                b"MAINTENANCE_EVIDENCE schema=1 status=failed "
                b"error_code=capture_guard_failed\n"
            )
            self.assertEqual(generic_helper.stdout.strip(),
                             "MAINTENANCE_EVIDENCE schema=1 status=failed error_code=capture_guard_failed")
            for rejected in (
                b"SENTINEL_PRIVATE_CAUSE credentials\ntransport noise\n",
                valid_diagnostic.encode("ascii") * 2,
                valid_diagnostic.encode("ascii") + b"MAINTENANCE_EVIDENCE unknown\n",
                b"MAINTENANCE_EVIDENCE schema=1 status=diagnostic stage=unknown error_code=unknown private=true\n",
                b"MAINTENANCE_EVIDENCE schema=1 status=diagnostic stage=systemd_jobs error_code=unit_properties_unavailable private=true\n",
                b"MAINTENANCE_EVIDENCE schema=1 status=diagnostic stage=systemd_jobs error_code=jobs_unavailable_or_malformed trailing private=true\n",
                b"  " + valid_diagnostic.encode("ascii"),
                b"\xff\n",
                b"x" * 4097,
                b"",
            ):
                projected = project(rejected)
                self.assertEqual(projected.returncode, 0, projected.stderr)
                self.assertEqual(projected.stdout.strip(), unavailable)
                self.assertNotIn("credentials", projected.stdout)
                self.assertNotIn("SENTINEL_PRIVATE_CAUSE", projected.stdout)
            diagnostic_file.unlink()
            missing = subprocess.run(
                [sys.executable, "-I", "-B", "-", str(diagnostic_file)],
                input=diagnostic_parser,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(missing.returncode, 0, missing.stderr)
            self.assertEqual(missing.stdout.strip(), unavailable)
        evidence = workflow.index("Validate exact successful security run")
        secrets = workflow.index("secrets.PROD_SSH_HOST")
        self.assertLess(evidence, secrets)
        self.assertIn("gh attestation verify", workflow)
        self.assertIn("--source-ref refs/heads/dev", workflow)
        self.assertIn("--source-digest \"$RECOVERY_WORKFLOW_SHA\"", workflow)
        self.assertIn("recovery_job_id", workflow)
        self.assertIn("RECOVERY_BUILD_JOB_ID", workflow)
        self.assertIn("attempt jobs API response", workflow)
        self.assertIn("bundle_stat_before", workflow)
        self.assertIn("bundle_stat_after", workflow)
        self.assertIn("bundle_digest_before", workflow)
        self.assertIn("bundle_digest_after", workflow)
        for certificate_field in (
            'certificate.get("issuer")',
            'certificate.get("sourceRepositoryURI")',
            'certificate.get("sourceRepositoryRef")',
            'certificate.get("sourceRepositoryDigest")',
            'certificate.get("buildConfigURI")',
            'certificate.get("buildSignerURI")',
            'certificate.get("runInvocationURI")',
        ):
            self.assertIn(certificate_field, workflow)
        self.assertNotIn('certificate.get("extensions")', workflow)
        self.assertNotIn('extensions.get("issuer")', workflow)
        self.assertNotIn('extensions.get("Issuer")', workflow)
        self.assertNotIn('extensions.get("SourceRepositoryURI")', workflow)
        self.assertNotIn('statement.get("predicateType")', workflow)
        signer_identity = (
            "StrayForest/old_sparky/"
            ".github/workflows/platform-production-recovery-bootstrap-build.yml"
        )
        signer_lines = [
            line.strip().removesuffix("\\").rstrip()
            for line in workflow.splitlines()
            if "--signer-workflow" in line
        ]
        self.assertEqual(signer_lines, [f"--signer-workflow {signer_identity}"])
        self.assertNotIn(
            "--signer-workflow .github/workflows/platform-production-recovery-bootstrap-build.yml",
            workflow,
        )
        self.assertNotIn(
            "--signer-workflow wrong-owner/wrong-repo/.github/workflows/platform-production-recovery-bootstrap-build.yml",
            workflow,
        )
        self.assertIn("actions: read", workflow)
        self.assertIn("attestations: read", workflow)
        self.assertIn("ABORT-RECOVERY-BOOTSTRAP-RETAINED-ONLY", workflow)
        legacy_abort = (REPO_ROOT / ".github/workflows/platform-production-release-abort.yml").read_text(encoding="utf-8")
        self.assertIn('0:0:555:2', legacy_abort)
        self.assertNotIn('0:0:755:2', legacy_abort)
        self.assertIn('0:0:444:1', legacy_abort)
        release_recover = (REPO_ROOT / ".github/workflows/platform-production-release-recover.yml").read_text(encoding="utf-8")
        self.assertIn('"platform_release_systemd_state.py:444"', release_recover)
        self.assertIn('"platform_release_transaction.py:444"', release_recover)
        self.assertIn(
            f'"platform_release_retention.py:{recovery.DATA_MODE:o}"',
            release_recover,
        )
        self.assertNotIn('"platform_release_retention.py:555"', release_recover)
        self.assertIn('"platform_recover_pending.sh:555"', release_recover)
        self.assertIn("validate-generation", release_recover)
        self.assertIn("platform_recover_pending.sh", release_recover)
        for prune_contract in (
            "prune_task_releases",
            "PRUNE-TASK-RELEASES",
            "expected_candidates_json",
            "protected_releases_json",
            "platform_release_retention.py",
        ):
            self.assertIn(prune_contract, release_recover)
        retention_wrapper = (
            TOOLS / "platform_recover_pending.sh"
        ).read_text(encoding="utf-8")
        self.assertIn('RECOVERY_CAPABILITY="prune_task_releases"', retention_wrapper)
        self.assertIn('! -e "$APP_DIR/shared/.release-quiesce.json"', retention_wrapper)
        self.assertIn('! -L "$APP_DIR/shared/.release-quiesce.json"', retention_wrapper)
        self.assertIn('! -e "$APP_DIR/shared/.release-systemd-state.json"', retention_wrapper)
        self.assertIn('! -L "$APP_DIR/shared/.release-systemd-state.json"', retention_wrapper)
        self.assertIn(
            '--app-dir "$APP_DIR" --keep 2 --min-age-days 0 --apply --json-receipt',
            retention_wrapper,
        )
        retention_arg_parser = retention_wrapper.split(
            'while [[ $# -gt 0 ]]; do', 1
        )[1].split('\ndone', 1)[0]
        self.assertNotRegex(retention_arg_parser, r"--(?:keep|min-age-days)(?:\s|\\)")
        self.assertIn("--json-receipt", retention_wrapper)
        self.assertIn('"candidate_count", "deleted_count", "reclaimed_bytes"', retention_wrapper)
        self.assertIn("security_run_id", release_recover)
        self.assertIn("security_run_attempt", release_recover)
        for provenance_field in (
            "recovery_workflow_sha",
            "publisher_run_id",
            "publisher_run_attempt",
            "publisher_workflow_sha",
            "publisher_job_id",
        ):
            self.assertIn(provenance_field, release_recover)
        self.assertIn("cleanup_remote_upload", release_recover)
        self.assertIn("trap cleanup_remote_upload EXIT", release_recover)
        self.assertIn("timeout --foreground 10s ssh", release_recover)
        self.assertIn('rm -f -- "$stage/bundle.zip" || true', release_recover)
        self.assertNotIn("$runtime/current/tools", release_recover)
        failed_deploy_binding = (
            '"$api/actions/workflows/platform-production-deploy.yml"',
            '"$api/actions/runs/$failed_deploy_run_id/attempts/$failed_deploy_run_attempt"',
            '"$api/actions/runs/$failed_deploy_run_id/attempts/$failed_deploy_run_attempt/jobs?per_page=100&page=1"',
            'deploy_workflow.get("name") != "Platform production deploy"',
            'deploy_workflow.get("path") != ".github/workflows/platform-production-deploy.yml"',
            'failed.get("workflow_id") != deploy_workflow_id',
            'failed.get("id") != failed_id',
            'failed.get("run_attempt") != failed_attempt',
            'failed.get("path") != deploy_workflow["path"]',
            'failed.get("head_branch") != "dev"',
            'failed_source = failed.get("head_sha")',
            'not isinstance(failed_source, str)',
            're.fullmatch(r"[0-9a-f]{40}", failed_source) is None',
            'failed.get("status") != "completed"',
            'failed.get("conclusion") != "failure"',
            'row.get("name") == "Deploy production"',
            'row.get("run_id") == failed_id',
            'row.get("run_attempt") == failed_attempt',
            'row.get("head_sha") == failed_source',
            'row.get("conclusion") == "failure"',
            'failed_deploy_values = (failed_id, failed_attempt, failed_source)',
            'stream.write(f"source_sha={source}\\n")',
            'stream.write(f"failed_deploy_source_sha={failed_source}\\n")',
            'stream.write(f"candidate_slug=gha-{failed_id}-{failed_attempt}-{failed_source[:12]}\\n")',
        )
        for predicate in failed_deploy_binding:
            with self.subTest(failed_deploy_predicate=predicate):
                self.assertIn(predicate, release_recover)
        self.assertIn('failed_deploy_run_id="$ORPHANED_DEPLOY_RUN_ID"', release_recover)
        self.assertIn('failed_deploy_run_attempt="$ORPHANED_DEPLOY_RUN_ATTEMPT"', release_recover)
        self.assertIn(
            '"$api/actions/runs/$failed_deploy_run_id/artifacts?per_page=100&page=1"',
            release_recover,
        )
        self.assertIn('failed_id = int(os.environ["ORPHANED_DEPLOY_RUN_ID"])', release_recover)
        self.assertIn('failed.get("conclusion") != "failure"', release_recover)
        self.assertNotIn('failed.get("name") != "Platform production deploy"', release_recover)
        self.assertNotIn('failed.get("head_sha") != source', release_recover)
        self.assertNotIn('failed_deploy_source_sha" == "$source_sha"', release_recover)
        self.assertNotIn("candidate_slug:", release_recover.split("jobs:", 1)[0])
        self.assertIn(
            "evidence_name=platform-recovery-bootstrap-evidence-{source_sha}-{os.environ['SECURITY_RUN_ID']}-{os.environ['SECURITY_RUN_ATTEMPT']}-{recovery_run['id']}-{recovery_run['run_attempt']}-{os.environ['PUBLISHER_RUN_ID']}-{os.environ['PUBLISHER_RUN_ATTEMPT']}.json",
            workflow,
        )
        self.assertNotIn(
            "evidence_name=platform-recovery-bootstrap-evidence-{sha}-{os.environ['SECURITY_RUN_ID']}-{os.environ['SECURITY_RUN_ATTEMPT']}-{run_id}-{attempt}\\n",
            workflow,
        )
        self.assertIn("platform_recovery_bootstrap.py\" install", workflow)
        self.assertIn("platform_abort_retained_only.sh", workflow)
        self.assertIn("platform_maintenance_failure_evidence.py", workflow)
        self.assertIn(
            'platform_release_lock.sh" --run /usr/bin/python3 -I -B "$generation/platform_maintenance_failure_evidence.py" capture_maintenance_failure',
            workflow,
        )
        self.assertIn(
            'platform_release_lock.sh" --run /usr/bin/python3 -I -B "$generation/platform_maintenance_failure_evidence.py" reset_maintenance_failed',
            workflow,
        )
        self.assertIn("platform-maintenance-receipt-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertNotIn("recipient_certificate_b64", workflow)
        self.assertNotIn("recipient_certificate_sha256", workflow)
        self.assertNotIn("openssl cms -encrypt", workflow)
        self.assertIn("ACKNOWLEDGE-MAINTENANCE-CURRENT-STATE", workflow)
        self.assertIn("historical_cause", workflow)
        self.assertIn("scp -F /dev/null", workflow)
        self.assertNotIn("plaintext_sha256", workflow)
        self.assertNotIn("plaintext_sha256=", workflow)
        self.assertNotIn("inputs.evidence_sha256", workflow)
        self.assertIn("Fetch and validate exact maintenance receipt", workflow)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            git_dir = root / ".git"
            private_dir = git_dir / "maintenance-evidence"
            git_dir.mkdir(mode=0o700)
            private_dir.mkdir(mode=0o700)
            local_key = private_dir / "runtime-key.pem"
            local_certificate = private_dir / "runtime-cert.pem"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-keyout", str(local_key), "-out", str(local_certificate), "-days", "2", "-subj", "/CN=runtime-context-contract-test", "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "keyUsage=critical,keyEncipherment"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            local_key.chmod(0o600)
            local_certificate.chmod(0o600)
            certificate_fingerprint = subprocess.check_output(
                ["openssl", "x509", "-in", str(local_certificate), "-noout", "-fingerprint", "-sha256"],
                text=True,
            ).strip().split("=", 1)[1].replace(":", "").lower()

            from tools import platform_release_capture_probe as capture_probe

            class PrivateStderr:
                buffer = io.BytesIO()

            private_stderr = PrivateStderr()
            components = (
                "runtime_reconcile", "systemd_units", "nginx_apply",
                "nginx_config_test", "systemd_state_restore",
            )
            all_runtime_components = (
                "systemd_state_validate", "runtime_artifact_proof", "runtime_reconcile",
                "systemd_units", "nginx_apply", "nginx_config_test", "nginx_reload",
                "systemd_restore_enabled", "systemd_state_restore", "systemd_restart",
                "systemd_active_api", "systemd_active_worker", "systemd_active_web",
                "readiness_internal", "readiness_public", "smoke_internal", "smoke_external",
            )
            with mock.patch.object(capture_probe.sys, "stderr", private_stderr):
                for component in components:
                    bounded_stream = io.BytesIO()
                    position, retained_size = capture_probe._append_private_tail(
                        bounded_stream, 0, 0, (component.encode("ascii") + b"x" * 60000),
                    )
                    capture_probe._emit_private_runtime_context(
                        bounded_stream,
                        route="recover_pending",
                        component=component,
                        returncode=17,
                        total_bytes=60000 + len(component),
                        position=position,
                        retained_bytes=retained_size,
                    )
            marker_line = private_stderr.buffer.getvalue()
            self.assertLessEqual(len(marker_line), 131072)
            recovery_workflow = (
                REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
            ).read_text(encoding="utf-8")
            validator_start = recovery_workflow.index(
                'raw = Path(os.environ["PRIVATE_REMOTE_ERROR"]).read_bytes()'
            )
            validator_start = recovery_workflow.rfind("          import base64\n", 0, validator_start)
            validator_end = recovery_workflow.index("\n          PY\n", validator_start)
            embedded_runtime_validator = textwrap.dedent(
                recovery_workflow[validator_start:validator_end]
            )
            with tempfile.TemporaryDirectory() as validator_directory:
                validator_root = Path(validator_directory)
                remote_error_path = validator_root / "remote-error"
                remote_error_path.write_bytes(marker_line)
                payload_path = validator_root / "payload.json"
                validator_env = os.environ.copy()
                validator_env.update({
                    "PRIVATE_REMOTE_ERROR": str(remote_error_path),
                    "PRIVATE_PAYLOAD": str(payload_path),
                    "PRIVATE_ACTION_RUN_ID": "78901",
                    "PRIVATE_ACTION_RUN_ATTEMPT": "1",
                    "PRIVATE_WORKFLOW_SHA": "f" * 40,
                    "PRIVATE_SOURCE_SHA": "f" * 40,
                    "PRIVATE_BUNDLE_SHA": "b" * 64,
                    "PRIVATE_SECURITY_RUN_ID": "12345",
                    "PRIVATE_SECURITY_RUN_ATTEMPT": "1",
                    "PRIVATE_RECOVERY_RUN_ID": "23456",
                    "PRIVATE_RECOVERY_RUN_ATTEMPT": "1",
                    "PRIVATE_PUBLISHER_RUN_ID": "34567",
                    "PRIVATE_PUBLISHER_RUN_ATTEMPT": "1",
                })
                validator_result = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_runtime_validator],
                    capture_output=True, text=True, env=validator_env,
                    check=False, timeout=5,
                )
                self.assertEqual(
                    validator_result.returncode, 0,
                    validator_result.stdout + validator_result.stderr,
                )
                encrypted_payload = json.loads(payload_path.read_text(encoding="ascii"))
                self.assertEqual(encrypted_payload["kind"], "release_runtime_failure_private_context")
                self.assertEqual(encrypted_payload["route"], "recover_pending")
                self.assertEqual(
                    base64.b64decode(encrypted_payload["remote_stderr_b64"], validate=True),
                    marker_line,
                )
            for component in all_runtime_components:
                with self.subTest(private_component=component):
                    retained_output = io.BytesIO()
                    marker_output = io.BytesIO()
                    private_stderr.buffer = marker_output
                    position, retained_size = capture_probe._append_private_tail(
                        retained_output, 0, 0, (component.encode("ascii") + b" private detail"),
                    )
                    with mock.patch.object(capture_probe.sys, "stderr", private_stderr):
                        capture_probe._emit_private_runtime_context(
                            retained_output,
                            route="recover_pending",
                            component=component,
                            returncode=2,
                            total_bytes=len(component) + len(b" private detail"),
                            position=position,
                            retained_bytes=retained_size,
                        )
                    maintenance_decrypt._validate_runtime_marker(
                        marker_output.getvalue(), "recover_pending",
                    )
            diagnostic_units = [
                "deadlock-api.service", "deadlock-worker.service", "deadlock-web.service",
                "deadlock-maintenance.service", "deadlock-maintenance.timer",
                "deadlock-logrotate.service", "deadlock-logrotate.timer",
                "deadlock-offsite-backup.service", "deadlock-offsite-backup.timer",
                "deadlock-cloudflare-ips.service", "deadlock-cloudflare-ips.timer",
                "deadlock-health-monitor.service", "deadlock-health-monitor.timer",
            ]
            diagnostic_rows = [
                {"unit": unit, "active": "inactive", "enabled": "disabled"}
                for unit in diagnostic_units
            ]
            health_names = (
                "service:deadlock-api", "service:deadlock-worker", "service:deadlock-web",
                "service:nginx", "api_ready", "disk", "memory", "backup", "certificate",
            )
            health_checks = [
                {"name": name, "ok": True, "detail": {}}
                for name in health_names
            ]
            service_properties = (
                "Id", "FragmentPath", "LoadState", "ActiveState", "SubState", "Result",
                "ExecMainCode", "ExecMainStatus", "MainPID", "ControlPID", "ControlGroup",
                "UnitFileState", "ExecMainStartTimestamp", "ExecMainExitTimestamp",
            )
            timer_properties = (
                "Id", "FragmentPath", "LoadState", "ActiveState", "SubState", "Result",
                "LastTriggerUSec", "NextElapseUSecRealtime", "UnitFileState",
            )
            health_evidence = {
                "schema": 1,
                "collection_completed": True,
                "started_at_utc": "2026-10-17T00:00:00+00:00",
                "finished_at_utc": "2026-10-17T00:00:01+00:00",
                "target_source_sha": "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d",
                "service": {
                    "status": "passed",
                    "returncodes": {field: 0 for field in service_properties},
                    "properties": {field: ("deadlock-health-monitor.service" if field == "Id" else "") for field in service_properties},
                    "failed_property": None,
                },
                "timer": {
                    "status": "passed",
                    "returncodes": {field: 0 for field in timer_properties},
                    "properties": {field: ("deadlock-health-monitor.timer" if field == "Id" else "") for field in timer_properties},
                    "failed_property": None,
                },
                "jobs": {"status": "passed", "returncode": 0, "count": 0, "rows": [], "truncated": False},
                "cgroup": {"status": "passed", "control_group": "/system.slice/deadlock-health-monitor.service", "count": 0, "pids": [], "truncated": False},
                "journal": {"status": "passed", "returncode": 0, "total_entries": 1, "entries": [{"timestamp": "1781654400000000", "priority": "6", "message": "health check completed"}], "truncated": False},
                "checker": {
                    "status": "reported", "returncode": 0,
                    "report": {"event": "platform_health_monitor", "timestamp": "2026-10-17T00:00:00+00:00", "ok": True, "failed": [], "checks": health_checks},
                },
                "failure_phase": "none", "failure_check": "none", "failure_class": "none",
            }
            systemd_diagnostic = {
                "schema": 1,
                "collection_completed": True,
                "validate_status": "passed",
                "verify_status": "passed",
                "current_facts_status": "matched",
                "mismatch_count": 0,
                "historical_cause_proven": False,
                "expected_units": diagnostic_rows,
                "observed_units": diagnostic_rows,
                "failure_phase": "none",
                "failure_check": "none",
                "failure_class": "none",
                "failure_reason": "none",
                "failure_unit": "none",
                "failure_query": "none",
                "failure_rc": "unavailable",
                "health_monitor": health_evidence,
            }
            diagnostic_output = json.dumps(
                systemd_diagnostic, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            diagnostic_retained = io.BytesIO()
            diagnostic_marker_stream = io.BytesIO()
            private_stderr.buffer = diagnostic_marker_stream
            diagnostic_position, diagnostic_retained_size = capture_probe._append_private_tail(
                diagnostic_retained, 0, 0, diagnostic_output,
            )
            with mock.patch.object(capture_probe.sys, "stderr", private_stderr):
                capture_probe._emit_private_runtime_context(
                    diagnostic_retained,
                    route="capture_probe",
                    component="systemd_state_probe",
                    returncode=0,
                    total_bytes=len(diagnostic_output),
                    position=diagnostic_position,
                    retained_bytes=diagnostic_retained_size,
                )
            diagnostic_marker = diagnostic_marker_stream.getvalue()
            maintenance_decrypt._validate_runtime_marker(diagnostic_marker, "capture_probe")
            bad_diagnostic = dict(systemd_diagnostic, historical_cause_proven=True)
            bad_output = json.dumps(bad_diagnostic, sort_keys=True, separators=(",", ":")).encode("utf-8")
            bad_stream = io.BytesIO()
            private_stderr.buffer = bad_stream
            bad_buffer = io.BytesIO()
            bad_position, bad_retained_size = capture_probe._append_private_tail(
                bad_buffer, 0, 0, bad_output,
            )
            with mock.patch.object(capture_probe.sys, "stderr", private_stderr):
                capture_probe._emit_private_runtime_context(
                    bad_buffer,
                    route="capture_probe",
                    component="systemd_state_probe",
                    returncode=0,
                    total_bytes=len(bad_output),
                    position=bad_position,
                    retained_bytes=bad_retained_size,
                )
            with self.assertRaises(maintenance_decrypt.DecryptError):
                maintenance_decrypt._validate_runtime_marker(bad_stream.getvalue(), "capture_probe")

            diagnostics_workflow = (
                REPO_ROOT / ".github/workflows/platform-production-diagnostics.yml"
            ).read_text(encoding="utf-8")
            diagnostic_validator_start = diagnostics_workflow.index(
                'raw = Path(os.environ["PRIVATE_REMOTE_ERROR"]).read_bytes()'
            )
            diagnostic_validator_start = diagnostics_workflow.rfind(
                "          import base64\n", 0, diagnostic_validator_start,
            )
            diagnostic_validator_end = diagnostics_workflow.index(
                "\n          PY\n", diagnostic_validator_start,
            )
            embedded_diagnostic_validator = textwrap.dedent(
                diagnostics_workflow[diagnostic_validator_start:diagnostic_validator_end]
            )
            with tempfile.TemporaryDirectory() as diagnostic_validator_directory:
                validator_root = Path(diagnostic_validator_directory)
                remote_error = validator_root / "remote-error"
                remote_error.write_bytes(diagnostic_marker)
                private_payload = validator_root / "private-payload.json"
                validated = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_diagnostic_validator, str(remote_error), "0"],
                    capture_output=True, text=True, check=False, timeout=5,
                    env={
                        **os.environ,
                        "PRIVATE_REMOTE_ERROR": str(remote_error),
                        "PRIVATE_PAYLOAD": str(private_payload),
                        "PRIVATE_ACTION_RUN_ID": "78901",
                        "PRIVATE_ACTION_RUN_ATTEMPT": "1",
                        "PRIVATE_WORKFLOW_SHA": "f" * 40,
                        "PRIVATE_SOURCE_SHA": "f" * 40,
                    },
                )
                self.assertEqual(validated.returncode, 0, validated.stdout + validated.stderr)
                diagnostic_private = json.loads(private_payload.read_text(encoding="ascii"))
                self.assertEqual(diagnostic_private["route"], "capture_probe")
                self.assertEqual(
                    base64.b64decode(diagnostic_private["remote_stderr_b64"], validate=True),
                    diagnostic_marker,
                )
                early_stderr = PrivateStderr()
                early_stderr.buffer = io.BytesIO()
                with (
                    mock.patch.dict(os.environ, {
                        "PLATFORM_RUNTIME_PRIVATE_CAPTURE": "1",
                        "PLATFORM_RUNTIME_PRIVATE_ROUTE": "capture_probe",
                    }),
                    mock.patch.object(capture_probe.sys, "stderr", early_stderr),
                ):
                    early_public = capture_probe._diagnostic_systemd_probe(
                        "0" * 64,
                        companion_present=False,
                        deadline=capture_probe.time.monotonic() + 30,
                    )
                self.assertEqual(early_public["diagnostic_systemd_state"], "unavailable")
                early_marker = early_stderr.buffer.getvalue()
                early_record = json.loads(early_marker.decode("ascii").split(" ", 1)[1])
                early_detail = base64.b64decode(early_record["output_b64"], validate=True)
                maintenance_decrypt._validate_systemd_diagnostic_payload(early_detail, 1)
                early_detail_record = json.loads(early_detail.decode("utf-8"))
                early_health = early_detail_record["health_monitor"]
                self.assertEqual(early_health["failure_phase"], "binding")
                self.assertEqual(early_health["failure_check"], "target_release")
                self.assertIsInstance(early_health["finished_at_utc"], str)
                early_remote_error = validator_root / "early-remote-error"
                early_remote_error.write_bytes(early_marker)
                early_private_payload = validator_root / "early-private-payload.json"
                early_validated = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_diagnostic_validator, str(early_remote_error), "1"],
                    capture_output=True, text=True, check=False, timeout=5,
                    env={
                        **os.environ,
                        "PRIVATE_REMOTE_ERROR": str(early_remote_error),
                        "PRIVATE_PAYLOAD": str(early_private_payload),
                        "PRIVATE_ACTION_RUN_ID": "78901",
                        "PRIVATE_ACTION_RUN_ATTEMPT": "1",
                        "PRIVATE_WORKFLOW_SHA": "f" * 40,
                        "PRIVATE_SOURCE_SHA": "f" * 40,
                    },
                )
                self.assertEqual(early_validated.returncode, 0, early_validated.stdout + early_validated.stderr)
                early_private = json.loads(early_private_payload.read_text(encoding="ascii"))
                self.assertEqual(
                    base64.b64decode(early_private["remote_stderr_b64"], validate=True),
                    early_marker,
                )
                success_marker = json.loads(
                    diagnostic_marker.decode("ascii").split(" ", 1)[1]
                )
                impossible_failure_marker = dict(success_marker, returncode=1)
                remote_error.write_bytes(
                    b"RUNTIME_PRIVATE_CONTEXT "
                    + json.dumps(impossible_failure_marker, sort_keys=True, separators=(",", ":")).encode("ascii")
                    + b"\n"
                )
                inconsistent_marker = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_diagnostic_validator, str(remote_error), "0"],
                    capture_output=True, text=True, check=False, timeout=5,
                    env={
                        **os.environ,
                        "PRIVATE_REMOTE_ERROR": str(remote_error),
                        "PRIVATE_PAYLOAD": str(private_payload),
                        "PRIVATE_ACTION_RUN_ID": "78901",
                        "PRIVATE_ACTION_RUN_ATTEMPT": "1",
                        "PRIVATE_WORKFLOW_SHA": "f" * 40,
                        "PRIVATE_SOURCE_SHA": "f" * 40,
                    },
                )
                self.assertEqual(inconsistent_marker.returncode, 2)
                public_validator_start = diagnostics_workflow.index(
                    'fallback = {"schema": 1, "kind": "release_capture_probe"',
                )
                public_validator_start = diagnostics_workflow.rfind(
                    "          import json, re, sys\n", 0, public_validator_start,
                )
                public_validator_end = diagnostics_workflow.index(
                    "\n          PY\n", public_validator_start,
                )
                embedded_public_validator = textwrap.dedent(
                    diagnostics_workflow[public_validator_start:public_validator_end]
                )
                public_report_path = validator_root / "public-report.jsonl"
                public_success_report = {
                    "schema": 1,
                    "kind": "release_capture_probe",
                    "status": "passed",
                    "diagnostic_systemd_state": "passed",
                    "diagnostic_systemd_state_returncode": 0,
                }
                public_report_path.write_text(
                    json.dumps(public_success_report, separators=(",", ":")) + "\n",
                    encoding="ascii",
                )
                public_success = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_public_validator, str(public_report_path), "0"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                self.assertEqual(public_success.returncode, 0, public_success.stdout + public_success.stderr)
                self.assertIn('"diagnostic_systemd_state":"passed"', public_success.stdout)
                public_mismatch_report = {
                    "schema": 1,
                    "kind": "release_capture_probe",
                    "status": "failed",
                    "failed_check": "diagnostic_mismatch",
                    "error_class": "predicate",
                    "diagnostic_systemd_state": "mismatch",
                    "diagnostic_systemd_state_returncode": 1,
                }
                public_report_path.write_text(
                    json.dumps(public_mismatch_report, separators=(",", ":")) + "\n",
                    encoding="ascii",
                )
                public_mismatch = subprocess.run(
                    [sys.executable, "-I", "-c", embedded_public_validator, str(public_report_path), "1"],
                    capture_output=True, text=True, check=False, timeout=5,
                )
                self.assertEqual(public_mismatch.returncode, 0, public_mismatch.stdout + public_mismatch.stderr)
                self.assertIn('"diagnostic_systemd_state":"mismatch"', public_mismatch.stdout)

            capture_provenance = {
                "route": "capture_probe",
                "workflow_run_id": "78901",
                "workflow_run_attempt": "1",
                "workflow_sha": "f" * 40,
                "source_sha": "f" * 40,
                "bundle_sha256": None,
                "security_run_id": None,
                "security_run_attempt": None,
                "recovery_run_id": None,
                "recovery_run_attempt": None,
                "publisher_run_id": None,
                "publisher_run_attempt": None,
            }
            capture_plaintext = {
                "schema": 1,
                "kind": "release_runtime_failure_private_context",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-diagnostics.yml",
                **capture_provenance,
                "remote_stderr_b64": base64.b64encode(diagnostic_marker).decode("ascii"),
                "remote_stderr_size": len(diagnostic_marker),
            }
            capture_plaintext_path = private_dir / "capture-probe-plaintext.json"
            capture_plaintext_path.write_text(
                json.dumps(capture_plaintext, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="ascii",
            )
            capture_plaintext_path.chmod(0o600)
            capture_ciphertext_path = private_dir / "capture-probe-evidence.cms"
            subprocess.run(
                [
                    "openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                    "-in", str(capture_plaintext_path), "-out", str(capture_ciphertext_path),
                    "-recip", str(local_certificate), "-keyopt", "rsa_padding_mode:oaep",
                    "-keyopt", "rsa_oaep_md:sha256",
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            capture_ciphertext = capture_ciphertext_path.read_bytes()
            capture_manifest = {
                "schema": 1,
                "kind": "encrypted_release_runtime_failure_context",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-diagnostics.yml",
                **capture_provenance,
                "recipient_certificate_sha256": certificate_fingerprint,
                "encryption": maintenance_decrypt.ENCRYPTION_PROFILE,
                "ciphertext_sha256": hashlib.sha256(capture_ciphertext).hexdigest(),
                "ciphertext_size": len(capture_ciphertext),
            }
            capture_archive = private_dir / "capture-probe-evidence.zip"
            with zipfile.ZipFile(capture_archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(
                    "manifest.json",
                    json.dumps(capture_manifest, sort_keys=True, separators=(",", ":")).encode("ascii"),
                )
                archive.writestr("evidence.cms", capture_ciphertext)
            capture_archive.chmod(0o600)
            capture_binding = {
                "schema": 1,
                "kind": "github_release_runtime_failure_binding",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-diagnostics.yml",
                "artifact_id": "99012",
                "artifact_name": "platform-release-runtime-failure-78901-1",
                "artifact_digest": f"sha256:{hashlib.sha256(capture_archive.read_bytes()).hexdigest()}",
                **capture_provenance,
            }
            capture_binding_path = private_dir / "capture-probe-binding.json"
            capture_binding_path.write_text(
                json.dumps(capture_binding, sort_keys=True, separators=(",", ":")),
                encoding="ascii",
            )
            capture_binding_path.chmod(0o600)
            capture_decrypted_path = private_dir / "capture-probe-decrypted.json"
            with mock.patch.object(
                maintenance_decrypt,
                "RECIPIENT_CERTIFICATE_SHA256",
                certificate_fingerprint,
            ):
                maintenance_decrypt.decrypt_runtime_failure_context(
                    artifact_archive=capture_archive,
                    binding_json=capture_binding_path,
                    private_key=local_key,
                    certificate=local_certificate,
                    destination=capture_decrypted_path,
                    git_dir=git_dir,
                )
            self.assertEqual(
                json.loads(capture_decrypted_path.read_text(encoding="ascii")),
                capture_plaintext,
            )
            runtime_provenance = {
                "route": "recover_pending",
                "workflow_run_id": "78901",
                "workflow_run_attempt": "1",
                "workflow_sha": "f" * 40,
                "source_sha": "f" * 40,
                "bundle_sha256": "b" * 64,
                "security_run_id": "12345",
                "security_run_attempt": "1",
                "recovery_run_id": "23456",
                "recovery_run_attempt": "1",
                "publisher_run_id": "34567",
                "publisher_run_attempt": "1",
            }
            runtime_remote_stderr = b"safe private transport detail\n" + marker_line
            runtime_plaintext = {
                "schema": 1,
                "kind": "release_runtime_failure_private_context",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-release-recover.yml",
                **runtime_provenance,
                "remote_stderr_b64": base64.b64encode(runtime_remote_stderr).decode("ascii"),
                "remote_stderr_size": len(runtime_remote_stderr),
            }
            runtime_plaintext_bytes = (
                json.dumps(runtime_plaintext, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("ascii")
            runtime_plain_path = private_dir / "runtime-plaintext.json"
            runtime_plain_path.write_bytes(runtime_plaintext_bytes)
            runtime_plain_path.chmod(0o600)
            runtime_cipher_path = private_dir / "runtime-evidence.cms"
            subprocess.run(
                [
                    "openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-outform", "DER",
                    "-in", str(runtime_plain_path), "-out", str(runtime_cipher_path),
                    "-recip", str(local_certificate), "-keyopt", "rsa_padding_mode:oaep",
                    "-keyopt", "rsa_oaep_md:sha256",
                ],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            runtime_cipher_path.chmod(0o600)
            runtime_ciphertext = runtime_cipher_path.read_bytes()
            runtime_manifest = {
                "schema": 1,
                "kind": "encrypted_release_runtime_failure_context",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-release-recover.yml",
                **runtime_provenance,
                "recipient_certificate_sha256": certificate_fingerprint,
                "encryption": maintenance_decrypt.ENCRYPTION_PROFILE,
                "ciphertext_sha256": hashlib.sha256(runtime_ciphertext).hexdigest(),
                "ciphertext_size": len(runtime_ciphertext),
            }
            runtime_manifest_path = private_dir / "runtime-manifest.json"
            runtime_manifest_path.write_text(
                json.dumps(runtime_manifest, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="ascii",
            )
            runtime_archive = private_dir / "runtime-capture.zip"
            with zipfile.ZipFile(runtime_archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", runtime_manifest_path.read_bytes())
                archive.writestr("evidence.cms", runtime_ciphertext)
            runtime_archive.chmod(0o600)
            runtime_archive_sha = hashlib.sha256(runtime_archive.read_bytes()).hexdigest()
            runtime_binding = {
                "schema": 1,
                "kind": "github_release_runtime_failure_binding",
                "repository": "StrayForest/old_sparky",
                "workflow_path": ".github/workflows/platform-production-release-recover.yml",
                "artifact_id": "89012",
                "artifact_name": "platform-release-runtime-failure-78901-1",
                "artifact_digest": f"sha256:{runtime_archive_sha}",
                **runtime_provenance,
            }
            runtime_binding_path = private_dir / "runtime-binding.json"
            runtime_binding_path.write_text(
                json.dumps(runtime_binding, sort_keys=True, separators=(",", ":")),
                encoding="ascii",
            )
            runtime_binding_path.chmod(0o600)
            runtime_decrypted = private_dir / "runtime-decrypted.json"
            with mock.patch.object(
                maintenance_decrypt,
                "RECIPIENT_CERTIFICATE_SHA256",
                certificate_fingerprint,
            ):
                runtime_digest, runtime_size = maintenance_decrypt.decrypt_runtime_failure_context(
                    artifact_archive=runtime_archive,
                    binding_json=runtime_binding_path,
                    private_key=local_key,
                    certificate=local_certificate,
                    destination=runtime_decrypted,
                    git_dir=git_dir,
                )
            self.assertEqual(runtime_decrypted.read_bytes(), runtime_plaintext_bytes)
            self.assertEqual(runtime_digest, hashlib.sha256(runtime_plaintext_bytes).hexdigest())
            self.assertEqual(runtime_size, len(runtime_plaintext_bytes))
            self.assertEqual(stat.S_IMODE(runtime_decrypted.stat().st_mode), 0o600)
            decrypted_runtime = json.loads(runtime_decrypted.read_text(encoding="ascii"))
            decoded_remote = base64.b64decode(decrypted_runtime["remote_stderr_b64"], validate=True)
            decoded_markers = [
                json.loads(line.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
                for line in decoded_remote.decode("utf-8").splitlines()
                if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
            ]
            self.assertEqual([marker["component"] for marker in decoded_markers], list(components))
            self.assertTrue(all(marker["total_bytes"] > 16384 and marker["truncated"] for marker in decoded_markers))
            self.assertTrue(all(len(base64.b64decode(marker["output_b64"])) == 16384 for marker in decoded_markers))
        self.assertIn("MAINTENANCE_EVIDENCE status=bound host_bound=true", workflow)
        self.assertIn("host_bound=true", workflow)
        self.assertIn("historical_cause=unknown", workflow)
        self.assertIn("retention-days: 14", workflow)
        self.assertIn('size_in_bytes"] <= 64 * 1024', workflow)
        self.assertIn('os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW', workflow)
        self.assertIn("--capability \"$action\"", workflow)
        self.assertIn("reset_maintenance_failed", workflow)
        self.assertIn("capture_maintenance_failure", workflow)
        self.assertIn("gh attestation verify", workflow)
        maintenance_helper = (
            TOOLS / "platform_maintenance_failure_evidence.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn('status=captured sha256=', maintenance_helper)
        self.assertIn('"UnitFileState"', maintenance_helper)
        self.assertIn('timer_unchanged_stopped = not timer_was_active', maintenance_helper)
        self.assertIn('unit["MainPID"] != "0"', maintenance_helper)
        self.assertNotIn('ExecMainStatus") != "3"', maintenance_helper)
        self.assertIn('[SYSTEMCTL, "reset-failed", UNIT]', maintenance_helper)
        self.assertNotIn('[SYSTEMCTL, "start", UNIT]', maintenance_helper)
        self.assertNotIn('[SYSTEMCTL, "restart", UNIT]', maintenance_helper)
        self.assertIn("_validate_evidence(", maintenance_helper)
        self.assertIn("host_id_sha256", maintenance_helper)
        self.assertIn("platform_release_lock.sh\" --run", workflow)
        upload_step = workflow.split("- name: Upload closed maintenance receipt", 1)[1].split("\n      - name:", 1)[0]
        self.assertIn("actions/upload-artifact@", upload_step)
        self.assertIn("path: ${{ runner.temp }}/platform-maintenance-capture-artifact/*", upload_step)
        self.assertNotIn("path: ${{ runner.temp }}/platform-maintenance-evidence.json", workflow)
        self.assertNotIn("$remote_stage/evidence.upload", workflow)
        self.assertNotIn("REPOSITORY_PRIVATE", workflow)
        self.assertNotIn("git checkout", workflow)
        self.assertNotIn("platform_release_deploy", workflow)
        self.assertNotIn("downgrade", workflow)
        self.assertIn("for ssh_attempt in 1 2; do", workflow)
        self.assertIn('known_hosts.scan.1', workflow)
        self.assertIn('known_hosts.scan.2', workflow)
        self.assertIn('NF == 3 && $1 == host && $2 == "ssh-ed25519"', workflow)
        self.assertIn("ssh-keygen -lf \"$ssh_scan_attempt\" -E sha256", workflow)
        self.assertIn("mktemp -d --tmpdir=/tmp oldsparky-recovery-bootstrap.XXXXXX", workflow)
        self.assertIn("trap cleanup_remote_stage EXIT", workflow)
        self.assertIn("trap cleanup_stage EXIT", workflow)
        self.assertIn("os.lstat", workflow)
        self.assertIn("stat.S_ISREG", workflow)
        self.assertIn("stat.S_ISLNK", workflow)
        self.assertIn("metadata.st_uid != 0", workflow)
        self.assertIn("metadata.st_nlink != 1", workflow)
        self.assertGreaterEqual(workflow.count("metadata.st_nlink < 2"), 4)
        self.assertIn("os.O_EXCL", workflow)
        self.assertIn("os.O_NOFOLLOW", workflow)
        self.assertIn("source.infolist()", workflow)
        self.assertIn("info.create_system != 3", workflow)
        self.assertIn("len(set(names)) != len(names)", workflow)
        self.assertIn("MAX_COMPRESSION_RATIO", workflow)
        self.assertIn("MAX_TOTAL_MEMBER_BYTES", workflow)
        self.assertIn("evidence_name", workflow)
        self.assertIn("bundle_name", workflow)
        self.assertIn("primary_status=%s cleanup_status=%s", workflow)
        self.assertNotIn(
            'stage="/tmp/oldsparky-recovery-bootstrap-stage-${expected_sha}"',
            workflow,
        )
        self.assertNotIn("destination.write_bytes", workflow)
        expected = frozenset(
            f"{recovery.MEMBER_ROOT}/{name}"
            for name in ("manifest.json", *recovery.RECOVERY_FILES)
        )
        self.assertEqual(expected, self._workflow_bundle_set(workflow))
        for retirement_only in (
            "platform-recovery-bootstrap/platform_nginx_public_gate.py",
            "platform-recovery-bootstrap/platform_release_systemd_sidecar_disposition.py",
            "platform-recovery-bootstrap/platform_candidate_acceptance_receipt.py",
        ):
            self.assertIn(retirement_only, expected)
        self.assertIn("ACTION: ${{ inputs.action }}", workflow)
        self.assertIn("default: abort_retained_only", workflow)
        self.assertNotIn('RECOVERY_ACTION="retire_committed_systemd_sidecar"', workflow)
        loop = next(
            line.strip()
            for line in workflow.splitlines()
            if line.strip().startswith("for name in manifest.json ")
        )
        loop_names = frozenset(
            loop.removeprefix("for name in ").split("; do", 1)[0].split()
        )
        self.assertEqual(
            loop_names,
            frozenset(Path(name).name for name in expected),
        )
        self.assertNotIn("platform_build_live_qa_runtime.py", workflow)

        transaction_source = (
            TOOLS / "platform_release_transaction.py"
        ).read_text(encoding="utf-8")
        bootstrap_source = (
            TOOLS / "platform_recovery_bootstrap.py"
        ).read_text(encoding="utf-8")
        self.assertIn("--retain-receipt", transaction_source)
        retained_cleanup = bootstrap_source.index('"--retain-receipt"')
        systemd_clear = bootstrap_source.index('"clear", "--state"')
        final_cleanup = bootstrap_source.rindex('"complete-recovery"')
        self.assertLess(retained_cleanup, systemd_clear)
        self.assertLess(systemd_clear, final_cleanup)

        if os.geteuid() == 0:
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                app = root / "app"
                releases = app / "releases"
                shared = app / "shared"
                current = releases / "current-release"
                previous = releases / "previous-release"
                candidate = releases / "candidate-release"
                releases.mkdir(parents=True)
                shared.mkdir()
                current.mkdir()
                previous.mkdir()
                candidate.mkdir()
                (app / "current").symlink_to(current)
                (app / "previous").symlink_to(previous)
                shared_venv = shared / "venv"
                shared_venv.mkdir()

                def identity(path: Path) -> dict[str, int]:
                    metadata = path.lstat()
                    return {"dev": metadata.st_dev, "ino": metadata.st_ino}

                receipt = {
                    "version": 2,
                    "operation": "install",
                    "phase": "recovery-restored",
                    "app_dir": str(app),
                    "current_before": str(current),
                    "previous_before": str(previous),
                    "candidate_release": str(candidate),
                    "shared_venv": str(shared_venv),
                    "peer": str(shared / ".venv-install-candidate-release.none"),
                    "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                    "transition": "none",
                    "shared_before": identity(shared_venv),
                    "peer_before": None,
                    "current_before_identity": identity(current),
                    "previous_before_identity": identity(previous),
                    "candidate_identity": identity(candidate),
                    "remove_env_on_recovery": False,
                    "service_state_before": {
                        "deadlock-api": "active",
                        "deadlock-worker": "inactive",
                        "deadlock-web": "active",
                    },
                    "quiesced_services": [
                        "deadlock-api",
                        "deadlock-worker",
                        "deadlock-web",
                    ],
                    "timer_active_before": False,
                }
                self.assertEqual(
                    recovery._validate_receipt_identity(receipt, app), current
                )

                candidate.rmdir()
                candidate.symlink_to(current)
                with self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery._validate_receipt_identity(receipt, app)
                candidate.unlink()
                candidate.write_text("wrong object", encoding="ascii")
                with self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery._validate_receipt_identity(receipt, app)
                candidate.unlink()
                receipt["phase"] = "prepared"
                with self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery._validate_receipt_identity(receipt, app)

            # Exercise both durable cleanup boundaries with a one-shot fault
            # after the side effect. Each retry must skip already-cleared
            # state and remove only the final operation receipt.
            for failure_point in ("retain", "clear"):
                with self.subTest(failure_point=failure_point), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    app = root / "app"
                    releases = app / "releases"
                    shared = app / "shared"
                    candidate = releases / "candidate-release"
                    peer = shared / ".venv-install-candidate-release.none"
                    releases.mkdir(parents=True)
                    shared.mkdir()
                    candidate.mkdir()
                    peer.mkdir()
                    state = shared / ".release-operation.json"
                    systemd_state = shared / ".release-systemd-state.json"
                    state.write_text("{}", encoding="ascii")
                    systemd_state.write_text("{}", encoding="ascii")
                    receipt = {
                        "operation_id": "a" * 32,
                        "previous_before": None,
                        "candidate_release": str(candidate),
                        "peer": str(peer),
                    }
                    calls: list[list[str]] = []
                    failed = False

                    def fake_run(command: list[str], **_kwargs: object) -> None:
                        nonlocal failed
                        calls.append(command)
                        if "complete-recovery" in command:
                            if "--retain-receipt" in command:
                                if candidate.exists():
                                    candidate.rmdir()
                                if peer.exists():
                                    peer.rmdir()
                                if failure_point == "retain" and not failed:
                                    failed = True
                                    raise subprocess.CalledProcessError(1, command)
                            else:
                                state.unlink()
                        elif "clear" in command:
                            systemd_state.unlink()
                            if failure_point == "clear" and not failed:
                                failed = True
                                raise subprocess.CalledProcessError(1, command)

                    def fake_popen(command: list[str], **_kwargs: object) -> object:
                        class Child:
                            pid = 1234

                            def wait(self, **_wait_kwargs: object) -> int:
                                fake_run(command)
                                return 0

                        return Child()

                    with (
                        mock.patch.object(recovery.os, "geteuid", return_value=0),
                        mock.patch.object(recovery, "_validate_generation_tree"),
                        mock.patch.object(recovery, "_receipt_json", return_value=receipt),
                        mock.patch.object(recovery, "_validate_receipt_identity", return_value=app / "releases" / "current-release"),
                        mock.patch.object(recovery, "_safe_receipt"),
                        mock.patch.object(recovery, "_release_pointer", return_value=app / "releases" / "current-release"),
                        mock.patch.object(recovery.subprocess, "Popen", side_effect=fake_popen),
                    ):
                        with self.assertRaises(subprocess.CalledProcessError):
                            recovery.abort_retained_only(
                                app_dir=app,
                                generation=root / ("a" * 64),
                            )
                        self.assertTrue(state.exists())
                        if failure_point == "retain":
                            self.assertTrue(systemd_state.exists())
                        else:
                            self.assertFalse(systemd_state.exists())
                        recovery.abort_retained_only(
                            app_dir=app,
                            generation=root / ("a" * 64),
                        )
                    self.assertFalse(state.exists())
                    self.assertFalse(systemd_state.exists())
                    self.assertGreaterEqual(len(calls), 4)

    def test_quarantined_candidate_prune_is_signed_f_bound_and_u_authorized(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        bootstrap = (TOOLS / "platform_recovery_bootstrap.py").read_text(encoding="utf-8")
        wrapper = (TOOLS / "platform_recover_pending.sh").read_text(encoding="utf-8")
        transaction = (TOOLS / "platform_release_transaction.py").read_text(encoding="utf-8")

        self.assertIn(
            'PRUNE_QUARANTINED_CANDIDATE_CAPABILITY = "prune_quarantined_candidate"',
            bootstrap,
        )
        self.assertIn("PRUNE_QUARANTINED_CANDIDATE_CAPABILITY,", bootstrap)
        self.assertIn("- prune_quarantined_candidate", workflow)
        self.assertIn(
            "prune_quarantined_candidate:PRUNE-QUARANTINED-CANDIDATE)",
            workflow,
        )
        inputs = workflow.split("    inputs:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertNotIn("failed_deploy_source_sha:", inputs)
        self.assertNotIn("candidate_slug:", inputs)

        action_case = workflow.split(
            "prune_quarantined_candidate:PRUNE-QUARANTINED-CANDIDATE)", 1
        )[1].split("prune_task_releases:PRUNE-TASK-RELEASES)", 1)[0]
        self.assertIn("$FAILED_DEPLOY_RUN_ID", action_case)
        self.assertIn("$FAILED_DEPLOY_RUN_ATTEMPT", action_case)
        self.assertIn("$EXPECTED_CANDIDATES_JSON$PROTECTED_RELEASES_JSON", action_case)
        self.assertIn('"$SOURCE_BOUND_LIVEQA_REUSE" == false', action_case)
        self.assertNotIn('--bundle-sha "$generation_name"', action_case)
        self.assertIn(
            '--generation "$trusted_generation" --bundle-sha "$generation_name"',
            workflow,
        )

        self.assertIn(
            'if [[ "$RECOVERY_ACTION" == "quarantine_populated_quiesce" || "$RECOVERY_ACTION" == "prune_quarantined_candidate" || "$RECOVERY_ACTION" == "retire_committed_systemd_sidecar" ]]; then',
            workflow,
        )
        self.assertIn(
            'if [[ "$RECOVERY_ACTION" == "quarantine_populated_quiesce" || "$RECOVERY_ACTION" == "prune_quarantined_candidate" || "$RECOVERY_ACTION" == "retire_committed_systemd_sidecar" ]]; then',
            workflow,
        )
        self.assertIn(
            'if recovery_action in {"quarantine_populated_quiesce", "prune_quarantined_candidate", "retire_committed_systemd_sidecar"}:',
            workflow,
        )
        self.assertIn('failed_deploy_values = (failed_id, failed_attempt, failed_source)', workflow)
        self.assertIn('stream.write(f"failed_deploy_source_sha={failed_source}\\n")', workflow)

        for binding in (
            '--action prune-quarantined-candidate',
            '--failed-deploy-run-id "$failed_deploy_run_id"',
            '--failed-deploy-run-attempt "$failed_deploy_run_attempt"',
            '--failed-deploy-source-sha "$failed_deploy_source_sha"',
            '--cleanup-run-id "$recovery_action_run_id"',
            '--cleanup-run-attempt "$recovery_action_run_attempt"',
            '--cleanup-source-sha "$source_sha"',
            'RECOVERY_QUARANTINE_PRUNE schema=1 status=passed phase=deleted candidate_count=1',
        ):
            self.assertIn(binding, workflow)
        for stage in ("provider_preflight", "provider_postflight"):
            self.assertIn(stage, workflow)
        self.assertIn('recovery_stage=quiesce_recovery', workflow)

        self.assertIn('RECOVERY_CAPABILITY="prune_quarantined_candidate"', wrapper)
        self.assertIn('GENERATION_SHA="$(basename "$TOOLS_DIR")"', wrapper)
        for binding in (
            'CLEANUP_RUN_ID="$2"',
            'CLEANUP_RUN_ATTEMPT="$2"',
            'CLEANUP_SOURCE_SHA="$2"',
            'prune-quarantined-candidate)',
            '--cleanup-run-id "$CLEANUP_RUN_ID"',
            '--cleanup-run-attempt "$CLEANUP_RUN_ATTEMPT"',
            '--cleanup-source-sha "$CLEANUP_SOURCE_SHA"',
            '--bundle-sha "$GENERATION_SHA"',
        ):
            self.assertIn(binding, wrapper)
        for binding in (
            'def prune_quarantined_candidate(',
            '"original_receipt_sha256": original_receipt_sha',
            '"cleanup_run_id": cleanup_run_id',
            '"cleanup_source_sha": cleanup_source_sha',
            '"cleanup_bundle_sha": bundle_sha',
            'receipt["phase"] != "receipt_consumed"',
        ):
            self.assertIn(binding, transaction)

    def test_recovery_attestation_resolves_workflow_sha_in_shell_scope(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        recovery_step = workflow.split(
            "- name: Validate exact security and recovery provenance before SSH", 1
        )[1].split("- name: Validate production SSH inputs", 1)[0]
        run_lines = recovery_step.split("run: |", 1)[1].splitlines()
        assignment = next(
            line.strip()
            for line in run_lines
            if line.strip().startswith("recovery_workflow_sha=")
        )
        digest_guard = next(
            line.strip()
            for line in run_lines
            if line.strip().startswith('[[ "$recovery_workflow_sha" =~')
        )
        attestation = 'gh attestation verify "$bundle_path"'
        self.assertLess(recovery_step.index(assignment), recovery_step.index(attestation))
        self.assertLess(recovery_step.index(digest_guard), recovery_step.index(attestation))
        self.assertIn('--source-digest "$recovery_workflow_sha"', recovery_step)

        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "GITHUB_OUTPUT"
            for candidate, expected_status in (("a" * 40, 0), ("not-a-sha", 1)):
                output.write_text(f"recovery_workflow_sha={candidate}\n", encoding="ascii")
                command = "\n".join(
                    (
                        "set -euo pipefail",
                        f"GITHUB_OUTPUT={shlex.quote(str(output))}",
                        assignment,
                        digest_guard,
                        'printf \'%s\\n\' "$recovery_workflow_sha"',
                    )
                )
                result = subprocess.run(
                    ["bash", "-c", command],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=3,
                )
                self.assertEqual(result.returncode, expected_status)
                if expected_status == 0:
                    self.assertEqual(result.stdout.strip(), candidate)

    def test_recovery_failure_receiver_accepts_only_one_closed_systemd_check(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        block = "if (( remote_status != 0 )); then" + workflow.split(
            "if (( remote_status != 0 )); then", 1
        )[1].split("\n          fi\n          public_line=", 1)[0] + "\n          fi"
        receiver = textwrap.dedent(block)
        runtime = (
            "RELEASE_RUNTIME schema=1 status=failed class=systemd_state "
            "release_slug=release-a source_sha=" + "a" * 40 + "\n"
        )
        stage = "RECOVERY_STAGE schema=1 status=failed stage=quiesce_recovery\n"
        cases = (
            ("valid", stage + runtime + "RECOVERY_CHECK schema=1 status=failed check=capture_transaction\n", "check=capture_transaction"),
            ("duplicate", stage + runtime + "RECOVERY_CHECK schema=1 status=failed check=capture_transaction\nRECOVERY_CHECK schema=1 status=failed check=unit_state\n", None),
            ("unknown", stage + runtime + "RECOVERY_CHECK schema=1 status=failed check=arbitrary\n", None),
            ("malformed", stage + runtime + "RECOVERY_CHECK schema=1 status=failed check=unit_state extra=raw\n", None),
            ("unpaired", stage + "RECOVERY_CHECK schema=1 status=failed check=unit_state\n", None),
        )
        with tempfile.TemporaryDirectory() as temporary:
            error = Path(temporary) / "remote-error.log"
            for label, contents, expected in cases:
                with self.subTest(case=label):
                    error.write_text(contents + "private-detail-do-not-print\n", encoding="ascii")
                    command = "\n".join(
                        (
                            "set -euo pipefail",
                            "remote_status=1",
                            "RECOVERY_ACTION=quarantine_populated_quiesce",
                            "runtime_private_capture=0",
                            f"remote_error={shlex.quote(str(error))}",
                            receiver,
                        )
                    )
                    result = subprocess.run(
                        ["bash", "-c", command], capture_output=True, text=True, check=False, timeout=3
                    )
                    self.assertEqual(result.returncode, 1)
                    failure = next(line for line in result.stdout.splitlines() if line.startswith("RECOVERY_FAILURE "))
                    if expected is None:
                        self.assertNotIn(" check=", failure)
                    else:
                        self.assertIn(expected, failure)
                    self.assertNotIn("private-detail", result.stdout)
                    self.assertNotIn("private-detail", result.stderr)
                    self.assertIn("class=remote_or_transport", result.stdout)

    def _assert_runtime_child_private_capture_is_opt_in_bounded_and_runner_only(self) -> None:
        diagnostics_workflow = (
            REPO_ROOT / ".github/workflows/platform-production-diagnostics.yml"
        ).read_text(encoding="utf-8")
        recipient_step = diagnostics_workflow.split(
            "- name: Validate pinned runtime failure recipient before production access", 1
        )[1].split("\n      - name: Configure SSH", 1)[0]
        cms_probe = "openssl cms -encrypt -binary -aes-256-gcm -outform DER"
        self.assertIn(cms_probe, recipient_step)
        self.assertLess(recipient_step.index(cms_probe), recipient_step.index("capture_enabled=1"))

        runtime_restore = (
            REPO_ROOT / "platform/tools/platform_release_restore_runtime.sh"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'PLATFORM_SYSTEMD_SOURCE_DIR="$RELEASE/deploy/systemd"',
            runtime_restore,
        )
        self.assertIn(
            'PLATFORM_DEPLOY_SOURCE_DIR="$RELEASE/deploy"',
            runtime_restore,
        )
        self.assertIn(
            'run_private_command systemd_units "$UNITS_TOOL"',
            runtime_restore,
        )
        self.assertIn(
            '--source "$RELEASE/deploy/nginx/deadlock-platform.conf"',
            runtime_restore,
        )
        self.assertIn('"$NGINX_TOOL" \\', runtime_restore)
        self.assertIn('RUNTIME_PRIVATE_CAPTURE="${PLATFORM_RUNTIME_PRIVATE_CAPTURE:-0}"', runtime_restore)
        self.assertIn('prepare_runtime_private >/dev/null 2>/dev/null', runtime_restore)
        self.assertIn("if run_systemctl is-active --quiet deadlock-api >/dev/null 2>/dev/null; then", runtime_restore)
        self.assertIn("if run_systemctl is-active --quiet deadlock-web >/dev/null 2>/dev/null; then", runtime_restore)
        self.assertNotIn(
            "if run_private_command systemd_active_api run_systemctl is-active --quiet deadlock-api; then",
            runtime_restore,
        )
        predicate_start = runtime_restore.index(
            "  if run_systemctl is-active --quiet deadlock-api >/dev/null 2>/dev/null; then",
        )
        predicate_end = runtime_restore.index(
            '\nfi\n\nif [[ "$RUN_SMOKE"', predicate_start,
        )
        predicate_shell = (
            "set -euo pipefail\n"
            "run_systemctl() { printf 'systemctl:%s\\n' \"$*\"; return 3; }\n"
            "run_private_command() { printf 'unexpected-private-marker:%s\\n' \"$1\"; return 3; }\n"
            "if true; then\n"
            + runtime_restore[predicate_start:predicate_end]
            + "\nfi\n"
        )
        predicate_result = subprocess.run(
            ["bash", "-c", predicate_shell], capture_output=True, text=True,
            check=False, timeout=3,
        )
        self.assertEqual(predicate_result.returncode, 0, predicate_result.stderr)
        self.assertEqual(predicate_result.stdout, "")
        self.assertEqual(predicate_result.stderr, "")
        self.assertNotIn("unexpected-private-marker", predicate_result.stdout)

        private_runner = "run_private_command() {" + runtime_restore.split(
            "run_private_command() {", 1
        )[1].split("\n}\n", 1)[0] + "\n}\n"
        reuse_start = runtime_restore.index("  reuse_active_liveqa=0\n")
        reuse_end = runtime_restore.index(
            "\nfi\n\n# Keep all direct systemctl", reuse_start
        )
        reuse_flow = "if true; then\n" + runtime_restore[reuse_start:reuse_end] + "\nfi"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root / "shared"
            (shared / "bin").mkdir(parents=True)
            fake_python = shared / "bin" / "python"
            fake_python.write_text(
                "#!/usr/bin/env bash\n"
                'printf "%s\\n" "$*" >>"$EVENTS"\n'
                'case "$*" in\n'
                '  *platform_release_active_artifact_proof.py*) exit "$PROOF_STATUS" ;;\n'
                '  *reconcile*) exit "$RECONCILE_STATUS" ;;\n'
                '  *) exit 91 ;;\n'
                'esac\n',
                encoding="ascii",
            )
            fake_python.chmod(0o700)
            base = [
                "set -euo pipefail",
                'RUNTIME_PRIVATE_CAPTURE="0"',
                'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                f"SHARED_VENV={shlex.quote(str(shared))}",
                f"APP_DIR={shlex.quote('/opt/oldsparky/platform')}",
                f"TOOLS_DIR={shlex.quote(str(root / 'tools'))}",
                f"SOURCE_BOUND_LIVEQA_TAR={shlex.quote(str(root / 'artifact.tar'))}",
                f"SOURCE_BOUND_LIVEQA_CHECKSUM={shlex.quote(str(root / 'artifact.tar.sha256'))}",
                f"SOURCE_BOUND_LIVEQA_RECEIPT={shlex.quote(str(root / 'receipt.json'))}",
                f"LIVE_QA_RUNTIME_INSTALLER={shlex.quote(str(root / 'installer.py'))}",
                'ROLLBACK_RECONCILE_TRANSACTION=""',
                'public_status() { printf "%s\\n" "$*" >&2; }',
                private_runner,
            ]
            for enabled, proof_status, expected_calls, expected_status in (
                ("0", "0", 1, 0),  # default route remains the old reconcile path
                ("1", "0", 1, 0),  # proof pass skips reconcile entirely
                ("1", "9", 1, 1),  # proof refusal fails closed before reconcile
            ):
                with self.subTest(reuse=enabled, proof=proof_status):
                    events = root / "reuse-events"
                    events.unlink(missing_ok=True)
                    command = "\n".join((
                        *base,
                        f"export EVENTS={shlex.quote(str(events))}",
                        f"export PROOF_STATUS={proof_status}",
                        'export RECONCILE_STATUS="0"',
                        f"SOURCE_BOUND_LIVEQA_REUSE={enabled}",
                        reuse_flow,
                    ))
                    result = subprocess.run(
                        ["bash", "-c", command], capture_output=True, text=True,
                        check=False, timeout=8,
                    )
                    self.assertEqual(result.returncode, expected_status, result.stdout + result.stderr)
                    calls = events.read_text(encoding="ascii").splitlines()
                    self.assertEqual(len(calls), expected_calls)
                    if enabled == "0":
                        self.assertIn("reconcile", calls[0])
                        self.assertNotIn("platform_release_active_artifact_proof.py", calls[0])
                    elif proof_status == "0":
                        self.assertIn("platform_release_active_artifact_proof.py", calls[0])
                        self.assertNotIn("reconcile", calls[0])
                    else:
                        self.assertIn("platform_release_active_artifact_proof.py", calls[0])
                        self.assertNotIn("reconcile", "\n".join(calls))

        function = runtime_restore.split("run_private_command() {", 1)[1].split("\n}\n", 1)[0]
        script = "run_private_command() {" + function + "\n}\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child = root / "fake-child"
            child.write_text(
                "#!/usr/bin/env bash\nprintf 'private child detail\\n' >&2\nexit 23\n",
                encoding="ascii",
            )
            child.chmod(0o700)
            command = "\n".join((
                "set -euo pipefail",
                'RUNTIME_PRIVATE_CAPTURE="1"',
                'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                'RUNTIME_PRIVATE_MARKER_COUNT=0',
                script,
                f"if run_private_command nginx_apply {shlex.quote(str(child))} --apply --reload --json; then status=0; else status=$?; fi",
                'printf ' + shlex.quote("status=%s\\n") + ' "$status"',
            ))
            result = subprocess.run(
                ["bash", "-c", command], capture_output=True, text=True,
                check=False, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(result.stdout, "status=23\n")
            marker = next(line for line in result.stderr.splitlines() if line.startswith("RUNTIME_PRIVATE_CONTEXT "))
            private = json.loads(marker.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
            self.assertEqual(
                private,
                {
                    "schema": 1,
                    "route": "recover_pending",
                    "component": "nginx_apply",
                    "guard_id": None,
                    "returncode": 23,
                    "stream": "combined",
                    "output_b64": base64.b64encode(b"private child detail\n").decode("ascii"),
                    "total_bytes": len(b"private child detail\n"),
                    "truncated": False,
                    "retained": "tail",
                },
            )
            self.assertNotIn("private child detail", result.stdout)
            self.assertNotIn("private child detail", result.stderr)

            quiet = command.replace('RUNTIME_PRIVATE_CAPTURE="1"', 'RUNTIME_PRIVATE_CAPTURE="0"')
            quiet_result = subprocess.run(
                ["bash", "-c", quiet], capture_output=True, text=True,
                check=False, timeout=5,
            )
            self.assertEqual(quiet_result.returncode, 0, quiet_result.stdout + quiet_result.stderr)
            self.assertEqual(quiet_result.stdout, "status=23\n")
            self.assertEqual(quiet_result.stderr, "")

            restore_function = runtime_restore.split(
                "restore_systemd_state() {", 1
            )[1].split("\n}\n", 1)[0]
            restore_script = "restore_systemd_state() {" + restore_function + "\n}\n"
            restore_venv = root / "restore-venv"
            restore_python = restore_venv / "bin" / "python"
            restore_python.parent.mkdir(parents=True, exist_ok=True)
            restore_python.write_text(
                "#!/usr/bin/env bash\n"
                'printf "state-restore-private-error\\n" >&2\n'
                "exit 2\n",
                encoding="ascii",
            )
            restore_python.chmod(0o700)
            later_restore_step = root / "later-restore-step"
            restore_command = "\n".join((
                "set -euo pipefail",
                'RUNTIME_PRIVATE_CAPTURE="1"',
                'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                'RUNTIME_PRIVATE_MARKER_COUNT=0',
                f"SHARED_VENV={shlex.quote(str(restore_venv))}",
                f"SYSTEMD_STATE_TOOL={shlex.quote(str(root / 'systemd-state.py'))}",
                f"SYSTEMD_STATE={shlex.quote(str(root / 'state.json'))}",
                f"TRANSACTION_STATE={shlex.quote(str(root / 'transaction.json'))}",
                f"APP_DIR={shlex.quote(str(root / 'app'))}",
                f"RELEASE={shlex.quote(str(root / 'release'))}",
                'SYSTEMCTL_BIN="/usr/bin/systemctl"',
                script,
                restore_script,
                "restore_systemd_state",
                f"touch {shlex.quote(str(later_restore_step))}",
            ))
            restore_result = subprocess.run(
                ["bash", "-c", restore_command], capture_output=True, text=True,
                check=False, timeout=5,
            )
            self.assertEqual(restore_result.returncode, 2, restore_result.stdout + restore_result.stderr)
            self.assertFalse(later_restore_step.exists())
            self.assertNotIn("state-restore-private-error", restore_result.stdout)
            self.assertNotIn("state-restore-private-error", restore_result.stderr)
            restore_marker = next(
                line for line in restore_result.stderr.splitlines()
                if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
            )
            self.assertEqual(
                json.loads(restore_marker.removeprefix("RUNTIME_PRIVATE_CONTEXT ")),
                {
                    "schema": 1,
                    "route": "recover_pending",
                    "component": "systemd_state_restore",
                    "guard_id": None,
                    "returncode": 2,
                    "stream": "combined",
                    "output_b64": base64.b64encode(b"state-restore-private-error\n").decode("ascii"),
                    "total_bytes": len(b"state-restore-private-error\n"),
                    "truncated": False,
                    "retained": "tail",
                },
            )

            ran_later = root / "later-command-ran"
            reconcile = root / "fake-reconcile"
            reconcile.write_text(
                "#!/usr/bin/env bash\nprintf 'reconcile private detail\\n' >&2\nexit 37\n",
                encoding="ascii",
            )
            reconcile.chmod(0o700)
            later = root / "fake-later"
            later.write_text(
                "#!/usr/bin/env bash\nprintf ran >" + shlex.quote(str(ran_later)) + "\n",
                encoding="ascii",
            )
            later.chmod(0o700)
            early_failure = subprocess.run(
                [
                    "bash", "-c", "\n".join((
                        "set -euo pipefail",
                        'RUNTIME_PRIVATE_CAPTURE="1"',
                        'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                        'RUNTIME_PRIVATE_MARKER_COUNT=0',
                        script,
                        f"run_private_command runtime_reconcile {shlex.quote(str(reconcile))}",
                        f"run_private_command systemd_units {shlex.quote(str(later))}",
                    ))],
                capture_output=True, text=True, check=False, timeout=5,
            )
            self.assertEqual(early_failure.returncode, 37, early_failure.stdout + early_failure.stderr)
            self.assertFalse(ran_later.exists())
            self.assertNotIn("reconcile private detail", early_failure.stdout)
            self.assertNotIn("reconcile private detail", early_failure.stderr)
            failure_marker = json.loads(next(
                line.removeprefix("RUNTIME_PRIVATE_CONTEXT ")
                for line in early_failure.stderr.splitlines()
                if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
            ))
            self.assertEqual(failure_marker["component"], "runtime_reconcile")
            self.assertEqual(failure_marker["returncode"], 37)

            # Exercise the actual caller that temporarily disables errexit so
            # it can run the config-test/reload repair path after nginx apply
            # fails. The private wrapper must restore that caller state.
            events = root / "runtime-events"
            shared_venv = root / "shared-venv"
            (shared_venv / "bin").mkdir(parents=True)
            fake_python = shared_venv / "bin" / "python"
            fake_python.write_text(
                "#!/usr/bin/env bash\nprintf 'nginx-apply\\n' >>" + shlex.quote(str(events)) + "\nexit 23\n",
                encoding="ascii",
            )
            fake_python.chmod(0o700)
            fake_timeout = root / "fake-timeout"
            fake_timeout.write_text(
                "#!/usr/bin/env bash\nshift 3\nexec \"$@\"\n", encoding="ascii",
            )
            fake_timeout.chmod(0o700)
            fake_nginx = root / "fake-nginx"
            fake_nginx.write_text(
                "#!/usr/bin/env bash\nprintf 'nginx-test\\n' >>" + shlex.quote(str(events)) + "\n",
                encoding="ascii",
            )
            fake_nginx.chmod(0o700)
            fake_systemctl = root / "fake-systemctl"
            fake_systemctl.write_text(
                "#!/usr/bin/env bash\nprintf 'systemctl-%s\\n' \"$*\" >>" + shlex.quote(str(events)) + "\n",
                encoding="ascii",
            )
            fake_systemctl.chmod(0o700)
            unit_installer = root / "fake-unit-installer"
            unit_installer.write_text(
                "#!/usr/bin/env bash\nprintf 'units\\n' >>" + shlex.quote(str(events)) + "\n",
                encoding="ascii",
            )
            unit_installer.chmod(0o700)
            prepare_function = runtime_restore.split("prepare_runtime_private() {", 1)[1].split("\n}\n", 1)[0]
            prepare_script = "prepare_runtime_private() {" + prepare_function + "\n}\n"
            timeout_functions = (
                "run_systemctl() {" + runtime_restore.split("run_systemctl() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
                + "run_nginx_config_test() {" + runtime_restore.split("run_nginx_config_test() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
            )
            prepare_flow = runtime_restore.split('if [[ "$PREPARE_RUNTIME" -eq 1 ]]; then', 1)[1].split(
                '\nfi\n\nif [[ "$RUN_RESTART"', 1,
            )[0]
            flow_script = 'if [[ "$PREPARE_RUNTIME" -eq 1 ]]; then' + prepare_flow + "\nfi\n"
            repair_result = subprocess.run(
                ["bash", "-c", "\n".join((
                    "set -euo pipefail",
                    'RUNTIME_PRIVATE_CAPTURE="1"',
                    'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                    'RUNTIME_PRIVATE_MARKER_COUNT=0',
                    f"SHARED_VENV={shlex.quote(str(shared_venv))}",
                    f"NGINX_TOOL={shlex.quote(str(root / 'unused-nginx-tool'))}",
                    f"UNITS_TOOL={shlex.quote(str(unit_installer))}",
                    f"NGINX_TIMEOUT_BIN={shlex.quote(str(fake_timeout))}",
                    f"SYSTEMCTL_TIMEOUT_BIN={shlex.quote(str(fake_timeout))}",
                    "NGINX_CONFIG_TIMEOUT_SECONDS=30",
                    f"NGINX_BIN={shlex.quote(str(fake_nginx))}",
                    f"SYSTEMCTL_BIN={shlex.quote(str(fake_systemctl))}",
                    'APP_DIR="/tmp/fake-app"',
                    'RELEASE="/tmp/fake-app/releases/current"',
                    'PREPARE_RUNTIME=1',
                    'RUN_RESTART=0',
                    'nginx_status=0',
                    'public_status() { :; }',
                    script,
                    timeout_functions,
                    prepare_script,
                    flow_script,
                ))],
                capture_output=True, text=True, check=False, timeout=5,
            )
            self.assertEqual(repair_result.returncode, 23, repair_result.stdout + repair_result.stderr)
            self.assertEqual(
                events.read_text(encoding="ascii").splitlines(),
                ["units", "nginx-apply", "nginx-test", "systemctl-reload nginx.service"],
            )
            self.assertEqual(
                [json.loads(line.removeprefix("RUNTIME_PRIVATE_CONTEXT "))["component"]
                 for line in repair_result.stderr.splitlines()
                 if line.startswith("RUNTIME_PRIVATE_CONTEXT ")],
                ["nginx_apply"],
            )

            guard_function = runtime_restore.split("emit_private_guard_context() {", 1)[1].split("\n}\n", 1)[0]
            guard_script = "emit_private_guard_context() {" + guard_function + "\n}\n"
            guard_result = subprocess.run(
                ["bash", "-c", "\n".join((
                    'RUNTIME_PRIVATE_CAPTURE="1"',
                    'RUNTIME_PRIVATE_ROUTE="recover_pending"',
                    'RUNTIME_PRIVATE_MARKER_COUNT=0',
                    'RUNTIME_PRIVATE_LAST_GUARD="layout"',
                    guard_script,
                    "emit_private_guard_context 3",
                ))],
                capture_output=True, text=True, check=False, timeout=5,
            )
            self.assertEqual(guard_result.returncode, 0, guard_result.stdout + guard_result.stderr)
            guard_line = next(
                line for line in guard_result.stderr.splitlines()
                if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
            )
            maintenance_decrypt._validate_runtime_marker(
                (guard_line + "\n").encode("ascii"), "recover_pending",
            )

    def test_legacy_v2_bridge_cleans_only_with_exact_no_systemd_state(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("legacy recovery bridge contract requires root")

        def make_case() -> tuple[Path, Path, Path, Path, dict[str, object]]:
            temporary = tempfile.TemporaryDirectory()
            root = Path(temporary.name)
            self.addCleanup(temporary.cleanup)
            app = root / "app"
            releases = app / "releases"
            shared = app / "shared"
            current = releases / "current-release"
            previous = releases / "previous-release"
            candidate = releases / "candidate-release"
            releases.mkdir(parents=True)
            shared.mkdir()
            current.mkdir()
            previous.mkdir()
            candidate.mkdir()
            (app / "current").symlink_to(current)
            (app / "previous").symlink_to(previous)
            shared_venv = shared / "venv"
            shared_venv.mkdir()
            peer = shared / ".venv-install-candidate-release.none"

            def identity(path: Path) -> dict[str, int]:
                metadata = path.lstat()
                return {"dev": metadata.st_dev, "ino": metadata.st_ino}

            receipt: dict[str, object] = {
                "version": 2,
                "operation": "install",
                "phase": "recovery-restored",
                "app_dir": str(app),
                "current_before": str(current),
                "previous_before": str(previous),
                "candidate_release": str(candidate),
                "shared_venv": str(shared_venv),
                "peer": str(peer),
                "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                "transition": "none",
                "shared_before": identity(shared_venv),
                "peer_before": None,
                "current_before_identity": identity(current),
                "previous_before_identity": identity(previous),
                "candidate_identity": identity(candidate),
                "remove_env_on_recovery": False,
                "service_state_before": {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                },
                "quiesced_services": [
                    "deadlock-api",
                    "deadlock-worker",
                    "deadlock-web",
                ],
                "timer_active_before": False,
            }
            state = shared / ".release-operation.json"
            state.write_text("legacy receipt\n", encoding="ascii")
            state.chmod(0o600)
            return app, current, previous, candidate, receipt

        app, current, previous, candidate, receipt = make_case()
        state = app / "shared/.release-operation.json"
        calls: list[list[str]] = []

        def cleanup_run(command: list[str], **_kwargs: object) -> None:
            calls.append(command)
            if "--retain-receipt" in command:
                candidate.rmdir()
            else:
                state.unlink()

        def cleanup_popen(command: list[str], **_kwargs: object) -> object:
            class Child:
                pid = 1235

                def wait(self, **_wait_kwargs: object) -> int:
                    cleanup_run(command)
                    return 0

            return Child()

        with (
            mock.patch.object(recovery.os, "geteuid", return_value=0),
            mock.patch.object(recovery, "_validate_generation_tree"),
            mock.patch.object(recovery, "_receipt_json", return_value=receipt),
            mock.patch.object(recovery.subprocess, "Popen", side_effect=cleanup_popen),
        ):
            recovery.abort_retained_only(
                app_dir=app,
                generation=app / ("a" * 64),
            )

        self.assertFalse(state.exists())
        self.assertFalse(candidate.exists())
        self.assertEqual((app / "current").resolve(), current)
        self.assertEqual((app / "previous").resolve(), previous)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all("complete-recovery" in command for command in calls))
        self.assertTrue(all("systemctl" not in command for command in calls))
        self.assertTrue(all("platform_release_restore_runtime.sh" not in command for command in calls))

        for label in ("systemd", "candidate-active", "peer", "malformed"):
            with self.subTest(label=label):
                app, current, _previous, candidate, receipt = make_case()
                state = app / "shared/.release-operation.json"
                systemd_state = app / "shared/.release-systemd-state.json"
                if label == "systemd":
                    systemd_state.write_text("{}\n", encoding="ascii")
                    systemd_state.chmod(0o600)
                elif label == "candidate-active":
                    (app / "current").unlink()
                    (app / "current").symlink_to(candidate)
                elif label == "peer":
                    Path(str(receipt["peer"])).mkdir()
                elif label == "malformed":
                    receipt["phase"] = "prepared"
                with (
                    mock.patch.object(recovery.os, "geteuid", return_value=0),
                    mock.patch.object(recovery, "_validate_generation_tree"),
                    mock.patch.object(recovery, "_receipt_json", return_value=receipt),
                    mock.patch.object(recovery.subprocess, "Popen") as popen,
                ):
                    with self.assertRaises(recovery.RecoveryBootstrapError):
                        recovery.abort_retained_only(
                            app_dir=app,
                            generation=app / ("b" * 64),
                        )
                self.assertTrue(state.exists())
                self.assertTrue(candidate.exists())
                popen.assert_not_called()

    def test_operation_bound_legacy_liveqa_recovery_preserves_shared_state(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("legacy recovery bridge contract requires root")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "app"
            releases = app / "releases"
            shared = app / "shared"
            current = releases / "current-release"
            previous = releases / "previous-release"
            candidate = releases / "candidate-release"
            for path in (current, previous, candidate, shared):
                path.mkdir(parents=True, exist_ok=True)
            app.mkdir(exist_ok=True)
            (app / "current").symlink_to(current)
            (app / "previous").symlink_to(previous)
            # The authenticated original is intentionally an older release:
            # it has its legacy restore helper but neither managed-LiveQA input.
            (current / "tools").mkdir()
            old_helper = current / "tools/platform_release_restore_runtime.sh"
            old_helper.write_text("legacy immutable helper\n", encoding="ascii")
            shared_venv = shared / "venv"
            shared_venv.mkdir()
            snapshot = candidate / ".rollback/shared-venv-before-install"
            snapshot.mkdir(parents=True)
            candidate_peer = shared / ".venv-install-candidate-release.none"
            state = shared / ".release-operation.json"
            state.write_text("transaction receipt fixture\n", encoding="ascii")
            state.chmod(0o600)
            managed_qa = shared / "liveqa-managed-state"
            managed_qa.write_bytes(b"preserve this managed QA state\n")
            managed_before = hashlib.sha256(managed_qa.read_bytes()).hexdigest()

            def identity(path: Path) -> dict[str, int]:
                metadata = path.lstat()
                return {"dev": metadata.st_dev, "ino": metadata.st_ino}

            receipt: dict[str, object] = {
                "version": 2,
                "operation": "install",
                "operation_id": "a" * 32,
                "phase": "recovery-restored",
                "app_dir": str(app),
                "current_before": str(current),
                "previous_before": str(previous),
                "candidate_release": str(candidate),
                "shared_venv": str(shared_venv),
                "peer": str(candidate_peer),
                "snapshot": str(snapshot),
                "transition": "exchange",
                "shared_before": identity(shared_venv),
                "peer_before": identity(snapshot),
                "current_before_identity": identity(current),
                "previous_before_identity": identity(previous),
                "candidate_identity": identity(candidate),
                "remove_env_on_recovery": False,
                "service_state_before": {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                },
                "service_enabled_before": {
                    "deadlock-api": "enabled",
                    "deadlock-worker": "disabled",
                    "deadlock-web": "enabled",
                },
                "quiesced_services": [
                    "deadlock-api", "deadlock-worker", "deadlock-web",
                ],
                "timer_active_before": True,
                "timer_enabled_before": "enabled",
                "systemd_state_before": None,
            }
            from tools import platform_release_transaction as release_transaction

            # The bound M10 operation used the exchange branch: the original
            # shared venv is restored, while peer_before is retained in the
            # rollback snapshot until receipt-bound cleanup.
            candidate_source_sha = "c" * 40
            candidate_release_metadata = {
                "source_git_commit": candidate_source_sha,
                "release_slug": candidate.name,
            }
            candidate_release_json = candidate / "RELEASE.json"
            candidate_release_json.write_text(
                json.dumps(candidate_release_metadata, sort_keys=True) + "\n",
                encoding="ascii",
            )
            candidate_release_json.chmod(0o444)
            bundle_source = root / "recovery-source"
            bundle_tools = bundle_source / "platform" / "tools"
            bundle_tools.mkdir(parents=True)
            for name in recovery.RECOVERY_FILES:
                shutil.copy2(TOOLS / name, bundle_tools / name)
            recovery_bundle = root / "recovery-bundle.zip"
            generation_record = recovery.build_bundle(
                bundle_source,
                source_sha=SOURCE_SHA,
                provenance=provenance(),
                output=recovery_bundle,
            )
            generation_manifest = generation_record["manifest"]
            self.assertIsInstance(generation_manifest, dict)
            self.assertNotEqual(
                generation_manifest["source_sha"],
                candidate_release_metadata["source_git_commit"],
            )
            generation = root / str(generation_record["bundle_sha256"])
            self.assertEqual(generation.name, generation_record["bundle_sha256"])
            exchange_record: dict[str, object] = {
                "transition": "exchange",
                "shared_venv_path": shared_venv,
                "peer_path": candidate_peer,
                "snapshot_path": snapshot,
                "shared_before": receipt["shared_before"],
                "peer_before": receipt["peer_before"],
                "phase": "recovery-restored",
            }
            release_transaction._verify_restored_venv(exchange_record)
            wrong_original = dict(exchange_record)
            wrong_original["shared_before"] = {"dev": -1, "ino": -1}
            with self.assertRaises(release_transaction.TransactionError):
                release_transaction._verify_restored_venv(wrong_original)
            missing_peer = dict(exchange_record)
            missing_peer["peer_before"] = {"dev": -2, "ino": -2}
            with self.assertRaises(release_transaction.TransactionError):
                release_transaction._verify_restored_venv(missing_peer)
            child_commands: list[list[str]] = []
            readiness_commands: list[list[str]] = []
            recovery_runtime = generation / "platform_release_restore_runtime.sh"

            def fake_popen(command: list[str], **_kwargs: object) -> object:
                class Child:
                    pid = 9123

                    def wait(self, **_wait_kwargs: object) -> int:
                        child_commands.append(command)
                        command_name = next(
                            (part for part in command if part in {
                                "purge-legacy-profile-access-cache",
                                "mark-legacy-services-restored",
                                "verify-legacy-services",
                                "complete-recovery",
                            }),
                            None,
                        )
                        # Model the transaction CLI's bounded API/web checks;
                        # those run in the child process, not the bootstrap.
                        if command_name in {
                            "mark-legacy-services-restored",
                            "verify-legacy-services",
                            "complete-recovery",
                        }:
                            readiness_commands.extend([
                                ["/usr/bin/curl", "http://127.0.0.1:8010/api/v1/health/ready"],
                                ["/usr/bin/curl", "http://127.0.0.1:3000/"],
                            ])
                        if "mark-legacy-services-restored" in command:
                            receipt["phase"] = "legacy-services-restored"
                        elif "complete-recovery" in command and "--retain-receipt" in command:
                            shutil.rmtree(candidate)
                        elif "complete-recovery" in command:
                            state.unlink()
                        return 0

                return Child()

            def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                readiness_commands.append(command)
                return subprocess.CompletedProcess(command, 0)

            with (
                mock.patch.object(recovery.os, "geteuid", return_value=0),
                mock.patch.object(recovery, "_validate_generation_tree"),
                mock.patch.object(recovery, "_safe_receipt"),
                mock.patch.object(recovery, "_receipt_json", return_value=receipt),
                mock.patch.object(recovery.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(recovery.subprocess, "run", side_effect=fake_run),
            ):
                recovery.abort_retained_only(app_dir=app, generation=generation)

            self.assertEqual(len(readiness_commands), 8)
            child_names = [
                next((part for part in command if part in {
                    "validate-legacy-liveqa-recovery", "restore-legacy-services",
                    "purge-legacy-profile-access-cache",
                    "mark-legacy-services-restored", "verify-legacy-services",
                    "complete-recovery",
                }), "runtime-prepare" if command[0] == str(recovery_runtime) else "unknown")
                for command in child_commands
            ]
            self.assertEqual(
                child_names,
                [
                    "validate-legacy-liveqa-recovery", "runtime-prepare",
                    "purge-legacy-profile-access-cache",
                    "restore-legacy-services", "mark-legacy-services-restored",
                    "verify-legacy-services",
                    "complete-recovery", "complete-recovery",
                ],
            )
            completion_commands = [
                command for command in child_commands if "complete-recovery" in command
            ]
            self.assertEqual(len(completion_commands), 2)
            for command in completion_commands:
                self.assertIn("--systemctl", command)
                self.assertEqual(
                    command[command.index("--systemctl") + 1],
                    "/usr/bin/systemctl",
                )
            runtime_command = child_commands[1]
            self.assertIn("--prepare-only", runtime_command)
            self.assertIn("--preserve-legacy-live-qa", runtime_command)
            self.assertIn("--transaction", runtime_command)
            self.assertEqual(runtime_command[runtime_command.index("--release") + 1], str(current))
            self.assertNotEqual(runtime_command[0], str(old_helper))
            self.assertFalse((current / "tools/platform_live_qa_runtime_install.py").exists())
            self.assertFalse((current / "liveqa-runtime").exists())
            self.assertTrue(old_helper.is_file())
            self.assertEqual(hashlib.sha256(managed_qa.read_bytes()).hexdigest(), managed_before)
            self.assertFalse(state.exists())
            self.assertFalse(candidate.exists())

    def test_legacy_liveqa_retry_rechecks_snapshot_and_readiness_before_cleanup(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("legacy recovery bridge contract requires root")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "app"
            releases = app / "releases"
            shared = app / "shared"
            current = releases / "current-release"
            previous = releases / "previous-release"
            candidate = releases / "candidate-release"
            for path in (current, previous, candidate, shared):
                path.mkdir(parents=True, exist_ok=True)
            app.mkdir(exist_ok=True)
            (app / "current").symlink_to(current)
            (app / "previous").symlink_to(previous)
            (current / "tools").mkdir()
            (current / "tools/platform_release_restore_runtime.sh").write_text(
                "legacy helper\n", encoding="ascii"
            )
            (shared / "venv").mkdir()
            state = shared / ".release-operation.json"
            state.write_text("receipt\n", encoding="ascii")
            state.chmod(0o600)
            managed_qa = shared / "liveqa-managed-state"
            managed_qa.write_bytes(b"must survive failed retry\n")
            managed_before = managed_qa.read_bytes()
            receipt: dict[str, object] = {
                "version": 2,
                "operation": "install",
                "operation_id": "c" * 32,
                "phase": "legacy-services-restored",
                "app_dir": str(app),
                "current_before": str(current),
                "previous_before": str(previous),
                "candidate_release": str(candidate),
                "shared_venv": str(shared / "venv"),
                "peer": str(shared / ".venv-install-candidate-release.none"),
                "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                "transition": "none",
                "shared_before": {
                    "dev": (shared / "venv").stat().st_dev,
                    "ino": (shared / "venv").stat().st_ino,
                },
                "peer_before": None,
                "current_before_identity": {"dev": current.stat().st_dev, "ino": current.stat().st_ino},
                "previous_before_identity": {"dev": previous.stat().st_dev, "ino": previous.stat().st_ino},
                "candidate_identity": {"dev": candidate.stat().st_dev, "ino": candidate.stat().st_ino},
                "remove_env_on_recovery": False,
                "service_state_before": {
                    "deadlock-api": "active", "deadlock-worker": "inactive", "deadlock-web": "active",
                },
                "service_enabled_before": {
                    "deadlock-api": "enabled", "deadlock-worker": "disabled", "deadlock-web": "enabled",
                },
                "quiesced_services": [
                    "deadlock-api", "deadlock-worker", "deadlock-web",
                ],
                "timer_active_before": True,
                "timer_enabled_before": "enabled",
                "systemd_state_before": None,
            }
            commands: list[list[str]] = []
            calls = {"ready": 0}

            def fake_popen(command: list[str], **_kwargs: object) -> object:
                class Child:
                    pid = 9124

                    def wait(self, **_wait_kwargs: object) -> int:
                        commands.append(command)
                        if "verify-legacy-services" in command:
                            # Retry validation proves both service snapshot and
                            # readiness before either cleanup command can run.
                            api = failed_readiness(["/usr/bin/curl", "api"])
                            web = failed_readiness(["/usr/bin/curl", "web"])
                            return 1 if api.returncode or web.returncode else 0
                        return 0

                return Child()

            def failed_readiness(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                calls["ready"] += 1
                return subprocess.CompletedProcess(command, 0 if calls["ready"] == 1 else 22)

            generation = root / ("d" * 64)
            with (
                mock.patch.object(recovery.os, "geteuid", return_value=0),
                mock.patch.object(recovery, "_validate_generation_tree"),
                mock.patch.object(recovery, "_safe_receipt"),
                mock.patch.object(recovery, "_receipt_json", return_value=receipt),
                mock.patch.object(recovery.subprocess, "Popen", side_effect=fake_popen),
            ):
                with self.assertRaises(recovery.RecoveryChildError) as raised:
                    recovery.abort_retained_only(app_dir=app, generation=generation)

            self.assertEqual(raised.exception.stage, "legacy_verify_services")
            self.assertEqual(raised.exception.outcome, "child_exit")
            self.assertEqual(raised.exception.child_exit, 1)
            self.assertEqual(calls["ready"], 2)
            self.assertEqual(len(commands), 1)
            self.assertIn("verify-legacy-services", commands[0])
            self.assertTrue(state.exists())
            self.assertTrue(candidate.exists())
            self.assertEqual(managed_qa.read_bytes(), managed_before)

    def test_operation_bound_legacy_path_rejects_nonlegacy_inputs_before_children(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("legacy recovery bridge contract requires root")

        for invalid in ("installer", "runtime-tree", "both", "bad-operation-id", "bad-phase", "pointer"):
            with self.subTest(invalid=invalid), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                app = root / "app"
                releases = app / "releases"
                shared = app / "shared"
                current = releases / "current-release"
                previous = releases / "previous-release"
                candidate = releases / "candidate-release"
                for path in (current, previous, candidate, shared):
                    path.mkdir(parents=True, exist_ok=True)
                app.mkdir(exist_ok=True)
                (app / "current").symlink_to(current)
                (app / "previous").symlink_to(previous)
                (current / "tools").mkdir()
                (current / "tools/platform_release_restore_runtime.sh").write_text(
                    "legacy helper\n", encoding="ascii"
                )
                (shared / "venv").mkdir()
                state = shared / ".release-operation.json"
                state.write_text("receipt\n", encoding="ascii")
                state.chmod(0o600)
                managed_qa = shared / "liveqa-managed-state"
                managed_qa.write_bytes(b"must remain untouched\n")
                managed_before = managed_qa.read_bytes()

                def identity(path: Path) -> dict[str, int]:
                    metadata = path.lstat()
                    return {"dev": metadata.st_dev, "ino": metadata.st_ino}

                receipt: dict[str, object] = {
                    "version": 2,
                    "operation": "install",
                    "operation_id": "e" * 32,
                    "phase": "recovery-restored",
                    "app_dir": str(app),
                    "current_before": str(current),
                    "previous_before": str(previous),
                    "candidate_release": str(candidate),
                    "shared_venv": str(shared / "venv"),
                    "peer": str(shared / ".venv-install-candidate-release.none"),
                    "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                    "transition": "none",
                    "shared_before": identity(shared / "venv"),
                    "peer_before": None,
                    "current_before_identity": identity(current),
                    "previous_before_identity": identity(previous),
                    "candidate_identity": identity(candidate),
                    "remove_env_on_recovery": False,
                    "service_state_before": {
                        "deadlock-api": "active", "deadlock-worker": "inactive", "deadlock-web": "active",
                    },
                    "service_enabled_before": {
                        "deadlock-api": "enabled", "deadlock-worker": "disabled", "deadlock-web": "enabled",
                    },
                    "quiesced_services": [
                        "deadlock-api", "deadlock-worker", "deadlock-web",
                    ],
                    "timer_active_before": True,
                    "timer_enabled_before": "enabled",
                    "systemd_state_before": None,
                }
                if invalid == "installer":
                    (current / "tools").mkdir(exist_ok=True)
                    (current / "tools/platform_live_qa_runtime_install.py").write_text(
                        "partial managed QA input\n", encoding="ascii"
                    )
                elif invalid == "runtime-tree":
                    (current / "liveqa-runtime").mkdir()
                elif invalid == "both":
                    (current / "tools").mkdir(exist_ok=True)
                    (current / "tools/platform_live_qa_runtime_install.py").write_text(
                        "managed QA installer\n", encoding="ascii"
                    )
                    (current / "liveqa-runtime").mkdir()
                elif invalid == "bad-operation-id":
                    receipt["operation_id"] = "not-an-operation-id"
                elif invalid == "bad-phase":
                    receipt["phase"] = "prepared"
                elif invalid == "pointer":
                    (app / "current").unlink()
                    (app / "current").symlink_to(candidate)

                with (
                    mock.patch.object(recovery.os, "geteuid", return_value=0),
                    mock.patch.object(recovery, "_validate_generation_tree"),
                    mock.patch.object(recovery, "_safe_receipt"),
                    mock.patch.object(recovery, "_receipt_json", return_value=receipt),
                    mock.patch.object(recovery.subprocess, "Popen") as popen,
                ):
                    with self.assertRaises(recovery.RecoveryBootstrapError):
                        recovery.abort_retained_only(
                            app_dir=app,
                            generation=root / ("f" * 64),
                        )
                popen.assert_not_called()
                self.assertTrue(state.exists())
                self.assertTrue(candidate.exists())
                self.assertEqual(managed_qa.read_bytes(), managed_before)

    def test_generic_phase_cannot_mark_legacy_services_restored(self) -> None:
        from tools import platform_release_transaction as transaction

        record: dict[str, object] = {"phase": "recovery-restored"}
        with (
            mock.patch.object(transaction, "_load_record", return_value=record),
            mock.patch.object(transaction, "_write_record") as write_record,
        ):
            with self.assertRaises(transaction.TransactionError):
                transaction.set_phase(
                    Path("/unused-state"),
                    expected="recovery-restored",
                    phase="legacy-services-restored",
                )
        write_record.assert_not_called()

    def test_generic_recover_cannot_rewind_legacy_marker_or_skip_readiness(self) -> None:
        from tools import platform_release_transaction as transaction

        record: dict[str, object] = {
            "phase": "legacy-services-restored",
            "operation": "install",
        }
        with (
            mock.patch.object(transaction, "_load_record", return_value=record),
            mock.patch.object(transaction, "_write_record") as write_record,
            mock.patch.object(transaction, "_cleanup_recovered_install") as cleanup,
            mock.patch.object(transaction, "_restore_pointers") as restore_pointers,
            mock.patch.object(transaction, "_restore_venv") as restore_venv,
            mock.patch.object(transaction, "_verify_recovery_pointers") as verify_recovery,
            mock.patch.object(transaction, "_verify_original_pointers") as verify_original,
        ):
            with self.assertRaises(transaction.TransactionError):
                transaction.recover(Path("/unused-state"))
            with self.assertRaises(transaction.TransactionError):
                transaction.complete_recovery(Path("/unused-state"))
        self.assertEqual(record["phase"], "legacy-services-restored")
        write_record.assert_not_called()
        cleanup.assert_not_called()
        restore_pointers.assert_not_called()
        restore_venv.assert_not_called()
        verify_recovery.assert_not_called()
        verify_original.assert_not_called()

        wrapper = (TOOLS / "platform_recover_pending.sh").read_text(encoding="utf-8")
        guard_start = wrapper.index("# The public-gate-open boundary is ambiguous")
        guard_end = wrapper.index('\n[[ "$operation_id"', guard_start)
        guard = wrapper[guard_start:guard_end]
        with tempfile.TemporaryDirectory() as temp_dir:
            sidecar_path = Path(temp_dir) / "shared" / ".release-systemd-state.json"
            sidecar_path.parent.mkdir()
            script = "\n".join(
                (
                    "set -euo pipefail",
                    'RECOVERY_ACTION="recover_pending"',
                    'pending_operation="install"',
                    'transaction_phase="host-smoke-passed"',
                    f"SYSTEMD_STATE={shlex.quote(str(sidecar_path))}",
                    "public_status() { :; }",
                    'capture_transaction() { printf "captured\\n" > "$SYSTEMD_STATE"; }',
                    guard,
                    "capture_transaction",
                )
            )
            result = subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True, check=False
            )
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "RECOVERY_GUARD schema=1 action=recover_pending status=refused reason=ambiguous_open_boundary phase=host-smoke-passed",
                result.stderr,
            )
            self.assertFalse(sidecar_path.exists())

    def test_attestation_policy_rejects_source_run_attempt_job_and_digest_drift(self) -> None:
        workflow = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-abort.yml"
        ).read_text(encoding="utf-8")
        policy_marker = '/usr/bin/python3 -I -B - "$attestation_json"'
        policy_command = workflow.index(policy_marker)
        policy_heredoc = workflow.index("<<'PY'", policy_command)
        policy_start = workflow.index("\n", policy_heredoc) + 1
        policy_end = workflow.index("\n          PY", policy_start)
        policy = textwrap.dedent(workflow[policy_start:policy_end])
        recovery_workflow_sha = "c" * 40
        bundle_digest = "b" * 64
        run_id = "12345"
        attempt = "2"
        build_uri = (
            "https://github.com/StrayForest/old_sparky/"
            ".github/workflows/platform-production-recovery-bootstrap-build.yml"
            "@refs/heads/dev"
        )
        certificate = {
            "issuer": "https://token.actions.githubusercontent.com",
            "sourceRepositoryURI": "https://github.com/StrayForest/old_sparky",
            "sourceRepositoryRef": "refs/heads/dev",
            "sourceRepositoryDigest": recovery_workflow_sha,
            "buildConfigURI": build_uri,
            "buildSignerURI": build_uri,
            "runInvocationURI": (
                "https://github.com/StrayForest/old_sparky/"
                f"actions/runs/{run_id}/attempts/{attempt}"
            ),
        }
        payload = [
            {
                "verificationResult": {
                    "signature": {"certificate": certificate},
                    "verifiedTimestamps": [{"timestamp": "2026-09-27T00:00:00Z"}],
                    "statement": {
                        "subject": [{"digest": {"sha256": bundle_digest}}],
                        "predicateType": "https://slsa.dev/provenance/v1",
                    },
                }
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attestation = root / "attestation.json"
            attestation.write_text(json.dumps(payload), encoding="utf-8")

            def run_policy() -> subprocess.CompletedProcess[str]:
                attestation.write_text(json.dumps(payload), encoding="utf-8")
                env = os.environ.copy()
                env["RECOVERY_WORKFLOW_SHA"] = recovery_workflow_sha
                return subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-",
                        str(attestation),
                        bundle_digest,
                        run_id,
                        attempt,
                    ],
                    input=policy,
                    text=True,
                    capture_output=True,
                    env=env,
                    check=False,
                    timeout=120,
                )

            self.assertEqual(run_policy().returncode, 0)
            for field, bad_value in (
                ("issuer", "https://token.actions.githubusercontent.com.invalid"),
                ("sourceRepositoryURI", "https://github.com/other/repo"),
                ("sourceRepositoryRef", "refs/heads/main"),
                ("sourceRepositoryDigest", "d" * 40),
                ("buildConfigURI", build_uri.replace("refs/heads/dev", "refs/heads/main")),
                ("buildSignerURI", "https://github.com/other/repo/.github/workflows/wrong.yml@refs/heads/dev"),
                (
                    "runInvocationURI",
                    "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/3",
                ),
            ):
                with self.subTest(field=field):
                    original = certificate[field]
                    certificate[field] = bad_value
                    try:
                        self.assertNotEqual(run_policy().returncode, 0)
                    finally:
                        certificate[field] = original
            original_runner = certificate["runInvocationURI"]
            certificate["runInvocationURI"] = original_runner.replace("12345", "54321")
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                certificate["runInvocationURI"] = original_runner
            subject = payload[0]["verificationResult"]["statement"]["subject"][0]["digest"]
            subject["sha256"] = "c" * 64
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                subject["sha256"] = bundle_digest
            payload[0]["verificationResult"]["signature"]["certificate"] = {
                "extensions": dict(certificate),
            }
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                payload[0]["verificationResult"]["signature"]["certificate"] = certificate
            payload[0]["verificationResult"]["verifiedTimestamps"] = []
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                payload[0]["verificationResult"]["verifiedTimestamps"] = [{"timestamp": "2026-09-27T00:00:00Z"}]
            payload[0]["verificationResult"]["statement"]["subject"].append(
                {"digest": {"sha256": bundle_digest}}
            )
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                payload[0]["verificationResult"]["statement"]["subject"].pop()

            # The production recovery workflow consumes the flattened
            # certificate object emitted by `gh attestation verify`; exercise
            # its embedded policy directly as well as the bootstrap-abort
            # policy above.
            recovery_workflow = (
                REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
            ).read_text(encoding="utf-8")
            recovery_policy_command = recovery_workflow.index(policy_marker)
            recovery_policy_heredoc = recovery_workflow.index(
                "<<'PY'", recovery_policy_command
            )
            recovery_policy_start = (
                recovery_workflow.index("\n", recovery_policy_heredoc) + 1
            )
            recovery_policy_end = recovery_workflow.index(
                "\n          PY", recovery_policy_start
            )
            policy = textwrap.dedent(
                recovery_workflow[recovery_policy_start:recovery_policy_end]
            )
            self.assertEqual(run_policy().returncode, 0)

            for field, bad_value in (
                ("issuer", "https://token.actions.githubusercontent.com.invalid"),
                ("sourceRepositoryURI", "https://github.com/other/repo"),
                ("sourceRepositoryRef", "refs/heads/main"),
                ("sourceRepositoryDigest", "d" * 40),
                ("buildConfigURI", build_uri.replace("refs/heads/dev", "refs/heads/main")),
                ("buildSignerURI", "https://github.com/other/repo/.github/workflows/wrong.yml@refs/heads/dev"),
                (
                    "runInvocationURI",
                    "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/3",
                ),
            ):
                with self.subTest(recovery_field=field):
                    original = certificate[field]
                    certificate[field] = bad_value
                    try:
                        self.assertNotEqual(run_policy().returncode, 0)
                    finally:
                        certificate[field] = original

            signature = payload[0]["verificationResult"]["signature"]
            signature["certificate"] = {"extensions": dict(certificate)}
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                signature["certificate"] = certificate
            payload[0]["verificationResult"]["verifiedTimestamps"] = []
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                payload[0]["verificationResult"]["verifiedTimestamps"] = [
                    {"timestamp": "2026-09-27T00:00:00Z"}
                ]
            subjects = payload[0]["verificationResult"]["statement"]["subject"]
            subjects.append({"digest": {"sha256": bundle_digest}})
            try:
                self.assertNotEqual(run_policy().returncode, 0)
            finally:
                subjects.pop()
    def test_publish_validation_is_closed_and_behaviourally_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = root / "metadata"
            metadata.mkdir()
            source_sha = SOURCE_SHA
            security_run_id = "12345"
            security_attempt = "2"
            recovery_run_id = "67890"
            recovery_attempt = "3"
            recovery_workflow_sha = "c" * 40
            security_job_name = "Verification contract"
            recovery_job_name = "Build retained-release recovery bootstrap evidence"
            repository = "StrayForest/old_sparky"
            route_digest = "b" * 64

            valid = {
                "run.json": {
                    "id": int(security_run_id),
                    "run_attempt": int(security_attempt),
                    "head_sha": source_sha,
                    "head_branch": "dev",
                    "event": "push",
                    "status": "completed",
                    "conclusion": "success",
                    "name": "Platform security and build",
                    "path": ".github/workflows/platform-security.yml",
                    "display_title": "Merge pull request #125 from StrayForest/codex/recovery-attestation-j…",
                    "repository": {"full_name": repository},
                },
                "jobs.json": {
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 11,
                            "name": security_job_name,
                            "run_id": int(security_run_id),
                            "run_attempt": int(security_attempt),
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": source_sha,
                        }
                    ],
                },
                "artifacts.json": {
                    "total_count": 1,
                    "artifacts": [
                        {
                            "id": 22,
                            "name": f"platform-ci-route-{security_run_id}-{security_attempt}",
                            "expired": False,
                            "digest": f"sha256:{route_digest}",
                            "workflow_run": {
                                "id": int(security_run_id),
                                "head_sha": source_sha,
                                "repository": {"full_name": repository},
                            },
                        }
                    ],
                },
                "recovery-jobs.json": {
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 33,
                            "name": recovery_job_name,
                            "run_id": int(recovery_run_id),
                            "run_attempt": int(recovery_attempt),
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": recovery_workflow_sha,
                        }
                    ],
                },
                "recovery-run.json": {
                    "id": int(recovery_run_id),
                    "run_attempt": int(recovery_attempt),
                    "head_sha": recovery_workflow_sha,
                    "head_branch": "dev",
                    "event": "workflow_run",
                    "status": "completed",
                    "conclusion": "success",
                    "name": "Platform production recovery bootstrap build",
                    "path": ".github/workflows/platform-production-recovery-bootstrap-build.yml",
                    "repository": {"full_name": repository},
                },
            }

            def write_fixture(value: dict[str, object]) -> None:
                for name, payload in value.items():
                    (metadata / name).write_text(
                        json.dumps(payload, sort_keys=True, ensure_ascii=False),
                        encoding="utf-8",
                    )

            def validate(
                value: dict[str, object] | None = None,
                *,
                github_ref: str = "refs/heads/dev",
                selected_recovery_run_id: str = recovery_run_id,
                selected_recovery_attempt: str = recovery_attempt,
                selected_recovery_workflow_sha: str = recovery_workflow_sha,
                write: bool = True,
            ) -> dict[str, object]:
                if write:
                    write_fixture(value or valid)
                return recovery.validate_publish_metadata(
                    metadata,
                    repository=repository,
                    source_sha=source_sha,
                    security_run_id=security_run_id,
                    security_run_attempt=security_attempt,
                    security_workflow="Platform security and build",
                    security_workflow_path=".github/workflows/platform-security.yml",
                    security_job=security_job_name,
                    recovery_run_id=selected_recovery_run_id,
                    recovery_run_attempt=selected_recovery_attempt,
                    recovery_workflow_sha=selected_recovery_workflow_sha,
                    recovery_job=recovery_job_name,
                    github_ref=github_ref,
                )

            result = validate()
            self.assertEqual(result["route_artifact_id"], 22)
            self.assertEqual(result["recovery_job_id"], 33)
            provenance_value = result["provenance"]
            self.assertEqual(provenance_value["artifact_sha256"], route_digest)
            self.assertFalse(provenance_value["deployable"])

            # The artifact-list API may omit its nested attempt even though
            # the exact Security run attempt was validated above.
            null_route_attempt = json.loads(json.dumps(valid))
            null_route_attempt["artifacts.json"]["artifacts"][0]["workflow_run"][
                "run_attempt"
            ] = None
            self.assertEqual(validate(null_route_attempt)["route_artifact_id"], 22)

            # GitHub's run payload may contain non-ASCII descriptive metadata;
            # it must not prevent validation of the exact ASCII provenance
            # fields.  Invalid UTF-8 remains fail-closed with the input label.
            write_fixture(valid)
            (metadata / "run.json").write_bytes(b'{"display_title":"\xff"}')
            with self.assertRaisesRegex(
                recovery.RecoveryBootstrapError, r"^security run is invalid$"
            ):
                validate(write=False)

            # Two completed producer runs may legitimately publish the same
            # security source SHA (for example after a recovery workflow
            # rerun).  The operator's exact run/attempt selection must choose
            # the matching producer, never the latest/unique SHA match.
            rerun = json.loads(json.dumps(valid))
            rerun["recovery-run.json"].update(
                {"id": 67891, "run_attempt": 4}
            )
            rerun["recovery-jobs.json"]["jobs"][0].update(
                {"run_id": 67891, "run_attempt": 4}
            )
            self.assertEqual(
                validate(
                    rerun,
                    selected_recovery_run_id="67891",
                    selected_recovery_attempt="4",
                )["recovery_job_id"],
                33,
            )
            with self.assertRaises(recovery.RecoveryBootstrapError):
                validate(rerun)

            def rejected(
                label: str,
                mutation,
                *,
                github_ref: str = "refs/heads/dev",
            ) -> None:
                with self.subTest(rejection=label):
                    value = json.loads(json.dumps(valid))
                    mutation(value)
                    with self.assertRaises(recovery.RecoveryBootstrapError):
                        validate(value, github_ref=github_ref)

            rejected("duplicate producer job", lambda value: value["recovery-jobs.json"]["jobs"].append(dict(value["recovery-jobs.json"]["jobs"][0])))
            rejected("duplicate security job", lambda value: value["jobs.json"]["jobs"].append(dict(value["jobs.json"]["jobs"][0])))
            rejected("duplicate route artifact", lambda value: value["artifacts.json"]["artifacts"].append(dict(value["artifacts.json"]["artifacts"][0])))
            rejected("over-100 security jobs page", lambda value: value["jobs.json"].__setitem__("total_count", 101))
            rejected("over-100 security artifact page", lambda value: value["artifacts.json"].__setitem__("total_count", 101))
            rejected("negative security jobs page", lambda value: value["jobs.json"].__setitem__("total_count", -1))
            rejected("negative security artifact page", lambda value: value["artifacts.json"].__setitem__("total_count", -1))
            for bad_id in (0, "22"):
                rejected(
                    f"route artifact id {bad_id!r}",
                    lambda value, bad_id=bad_id: value["artifacts.json"]["artifacts"][0].__setitem__("id", bad_id),
                )
            for field, bad_value in (
                ("id", 54321),
                ("run_attempt", 4),
                ("head_sha", "d" * 40),
                ("head_branch", "main"),
                ("event", "push"),
                ("status", "in_progress"),
                ("conclusion", "failure"),
                ("name", "Other recovery workflow"),
                ("path", ".github/workflows/other.yml"),
            ):
                rejected(
                    f"producer run {field}",
                    lambda value, field=field, bad_value=bad_value: value["recovery-run.json"].__setitem__(field, bad_value),
                )
            for field, bad_value in (
                ("run_id", 54321),
                ("run_attempt", 4),
                ("name", "Other producer"),
                ("head_sha", "d" * 40),
                ("status", "in_progress"),
                ("conclusion", "failure"),
            ):
                rejected(
                    f"producer {field}",
                    lambda value, field=field, bad_value=bad_value: value["recovery-jobs.json"]["jobs"][0].__setitem__(field, bad_value),
                )
            for label, mutation in (
                (
                    "run id",
                    lambda value: value["artifacts.json"]["artifacts"][0]["workflow_run"].__setitem__("id", 54321),
                ),
                (
                    "source SHA",
                    lambda value: value["artifacts.json"]["artifacts"][0]["workflow_run"].__setitem__("head_sha", "c" * 40),
                ),
                (
                    "run attempt",
                    lambda value: value["artifacts.json"]["artifacts"][0]["workflow_run"].__setitem__("run_attempt", 4),
                ),
                (
                    "boolean run attempt",
                    lambda value: value["artifacts.json"]["artifacts"][0]["workflow_run"].__setitem__("run_attempt", True),
                ),
                (
                    "name",
                    lambda value: value["artifacts.json"]["artifacts"][0].__setitem__("name", "platform-ci-route-wrong"),
                ),
                (
                    "digest",
                    lambda value: value["artifacts.json"]["artifacts"][0].__setitem__("digest", "sha256:not-a-digest"),
                ),
            ):
                rejected(f"route artifact {label}", mutation)
            rejected(
                "expired route artifact",
                lambda value: value["artifacts.json"]["artifacts"][0].__setitem__("expired", True),
            )
            rejected(
                "missing route artifact",
                lambda value: value["artifacts.json"].__setitem__("artifacts", []),
            )
            rejected("wrong event", lambda value: value["run.json"].__setitem__("event", "pull_request"))
            rejected("wrong ref", lambda value: value, github_ref="refs/heads/main")

            bundle_name = (
                f"platform-recovery-bootstrap-{source_sha}-{security_run_id}-"
                f"{security_attempt}-{recovery_run_id}-{recovery_attempt}.zip"
            )
            bundle_bytes = b"immutable bundle fixture\n"
            bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
            bundle_metadata = root / "bundle-artifacts.json"
            bundle_metadata.write_text(
                json.dumps(
                    {
                        "total_count": 1,
                        "artifacts": [
                            {
                                "id": 44,
                                "name": bundle_name,
                                "expired": False,
                                "workflow_run": {
                                    "id": int(recovery_run_id),
                                    "head_sha": recovery_workflow_sha,
                                },
                            }
                        ],
                    }
                ),
                encoding="ascii",
            )
            self.assertEqual(
                recovery.validate_publish_artifact_metadata(
                    bundle_metadata,
                    expected_name=bundle_name,
                    expected_run_id=recovery_run_id,
                    expected_run_attempt=recovery_attempt,
                    expected_source_sha=source_sha,
                    expected_workflow_sha=recovery_workflow_sha,
                ),
                44,
            )
            wrong_attempt = json.loads(bundle_metadata.read_text(encoding="ascii"))
            wrong_attempt["artifacts"][0]["workflow_run"]["run_attempt"] = 4
            bundle_metadata.write_text(json.dumps(wrong_attempt), encoding="ascii")
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.validate_publish_artifact_metadata(
                    bundle_metadata,
                    expected_name=bundle_name,
                    expected_run_id=recovery_run_id,
                    expected_run_attempt=recovery_attempt,
                    expected_source_sha=source_sha,
                    expected_workflow_sha=recovery_workflow_sha,
                )
            duplicate_artifact = {
                "artifacts": [
                    {
                        "id": 44,
                        "name": bundle_name,
                        "expired": False,
                        "workflow_run": {
                            "id": int(recovery_run_id),
                            "head_sha": source_sha,
                        },
                    },
                    {
                        "id": 45,
                        "name": bundle_name,
                        "expired": False,
                        "workflow_run": {
                            "id": int(recovery_run_id),
                            "head_sha": source_sha,
                        },
                    },
                ]
            }
            bundle_metadata.write_text(json.dumps(duplicate_artifact), encoding="ascii")
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.validate_publish_artifact_metadata(
                    bundle_metadata,
                    expected_name=bundle_name,
                    expected_run_id=recovery_run_id,
                    expected_run_attempt=recovery_attempt,
                    expected_source_sha=source_sha,
                    expected_workflow_sha=recovery_workflow_sha,
                )
            bundle_metadata.write_text(
                json.dumps(
                    {
                        "artifacts": [
                            {
                                "id": 44,
                                "name": bundle_name,
                                "expired": True,
                                "workflow_run": {
                                    "id": int(recovery_run_id),
                                    "head_sha": source_sha,
                                },
                            }
                        ]
                    }
                ),
                encoding="ascii",
            )
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.validate_publish_artifact_metadata(
                    bundle_metadata,
                    expected_name=bundle_name,
                    expected_run_id=recovery_run_id,
                    expected_run_attempt=recovery_attempt,
                    expected_source_sha=source_sha,
                    expected_workflow_sha=recovery_workflow_sha,
                )

            artifact_zip = root / "artifact.zip"
            info = zipfile.ZipInfo(bundle_name)
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            with zipfile.ZipFile(artifact_zip, "w") as archive:
                archive.writestr(info, bundle_bytes)
            artifact_archive_sha = hashlib.sha256(artifact_zip.read_bytes()).hexdigest()
            extracted = root / "bundle.zip"
            recovery.extract_publish_bundle(
                artifact_zip,
                extracted,
                expected_name=bundle_name,
                expected_sha=bundle_sha,
                expected_archive_sha=artifact_archive_sha,
            )
            self.assertEqual(extracted.read_bytes(), bundle_bytes)

            # upload-artifact@v6 uses a deflated ZIP by default.  Keep the
            # outer archive policy closed while accepting that real producer
            # format, and bind the extracted bytes to the same expected
            # digest as the stored fixture above.
            def write_member(path: Path, payload: bytes, compression: int) -> None:
                member = zipfile.ZipInfo(bundle_name)
                member.create_system = 3
                member.external_attr = (stat.S_IFREG | 0o600) << 16
                with zipfile.ZipFile(
                    path,
                    "w",
                    compression=compression,
                    allowZip64=False,
                ) as archive:
                    archive.writestr(member, payload, compress_type=compression)

            def mutate_zip_headers(
                source: Path,
                destination: Path,
                *,
                encrypted: bool = False,
                corrupt_crc: bool = False,
            ) -> None:
                raw = bytearray(source.read_bytes())
                cursor = 0
                while True:
                    local = raw.find(b"PK\x03\x04", cursor)
                    central = raw.find(b"PK\x01\x02", cursor)
                    positions = [position for position in (local, central) if position >= 0]
                    if not positions:
                        break
                    position = min(positions)
                    if position == local:
                        if encrypted:
                            flags = int.from_bytes(raw[position + 6 : position + 8], "little")
                            raw[position + 6 : position + 8] = (flags | 0x1).to_bytes(2, "little")
                        if corrupt_crc:
                            crc = int.from_bytes(raw[position + 14 : position + 18], "little")
                            raw[position + 14 : position + 18] = (crc ^ 0x1).to_bytes(4, "little")
                    else:
                        if encrypted:
                            flags = int.from_bytes(raw[position + 8 : position + 10], "little")
                            raw[position + 8 : position + 10] = (flags | 0x1).to_bytes(2, "little")
                        if corrupt_crc:
                            crc = int.from_bytes(raw[position + 16 : position + 20], "little")
                            raw[position + 16 : position + 20] = (crc ^ 0x1).to_bytes(4, "little")
                    cursor = position + 4
                destination.write_bytes(raw)

            deflated_archive = root / "artifact-deflated.zip"
            write_member(deflated_archive, bundle_bytes, zipfile.ZIP_DEFLATED)
            deflated_extracted = root / "bundle-deflated.zip"
            recovery.extract_publish_bundle(
                deflated_archive,
                deflated_extracted,
                expected_name=bundle_name,
                expected_sha=bundle_sha,
                expected_archive_sha=hashlib.sha256(
                    deflated_archive.read_bytes()
                ).hexdigest(),
            )
            self.assertEqual(deflated_extracted.read_bytes(), bundle_bytes)

            encrypted_archive = root / "artifact-encrypted.zip"
            mutate_zip_headers(deflated_archive, encrypted_archive, encrypted=True)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    encrypted_archive,
                    root / "bundle-encrypted.zip",
                    expected_name=bundle_name,
                    expected_sha=bundle_sha,
                )

            corrupt_crc_archive = root / "artifact-corrupt-crc.zip"
            mutate_zip_headers(deflated_archive, corrupt_crc_archive, corrupt_crc=True)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    corrupt_crc_archive,
                    root / "bundle-corrupt-crc.zip",
                    expected_name=bundle_name,
                    expected_sha=bundle_sha,
                )

            unsafe_path_archive = root / "artifact-unsafe-path.zip"
            unsafe_info = zipfile.ZipInfo("../escape.zip")
            unsafe_info.create_system = 3
            unsafe_info.external_attr = (stat.S_IFREG | 0o600) << 16
            with zipfile.ZipFile(unsafe_path_archive, "w", allowZip64=False) as archive:
                archive.writestr(unsafe_info, bundle_bytes)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    unsafe_path_archive,
                    root / "bundle-unsafe-path.zip",
                    expected_name=bundle_name,
                    expected_sha=bundle_sha,
                )

            replacement_archive = root / "artifact-replacement.zip"
            shutil.copy2(deflated_archive, replacement_archive)
            race_archive = root / "artifact-race.zip"
            shutil.copy2(deflated_archive, race_archive)
            original_open = recovery.os.open

            def replace_archive_before_open(path, flags, *arguments):
                if Path(path) == race_archive:
                    race_archive.unlink()
                    race_archive.symlink_to(replacement_archive)
                return original_open(path, flags, *arguments)

            with mock.patch.object(recovery.os, "open", side_effect=replace_archive_before_open):
                with self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery.extract_publish_bundle(
                        race_archive,
                        root / "bundle-race.zip",
                        expected_name=bundle_name,
                        expected_sha=bundle_sha,
                    )

            unsupported_archive = root / "artifact-unsupported.zip"
            write_member(unsupported_archive, bundle_bytes, zipfile.ZIP_LZMA)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    unsupported_archive,
                    root / "bundle-unsupported.zip",
                    expected_name=bundle_name,
                    expected_sha=bundle_sha,
                )

            ratio_archive = root / "artifact-ratio.zip"
            ratio_payload = b"A" * (recovery.MAX_MEMBER_COMPRESSION_RATIO * 2_000)
            ratio_sha = hashlib.sha256(ratio_payload).hexdigest()
            write_member(ratio_archive, ratio_payload, zipfile.ZIP_DEFLATED)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    ratio_archive,
                    root / "bundle-ratio.zip",
                    expected_name=bundle_name,
                    expected_sha=ratio_sha,
                )

            oversize_archive = root / "artifact-oversize.zip"
            oversize_payload = b"B" * (recovery.MAX_ARCHIVE_BYTES + 1)
            oversize_sha = hashlib.sha256(oversize_payload).hexdigest()
            write_member(oversize_archive, oversize_payload, zipfile.ZIP_DEFLATED)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    oversize_archive,
                    root / "bundle-oversize.zip",
                    expected_name=bundle_name,
                    expected_sha=oversize_sha,
                )

            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    artifact_zip,
                    root / "wrong-bundle.zip",
                    expected_name=bundle_name,
                    expected_sha="c" * 64,
                )
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.extract_publish_bundle(
                    artifact_zip,
                    root / "wrong-artifact-digest.zip",
                    expected_name=bundle_name,
                    expected_sha=bundle_sha,
                    expected_archive_sha="d" * 64,
                )

            evidence = recovery.build_publish_evidence(
                provenance_value,
                bundle_name=bundle_name,
                bundle_sha=bundle_sha,
                recovery_run_id=recovery_run_id,
                recovery_run_attempt=recovery_attempt,
                recovery_job_id="33",
            )
            self.assertEqual(
                set(evidence),
                {
                    "schema",
                    "capability",
                    "capabilities",
                    "deployable",
                    "bundle_name",
                    "bundle_sha256",
                    "recovery_run_id",
                    "recovery_run_attempt",
                    "recovery_job_id",
                    "provenance",
                },
            )
            self.assertFalse(evidence["deployable"])
            publisher_bundle_name = recovery.publisher_bundle_artifact_name(
                source_sha=str(provenance_value["source_sha"]),
                security_run_id=str(provenance_value["run_id"]),
                security_run_attempt=str(provenance_value["run_attempt"]),
                producer_run_id=recovery_run_id,
                producer_run_attempt=recovery_attempt,
                publisher_run_id="44",
                publisher_run_attempt="1",
            )
            publisher_evidence = recovery.build_publish_evidence(
                provenance_value,
                bundle_name=bundle_name,
                bundle_sha=bundle_sha,
                bundle_artifact_sha256=artifact_archive_sha,
                recovery_run_id=recovery_run_id,
                recovery_run_attempt=recovery_attempt,
                recovery_job_id="33",
                publisher_workflow_sha="c" * 40,
                publisher_run_id="44",
                publisher_run_attempt="1",
                publisher_job_id="55",
                publisher_bundle_name=publisher_bundle_name,
                publisher_bundle_artifact_id="66",
                publisher_bundle_artifact_sha256="e" * 64,
            )
            self.assertEqual(publisher_evidence["schema"], 3)
            self.assertEqual(
                publisher_evidence["bundle_artifact_sha256"], artifact_archive_sha
            )
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.build_publish_evidence(
                    provenance_value,
                    bundle_name=bundle_name,
                    bundle_sha=bundle_sha,
                    bundle_artifact_sha256=artifact_archive_sha,
                    recovery_run_id=recovery_run_id,
                    recovery_run_attempt=recovery_attempt,
                    recovery_job_id="33",
                    publisher_workflow_sha="c" * 40,
                    publisher_run_id="44",
                    publisher_run_attempt="1",
                    publisher_job_id="55",
                    publisher_bundle_name=publisher_bundle_name.replace(
                        "-44-1.zip", "-44-2.zip"
                    ),
                    publisher_bundle_artifact_id="66",
                    publisher_bundle_artifact_sha256="e" * 64,
                )
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.build_publish_evidence(
                    provenance_value,
                    bundle_name=bundle_name,
                    bundle_sha=bundle_sha,
                    recovery_run_id=recovery_run_id,
                    recovery_run_attempt=recovery_attempt,
                    recovery_job_id="0",
                )

    def test_provenance_workflows_have_closed_exact_job_identity_predicates(self) -> None:
        workflow_paths = (
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml",
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        )
        for path in workflow_paths:
            text_value = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                self.assertIn('type(row.get("id")) is int', text_value)
                self.assertIn('row.get("id") > 0', text_value)
                self.assertIn('row.get("run_id") ==', text_value)
                self.assertIn('row.get("run_attempt") ==', text_value)

        recovery_workflow = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        for predicate in (
            'source = security.get("head_sha")',
            'and row.get("head_sha") == source',
            'and row["workflow_run"].get("head_sha") == source',
            'failed_source = failed.get("head_sha")',
            're.fullmatch(r"[0-9a-f]{40}", failed_source) is None',
            'row.get("head_sha") == failed_source',
            'failed_deploy_values = (failed_id, failed_attempt, failed_source)',
            'stream.write(f"source_sha={source}\\n")',
            'stream.write(f"failed_deploy_source_sha={failed_source}\\n")',
            'stream.write(f"candidate_slug=gha-{failed_id}-{failed_attempt}-{failed_source[:12]}\\n")',
        ):
            with self.subTest(recovery_source_predicate=predicate):
                self.assertIn(predicate, recovery_workflow)
        self.assertNotIn('failed.get("head_sha") != source', recovery_workflow)
        self.assertNotIn('failed_deploy_source_sha" == "$source_sha"', recovery_workflow)
        recovery_source = "f" * 40
        failed_source = "b" * 40
        self.assertNotEqual(failed_source, recovery_source)
        self.assertEqual(f"gha-38138072763-1-{failed_source[:12]}", "gha-38138072763-1-bbbbbbbbbbbb")

    def test_publisher_self_job_predicate_is_exact_and_in_progress_only(self) -> None:
        text_value = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-publish.yml"
        ).read_text(encoding="utf-8")
        for predicate in (
            'type(row.get("id")) is int',
            'row.get("id") > 0',
            'row.get("run_id") == int(os.environ["PUBLISHER_RUN_ID"])',
            'row.get("run_attempt") == int(os.environ["PUBLISHER_RUN_ATTEMPT"])',
            'row.get("head_sha") == os.environ["PUBLISHER_WORKFLOW_SHA"]',
            'row.get("status") == "in_progress"',
            'row.get("conclusion") is None',
        ):
            with self.subTest(predicate=predicate):
                self.assertIn(predicate, text_value)
        self.assertIn("github.event.workflow_run.status == 'completed'", text_value)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", text_value)
        abort_text = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-abort.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'hashlib.sha256((root / "bundle.zip").read_bytes()).hexdigest()',
            abort_text,
        )
        recover_text = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("-o ServerAliveInterval=5", recover_text)
        self.assertIn("-o ServerAliveCountMax=2", recover_text)

    def test_operator_workflows_bound_api_pages_and_use_exact_selected_rows(self) -> None:
        workflow_paths = (
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml",
        )
        for path in workflow_paths:
            text_value = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                self.assertIn("total_count", text_value)
                self.assertIn("0 <=", text_value)
                self.assertTrue("> 100" in text_value or "<= 100" in text_value)
                self.assertNotIn("next(", text_value)
                self.assertIn("if len(matches) != 1", text_value)
                self.assertIn("matches[0]", text_value)

    def test_security_run_metadata_uses_exact_attempt_endpoint(self) -> None:
        workflow_paths = (
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            REPO_ROOT / ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml",
        )
        for path in workflow_paths:
            text_value = path.read_text(encoding="utf-8")
            with self.subTest(workflow=path.name):
                self.assertIn(
                    "$api/actions/runs/$SECURITY_RUN_ID/attempts/$SECURITY_RUN_ATTEMPT",
                    text_value,
                )
                self.assertIn("0 <=", text_value)
                self.assertTrue("> 100" in text_value or "<= 100" in text_value)

    def test_publisher_outer_artifact_metadata_binds_exact_c_attempt_and_digest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "publisher-artifacts.json"
            name = recovery.publisher_bundle_artifact_name(
                source_sha="a" * 40,
                security_run_id="101",
                security_run_attempt="2",
                producer_run_id="202",
                producer_run_attempt="3",
                publisher_run_id="303",
                publisher_run_attempt="4",
            )
            row = {
                "id": 404,
                "name": name,
                "expired": False,
                "digest": "sha256:" + "e" * 64,
                "workflow_run": {
                    "id": 303,
                    "head_sha": "c" * 40,
                    # GitHub's artifact row may omit run_attempt.  The
                    # authoritative publisher run/attempt is supplied to the
                    # validator separately and must still be accepted.
                },
            }

            def write(rows: list[dict[str, object]]) -> None:
                metadata.write_text(
                    json.dumps({"total_count": len(rows), "artifacts": rows}),
                    encoding="ascii",
                )

            write([row])
            selected = recovery.validate_publisher_artifact_metadata(
                metadata,
                expected_name=name,
                expected_run_id="303",
                expected_run_attempt="4",
                expected_workflow_sha="c" * 40,
            )
            self.assertEqual(selected["publisher_bundle_name"], name)
            self.assertEqual(selected["publisher_bundle_artifact_id"], 404)
            self.assertEqual(selected["publisher_bundle_artifact_sha256"], "e" * 64)

            null_attempt_row = json.loads(json.dumps(row))
            null_attempt_row["workflow_run"]["run_attempt"] = None
            write([null_attempt_row])
            self.assertEqual(
                recovery.validate_publisher_artifact_metadata(
                    metadata,
                    expected_name=name,
                    expected_run_id="303",
                    expected_run_attempt="4",
                    expected_workflow_sha="c" * 40,
                )["publisher_bundle_artifact_id"],
                404,
            )

            for field, value in (
                ("id", 0),
                ("name", name.replace("-303-4.zip", "-303-5.zip")),
                ("expired", True),
                ("digest", "sha256:invalid"),
            ):
                mutated = json.loads(json.dumps(row))
                mutated[field] = value
                write([mutated])
                with self.subTest(field=field), self.assertRaises(
                    recovery.RecoveryBootstrapError
                ):
                    recovery.validate_publisher_artifact_metadata(
                        metadata,
                        expected_name=name,
                        expected_run_id="303",
                        expected_run_attempt="4",
                        expected_workflow_sha="c" * 40,
                    )

            for field, value in (
                ("workflow_run", {"id": 304, "head_sha": "c" * 40}),
                (
                    "workflow_run",
                    {"id": 303, "head_sha": "d" * 40, "run_attempt": 4},
                ),
                (
                    "workflow_run",
                    {"id": 303, "head_sha": "c" * 40, "run_attempt": 5},
                ),
            ):
                mutated = json.loads(json.dumps(row))
                mutated[field] = value
                write([mutated])
                with self.subTest(workflow_field=repr(value)), self.assertRaises(
                    recovery.RecoveryBootstrapError
                ):
                    recovery.validate_publisher_artifact_metadata(
                        metadata,
                        expected_name=name,
                        expected_run_id="303",
                        expected_run_attempt="4",
                        expected_workflow_sha="c" * 40,
                    )

            write([row, row])
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.validate_publisher_artifact_metadata(
                    metadata,
                    expected_name=name,
                    expected_run_id="303",
                    expected_run_attempt="4",
                    expected_workflow_sha="c" * 40,
                )

    def test_publisher_artifact_run_identity_rejects_boolean_or_noninteger_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory) / "publisher-artifacts.json"

            def name(attempt: str) -> str:
                return recovery.publisher_bundle_artifact_name(
                    source_sha="a" * 40,
                    security_run_id="101",
                    security_run_attempt="2",
                    producer_run_id="202",
                    producer_run_attempt="3",
                    publisher_run_id="1",
                    publisher_run_attempt=attempt,
                )

            def write(rows: list[object]) -> None:
                metadata.write_text(
                    json.dumps({"total_count": len(rows), "artifacts": rows}),
                    encoding="ascii",
                )

            exact_name = name("1")
            exact_row = {
                "id": 404,
                "name": exact_name,
                "expired": False,
                "digest": "sha256:" + "e" * 64,
                "workflow_run": {
                    "id": 1,
                    "head_sha": "c" * 40,
                    "run_attempt": 1,
                },
            }
            write([exact_row])
            selected = recovery.validate_publisher_artifact_metadata(
                metadata,
                expected_name=exact_name,
                expected_run_id="1",
                expected_run_attempt="1",
                expected_workflow_sha="c" * 40,
            )
            self.assertEqual(selected["publisher_bundle_artifact_id"], 404)

            null_attempt_row = json.loads(json.dumps(exact_row))
            null_attempt_row["workflow_run"]["run_attempt"] = None
            write([null_attempt_row])
            self.assertEqual(
                recovery.validate_publisher_artifact_metadata(
                    metadata,
                    expected_name=exact_name,
                    expected_run_id="1",
                    expected_run_attempt="1",
                    expected_workflow_sha="c" * 40,
                )["publisher_bundle_artifact_id"],
                404,
            )

            for field, invalid_value in (
                ("id", True),
                ("id", "1"),
                ("id", 1.0),
                ("run_attempt", True),
                ("run_attempt", "1"),
                ("run_attempt", 1.0),
            ):
                with self.subTest(exact_field=field, value=repr(invalid_value)):
                    row = json.loads(json.dumps(exact_row))
                    row["workflow_run"][field] = invalid_value
                    write([row])
                    with self.assertRaises(recovery.RecoveryBootstrapError):
                        recovery.validate_publisher_artifact_metadata(
                            metadata,
                            expected_name=exact_name,
                            expected_run_id="1",
                            expected_run_attempt="1",
                            expected_workflow_sha="c" * 40,
                        )

            stale_name = name("1")
            expected_name = name("2")
            valid_stale_row = {
                "id": 405,
                "name": stale_name,
                "expired": False,
                "digest": "sha256:" + "f" * 64,
                "workflow_run": {
                    "id": 1,
                    "head_sha": "c" * 40,
                    "run_attempt": 1,
                },
            }
            write([valid_stale_row])
            with self.assertRaises(recovery.RecoveryArtifactMetadataPending):
                recovery.validate_publisher_artifact_metadata(
                    metadata,
                    expected_name=expected_name,
                    expected_run_id="1",
                    expected_run_attempt="2",
                    expected_workflow_sha="c" * 40,
                )

            for location, field, invalid_value in (
                ("workflow_run", "id", True),
                ("workflow_run", "id", "1"),
                ("workflow_run", "run_attempt", True),
                ("workflow_run", "run_attempt", "1"),
                ("row", "id", False),
                ("row", "id", "405"),
                ("row", "expired", True),
                ("row", "digest", "sha256:invalid"),
            ):
                with self.subTest(
                    stale_location=location,
                    field=field,
                    value=repr(invalid_value),
                ):
                    stale_row = json.loads(json.dumps(valid_stale_row))
                    target = (
                        stale_row["workflow_run"] if location == "workflow_run" else stale_row
                    )
                    target[field] = invalid_value
                    write([stale_row])
                    try:
                        recovery.validate_publisher_artifact_metadata(
                            metadata,
                            expected_name=expected_name,
                            expected_run_id="1",
                            expected_run_attempt="2",
                            expected_workflow_sha="c" * 40,
                        )
                    except recovery.RecoveryBootstrapError as exc:
                        self.assertIs(type(exc), recovery.RecoveryBootstrapError)
                    else:
                        self.fail("malformed stale-attempt identity was not rejected")

    def test_publisher_artifact_visibility_wait_is_bounded_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = root / "publisher-artifacts.json"
            github_output = root / "github-output.txt"
            name = recovery.publisher_bundle_artifact_name(
                source_sha="a" * 40,
                security_run_id="101",
                security_run_attempt="2",
                producer_run_id="202",
                producer_run_attempt="3",
                publisher_run_id="303",
                publisher_run_attempt="4",
            )
            row = {
                "id": 404,
                "name": name,
                "expired": False,
                "digest": "sha256:" + "e" * 64,
                "workflow_run": {"id": 303, "head_sha": "c" * 40},
            }

            def invoke(payload: object, *, attempt: int) -> tuple[int, str]:
                if isinstance(payload, str):
                    metadata.write_text(payload, encoding="ascii")
                else:
                    metadata.write_text(json.dumps(payload), encoding="ascii")
                github_output.unlink(missing_ok=True)
                stderr = io.StringIO()
                with mock.patch("sys.stderr", new=stderr):
                    status = recovery.main(
                        [
                            "publisher-artifact",
                            "--metadata",
                            str(metadata),
                            "--artifact-name",
                            name,
                            "--publisher-run-id",
                            "303",
                            "--publisher-run-attempt",
                            "4",
                            "--publisher-workflow-sha",
                            "c" * 40,
                            "--github-output",
                            str(github_output),
                            "--metadata-poll-attempt",
                            str(attempt),
                            "--metadata-poll-max-attempts",
                            str(recovery.PUBLISHER_ARTIFACT_METADATA_MAX_ATTEMPTS),
                        ]
                    )
                return status, stderr.getvalue()

            def page(rows: list[object]) -> dict[str, object]:
                return {"total_count": len(rows), "artifacts": rows}

            status, stderr = invoke(page([]), attempt=1)
            self.assertEqual(status, 3)
            self.assertIn("RECOVERY_BOOTSTRAP_WAIT", stderr)
            self.assertFalse(github_output.exists())

            status, stderr = invoke(page([row]), attempt=2)
            self.assertEqual(status, 0)
            self.assertEqual(stderr, "")
            self.assertIn("publisher_bundle_artifact_id=404", github_output.read_text())
            self.assertIn("publisher_bundle_artifact_sha256=" + "e" * 64, github_output.read_text())

            status, stderr = invoke(page([]), attempt=recovery.PUBLISHER_ARTIFACT_METADATA_MAX_ATTEMPTS)
            self.assertEqual(status, 2)
            self.assertIn("metadata_not_visible_within_poll_limit", stderr)
            self.assertNotIn("RECOVERY_BOOTSTRAP_WAIT", stderr)
            self.assertFalse(github_output.exists())

            invalid_rows: list[tuple[str, list[object]]] = []
            wrong_name = json.loads(json.dumps(row))
            wrong_name["name"] = name.replace("-303-4.zip", "-303-5.zip")
            invalid_rows.append(("wrong_name", [wrong_name]))
            for field, value in (
                ("id", 0),
                ("expired", True),
                ("digest", "sha256:invalid"),
                ("workflow_run", {"id": 304, "head_sha": "c" * 40}),
                ("workflow_run", {"id": 303, "head_sha": "d" * 40}),
                (
                    "workflow_run",
                    {"id": 303, "head_sha": "c" * 40, "run_attempt": 5},
                ),
            ):
                invalid = json.loads(json.dumps(row))
                invalid[field] = value
                invalid_rows.append((f"{field}:{value!r}", [invalid]))
            invalid_rows.extend(
                (
                    ("duplicate", [row, row]),
                    ("malformed_row", [None]),
                )
            )
            invalid_pages: list[tuple[str, object]] = [
                (name, page(rows)) for name, rows in invalid_rows
            ]
            invalid_pages.extend(
                (
                    ("incomplete_page", {"total_count": 1, "artifacts": []}),
                    ("invalid_json", "{"),
                )
            )
            for label, invalid_page in invalid_pages:
                with self.subTest(case=label):
                    status, stderr = invoke(invalid_page, attempt=1)
                    self.assertEqual(status, 2)
                    self.assertNotIn("RECOVERY_BOOTSTRAP_WAIT", stderr)

            workflow = (
                REPO_ROOT
                / ".github/workflows/platform-production-recovery-bootstrap-publish.yml"
            ).read_text(encoding="utf-8")
            start = workflow.index("- name: Fetch exact C bundle artifact metadata")
            end = workflow.index("- name: Build closed publisher evidence after C upload", start)
            metadata_step = workflow[start:end]
            self.assertIn("poll_max_attempts=6", metadata_step)
            self.assertIn("sleep 2", metadata_step)
            self.assertIn("--fail-with-body", metadata_step)
            self.assertNotIn("--retry", metadata_step)
            self.assertIn('if [[ "$status" -ne 3 ]]; then', metadata_step)

    def test_publisher_artifact_visibility_workflow_polls_only_valid_empty_pages(self) -> None:
        workflow = (
            REPO_ROOT
            / ".github/workflows/platform-production-recovery-bootstrap-publish.yml"
        ).read_text(encoding="utf-8")
        lines = workflow.splitlines()
        step_start = lines.index("      - name: Fetch exact C bundle artifact metadata")
        run_line = next(
            index
            for index in range(step_start, len(lines))
            if lines[index] == "        run: |"
        )
        script_lines: list[str] = []
        for line in lines[run_line + 1 :]:
            if line and not line.startswith("          "):
                break
            script_lines.append(line[10:] if line else "")
        publisher_step = textwrap.dedent("\n".join(script_lines))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trusted_tools = root / "trusted-source/platform/tools"
            trusted_tools.mkdir(parents=True)
            for filename in (
                "platform_recovery_bootstrap.py",
                "platform_release_systemd_state.py",
                "platform_release_transaction.py",
            ):
                shutil.copyfile(TOOLS / filename, trusted_tools / filename)

            bin_dir = root / "bin"
            bin_dir.mkdir()
            fake_curl = bin_dir / "curl"
            fake_curl.write_text(
                "#!/bin/bash\n"
                "set -euo pipefail\n"
                "count=0\n"
                "if [[ -f $CURL_COUNT_FILE ]]; then count=$(<\"$CURL_COUNT_FILE\"); fi\n"
                "count=$((count + 1))\n"
                "printf '%s' \"$count\" > \"$CURL_COUNT_FILE\"\n"
                "output=''\n"
                "has_fail_with_body=0\n"
                "while (($#)); do\n"
                "  if [[ $1 == --output ]]; then output=$2; shift 2; continue; fi\n"
                "  if [[ $1 == --fail-with-body ]]; then has_fail_with_body=1; fi\n"
                "  shift\n"
                "done\n"
                "[[ $has_fail_with_body == 1 ]] || exit 64\n"
                "if [[ ${CURL_STATUS:-0} != 0 ]]; then exit \"$CURL_STATUS\"; fi\n"
                "cp \"$CURL_RESPONSE_DIR/$count.json\" \"$output\"\n",
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            fake_sleep = bin_dir / "sleep"
            fake_sleep.write_text(
                "#!/bin/bash\nset -euo pipefail\nprintf '%s\\n' \"$*\" >> \"$SLEEP_LOG\"\n",
                encoding="utf-8",
            )
            fake_sleep.chmod(0o755)

            name = recovery.publisher_bundle_artifact_name(
                source_sha="a" * 40,
                security_run_id="101",
                security_run_attempt="2",
                producer_run_id="202",
                producer_run_attempt="3",
                publisher_run_id="303",
                publisher_run_attempt="4",
            )
            row = {
                "id": 404,
                "name": name,
                "expired": False,
                "digest": "sha256:" + "e" * 64,
                "workflow_run": {"id": 303, "head_sha": "c" * 40},
            }

            def page(rows: list[object]) -> dict[str, object]:
                return {"total_count": len(rows), "artifacts": rows}

            def run_step(
                responses: list[object], *, curl_status: int = 0
            ) -> tuple[subprocess.CompletedProcess[str], int, list[str], str]:
                runner_temp = root / "runner-temp"
                metadata_dir = runner_temp / "platform-recovery-publisher"
                metadata_dir.mkdir(parents=True, exist_ok=True)
                response_dir = root / "responses"
                response_dir.mkdir(exist_ok=True)
                for previous in response_dir.iterdir():
                    previous.unlink()
                for index, response in enumerate(responses, start=1):
                    payload = response if isinstance(response, str) else json.dumps(response)
                    (response_dir / f"{index}.json").write_text(payload, encoding="ascii")
                count_file = root / "curl-count"
                count_file.unlink(missing_ok=True)
                sleep_log = root / "sleep-log"
                sleep_log.unlink(missing_ok=True)
                github_output = root / "github-output"
                github_output.unlink(missing_ok=True)
                github_output.touch(mode=0o600)
                env = os.environ.copy()
                env.update(
                    {
                        "PATH": f"{bin_dir}:/usr/bin:/bin",
                        "RUNNER_TEMP": str(runner_temp),
                        "GITHUB_API_URL": "https://api.example.invalid",
                        "REPOSITORY": "StrayForest/old_sparky",
                        "GH_TOKEN": "test-token",
                        "PUBLISHER_RUN_ID": "303",
                        "PUBLISHER_RUN_ATTEMPT": "4",
                        "PUBLISHER_WORKFLOW_SHA": "c" * 40,
                        "PUBLISHER_BUNDLE_NAME": name,
                        "GITHUB_OUTPUT": str(github_output),
                        "CURL_RESPONSE_DIR": str(response_dir),
                        "CURL_COUNT_FILE": str(count_file),
                        "SLEEP_LOG": str(sleep_log),
                        "CURL_STATUS": str(curl_status),
                    }
                )
                result = subprocess.run(
                    ["/bin/bash", "-c", publisher_step],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                count = int(count_file.read_text(encoding="ascii")) if count_file.exists() else 0
                sleeps = (
                    sleep_log.read_text(encoding="ascii").splitlines()
                    if sleep_log.exists()
                    else []
                )
                return result, count, sleeps, github_output.read_text(encoding="ascii")

            result, calls, sleeps, output = run_step([page([]), page([row])])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((calls, sleeps), (2, ["2"]))
            self.assertIn("publisher_bundle_artifact_id=404", output)
            self.assertIn("publisher_bundle_artifact_sha256=" + "e" * 64, output)

            result, calls, sleeps, output = run_step(
                [page([]) for _ in range(recovery.PUBLISHER_ARTIFACT_METADATA_MAX_ATTEMPTS)]
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(calls, recovery.PUBLISHER_ARTIFACT_METADATA_MAX_ATTEMPTS)
            self.assertEqual(sleeps, ["2"] * (calls - 1))
            self.assertEqual(output, "")
            self.assertIn("metadata_not_visible_within_poll_limit", result.stderr)

            invalid_pages: list[tuple[str, object]] = []
            wrong_name = json.loads(json.dumps(row))
            wrong_name["name"] = name.replace("-303-4.zip", "-303-5.zip")
            invalid_pages.append(("wrong_name", page([wrong_name])))
            wrong_run = json.loads(json.dumps(row))
            wrong_run["workflow_run"]["id"] = 304
            invalid_pages.append(("wrong_run", page([wrong_run])))
            wrong_sha = json.loads(json.dumps(row))
            wrong_sha["workflow_run"]["head_sha"] = "d" * 40
            invalid_pages.append(("wrong_sha", page([wrong_sha])))
            invalid_pages.extend(
                (
                    ("malformed_json", "{"),
                    ("malformed_page", {"total_count": 1, "artifacts": []}),
                    ("duplicate", page([row, row])),
                )
            )
            for label, payload in invalid_pages:
                with self.subTest(immediate_rejection=label):
                    result, calls, sleeps, output = run_step([payload])
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertEqual((calls, sleeps, output), (1, [], ""))
                    self.assertNotIn("RECOVERY_BOOTSTRAP_WAIT", result.stderr)

            for label, curl_status in (("api_or_auth", 22), ("network", 28)):
                with self.subTest(immediate_transport_failure=label):
                    result, calls, sleeps, output = run_step(
                        [], curl_status=curl_status
                    )
                    self.assertEqual(result.returncode, curl_status, result.stderr)
                    self.assertEqual((calls, sleeps, output), (1, [], ""))
                    self.assertNotIn("RECOVERY_BOOTSTRAP_WAIT", result.stderr)

    def test_completed_publisher_event_identity_is_exact_and_rerun_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            metadata = Path(directory)
            repository = "StrayForest/old_sparky"
            source_sha = "a" * 40
            producer_sha = "b" * 40
            publisher_sha = "c" * 40
            route_digest = "d" * 64
            bundle_digest = "e" * 64
            producer_id, producer_attempt = 200, 3
            security_id, security_attempt = 100, 2

            def fixture(producer_run: int, producer_try: int) -> dict[str, object]:
                bundle_name = (
                    f"platform-recovery-bootstrap-{source_sha}-{security_id}-"
                    f"{security_attempt}-{producer_run}-{producer_try}.zip"
                )
                return {
                    "producer-run.json": {
                        "id": producer_run,
                        "run_attempt": producer_try,
                        "head_sha": producer_sha,
                        "head_branch": "dev",
                        "event": "workflow_run",
                        "status": "completed",
                        "conclusion": "success",
                        "name": "Platform production recovery bootstrap build",
                        "path": ".github/workflows/platform-production-recovery-bootstrap-build.yml",
                        "repository": {"full_name": repository},
                    },
                    "producer-jobs.json": {
                        "total_count": 1,
                        "jobs": [{
                            "id": producer_run + 1,
                            "name": "Build retained-release recovery bootstrap evidence",
                            "run_id": producer_run,
                            "run_attempt": producer_try,
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": producer_sha,
                        }],
                    },
                    "producer-artifacts.json": {
                        "total_count": 1,
                        "artifacts": [{
                            "id": producer_run + 2,
                            "name": bundle_name,
                            "expired": False,
                            "digest": f"sha256:{bundle_digest}",
                            "workflow_run": {
                                "id": producer_run,
                                "run_attempt": producer_try,
                                "head_sha": producer_sha,
                                "repository": {"full_name": repository},
                            },
                        }],
                    },
                    "security-run.json": {
                        "id": security_id,
                        "run_attempt": security_attempt,
                        "head_sha": source_sha,
                        "head_branch": "dev",
                        "event": "push",
                        "status": "completed",
                        "conclusion": "success",
                        "name": "Platform security and build",
                        "path": ".github/workflows/platform-security.yml",
                        "repository": {"full_name": repository},
                    },
                    "security-jobs.json": {
                        "total_count": 1,
                        "jobs": [{
                            "id": 110,
                            "name": "Verification contract",
                            "run_id": security_id,
                            "run_attempt": security_attempt,
                            "status": "completed",
                            "conclusion": "success",
                            "head_sha": source_sha,
                        }],
                    },
                    "security-artifacts.json": {
                        "total_count": 1,
                        "artifacts": [{
                            "id": 120,
                            "name": f"platform-ci-route-{security_id}-{security_attempt}",
                            "expired": False,
                            "digest": f"sha256:{route_digest}",
                            "workflow_run": {
                                "id": security_id,
                                "run_attempt": security_attempt,
                                "head_sha": source_sha,
                                "repository": {"full_name": repository},
                            },
                        }],
                    },
                }

            def write(value: dict[str, object]) -> None:
                for name, payload in value.items():
                    (metadata / name).write_text(json.dumps(payload), encoding="ascii")

            value = fixture(producer_id, producer_attempt)
            write(value)
            selected = recovery.select_publisher_bundle_metadata(
                metadata,
                repository=repository,
                producer_run_id=str(producer_id),
                producer_run_attempt=str(producer_attempt),
                producer_workflow="Platform production recovery bootstrap build",
                producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
            )
            self.assertEqual(selected["producer_job_id"], producer_id + 1)
            self.assertEqual(selected["bundle_artifact_id"], producer_id + 2)
            null_attempt = json.loads(json.dumps(value))
            null_attempt["producer-artifacts.json"]["artifacts"][0]["workflow_run"][
                "run_attempt"
            ] = None
            write(null_attempt)
            self.assertEqual(
                recovery.select_publisher_bundle_metadata(
                    metadata,
                    repository=repository,
                    producer_run_id=str(producer_id),
                    producer_run_attempt=str(producer_attempt),
                    producer_workflow="Platform production recovery bootstrap build",
                    producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                )["bundle_artifact_id"],
                producer_id + 2,
            )
            malformed_attempt = json.loads(json.dumps(value))
            malformed_attempt["producer-artifacts.json"]["artifacts"][0]["workflow_run"][
                "run_attempt"
            ] = True
            write(malformed_attempt)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.select_publisher_bundle_metadata(
                    metadata,
                    repository=repository,
                    producer_run_id=str(producer_id),
                    producer_run_attempt=str(producer_attempt),
                    producer_workflow="Platform production recovery bootstrap build",
                    producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                )
            write(value)
            over_100 = json.loads(json.dumps(value))
            producer_jobs = over_100["producer-jobs.json"]["jobs"]
            producer_jobs.extend(
                {
                    "id": producer_id + 100 + index,
                    "name": "unrelated producer job",
                    "run_id": producer_id,
                    "run_attempt": producer_attempt,
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": producer_sha,
                }
                for index in range(100)
            )
            over_100["producer-jobs.json"]["total_count"] = 101
            write(over_100)
            with self.assertRaises(recovery.RecoveryBootstrapError):
                recovery.select_publisher_bundle_metadata(
                    metadata,
                    repository=repository,
                    producer_run_id=str(producer_id),
                    producer_run_attempt=str(producer_attempt),
                    producer_workflow="Platform production recovery bootstrap build",
                    producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                )
            write(value)
            result = recovery.validate_publisher_metadata(
                metadata,
                repository=repository,
                producer_run_id=str(producer_id),
                producer_run_attempt=str(producer_attempt),
                producer_workflow="Platform production recovery bootstrap build",
                producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                security_workflow="Platform security and build",
                security_workflow_path=".github/workflows/platform-security.yml",
                security_job="Verification contract",
                publisher_workflow_sha=publisher_sha,
                publisher_run_id="300",
                publisher_run_attempt="1",
                publisher_job_id="301",
                github_ref="refs/heads/dev",
            )
            self.assertEqual(result["publisher_workflow_sha"], publisher_sha)
            self.assertEqual(result["producer_workflow_sha"], producer_sha)

            for field, bad_value in (
                ("status", "in_progress"),
                ("event", "push"),
                ("head_sha", source_sha),
                ("conclusion", "failure"),
            ):
                mutated = json.loads(json.dumps(value))
                mutated["producer-run.json"][field] = bad_value
                write(mutated)
                with self.subTest(field=field), self.assertRaises(recovery.RecoveryBootstrapError):
                    recovery.select_publisher_bundle_metadata(
                        metadata,
                        repository=repository,
                        producer_run_id=str(producer_id),
                        producer_run_attempt=str(producer_attempt),
                        producer_workflow="Platform production recovery bootstrap build",
                        producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                    )
            rerun = fixture(201, 4)
            write(rerun)
            rerun_result = recovery.validate_publisher_metadata(
                metadata,
                repository=repository,
                producer_run_id="201",
                producer_run_attempt="4",
                producer_workflow="Platform production recovery bootstrap build",
                producer_workflow_path=".github/workflows/platform-production-recovery-bootstrap-build.yml",
                security_workflow="Platform security and build",
                security_workflow_path=".github/workflows/platform-security.yml",
                security_job="Verification contract",
                publisher_workflow_sha=publisher_sha,
                publisher_run_id="302",
                publisher_run_attempt="2",
                publisher_job_id="303",
                github_ref="refs/heads/dev",
            )
            self.assertEqual(rerun_result["producer_run_id"], "201")
            self.assertEqual(rerun_result["producer_run_attempt"], "4")

    def _assert_p12_sidecar_disposition_contract(self) -> None:
        def fake_validator(raw: bytes, app: Path) -> dict[str, object]:
            value = sidecar_disposition._validate_sidecar(raw, app)
            for field, path_key in (("current_before_identity", "current_before"),
                                    ("previous_before_identity", "previous_before")):
                info = Path(value[path_key]).stat()
                value[field] = {"dev": info.st_dev, "ino": info.st_ino}
            return value

        def fake_runpy(_path: str) -> dict[str, object]:
            return {"_helper_digests": lambda _release: {"fixture-helper": "a" * 64}}

        recovery_run_id, recovery_attempt = "900001", "2"
        failed_marker = sidecar_disposition._marker(
            "failed", "recovery_run_identity", "bad\nrun id", "1 trailing", None
        )
        self.assertEqual(failed_marker["recovery_run_id"], "unavailable")
        self.assertEqual(failed_marker["recovery_run_attempt"], "unavailable")
        self.assertEqual(
            sidecar_disposition._marker("failed", "raw failure text", "900001", "1", None)["reason"],
            "state_unavailable",
        )

        def context(app: Path, expected: dict[str, str]):
            digest = expected["sidecar_sha256"]
            return (
                mock.patch.object(sidecar_disposition, "SIDECAR_SHA256", digest),
                mock.patch("runpy.run_path", side_effect=fake_runpy),
            )

        def tree_snapshot(root: Path) -> dict[Path, tuple[object, ...]]:
            snapshot: dict[Path, tuple[object, ...]] = {}
            for path in root.rglob("*"):
                info = path.lstat()
                payload = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
                snapshot[path.relative_to(root)] = (
                    info.st_mode, info.st_uid, info.st_gid, info.st_dev, info.st_ino,
                    info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns, payload,
                )
            return snapshot

        with tempfile.TemporaryDirectory() as temp_dir:
            app, raw, expected, _helpers = self._p12_sidecar_fixture(Path(temp_dir))

            def healthy(_app: Path) -> dict[str, bool]:
                return {"healthy": True}

            def open_evidence(_app: Path) -> dict[str, str]:
                return {"status": "opened"}

            with context(app, expected)[0], context(app, expected)[1]:
                checked = sidecar_disposition.inspect_p12_sidecar(
                    app, recovery_run_id, recovery_attempt, host_probe=healthy,
                    evidence_probe=open_evidence, sidecar_validator=fake_validator,
                    expected=expected,
                )
                self.assertEqual(checked["status"], "checked")
                self.assertEqual(checked["write_performed"], "false")
                archived = sidecar_disposition.retire_p12_sidecar(
                    app, recovery_run_id, recovery_attempt, host_probe=healthy,
                    evidence_probe=open_evidence, sidecar_validator=fake_validator,
                    expected=expected,
                )
                self.assertEqual(archived["status"], "archived")
                self.assertEqual(archived["write_performed"], "true")
                archive = app / sidecar_disposition.ARCHIVE_ROOT / sidecar_disposition.INSTALL_OPERATION_ID / "systemd-state.json"
                disposition = archive.with_name("disposition.json")
                self.assertEqual(archive.read_bytes(), raw)
                self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
                record = json.loads(disposition.read_bytes())
                self.assertEqual(record["sidecar_sha256"], expected["sidecar_sha256"])
                self.assertEqual(record["install_operation_id"], sidecar_disposition.INSTALL_OPERATION_ID)
                self.assertEqual(record["gate_operation_id"], sidecar_disposition.GATE_OPERATION_ID)
                self.assertFalse((app / "shared" / ".release-systemd-state.json").exists())
                replay = sidecar_disposition.retire_p12_sidecar(
                    app, recovery_run_id, recovery_attempt, host_probe=healthy,
                    evidence_probe=open_evidence, sidecar_validator=fake_validator,
                    expected=expected,
                )
                self.assertEqual(replay["status"], "already_archived")
                self.assertEqual(replay["write_performed"], "false")
                self.assertEqual(replay["disposition_sha256"], archived["disposition_sha256"])
                with self.assertRaises(sidecar_disposition.DispositionError):
                    sidecar_disposition.retire_p12_sidecar(
                        app, "900002", recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=expected,
                    )
                with self.assertRaises(sidecar_disposition.DispositionError):
                    sidecar_disposition.retire_p12_sidecar(
                        app, recovery_run_id, "1", host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=expected,
                    )
                archive.rename(archive.with_name("saved-original-inode.json"))
                archive.write_bytes(raw)
                os.chmod(archive, 0o600)
                os.chown(archive, 0, 0)
                with self.assertRaises(sidecar_disposition.DispositionError):
                    sidecar_disposition.retire_p12_sidecar(
                        app, recovery_run_id, recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=expected,
                    )
                disposition.write_bytes(b"changed disposition")
                with self.assertRaises(sidecar_disposition.DispositionError):
                    sidecar_disposition.retire_p12_sidecar(
                        app, recovery_run_id, recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=expected,
                    )

            def no_write_case(label: str, mutate, *, health=healthy, evidence=open_evidence) -> None:
                with self.subTest(p12_disposition_rejection=label), tempfile.TemporaryDirectory() as case_dir:
                    case_app, _case_raw, case_expected, _case_helpers = self._p12_sidecar_fixture(Path(case_dir))
                    with context(case_app, case_expected)[0], context(case_app, case_expected)[1]:
                        mutate(case_app, case_expected)
                        before = tree_snapshot(case_app)
                        with self.assertRaises(sidecar_disposition.DispositionError):
                            sidecar_disposition.retire_p12_sidecar(
                                case_app, recovery_run_id, recovery_attempt, host_probe=health,
                                evidence_probe=evidence, sidecar_validator=fake_validator,
                                expected=case_expected,
                            )
                        after = tree_snapshot(case_app)
                        self.assertEqual(after, before)

            no_write_case("sidecar_digest", lambda app, _expected: (app / "shared" / ".release-systemd-state.json").write_bytes(b"changed"))
            no_write_case("sidecar_mode", lambda app, _expected: os.chmod(app / "shared" / ".release-systemd-state.json", 0o640))
            def replace_with_symlink(app: Path, _expected: dict[str, str]) -> None:
                path = app / "shared" / ".release-systemd-state.json"
                target = app / "shared" / "saved-sidecar.json"
                path.rename(target)
                path.symlink_to(target.name)
            no_write_case("sidecar_symlink", replace_with_symlink)
            no_write_case(
                "sidecar_hardlink",
                lambda app, _expected: os.link(
                    app / "shared" / ".release-systemd-state.json",
                    app / "shared" / "second-link.json",
                ),
            )
            no_write_case("wrong_current", lambda app, _expected: ((app / "current").unlink(), (app / "current").symlink_to(Path("releases") / sidecar_disposition.BASELINE_RELEASE_SLUG)))
            no_write_case("active_operation", lambda app, _expected: (app / "shared" / ".release-operation.json").write_text("{}"))
            no_write_case("active_quiesce", lambda app, _expected: (app / "shared" / ".release-quiesce.json").write_text("{}"))
            no_write_case("legacy_transaction", lambda app, _expected: (app / "shared" / ".release-transaction.json").write_text("{}"))
            no_write_case("active_migration_state", lambda app, _expected: (app / "shared" / ".migration-state.json").write_text("{}"))
            no_write_case("active_gate_reclose", lambda app, _expected: (app / "shared" / ".release-public-gate-reclose.json").write_text("{}"))
            no_write_case("migration_pending", lambda app, _expected: (app / "shared" / ".migration-pending.json").write_text("{}"))
            no_write_case("health_failure", lambda _app, _expected: None, health=lambda _app: {"healthy": False})
            no_write_case(
                "proof_failure", lambda _app, _expected: None,
                evidence=lambda _app: (_ for _ in ()).throw(sidecar_disposition.DispositionError("proof")),
            )
            no_write_case(
                "wrong_install_id", lambda _app, expected: expected.update(install_operation_id="0" * 32)
            )
            def archive_collision(app: Path, _expected: dict[str, str]) -> None:
                archive_dir = app / sidecar_disposition.ARCHIVE_ROOT / sidecar_disposition.INSTALL_OPERATION_ID
                for directory in (
                    app / "shared" / "recovery-dispositions",
                    app / "shared" / "recovery-dispositions" / "systemd-sidecars",
                    archive_dir,
                ):
                    directory.mkdir(mode=0o700, exist_ok=True)
                    os.chmod(directory, 0o700)
                    os.chown(directory, 0, 0)
                archive = archive_dir / "systemd-state.json"
                archive.write_bytes(b"foreign archive")
                os.chmod(archive, 0o600)
                os.chown(archive, 0, 0)
            no_write_case("archive_collision", archive_collision)

            def disposition_collision(app: Path, _expected: dict[str, str]) -> None:
                archive_dir = app / sidecar_disposition.ARCHIVE_ROOT / sidecar_disposition.INSTALL_OPERATION_ID
                archive_dir.mkdir(mode=0o700, parents=True)
                os.chmod(archive_dir, 0o700)
                os.chown(archive_dir, 0, 0)
                record = archive_dir / "disposition.json"
                record.write_bytes(b"foreign disposition")
                os.chmod(record, 0o600)
                os.chown(record, 0, 0)
            no_write_case("disposition_collision", disposition_collision)

            def unsafe_archive_parent(app: Path, _expected: dict[str, str]) -> None:
                parent = app / "shared" / "recovery-dispositions"
                parent.mkdir(mode=0o700)
                os.chmod(parent, 0o750)
                os.chown(parent, 0, 0)
            no_write_case("unsafe_archive_parent", unsafe_archive_parent)

            with tempfile.TemporaryDirectory() as bad_id_dir:
                bad_app, _bad_raw, bad_expected, _helpers = self._p12_sidecar_fixture(
                    Path(bad_id_dir), bad_operation_id=True
                )
                with context(bad_app, bad_expected)[0], context(bad_app, bad_expected)[1]:
                    before = (bad_app / "shared" / ".release-systemd-state.json").read_bytes()
                    with self.assertRaises(sidecar_disposition.DispositionError):
                        sidecar_disposition.inspect_p12_sidecar(
                            bad_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                            evidence_probe=open_evidence, sidecar_validator=fake_validator,
                            expected=bad_expected,
                        )
                    self.assertEqual((bad_app / "shared" / ".release-systemd-state.json").read_bytes(), before)

            with tempfile.TemporaryDirectory() as interrupted_dir:
                interrupted_app, interrupted_raw, interrupted_expected, _helpers = self._p12_sidecar_fixture(
                    Path(interrupted_dir)
                )
                with context(interrupted_app, interrupted_expected)[0], context(interrupted_app, interrupted_expected)[1]:
                    with mock.patch.object(
                        sidecar_disposition, "_write_durable",
                        side_effect=sidecar_disposition.DispositionError("synthetic receipt-write interruption"),
                    ):
                        with self.assertRaises(sidecar_disposition.DispositionError) as failure:
                            sidecar_disposition.retire_p12_sidecar(
                                interrupted_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                                evidence_probe=open_evidence, sidecar_validator=fake_validator,
                                expected=interrupted_expected,
                            )
                    self.assertEqual(failure.exception.write_performed, "true")
                    interrupted_archive = (
                        interrupted_app / sidecar_disposition.ARCHIVE_ROOT
                        / sidecar_disposition.INSTALL_OPERATION_ID / "systemd-state.json"
                    )
                    interrupted_receipt = interrupted_archive.with_name("disposition.json")
                    self.assertEqual(interrupted_archive.read_bytes(), interrupted_raw)
                    self.assertFalse(interrupted_receipt.exists())
                    resumed = sidecar_disposition.retire_p12_sidecar(
                        interrupted_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=interrupted_expected,
                    )
                    self.assertEqual(resumed["status"], "archived")
                    self.assertEqual(resumed["write_performed"], "true")
                    self.assertEqual(interrupted_archive.read_bytes(), interrupted_raw)
                    self.assertTrue(interrupted_receipt.is_file())

            with tempfile.TemporaryDirectory() as write_error_dir:
                error_app, error_raw, error_expected, _error_helpers = self._p12_sidecar_fixture(
                    Path(write_error_dir)
                )
                original_write = os.write
                write_calls = [0]

                def partial_then_error(fd: int, data: memoryview) -> int:
                    if write_calls[0] == 0:
                        write_calls[0] += 1
                        return original_write(fd, data[:1])
                    raise OSError("synthetic disposition write failure")

                with context(error_app, error_expected)[0], context(error_app, error_expected)[1]:
                    with mock.patch.object(
                        sidecar_disposition.os, "write",
                        side_effect=partial_then_error,
                    ):
                        with self.assertRaises(sidecar_disposition.DispositionError) as failure:
                            sidecar_disposition.retire_p12_sidecar(
                                error_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                                evidence_probe=open_evidence, sidecar_validator=fake_validator,
                                expected=error_expected,
                            )
                    self.assertEqual(failure.exception.reason, "disposition_write")
                    self.assertEqual(failure.exception.write_performed, "true")
                    error_archive = (
                        error_app / sidecar_disposition.ARCHIVE_ROOT
                        / sidecar_disposition.INSTALL_OPERATION_ID / "systemd-state.json"
                    )
                    self.assertEqual(error_archive.read_bytes(), error_raw)
                    error_receipt = error_archive.with_name("disposition.json")
                    error_pending = error_archive.with_name(sidecar_disposition.PENDING_DISPOSITION_NAME)
                    self.assertFalse(error_receipt.exists())
                    self.assertFalse(error_pending.exists())
                    recovered = sidecar_disposition.retire_p12_sidecar(
                        error_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=error_expected,
                    )
                    self.assertEqual(recovered["status"], "archived")
                    self.assertEqual(recovered["write_performed"], "true")
                    self.assertTrue(error_receipt.is_file())

            with tempfile.TemporaryDirectory() as crash_dir:
                crash_app, crash_raw, crash_expected, _crash_helpers = self._p12_sidecar_fixture(
                    Path(crash_dir)
                )

                def leave_empty_pending(path: Path, _raw: bytes) -> None:
                    pending = path.with_name(sidecar_disposition.PENDING_DISPOSITION_NAME)
                    fd = os.open(
                        pending,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                        0o600,
                    )
                    os.close(fd)
                    raise KeyboardInterrupt

                with context(crash_app, crash_expected)[0], context(crash_app, crash_expected)[1]:
                    with mock.patch.object(
                        sidecar_disposition, "_write_durable", side_effect=leave_empty_pending
                    ):
                        with self.assertRaises(KeyboardInterrupt):
                            sidecar_disposition.retire_p12_sidecar(
                                crash_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                                evidence_probe=open_evidence, sidecar_validator=fake_validator,
                                expected=crash_expected,
                            )
                    crash_archive = (
                        crash_app / sidecar_disposition.ARCHIVE_ROOT
                        / sidecar_disposition.INSTALL_OPERATION_ID / "systemd-state.json"
                    )
                    crash_receipt = crash_archive.with_name("disposition.json")
                    crash_pending = crash_archive.with_name(sidecar_disposition.PENDING_DISPOSITION_NAME)
                    self.assertEqual(crash_archive.read_bytes(), crash_raw)
                    self.assertFalse(crash_receipt.exists())
                    self.assertEqual(crash_pending.read_bytes(), b"")
                    recovered = sidecar_disposition.retire_p12_sidecar(
                        crash_app, recovery_run_id, recovery_attempt, host_probe=healthy,
                        evidence_probe=open_evidence, sidecar_validator=fake_validator,
                        expected=crash_expected,
                    )
                    self.assertEqual(recovered["status"], "archived")
                    self.assertEqual(recovered["write_performed"], "true")
                    self.assertFalse(crash_pending.exists())
                    self.assertTrue(crash_receipt.is_file())

    def _assert_historical_orphaned_operation_contract(self) -> None:
        expected_pins = {
            ".release-operation.orphaned-recovery-restored-49204972135-1.json": (
                "2f0b0eac994080cb57129d414f75f493c4f795e17f41dd445f5899583a942682",
                2714, "fedcd945df114ab890cd093972141c0e", "recovery-restored", "migration-failed",
                "746e46048332478aae2050dcfe21ecf9ce815621", "gha-49204972135-1-746e46048332", 2057726,
            ),
            ".release-operation.orphaned-recovery-restored-49258565748-1.json": (
                "e06dd18c785defb61d96584173a8773a603cb4909594068d7c8fa20854763558",
                2716, "eaef18cbd4eb495e898b46bf5b197e05", "recovery-restored", "activation-pending",
                "9eff2ad90050888577625555c95440a3f310eed9", "gha-49258565748-1-9eff2ad90050", 2072016,
            ),
            ".release-operation.orphaned-staged-49182526112-1.json": (
                "b2d9a75ba62d6fe41aeebf2e3992ff3901bd0576e9bce56e0f02eec296deb65a",
                2457, "94dcb964bca0403db1f5dad37463c079", "staged", None,
                "80faa7b07a3ee2dce2fec6ea6185b57d2eb0e491", "gha-49182526112-1-80faa7b07a3e", 2054166,
            ),
        }
        self.assertEqual(set(sidecar_disposition.HISTORICAL_ORPHANED_OPERATIONS), set(expected_pins))
        self.assertEqual(sidecar_disposition.HISTORICAL_RELEASE_PAIR, {
            "current_before": "/opt/oldsparky/platform/releases/gha-46333083805-1-e587696c3e32",
            "current_before_identity": {"dev": 2049, "ino": 2043905},
            "previous_before": "/opt/oldsparky/platform/releases/gha-46328727166-1-a5886cd6c238",
            "previous_before_identity": {"dev": 2049, "ino": 2068422},
        })
        for name, (digest, size, operation_id, phase, authorized_from, candidate_sha, candidate_slug, candidate_ino) in expected_pins.items():
            pin = sidecar_disposition.HISTORICAL_ORPHANED_OPERATIONS[name]
            self.assertEqual(
                (pin["sha256"], pin["size"], pin["operation_id"], pin["phase"],
                 pin["recovery_authorized_from_phase"], pin["candidate_source_sha"]),
                (digest, size, operation_id, phase, authorized_from, candidate_sha),
            )
            self.assertEqual(pin["candidate_release"], f"/opt/oldsparky/platform/releases/{candidate_slug}")
            self.assertEqual(pin["candidate_identity"], {"dev": 2049, "ino": candidate_ino})

        def fake_validator(raw: bytes, app: Path) -> dict[str, object]:
            value = sidecar_disposition._validate_sidecar(raw, app)
            for field, path_key in (("current_before_identity", "current_before"),
                                    ("previous_before_identity", "previous_before")):
                info = Path(value[path_key]).stat()
                value[field] = {"dev": info.st_dev, "ino": info.st_ino}
            return value

        def fake_runpy(_path: str) -> dict[str, object]:
            return {"_helper_digests": lambda _release: {"fixture-helper": "a" * 64}}

        def build_record(app: Path, *, name: str | None = None) -> tuple[dict[str, object], dict[str, object], dict[str, object], str]:
            run_id, run_attempt = "900003", "1"
            source_sha = "e" * 40
            candidate = app / "releases" / f"gha-{run_id}-{run_attempt}-{source_sha[:12]}"
            current_before = app / "releases" / "gha-900004-1-aaaaaaaaaaaa"
            previous_before = app / "releases" / "gha-900005-1-bbbbbbbbbbbb"
            operation_id = "d" * 32
            record: dict[str, object] = {
                key: None for key in sidecar_disposition.HISTORICAL_ORPHANED_OPERATION_KEYS
            }
            record.update({
                "version": 3, "operation": "install", "transition": "exchange",
                "phase": "recovery-restored", "recovery_authorized_from_phase": "migration-failed",
                "app_dir": str(app), "operation_id": operation_id,
                "candidate_release": str(candidate), "candidate_source_sha": source_sha,
                "candidate_identity": {"dev": 999, "ino": 103},
                "current_before": str(current_before),
                "current_before_identity": {"dev": 999, "ino": 101},
                "previous_before": str(previous_before),
                "previous_before_identity": {"dev": 999, "ino": 102},
                "shared_venv": str(app / "shared" / "venv"),
                "peer": str(app / "shared" / f".venv-install-{candidate.name}.ABC123"),
                "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
            })
            record_name = name or f".release-operation.orphaned-recovery-restored-{run_id}-{run_attempt}.json"
            pair = {
                "current_before": str(current_before),
                "current_before_identity": {"dev": 999, "ino": 101},
                "previous_before": str(previous_before),
                "previous_before_identity": {"dev": 999, "ino": 102},
            }
            raw = sidecar_disposition._canonical(record)
            spec: dict[str, object] = {
                "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
                "run_id": run_id, "run_attempt": run_attempt,
                "operation_id": operation_id, "phase": "recovery-restored",
                "recovery_authorized_from_phase": "migration-failed",
                "candidate_release": str(candidate), "candidate_source_sha": source_sha,
                "candidate_identity": {"dev": 999, "ino": 103},
            }
            return record, spec, pair, record_name

        def write_history(app: Path, record: dict[str, object], name: str) -> tuple[Path, bytes]:
            path = app / "shared" / name
            raw = sidecar_disposition._canonical(record)
            path.write_bytes(raw)
            os.chmod(path, 0o600)
            os.chown(path, 0, 0)
            return path, raw

        def snapshot(root: Path) -> dict[Path, tuple[object, ...]]:
            values: dict[Path, tuple[object, ...]] = {}
            for path in root.rglob("*"):
                info = path.lstat()
                payload = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
                values[path.relative_to(root)] = (
                    info.st_mode, info.st_uid, info.st_gid, info.st_dev, info.st_ino,
                    info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns, payload,
                )
            return values

        def run_case(label: str, mutation, *, accepted: bool = False, name_override: str | None = None) -> None:
            with self.subTest(historical_operation=label), tempfile.TemporaryDirectory() as temp_dir:
                app, _sidecar_raw, expected, _helpers = self._p12_sidecar_fixture(Path(temp_dir))
                record, spec, release_pair, name = build_record(app)
                mutation(app, record, spec, release_pair)
                if name_override is not None:
                    name = name_override
                path, raw = write_history(app, record, name)
                spec["sha256"] = hashlib.sha256(raw).hexdigest()
                spec["size"] = len(raw)
                pinned = {path.name: spec} if label != "unknown_prefix" else {}
                before = snapshot(app)
                with (
                    mock.patch.object(sidecar_disposition, "HISTORICAL_ORPHANED_OPERATIONS", pinned),
                    mock.patch.object(sidecar_disposition, "HISTORICAL_RELEASE_PAIR", release_pair),
                    mock.patch.object(sidecar_disposition, "SIDECAR_SHA256", expected["sidecar_sha256"]),
                    mock.patch("runpy.run_path", side_effect=fake_runpy),
                ):
                    if accepted:
                        checked = sidecar_disposition.inspect_p12_sidecar(
                            app, "900001", "2", host_probe=lambda _app: {"healthy": True},
                            evidence_probe=lambda _app: {"status": "opened"},
                            sidecar_validator=fake_validator, expected=expected,
                        )
                        self.assertEqual(checked["status"], "checked")
                    else:
                        with self.assertRaises(sidecar_disposition.DispositionError):
                            sidecar_disposition.inspect_p12_sidecar(
                                app, "900001", "2", host_probe=lambda _app: {"healthy": True},
                                evidence_probe=lambda _app: {"status": "opened"},
                                sidecar_validator=fake_validator, expected=expected,
                            )
                self.assertEqual(snapshot(app), before)

        def unchanged(_app: Path, _record: dict[str, object], _spec: dict[str, object], _pair: dict[str, object]) -> None:
            return

        run_case("exact_pinned_record", unchanged, accepted=True)
        # Keep the original fixed digest while changing one byte.
        with tempfile.TemporaryDirectory() as temp_dir:
            app, _sidecar_raw, expected, _helpers = self._p12_sidecar_fixture(Path(temp_dir))
            record, spec, pair, name = build_record(app)
            path, raw = write_history(app, record, name)
            path.write_bytes(raw[:-1] + (b" " if raw[-1:] != b" " else b"\n"))
            os.chmod(path, 0o600)
            os.chown(path, 0, 0)
            before = snapshot(app)
            with (
                mock.patch.object(sidecar_disposition, "HISTORICAL_ORPHANED_OPERATIONS", {path.name: spec}),
                mock.patch.object(sidecar_disposition, "HISTORICAL_RELEASE_PAIR", pair),
                mock.patch.object(sidecar_disposition, "SIDECAR_SHA256", expected["sidecar_sha256"]),
                mock.patch("runpy.run_path", side_effect=fake_runpy),
                self.assertRaises(sidecar_disposition.DispositionError),
            ):
                sidecar_disposition.inspect_p12_sidecar(
                    app, "900001", "2", host_probe=lambda _app: {"healthy": True},
                    evidence_probe=lambda _app: {"status": "opened"},
                    sidecar_validator=fake_validator, expected=expected,
                )
            self.assertEqual(snapshot(app), before)

        def wrong_phase(_app: Path, record: dict[str, object], _spec: dict[str, object], _pair: dict[str, object]) -> None:
            record["phase"] = "staged"

        run_case("wrong_phase_matching_digest", wrong_phase)

        with tempfile.TemporaryDirectory() as temp_dir:
            app, _sidecar_raw, expected, _helpers = self._p12_sidecar_fixture(Path(temp_dir))
            record, _spec, pair, _name = build_record(app)
            unknown_name = ".release-operation.orphaned-unknown-900003-1.json"
            path, _raw = write_history(app, record, unknown_name)
            before = snapshot(app)
            with (
                mock.patch.object(sidecar_disposition, "HISTORICAL_ORPHANED_OPERATIONS", {}),
                mock.patch.object(sidecar_disposition, "HISTORICAL_RELEASE_PAIR", pair),
                mock.patch.object(sidecar_disposition, "SIDECAR_SHA256", expected["sidecar_sha256"]),
                mock.patch("runpy.run_path", side_effect=fake_runpy),
                self.assertRaises(sidecar_disposition.DispositionError),
            ):
                sidecar_disposition.inspect_p12_sidecar(
                    app, "900001", "2", host_probe=lambda _app: {"healthy": True},
                    evidence_probe=lambda _app: {"status": "opened"},
                    sidecar_validator=fake_validator, expected=expected,
                )
            self.assertEqual(snapshot(app), before)

        def point_candidate_at_live(app: Path, record: dict[str, object], spec: dict[str, object], _pair: dict[str, object]) -> None:
            record["candidate_source_sha"] = sidecar_disposition.SOURCE_SHA
            record["candidate_release"] = str(app / "releases" / sidecar_disposition.RELEASE_SLUG)
            spec["run_id"] = sidecar_disposition.DEPLOY_RUN_ID
            spec["run_attempt"] = sidecar_disposition.DEPLOY_RUN_ATTEMPT
            spec["candidate_source_sha"] = sidecar_disposition.SOURCE_SHA
            spec["candidate_release"] = record["candidate_release"]

        run_case(
            "candidate_points_to_live_p12", point_candidate_at_live,
            name_override=(
                ".release-operation.orphaned-recovery-restored-"
                f"{sidecar_disposition.DEPLOY_RUN_ID}-{sidecar_disposition.DEPLOY_RUN_ATTEMPT}.json"
            ),
        )

        def point_former_at_live(app: Path, record: dict[str, object], _spec: dict[str, object], pair: dict[str, object]) -> None:
            target = app / "releases" / sidecar_disposition.BASELINE_RELEASE_SLUG
            record["current_before"] = str(target)
            record["current_before_identity"] = {"dev": target.stat().st_dev, "ino": target.stat().st_ino}
            pair["current_before"] = str(target)
            pair["current_before_identity"] = record["current_before_identity"]

        run_case("former_path_points_to_live_p9", point_former_at_live)

        def point_shared_venv_elsewhere(_app: Path, record: dict[str, object], _spec: dict[str, object], _pair: dict[str, object]) -> None:
            record["shared_venv"] = "/opt/oldsparky/platform/shared/venv-replaced"

        run_case("shared_venv_path_mismatch", point_shared_venv_elsewhere)

        def create_peer(app: Path, record: dict[str, object], _spec: dict[str, object], _pair: dict[str, object]) -> None:
            Path(str(record["peer"])).mkdir()

        run_case("historical_peer_still_exists", create_peer)

    def test_recovery_bootstrap_route_is_non_deployable_and_mixed_runtime_is_deployable(self) -> None:
        sys.path.insert(0, str(TOOLS))
        from tools import platform_ci_classifier as classifier
        from tools import platform_deploy_baseline as baseline

        self._assert_p12_sidecar_disposition_contract()
        self._assert_historical_orphaned_operation_contract()
        bootstrap_source = (TOOLS / "platform_recovery_bootstrap.py").read_text(encoding="utf-8")
        wrapper_source = (TOOLS / "platform_recover_pending.sh").read_text(encoding="utf-8")
        sidecar_source = (TOOLS / "platform_release_systemd_sidecar_disposition.py").read_text(encoding="utf-8")
        workflow_source = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            'RETIRE_COMMITTED_SYSTEMD_SIDECAR_CAPABILITY = "retire_committed_systemd_sidecar"',
            bootstrap_source,
        )
        self.assertIn('"platform_release_systemd_sidecar_disposition.py"', bootstrap_source)
        self.assertIn(
            "platform/tools/platform_release_systemd_sidecar_disposition.py",
            classifier.RECOVERY_BOOTSTRAP_FILES,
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
        p12_recovery_paths = [
            ".github/workflows/platform-production-release-recover.yml",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_recover_pending.sh",
            "platform/tools/platform_recovery_bootstrap.py",
            sidecar_path,
        ]
        p12_recovery_route = classifier.classify(
            p12_recovery_paths, event="push", target_sha="d" * 40, branch="dev"
        )
        self.assertEqual(p12_recovery_route["reason"], classifier.RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(p12_recovery_route["deployable"])
        self.assertFalse(p12_recovery_route["fallback"])
        self.assertTrue(p12_recovery_route["runtime_sensitive"])
        p12_cumulative = baseline.classify_cumulative_baseline(
            p12_recovery_route, p12_recovery_paths, expected_target_sha="d" * 40
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(p12_cumulative),
            {"no_op": True, "runtime_required": False},
        )
        for dependency in (
            "platform/tools/platform_candidate_acceptance_receipt.py",
            "platform/tools/platform_nginx_public_gate.py",
        ):
            dependency_route = classifier.classify(
                [dependency], event="push", target_sha="c" * 40, branch="dev"
            )
            self.assertEqual(dependency_route["reason"], classifier.CANDIDATE_PACKAGING_REASON)
            self.assertFalse(dependency_route["deployable"])
        self.assertIn("- retire_committed_systemd_sidecar", workflow_source)
        self.assertIn("retire_committed_systemd_sidecar:RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR)", workflow_source)
        self.assertIn(
            '[[ "$candidate_slug" == "$ORPHANED_DEPLOY_SLUG" ]]', workflow_source
        )
        self.assertIn(
            'expected_candidate_slug="gha-${failed_deploy_run_id}-${failed_deploy_run_attempt}-${failed_deploy_source_sha:0:12}"',
            workflow_source,
        )
        reason_match = re.search(r"sidecar_reason_re='([^']+)'", workflow_source)
        self.assertIsNotNone(reason_match)
        self.assertEqual(set(reason_match.group(1).split("|")), sidecar_disposition.FAILURE_REASONS)
        reason_parser_line = next(
            line for line in workflow_source.splitlines()
            if "sidecar_failure_reason=\"$(sed -E " in line
        )
        reason_parser_match = re.search(r"sed -E '([^']+)'", reason_parser_line)
        self.assertIsNotNone(reason_parser_match)
        parsed_reason = subprocess.run(
            ["sed", "-E", reason_parser_match.group(1)],
            input=(
                "RELEASE_SYSTEMD_SIDECAR schema=1 status=failed "
                "write_performed=unknown reason=archive_move_failed source_sha=\n"
            ),
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(parsed_reason.stdout, "archive_move_failed\n")
        workflow_sidecar_sha = re.search(
            r"ORPHANED_SIDECAR_SHA256: '([0-9a-f]{64})'", workflow_source
        )
        wrapper_sidecar_sha = re.search(
            r"--expected-sidecar-sha256 ([0-9a-f]{64})", wrapper_source
        )
        self.assertEqual(workflow_sidecar_sha.group(1), sidecar_disposition.SIDECAR_SHA256)
        self.assertEqual(wrapper_sidecar_sha.group(1), sidecar_disposition.SIDECAR_SHA256)
        workflow_slug = re.search(r"ORPHANED_DEPLOY_SLUG: '([^']+)'", workflow_source)
        wrapper_slugs = re.findall(r'PUBLIC_RELEASE_SLUG="([^"]+)"', wrapper_source)
        self.assertEqual(workflow_slug.group(1), sidecar_disposition.RELEASE_SLUG)
        self.assertIn(sidecar_disposition.RELEASE_SLUG, wrapper_slugs)
        wrapper_action = wrapper_source.split("  retire-p12-orphaned)", 1)[1].split(
            "  *) public_status failed argument", 1
        )[0]
        self.assertIn('RECOVERY_CAPABILITY="retire_committed_systemd_sidecar"', wrapper_action)
        self.assertIn("platform_release_systemd_sidecar_disposition.py", wrapper_source)
        self.assertIn(
            "validate_generation_helper platform_release_systemd_sidecar_disposition.py 444",
            wrapper_source,
        )
        self.assertIn('"$TOOLS_DIR/platform_release_systemd_sidecar_disposition.py"', wrapper_source)
        self.assertIn('RECOVERY_TRUSTED_GENERATION="$TOOLS_DIR" /usr/bin/python3 -I -B', wrapper_source)
        self.assertIn('Path(trusted_generation) != Path(__file__).resolve().parent', sidecar_source)
        self.assertIn('stat.S_IMODE(generation_meta.st_mode) != 0o555', sidecar_source)
        self.assertIn('os.environ.get("PLATFORM_RELEASE_LOCK_SUPERVISED") != "1"', sidecar_source)
        self.assertIn('os.environ.get("PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED") != "1"', sidecar_source)
        self.assertNotIn("--sidecar-path", sidecar_source)
        for forbidden_action in ("platform_release_deploy.sh", "RELEASE_DEPLOY", "UserQA", "PublicQA"):
            self.assertNotIn(forbidden_action, wrapper_action)

        patch_file_digest = hashlib.sha256(
            "\n".join(sorted(RECOVERY_BOOTSTRAP_PATCH_FILES)).encode()
        ).hexdigest()
        self.assertEqual(
            len(RECOVERY_BOOTSTRAP_PATCH_FILES),
            RECOVERY_BOOTSTRAP_PATCH_FILE_COUNT,
        )
        self.assertEqual(patch_file_digest, RECOVERY_BOOTSTRAP_PATCH_FILE_DIGEST)
        delta_file_digest = hashlib.sha256(
            "\n".join(sorted(RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES)).encode()
        ).hexdigest()
        self.assertEqual(
            len(RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES),
            RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILE_COUNT,
        )
        self.assertEqual(
            delta_file_digest,
            RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILE_DIGEST,
        )
        paths = sorted(RECOVERY_BOOTSTRAP_PATCH_FILES)
        pure_bootstrap_paths = sorted(
            RECOVERY_BOOTSTRAP_PATCH_FILES
            - {
                "platform/tools/platform_live_qa_guard.py",
                "platform/tools/platform_build_live_qa_runtime.py",
                "platform/tools/platform_live_qa_runtime_install.py",
                "platform/tools/platform_workflow_remote_dispatch.py",
                "platform/tools/platform_production_deploy_supervisor.sh",
            }
        )
        for event, branch in (
            ("pull_request", "feature/recovery-bootstrap"),
            ("push", "dev"),
        ):
            with self.subTest(event=event):
                manifest = classifier.classify(
                    pure_bootstrap_paths,
                    event=event,
                    target_sha="a" * 40,
                    branch=branch,
                )
                self.assertEqual(set(manifest["files"]), set(pure_bootstrap_paths))
                self.assertEqual(manifest["class"], "full")
                self.assertFalse(manifest["deployable"])
                self.assertFalse(manifest["fallback"])
                classifier.validate_manifest(manifest, expected_target_sha="a" * 40)

        candidate_route = classifier.classify(
            paths,
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertEqual(candidate_route["class"], "full")
        self.assertTrue(candidate_route["deployable"])
        self.assertTrue(candidate_route["runtime_sensitive"])
        self.assertFalse(candidate_route["fallback"])
        classifier.validate_manifest(candidate_route, expected_target_sha="a" * 40)

        delta_paths = sorted(RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES)
        pure_delta_paths = sorted(
            RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES
            - {
                "platform/tools/platform_workflow_remote_dispatch.py",
                "platform/tools/platform_production_deploy_supervisor.sh",
            }
        )
        for event, branch in (
            ("pull_request", "feature/recovery-bootstrap-delta"),
            ("push", "dev"),
        ):
            with self.subTest(delta_event=event):
                manifest = classifier.classify(
                    pure_delta_paths,
                    event=event,
                    target_sha="a" * 40,
                    branch=branch,
                )
                self.assertEqual(set(manifest["files"]), set(pure_delta_paths))
                self.assertEqual(manifest["class"], "full")
                self.assertFalse(manifest["deployable"])
                self.assertFalse(manifest["fallback"])
                classifier.validate_manifest(manifest, expected_target_sha="a" * 40)

        mixed_delta = classifier.classify(
            delta_paths,
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertEqual(
            set(mixed_delta["files"]), RECOVERY_BOOTSTRAP_CURRENT_DELTA_FILES
        )
        self.assertEqual(mixed_delta["class"], "full")
        self.assertTrue(mixed_delta["deployable"])
        self.assertTrue(mixed_delta["runtime_sensitive"])
        self.assertFalse(mixed_delta["fallback"])
        classifier.validate_manifest(mixed_delta, expected_target_sha="a" * 40)

        mixed = classifier.classify(
            paths + ["platform/apps/platform_api/app/main.py"],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertEqual(mixed["class"], "full")
        self.assertTrue(mixed["deployable"])
        self.assertFalse(mixed["fallback"])
        unknown = classifier.classify(
            paths + ["unknown-root-config.toml"],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertEqual(unknown["class"], "full")
        self.assertFalse(unknown["deployable"])
        self.assertTrue(unknown["fallback"])

        classifier_source = (TOOLS / "platform_ci_classifier.py").read_text(encoding="utf-8")
        artifact_source = (
            TOOLS / "platform_production_classifier_artifact.py"
        ).read_text(encoding="utf-8")
        auto_deploy_source = (
            REPO_ROOT / ".github/workflows/platform-production-autodeploy.yml"
        ).read_text(encoding="utf-8")
        canonical = frozenset(classifier.RECOVERY_BOOTSTRAP_FILES)
        # Keep the exact historical fixture intact while recording that both
        # candidate-owned runtime changes promote the trusted dev push.
        derived_patch_files = (
            canonical - RECOVERY_BOOTSTRAP_ALLOWLIST_ONLY_FILES
        ) | RECOVERY_BOOTSTRAP_PATCH_DOCS | {
            # These classifier files were part of the reviewed historical
            # range, but are companions now so a classifier-only change does
            # not independently trigger recovery-bootstrap publication.
            "platform/tools/platform_ci_classifier.py",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tools/platform_live_qa_guard.py",
            "platform/tools/platform_build_live_qa_runtime.py",
            "platform/tools/platform_production_deploy_supervisor.sh",
            "platform/tools/platform_live_qa_runtime_install.py",
            "platform/tools/platform_workflow_remote_dispatch.py",
        }
        self.assertEqual(derived_patch_files, RECOVERY_BOOTSTRAP_PATCH_FILES)
        classifier_files = self._set_assignment(
            classifier_source, "RECOVERY_BOOTSTRAP_FILES"
        )
        artifact_files = self._set_assignment(
            artifact_source, "RECOVERY_BOOTSTRAP_FILES"
        )
        self.assertEqual(canonical, classifier_files)
        self.assertEqual(canonical, artifact_files)
        companions = frozenset(classifier.RECOVERY_BOOTSTRAP_COMPANION_FILES)
        self.assertEqual(
            companions,
            self._set_assignment(
                classifier_source, "RECOVERY_BOOTSTRAP_COMPANION_FILES"
            ),
        )
        self.assertEqual(
            companions,
            self._set_assignment(
                artifact_source, "RECOVERY_BOOTSTRAP_COMPANION_FILES"
            ),
        )
        self.assertTrue(canonical.isdisjoint(companions))
        recovery_trigger = sorted(canonical)[0]
        self.assertTrue(
            classifier._is_recovery_bootstrap_only(
                [recovery_trigger, *companions]
            )
        )
        self.assertFalse(
            classifier._is_recovery_bootstrap_only(sorted(companions))
        )
        # Auto-deploy delegates manifest family checks to the shared trusted
        # artifact validator rather than carrying a second inline allowlist.
        self.assertIn(
            "platform_production_classifier_artifact.py manifest",
            auto_deploy_source,
        )
        self.assertIn("--allow-docs-only", auto_deploy_source)
        self.assertIn("--allow-candidate-packaging", auto_deploy_source)
        self.assertIn("--emit-manifest-base64", auto_deploy_source)
        deploy_workflow_source = (
            REPO_ROOT / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")

        # The incremental recovery-bootstrap manifest alone cannot prove that
        # the active-app-to-target range is a no-op. Exercise the real
        # cumulative validator for both outcomes, then bind the AUTO opt-out
        # flag to the child's pre-build no-op guard.
        incremental_recovery = classifier.classify(
            pure_bootstrap_paths,
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertTrue(incremental_recovery["runtime_sensitive"])
        cumulative_noop = baseline.classify_cumulative_baseline(
            incremental_recovery,
            pure_bootstrap_paths,
            expected_target_sha="a" * 40,
        )
        self.assertTrue(cumulative_noop["no_op"])
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(cumulative_noop),
            {"no_op": True, "runtime_required": False},
        )
        cumulative_deploy = baseline.classify_cumulative_baseline(
            incremental_recovery,
            pure_bootstrap_paths
            + [
                "platform/apps/platform_api/app/main.py",
                "platform/tools/platform_build_release.sh",
            ],
            expected_target_sha="a" * 40,
        )
        self.assertFalse(cumulative_deploy["no_op"])
        self.assertTrue(cumulative_deploy["manifest"]["deployable"])
        self.assertEqual(
            cumulative_deploy["manifest"]["expected_gates"],
            list(classifier.FULL_GATE_IDS),
        )
        self.assertTrue(cumulative_deploy["manifest"]["runtime_sensitive"])
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(cumulative_deploy),
            {"no_op": False, "runtime_required": True},
        )
        backup_gate_start = auto_deploy_source.index(
            "          backup_required=true\n          no_backup_noop_only=false"
        )
        backup_gate_end = auto_deploy_source.index(
            '          echo "no_backup_noop_only=$no_backup_noop_only" >> "$GITHUB_OUTPUT"',
            backup_gate_start,
        ) + len(
            '          echo "no_backup_noop_only=$no_backup_noop_only" >> "$GITHUB_OUTPUT"'
        )
        backup_gate = textwrap.dedent(
            auto_deploy_source[backup_gate_start:backup_gate_end]
        )

        def run_auto_backup_gate(
            route: dict[str, object],
            *,
            dispatch_mode: str,
            overrides: dict[str, str] | None = None,
        ) -> dict[str, str]:
            route_files = route.get("files", [])
            route_reason = route.get("reason")
            values = {
                "ROUTE_CLASS": str(route.get("class")),
                "ROUTE_DEPLOYABLE": str(route.get("deployable")).lower(),
                "ROUTE_RECOVERY_BOOTSTRAP_ONLY": str(
                    route_reason == classifier.RECOVERY_BOOTSTRAP_REASON
                    and classifier._is_recovery_bootstrap_only(route_files)
                ).lower(),
                "ROUTE_CANDIDATE_PACKAGING_ONLY": str(
                    route_reason == classifier.CANDIDATE_PACKAGING_REASON
                    and classifier._is_candidate_packaging_only(route_files)
                ).lower(),
                "ROUTE_DOCS_ONLY": str(route.get("class") == "docs-only").lower(),
                "ROUTE_STORAGE_OPERATIONS_ONLY": str(
                    route_reason == classifier.STORAGE_OPERATIONS_REASON
                    and classifier._is_storage_operations_only(route_files)
                ).lower(),
                "ROUTE_OUT_OF_SCOPE_ONLY": str(
                    route.get("class") == "out-of-scope"
                ).lower(),
                "ROUTE_FALLBACK": str(route.get("fallback")).lower(),
                "DISPATCH_MODE": dispatch_mode,
            }
            if overrides:
                values.update(overrides)
            with tempfile.TemporaryDirectory() as temp_dir:
                output_path = Path(temp_dir) / "github-output"
                output_path.touch()
                values["GITHUB_OUTPUT"] = str(output_path)
                subprocess.run(
                    [
                        "/bin/bash",
                        "-c",
                        'set -euo pipefail\ndispatch_mode="$DISPATCH_MODE"\n'
                        + backup_gate,
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    env={**os.environ, **values},
                )
                return dict(
                    line.split("=", 1)
                    for line in output_path.read_text(encoding="utf-8").splitlines()
                )

        contract_owner_paths = [
            "platform/tests/test_platform_backup_probe_workflow_contract.py",
            "platform/tests/test_platform_verification_contract.py",
        ]
        contract_owner_manifest = classifier.classify(
            contract_owner_paths,
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        self.assertEqual(contract_owner_manifest["class"], "full")
        self.assertFalse(contract_owner_manifest["deployable"])
        self.assertTrue(
            classifier._is_recovery_bootstrap_only(contract_owner_manifest["files"])
        )
        contract_owner_auto = run_auto_backup_gate(
            contract_owner_manifest, dispatch_mode="baseline-reconcile"
        )
        self.assertEqual(contract_owner_auto["backup_required"], "true")
        self.assertEqual(contract_owner_auto["no_backup_noop_only"], "false")

        # This is the exact P4-to-candidate cumulative path set. Both test-only
        # contract owners are now in the closed recovery family; an app path
        # still makes the cumulative source deployable and backup-required.
        p4_to_candidate_paths = {
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-deploy.yml",
            "platform/docs/deployment-runbook.md",
            "platform/docs/ssr-capacity-diagnostic-runbook.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_backup_probe_workflow_contract.py",
            "platform/tests/test_platform_cpu_profile.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tests/test_platform_release_build_contract.py",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tests/test_platform_workflow_provenance.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_ssr_capacity_diagnostic.py",
            "platform/tools/platform_verify_contract.py",
        }
        cumulative_noop = baseline.classify_cumulative_baseline(
            contract_owner_manifest,
            sorted(p4_to_candidate_paths),
            expected_target_sha="a" * 40,
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(cumulative_noop),
            {"no_op": True, "runtime_required": False},
        )
        mixed_app_cumulative = baseline.classify_cumulative_baseline(
            contract_owner_manifest,
            sorted(p4_to_candidate_paths | {"platform/apps/platform_api/app/main.py"}),
            expected_target_sha="a" * 40,
        )
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(mixed_app_cumulative),
            {"no_op": False, "runtime_required": True},
        )

        auto_noop_decision = run_auto_backup_gate(
            incremental_recovery, dispatch_mode="baseline-reconcile"
        )
        self.assertEqual(auto_noop_decision["backup_required"], "true")
        self.assertEqual(auto_noop_decision["no_backup_noop_only"], "false")
        docs_only_route = classifier.classify(
            ["platform/docs/README.md"],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        docs_auto_decision = run_auto_backup_gate(
            docs_only_route, dispatch_mode="baseline-reconcile"
        )
        self.assertEqual(docs_auto_decision["backup_required"], "false")
        self.assertEqual(docs_auto_decision["no_backup_noop_only"], "true")
        candidate_only_route = classifier.classify(
            sorted(classifier.CANDIDATE_PACKAGING_FILES),
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        candidate_auto_decision = run_auto_backup_gate(
            candidate_only_route, dispatch_mode="baseline-reconcile"
        )
        self.assertEqual(candidate_auto_decision["backup_required"], "true")
        self.assertEqual(candidate_auto_decision["no_backup_noop_only"], "false")

        for disqualifying_route in (
            "ROUTE_STORAGE_OPERATIONS_ONLY",
            "ROUTE_FALLBACK",
            "ROUTE_OUT_OF_SCOPE_ONLY",
        ):
            with self.subTest(disqualifying_route=disqualifying_route):
                rejected_skip = run_auto_backup_gate(
                    incremental_recovery,
                    dispatch_mode="baseline-reconcile",
                    overrides={disqualifying_route: "true"},
                )
                self.assertEqual(rejected_skip["backup_required"], "true")
                self.assertEqual(rejected_skip["no_backup_noop_only"], "false")
        deployable_route = classifier.classify(
            ["platform/apps/platform_api/app/main.py"],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        deploy_auto_decision = run_auto_backup_gate(
            deployable_route, dispatch_mode="deploy"
        )
        self.assertEqual(deploy_auto_decision["backup_required"], "true")
        self.assertEqual(deploy_auto_decision["no_backup_noop_only"], "false")
        self.assertIn(
            '"no_backup_noop_only": sys.argv[6]', auto_deploy_source
        )
        for closed_recovery_requirement in (
            '"$ROUTE_CLASS" == "full"',
            '"$ROUTE_RECOVERY_BOOTSTRAP_ONLY" == "true"',
            '"$ROUTE_CANDIDATE_PACKAGING_ONLY" == "false"',
            '"$ROUTE_STORAGE_OPERATIONS_ONLY" == "false"',
            '"$ROUTE_OUT_OF_SCOPE_ONLY" == "false"',
            '"$ROUTE_FALLBACK" == "false"',
        ):
            self.assertIn(closed_recovery_requirement, auto_deploy_source)
        self.assertIn('inputs.no_backup_noop_only != true', deploy_workflow_source)
        self.assertIn('no_backup_noop_only == "true"', deploy_workflow_source)
        self.assertIn(
            "no_backup_noop_only:\n"
            '        description: "Require an authenticated cumulative docs-only no-op because AUTO skipped backup"\n'
            "        required: false\n"
            "        default: false\n"
            "        type: boolean",
            deploy_workflow_source,
        )
        self.assertIn('cumulative_no_op is True', deploy_workflow_source)
        self.assertIn(
            'reconcile_route == {"no_op": True, "runtime_required": False}',
            deploy_workflow_source,
        )
        self.assertIn(
            "no-backup baseline reconciliation did not prove a cumulative no-op",
            deploy_workflow_source,
        )
        self.assertIn(
            "needs.validate-active-baseline.result == 'success'",
            deploy_workflow_source,
        )
        self.assertIn(
            "needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
            deploy_workflow_source,
        )

        guard_start = deploy_workflow_source.index(
            "          no_backup_noop_only = os.environ.get(\"NO_BACKUP_NOOP_ONLY\")"
        )
        guard_end = deploy_workflow_source.index(
            "          manifest_bytes = json.dumps(", guard_start
        )
        no_backup_guard = textwrap.dedent(
            deploy_workflow_source[guard_start:guard_end]
        )

        def execute_no_backup_guard(
            incremental_manifest: dict[str, object],
            *,
            no_op: bool,
            runtime_required: bool,
            flag: str,
        ) -> None:
            namespace = {
                # The enclosing workflow has already decoded ACTIVE_BASELINE_JSON
                # into `baseline`; the contract module must have a distinct name.
                "baseline": {"source_sha": "c" * 40, "release_slug": "active"},
                "baseline_contract": baseline,
                "incremental": incremental_manifest,
                "cumulative_no_op": no_op,
                "reconcile_route": {
                    "no_op": no_op,
                    "runtime_required": runtime_required,
                },
                "os": os,
            }
            with mock.patch.dict(os.environ, {"NO_BACKUP_NOOP_ONLY": flag}):
                exec(compile(no_backup_guard, "deploy-workflow-noop-guard", "exec"), namespace)

        docs_incremental = classifier.classify(
            ["platform/docs/README.md"],
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        docs_noop = baseline.classify_cumulative_baseline(
            docs_incremental,
            ["platform/docs/README.md"],
            expected_target_sha="a" * 40,
        )
        self.assertTrue(docs_noop["no_op"])
        self.assertEqual(
            baseline.validate_cumulative_reconcile_route(docs_noop),
            {"no_op": True, "runtime_required": False},
        )
        execute_no_backup_guard(
            docs_incremental,
            no_op=True,
            runtime_required=False,
            flag="true",
        )
        with self.assertRaises(SystemExit):
            execute_no_backup_guard(
                incremental_recovery,
                no_op=True,
                runtime_required=False,
                flag="true",
            )
        with self.assertRaises(SystemExit):
            execute_no_backup_guard(
                incremental_recovery,
                no_op=False,
                runtime_required=True,
                flag="true",
            )
        candidate_only_paths = sorted(classifier.CANDIDATE_PACKAGING_FILES)
        candidate_only_manifest = classifier.classify(
            candidate_only_paths,
            event="push",
            target_sha="a" * 40,
            branch="dev",
        )
        with self.assertRaises(SystemExit):
            execute_no_backup_guard(
                candidate_only_manifest,
                no_op=True,
                runtime_required=False,
                flag="true",
            )
        execute_no_backup_guard(
            incremental_recovery,
            no_op=True,
            runtime_required=False,
            flag="false",
        )
        execute_no_backup_guard(
            incremental_recovery,
            no_op=False,
            runtime_required=True,
            flag="false",
        )
        with self.assertRaises(SystemExit):
            execute_no_backup_guard(
                incremental_recovery,
                no_op=True,
                runtime_required=False,
                flag="unknown",
            )
        for representation in (
            canonical,
            classifier_files,
            artifact_files,
        ):
            self.assertIn(
                "platform/tools/platform_recovery_bootstrap.py", representation
            )


class MaintenanceFailureEvidenceTests(unittest.TestCase):
    def _evidence_path(self, app: Path, *, source_sha: str = "a" * 40) -> Path:
        shared = app / "shared"
        recovery = shared / ".release-recovery"
        evidence_dir = recovery / "maintenance-failure-evidence"
        shared.mkdir(exist_ok=True)
        recovery.mkdir(mode=0o755, exist_ok=True)
        evidence_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(recovery, 0o755)
        os.chmod(evidence_dir, 0o700)
        return evidence_dir / f"{source_sha}-12345-1.json"

    def _properties(self, unit: str) -> dict[str, str]:
        service_properties = {
            "ActiveState": "failed" if unit == maintenance_evidence.UNIT else "inactive",
            "SubState": "failed" if unit == maintenance_evidence.UNIT else "dead",
            "Result": "signal" if unit == maintenance_evidence.UNIT else "success",
            "ExecMainCode": "killed" if unit == maintenance_evidence.UNIT else "exited",
            "ExecMainStatus": "17" if unit == maintenance_evidence.UNIT else "0",
            "MainPID": "0",
            "ExecMainPID": "4321" if unit == maintenance_evidence.UNIT else "0",
            "InvocationID": "1" * 32 if unit == maintenance_evidence.UNIT else "0" * 32,
            "ControlGroup": "",
            "ExecMainStartTimestamp": "Mon 2026-10-12 01:00:00 UTC",
            "ExecMainExitTimestamp": "Mon 2026-10-12 01:00:01 UTC",
            "StateChangeTimestamp": "Mon 2026-10-12 01:00:01 UTC",
            "UnitFileState": "disabled" if unit == maintenance_evidence.TIMER else "enabled",
        }
        if unit == maintenance_evidence.TIMER:
            return {key: service_properties[key] for key in maintenance_evidence.TIMER_PROPERTIES}
        return service_properties

    def _assert_systemd_property_queries_use_interface_specific_fields_and_private_diagnostics(self) -> None:
        for unit, fields in maintenance_evidence.SYSTEMD_PROPERTIES_BY_UNIT.items():
            output = "".join(f"{field}=sample\n" for field in fields).encode("ascii")
            with self.subTest(unit=unit), mock.patch.object(
                maintenance_evidence.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, output, b""),
            ) as run:
                properties = maintenance_evidence._systemd_properties(unit)
            self.assertEqual(set(properties), set(fields))
            argv = run.call_args.args[0]
            self.assertEqual(argv[:3], [maintenance_evidence.SYSTEMCTL, "show", unit])
            requested = {item.removeprefix("--property=") for item in argv[4:]}
            self.assertEqual(requested, set(fields))
            if unit == maintenance_evidence.TIMER:
                self.assertNotIn("ExecMainStatus", requested)
                self.assertNotIn("MainPID", requested)

        timer_output = b"ActiveState=inactive\nSubState=dead\nResult=success\nStateChangeTimestamp=\nUnitFileState=disabled\n"
        with mock.patch.object(
            maintenance_evidence.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, timer_output, b"private systemd detail"),
        ):
            timer = maintenance_evidence._systemd_properties(maintenance_evidence.TIMER)
        self.assertEqual(set(timer), set(maintenance_evidence.TIMER_PROPERTIES))
        self.assertEqual(
            set(maintenance_evidence.TIMER_PROPERTIES),
            {"ActiveState", "SubState", "Result", "StateChangeTimestamp", "UnitFileState"},
        )

        with mock.patch.object(
            maintenance_evidence.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 1, b"partial\n", b"private failure detail"),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as caught:
                maintenance_evidence._systemd_properties(maintenance_evidence.TIMER)
        cause = caught.exception.private_cause
        self.assertEqual(cause["unit"], "timer")
        self.assertEqual(cause["reason"], "nonzero_exit")
        self.assertEqual(cause["returncode"], 1)
        self.assertEqual(base64.b64decode(cause["stderr_b64"]), b"private failure detail")

        incomplete = timer_output.replace(b"UnitFileState=disabled\n", b"")
        with mock.patch.object(
            maintenance_evidence.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, incomplete, b""),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as caught:
                maintenance_evidence._systemd_properties(maintenance_evidence.TIMER)
        self.assertEqual(caught.exception.private_cause["reason"], "missing_properties")
        self.assertEqual(caught.exception.private_cause["missing_fields"], ["UnitFileState"])

        extra_property = timer_output + b"ExecMainStatus=0\n"
        with mock.patch.object(
            maintenance_evidence.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, extra_property, b""),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as caught:
                maintenance_evidence._systemd_properties(maintenance_evidence.TIMER)
        extra_cause = caught.exception.private_cause
        self.assertEqual(extra_cause["reason"], "malformed_output")
        self.assertEqual(extra_cause["extra_fields"], ["ExecMainStatus"])
        self.assertTrue(maintenance_decrypt._valid_private_diagnostic_cause(extra_cause))

    def test_capture_writes_private_digest_bound_evidence_without_printing_journal(self) -> None:
        self._assert_systemd_property_queries_use_interface_specific_fields_and_private_diagnostics()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            (app / "releases").mkdir()
            (app / "shared").mkdir()
            (app / "shared" / ".release-recovery").mkdir(mode=0o755)
            output = self._evidence_path(app)
            def capture_properties(unit: str) -> dict[str, str]:
                properties = self._properties(unit)
                if unit == maintenance_evidence.TIMER:
                    properties["ActiveState"] = "active"
                    properties["UnitFileState"] = "enabled"
                return properties
            with (
                mock.patch.object(maintenance_evidence, "_pointer", side_effect=("current-a", "previous-b")),
                mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=(({"operation_id": "a" * 32, "operation": "install", "phase": "capture"}, "b" * 64), (None, None))),
                mock.patch.object(maintenance_evidence, "_validate_transaction_context", return_value="d" * 40),
                mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=capture_properties),
                mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[{"unit": "other.service", "job_type": "start", "job_state": "waiting"}]),
                mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[4321]),
                mock.patch.object(maintenance_evidence, "_journal", return_value=[{"message": "private failure detail"}]),
                mock.patch("builtins.print") as printed,
            ):
                digest, evidence = maintenance_evidence.capture(
                    app_dir=app,
                    source_sha="a" * 40,
                    bundle_sha="b" * 64,
                    output=output,
                    capture_run_id="12345",
                    capture_run_attempt="1",
                    security_run_id="12340",
                    security_run_attempt="2",
                )
            raw = output.read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertEqual(evidence["journal"][0]["message"], "private failure detail")
            self.assertEqual(evidence["unit"]["ExecMainStatus"], "17")
            self.assertEqual(evidence["unit"]["ExecMainPID"], "4321")
            self.assertEqual(evidence["timer"]["ActiveState"], "active")
            self.assertEqual(evidence["timer"]["UnitFileState"], "enabled")
            self.assertEqual(evidence["queued_jobs"][0]["unit"], "other.service")
            self.assertEqual(evidence["cgroup_pids"], [4321])
            self.assertIsNone(evidence["receipts"]["systemd_sha256"])
            self.assertFalse(evidence["receipts"]["companion_present"])
            self.assertEqual(evidence["receipts"]["candidate_source_sha"], "d" * 40)
            printed.assert_not_called()
            marker = io.StringIO()
            with (
                mock.patch.object(maintenance_evidence, "_durable_evidence_path", return_value=output),
                mock.patch.object(maintenance_evidence, "capture", return_value=(digest, evidence)),
                mock.patch("builtins.print", side_effect=lambda value: marker.write(value)),
            ):
                self.assertEqual(maintenance_evidence.main([
                    "capture_maintenance_failure", "--app-dir", str(app),
                    "--source-sha", "a" * 40, "--bundle-sha", "b" * 64,
                    "--capture-run-id", "12345", "--capture-run-attempt", "1",
                    "--security-run-id", "12340", "--security-run-attempt", "2",
                ]), 0)
            self.assertEqual(
                marker.getvalue(),
                f"MAINTENANCE_EVIDENCE schema=1 status=captured evidence_sha256={digest} service_state=failed invocation_bound=true timer_active=true timer_enabled=true queued_job_count=1 cgroup_member_count=1 host_bound=true historical_cause=unknown",
            )
            generated_diagnostic = root / "generated-diagnostic.json"
            error_output = io.StringIO()
            with (
                mock.patch.object(maintenance_evidence, "_durable_evidence_path", return_value=generated_diagnostic),
                mock.patch.object(maintenance_evidence, "capture", side_effect=maintenance_evidence.EvidenceError(
                    "systemd properties could not be read",
                    private_cause=maintenance_evidence._systemd_cause(
                        unit=maintenance_evidence.TIMER, reason="nonzero_exit",
                        returncode=1, stderr=b"private failure detail",
                    ),
                )),
                mock.patch("sys.stderr", error_output),
            ):
                exit_code = maintenance_evidence.main([
                    "capture_maintenance_failure", "--app-dir", str(app),
                    "--source-sha", "a" * 40, "--bundle-sha", "b" * 64,
                    "--capture-run-id", "12345", "--capture-run-attempt", "1",
                    "--security-run-id", "12340", "--security-run-attempt", "2",
                ])
            self.assertEqual(exit_code, 1)
            generated = json.loads(generated_diagnostic.read_text(encoding="ascii"))
            self.assertEqual(generated["kind"], "maintenance_failure_diagnostic")
            self.assertEqual(generated["stage"], "systemd_properties")
            self.assertEqual(generated["error_code"], "unit_properties_unavailable")
            self.assertEqual(generated["private_cause"]["unit"], "timer")
            self.assertEqual(generated["private_cause"]["reason"], "nonzero_exit")
            self.assertEqual(base64.b64decode(generated["private_cause"]["stderr_b64"]), b"private failure detail")
            self.assertNotIn("private failure detail", error_output.getvalue())
            diagnostic_path = output.with_name("diagnostic.json")
            diagnostic_path.write_text(json.dumps({
                "schema": 1,
                "kind": "maintenance_failure_diagnostic",
                "source_sha": "a" * 40,
                "bundle_sha256": "b" * 64,
                "capture_run_id": "12345",
                "capture_run_attempt": "1",
                "security_run_id": "12340",
                "security_run_attempt": "2",
                "captured_at_utc": "2026-10-16T00:00:00Z",
                "stage": "transaction_context",
                "error_code": "receipt_binding_mismatch",
            }), encoding="ascii")
            diagnostic_path.chmod(0o600)
            with self.assertRaises(maintenance_evidence.EvidenceError):
                maintenance_evidence._validate_evidence(
                    diagnostic_path, hashlib.sha256(diagnostic_path.read_bytes()).hexdigest(),
                    source_sha="a" * 40, bundle_sha="b" * 64,
                    capture_run_id="12345", capture_run_attempt="1",
                    security_run_id="12340", security_run_attempt="2",
                )
            releases = app / "releases"
            current, previous, candidate = (releases / name for name in ("current-a", "previous-b", "candidate-c"))
            current.mkdir(parents=True)
            previous.mkdir()
            candidate.mkdir()
            (candidate / "RELEASE.json").write_text(
                json.dumps({"source_git_commit": "d" * 40}) + "\n", encoding="ascii",
            )
            (candidate / "RELEASE.json").chmod(0o444)
            os.chmod(app, 0o755)
            os.chmod(releases, 0o755)
            os.chmod(app / "shared", 0o755)
            def identity(path: Path) -> dict[str, object]:
                metadata = path.stat()
                return {"dev": metadata.st_dev, "ino": metadata.st_ino}
            operation = {
                "operation_id": "a" * 32, "version": 2, "operation": "install", "phase": "recovery-restored",
                "app_dir": str(app), "current_before": str(current), "previous_before": str(previous),
                "candidate_release": str(candidate), "shared_venv": str(app / "shared/venv"),
                "peer": str(app / "shared/.venv-install-candidate-c.test"), "snapshot": str(candidate / ".rollback/shared-venv-before-install"),
                "transition": "none", "shared_before": None, "peer_before": None,
                "current_before_identity": identity(current), "previous_before_identity": identity(previous),
                "candidate_identity": identity(candidate), "remove_env_on_recovery": False,
                "service_state_before": {"deadlock-api": "active", "deadlock-worker": "inactive", "deadlock-web": "active"},
                "service_enabled_before": {"deadlock-api": "enabled", "deadlock-worker": "disabled", "deadlock-web": "enabled"},
                "quiesced_services": ["deadlock-api", "deadlock-worker", "deadlock-web"],
                "timer_active_before": True, "timer_enabled_before": "enabled", "systemd_state_before": None,
                "profile_access_cache_purge_proof": None,
            }
            self.assertEqual(
                maintenance_evidence._validate_transaction_context(
                    app, "current-a", "previous-b", operation, None,
                ), "d" * 40,
            )
            companion = {
                "schema": 1, "operation": "rollback", "operation_id": "a" * 32,
                "app_dir": str(app), "current_before": str(current),
                "previous_before": str(previous),
                "current_before_identity": identity(current),
                "previous_before_identity": identity(previous),
                "helper_digests": {}, "units": [],
            }
            with mock.patch.dict(
                maintenance_evidence._SYSTEMD_RECEIPT_VALIDATOR,
                {"_read_receipt": lambda _path: companion},
            ):
                self.assertEqual(
                    maintenance_evidence._validate_transaction_context(
                        app, "current-a", "previous-b", operation, companion,
                    ), "d" * 40,
                )
            for mutation in ("phase", "pointers"):
                with self.subTest(receipt_case=mutation):
                    changed = dict(operation)
                    pointer_current = "current-a"
                    if mutation == "phase":
                        changed["phase"] = "prepared"
                    else:
                        pointer_current = "candidate-c"
                    with self.assertRaises(maintenance_evidence.EvidenceError):
                        maintenance_evidence._validate_transaction_context(
                            app, pointer_current, "previous-b", changed, None,
                        )
        journal_row = json.dumps({
            "__REALTIME_TIMESTAMP": "1791763200000000",
            "PRIORITY": "3",
            "MESSAGE": "password=hunter token:abc123 Bearer qwerty auth",
            "_ENVIRONMENT": "SECRET=must-not-be-captured",
        }).encode("utf-8")
        with mock.patch.object(
            maintenance_evidence,
            "_run",
            return_value=subprocess.CompletedProcess(
                [], 0, journal_row + b"\n", b"private stderr",
            ),
        ):
            entries = maintenance_evidence._journal()
        self.assertEqual(set(entries[0]), {"realtime_timestamp", "priority", "message"})
        self.assertNotIn("hunter", entries[0]["message"])
        self.assertNotIn("abc123", entries[0]["message"])
        self.assertNotIn("qwerty", entries[0]["message"])
        self.assertNotIn("SECRET", str(entries))
        self.assertNotIn("private stderr", str(entries))
        with mock.patch.object(
            maintenance_evidence.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, b"No jobs running.\n", b""),
        ) as jobs_command:
            self.assertEqual(maintenance_evidence._queued_jobs(), [])
        self.assertEqual(
            jobs_command.call_args.args[0],
            [maintenance_evidence.SYSTEMCTL, "list-jobs", "--no-pager", "--all"],
        )
        self.assertEqual(jobs_command.call_args.kwargs["stderr"], subprocess.PIPE)
        with mock.patch.object(
            maintenance_evidence,
            "_run",
            return_value=subprocess.CompletedProcess([], 0, b"", b""),
        ) as journal_run:
            self.assertEqual(maintenance_evidence._journal(), [])
        self.assertEqual(
            journal_run.call_args.args[0],
            [maintenance_evidence.JOURNALCTL, "--unit", maintenance_evidence.UNIT,
             "--lines=100", "--output=json", "--no-pager", "--quiet", "--since=-24 hours"],
        )
        with mock.patch.object(
            maintenance_evidence,
            "_run",
            return_value=subprocess.CompletedProcess([], 1, journal_row + b"\n", b"private partial failure"),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as journal_error:
                maintenance_evidence._journal()
        self.assertEqual(journal_error.exception.private_cause["reason"], "nonzero_exit")
        self.assertEqual(journal_error.exception.private_cause["returncode"], 1)
        self.assertEqual(
            base64.b64decode(journal_error.exception.private_cause["stderr_b64"]),
            b"private partial failure",
        )
        for output, expected in (
            (b"No jobs running.\n", []),
            (b"JOB UNIT TYPE STATE\n1 deadlock-maintenance.service start waiting\n1 job listed.\n", [{"unit": "deadlock-maintenance.service", "job_type": "start", "job_state": "waiting"}]),
        ):
            with self.subTest(systemd_jobs=output):
                with mock.patch.object(
                    maintenance_evidence,
                    "_run",
                    return_value=subprocess.CompletedProcess([], 0, output, b""),
                ):
                    self.assertEqual(maintenance_evidence._queued_jobs(), expected)
        for malformed in (b"", b"garbage\n", b"JOB UNIT TYPE STATE\nmalformed\n", b"JOB UNIT TYPE STATE\n0 jobs listed.\n1 job listed.\n"):
            with self.subTest(malformed_jobs=malformed):
                with mock.patch.object(
                    maintenance_evidence,
                    "_run",
                    return_value=subprocess.CompletedProcess([], 0, malformed, b""),
                ):
                    with self.assertRaises(maintenance_evidence.EvidenceError):
                        maintenance_evidence._queued_jobs()
        malformed_table = b"JOB UNIT TYPE STATE\n0 jobs listed.\n"
        with mock.patch.object(
            maintenance_evidence,
            "_run",
            return_value=subprocess.CompletedProcess([], 0, malformed_table, b"private stderr"),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as caught:
                maintenance_evidence._queued_jobs()
        self.assertEqual(caught.exception.private_cause["reason"], "unexpected_zero_table")
        self.assertEqual(caught.exception.private_cause["command"], "systemctl_list_jobs")
        self.assertEqual(base64.b64decode(caught.exception.private_cause["stderr_b64"]), b"private stderr")
        self.assertTrue(maintenance_decrypt._valid_private_diagnostic_cause(caught.exception.private_cause))
        with mock.patch.object(
            maintenance_evidence,
            "_run",
            return_value=subprocess.CompletedProcess([], 7, b"partial stdout", b"private exit detail"),
        ):
            with self.assertRaises(maintenance_evidence.EvidenceError) as caught:
                maintenance_evidence._queued_jobs()
        self.assertEqual(caught.exception.private_cause["reason"], "nonzero_exit")
        self.assertEqual(caught.exception.private_cause["returncode"], 7)
        self.assertEqual(base64.b64decode(caught.exception.private_cause["stdout_b64"]), b"partial stdout")

    @unittest.skipUnless(os.geteuid() == 0, "idle transaction fixture requires root-owned evidence")
    def test_idle_transaction_state_binds_absence_through_capture_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "app"
            (app / "shared" / ".release-recovery").mkdir(parents=True, mode=0o755)
            os.chmod(app / "shared", 0o755)
            os.chmod(app / "shared" / ".release-recovery", 0o755)
            output = self._evidence_path(app)
            pointers = {"current": "current-a", "previous": "previous-b"}
            reset_called = False

            def properties(unit: str) -> dict[str, str]:
                value = self._properties(unit)
                if unit == maintenance_evidence.UNIT and reset_called:
                    value.update({"ActiveState": "inactive", "SubState": "dead", "Result": "success"})
                return value

            def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                nonlocal reset_called
                if command[1:3] == ["reset-failed", maintenance_evidence.UNIT]:
                    reset_called = True
                return subprocess.CompletedProcess(command, 0, b"", b"")

            with (
                mock.patch.object(maintenance_evidence, "_pointer", side_effect=lambda _app, name: pointers[name]),
                mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=properties),
                mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                mock.patch.object(maintenance_evidence, "_journal", return_value=[]),
                mock.patch.object(maintenance_evidence, "PRODUCTION_APP_DIR", str(app)),
                mock.patch.object(maintenance_evidence, "_run", side_effect=run) as systemd_run,
            ):
                digest, evidence_value = maintenance_evidence.capture(
                    app_dir=app,
                    source_sha="a" * 40,
                    bundle_sha="b" * 64,
                    output=output,
                    capture_run_id="12345",
                    capture_run_attempt="1",
                    security_run_id="12340",
                    security_run_attempt="2",
                )
                self.assertEqual(evidence_value["schema"], 2)
                self.assertEqual(evidence_value["pointers"], pointers)
                self.assertEqual(evidence_value["receipts"]["transaction_state"], "idle")
                self.assertNotIn("peer_identity", evidence_value["receipts"])
                self.assertIsNone(evidence_value["receipts"]["operation_sha256"])
                self.assertIsNone(evidence_value["receipts"]["systemd_sha256"])
                self.assertIsNone(evidence_value["receipts"]["candidate_source_sha"])
                validated = maintenance_evidence._validate_evidence(
                    output,
                    digest,
                    source_sha="a" * 40,
                    bundle_sha="b" * 64,
                    capture_run_id="12345",
                    capture_run_attempt="1",
                    security_run_id="12340",
                    security_run_attempt="2",
                )
                self.assertEqual(validated["receipts"]["transaction_state"], "idle")

                mutated = json.loads(output.read_text(encoding="ascii"))
                mutated["receipts"]["transaction_state"] = "recovery_restored"
                bad_evidence = output.with_name("bad-transaction-state.json")
                bad_evidence.write_text(json.dumps(mutated), encoding="ascii")
                bad_evidence.chmod(0o600)
                with self.assertRaises(maintenance_evidence.EvidenceError):
                    maintenance_evidence._validate_evidence(
                        bad_evidence,
                        hashlib.sha256(bad_evidence.read_bytes()).hexdigest(),
                        source_sha="a" * 40,
                        bundle_sha="b" * 64,
                        capture_run_id="12345",
                        capture_run_attempt="1",
                        security_run_id="12340",
                        security_run_attempt="2",
                    )

                maintenance_evidence.reset_failed(
                    app_dir=app,
                    source_sha="a" * 40,
                    bundle_sha="b" * 64,
                    evidence=output,
                    evidence_sha=digest,
                    capture_run_id="12345",
                    capture_run_attempt="1",
                    security_run_id="12340",
                    security_run_attempt="2",
                )
                self.assertEqual(
                    systemd_run.call_args.args[0],
                    ["/usr/bin/systemctl", "reset-failed", "deadlock-maintenance.service"],
                )

                appeared = app / "shared/.release-operation.json"
                appeared.write_text("{}\n", encoding="ascii")
                appeared.chmod(0o600)
                with self.assertRaises(maintenance_evidence.EvidenceError):
                    maintenance_evidence.reset_failed(
                        app_dir=app,
                        source_sha="a" * 40,
                        bundle_sha="b" * 64,
                        evidence=output,
                        evidence_sha=digest,
                        capture_run_id="12345",
                        capture_run_attempt="1",
                        security_run_id="12340",
                        security_run_attempt="2",
                    )
                self.assertEqual(systemd_run.call_count, 1)

            with self.assertRaises(maintenance_evidence.EvidenceError):
                maintenance_evidence._validate_transaction_context(
                    app, "current-a", "previous-b", None, {"schema": 1},
                )
            quiesce = app / "shared/.release-quiesce.json"
            quiesce.write_text("{}\n", encoding="ascii")
            with self.assertRaises(maintenance_evidence.EvidenceError):
                maintenance_evidence._validate_transaction_context(
                    app, "current-a", "previous-b", None, None,
                )

    def test_reset_rechecks_evidence_and_invokes_only_fixed_reset_failed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            evidence = self._evidence_path(app)
            reset_called = False

            def properties(unit: str) -> dict[str, str]:
                value = self._properties(unit)
                if unit == maintenance_evidence.UNIT and reset_called:
                    value.update({
                        "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                    })
                return value

            def run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                nonlocal reset_called
                if command[1:3] == ["reset-failed", maintenance_evidence.UNIT]:
                    reset_called = True
                return subprocess.CompletedProcess(command, 0, b"", b"")

            with (
                mock.patch.object(maintenance_evidence, "_validate_evidence", return_value={"pointers": {"current": "current-a", "previous": "previous-b"}, "receipts": {"operation_sha256": "b" * 64, "systemd_sha256": None, "companion_present": False, "candidate_source_sha": "d" * 40}, "host_id_sha256": hashlib.sha256(Path("/etc/machine-id").read_text(encoding="ascii").strip().encode("ascii")).hexdigest(), "unit": self._properties(maintenance_evidence.UNIT), "timer": self._properties(maintenance_evidence.TIMER)}),
                mock.patch.object(maintenance_evidence, "_pointer", side_effect=("current-a", "previous-b")),
                mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=(({}, "b" * 64), (None, None))),
                mock.patch.object(maintenance_evidence, "_validate_transaction_context", return_value="d" * 40),
                mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=properties),
                mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                mock.patch.object(maintenance_evidence, "_run", side_effect=run) as run,
            ):
                maintenance_evidence.reset_failed(
                    app_dir=app,
                    source_sha="a" * 40,
                    bundle_sha="b" * 64,
                    evidence=evidence,
                    evidence_sha="c" * 64,
                    capture_run_id="12345",
                    capture_run_attempt="1",
                    security_run_id="12340",
                    security_run_attempt="2",
                )
            run.assert_called_once_with(
                ["/usr/bin/systemctl", "reset-failed", "deadlock-maintenance.service"],
                maximum=4096,
            )
            acknowledgement_path = app / "shared" / ".release-recovery" / "maintenance-failure-acknowledgements" / ("a" * 40 + "-12345-1.json")
            acknowledgement = maintenance_evidence._read_acknowledgement(acknowledgement_path)
            self.assertEqual(acknowledgement["phase"], "complete")

    def test_reset_active_timer_restoration_and_crash_gap_are_retryable(self) -> None:
        cases = ("success", "stop-failure-after-pause", "timer-drift-after-pause", "reset-failure", "timer-start-failure", "ack-crash-after-reset")
        for case in cases:
            with self.subTest(reset_case=case), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                app = root / "app"
                app.mkdir()
                evidence = self._evidence_path(app)
                failed_unit = self._properties(maintenance_evidence.UNIT)
                expected_timer = self._properties(maintenance_evidence.TIMER)
                expected_timer.update({"ActiveState": "active", "UnitFileState": "enabled"})
                current_unit = dict(failed_unit)
                current_timer = dict(expected_timer)
                reset_calls = 0
                timer_starts = 0
                fail_ack_once = case == "ack-crash-after-reset"
                stop_failed_once = False
                reset_failed_once = False

                def properties(unit: str) -> dict[str, str]:
                    return current_unit if unit == maintenance_evidence.UNIT else current_timer

                def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                    nonlocal reset_calls, timer_starts, stop_failed_once, reset_failed_once
                    if command[1:3] == ["stop", maintenance_evidence.TIMER]:
                        current_timer["ActiveState"] = "inactive"
                        if case == "timer-drift-after-pause":
                            current_timer["UnitFileState"] = "disabled"
                        if case == "stop-failure-after-pause" and not stop_failed_once:
                            stop_failed_once = True
                            return subprocess.CompletedProcess(command, 1, b"", b"")
                    elif command[1:3] == ["start", maintenance_evidence.TIMER]:
                        timer_starts += 1
                        if case != "timer-start-failure" or timer_starts > 1:
                            current_timer["ActiveState"] = "active"
                        else:
                            return subprocess.CompletedProcess(command, 1, b"", b"")
                    elif command[1:3] == ["reset-failed", maintenance_evidence.UNIT]:
                        reset_calls += 1
                        if case == "reset-failure" and not reset_failed_once:
                            reset_failed_once = True
                            return subprocess.CompletedProcess(command, 1, b"", b"")
                        current_unit.update({"ActiveState": "inactive", "SubState": "dead", "Result": "success"})
                    return subprocess.CompletedProcess(command, 0, b"", b"")

                evidence_value = {
                    "pointers": {"current": "current-a", "previous": "previous-b"},
                    "receipts": {"operation_sha256": "b" * 64, "systemd_sha256": None, "companion_present": False, "candidate_source_sha": "d" * 40},
                    "host_id_sha256": hashlib.sha256(Path("/etc/machine-id").read_text(encoding="ascii").strip().encode("ascii")).hexdigest(),
                    "unit": failed_unit,
                    "timer": expected_timer,
                }
                real_write = maintenance_evidence._write_acknowledgement

                def write_ack(path: Path, value: dict[str, object], *, create: bool) -> None:
                    nonlocal fail_ack_once
                    if fail_ack_once and value.get("phase") == "unit_reset":
                        fail_ack_once = False
                        raise OSError("simulated acknowledgement write interruption")
                    real_write(path, value, create=create)

                kwargs = {
                    "app_dir": app,
                    "source_sha": "a" * 40,
                    "bundle_sha": "b" * 64,
                    "evidence": evidence,
                    "evidence_sha": "c" * 64,
                    "capture_run_id": "12345",
                    "capture_run_attempt": "1",
                    "security_run_id": "12340",
                    "security_run_attempt": "2",
                }
                common_mocks = (
                    mock.patch.object(maintenance_evidence, "_validate_evidence", return_value=evidence_value),
                    mock.patch.object(maintenance_evidence, "_pointer", side_effect=lambda _app, name: "current-a" if name == "current" else "previous-b"),
                    mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=lambda path: ({}, "b" * 64) if path.name == ".release-operation.json" else (None, None)),
                    mock.patch.object(maintenance_evidence, "_validate_transaction_context", return_value="d" * 40),
                    mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=properties),
                    mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                    mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                    mock.patch.object(maintenance_evidence, "_run", side_effect=run),
                    mock.patch.object(maintenance_evidence, "_write_acknowledgement", side_effect=write_ack),
                )
                with ExitStack() as stack:
                    for patcher in common_mocks:
                        stack.enter_context(patcher)
                    if case == "stop-failure-after-pause":
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(current_timer["ActiveState"], "active")
                        maintenance_evidence.reset_failed(**kwargs)
                    elif case == "timer-drift-after-pause":
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(reset_calls, 0)
                        self.assertEqual(current_timer["UnitFileState"], "disabled")
                    elif case == "reset-failure":
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(current_timer["ActiveState"], "active")
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(reset_calls, 1)
                    elif case == "timer-start-failure":
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(current_timer["ActiveState"], "inactive")
                        maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(reset_calls, 1)
                    elif case == "ack-crash-after-reset":
                        with self.assertRaises(OSError):
                            maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(current_unit["ActiveState"], "inactive")
                        self.assertEqual(current_timer["ActiveState"], "active")
                        maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(reset_calls, 1)
                    else:
                        maintenance_evidence.reset_failed(**kwargs)
                    acknowledgement_path = app / "shared" / ".release-recovery" / "maintenance-failure-acknowledgements" / ("a" * 40 + "-12345-1.json")
                    acknowledgement = maintenance_evidence._read_acknowledgement(acknowledgement_path)
                    if case == "timer-drift-after-pause":
                        self.assertEqual(acknowledgement["phase"], "prepared")
                    elif case == "reset-failure":
                        self.assertEqual(current_timer["ActiveState"], "active")
                        self.assertEqual(current_unit["ActiveState"], "failed")
                        self.assertEqual(acknowledgement["phase"], "reset_pending")
                    else:
                        self.assertEqual(current_timer["ActiveState"], "active")
                        self.assertEqual(current_unit["ActiveState"], "inactive")
                        self.assertEqual(reset_calls, 1)
                        self.assertEqual(acknowledgement["phase"], "complete")
                        acknowledgement_path.chmod(0o644)
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence._read_acknowledgement(acknowledgement_path)
                        acknowledgement_path.chmod(0o600)
                        hardlink = acknowledgement_path.with_name("unsafe-hardlink.json")
                        os.link(acknowledgement_path, hardlink)
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence._read_acknowledgement(acknowledgement_path)
                        hardlink.unlink()
                        starts_before_retry = timer_starts
                        maintenance_evidence.reset_failed(**kwargs)
                        self.assertEqual(reset_calls, 1)
                        self.assertEqual(timer_starts, starts_before_retry)

    def test_reset_refuses_receipt_drift_before_systemd_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            app.mkdir()
            evidence = self._evidence_path(app)
            for mutation in ("receipt", "live-main-pid", "enabled-timer", "unit-tuple-drift", "invocation-drift"):
                with self.subTest(reset_guard=mutation):
                    evidence_unit = self._properties(maintenance_evidence.UNIT)
                    evidence_timer = self._properties(maintenance_evidence.TIMER)
                    current_unit = dict(evidence_unit)
                    current_timer = dict(evidence_timer)
                    receipt_operation_sha = "b" * 64
                    if mutation == "live-main-pid":
                        current_unit["MainPID"] = "88"
                    elif mutation == "enabled-timer":
                        current_timer["UnitFileState"] = "enabled"
                    elif mutation == "unit-tuple-drift":
                        current_unit["ExecMainStatus"] = "18"
                    elif mutation == "invocation-drift":
                        current_unit["InvocationID"] = "2" * 32
                    with (
                        mock.patch.object(maintenance_evidence, "_validate_evidence", return_value={"pointers": {"current": "current-a", "previous": "previous-b"}, "receipts": {"operation_sha256": receipt_operation_sha, "systemd_sha256": None, "companion_present": False, "candidate_source_sha": "d" * 40}, "unit": evidence_unit, "timer": evidence_timer}),
                        mock.patch.object(maintenance_evidence, "_pointer", side_effect=("current-a", "previous-b")),
                        mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=(({}, "d" * 64), (None, None)) if mutation == "receipt" else (({}, receipt_operation_sha), (None, None))),
                        mock.patch.object(maintenance_evidence, "_validate_transaction_context", return_value="d" * 40),
                        mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=lambda unit: current_unit if unit == maintenance_evidence.UNIT else current_timer),
                        mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                        mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                        mock.patch.object(maintenance_evidence, "_run") as run,
                    ):
                        with self.assertRaises(maintenance_evidence.EvidenceError):
                            maintenance_evidence.reset_failed(
                                app_dir=app,
                                source_sha="a" * 40,
                                bundle_sha="b" * 64,
                                evidence=evidence,
                                evidence_sha="e" * 64,
                                capture_run_id="12345",
                                capture_run_attempt="1",
                                security_run_id="12340",
                                security_run_attempt="2",
                            )
                    run.assert_not_called()

    def test_p12_timer_contract_binds_loaded_units_and_excludes_monotonic_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            timer_path = root / "deadlock-maintenance.timer"
            service_path = root / "deadlock-maintenance.service"
            timer_bytes = b"fixed P12 timer source\n"
            service_bytes = b"fixed P12 service source\n"
            timer_path.write_bytes(timer_bytes)
            service_path.write_bytes(service_bytes)
            timer_path.chmod(0o644)
            service_path.chmod(0o644)
            timer_properties = {
                "Id": maintenance_evidence.TIMER,
                "FragmentPath": str(timer_path),
                "DropInPaths": "",
                "NeedDaemonReload": "no",
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "waiting",
                "Unit": maintenance_evidence.UNIT,
                "UnitFileState": "enabled",
                "Persistent": "yes",
                "RandomizedDelayUSec": "30min",
                "AccuracyUSec": "1min",
                "TimersCalendar": "{ OnCalendar=*-*-* 04:15:00 ; next_elapse=Fri 2026-12-18 04:15:00 EET }",
                "NextElapseUSecMonotonic": "0",
            }
            service_properties = {
                "Id": maintenance_evidence.UNIT,
                "FragmentPath": str(service_path),
                "DropInPaths": "",
                "NeedDaemonReload": "no",
                "LoadState": "loaded",
                "UnitFileState": "static",
                "ExecStart": (
                    f"{{ path={maintenance_evidence.P12_SERVICE_EXEC_ARGV[0]} ; argv[]="
                    f"{shlex.join(maintenance_evidence.P12_SERVICE_EXEC_ARGV)} ; ignore_errors=no ; "
                    "start_time=[Thu 2026-12-17 04:27:48 EET] "
                    "stop_time=[Thu 2026-12-17 04:27:49 EET] pid=2623291 code=exited status=1 }"
                ),
            }

            def result(properties: dict[str, str], argv: list[str]) -> subprocess.CompletedProcess[bytes]:
                raw = "".join(f"{key}={value}\n" for key, value in properties.items()).encode("utf-8")
                return subprocess.CompletedProcess(argv, 0, raw, b"")

            def systemctl(properties: dict[str, str]):
                def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                    selected = timer_properties if argv[2] == maintenance_evidence.TIMER else properties
                    return result(selected, argv)
                return run

            with (
                mock.patch.object(maintenance_evidence, "P12_TIMER_FRAGMENT", timer_path),
                mock.patch.object(maintenance_evidence, "P12_TIMER_FRAGMENT_SHA256", hashlib.sha256(timer_bytes).hexdigest()),
                mock.patch.object(maintenance_evidence, "P12_SERVICE_FRAGMENT", service_path),
                mock.patch.object(maintenance_evidence, "P12_SERVICE_FRAGMENT_SHA256", hashlib.sha256(service_bytes).hexdigest()),
                mock.patch.object(maintenance_evidence, "P12_UNIT_OWNER_UID", os.geteuid()),
                mock.patch.object(maintenance_evidence, "P12_UNIT_OWNER_GID", os.getegid()),
                mock.patch.object(maintenance_evidence, "_run", side_effect=systemctl(service_properties)),
            ):
                maintenance_evidence._require_p12_timer_contract()

                for field, rejected in (
                    ("TimersMonotonic", "0"),
                    ("TimersMonotonic", "[]"),
                    ("DropInPaths", "/etc/systemd/system/deadlock-maintenance.timer.d/override.conf"),
                ):
                    previous = timer_properties.get(field)
                    timer_properties[field] = rejected
                    with self.assertRaises(maintenance_evidence.EvidenceError):
                        maintenance_evidence._require_p12_timer_contract()
                    if previous is None:
                        timer_properties.pop(field)
                    else:
                        timer_properties[field] = previous

                original_exec = service_properties["ExecStart"]
                service_properties["ExecStart"] = original_exec.replace(" --apply ", " --version ")
                with self.assertRaises(maintenance_evidence.EvidenceError):
                    maintenance_evidence._require_p12_timer_contract()
                service_properties["ExecStart"] = original_exec

                service_path.write_bytes(service_bytes + b"tampered\n")
                with self.assertRaises(maintenance_evidence.EvidenceError):
                    maintenance_evidence._require_p12_timer_contract()

    def test_p12_sidecar_only_capture_and_reset_are_exact_and_ack_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            app = root / "app"
            releases = app / "releases"
            shared = app / "shared"
            releases.mkdir(parents=True)
            shared.mkdir()
            os.chmod(app, 0o755)
            os.chmod(releases, 0o755)
            os.chmod(shared, 0o755)
            paths = {
                maintenance_evidence.P12_RELEASE_SLUG: maintenance_evidence.P12_SOURCE_SHA,
                maintenance_evidence.P9_RELEASE_SLUG: maintenance_evidence.P9_SOURCE_SHA,
                "gha-49900000000-1-aaaaaaaaaaaa": "a" * 40,
            }
            identities: dict[str, dict[str, int]] = {}
            for slug, source in paths.items():
                release = releases / slug
                release.mkdir()
                (release / "RELEASE.json").write_text(
                    json.dumps({"source_git_commit": source}) + "\n", encoding="ascii",
                )
                (release / "RELEASE.json").chmod(0o444)
                metadata = release.stat()
                identities[slug] = {"dev": metadata.st_dev, "ino": metadata.st_ino}
            (app / "current").symlink_to(f"releases/{maintenance_evidence.P12_RELEASE_SLUG}")
            (app / "previous").symlink_to(f"releases/{maintenance_evidence.P9_RELEASE_SLUG}")
            helper_digests = {
                relative: hashlib.sha256(relative.encode("ascii")).hexdigest()
                for relative in maintenance_evidence._SYSTEMD_RECEIPT_VALIDATOR["HELPER_RELATIVE_PATHS"]
            }
            sidecar = {
                "schema": 1,
                "operation": "rollback",
                "operation_id": maintenance_evidence.P12_INSTALL_OPERATION_ID,
                "app_dir": str(app),
                "current_before": str(releases / maintenance_evidence.P9_RELEASE_SLUG),
                "previous_before": str(releases / "gha-49900000000-1-aaaaaaaaaaaa"),
                "current_before_identity": identities[maintenance_evidence.P9_RELEASE_SLUG],
                "previous_before_identity": identities["gha-49900000000-1-aaaaaaaaaaaa"],
                "helper_digests": {"current_before": helper_digests},
                "units": [
                    {"name": name, "active": "active", "enabled": "static"}
                    for name in sidecar_disposition.OWNED_UNITS
                ],
            }
            sidecar_raw = (json.dumps(sidecar, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
            sidecar_sha = hashlib.sha256(sidecar_raw).hexdigest()
            sidecar_path = shared / ".release-systemd-state.json"
            sidecar_path.write_bytes(sidecar_raw)
            sidecar_path.chmod(0o600)
            output = self._evidence_path(app, source_sha="b" * 40)
            unit = self._properties(maintenance_evidence.UNIT)
            unit.update({
                "ActiveState": "failed", "SubState": "failed", "Result": "exit-code",
                "ExecMainCode": "1", "ExecMainStatus": "1", "MainPID": "0",
                "UnitFileState": "static",
            })
            timer = self._properties(maintenance_evidence.TIMER)
            timer.update({"ActiveState": "active", "SubState": "waiting", "UnitFileState": "enabled"})
            current_unit = dict(unit)
            current_timer = dict(timer)
            commands: list[list[str]] = []
            timer_deadline = (datetime.now().astimezone() + timedelta(hours=2)).strftime(
                "%a %Y-%m-%d %H:%M:%S %Z",
            )

            def properties(name: str) -> dict[str, str]:
                return current_unit if name == maintenance_evidence.UNIT else current_timer

            def run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                commands.append(command)
                if command[1:3] == ["stop", maintenance_evidence.TIMER]:
                    current_timer["ActiveState"] = "inactive"
                elif command[1:3] == ["start", maintenance_evidence.TIMER]:
                    current_timer["ActiveState"] = "active"
                elif command[1:3] == ["reset-failed", maintenance_evidence.UNIT]:
                    current_unit.update({
                        "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                    })
                return subprocess.CompletedProcess(command, 0, b"", b"")

            def read_receipt(path: Path) -> tuple[dict[str, object] | None, str | None]:
                if path.name == ".release-operation.json":
                    return None, None
                if path.name == ".release-systemd-state.json":
                    return sidecar, hashlib.sha256(path.read_bytes()).hexdigest()
                raise AssertionError("unexpected receipt path")

            with (
                mock.patch.object(maintenance_evidence, "PRODUCTION_APP_DIR", str(app)),
                mock.patch.object(maintenance_evidence, "P12_SIDECAR_SHA256", sidecar_sha),
                mock.patch.object(maintenance_evidence, "P12_SIDECAR_SIZE", len(sidecar_raw)),
                mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=read_receipt),
                mock.patch.dict(maintenance_evidence._SYSTEMD_RECEIPT_VALIDATOR, {
                    "_read_receipt": lambda _path: sidecar,
                    "_helper_digests": lambda _release: helper_digests,
                }),
                mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=properties),
                mock.patch.object(maintenance_evidence, "_require_p12_timer_contract"),
                mock.patch.object(maintenance_evidence, "_timer_next_elapse", return_value=timer_deadline),
                mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                mock.patch.object(maintenance_evidence, "_journal", return_value=[]),
                mock.patch.object(maintenance_evidence, "_run", side_effect=run),
            ):
                digest, captured = maintenance_evidence.capture(
                    app_dir=app, source_sha="b" * 40, bundle_sha="c" * 64,
                    output=output, capture_run_id="12345", capture_run_attempt="1",
                    security_run_id="12340", security_run_attempt="2",
                )
                self.assertEqual(captured["schema"], 3)
                self.assertEqual(captured["receipts"]["transaction_state"], "p12_sidecar_only")
                self.assertEqual(captured["receipts"]["systemd_sha256"], sidecar_sha)
                self.assertEqual(captured["receipts"]["candidate_source_sha"], maintenance_evidence.P12_SOURCE_SHA)
                self.assertEqual(captured["receipts"]["candidate_identity"], identities[maintenance_evidence.P12_RELEASE_SLUG])
                self.assertEqual(captured["receipts"]["peer_identity"], identities[maintenance_evidence.P9_RELEASE_SLUG])
                validated = maintenance_evidence._validate_evidence(
                    output, digest, source_sha="b" * 40, bundle_sha="c" * 64,
                    capture_run_id="12345", capture_run_attempt="1",
                    security_run_id="12340", security_run_attempt="2",
                )
                self.assertEqual(validated["receipts"]["transaction_state"], "p12_sidecar_only")
                reset = maintenance_evidence.reset_failed(
                    app_dir=app, source_sha="b" * 40, bundle_sha="c" * 64,
                    evidence=output, evidence_sha=digest, capture_run_id="12345",
                    capture_run_attempt="1", security_run_id="12340",
                    security_run_attempt="2",
                )
            self.assertEqual(reset["receipts"]["transaction_state"], "p12_sidecar_only")
            self.assertEqual(
                [command[1:3] for command in commands],
                [["reset-failed", maintenance_evidence.UNIT]],
            )
            self.assertEqual(current_timer["ActiveState"], "active")
            self.assertEqual(current_timer["UnitFileState"], "enabled")
            self.assertEqual(current_unit["ActiveState"], "inactive")
            self.assertTrue(sidecar_path.exists())
            self.assertFalse(any(command[1:2] == ["start"] and command[2:3] == [maintenance_evidence.UNIT] for command in commands))
            commands.clear()
            sidecar_path.write_bytes(sidecar_raw + b" ")
            with (
                mock.patch.object(maintenance_evidence, "PRODUCTION_APP_DIR", str(app)),
                mock.patch.object(maintenance_evidence, "P12_SIDECAR_SHA256", sidecar_sha),
                mock.patch.object(maintenance_evidence, "P12_SIDECAR_SIZE", len(sidecar_raw)),
                mock.patch.object(maintenance_evidence, "_read_receipt", side_effect=read_receipt),
                mock.patch.dict(maintenance_evidence._SYSTEMD_RECEIPT_VALIDATOR, {
                        "_read_receipt": lambda _path: sidecar,
                        "_helper_digests": lambda _release: helper_digests,
                }),
                mock.patch.object(maintenance_evidence, "_systemd_properties", side_effect=properties),
                mock.patch.object(maintenance_evidence, "_require_p12_timer_contract"),
                mock.patch.object(maintenance_evidence, "_timer_next_elapse", return_value=timer_deadline),
                mock.patch.object(maintenance_evidence, "_queued_jobs", return_value=[]),
                mock.patch.object(maintenance_evidence, "_cgroup_members", return_value=[]),
                mock.patch.object(maintenance_evidence, "_run", side_effect=run),
            ):
                with self.assertRaises(maintenance_evidence.EvidenceError):
                    maintenance_evidence.reset_failed(
                        app_dir=app, source_sha="b" * 40, bundle_sha="c" * 64,
                        evidence=output, evidence_sha=digest, capture_run_id="12345",
                        capture_run_attempt="1", security_run_id="12340",
                        security_run_attempt="2",
                    )
            self.assertEqual(commands, [])


if __name__ == "__main__":
    unittest.main()
