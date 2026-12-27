from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

from tools import platform_release_systemd_state


REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "platform/tools/platform_release_systemd_state.py"
UNITS = (
    "deadlock-api.service",
    "deadlock-worker.service",
    "deadlock-web.service",
    "deadlock-maintenance.service",
    "deadlock-maintenance.timer",
    "deadlock-logrotate.service",
    "deadlock-logrotate.timer",
    "deadlock-offsite-backup.service",
    "deadlock-offsite-backup.timer",
    "deadlock-cloudflare-ips.service",
    "deadlock-cloudflare-ips.timer",
    "deadlock-health-monitor.service",
    "deadlock-health-monitor.timer",
)
STATIC_UNITS = {
    "deadlock-maintenance.service",
    "deadlock-logrotate.service",
    "deadlock-offsite-backup.service",
    "deadlock-cloudflare-ips.service",
    "deadlock-health-monitor.service",
}
HELPER_PATHS = (
    "platform_install_systemd_units.sh",
    "platform_install_nginx.py",
    "platform_deploy_smoke.py",
    "platform_live_qa_runtime_install.py",
    "platform_install_logging.sh",
    "platform_prepare_service_user.sh",
    "platform_render_service_envs.py",
    "platform_deploy_smoke_impl.py",
    "platform_safe_env_exec.py",
    "platform_release_restore_runtime.sh",
    "platform_release_systemd_state.py",
    "platform_release_transaction.py",
    "platform_release_lock.sh",
)


class PlatformReleaseSystemdStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertEqual(
            tuple(f"tools/{name}" for name in HELPER_PATHS),
            platform_release_systemd_state.HELPER_RELATIVE_PATHS,
        )
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.app = self.root / "platform-app"
        self.releases = self.app / "releases"
        self.shared = self.app / "shared"
        self.releases.mkdir(parents=True)
        self.shared.mkdir()
        self.current = self.releases / "current"
        self.previous = self.releases / "previous"
        self.candidate = self.releases / "candidate"
        self.current.mkdir()
        self.previous.mkdir()
        self.candidate.mkdir()
        for release in (self.current, self.previous, self.candidate):
            tools = release / "tools"
            tools.mkdir()
            for name in HELPER_PATHS:
                helper = tools / name
                helper.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="ascii")
                helper.chmod(0o755)
        self.state_path = self.root / "systemd-state.json"
        self.enabled_path = self.root / "systemd-enabled.json"
        self.log_path = self.root / "systemctl.log"
        self.fail_marker = self.root / "fail-once"
        self.fake_systemctl = self.root / "systemctl"
        self._write_fake_systemctl()
        self.helper = self.root / "platform_release_systemd_state.py"
        helper_source = HELPER.read_text(encoding="utf-8")
        helper_source = helper_source.replace(
            'SYSTEMCTL: Final = "/usr/bin/systemctl"',
            f"SYSTEMCTL: Final = {str(self.fake_systemctl)!r}",
            1,
        )
        self.helper.write_text(helper_source, encoding="utf-8")
        self.helper.chmod(0o755)
        self.receipt = self.shared / ".release-systemd-state.json"

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _assert_stable_config_v2_keeps_effective_argv_but_ignores_exec_status_metadata(self) -> None:
        def exec_start(*, start: str, stop: str, pid: str, argv: str) -> str:
            return (
                "{ path=/usr/bin/python3 ; argv[]=" + argv
                + " ; ignore_errors=no ; start_time=[" + start + "] ; stop_time=[" + stop
                + "] ; pid=" + pid + " ; code=exited ; status=0 }"
            )

        first = exec_start(
            start="Mon 2026-12-14 10:00:00 EET", stop="Mon 2026-12-14 10:00:01 EET",
            pid="123", argv="/usr/bin/python3 -I -B /opt/oldsparky/platform/current/tools/run.py",
        )
        restarted = exec_start(
            start="Tue 2026-12-15 11:00:00 EET", stop="Tue 2026-12-15 11:00:01 EET",
            pid="456", argv="/usr/bin/python3 -I -B /opt/oldsparky/platform/current/tools/run.py",
        )
        changed_command = exec_start(
            start="Tue 2026-12-15 11:00:00 EET", stop="Tue 2026-12-15 11:00:01 EET",
            pid="456", argv="/usr/bin/python3 -I -B /tmp/unexpected.py",
        )
        first_command = platform_release_systemd_state._canonical_unit_exec_start(first)
        restarted_command = platform_release_systemd_state._canonical_unit_exec_start(restarted)
        changed = platform_release_systemd_state._canonical_unit_exec_start(changed_command)
        self.assertEqual(first_command, restarted_command)
        self.assertNotEqual(first_command, changed)

        first_row = platform_release_systemd_state._unit_config_digest_row(
            "deadlock-api.service", {"ExecStart": first_command, "Environment": "A=B"},
            "a" * 64, stable_v2=True,
        )
        restarted_row = platform_release_systemd_state._unit_config_digest_row(
            "deadlock-api.service", {"ExecStart": restarted_command, "Environment": "A=B"},
            "a" * 64, stable_v2=True,
        )
        changed_row = platform_release_systemd_state._unit_config_digest_row(
            "deadlock-api.service", {"ExecStart": changed, "Environment": "A=B"},
            "a" * 64, stable_v2=True,
        )
        source_drift_row = platform_release_systemd_state._unit_config_digest_row(
            "deadlock-api.service", {"ExecStart": first_command, "Environment": "A=B"},
            "b" * 64, stable_v2=True,
        )
        self.assertEqual(first_row, restarted_row)
        self.assertNotEqual(first_row, changed_row)
        self.assertNotEqual(first_row, source_drift_row)
        source = (
            b"[Service]\nUser=oldsparky-api\nGroup=oldsparky-api\n"
            b"WorkingDirectory=/opt/oldsparky/platform/current\n"
            b"Environment=PLATFORM_RUNTIME_SERVICE=api\n"
            b"ExecStart=/opt/oldsparky/platform/current/tools/platform_run_api.sh\n"
        )
        source_projection = platform_release_systemd_state._stable_v2_source_properties(
            "deadlock-api.service", source,
            expected_path="/etc/systemd/system/deadlock-api.service",
            unit_file_state="enabled", timer_target=None,
        )
        self.assertEqual(source_projection["Environment"], ["PLATFORM_RUNTIME_SERVICE=api"])
        self.assertEqual(
            source_projection["ExecStart"],
            [{
                "path": "/opt/oldsparky/platform/current/tools/platform_run_api.sh",
                "argv": ["/opt/oldsparky/platform/current/tools/platform_run_api.sh"],
                "ignore_errors": "no",
            }],
        )
        with self.assertRaises(platform_release_systemd_state.StateError):
            platform_release_systemd_state._stable_v2_source_properties(
                "deadlock-api.service", source.replace(b"ExecStart=", b"ExecStart=-", 1),
                expected_path="/etc/systemd/system/deadlock-api.service",
                unit_file_state="enabled", timer_target=None,
            )
        with self.assertRaises(platform_release_systemd_state.StateError):
            platform_release_systemd_state._canonical_unit_exec_start("{ path=/usr/bin/python3 }")

    def _assert_stable_config_v2_digest_uses_release_source_and_is_restart_stable(self) -> None:
        app = self.root / "v2-app"
        releases = app / "releases"
        release = releases / "gha-123-1-aaaaaaaaaaaa"
        source_root = release / "deploy" / "systemd"
        installed_root = self.root / "v2-installed-systemd"
        trusted_tools_dir = self.root / "v2-trusted-tools"
        release_pin = release / "contracts" / "host_tools_pin.json"
        release_pin.parent.mkdir(parents=True)
        pin = {
            "schema": 1, "repository": "StrayForest/old_sparky",
            "host_tools_sha": "a" * 40, "closure": [],
        }
        pin_raw = json.dumps(pin, separators=(",", ":")).encode("ascii")
        release_pin.write_bytes(pin_raw)
        release_pin.chmod(0o444)
        trusted_tools_dir.mkdir(parents=True)
        helper_source = trusted_tools_dir / "platform_release_systemd_state.py"
        helper_source.write_text("# fixture\n", encoding="ascii")
        dispatcher_source = trusted_tools_dir / "platform_workflow_remote_dispatch.py"
        dispatcher_source.write_text("# fixture\n", encoding="ascii")
        dispatcher_source.chmod(0o555)
        expected_stdout = (
            "HOST_RELEASE_PIN status=verified "
            f"release_slug={release.name} host_tools_sha={'a' * 40} "
            "toolset_version=production-host-tools-v5\n"
        )
        with (
            mock.patch.object(platform_release_systemd_state, "__file__", str(helper_source)),
            mock.patch.object(
                platform_release_systemd_state.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=expected_stdout, stderr="",
                ),
            ) as run_dispatcher,
        ):
            resolved_tools = platform_release_systemd_state._release_pinned_host_tools_dir(app, release)
        self.assertEqual(resolved_tools, app / "shared" / "host-tools" / ("a" * 40))
        self.assertEqual(
            run_dispatcher.call_args.args[0],
            [
                "/usr/bin/python3", "-I", "-B", str(dispatcher_source),
                "host-verify-release-pin", release.name,
            ],
        )
        source_root.mkdir(parents=True)
        installed_root.mkdir()
        unit_states = {
            "deadlock-api.service": "enabled",
            "deadlock-web.service": "enabled",
            "deadlock-worker.service": "enabled",
            "deadlock-cloudflare-ips.service": "static",
            "deadlock-maintenance.service": "static",
            "deadlock-logrotate.service": "static",
            "deadlock-offsite-backup.service": "static",
            "deadlock-health-monitor.service": "static",
            "deadlock-operator-storage-retention.service": "static",
            "deadlock-cloudflare-ips.timer": "enabled",
            "deadlock-maintenance.timer": "enabled",
            "deadlock-logrotate.timer": "enabled",
            "deadlock-health-monitor.timer": "enabled",
            "deadlock-operator-storage-retention.timer": "enabled",
            "deadlock-offsite-backup.timer": "disabled",
        }
        timer_targets = {
            "deadlock-cloudflare-ips.timer": "deadlock-cloudflare-ips.service",
            "deadlock-maintenance.timer": "deadlock-maintenance.service",
            "deadlock-logrotate.timer": "deadlock-logrotate.service",
            "deadlock-health-monitor.timer": "deadlock-health-monitor.service",
            "deadlock-operator-storage-retention.timer": "deadlock-operator-storage-retention.service",
            "deadlock-offsite-backup.timer": "deadlock-offsite-backup.service",
        }
        service_units = {unit for unit in unit_states if unit.endswith(".service")}
        for unit in unit_states:
            if unit == platform_release_systemd_state.CLOUDFLARE_UNIT:
                source_bytes = platform_release_systemd_state.render_trusted_cloudflare_service(
                    app, trusted_tools_dir,
                )
            elif unit in service_units:
                source_bytes = (
                    b"[Service]\nUser=root\nGroup=root\nWorkingDirectory=/\n"
                    b"Environment=PLATFORM_TEST_MODE=isolated\nExecStart=/usr/bin/true\n"
                )
            else:
                source_bytes = f"[Timer]\nUnit={timer_targets[unit]}\n".encode("ascii")
            source_path = source_root / unit
            source_path.write_bytes(source_bytes)
            source_path.chmod(0o644)
            installed_path = installed_root / unit
            installed_path.write_bytes(source_bytes)
            installed_path.chmod(0o644)

        phase = {"restart": 0, "wrong_command": False}

        def fake_show(unit: str, properties: tuple[str, ...]) -> dict[str, str]:
            expected_path = installed_root / unit
            result = {
                "Id": unit,
                "FragmentPath": str(expected_path),
                "DropInPaths": "",
                "NeedDaemonReload": "no",
                "LoadState": "loaded",
                "UnitFileState": unit_states[unit],
            }
            if unit.endswith(".timer"):
                result["Unit"] = timer_targets[unit]
            else:
                raw = expected_path.read_bytes()
                expected = platform_release_systemd_state._stable_v2_source_properties(
                    unit, raw, expected_path=str(expected_path),
                    unit_file_state=unit_states[unit], timer_target=None,
                )
                result.update({
                    key: str(expected[key])
                    for key in ("User", "Group", "WorkingDirectory")
                })
                result["Environment"] = " ".join(
                    shlex.quote(value) for value in expected["Environment"]
                )
                result["EnvironmentFiles"] = ""
                command = expected["ExecStart"][0]
                path = str(command["path"])
                argv = list(command["argv"])
                if phase["wrong_command"] and unit == "deadlock-api.service":
                    path = "/usr/bin/false"
                    argv[0] = path
                start = (
                    "Mon 2026-12-14 10:00:00 EET"
                    if phase["restart"] == 0 else "Tue 2026-12-15 11:00:00 EET"
                )
                pid = "123" if phase["restart"] == 0 else "456"
                result["ExecStart"] = (
                    "{ path=" + path + " ; argv[]="
                    + " ".join(shlex.quote(value) for value in argv)
                    + " ; ignore_errors=no ; start_time=[" + start + "] ; stop_time=[n/a]"
                    + " ; pid=" + pid + " ; code=(null) ; status=0/0 }"
                )
            return {key: result.get(key, "") for key in properties}

        with (
            mock.patch.object(platform_release_systemd_state, "SYSTEMD_UNIT_DIR", installed_root),
            mock.patch.object(
                platform_release_systemd_state, "_release_pinned_host_tools_dir",
                return_value=trusted_tools_dir,
            ) as resolve_tools,
            mock.patch.object(platform_release_systemd_state, "_fixed_show", side_effect=fake_show),
        ):
            first = platform_release_systemd_state.candidate_unit_config_digest(
                app, stable_policy="stable-config-v2", expected_release=release,
            )
            phase["restart"] = 1
            restarted = platform_release_systemd_state.candidate_unit_config_digest(
                app, stable_policy="stable-config-v2", expected_release=release,
            )
            self.assertEqual(first, restarted)
            self.assertEqual(resolve_tools.call_count, 2)
            phase["wrong_command"] = True
            with self.assertRaisesRegex(
                platform_release_systemd_state.StateError,
                "Effective service properties differ from immutable release source",
            ):
                platform_release_systemd_state.candidate_unit_config_digest(
                    app, stable_policy="stable-config-v2", expected_release=release,
                )
            phase["wrong_command"] = False
            (installed_root / "deadlock-api.service").write_bytes(b"[Service]\nExecStart=/usr/bin/false\n")
            with self.assertRaisesRegex(
                platform_release_systemd_state.StateError,
                "Installed service unit differs from immutable release source",
            ):
                platform_release_systemd_state.candidate_unit_config_digest(
                    app, stable_policy="stable-config-v2", expected_release=release,
                )

    def _write_fake_systemctl(self) -> None:
        active = {unit: "inactive" for unit in UNITS}
        active["deadlock-api.service"] = "active"
        active["deadlock-web.service"] = "active"
        active["deadlock-maintenance.timer"] = "active"
        enabled = {
            unit: (
                "static"
                if unit in STATIC_UNITS
                else "disabled"
                if unit
                in {
                    "deadlock-worker.service",
                    "deadlock-logrotate.timer",
                    "deadlock-offsite-backup.timer",
                    "deadlock-health-monitor.timer",
                }
                else "enabled"
            )
            for unit in UNITS
        }
        self.state_path.write_text(json.dumps(active, sort_keys=True), encoding="utf-8")
        self.enabled_path.write_text(
            json.dumps(enabled, sort_keys=True), encoding="utf-8"
        )
        self.log_path.write_text("", encoding="utf-8")
        self._initial_active = active
        self._initial_enabled = enabled
        self.fake_systemctl.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            f"state_path = Path({str(self.state_path)!r})\n"
            f"enabled_path = Path({str(self.enabled_path)!r})\n"
            f"log_path = Path({str(self.log_path)!r})\n"
            f"fail_marker = Path({str(self.fail_marker)!r})\n"
            "state = json.loads(state_path.read_text())\n"
            "enabled = json.loads(enabled_path.read_text())\n"
            "argv = sys.argv[1:]\n"
            "action = argv[0]\n"
            "unit = next((value for value in argv[1:] if not value.startswith('-')), '')\n"
            "if action == 'is-active':\n"
            "    value = state.get(unit, 'inactive')\n"
            "    print(value)\n"
            "    forced_unit = os.getenv('PLATFORM_TEST_ACTIVE_RC_UNIT')\n"
            "    forced_rc = os.getenv('PLATFORM_TEST_ACTIVE_RC')\n"
            "    if forced_unit == unit and forced_rc is not None:\n"
            "        raise SystemExit(int(forced_rc))\n"
            "    raise SystemExit(0 if value == 'active' else 3)\n"
            "if action == 'is-enabled':\n"
            "    value = enabled.get(unit, 'static')\n"
            "    print(value)\n"
            "    raise SystemExit(0 if value in {'enabled', 'static'} else 1)\n"
            "if action in {'enable', 'disable'}:\n"
            "    if os.getenv('PLATFORM_TEST_FAIL_ACTION') == action and not fail_marker.exists():\n"
            "        fail_marker.write_text('failed')\n"
            "        raise SystemExit(1)\n"
            "    if enabled.get(unit) != 'static':\n"
            "        enabled[unit] = 'enabled' if action == 'enable' else 'disabled'\n"
            "    log_path.open('a').write(f'{action} {unit}\\n')\n"
            "    enabled_path.write_text(json.dumps(enabled, sort_keys=True))\n"
            "    raise SystemExit(0)\n"
            "if action in {'start', 'stop', 'restart'}:\n"
            "    state[unit] = 'active' if action != 'stop' else 'inactive'\n"
            "    log_path.open('a').write(f'{action} {unit}\\n')\n"
            "    state_path.write_text(json.dumps(state, sort_keys=True))\n"
            "    raise SystemExit(0)\n"
            "if action == 'daemon-reload':\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        self.fake_systemctl.chmod(0o755)

    def run_helper(
        self, *args: str, env: dict[str, str] | None = None, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        command_env = os.environ.copy()
        command_env.update(env or {})
        result = subprocess.run(
            [str(self.helper), *args],
            cwd=REPO_ROOT,
            env=command_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if check and result.returncode != 0:
            self.fail(f"helper failed: {result.returncode}\n{result.stderr}")
        return result

    def capture(self) -> None:
        self.run_helper(
            "capture",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            "--current-before",
            str(self.current),
            "--previous-before",
            str(self.previous),
            "--operation-id",
            "a" * 32,
        )

    def test_capture_rejects_inactive_timer_with_rc4(self) -> None:
        result = self.run_helper(
            "capture",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            "--current-before",
            str(self.current),
            "--previous-before",
            str(self.previous),
            "--operation-id",
            "a" * 32,
            env={
                "PLATFORM_TEST_ACTIVE_RC_UNIT": "deadlock-cloudflare-ips.timer",
                "PLATFORM_TEST_ACTIVE_RC": "4",
            },
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt.exists())

    def write_install_transaction(self) -> Path:
        def identity(path: Path) -> dict[str, int]:
            metadata = path.stat()
            return {"dev": metadata.st_dev, "ino": metadata.st_ino}

        transaction = self.shared / ".release-operation.json"
        record = {
            "operation_id": "b" * 32,
            "version": 2,
            "operation": "install",
            "phase": "activation-pending",
            "app_dir": str(self.app),
            "current_before": str(self.current),
            "previous_before": str(self.previous),
            "candidate_release": str(self.candidate),
            "shared_venv": str(self.shared / "venv"),
            "peer": str(self.shared / ".venv-install-candidate"),
            "snapshot": str(self.candidate / ".rollback"),
            "transition": "exchange",
            "shared_before": None,
            "peer_before": identity(self.candidate),
            "current_before_identity": identity(self.current),
            "previous_before_identity": identity(self.previous),
            "candidate_identity": identity(self.candidate),
            "remove_env_on_recovery": False,
            "service_state_before": {
                "deadlock-api": "inactive",
                "deadlock-worker": "active",
                "deadlock-web": "inactive",
            },
            "service_enabled_before": {
                "deadlock-api": "disabled",
                "deadlock-worker": "enabled",
                "deadlock-web": "disabled",
            },
            "quiesced_services": [
                "deadlock-api",
                "deadlock-worker",
                "deadlock-web",
            ],
            "timer_active_before": True,
            "timer_enabled_before": "enabled",
            "profile_access_cache_purge_proof": None,
        }
        transaction.write_text(json.dumps(record, sort_keys=True) + "\n")
        transaction.chmod(0o600)
        return transaction

    def test_transaction_capture_binds_recorded_active_and_live_enabled_state(self) -> None:
        transaction = self.write_install_transaction()
        self.run_helper(
            "capture-transaction",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
        )

        current_record = json.loads(transaction.read_text(encoding="utf-8"))
        current_record["profile_access_cache_purge_proof"] = {
            "schema": 1,
            "operation_id": current_record["operation_id"],
            "operation": "install",
            "source_role": "candidate",
            "source_identity": current_record["candidate_identity"],
            "venv_identity": current_record["peer_before"],
            "scope": "tournament-profile-access-v1",
        }
        transaction.write_text(json.dumps(current_record, sort_keys=True) + "\n")
        transaction.chmod(0o600)
        proof_receipt = self.shared / ".release-systemd-state-purge-proof.json"
        self.run_helper(
            "capture-transaction",
            "--state",
            str(proof_receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
        )
        invalid_record = dict(current_record)
        invalid_proof = dict(current_record["profile_access_cache_purge_proof"])
        invalid_proof["scope"] = "tournament-profile-access-v2"
        invalid_record["profile_access_cache_purge_proof"] = invalid_proof
        invalid_transaction = self.shared / ".release-operation-invalid-proof.json"
        invalid_transaction.write_text(json.dumps(invalid_record, sort_keys=True) + "\n")
        invalid_transaction.chmod(0o600)
        invalid_receipt = self.shared / ".release-systemd-state-invalid-proof.json"
        result = self.run_helper(
            "capture-transaction",
            "--state",
            str(invalid_receipt),
            "--transaction",
            str(invalid_transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(invalid_receipt.exists())

    def test_initial_systemd_snapshot_rejects_empty_pointer_strings(self) -> None:
        transaction = self.write_install_transaction()
        record = json.loads(transaction.read_text(encoding="utf-8"))
        record["current_before"] = ""
        record["previous_before"] = ""
        record["current_before_identity"] = None
        record["previous_before_identity"] = None
        record["systemd_state_before"] = {
            unit: {"active": "inactive", "enabled": "disabled"}
            for unit in platform_release_systemd_state.INITIAL_SYSTEMD_UNITS
        }
        transaction.write_text(json.dumps(record, sort_keys=True) + "\n")
        transaction.chmod(0o600)
        result = self.run_helper(
            "capture-transaction",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.log_path.read_text(), "")

    def test_mismatched_valid_transaction_cannot_touch_systemd_or_clear_receipt(self) -> None:
        transaction = self.write_install_transaction()
        self.run_helper(
            "capture-transaction",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
        )
        mismatched = self.shared / ".release-operation-mismatched.json"
        mismatched_record = json.loads(transaction.read_text())
        mismatched_record["current_before"], mismatched_record["previous_before"] = (
            mismatched_record["previous_before"],
            mismatched_record["current_before"],
        )
        mismatched_record["current_before_identity"], mismatched_record[
            "previous_before_identity"
        ] = (
            mismatched_record["previous_before_identity"],
            mismatched_record["current_before_identity"],
        )
        mismatched.write_text(json.dumps(mismatched_record, sort_keys=True) + "\n")
        mismatched.chmod(0o600)

        mismatched_id = self.shared / ".release-operation-mismatched-id.json"
        mismatched_id_record = json.loads(transaction.read_text())
        mismatched_id_record["operation_id"] = "c" * 32
        mismatched_id.write_text(
            json.dumps(mismatched_id_record, sort_keys=True) + "\n"
        )
        mismatched_id.chmod(0o600)

        receipt_before = self.receipt.read_bytes()
        active_before = self.state_path.read_bytes()
        enabled_before = self.enabled_path.read_bytes()
        self.log_path.write_text("")

        for command in ("validate", "restore", "clear"):
            for transaction_path in (mismatched, mismatched_id):
                result = self.run_helper(
                    command,
                    "--state",
                    str(self.receipt),
                    "--transaction",
                    str(transaction_path),
                    "--app-dir",
                    str(self.app),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0, command)
                self.assertEqual(self.receipt.read_bytes(), receipt_before, command)
                self.assertEqual(self.state_path.read_bytes(), active_before, command)
                self.assertEqual(self.enabled_path.read_bytes(), enabled_before, command)
                self.assertEqual(self.log_path.read_text(), "", command)

    def test_tampered_release_helper_fails_before_systemd_side_effect(self) -> None:
        transaction = self.write_install_transaction()
        self.run_helper(
            "capture-transaction",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
        )
        helper = self.current / "tools/platform_install_nginx.py"
        helper.write_text("tampered\n", encoding="ascii")
        receipt_before = self.receipt.read_bytes()
        result = self.run_helper(
            "validate",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.receipt.read_bytes(), receipt_before)
        self.assertEqual(self.log_path.read_text(), "")

    def test_transaction_receipt_retry_restores_mixed_runtime_without_enabling_units(self) -> None:
        """The recovery receipt is the sole authority for both state dimensions."""

        transaction = self.write_install_transaction()
        self.run_helper(
            "capture-transaction",
            "--state",
            str(self.receipt),
            "--transaction",
            str(transaction),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app),
        )
        # Simulate an interrupted install that left every unit active and
        # enabled. Recovery must restore the recorded mixed state and never
        # issue an unconditional enable/start operation.
        self.state_path.write_text(
            json.dumps({unit: "active" for unit in UNITS}, sort_keys=True),
            encoding="utf-8",
        )
        self.enabled_path.write_text(
            json.dumps(
                {
                    unit: ("static" if unit in STATIC_UNITS else "enabled")
                    for unit in UNITS
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        self.log_path.write_text("", encoding="utf-8")

        self.run_helper(
            "restore",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )
        self.run_helper(
            "verify",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )

        expected_active = {
            item["name"]: item["active"]
            for item in json.loads(self.receipt.read_text())["units"]
        }
        self.assertEqual(json.loads(self.state_path.read_text()), expected_active)
        self.assertEqual(
            json.loads(self.enabled_path.read_text()), self._initial_enabled
        )
        operations = self.log_path.read_text().splitlines()
        self.assertNotIn("start deadlock-api.service", operations)
        self.assertNotIn("enable --now", operations)
        self.assertTrue(self.receipt.exists())

        record = json.loads(self.receipt.read_text())
        units = {item["name"]: item for item in record["units"]}
        self.assertEqual(units["deadlock-api.service"]["active"], "inactive")
        self.assertEqual(units["deadlock-worker.service"]["active"], "active")
        self.assertEqual(units["deadlock-web.service"]["active"], "inactive")
        self.assertEqual(
            units["deadlock-cloudflare-ips.timer"]["active"], "active"
        )
        self.assertEqual(
            {unit: item["enabled"] for unit, item in units.items()},
            self._initial_enabled,
        )
        self.run_helper(
            "validate",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )

    def test_mixed_active_enabled_and_static_states_restore_without_legacy_touch(self) -> None:
        self.capture()
        changed_active = {unit: "active" for unit in UNITS}
        changed_enabled = {unit: "enabled" for unit in UNITS}
        for unit in STATIC_UNITS:
            changed_enabled[unit] = "static"
        self.state_path.write_text(json.dumps(changed_active, sort_keys=True))
        self.enabled_path.write_text(json.dumps(changed_enabled, sort_keys=True))
        legacy_before = {"legacy.service": "active"}
        legacy_path = self.root / "legacy.json"
        legacy_path.write_text(json.dumps(legacy_before, sort_keys=True))

        self.run_helper(
            "restore",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )

        self.assertEqual(json.loads(self.state_path.read_text()), self._initial_active)
        self.assertEqual(
            json.loads(self.enabled_path.read_text()), self._initial_enabled
        )
        self.assertEqual(json.loads(legacy_path.read_text()), legacy_before)
        self.assertNotIn("legacy.service", self.log_path.read_text())

    def test_malformed_receipt_fails_before_systemd_mutation(self) -> None:
        self.capture()
        record = json.loads(self.receipt.read_text())
        record["units"][0]["name"] = "legacy.service"
        self.receipt.write_text(json.dumps(record) + "\n")
        self.receipt.chmod(0o600)
        self.log_path.write_text("")

        result = self.run_helper(
            "restore",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.log_path.read_text(), "")
        self.assertTrue(self.receipt.exists())

    def test_unsupported_masked_state_fails_closed(self) -> None:
        enabled = json.loads(self.enabled_path.read_text())
        enabled["deadlock-api.service"] = "masked"
        self.enabled_path.write_text(json.dumps(enabled, sort_keys=True))

        result = self.run_helper(
            "capture",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            "--current-before",
            str(self.current),
            "--previous-before",
            str(self.previous),
            "--operation-id",
            "a" * 32,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.log_path.read_text(), "")

    def test_systemctl_metadata_and_status_mismatch_fail_before_receipt(self) -> None:
        unsafe_link = self.root / "systemctl-link"
        unsafe_link.symlink_to(self.fake_systemctl)
        result = self.run_helper(
            "capture",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            "--current-before",
            str(self.current),
            "--previous-before",
            str(self.previous),
            "--operation-id",
            "a" * 32,
            "--systemctl",
            str(unsafe_link),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.log_path.read_text(), "")

        self.fake_systemctl.chmod(0o775)
        result = self.run_helper(
            "capture",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            "--current-before",
            str(self.current),
            "--previous-before",
            str(self.previous),
            "--operation-id",
            "a" * 32,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.receipt.exists())

        self._assert_stable_config_v2_keeps_effective_argv_but_ignores_exec_status_metadata()
        self._assert_stable_config_v2_digest_uses_release_source_and_is_restart_stable()

    def test_systemctl_active_and_enabled_rc_pairs_are_closed(self) -> None:
        for index, (needle, replacement) in enumerate(
            (
                (
                    "raise SystemExit(0 if value == 'active' else 3)",
                    "raise SystemExit(3)",
                ),
                (
                    "raise SystemExit(0 if value in {'enabled', 'static'} else 1)",
                    "raise SystemExit(1)",
                ),
                (
                    "raise SystemExit(0 if value in {'enabled', 'static'} else 1)",
                    "raise SystemExit(3)",
                ),
            )
        ):
            if index:
                self.tearDown()
                self.setUp()
            source = self.fake_systemctl.read_text(encoding="utf-8")
            self.assertIn(needle, source)
            self.fake_systemctl.write_text(
                source.replace(needle, replacement, 1), encoding="utf-8"
            )
            self.fake_systemctl.chmod(0o755)
            result = self.run_helper(
                "capture",
                "--state",
                str(self.receipt),
                "--app-dir",
                str(self.app),
                "--current-before",
                str(self.current),
                "--previous-before",
                str(self.previous),
                "--operation-id",
                "a" * 32,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(self.receipt.exists())
            self.assertEqual(self.log_path.read_text(), "")

    def test_installer_or_enable_failure_retains_receipt_and_retry_is_idempotent(self) -> None:
        self.capture()
        changed_enabled = {unit: "disabled" for unit in UNITS}
        for unit in STATIC_UNITS:
            changed_enabled[unit] = "static"
        self.enabled_path.write_text(json.dumps(changed_enabled, sort_keys=True))
        result = self.run_helper(
            "restore-enabled",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
            env={"PLATFORM_TEST_FAIL_ACTION": "enable"},
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.receipt.exists())

        self.run_helper(
            "restore-enabled",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )
        self.assertEqual(
            json.loads(self.enabled_path.read_text()), self._initial_enabled
        )

    def test_clear_requires_valid_receipt_and_is_durable(self) -> None:
        self.capture()
        self.run_helper(
            "clear",
            "--state",
            str(self.receipt),
            "--app-dir",
            str(self.app),
        )
        self.assertFalse(self.receipt.exists())

    @staticmethod
    def _health_monitor_service_state(
        *,
        active: str = "inactive",
        substate: str = "dead",
        result: str = "success",
        invocation_id: str = "a" * 32,
        started: str = "2000000",
        finished: str = "2000100",
        exit_code: str = "1",
        exit_status: str = "0",
        main_pid: str = "0",
        control_pid: str = "0",
    ) -> dict[str, str]:
        return {
            "ActiveState": active,
            "SubState": substate,
            "Result": result,
            "ExecMainCode": exit_code,
            "ExecMainStatus": exit_status,
            "MainPID": main_pid,
            "ControlPID": control_pid,
            "InvocationID": invocation_id,
            "ExecMainStartTimestampMonotonic": started,
            "ExecMainExitTimestampMonotonic": finished,
        }

    @staticmethod
    def _health_monitor_timer_state(
        *,
        active: str = "active",
        substate: str = "waiting",
        enabled: str = "enabled",
        last_trigger: str = "0",
        next_elapse: str = "600s",
    ) -> dict[str, str]:
        return {
            "ActiveState": active,
            "SubState": substate,
            "UnitFileState": enabled,
            "LastTriggerUSecMonotonic": last_trigger,
            "NextElapseUSecMonotonic": next_elapse,
        }

    def _assert_job_table_admission(self) -> None:
        state = platform_release_systemd_state
        header = " JOB UNIT  TYPE STATE\n"
        row = "  23 unrelated.service start running\n"
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(
                state, "_health_monitor_identity",
                return_value=(self._health_monitor_service_state(), self._health_monitor_timer_state()),
            ),
            mock.patch.object(state, "_bounded_command") as command,
        ):
            command.return_value = (0, "No jobs running.\n")
            self.assertEqual(state._fixed_jobs(timeout=3), [])
            command.assert_called_once_with(
                [state.SYSTEMCTL_PATH, "list-jobs", "--no-pager", "--all"],
                maximum=32 * 1024, timeout=3,
            )
            for footer in ("", "1 job listed.\n", "\n1 jobs listed.\n"):
                with self.subTest(footer=footer):
                    command.return_value = (0, header + row + footer)
                    state._health_monitor_deploy_admission()
                    with self.assertRaisesRegex(state.StateError, "jobs prevent"):
                        state._health_monitor_baseline()
            for unit in (
                state.HEALTH_MONITOR_UNIT, state.HEALTH_MONITOR_TIMER,
                state.CLOUDFLARE_UNIT, state.CLOUDFLARE_TIMER,
            ):
                with self.subTest(unit=unit):
                    command.return_value = (0, header + row + f"24 {unit} stop waiting\n\n2 jobs listed.\n")
                    self.assertEqual(len(state._fixed_jobs()), 2)
                    if unit in {state.HEALTH_MONITOR_UNIT, state.HEALTH_MONITOR_TIMER}:
                        self.assertTrue(state._health_monitor_relevant_jobs_pending())
                    else:
                        self.assertFalse(state._fixed_pair_jobs_empty())
            for body in (
                "", "0 jobs listed.\n", row + "2 jobs listed.\n", row + "\n\n1 jobs listed.\n",
                row + "1 jobs listed.\n1 jobs listed.\n", row + "1 job listed.\n" + row,
                row + "1 jobs listed", row + row + "2 jobs listed.\n", row.rstrip(),
                row + "24 malformed\n", row + "24 bad.service start waiting extra\n",
                row + "24 x.service start waiting\r\n", "No jobs running.\n",
            ):
                with self.subTest(body=body):
                    command.return_value = (0, header + body)
                    with self.assertRaises(state.StateError):
                        state._fixed_jobs()
            command.return_value = (1, "No jobs running.\n")
            with self.assertRaises(state.StateError):
                state._fixed_jobs()

    def test_health_monitor_deploy_admission_requires_current_success_without_mutation(self) -> None:
        self._assert_job_table_admission()
        service = self._health_monitor_service_state()
        timer = self._health_monitor_timer_state()
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(service, timer),
            ),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
        ):
            platform_release_systemd_state._health_monitor_deploy_admission()

            failed = dict(
                service,
                ActiveState="failed",
                SubState="failed",
                Result="exit-code",
                ExecMainStatus="1",
            )
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(failed, timer),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._health_monitor_deploy_admission()

            never_run = dict(
                service,
                InvocationID="",
                ExecMainStartTimestampMonotonic="0",
                ExecMainExitTimestampMonotonic="0",
            )
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(never_run, timer),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._health_monitor_deploy_admission()

            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(service, dict(timer, ActiveState="inactive")),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._health_monitor_deploy_admission()

    def _assert_health_timer_precision(self) -> None:
        state = platform_release_systemd_state
        timer = self._health_monitor_timer_state(
            last_trigger="4month 1w 3d 2h 49min 613.921ms",
            next_elapse="4month 1w 3d 2h 54min 613.922ms",
        )
        service = self._health_monitor_service_state(started="11393340700000", finished="11393340900000")
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(state.time, "clock_gettime", return_value=11_393_340.0),
            mock.patch.object(state, "_health_monitor_identity", side_effect=[(service, timer)] * 2),
            mock.patch.object(state, "_health_monitor_relevant_jobs_pending", return_value=False),
        ):
            baseline = state._health_monitor_deploy_baseline()
        self.assertEqual(baseline["action"], "already-passed")
        self.assertEqual(baseline["last_trigger_usec_monotonic"], 11_393_340_613_921)
        self.assertEqual(baseline["next_elapse_usec_monotonic"], 11_393_640_613_922)

        for value, usec in (
            ("0.1ms", 100), ("0.01ms", 10), ("0.001ms", 1), ("999.999ms", 999_999),
            ("1.000001s", 1_000_001), ("1s 2ms 3us", 1_002_003),
        ):
            with self.subTest(value=value):
                self.assertEqual(state._health_timer_property_usec(value), usec)
        for value in (
            ".5ms", "1.ms", "1..2ms", "-1.2ms", "1.2msec", "1.0000ms", "0.0001ms",
            "1.0000001s", "1.5us", "1.5min", "1.5ms 1us", "1.5s 1ms", "1ms 1ms", "1us 1.1ms",
        ):
            with self.subTest(value=value), self.assertRaises(state.StateError):
                state._health_timer_property_usec(value)

    def test_health_monitor_deploy_baseline_waits_and_verifies_one_fresh_success(self) -> None:
        self._assert_health_timer_precision()
        near_timer = self._health_monitor_timer_state(next_elapse="5s")
        fired_timer = self._health_monitor_timer_state(
            last_trigger="1.5s", next_elapse="600s",
        )
        prior_success = self._health_monitor_service_state(
            invocation_id="c" * 32, started="500000", finished="500100",
        )
        active = self._health_monitor_service_state(
            active="activating",
            substate="start",
            started="1600000",
            finished="0",
            main_pid="123",
        )
        passed = self._health_monitor_service_state(
            invocation_id="b" * 32, started="1600000", finished="1700000",
        )
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(platform_release_systemd_state.time, "clock_gettime", return_value=1.0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                side_effect=[
                    (prior_success, near_timer), (prior_success, near_timer),
                    (prior_success, fired_timer), (prior_success, fired_timer),
                    (active, fired_timer), (passed, fired_timer), (passed, fired_timer),
                ],
            ),
            mock.patch.object(
                platform_release_systemd_state,
                "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
            mock.patch.object(platform_release_systemd_state.time, "sleep"),
        ):
            baseline = platform_release_systemd_state._health_monitor_deploy_baseline()
        self.assertEqual(baseline, {
            "schema": 1,
            "action": "already-passed",
            "invocation_id": "b" * 32,
            "observed_at_monotonic_usec": 1_000_000,
            "last_trigger_usec_monotonic": 1_500_000,
            "next_elapse_usec_monotonic": 600_000_000,
        })

        timer = self._health_monitor_timer_state()
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(platform_release_systemd_state.time, "clock_gettime", return_value=1.0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(prior_success, timer),
            ),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
        ):
            baseline = platform_release_systemd_state._health_monitor_deploy_baseline()
            self.assertEqual(baseline["action"], "start")
            fresh = self._health_monitor_service_state(
                invocation_id="d" * 32, started="1000001", finished="1000100",
            )
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(fresh, timer),
            ):
                platform_release_systemd_state._verify_health_monitor_deploy_success(json.dumps(baseline))

            # A timer tick between the baseline and controller start may fail
            # and then be overwritten by the explicit successful invocation.
            # The changed trigger still makes that proof fail closed.
            timer_raced = self._health_monitor_timer_state(
                last_trigger="1.5s", next_elapse="600s",
            )
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(fresh, timer_raced),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._verify_health_monitor_deploy_success(
                        json.dumps(baseline),
                    )

            slow_fresh = self._health_monitor_service_state(
                invocation_id="d" * 32, started="1000001", finished="14000000",
            )
            near_timer = self._health_monitor_timer_state(next_elapse="15s")
            with (
                mock.patch.object(os, "geteuid", return_value=0),
                mock.patch.object(
                    platform_release_systemd_state.time, "clock_gettime", return_value=10.0,
                ),
                mock.patch.object(
                    platform_release_systemd_state, "_health_monitor_identity",
                    return_value=(slow_fresh, near_timer),
                ),
                mock.patch.object(
                    platform_release_systemd_state,
                    "_health_monitor_relevant_jobs_pending",
                    return_value=False,
                ),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._verify_health_monitor_deploy_success(
                        json.dumps(baseline),
                    )

            stale = dict(fresh, InvocationID="c" * 32, ExecMainStartTimestampMonotonic="999999")
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(stale, timer),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._verify_health_monitor_deploy_success(json.dumps(baseline))

            failed_fresh = dict(
                fresh,
                ActiveState="failed",
                SubState="failed",
                Result="exit-code",
                ExecMainStatus="1",
            )
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(failed_fresh, timer),
            ):
                with self.assertRaises(platform_release_systemd_state.StateError):
                    platform_release_systemd_state._verify_health_monitor_deploy_success(json.dumps(baseline))

        never_run = self._health_monitor_service_state(
            invocation_id="", started="0", finished="0",
        )
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(platform_release_systemd_state.time, "clock_gettime", return_value=1.0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(never_run, timer),
            ),
            mock.patch.object(
                platform_release_systemd_state,
                "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
        ):
            fresh_install_baseline = platform_release_systemd_state._health_monitor_deploy_baseline()
            self.assertEqual(fresh_install_baseline["action"], "start")
            self.assertEqual(fresh_install_baseline["invocation_id"], "")

        failed_prior = self._health_monitor_service_state(
            active="failed", substate="failed", result="exit-code", invocation_id="e" * 32,
            started="500000", finished="500100", exit_status="1",
        )
        prior_trigger_timer = self._health_monitor_timer_state(
            last_trigger="400ms", next_elapse="600s",
        )
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(platform_release_systemd_state.time, "clock_gettime", return_value=1.0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(failed_prior, prior_trigger_timer),
            ),
            mock.patch.object(
                platform_release_systemd_state,
                "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
        ):
            stale_failure_baseline = platform_release_systemd_state._health_monitor_deploy_baseline()
            self.assertEqual(stale_failure_baseline["action"], "start")
            self.assertEqual(stale_failure_baseline["last_trigger_usec_monotonic"], 400_000)
            with mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(fresh, prior_trigger_timer),
            ):
                platform_release_systemd_state._verify_health_monitor_deploy_success(
                    json.dumps(stale_failure_baseline),
                )

        fresh_failure = self._health_monitor_service_state(
            active="failed", substate="failed", result="exit-code", invocation_id="f" * 32,
            started="1000001", finished="1000100", exit_status="1",
        )
        with (
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(platform_release_systemd_state.time, "clock_gettime", return_value=1.0),
            mock.patch.object(
                platform_release_systemd_state, "_health_monitor_identity",
                return_value=(fresh_failure, timer),
            ),
            mock.patch.object(
                platform_release_systemd_state,
                "_health_monitor_relevant_jobs_pending",
                return_value=False,
            ),
        ):
            with self.assertRaises(platform_release_systemd_state.StateError):
                platform_release_systemd_state._health_monitor_deploy_baseline()

    def test_health_monitor_deploy_controller_has_read_only_admission_and_fresh_preopen_gate(self) -> None:
        deploy = (REPO_ROOT / "platform/tools/platform_release_deploy.sh").read_text(encoding="utf-8")
        def shell_function_region(name: str, next_name: str) -> str:
            start = deploy.index(f"{name}() {{")
            end = deploy.index(f"\n{next_name}() {{", start)
            return deploy[start:end]

        def normalize_shell_continuations(source: str) -> str:
            return " ".join(re.sub(r"\\[ \t]*\r?\n[ \t]*", " ", source).split())

        admission = shell_function_region(
            "run_health_monitor_admission", "run_health_monitor_preopen",
        )
        preopen = shell_function_region("run_health_monitor_preopen", "read_unit_state")
        normalized_preopen = normalize_shell_continuations(preopen)
        normalized_deploy = normalize_shell_continuations(deploy)
        self.assertIn("health-monitor-deploy-admission", admission)
        self.assertNotIn("systemctl start", admission)
        self.assertNotIn("run_bounded_command", admission)
        self.assertNotIn("reset-failed", admission)
        start_command = (
            'run_bounded_command "$HEALTH_MONITOR_RUN_TIMEOUT_SECONDS" '
            '"$SYSTEMCTL_BIN" start deadlock-health-monitor.service'
        )
        baseline_command = (
            'health-monitor-deploy-baseline --systemctl "$SYSTEMCTL_BIN" '
            '--timeout "$HEALTH_MONITOR_PREOPEN_WAIT_SECONDS"'
        )
        verify_command = (
            'verify-health-monitor-deploy-success --systemctl "$SYSTEMCTL_BIN" '
            '--baseline "$baseline"'
        )
        self.assertEqual(normalized_preopen.count(start_command), 1)
        self.assertEqual(normalized_preopen.count(baseline_command), 1)
        self.assertEqual(normalized_preopen.count(verify_command), 1)
        self.assertEqual(
            normalized_deploy.count('"$SYSTEMCTL_BIN" start deadlock-health-monitor.service'),
            1,
        )
        self.assertLess(
            normalized_preopen.index(baseline_command),
            normalized_preopen.index(start_command),
        )
        self.assertLess(
            normalized_preopen.index(start_command),
            normalized_preopen.index(verify_command),
        )
        self.assertNotIn("reset-failed deadlock-health-monitor.service", deploy)
        self.assertNotIn("restart deadlock-health-monitor.service", deploy)

        self.assertLess(
            deploy.index("run_health_monitor_admission ||"),
            deploy.index("quiesce_runtime_writers\n  timing_record quiesce end"),
        )
        final_gate = deploy.split('if [[ "$phase" == "host-smoke-passed" ]]; then', 1)[1]
        self.assertLess(
            final_gate.index("run_health_monitor_preopen ||"),
            final_gate.index('"$PUBLIC_GATE_TOOL" open'),
        )
        self.assertIn('opened)\n      # A retry may resume after the gate opened', final_gate)
        self.assertIn("HEALTH_MONITOR_PREOPEN_WAIT_SECONDS=205", deploy)
        self.assertIn("--timeout \"$HEALTH_MONITOR_RUN_TIMEOUT_SECONDS\"", preopen)
        self.assertIn("last_trigger_usec_monotonic", preopen)
        self.assertIn("next_elapse_usec_monotonic", preopen)
        self.assertIn("stage=health_monitor phase=%s", deploy)
        self.assertIn("admission_state|preopen_baseline|preopen_start|preopen_proof", deploy)

        self.assertIn('SYSTEMCTL_BIN="/usr/bin/systemctl"', deploy)
        self.assertIn('--systemctl "$SYSTEMCTL_BIN"', admission)
        self.assertIn('--systemctl "$SYSTEMCTL_BIN"', preopen)
        fake_systemctl = str(self.fake_systemctl)
        state_tool = platform_release_systemd_state
        original_systemctl_path = state_tool.SYSTEMCTL_PATH
        baseline_value = {
            "schema": 1,
            "action": "start",
            "invocation_id": "a" * 32,
            "observed_at_monotonic_usec": 1,
            "last_trigger_usec_monotonic": 0,
            "next_elapse_usec_monotonic": 1_000_000_000,
        }

        def assert_cli_path() -> None:
            self.assertEqual(state_tool.SYSTEMCTL_PATH, fake_systemctl)

        try:
            with mock.patch.object(state_tool, "_health_monitor_deploy_admission") as admission_call:
                with mock.patch.object(
                    state_tool.sys, "argv",
                    ["platform_release_systemd_state.py", "health-monitor-deploy-admission",
                     "--systemctl", fake_systemctl, "--timeout", "17"],
                ):
                    def admission_helper(*, timeout: int) -> None:
                        assert_cli_path()
                        if timeout != 17:
                            self.fail("admission timeout changed")

                    admission_call.side_effect = admission_helper
                    self.assertEqual(state_tool.main(), 0)
                admission_call.assert_called_once_with(timeout=17)

            with mock.patch.object(
                state_tool, "_health_monitor_deploy_baseline", return_value=baseline_value,
            ) as baseline_call, mock.patch("builtins.print") as print_call:
                with mock.patch.object(
                    state_tool.sys, "argv",
                    ["platform_release_systemd_state.py", "health-monitor-deploy-baseline",
                     "--systemctl", fake_systemctl, "--timeout", "19"],
                ):
                    def baseline_helper(*, timeout: int) -> dict[str, object]:
                        assert_cli_path()
                        if timeout != 19:
                            self.fail("baseline timeout changed")
                        return baseline_value

                    baseline_call.side_effect = baseline_helper
                    self.assertEqual(state_tool.main(), 0)
                baseline_call.assert_called_once_with(timeout=19)
                print_call.assert_called_once_with(json.dumps(
                    baseline_value, sort_keys=True, separators=(",", ":"),
                ))

            with mock.patch.object(state_tool, "_verify_health_monitor_deploy_success") as verify_call:
                with mock.patch.object(
                    state_tool.sys, "argv",
                    ["platform_release_systemd_state.py", "verify-health-monitor-deploy-success",
                     "--systemctl", fake_systemctl, "--baseline", "baseline-bytes", "--timeout", "23"],
                ):
                    def verify_helper(baseline: str, *, timeout: int) -> None:
                        assert_cli_path()
                        if baseline != "baseline-bytes" or timeout != 23:
                            self.fail("verify CLI arguments changed")

                    verify_call.side_effect = verify_helper
                    self.assertEqual(state_tool.main(), 0)
                verify_call.assert_called_once_with("baseline-bytes", timeout=23)
        finally:
            state_tool.SYSTEMCTL_PATH = original_systemctl_path


if __name__ == "__main__":
    unittest.main()
