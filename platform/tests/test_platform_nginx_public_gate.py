from __future__ import annotations

import importlib.util
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import unittest
from unittest import mock


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_nginx_public_gate.py"
SPEC = importlib.util.spec_from_file_location("platform_nginx_public_gate", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
PRODUCER_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_candidate_acceptance_receipt.py"
PRODUCER_SPEC = importlib.util.spec_from_file_location("platform_candidate_acceptance_receipt", PRODUCER_PATH)
assert PRODUCER_SPEC is not None and PRODUCER_SPEC.loader is not None
PRODUCER = importlib.util.module_from_spec(PRODUCER_SPEC)
sys.modules[PRODUCER_SPEC.name] = PRODUCER
PRODUCER_SPEC.loader.exec_module(PRODUCER)
SMOKE_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_candidate_host_smoke.py"
SMOKE_SPEC = importlib.util.spec_from_file_location("platform_candidate_host_smoke", SMOKE_PATH)
assert SMOKE_SPEC is not None and SMOKE_SPEC.loader is not None
SMOKE = importlib.util.module_from_spec(SMOKE_SPEC)
sys.modules[SMOKE_SPEC.name] = SMOKE
SMOKE_SPEC.loader.exec_module(SMOKE)
SYSTEMD_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_release_systemd_state.py"
SYSTEMD_SPEC = importlib.util.spec_from_file_location("platform_release_systemd_state", SYSTEMD_PATH)
assert SYSTEMD_SPEC is not None and SYSTEMD_SPEC.loader is not None
SYSTEMD = importlib.util.module_from_spec(SYSTEMD_SPEC)
sys.modules[SYSTEMD_SPEC.name] = SYSTEMD
SYSTEMD_SPEC.loader.exec_module(SYSTEMD)


def _stat(*, mode: int, uid: int = 0, nlink: int = 1, dev: int = 1, ino: int = 2) -> os.stat_result:
    return os.stat_result((mode, ino, dev, nlink, uid, 0, 0, 0, 0, 0))


def _generation_identity(root: Path, group: Path, *, master_pid: int = 100) -> dict[str, object]:
    root_info = root.stat()
    slice_info = group.parent.stat()
    group_info = group.stat()
    return {
        "control_group": "/system.slice/nginx.service",
        "root_device": root_info.st_dev,
        "root_inode": root_info.st_ino,
        "slice_device": slice_info.st_dev,
        "slice_inode": slice_info.st_ino,
        "group_device": group_info.st_dev,
        "group_inode": group_info.st_ino,
        "unit_sha256": "a" * 64,
        "master_pid": master_pid,
        "processes": [{"pid": master_pid, "start_time": 9001}],
    }


class PlatformNginxPublicGateTests(unittest.TestCase):
    def test_candidate_service_identity_matches_real_units_and_standalone_web_cwd(self) -> None:
        platform_root = Path(__file__).resolve().parents[1]
        expected = {
            "deadlock-api.service": ("api", "api.env", "oldsparky-api"),
            "deadlock-web.service": ("web", "web.env", "oldsparky-web"),
            "deadlock-worker.service": ("worker", "worker.env", "oldsparky-worker"),
        }
        for unit, (runtime, env_name, owner) in expected.items():
            with self.subTest(unit=unit):
                unit_text = (platform_root / "deploy" / "systemd" / unit).read_text(encoding="utf-8")
                service = unit_text.split("[Service]", 1)[1].split("[Install]", 1)[0]
                self.assertFalse(any(line.startswith("EnvironmentFile=") for line in service.splitlines()))
                assignments = [
                    line.partition("=")[2]
                    for line in service.splitlines()
                    if line.startswith("Environment=")
                ]
                properties = {"Environment": " ".join(assignments), "EnvironmentFiles": ""}
                shared = str(SMOKE.SHARED_DIR)
                required = {
                    "PLATFORM_ENV_FILE": str(SMOKE.SHARED_DIR / "env" / env_name),
                    "PLATFORM_SHARED_DIR": shared,
                    "PLATFORM_RUNTIME_SERVICE": runtime,
                }
                if unit == "deadlock-web.service":
                    required["NODE_ENV"] = "production"
                self.assertTrue(SMOKE._service_environment_valid(properties, required))
                unit_properties = {
                    "LoadState": "loaded", "ActiveState": "active", "SubState": "running",
                    "User": owner, "Group": owner, "DropInPaths": "",
                    "WorkingDirectory": "/opt/oldsparky/platform/current",
                }
                self.assertTrue(SMOKE._service_unit_identity_valid(unit_properties, owner))
                unit_properties["DropInPaths"] = "/run/systemd/system.control/deadlock-web.service.d/50-MemoryMax.conf"
                self.assertFalse(SMOKE._service_unit_identity_valid(unit_properties, owner))
                process_environment = [f"{name}={value}".encode("ascii") for name, value in required.items()]
                self.assertTrue(SMOKE._process_environment_valid(process_environment, required))
                self.assertIn(f"User={owner}", service)
                self.assertIn(f"Group={owner}", service)
                self.assertIn("WorkingDirectory=/opt/oldsparky/platform/current", service)
                self.assertIn(
                    f"ExecStart=/opt/oldsparky/platform/current/tools/platform_run_{runtime}.sh",
                    service,
                )

        with tempfile.TemporaryDirectory() as temporary:
            app_dir = Path(temporary) / "platform"
            candidate = app_dir / "releases" / "candidate"
            standalone = candidate / "apps/platform_web/.next/standalone"
            standalone.mkdir(parents=True)
            (standalone / "server.js").write_text("// fixture", encoding="utf-8")
            launcher = (platform_root / "tools" / "platform_run_web.sh").read_text(encoding="utf-8")
            self.assertIn('cd "$PLATFORM_ROOT_DIR/apps/platform_web"', launcher)
            self.assertIn(".next/standalone/server.js", launcher)
            with mock.patch.object(SMOKE, "APP_DIR", app_dir):
                self.assertEqual(SMOKE._service_process_cwd(candidate, "deadlock-web.service"), standalone)
                SMOKE._validate_service_process_cwd(candidate, "deadlock-web.service", standalone)
                for wrong_cwd in (
                    candidate,
                    candidate / "apps/platform_web",
                    candidate / "apps/platform_web/.next",
                ):
                    with self.subTest(wrong_cwd=wrong_cwd), self.assertRaises(SMOKE.HostSmokeError):
                        SMOKE._validate_service_process_cwd(candidate, "deadlock-web.service", wrong_cwd)
                for strict_unit in ("deadlock-api.service", "deadlock-worker.service"):
                    SMOKE._validate_service_process_cwd(candidate, strict_unit, candidate)
                    with self.assertRaises(SMOKE.HostSmokeError):
                        SMOKE._validate_service_process_cwd(candidate, strict_unit, standalone)

            foreign = app_dir / "releases" / "other"
            foreign_standalone = foreign / "apps/platform_web/.next/standalone"
            foreign_standalone.mkdir(parents=True)
            (foreign_standalone / "server.js").write_text("// foreign", encoding="utf-8")
            with mock.patch.object(SMOKE, "APP_DIR", app_dir):
                with self.assertRaises(SMOKE.HostSmokeError):
                    SMOKE._validate_service_process_cwd(candidate, "deadlock-web.service", foreign_standalone)

            linked = app_dir / "releases" / "linked"
            (linked / "apps/platform_web/.next").mkdir(parents=True)
            (linked / "apps/platform_web/.next/standalone").symlink_to(standalone, target_is_directory=True)
            with mock.patch.object(SMOKE, "APP_DIR", app_dir):
                with self.assertRaisesRegex(SMOKE.HostSmokeError, "standalone directory identity"):
                    SMOKE._service_process_cwd(linked, "deadlock-web.service")

            foreign_root = Path(temporary) / "foreign-release"
            (foreign_root / "apps/platform_web/.next/standalone").mkdir(parents=True)
            (foreign_root / "apps/platform_web/.next/standalone/server.js").write_text("// foreign", encoding="utf-8")
            with mock.patch.object(SMOKE, "APP_DIR", app_dir):
                with self.assertRaisesRegex(SMOKE.HostSmokeError, "release directory identity"):
                    SMOKE._service_process_cwd(foreign_root, "deadlock-web.service")

    def test_candidate_service_environment_rejects_duplicate_wrong_or_missing_binding(self) -> None:
        expected = str(SMOKE.SHARED_DIR / "env" / "api.env")
        props = {
            "Environment": f"PLATFORM_ENV_FILE={expected} PLATFORM_RUNTIME_SERVICE=api",
            "EnvironmentFiles": "",
        }
        self.assertTrue(SMOKE._environment_value(props, "PLATFORM_ENV_FILE", expected))
        self.assertTrue(SMOKE._service_environment_valid(props, {"PLATFORM_ENV_FILE": expected}))
        props["Environment"] += f" PLATFORM_ENV_FILE={expected}"
        self.assertFalse(SMOKE._environment_value(props, "PLATFORM_ENV_FILE", expected))
        self.assertFalse(SMOKE._service_environment_valid(props, {"PLATFORM_ENV_FILE": expected}))
        with mock.patch.object(
            SYSTEMD, "_bounded_command",
            return_value=(0, "Id=deadlock-api.service\nEnvironment=PLATFORM_ENV_FILE=/expected\n"),
        ) as bounded:
            self.assertEqual(
                SYSTEMD._fixed_show("deadlock-api.service", ("Id", "Environment", "EnvironmentFiles")),
                {"Id": "deadlock-api.service", "Environment": "PLATFORM_ENV_FILE=/expected", "EnvironmentFiles": ""},
            )
            self.assertIn("--all", bounded.call_args.args[0])
        SYSTEMD._require_no_environment_files({"EnvironmentFiles": ""})
        with self.assertRaisesRegex(SYSTEMD.StateError, "environment-file configuration is unexpected"):
            SYSTEMD._require_no_environment_files({"EnvironmentFiles": "/tmp/unexpected.env"})
        with mock.patch.object(
            SYSTEMD, "_bounded_command",
            return_value=(0, "Id=deadlock-api.service\nEnvironment=PLATFORM_ENV_FILE=/expected\nEnvironmentFiles=/tmp/unexpected.env\n"),
        ):
            observed = SYSTEMD._fixed_show("deadlock-api.service", ("Id", "Environment", "EnvironmentFiles"))
            with self.assertRaisesRegex(SYSTEMD.StateError, "environment-file configuration is unexpected"):
                SYSTEMD._require_no_environment_files(observed)
        with mock.patch.object(SYSTEMD, "_bounded_command", return_value=(0, "Id=deadlock-api.service\n")):
            with self.assertRaisesRegex(SYSTEMD.StateError, "properties are incomplete"):
                SYSTEMD._fixed_show("deadlock-api.service", ("Id", "Environment", "EnvironmentFiles"))
        show_output = (
            "LoadState=loaded\nActiveState=active\nSubState=running\nMainPID=321\n"
            "FragmentPath=/etc/systemd/system/deadlock-api.service\nDropInPaths=\n"
            "User=oldsparky-api\nGroup=oldsparky-api\n"
            "WorkingDirectory=/opt/oldsparky/platform/current\n"
            "ExecStart=/opt/oldsparky/platform/current/tools/platform_run_api.sh\n"
            f"Environment=PLATFORM_ENV_FILE={expected} PLATFORM_RUNTIME_SERVICE=api\n"
            "UnitFileState=enabled\n"
        )
        with mock.patch.object(
            SMOKE.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, show_output, ""),
        ) as show:
            parsed = SMOKE._systemctl_properties("deadlock-api.service")
            self.assertEqual(parsed["Environment"], f"PLATFORM_ENV_FILE={expected} PLATFORM_RUNTIME_SERVICE=api")
            self.assertEqual(parsed["EnvironmentFiles"], "")
            self.assertIn("--all", show.call_args.args[0])
        with mock.patch.object(
            SMOKE.subprocess, "run",
            return_value=subprocess.CompletedProcess(
                [], 0, "\n".join(line for line in show_output.splitlines() if not line.startswith("Environment=")) + "\n", "",
            ),
        ):
            with self.assertRaisesRegex(SMOKE.HostSmokeError, "systemd unit state is incomplete"):
                SMOKE._systemctl_properties("deadlock-api.service")
        with mock.patch.object(
            SMOKE.subprocess, "run",
            return_value=subprocess.CompletedProcess(
                [], 0, show_output.replace("UnitFileState=", f"EnvironmentFiles={expected} (ignore_errors=no)\nUnitFileState="), "",
            ),
        ):
            parsed = SMOKE._systemctl_properties("deadlock-api.service")
            self.assertFalse(SMOKE._service_environment_valid(parsed, {"PLATFORM_ENV_FILE": expected}))
        with mock.patch.object(
            SMOKE.subprocess, "run",
            return_value=subprocess.CompletedProcess([], 0, show_output + "Environment=duplicate\n", ""),
        ):
            with self.assertRaisesRegex(SMOKE.HostSmokeError, "systemd unit state is malformed"):
                SMOKE._systemctl_properties("deadlock-api.service")
        props["Environment"] = f"PLATFORM_ENV_FILE={expected} PLATFORM_ENV_FILE=/tmp/other.env"
        self.assertFalse(SMOKE._environment_value(props, "PLATFORM_ENV_FILE", expected))
        self.assertFalse(SMOKE._service_environment_valid(props, {"PLATFORM_ENV_FILE": expected}))
        props.pop("Environment")
        self.assertFalse(SMOKE._service_environment_valid(props, {"PLATFORM_ENV_FILE": expected}))
        good_process_env = [f"PLATFORM_ENV_FILE={expected}".encode("ascii")]
        self.assertTrue(SMOKE._process_environment_valid(
            good_process_env, {"PLATFORM_ENV_FILE": expected},
        ))
        self.assertFalse(SMOKE._process_environment_valid(
            good_process_env + [b"PLATFORM_ENV_FILE=/tmp/other.env"],
            {"PLATFORM_ENV_FILE": expected},
        ))
        self.assertFalse(SMOKE._process_environment_valid(
            [b"PLATFORM_ENV_FILE=/tmp/other.env"], {"PLATFORM_ENV_FILE": expected},
        ))

    def test_generation_inventory_rejects_missing_exact_control_group_before_filesystem_scan(self) -> None:
        with (
            mock.patch.object(MODULE, "_cgroup2_root_identity") as root_identity,
            mock.patch.object(MODULE, "_process_identity") as process_identity,
            mock.patch.object(MODULE, "_workers") as workers,
        ):
            with self.assertRaisesRegex(MODULE.GateError, "no exact dedicated control group"):
                MODULE._capture_nginx_generation_identity(
                    {"ControlGroup": ""}, "a" * 64, 321,
                )
        root_identity.assert_not_called()
        process_identity.assert_not_called()
        workers.assert_not_called()

    def test_generation_inventory_requires_exact_master_worker_cgroup_members(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            group = root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            (group / "cgroup.procs").write_text("322\n", encoding="ascii")
            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", root),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(1, 2)),
                mock.patch.object(MODULE, "_process_identity", return_value=(9001, "S")),
                mock.patch.object(MODULE, "_workers", return_value={}),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "does not match its master"):
                    MODULE._capture_nginx_generation_identity(
                        {"ControlGroup": "/system.slice/nginx.service"}, "a" * 64, 321,
                    )

    def test_unsupported_active_generation_aborts_before_systemctl_stop(self) -> None:
        active = {
            "ActiveState": "active", "SubState": "running", "MainPID": "321",
            "ControlGroup": "/system.slice/nginx.service",
        }
        with (
            mock.patch.object(MODULE, "_nginx_unit_identity", return_value=(active, "a" * 64, 321)),
            mock.patch.object(MODULE, "_capture_nginx_generation_identity", side_effect=MODULE.GateError("unsupported cgroup")),
            mock.patch.object(MODULE, "_run") as run,
        ):
            with self.assertRaisesRegex(MODULE.GateError, "unsupported cgroup"):
                MODULE._replace_nginx_generation_with_closed_config(30, candidate=True)
        run.assert_not_called()

    def test_same_call_replaces_generation_only_after_full_cgroup_and_listener_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "cgroup"
            group = root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            process_file = group / "cgroup.procs"
            process_file.write_text("100\n", encoding="ascii")
            identity = _generation_identity(root, group, master_pid=100)
            active = {
                "ActiveState": "active", "SubState": "running", "MainPID": "100",
                "ControlGroup": "/system.slice/nginx.service",
            }
            inactive = {
                "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                "ControlGroup": "",
            }
            events: list[str] = []

            def run(command: list[str], *, timeout: int) -> bytes:
                del timeout
                if command == [MODULE.SYSTEMCTL_BIN, "stop", "nginx.service"]:
                    events.append("stop")
                    process_file.unlink()
                    group.rmdir()
                elif command == [MODULE.SYSTEMCTL_BIN, "start", "nginx.service"]:
                    events.append("start")
                else:
                    events.append("config-test")
                return b""

            def assert_absent(_properties: dict[str, str], _identity: dict[str, object]) -> None:
                events.append("cgroup-absent")
                original_assert_absent(_properties, _identity)

            original_assert_absent = MODULE._assert_nginx_unit_generation_absent

            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", root),
                mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=[
                    (active, "a" * 64, 100), (inactive, "a" * 64, 0),
                    (inactive, "a" * 64, 0),
                ]),
                mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value=identity),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    identity["root_device"], identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_process_identity", return_value=None),
                mock.patch.object(MODULE, "_assert_nginx_unit_generation_absent", side_effect=assert_absent),
                mock.patch.object(MODULE, "_assert_public_listeners_absent", side_effect=lambda: events.append("listeners-absent")),
                mock.patch.object(MODULE, "_check_config_dump"),
                mock.patch.object(MODULE, "_wait_for_active_closed_nginx"),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_master_pid", return_value=200),
                mock.patch.object(MODULE, "_run", side_effect=run),
            ):
                proof = MODULE._replace_nginx_generation_with_closed_config(
                    30, candidate=True, expected_master=100,
                )
            self.assertEqual(proof["stopped_control_group"], "/system.slice/nginx.service")
            self.assertEqual(events.count("cgroup-absent"), 2)
            self.assertLess(events.index("stop"), events.index("cgroup-absent"))
            self.assertLess(events.index("listeners-absent"), events.index("start"))
            self.assertLess(events.index("config-test"), events.index("start"))

    def test_controller_preserves_transaction_when_gate_close_state_changed_or_is_unknown(self) -> None:
        controller = SCRIPT_PATH.with_name("platform_release_deploy.sh").read_text(encoding="utf-8")
        self.assertIn("CLOSE_GATE_RECOVERY_HOLD=1", controller)
        hold_branch = controller.index('elif [[ "$CLOSE_GATE_RECOVERY_HOLD" -eq 1 ]]; then')
        generic_recovery = controller.index("recover_after_failure", hold_branch)
        self.assertLess(hold_branch, generic_recovery)
        self.assertIn("Preserve both for the documented recovery workflow", controller[hold_branch:generic_recovery])
        function_start = controller.index("retain_after_public_gate_failure() {")
        function_end = controller.index("\n}\n", function_start) + 3
        function_source = controller[function_start:function_end]
        decision_cases = """
CLOSE_GATE_RECOVERY_HOLD=0
retain_after_public_gate_failure absent closing:next
[[ "$CLOSE_GATE_RECOVERY_HOLD" == 1 ]] || exit 11
CLOSE_GATE_RECOVERY_HOLD=0
retain_after_public_gate_failure opened:before opened:before
[[ "$CLOSE_GATE_RECOVERY_HOLD" == 0 ]] || exit 12
CLOSE_GATE_RECOVERY_HOLD=0
retain_after_public_gate_failure closing:same closing:same
[[ "$CLOSE_GATE_RECOVERY_HOLD" == 1 ]] || exit 13
CLOSE_GATE_RECOVERY_HOLD=0
retain_after_public_gate_failure unknown unknown
[[ "$CLOSE_GATE_RECOVERY_HOLD" == 1 ]] || exit 14
"""
        completed = subprocess.run(
            ["/usr/bin/bash", "-c", function_source + decision_cases],
            check=False, capture_output=True, timeout=5,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))

    def test_maintenance_renderer_denies_ipv4_ipv6_http_and_https_without_content_routes(self) -> None:
        rendered = MODULE.render_maintenance_config().decode("ascii")
        MODULE._listen_signature(rendered.encode("ascii"))
        for directive in (
            "listen 80 default_server;",
            "listen [::]:80 default_server;",
            "listen 443 ssl http2 default_server;",
            "listen [::]:443 ssl http2 default_server;",
            'return 503 "platform-origin-maintenance";',
            "add_header Cache-Control \"no-store\" always;",
        ):
            with self.subTest(directive=directive):
                self.assertIn(directive, rendered)
        self.assertNotIn("proxy_pass", rendered)
        self.assertNotIn("root ", rendered)
        self.assertNotIn("X-Platform", rendered)

    def test_effective_dump_requires_every_public_server_block_to_be_closed(self) -> None:
        good = '''
http {
  server {
    listen 80 default_server;
    return 503 "maintenance";
  }
  server {
    listen [::]:80 default_server;
    return 503 "maintenance";
  }
  server {
    listen 443 ssl default_server;
    return 503 "maintenance";
  }
  server {
    listen [::]:443 ssl default_server;
    return 503 "maintenance";
  }
}
'''
        MODULE._validate_public_config_dump(good, maintenance=True)
        bypass = good.replace('    return 503 "maintenance";\n  }\n  server {\n    listen 443', '    proxy_pass http://candidate;\n  }\n  server {\n    listen 443')
        with self.assertRaisesRegex(MODULE.GateError, "not closed"):
            MODULE._validate_public_config_dump(bypass, maintenance=True)

    def test_effective_dump_detects_explicit_ipv4_and_nondefault_public_listeners(self) -> None:
        for listen in ("listen 0.0.0.0:80;", "listen [::]:443 ssl;", "listen 192.0.2.4:443 ssl;"):
            with self.subTest(listen=listen):
                config = f"http {{\n  server {{\n    {listen}\n    return 503;\n  }}\n}}\n"
                with self.assertRaises(MODULE.GateError):
                    MODULE._validate_public_config_dump(config, maintenance=True)

    def test_old_worker_drain_is_bound_to_pid_and_start_time(self) -> None:
        identities = {
            101: (9001, "S"),
            102: (7002, "S"),
            103: None,
        }
        old = {
            101: {"pid": 101, "start_time": 9001},
            102: {"pid": 102, "start_time": 7001},
            103: {"pid": 103, "start_time": 9003},
        }
        with mock.patch.object(MODULE, "_process_identity", side_effect=lambda pid: identities[pid]):
            self.assertFalse(MODULE._old_workers_drained(old))
            identities[101] = None
            self.assertTrue(MODULE._old_workers_drained(old))

    def test_old_worker_drain_fails_closed_at_its_bounded_deadline(self) -> None:
        worker = {101: {"pid": 101, "start_time": 9001}}
        with (
            mock.patch.object(MODULE, "_old_workers_drained", return_value=False),
            mock.patch.object(MODULE.time, "monotonic", side_effect=(10.0, 12.0)),
            mock.patch.object(MODULE.time, "sleep"),
        ):
            with self.assertRaisesRegex(MODULE.GateError, "did not drain"):
                MODULE._wait_for_drain(worker, timeout=1)

    def test_stop_generation_proof_catches_respawned_established_worker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cgroup_root = Path(temporary)
            group = cgroup_root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            process_file = group / "cgroup.procs"
            process_file.write_text("321\n", encoding="ascii")
            properties = {"ControlGroup": ""}
            identity = _generation_identity(cgroup_root, group)
            with mock.patch.object(MODULE, "CGROUP_ROOT", cgroup_root):
                with (
                    mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                        identity["root_device"], identity["root_inode"],
                    )),
                    mock.patch.object(MODULE, "_process_identity", return_value=None),
                ):
                    with self.assertRaisesRegex(MODULE.GateError, "process remains"):
                        MODULE._assert_nginx_unit_generation_absent(properties, identity)
                # This PID represents a worker respawned after the durable
                # close intent; it remains in the unit cgroup even if it has
                # already closed listening sockets but still owns keepalive.
                process_file.write_text("", encoding="ascii")
                with (
                    mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                        identity["root_device"], identity["root_inode"],
                    )),
                    mock.patch.object(MODULE, "_process_identity", return_value=None),
                ):
                    MODULE._assert_nginx_unit_generation_absent(properties, identity)

    def test_empty_control_group_property_uses_only_exact_pre_stop_cgroup_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            group = root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            (group / "cgroup.procs").write_text("", encoding="ascii")
            identity = _generation_identity(root, group)
            inactive = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0", "ControlGroup": ""}
            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", root),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    identity["root_device"], identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_process_identity", return_value=None),
            ):
                MODULE._assert_nginx_unit_generation_absent(inactive, identity)
                (group / "cgroup.procs").unlink()
                group.rmdir()
                MODULE._assert_nginx_unit_generation_absent(inactive, identity)

    def test_stopped_generation_rejects_replaced_cgroup_and_surviving_recorded_pid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            group = root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            (group / "cgroup.procs").write_text("", encoding="ascii")
            identity = _generation_identity(root, group)
            inactive = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0", "ControlGroup": ""}
            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", root),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    identity["root_device"], identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_process_identity", return_value=(9001, "S")),
            ):
                group.rename(group.with_name("nginx.service.old"))
                group.mkdir()
                (group / "cgroup.procs").write_text("", encoding="ascii")
                with self.assertRaisesRegex(MODULE.GateError, "identity changed"):
                    MODULE._assert_nginx_unit_generation_absent(inactive, identity)
                (group / "cgroup.procs").unlink()
                group.rmdir()
                group.with_name("nginx.service.old").rename(group)
                with self.assertRaisesRegex(MODULE.GateError, "process remains"):
                    MODULE._assert_nginx_unit_generation_absent(inactive, identity)

    def test_failed_open_reclose_stops_candidate_generation_before_closed_start(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            cgroup_root = Path(temporary)
            group = cgroup_root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            process_file = group / "cgroup.procs"
            process_file.write_text("", encoding="ascii")
            pre_stop_identity = _generation_identity(cgroup_root, group, master_pid=100)
            events: list[list[str]] = []
            receipt_path = Path(temporary) / "shared" / ".release-public-gate.json"
            receipt = {"app_dir": str(Path(temporary)), "operation_id": "f" * 32,
                       "closed_receipt_sha256": "e" * 64}
            receipt_raw = MODULE._json_bytes(receipt)

            def run(command: list[str], *, timeout: int) -> bytes:
                del timeout
                events.append(command)
                if command == [MODULE.SYSTEMCTL_BIN, "stop", "nginx.service"]:
                    # Model an old-config worker respawned after any earlier
                    # worker snapshot; it may hold keepalive after close.
                    process_file.write_text("4321\n", encoding="ascii")
                return b""

            def persist(_path: Path, _receipt: dict[str, object], _raw: bytes, *, state: str,
                        generation_proof: dict[str, object] | None = None,
                        old_master_pid: int | None = None,
                        pre_stop_identity: dict[str, object] | None = None) -> dict[str, object]:
                del generation_proof, pre_stop_identity
                events.append(["marker", state, old_master_pid])
                return {}

            real_read = MODULE._read_regular

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == receipt_path:
                    return receipt_raw, _stat(mode=stat.S_IFREG | 0o600)
                return real_read(path, expected_owner=expected_owner)

            properties = {
                "ActiveState": "active", "SubState": "running", "MainPID": "100",
                "ControlGroup": "/system.slice/nginx.service",
            }
            inactive = {
                "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                "ControlGroup": "",
            }
            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", cgroup_root),
                mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value=pre_stop_identity),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    pre_stop_identity["root_device"], pre_stop_identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_atomic_write_root_file", side_effect=lambda *_: events.append(["closed-snippet"])),
                mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=[
                    (properties, "a" * 64, 100), (properties, "a" * 64, 100), (inactive, "a" * 64, 0),
                ]),
                mock.patch.object(MODULE, "_run", side_effect=run),
                mock.patch.object(MODULE, "_check_config_dump"),
                mock.patch.object(MODULE, "_assert_public_listeners_absent"),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_load_reclose_marker", return_value=None),
                mock.patch.object(MODULE, "_persist_reclose_marker", side_effect=persist),
                mock.patch.object(MODULE, "_master_pid") as master,
            ):
                with self.assertRaisesRegex(MODULE.GateError, "process remains"):
                    MODULE._restore_gate_closed_after_open_failure(timeout=30, receipt_path=receipt_path, receipt=receipt)
            self.assertEqual(events[0][:2], ["marker", "reclosing"])
            self.assertEqual(events[1], ["closed-snippet"])
            self.assertEqual(events[2], [MODULE.NGINX_BIN, "-t"])
            self.assertEqual(events[3], [MODULE.SYSTEMCTL_BIN, "stop", "nginx.service"])
            self.assertFalse(any(command == [MODULE.SYSTEMCTL_BIN, "start", "nginx.service"] for command in events))
            master.assert_not_called()

    def test_reclose_intent_replays_after_closed_snippet_write_before_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True)
            receipt_path = shared / ".release-public-gate.json"
            receipt = {
                "schema_version": 2, "state": "opened", "operation": "install",
                "operation_id": "a" * 32, "app_dir": str(app),
                "closed_receipt_sha256": "b" * 64,
            }
            receipt_path.write_bytes(MODULE._json_bytes(receipt))
            receipt_path.chmod(0o600)
            vhost = Path(temporary) / "vhost.conf"
            vhost.write_bytes(b"trusted-vhost\n")
            snippet = Path(temporary) / "public-gate.conf"
            snippet.write_bytes(MODULE.PUBLIC_GATE_OPEN_BYTES)
            group = Path(temporary) / "cgroup" / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            (group / "cgroup.procs").write_text("", encoding="ascii")
            pre_stop_identity = _generation_identity(Path(temporary) / "cgroup", group, master_pid=100)
            transaction = {"public_gate_operation_id": receipt["operation_id"],
                           "public_gate_receipt_sha256": "c" * 64}
            unit_properties = {
                "ActiveState": "active", "SubState": "running", "MainPID": "100",
                "ControlGroup": "/system.slice/nginx.service",
            }
            stopped_properties = {
                "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                "ControlGroup": "",
            }
            events: list[str] = []
            run_count = 0

            def run(command: list[str], *, timeout: int) -> bytes:
                nonlocal run_count
                del timeout
                events.append("run:" + " ".join(command))
                if run_count == 0:
                    run_count += 1
                    raise MODULE.GateError("simulated crash after closed snippet write")
                run_count += 1
                if command == [MODULE.SYSTEMCTL_BIN, "stop", "nginx.service"]:
                    events.append("unit-stopped")
                return b""

            with (
                mock.patch.object(MODULE, "PUBLIC_GATE_SNIPPET", snippet),
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost),
                mock.patch.object(MODULE, "CGROUP_ROOT", Path(temporary) / "cgroup"),
                mock.patch.object(MODULE, "_transaction_state", return_value=(transaction, b"typed transaction")),
                mock.patch.object(MODULE, "_closed_receipt_digest", return_value="b" * 64),
                mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=[
                    (unit_properties, "d" * 64, 100), (unit_properties, "d" * 64, 100),
                    (unit_properties, "d" * 64, 100), (stopped_properties, "d" * 64, 0),
                    (stopped_properties, "d" * 64, 0),
                ]),
                mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value=pre_stop_identity),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    pre_stop_identity["root_device"], pre_stop_identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_process_identity", return_value=None),
                mock.patch.object(MODULE, "_run", side_effect=run),
                mock.patch.object(MODULE, "_check_config_dump"),
                mock.patch.object(MODULE, "_assert_public_listeners_absent"),
                mock.patch.object(MODULE, "_wait_for_active_closed_nginx"),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_master_pid", return_value=200),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "simulated crash"):
                    MODULE._restore_gate_closed_after_open_failure(30, receipt_path, receipt)
                marker_path = shared / MODULE.RECLOSE_MARKER_NAME
                interrupted = json.loads(marker_path.read_bytes())
                self.assertEqual(interrupted["state"], "reclosing")
                self.assertEqual(snippet.read_bytes(), MODULE.PUBLIC_GATE_CLOSED_BYTES)
                self.assertFalse(any(event == "unit-stopped" for event in events))

                proof = MODULE._restore_gate_closed_after_open_failure(30, receipt_path, receipt)
                resumed = json.loads(marker_path.read_bytes())
                self.assertEqual(resumed["state"], "closed")
                self.assertEqual(resumed["generation_stop_proof"], proof)
                self.assertIn("unit-stopped", events)
                self.assertLess(events.index("unit-stopped"), next(
                    index for index, event in enumerate(events)
                    if event == "run:/usr/sbin/nginx -t" and index > events.index("unit-stopped")
                ))

    def test_reclose_marker_restarts_only_after_stop_generation_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True)
            receipt_path = shared / ".release-public-gate.json"
            receipt = {"schema_version": 2, "state": "opened", "operation": "rollback",
                       "operation_id": "a" * 32, "app_dir": str(app),
                       "closed_receipt_sha256": "b" * 64}
            receipt_path.write_bytes(MODULE._json_bytes(receipt))
            receipt_path.chmod(0o600)
            vhost = Path(temporary) / "vhost.conf"
            vhost.write_bytes(b"maintenance vhost\n")
            snippet = Path(temporary) / "public-gate.conf"
            snippet.write_bytes(MODULE.PUBLIC_GATE_OPEN_BYTES)
            cgroup_root = Path(temporary) / "cgroup"
            group = cgroup_root / "system.slice" / "nginx.service"
            group.mkdir(parents=True)
            cgroup_procs = group / "cgroup.procs"
            cgroup_procs.write_text("", encoding="ascii")
            pre_stop_identity = _generation_identity(cgroup_root, group, master_pid=100)
            pre_stop_identity["unit_sha256"] = "d" * 64
            transaction = {"public_gate_operation_id": receipt["operation_id"],
                           "public_gate_receipt_sha256": "c" * 64}
            properties = {"ActiveState": "active", "SubState": "running", "MainPID": "100",
                          "ControlGroup": "/system.slice/nginx.service"}
            inactive = {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                        "ControlGroup": ""}
            running = True
            master_pid = 100
            events: list[str] = []
            first_stop = True

            def unit_identity(*, active: bool):
                if active:
                    if not running:
                        raise MODULE.GateError("unit is inactive")
                    return dict(properties, MainPID=str(master_pid)), "d" * 64, master_pid
                if running:
                    raise MODULE.GateError("unit is active")
                return inactive, "d" * 64, 0

            def run(command: list[str], *, timeout: int) -> bytes:
                nonlocal running, first_stop, master_pid
                del timeout
                if command == [MODULE.SYSTEMCTL_BIN, "stop", "nginx.service"]:
                    events.append("stop")
                    running = False
                    if first_stop:
                        first_stop = False
                        raise MODULE.GateError("simulated crash after nginx stop")
                elif command == [MODULE.SYSTEMCTL_BIN, "start", "nginx.service"]:
                    events.append("start")
                    running = True
                    master_pid = 200
                else:
                    events.append("check")
                return b""

            with (
                mock.patch.object(MODULE, "PUBLIC_GATE_SNIPPET", snippet),
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost),
                mock.patch.object(MODULE, "CGROUP_ROOT", cgroup_root),
                mock.patch.object(MODULE, "_transaction_state", return_value=(transaction, b"typed transaction")),
                mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=unit_identity),
                mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value=pre_stop_identity),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    pre_stop_identity["root_device"], pre_stop_identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_process_identity", return_value=None),
                mock.patch.object(MODULE, "_run", side_effect=run),
                mock.patch.object(MODULE, "_check_config_dump"),
                mock.patch.object(MODULE, "_assert_public_listeners_absent", side_effect=lambda: events.append("listeners-absent")),
                mock.patch.object(MODULE, "_wait_for_active_closed_nginx"),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_master_pid", return_value=200),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "simulated crash after nginx stop"):
                    MODULE._restore_gate_closed_after_open_failure(30, receipt_path, receipt)
                marker_path = shared / MODULE.RECLOSE_MARKER_NAME
                interrupted = json.loads(marker_path.read_bytes())
                self.assertEqual(interrupted["state"], "reclosing")
                self.assertEqual(interrupted["old_master_pid"], 100)
                self.assertFalse(running)
                self.assertFalse(cgroup_procs.read_text(encoding="ascii").strip())

                # The typed marker authorizes replay only after nginx.service
                # is inactive and its entire cgroup and public listeners are absent.
                proof_marker = MODULE._resume_reclose_marker(receipt_path, receipt, 30)
                self.assertEqual(proof_marker["state"], "closed")
                self.assertEqual(proof_marker["generation_stop_proof"]["old_master_pid"], 100)
                self.assertEqual(proof_marker["generation_stop_proof"]["new_master_pid"], 200)
                self.assertTrue(running)
                self.assertLess(events.index("listeners-absent"), events.index("start"))

            # A still-populated unit cgroup blocks restart even with a valid
            # inactive receipt; keep this boundary local to the temporary fixture.
            running = False
            cgroup_procs.write_text("4321\n", encoding="ascii")
            with (
                mock.patch.object(MODULE, "CGROUP_ROOT", cgroup_root),
                mock.patch.object(MODULE, "_cgroup2_root_identity", return_value=(
                    pre_stop_identity["root_device"], pre_stop_identity["root_inode"],
                )),
                mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=unit_identity),
                mock.patch.object(MODULE, "_run", side_effect=run),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "process remains"):
                    MODULE._replace_nginx_generation_with_closed_config(
                        30, candidate=True, expected_master=100, pre_stop_identity=pre_stop_identity,
                    )
            self.assertNotIn("start", events[events.index("start") + 1:])

    def test_emergency_marker_replay_never_reactivates_nginx(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True)
            receipt_path = shared / ".release-public-gate.json"
            receipt = {"app_dir": str(app), "operation_id": "a" * 32,
                       "closed_receipt_sha256": "b" * 64, "state": "opened"}
            receipt_raw = MODULE._json_bytes(receipt)
            receipt_path.write_bytes(receipt_raw)
            receipt_path.chmod(0o600)
            marker = {
                "schema_version": 1, "kind": "platform-nginx-reclose-marker",
                "state": "emergency-stopping", "operation_id": receipt["operation_id"],
                "gate_receipt_sha256": hashlib.sha256(receipt_raw).hexdigest(),
                "closed_receipt_sha256": receipt["closed_receipt_sha256"],
                "transaction_gate_receipt_sha256": "c" * 64,
                "requested_unix_ns": 1, "emergency_stop_requested_unix_ns": 2,
            }
            marker_path = shared / MODULE.RECLOSE_MARKER_NAME
            marker_path.write_bytes(MODULE._json_bytes(marker))
            marker_path.chmod(0o600)
            transaction = {
                "public_gate_operation_id": receipt["operation_id"],
                "public_gate_receipt_sha256": marker["transaction_gate_receipt_sha256"],
            }
            with (
                mock.patch.object(MODULE, "_emergency_stop_nginx", return_value={"state": "failed-closed"}) as stop,
                mock.patch.object(MODULE, "_transaction_state", return_value=(transaction, b"transaction")),
                self.assertRaisesRegex(MODULE.GateError, "emergency-stop marker forbids opening"),
            ):
                MODULE._resume_reclose_marker(receipt_path, receipt, timeout=30)
            stop.assert_called_once_with(receipt_path, receipt)

    def test_opened_receipt_replay_clears_only_its_exact_closed_reclose_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            shared.mkdir(parents=True)
            receipt_path = shared / ".release-public-gate.json"
            closed = {"schema_version": 2, "state": "closed", "operation": "rollback",
                      "operation_id": "a" * 32, "app_dir": str(app),
                      "closed_receipt_sha256": "b" * 64}
            closed_raw = MODULE._json_bytes(closed)
            closed_digest = hashlib.sha256(closed_raw).hexdigest()
            receipt_path.write_bytes(closed_raw)
            receipt_path.chmod(0o600)
            marker_path = shared / MODULE.RECLOSE_MARKER_NAME
            marker = {
                "schema_version": 1, "kind": "platform-nginx-reclose-marker", "state": "closed",
                "operation_id": closed["operation_id"],
                "gate_receipt_sha256": closed_digest,
                "closed_receipt_sha256": closed_digest,
                "transaction_gate_receipt_sha256": "c" * 64, "requested_unix_ns": 1,
                "generation_stop_proof": {
                    "unit": "nginx.service", "unit_sha256": "d" * 64, "old_master_pid": 101,
                    "stopped_control_group": "/system.slice/nginx.service", "generation_absent": True,
                    "listeners_absent": [80, 443, 8443], "new_master_pid": 102,
                    "verified_unix_ns": 2,
                },
                "maintenance_vhost_identity": {}, "gate_snippet_current_identity": {}, "closed_unix_ns": 3,
            }
            marker_path.write_bytes(MODULE._json_bytes(marker))
            marker_path.chmod(0o600)
            with mock.patch.object(MODULE, "_file_identity", return_value={"inode": 5}):
                opened = MODULE._record_opened(receipt_path, closed, closed_digest, "d" * 64)
            self.assertEqual(opened["state"], "opened")
            self.assertEqual(opened["closing_intent_sha256"], closed["closed_receipt_sha256"])
            self.assertEqual(opened["closed_receipt_sha256"], closed_digest)
            self.assertFalse(marker_path.exists())

            marker["operation_id"] = "f" * 32
            marker_path.write_bytes(MODULE._json_bytes(marker))
            marker_path.chmod(0o600)
            with self.assertRaisesRegex(MODULE.GateError, "does not bind the exact gate operation"):
                MODULE._clear_reclose_marker(receipt_path, opened)
            self.assertTrue(marker_path.exists())

    def test_closed_receipt_digest_uses_raw_closed_bytes_and_opened_binding(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            receipt_path = Path(temporary) / ".release-public-gate.json"
            intent_digest = "a" * 64
            closed = {
                "state": "closed",
                "closed_receipt_sha256": intent_digest,
                "closed_unix_ns": 2,
            }
            closed_raw = MODULE._json_bytes(closed)
            receipt_path.write_bytes(closed_raw)
            receipt_path.chmod(0o600)
            closed_digest = hashlib.sha256(closed_raw).hexdigest()

            root_owned_stat = _stat(mode=stat.S_IFREG | 0o600, uid=0)
            with mock.patch.object(
                MODULE,
                "_read_regular",
                return_value=(closed_raw, root_owned_stat),
            ):
                self.assertEqual(
                    MODULE._closed_receipt_digest(closed, receipt_path),
                    closed_digest,
                )
            self.assertNotEqual(closed_digest, intent_digest)

            opened = {
                **closed,
                "state": "opened",
                "closing_intent_sha256": intent_digest,
                "closed_receipt_sha256": closed_digest,
                "opened_unix_ns": 3,
            }
            opened_raw = MODULE._json_bytes(opened)
            receipt_path.write_bytes(opened_raw)
            receipt_path.chmod(0o600)

            self.assertEqual(
                MODULE._closed_receipt_digest(opened, receipt_path), closed_digest
            )
            self.assertNotEqual(hashlib.sha256(opened_raw).hexdigest(), closed_digest)

    def test_double_reload_failure_stops_only_the_guarded_dedicated_edge(self) -> None:
        receipt_path = Path("/opt/oldsparky/platform/shared/.release-public-gate.json")
        receipt = {
            "state": "closed",
            "operation_id": "a" * 32,
            "closed_receipt_sha256": "b" * 64,
        }
        with (
            mock.patch.object(MODULE, "_restore_gate_closed_after_open_failure", side_effect=MODULE.GateError("reload failed")),
            mock.patch.object(MODULE, "_emergency_stop_nginx", return_value={"state": "failed-closed"}) as emergency,
        ):
            with self.assertRaisesRegex(MODULE.GateError, "nginx.service was stopped"):
                MODULE._restore_closed_or_stop(receipt_path, receipt, timeout=10)
        emergency.assert_called_once_with(receipt_path, receipt)

    def test_emergency_stop_persists_intent_before_unit_stop_and_final_proof(self) -> None:
        receipt_path = Path("/opt/oldsparky/platform/shared/.release-public-gate.json")
        receipt = {
            "schema_version": 2,
            "app_dir": "/opt/oldsparky/platform",
            "state": "closed",
            "operation": "install",
            "operation_id": "a" * 32,
            "closed_receipt_sha256": "b" * 64,
            "closed_unix_ns": 1,
            "maintenance_vhost_identity": {},
            "gate_snippet_current_identity": {},
        }
        events: list[str] = []
        properties = {"ActiveState": "inactive", "SubState": "dead"}
        fake_stat = _stat(mode=stat.S_IFREG | 0o644)
        intent_marker = {
            "state": "emergency-stopping", "requested_unix_ns": 2,
            "emergency_stop_requested_unix_ns": 2,
        }
        receipt_raw = MODULE._json_bytes(receipt)
        with (
            mock.patch.object(MODULE, "_nginx_unit_identity", side_effect=[({}, "c" * 64, 321), (properties, "c" * 64, 0)]),
            mock.patch.object(MODULE, "_closed_receipt_digest", return_value="b" * 64),
            mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value={
                "control_group": "/system.slice/nginx.service", "master_pid": 321,
            }),
            mock.patch.object(MODULE, "_atomic_write_root_file", side_effect=lambda *_args, **_kwargs: events.append("closed-snippet")),
            mock.patch.object(MODULE, "_reclose_marker_path", return_value=Path("/tmp/reclose-marker.json")),
            mock.patch.object(MODULE, "_persist_reclose_marker", side_effect=lambda *_args, **_kwargs: (events.append("intent"), intent_marker)[1]),
            mock.patch.object(MODULE, "_atomic_private_json", side_effect=lambda _path, value: events.append("proof")),
            mock.patch.object(MODULE, "_run", side_effect=lambda *_args, **_kwargs: events.append("stop")),
            mock.patch.object(MODULE, "_assert_nginx_unit_generation_absent", side_effect=lambda *_args: events.append("cgroup-absent")),
            mock.patch.object(MODULE, "_assert_public_listeners_absent", side_effect=lambda: events.append("listeners-absent")),
            mock.patch.object(MODULE, "_read_regular", side_effect=[(receipt_raw, _stat(mode=stat.S_IFREG | 0o600)), (MODULE.PUBLIC_GATE_CLOSED_BYTES, fake_stat)]),
            mock.patch.object(MODULE.time, "time_ns", side_effect=(2, 3, 4)),
        ):
            failed = MODULE._emergency_stop_nginx(receipt_path, receipt)
        self.assertEqual(failed["state"], "failed-closed")
        self.assertEqual(events, ["intent", "closed-snippet", "stop", "cgroup-absent", "listeners-absent", "proof"])

    def test_receipt_loader_rejects_extra_fields_and_wrong_mode(self) -> None:
        value = {
            "schema_version": 2,
            "state": "closing",
            "operation": "install",
            "operation_id": "a" * 32,
            "app_dir": "/opt/oldsparky/platform",
            "current_before": None,
            "previous_before": None,
            "candidate_release": "/opt/oldsparky/platform/releases/candidate",
            "candidate_source_sha": "b" * 40,
            "candidate_artifact_sha256": "c" * 64,
            "candidate_ci_receipt_sha256": "a" * 64,
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "prior_open_receipt_sha256": None,
            "quiesce_state_sha256": "d" * 64,
            "vhost_path": "/etc/nginx/sites-available/deadlock-platform",
            "vhost_before": {},
            "gate_snippet_before": None,
            "maintenance_sha256": "e" * 64,
            "nginx_master_pid": 10,
            "old_workers": [],
            "drain_timeout_seconds": 10,
            "created_unix_ns": 1,
        }
        raw = json.dumps(value).encode()
        fake_stat = _stat(mode=stat.S_IFREG | 0o600)
        with mock.patch.object(MODULE, "_read_regular", return_value=(raw, fake_stat)):
            self.assertEqual(MODULE._load_receipt(Path("/private/receipt"))["state"], "closing")
        value["nginx_generation_identity"] = {
            "control_group": "/system.slice/nginx.service",
            "root_device": 1, "root_inode": 2,
            "slice_device": 1, "slice_inode": 3,
            "group_device": 1, "group_inode": 4,
            "unit_sha256": "a" * 64, "master_pid": 10,
            "processes": [{"pid": 10, "start_time": 6}],
        }
        raw = MODULE._json_bytes(value)
        with mock.patch.object(MODULE, "_read_regular", return_value=(raw, fake_stat)):
            loaded = MODULE._load_receipt(Path("/private/receipt"))
        self.assertEqual(loaded["nginx_generation_identity"], value["nginx_generation_identity"])
        malformed = dict(value)
        malformed_identity = dict(value["nginx_generation_identity"], master_pid=11)
        malformed_identity["processes"] = [
            {"pid": 10, "start_time": 6}, {"pid": 11, "start_time": 8},
        ]
        malformed["nginx_generation_identity"] = malformed_identity
        with (
            mock.patch.object(MODULE, "_read_regular", return_value=(MODULE._json_bytes(malformed), fake_stat)),
            self.assertRaisesRegex(MODULE.GateError, "differs from its master PID"),
        ):
            MODULE._load_receipt(Path("/private/receipt"))
        value["unowned"] = True
        raw = json.dumps(value).encode()
        with mock.patch.object(MODULE, "_read_regular", return_value=(raw, fake_stat)):
            with self.assertRaisesRegex(MODULE.GateError, "fields are incomplete"):
                MODULE._load_receipt(Path("/private/receipt"))
        with mock.patch.object(MODULE, "_read_regular", return_value=(json.dumps(value).encode(), _stat(mode=stat.S_IFREG | 0o644))):
            with self.assertRaisesRegex(MODULE.GateError, "owner or mode"):
                MODULE._load_receipt(Path("/private/receipt"))

        opened = dict(value)
        opened.pop("unowned")
        opened.pop("nginx_generation_identity")
        opened.update({
            "state": "opened",
            "closed_unix_ns": 2,
            "maintenance_vhost_identity": {"sha256": "1" * 64, "mode": 0o644, "owner": 0},
            "closed_receipt_sha256": "2" * 64,
            "gate_snippet_current_identity": {"sha256": "3" * 64, "mode": 0o644, "owner": 0},
            "nginx_generation_stop_proof": {
                "unit": "nginx.service", "unit_sha256": "4" * 64,
                "old_master_pid": 10, "stopped_control_group": "/system.slice/nginx.service",
                "generation_absent": True, "listeners_absent": [80, 443, 8443],
                "new_master_pid": 11, "verified_unix_ns": 2,
            },
            "opened_unix_ns": 3,
            "candidate_vhost_identity": {"sha256": "5" * 64, "mode": 0o644, "owner": 0},
            "gate_snippet_open_identity": {"sha256": "6" * 64, "mode": 0o644, "owner": 0},
            "candidate_host_proof_sha256": "7" * 64,
            "closing_intent_sha256": "8" * 64,
        })
        opened_raw = MODULE._json_bytes(opened)
        with mock.patch.object(MODULE, "_read_regular", return_value=(opened_raw, fake_stat)):
            self.assertEqual(MODULE._load_receipt(Path("/private/receipt"))["state"], "opened")

        missing_closing_intent = dict(opened)
        del missing_closing_intent["closing_intent_sha256"]
        closing_intent_error = "Opened public gate closing-intent digest is malformed"
        with (
            mock.patch.object(
                MODULE, "_read_regular",
                return_value=(MODULE._json_bytes(missing_closing_intent), fake_stat),
            ),
            self.assertRaisesRegex(
                MODULE.GateError,
                r"\AOpened public gate closing-intent digest is malformed\Z",
            ) as missing_error,
        ):
            MODULE._load_receipt(Path("/private/receipt"))
        self.assertEqual(missing_error.exception.args, (closing_intent_error,))
        self.assertEqual(str(missing_error.exception), closing_intent_error)
        malformed_closing_intent = dict(opened, closing_intent_sha256="A" * 64)
        with (
            mock.patch.object(
                MODULE, "_read_regular",
                return_value=(MODULE._json_bytes(malformed_closing_intent), fake_stat),
            ),
            self.assertRaisesRegex(
                MODULE.GateError,
                r"\AOpened public gate closing-intent digest is malformed\Z",
            ) as malformed_error,
        ):
            MODULE._load_receipt(Path("/private/receipt"))
        self.assertEqual(malformed_error.exception.args, (closing_intent_error,))
        self.assertEqual(str(malformed_error.exception), closing_intent_error)

    def test_open_requires_exact_persisted_host_proof_and_every_true_check(self) -> None:
        self.assertIs(MODULE._unit_config_policy_argument(None), False)
        self.assertIs(MODULE._unit_config_policy_argument("stable-config-v1"), True)
        self.assertEqual(MODULE._unit_config_policy_argument("stable-config-v2"), "stable-config-v2")
        with self.assertRaisesRegex(MODULE.GateError, "policy is unsupported"):
            MODULE._unit_config_policy_argument("stable-config-v3")
        candidate = Path("/opt/oldsparky/platform/releases/candidate")
        rendered_vhost = b"""http {
    satisfy any;
    auth_request /conf.d-authorizer;
server {
    listen 443 ssl;
    server_name old-sparky.com;
    location = /api/v1/health/ready {
        satisfy all;
        allow 127.0.0.1;
        allow ::1;
        deny all;
        auth_basic off;
        proxy_pass http://platform_api;
        include /etc/nginx/proxy_params;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Request-ID $request_id;
        proxy_set_header X-Platform-SSR-Trace "";
        proxy_set_header X-Platform-SSR-Request-Id "";
        proxy_set_header X-Platform-SSR-CF-Ray "";
        proxy_set_header X-Platform-SSR-Proxy-Start-Ms "";
        proxy_set_header X-Platform-SSR-Request-Start-Ms "";
        proxy_set_header X-Platform-Timeout-Diagnostic-ID "";
        proxy_cache off;
        include /etc/nginx/snippets/deadlock-platform-security-headers.conf;
        add_header Cache-Control "no-store" always;
    }
}
}
"""
        readiness_digest = MODULE._candidate_readiness_access_policy_digest(rendered_vhost)
        certificate = b"pinned-test-origin-certificate"
        certificate_digest = MODULE._sha256(certificate)
        receipt = {
            "operation_id": "a" * 32,
            "candidate_release": str(candidate),
            "candidate_source_sha": "b" * 40,
            "candidate_artifact_sha256": "c" * 64,
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "candidate_ci_receipt_sha256": "9" * 64,
            "current_before": "/opt/oldsparky/platform/releases/old",
            "previous_before": None,
            "quiesce_state_sha256": "d" * 64,
        }
        receipt_digest = "e" * 64
        stage_vhost_digest = MODULE._sha256(rendered_vhost)
        preopen = {
            "schema_version": MODULE.PREOPEN_DEPLOY_SMOKE_SCHEMA,
            "kind": "platform-candidate-preopen-deploy-smoke",
            "status": "passed",
            "operation_id": receipt["operation_id"],
            "candidate_release": str(candidate),
            "candidate_source_sha": receipt["candidate_source_sha"],
            "candidate_artifact_sha256": receipt["candidate_artifact_sha256"],
            "candidate_ci_receipt_sha256": receipt["candidate_ci_receipt_sha256"],
            "expected_csp_mode": "enforce",
            "check_set_version": MODULE.PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION,
            "check_ids": list(MODULE.PREOPEN_DEPLOY_SMOKE_CHECKS),
            "checks": {name: True for name in MODULE.PREOPEN_DEPLOY_SMOKE_CHECKS},
            "result_sha256": "a" * 64,
            "private_edge": {
                "scheme": "https",
                "host": "old-sparky.com",
                "connect_address": "127.0.0.1",
                "port": 8443,
                "tls_server_name": "old-sparky.com",
                "certificate_sha256": certificate_digest,
                "readiness_policy_sha256": readiness_digest,
            },
        }
        proof = {
            "schema_version": 2,
            "kind": "platform-candidate-host-gate",
            "status": "passed",
            "operation_id": receipt["operation_id"],
            "gate_receipt_sha256": receipt_digest,
            "candidate_release": str(candidate),
            "candidate_source_sha": receipt["candidate_source_sha"],
            "candidate_artifact_sha256": receipt["candidate_artifact_sha256"],
            "candidate_ci_receipt_sha256": receipt["candidate_ci_receipt_sha256"],
            "current_before": receipt["current_before"],
            "previous_before": None,
            "checks": {key: True for key in MODULE.REQUIRED_HOST_CHECKS},
            "public_gate_stage_receipt_sha256": "f" * 64,
            "candidate_vhost_sha256": stage_vhost_digest,
            "candidate_source_vhost_sha256": "6" * 64,
            "candidate_renderer_sha256": "7" * 64,
            "candidate_nginx_dependencies_sha256": "2" * 64,
            "candidate_static_sha256": "3" * 64,
            "public_listener_inventory_sha256": "4" * 64,
            "candidate_unit_config_sha256": "5" * 64,
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "preopen_deploy_smoke": preopen,
            "preopen_deploy_smoke_sha256": MODULE._sha256(MODULE._json_bytes(preopen)),
        }
        proof_raw = MODULE._json_bytes(proof)
        state = {
            "app_dir": "/opt/oldsparky/platform",
            "candidate_host_receipt_sha256": MODULE._sha256(proof_raw),
            "public_gate_operation_id": receipt["operation_id"],
            "public_gate_receipt_sha256": receipt_digest,
            "public_gate_quiesce_sha256": receipt["quiesce_state_sha256"],
            "candidate_release": str(candidate),
            "candidate_source_sha": receipt["candidate_source_sha"],
            "candidate_artifact_sha256": receipt["candidate_artifact_sha256"],
            "candidate_ci_receipt_sha256": receipt["candidate_ci_receipt_sha256"],
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "current_before": receipt["current_before"],
            "previous_before": None,
        }
        stage = {
            "closed_receipt_sha256": receipt_digest,
            "candidate_vhost_sha256": proof["candidate_vhost_sha256"],
            "candidate_source_vhost_sha256": proof["candidate_source_vhost_sha256"],
            "candidate_renderer_sha256": proof["candidate_renderer_sha256"],
            "candidate_nginx_dependencies_sha256": proof["candidate_nginx_dependencies_sha256"],
            "candidate_static_sha256": proof["candidate_static_sha256"],
            "public_listener_inventory_sha256": proof["public_listener_inventory_sha256"],
        }
        state["public_gate_stage_receipt_sha256"] = proof["public_gate_stage_receipt_sha256"]
        with (
            mock.patch.object(MODULE, "_candidate_unit_config_sha", return_value="5" * 64),
            mock.patch.object(
                MODULE, "_candidate_config_inputs",
                return_value=(stage_vhost_digest, "2" * 64, rendered_vhost, "6" * 64, "7" * 64),
            ),
            mock.patch.object(MODULE, "_origin_certificate_der", return_value=certificate),
        ):
            MODULE._validate_host_proof(proof, proof_raw, state, receipt, receipt_digest, stage, proof["public_gate_stage_receipt_sha256"], candidate)
        state["candidate_host_receipt_sha256"] = "f" * 64
        with (
            mock.patch.object(MODULE, "_candidate_unit_config_sha", return_value="5" * 64),
            mock.patch.object(
                MODULE, "_candidate_config_inputs",
                return_value=(stage_vhost_digest, "2" * 64, rendered_vhost, "6" * 64, "7" * 64),
            ),
            mock.patch.object(MODULE, "_origin_certificate_der", return_value=certificate),
            self.assertRaisesRegex(MODULE.GateError, "does not bind"),
        ):
            MODULE._validate_host_proof(proof, proof_raw, state, receipt, receipt_digest, stage, proof["public_gate_stage_receipt_sha256"], candidate)
        state["candidate_host_receipt_sha256"] = MODULE._sha256(proof_raw)
        forged = dict(proof)
        forged["checks"] = dict(proof["checks"], public_candidate_unreachable=False)
        forged_raw = MODULE._json_bytes(forged)
        state["candidate_host_receipt_sha256"] = MODULE._sha256(forged_raw)
        with self.assertRaisesRegex(MODULE.GateError, "check set is incomplete, unknown or failed"):
            MODULE._validate_host_proof(forged, forged_raw, state, receipt, receipt_digest, stage, proof["public_gate_stage_receipt_sha256"], candidate)
        extra = dict(proof, caller_says_pass=True)
        with self.assertRaisesRegex(MODULE.GateError, "missing or unexpected"):
            MODULE._validate_host_proof(extra, MODULE._json_bytes(extra), state, receipt, receipt_digest, stage, proof["public_gate_stage_receipt_sha256"], candidate)

        downgraded = {key: value for key, value in proof.items() if not key.startswith("preopen_deploy_smoke")}
        downgraded["schema_version"] = 1
        downgraded["checks"] = {
            key: value for key, value in proof["checks"].items()
            if key in MODULE.LEGACY_REQUIRED_HOST_CHECKS
        }
        with self.assertRaisesRegex(MODULE.GateError, "not valid for this operation"):
            MODULE._validate_candidate_host_proof_contract(downgraded)

        malformed = json.loads(MODULE._json_bytes(proof))
        malformed["preopen_deploy_smoke"]["check_ids"].append("unexpected")
        malformed["preopen_deploy_smoke_sha256"] = MODULE._sha256(
            MODULE._json_bytes(malformed["preopen_deploy_smoke"])
        )
        with self.assertRaisesRegex(MODULE.GateError, "source or mode binding differs"):
            MODULE._validate_candidate_host_proof_contract(malformed)

        malformed = json.loads(MODULE._json_bytes(proof))
        malformed["preopen_deploy_smoke"]["checks"]["database_select_1"] = 1
        malformed["preopen_deploy_smoke_sha256"] = MODULE._sha256(
            MODULE._json_bytes(malformed["preopen_deploy_smoke"])
        )
        with self.assertRaisesRegex(MODULE.GateError, "check set is incomplete or failed"):
            MODULE._validate_candidate_host_proof_contract(malformed)

        malformed = json.loads(MODULE._json_bytes(proof))
        malformed["preopen_deploy_smoke"]["result_sha256"] = "f" * 64
        with self.assertRaisesRegex(MODULE.GateError, "does not bind the exact pre-open"):
            MODULE._validate_candidate_host_proof_contract(malformed)

        malformed = json.loads(MODULE._json_bytes(proof))
        malformed["preopen_deploy_smoke"]["candidate_source_sha"] = "d" * 40
        malformed["preopen_deploy_smoke_sha256"] = MODULE._sha256(
            MODULE._json_bytes(malformed["preopen_deploy_smoke"])
        )
        malformed_raw = MODULE._json_bytes(malformed)
        state["candidate_host_receipt_sha256"] = MODULE._sha256(malformed_raw)
        with (
            mock.patch.object(MODULE, "_candidate_unit_config_sha", return_value="5" * 64),
            mock.patch.object(
                MODULE, "_candidate_config_inputs",
                return_value=(stage_vhost_digest, "2" * 64, rendered_vhost, "6" * 64, "7" * 64),
            ),
            mock.patch.object(MODULE, "_origin_certificate_der", return_value=certificate),
            self.assertRaisesRegex(MODULE.GateError, "cannot be revalidated"),
        ):
            MODULE._validate_host_proof(
                malformed, malformed_raw, state, receipt, receipt_digest, stage,
                proof["public_gate_stage_receipt_sha256"], candidate,
            )

        for altered in (
            rendered_vhost.replace(b"allow ::1;", b"allow 203.0.113.8;"),
            rendered_vhost.replace(b"satisfy all;", b"satisfy any;"),
            rendered_vhost.replace(b"auth_basic off;", b'auth_basic "candidate";'),
            rendered_vhost.replace(
                b"server_name old-sparky.com;",
                b"server_name old-sparky.com;\n    auth_request /private-auth;",
            ),
            rendered_vhost.replace(
                b"proxy_pass http://platform_api;",
                b"auth_request /auth;\n        proxy_pass http://platform_api;",
            ),
            rendered_vhost.replace(
                b"proxy_pass http://platform_api;",
                b"return 200;\n        proxy_pass http://platform_api;",
            ),
            rendered_vhost.replace(
                b"proxy_pass http://platform_api;",
                b"rewrite ^ /? last;\n        proxy_pass http://platform_api;",
            ),
            rendered_vhost.replace(
                b"proxy_pass http://platform_api;",
                b"if ($request_method = GET) {\n            return 200;\n        }\n"
                b"        proxy_pass http://platform_api;",
            ),
        ):
            with self.subTest(rendered=altered), self.assertRaises(MODULE.GateError):
                MODULE._candidate_readiness_access_policy_digest(altered)

    def test_staged_release_metadata_binds_immutable_slug_and_source(self) -> None:
        candidate = Path("/opt/oldsparky/platform/releases/gha-123-1-abcdef123456")
        metadata = {
            "artifact_format_version": 1,
            "release_slug": candidate.name,
            "source_git_commit": "a" * 40,
        }
        raw = MODULE._json_bytes(metadata)
        metadata_stat = _stat(mode=stat.S_IFREG | 0o444)
        with mock.patch.object(MODULE, "_read_regular", return_value=(raw, metadata_stat)):
            MODULE._verify_staged_candidate(candidate, "a" * 40)
        with mock.patch.object(MODULE, "_read_regular", return_value=(raw, metadata_stat)):
            with self.assertRaisesRegex(MODULE.GateError, "does not match"):
                MODULE._verify_staged_candidate(candidate, "b" * 40)

    def test_verify_closed_accepts_staged_install_before_migration_only_with_exact_bindings(self) -> None:
        app = Path("/opt/oldsparky/platform")
        candidate = app / "releases" / "gha-123-1-aaaaaaaaaaaa"
        current = app / "releases" / "gha-100-1-bbbbbbbbbbbb"
        previous = app / "releases" / "gha-90-1-cccccccccccc"
        receipt_path = app / "shared" / ".release-public-gate.json"
        state_path = app / "shared" / ".release-operation.json"
        gate_identity = {"sha256": "d" * 64, "owner": 0, "mode": 0o644}
        vhost_identity = {"sha256": "e" * 64, "owner": 0, "mode": 0o644}
        proof = {
            "unit_sha256": "f" * 64,
            "new_master_pid": 222,
            "old_master_pid": 111,
        }
        receipt = {
            "state": "closed",
            "operation": "install",
            "operation_id": "1" * 32,
            "app_dir": str(app),
            "current_before": str(current),
            "previous_before": str(previous),
            "candidate_release": str(candidate),
            "candidate_source_sha": "a" * 40,
            "candidate_artifact_sha256": "b" * 64,
            "candidate_ci_receipt_sha256": "c" * 64,
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "quiesce_state_sha256": "7" * 64,
            "maintenance_sha256": hashlib.sha256(b"maintenance").hexdigest(),
            "maintenance_vhost_identity": vhost_identity,
            "gate_snippet_current_identity": gate_identity,
            "nginx_generation_stop_proof": proof,
        }
        receipt_raw = MODULE._json_bytes(receipt)
        receipt_digest = hashlib.sha256(receipt_raw).hexdigest()

        def verify(phase: str):
            state = {
                "operation": "install",
                "phase": phase,
                "public_gate_operation_id": receipt["operation_id"],
                "public_gate_receipt_sha256": receipt_digest,
                "public_gate_quiesce_sha256": receipt["quiesce_state_sha256"],
                "baseline_compatibility_receipt_sha256": receipt["baseline_compatibility_receipt_sha256"],
                "baseline_ci_receipt_sha256": receipt["baseline_ci_receipt_sha256"],
                "candidate_release": str(candidate),
                "candidate_source_sha": receipt["candidate_source_sha"],
                "candidate_artifact_sha256": receipt["candidate_artifact_sha256"],
                "candidate_ci_receipt_sha256": receipt["candidate_ci_receipt_sha256"],
                "current_before": str(current),
                "previous_before": str(previous),
            }
            unit_properties = {"ControlGroup": "/system.slice/nginx.service"}
            candidate_check = mock.Mock()
            binding_check = mock.Mock()

            def read_regular(path, **_kwargs):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_CLOSED_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                return receipt_raw, _stat(mode=stat.S_IFREG | 0o600)

            with (
                mock.patch.object(MODULE, "_load_receipt", return_value=receipt),
                mock.patch.object(MODULE, "_checked_absolute_directory", return_value=app),
                mock.patch.object(MODULE, "_transaction_state", return_value=(state, b"transaction")),
                mock.patch.object(MODULE, "_resume_reclose_marker", return_value=None),
                mock.patch.object(MODULE, "_candidate_path", return_value=(candidate, True)),
                mock.patch.object(MODULE, "_verify_staged_candidate", candidate_check),
                mock.patch.object(MODULE, "_verify_bindings", binding_check),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "render_maintenance_config", return_value=b"maintenance"),
                mock.patch.object(MODULE, "_file_identity", side_effect=lambda path: (
                    vhost_identity if path == MODULE.VHOST_AVAILABLE else gate_identity
                )),
                mock.patch.object(MODULE, "_check_enabled_link"),
                mock.patch.object(MODULE, "_run"),
                mock.patch.object(MODULE, "_check_config_dump", return_value=("", [])),
                mock.patch.object(MODULE, "_nginx_unit_identity", return_value=(
                    unit_properties, proof["unit_sha256"], proof["new_master_pid"],
                )),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(
                    MODULE,
                    "_validate_transaction_gate_binding",
                    wraps=MODULE._validate_transaction_gate_binding,
                ) as transaction_binding,
            ):
                result = MODULE.verify_closed(
                    app_dir=app,
                    expected_current=str(current),
                    expected_previous=str(previous),
                    candidate_release=candidate,
                    transaction_state_path=state_path,
                    receipt_path=receipt_path,
                )
            return result, candidate_check, binding_check, transaction_binding

        closed, staged_candidate_check, pointer_binding_check, transaction_binding = verify("staged")
        self.assertEqual(closed, receipt)
        staged_candidate_check.assert_called_once_with(candidate, receipt["candidate_source_sha"])
        pointer_binding_check.assert_called_once_with(
            receipt, app, str(current), str(previous), candidate, check_pointers=True,
        )
        transaction_binding.assert_called_once_with(
            mock.ANY, receipt, receipt_digest, phase="staged",
        )

        with self.assertRaisesRegex(MODULE.GateError, "phase is not permitted"):
            verify("prepared")

    def test_install_and_rollback_stage_validate_post_switch_pointers_and_reach_open(self) -> None:
        candidate_source = "a" * 40
        candidate_artifact = "b" * 64
        candidate_ci = "c" * 64
        baseline_ci = "d" * 64
        compatibility = "e" * 64
        quiesce = "f" * 64
        stage_digests = {
            "candidate_vhost_sha256": "1" * 64,
            "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64,
            "candidate_nginx_dependencies_sha256": "4" * 64,
            "candidate_static_sha256": "5" * 64,
            "public_listener_inventory_sha256": "6" * 64,
            "candidate_unit_config_sha256": "7" * 64,
            "candidate_unit_config_policy": MODULE.UNIT_CONFIG_POLICY,
        }

        for topology in ("first-install", "upgrade", "rollback-E"):
            with self.subTest(topology=topology), tempfile.TemporaryDirectory() as temporary:
                app = Path(temporary) / "platform"
                releases = app / "releases"
                shared = app / "shared"
                releases.mkdir(parents=True)
                shared.mkdir()
                prior_current = None
                prior_previous = None
                old_current = None
                old_previous = None
                candidate = releases / "gha-123-1-aaaaaaaaaaaa"
                operation = "install"
                if topology in {"upgrade", "rollback-E"}:
                    old_current = releases / "gha-100-1-bbbbbbbbbbbb"
                    old_current.mkdir()
                    prior_current = old_current
                    if topology == "upgrade":
                        old_previous = releases / "gha-90-1-cccccccccccc"
                        old_previous.mkdir()
                        prior_previous = old_previous
                    else:
                        candidate = releases / "gha-90-1-cccccccccccc"
                        candidate.mkdir()
                        prior_previous = candidate
                        old_previous = candidate
                        operation = "rollback"
                candidate_nginx = candidate / "deploy" / "nginx"
                candidate_nginx.mkdir(parents=True, exist_ok=True)
                (candidate_nginx / "deadlock-platform.conf").write_text("server {}\n", encoding="utf-8")
                candidate.chmod(0o755)

                receipt_path = shared / ".release-public-gate.json"
                state_path = shared / ".release-operation.json"
                stage_path = shared / MODULE.STAGE_RECEIPT_NAME
                proof_path = shared / MODULE.HOST_PROOF_NAME
                snippet_path = Path(temporary) / "gate.conf"
                vhost_path = Path(temporary) / "available.conf"
                snippet_path.write_bytes(MODULE.PUBLIC_GATE_CLOSED_BYTES)
                vhost_path.write_bytes(b"maintenance")
                gate = {
                    "state": "closed", "operation": operation, "operation_id": "9" * 32,
                    "closed_receipt_sha256": "0" * 64,
                    "app_dir": str(app), "candidate_release": str(candidate),
                    "candidate_source_sha": candidate_source,
                    "candidate_artifact_sha256": candidate_artifact,
                    "candidate_ci_receipt_sha256": candidate_ci,
                    "baseline_ci_receipt_sha256": baseline_ci,
                    "baseline_compatibility_receipt_sha256": compatibility,
                    "current_before": str(prior_current) if prior_current else None,
                    "previous_before": str(prior_previous) if prior_previous else None,
                    "quiesce_state_sha256": quiesce, "vhost_path": str(vhost_path),
                }
                gate_raw = MODULE._json_bytes(gate)
                receipt_path.write_bytes(gate_raw)
                receipt_path.chmod(0o600)
                state = {
                    "operation": operation,
                    "phase": "services-restarted" if operation == "rollback" else "nginx-pending",
                    "operation_id": gate["operation_id"], "app_dir": str(app),
                    "candidate_release": str(candidate), "candidate_source_sha": candidate_source,
                    "candidate_artifact_sha256": candidate_artifact,
                    "candidate_ci_receipt_sha256": candidate_ci,
                    "baseline_ci_receipt_sha256": baseline_ci,
                    "baseline_compatibility_receipt_sha256": compatibility,
                    "current_before": gate["current_before"], "previous_before": gate["previous_before"],
                    "public_gate_operation_id": gate["operation_id"],
                    "public_gate_receipt_sha256": hashlib.sha256(gate_raw).hexdigest(),
                    "public_gate_quiesce_sha256": quiesce,
                    "public_gate_target_release": str(candidate),
                    "public_gate_target_source_sha": candidate_source,
                    "public_gate_target_artifact_sha256": candidate_artifact,
                    "public_gate_target_ci_receipt_sha256": candidate_ci,
                }

                def set_live_pointers(*, current: Path | None, previous: Path | None) -> None:
                    for name in ("current", "previous"):
                        pointer = app / name
                        if pointer.is_symlink() or pointer.exists():
                            pointer.unlink()
                    if current is not None:
                        (app / "current").symlink_to(current)
                    if previous is not None:
                        (app / "previous").symlink_to(previous)

                def invoke_stage() -> dict[str, object]:
                    return MODULE.stage_candidate_public(
                        app_dir=app,
                        expected_current=str(prior_current) if prior_current else "none",
                        expected_previous=str(prior_previous) if prior_previous else "none",
                        candidate_release=candidate,
                        transaction_state_path=state_path,
                        receipt_path=receipt_path,
                        drain_timeout_seconds=120,
                    )

                rendered = b"server { listen 443 ssl; server_name old-sparky.com; }\n"
                with contextlib.ExitStack() as stack:
                    patchers = (
                        mock.patch.object(MODULE, "_load_receipt", return_value=gate),
                        mock.patch.object(MODULE, "_transaction_state", return_value=(state, b"transaction")),
                        mock.patch.object(MODULE, "_candidate_acceptance_receipt"),
                        mock.patch.object(MODULE, "_check_gate_snippet_closed"),
                        mock.patch.object(MODULE, "_candidate_config_inputs", return_value=(b"vhost", b"deps", rendered, candidate_source, "8" * 64)),
                        mock.patch.object(MODULE, "_validate_public_config_dump"),
                        mock.patch.object(MODULE, "_candidate_readiness_access_policy_digest", return_value="9" * 64),
                        mock.patch.object(MODULE, "_validate_candidate_main_source"),
                        mock.patch.object(MODULE, "_static_tree_digest", return_value="a" * 64),
                        mock.patch.object(MODULE, "_verify_candidate_configs_installed"),
                        mock.patch.object(MODULE, "_run", return_value=""),
                        mock.patch.object(MODULE, "_check_config_dump", return_value=("b" * 64, [])),
                        mock.patch.object(MODULE, "_workers", return_value={}),
                        mock.patch.object(MODULE, "_master_pid", return_value=101),
                        mock.patch.object(MODULE, "_wait_for_drain"),
                        mock.patch.object(MODULE, "_local_probes"),
                        mock.patch.object(MODULE, "_private_candidate_listener_probe"),
                        mock.patch.object(MODULE, "_candidate_stage_digests", return_value=stage_digests),
                        mock.patch.object(MODULE, "_validate_host_proof"),
                        mock.patch.object(MODULE, "_verify_staged_candidate"),
                        mock.patch.object(MODULE, "_resume_reclose_marker", return_value=None),
                        mock.patch.object(MODULE, "_clear_reclose_marker"),
                        mock.patch.object(MODULE, "_origin_certificate_der", return_value=b"test-cert"),
                        mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost_path),
                        mock.patch.object(MODULE, "PUBLIC_GATE_SNIPPET", snippet_path),
                    )
                    for patcher in patchers:
                        stack.enter_context(patcher)
                    stage_validation = stack.enter_context(mock.patch.object(
                        MODULE,
                        "_validate_stage_receipt_for_transaction",
                        wraps=MODULE._validate_stage_receipt_for_transaction,
                    ))
                    # Drift in either live pointer fails closed before a stage receipt is written.
                    set_live_pointers(current=old_current, previous=old_previous)
                    with self.assertRaisesRegex(MODULE.GateError, "transaction-bound candidate activation"):
                        invoke_stage()
                    self.assertFalse(stage_path.exists())
                    if topology in {"upgrade", "rollback-E"}:
                        set_live_pointers(current=candidate, previous=old_previous)
                        with self.assertRaisesRegex(MODULE.GateError, "transaction-bound candidate activation"):
                            invoke_stage()
                        self.assertFalse(stage_path.exists())

                    # The immutable receipt still binds the old pointer snapshot.
                    with self.assertRaisesRegex(MODULE.GateError, "current-release binding differs"):
                        MODULE.stage_candidate_public(
                            app_dir=app, expected_current=str(candidate), expected_previous="none",
                            candidate_release=candidate, transaction_state_path=state_path,
                            receipt_path=receipt_path, drain_timeout_seconds=120,
                        )
                    self.assertFalse(stage_path.exists())

                    # A first install has no previous pointer; an upgrade has
                    # previous=old current. Both stage only at this exact live topology.
                    set_live_pointers(current=candidate, previous=old_current)
                    stage_result = invoke_stage()
                    self.assertTrue(stage_path.is_file())
                    stage_digest = hashlib.sha256(stage_path.read_bytes()).hexdigest()
                    self.assertEqual(stage_result["receipt_sha256"], stage_digest)

                    proof_path.write_bytes(b"{}")
                    proof_path.chmod(0o600)
                    state.update(
                        phase="host-smoke-passed",
                        public_gate_stage_receipt_sha256=stage_digest,
                        candidate_host_receipt_sha256=hashlib.sha256(b"{}").hexdigest(),
                    )
                    opened = MODULE.open_gate(
                        app_dir=app,
                        expected_current=str(prior_current) if prior_current else "none",
                        expected_previous=str(prior_previous) if prior_previous else "none",
                        candidate_release=candidate,
                        transaction_state_path=state_path,
                        receipt_path=receipt_path,
                        candidate_pass_receipt=proof_path,
                    )
                    self.assertEqual(opened["state"], "opened")
                    self.assertEqual(snippet_path.read_bytes(), MODULE.PUBLIC_GATE_OPEN_BYTES)
                    stage_validation.assert_called()

    def test_closed_forward_handoff_accepts_exact_candidate_generation_only_as_candidate_dump(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            releases = app / "releases"
            shared = app / "shared"
            releases.mkdir(parents=True)
            shared.mkdir()
            candidate = releases / "gha-123-1-aaaaaaaaaaaa"
            e_release = releases / "gha-90-1-cccccccccccc"
            candidate.mkdir()
            e_release.mkdir()
            (candidate / "deploy").mkdir()
            trusted_tools = Path(temporary) / "trusted-tools"
            trusted_tools.mkdir()
            trusted_gate_module = trusted_tools / "platform_nginx_public_gate.py"
            trusted_gate_module.write_bytes(b"trusted renderer fixture root\n")
            trusted_gate_module.chmod(0o644)
            source_renderer = Path(__file__).resolve().parents[1] / "tools" / "platform_install_nginx.py"
            trusted_renderer = trusted_tools / "platform_install_nginx.py"
            shutil.copyfile(source_renderer, trusted_renderer)
            trusted_renderer.chmod(stat.S_IMODE(source_renderer.stat().st_mode))
            shutil.copytree(
                Path(__file__).resolve().parents[1] / "deploy" / "nginx",
                candidate / "deploy" / "nginx",
            )
            source_sha = "a" * 40
            artifact_sha = "b" * 64
            acceptance = {
                "schema_version": 1,
                "kind": "platform-candidate-acceptance",
                "status": "passed",
                "source_sha": source_sha,
                "release_slug": candidate.name,
                "artifact_sha256": artifact_sha,
                "outer_artifact_id": "456",
                "outer_artifact_digest": "sha256:" + "c" * 64,
                "workflow_run_id": "123",
                "workflow_run_attempt": "1",
                "classifier_run_id": "789",
                "classifier_run_attempt": "1",
                "security_provenance_digest": "d" * 64,
                "baseline_runtime_proof_digest": None,
                "public_source_id": "https://old-sparky.com/api/v1/content/patch-index",
                "public_fixture_manifest_sha256": "e" * 64,
                "journey_report_sha256": "f" * 64,
                "cleanup_receipt_sha256": "0" * 64,
                "journeys": list(MODULE.ACCEPTANCE_JOURNEYS),
                "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0},
                "checks": {name: "passed" for name in MODULE.ACCEPTANCE_CHECKS},
            }
            acceptance_raw = MODULE._json_bytes(acceptance)
            candidate_ci = hashlib.sha256(acceptance_raw).hexdigest()
            metadata = {
                "artifact_format_version": 1,
                "release_slug": candidate.name,
                "source_git_commit": source_sha,
            }
            (candidate / "RELEASE.json").write_bytes(MODULE._json_bytes(metadata))
            (candidate / "RELEASE.json").chmod(0o444)
            acceptance_dir = shared / "candidate-acceptance" / candidate.name
            acceptance_dir.mkdir(parents=True)
            acceptance_path = acceptance_dir / f"{candidate_ci}.json"
            acceptance_path.write_bytes(acceptance_raw)
            acceptance_path.chmod(0o600)
            (app / "current").symlink_to(candidate)
            (app / "previous").symlink_to(e_release)

            shared_candidate = shared / "forward-release-evidence"
            shared_candidate.mkdir()
            vhost_path = Path(temporary) / "available.conf"
            main_path = Path(temporary) / "nginx.conf"
            headers_path = Path(temporary) / "headers.conf"
            snippet_path = Path(temporary) / "gate.conf"
            vhost_path.write_bytes(b"placeholder")
            main_path.write_bytes((candidate / "deploy/nginx/nginx.conf").read_bytes())
            headers_path.write_bytes((candidate / "deploy/nginx/snippets/deadlock-platform-security-headers.conf").read_bytes())
            snippet_path.write_bytes(MODULE.PUBLIC_GATE_CLOSED_BYTES)
            baseline_ci = "d" * 64
            compatibility = "e" * 64
            quiesce = "f" * 64
            op_id = "9" * 32
            forward = {
                "operation": "install", "recovery_authorized_from_phase": "nginx-pending",
                "public_gate_receipt_sha256": "0" * 64, "public_gate_operation_id": op_id,
                "candidate_release": str(candidate), "candidate_source_sha": source_sha,
                "candidate_artifact_sha256": artifact_sha,
                "candidate_ci_receipt_sha256": candidate_ci,
                "baseline_ci_receipt_sha256": baseline_ci,
                "baseline_compatibility_receipt_sha256": compatibility,
                "public_gate_quiesce_sha256": quiesce,
                "current_before": str(e_release),
            }
            old_receipt = {
                "schema_version": 2, "state": "closed", "operation": "install", "operation_id": op_id,
                "app_dir": str(app), "current_before": str(e_release),
                "previous_before": str(releases / "gha-80-1-dddddddddddd"), "vhost_path": str(vhost_path),
                "candidate_release": str(candidate), "candidate_source_sha": source_sha,
                "candidate_artifact_sha256": artifact_sha,
                "candidate_ci_receipt_sha256": candidate_ci,
                "baseline_ci_receipt_sha256": baseline_ci,
                "baseline_compatibility_receipt_sha256": compatibility,
                "prior_open_receipt_sha256": None,
                "quiesce_state_sha256": quiesce,
                "vhost_before": {"sha256": "2" * 64, "device": 1, "inode": 2, "mode": 0o644, "owner": 0},
                "gate_snippet_before": None,
                "maintenance_vhost_identity": {"sha256": "0" * 64},
                "gate_snippet_current_identity": {"sha256": "3" * 64},
                "nginx_master_pid": 101,
                "old_workers": [],
                "drain_timeout_seconds": 30,
                "created_unix_ns": 1,
                "closed_unix_ns": 2,
                "closed_receipt_sha256": "4" * 64,
                "nginx_generation_stop_proof": {
                    "unit": "nginx.service", "unit_sha256": "1" * 64,
                    "old_master_pid": 90, "stopped_control_group": "/system.slice/nginx.service",
                    "generation_absent": True, "listeners_absent": [80, 443, 8443],
                    "new_master_pid": 101, "verified_unix_ns": 3,
                },
                "maintenance_sha256": hashlib.sha256(MODULE.render_maintenance_config()).hexdigest(),
            }
            receipt_path = shared / ".release-public-gate.json"
            receipt_raw = MODULE._json_bytes(old_receipt)
            receipt_path.write_bytes(receipt_raw)
            receipt_path.chmod(0o600)
            archived_receipt_dir = shared / "public-gate-receipts"
            archived_receipt_dir.mkdir()
            archived_receipt_path = archived_receipt_dir / f"{hashlib.sha256(receipt_raw).hexdigest()}.json"
            archived_receipt_path.write_bytes(receipt_raw)
            archived_receipt_path.chmod(0o600)
            forward["public_gate_receipt_sha256"] = hashlib.sha256(receipt_raw).hexdigest()
            forward_raw = MODULE._json_bytes(forward)
            forward_digest = hashlib.sha256(forward_raw).hexdigest()
            (shared_candidate / f"{forward_digest}.json").write_bytes(forward_raw)
            (shared_candidate / f"{forward_digest}.json").chmod(0o600)
            state = {
                "operation": "rollback", "public_gate_target_release": str(e_release),
                "public_gate_target_source_sha": "c" * 40,
                "public_gate_target_artifact_sha256": "d" * 64,
                "public_gate_target_ci_receipt_sha256": "e" * 64,
                "forward_install_journal_sha256": forward_digest,
                "baseline_ci_receipt_sha256": baseline_ci,
                "baseline_compatibility_receipt_sha256": compatibility,
            }
            with mock.patch.object(MODULE, "__file__", str(trusted_gate_module)):
                candidate_rendered = MODULE._candidate_config_inputs(candidate)[2]
            rendered_text = candidate_rendered.decode("utf-8")
            self.assertIn("listen 127.0.0.1:8443 ssl;", rendered_text)
            self.assertIn("server_name old-sparky.com;", rendered_text)
            self.assertIn("ssl_certificate /opt/oldsparky/platform/shared/tls/old-sparky.com-origin.pem;", rendered_text)
            self.assertIn("location /api/ {\n        proxy_pass http://platform_api;", rendered_text)
            self.assertIn("location / {\n        proxy_pass http://platform_web;", rendered_text)
            self.assertNotIn("listen 127.0.0.1:8443 ssl default_server;", rendered_text)
            source_vhost_text = (candidate / "deploy/nginx/deadlock-platform.conf").read_text(encoding="utf-8")
            self.assertIn("upstream platform_api {\n    server 127.0.0.1:8010;", source_vhost_text)
            self.assertIn("upstream platform_web {\n    server 127.0.0.1:3000;", source_vhost_text)
            vhost_path.write_bytes(candidate_rendered)
            calls: list[tuple[bool, bool]] = []
            real_read_regular = MODULE._read_regular
            real_file_identity = MODULE._file_identity

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_CLOSED_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                return real_read_regular(path, expected_owner=expected_owner)

            def file_identity(path: Path):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return {"sha256": hashlib.sha256(MODULE.PUBLIC_GATE_CLOSED_BYTES).hexdigest()}
                return real_file_identity(path)

            def validate_dump(*, maintenance: bool, candidate: bool = False):
                calls.append((maintenance, candidate))
                try:
                    return MODULE._validate_public_config_dump(
                        candidate_rendered.decode("utf-8"), maintenance=maintenance, candidate=candidate,
                    )
                except MODULE.GateError as exc:
                    raise MODULE.GateError(f"candidate={candidate}: {exc}") from exc

            # Build the same expanded file sequence that `nginx -T` emits for
            # this real renderer output: main config, installed candidate
            # vhost, its included security snippet, and the independent gate
            # snippet. The only difference between the two topologies is the
            # exact gate snippet bytes.
            def effective_dump(gate_bytes: bytes) -> str:
                return "\n".join((
                    "# configuration file /etc/nginx/nginx.conf:",
                    main_path.read_text(encoding="utf-8"),
                    "# configuration file /etc/nginx/sites-enabled/oldsparky-platform.conf:",
                    candidate_rendered.decode("utf-8"),
                    "# configuration file /etc/nginx/snippets/deadlock-platform-security-headers.conf:",
                    headers_path.read_text(encoding="utf-8"),
                    "# configuration file /etc/nginx/snippets/oldsparky-public-gate.conf:",
                    gate_bytes.decode("ascii"),
                ))

            closed_inventory = MODULE._validate_public_config_dump(
                effective_dump(MODULE.PUBLIC_GATE_CLOSED_BYTES), maintenance=True, candidate=True,
            )
            open_inventory = MODULE._validate_public_config_dump(
                effective_dump(MODULE.PUBLIC_GATE_OPEN_BYTES), maintenance=False, candidate=True,
            )
            self.assertEqual(len(closed_inventory), 4)
            self.assertEqual(open_inventory, closed_inventory)
            listener_counts: dict[str, int] = {}
            for row in closed_inventory:
                for endpoint in row["listen"]:
                    listener_counts[endpoint] = listener_counts.get(endpoint, 0) + 1
            self.assertEqual(listener_counts, {
                "80": 2, "[::]:80": 2, "443": 1, "[::]:443": 1, "127.0.0.1:8443": 1,
            })

            with (
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost_path),
                mock.patch.object(MODULE, "NGINX_MAIN_CONFIG", main_path),
                mock.patch.object(MODULE, "NGINX_SECURITY_SNIPPET", headers_path),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_file_identity", side_effect=file_identity),
                mock.patch.object(MODULE, "_check_enabled_link"),
                mock.patch.object(MODULE, "__file__", str(trusted_gate_module)),
                mock.patch.object(MODULE, "_run", return_value=""),
                mock.patch.object(MODULE, "_check_config_dump", side_effect=validate_dump),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_nginx_unit_identity", return_value=({"ActiveState": "active"}, "1" * 64, 101)),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "An effective public Nginx server block is not closed"):
                    MODULE._validate_public_config_dump(
                        candidate_rendered.decode("utf-8"), maintenance=True, candidate=False,
                    )
                handed = MODULE._handoff_closed_forward_install(
                    app, state, b"state", old_receipt, receipt_raw,
                    current=candidate, previous=e_release,
                )
            self.assertEqual(calls, [(True, True)])
            self.assertEqual(handed["operation"], "rollback")
            self.assertEqual(handed["candidate_release"], str(e_release))
            state["phase"] = "prepared"
            with (
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost_path),
                mock.patch.object(MODULE, "NGINX_MAIN_CONFIG", main_path),
                mock.patch.object(MODULE, "NGINX_SECURITY_SNIPPET", headers_path),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_file_identity", side_effect=file_identity),
                mock.patch.object(MODULE, "__file__", str(trusted_gate_module)),
            ):
                self.assertTrue(MODULE._verified_closed_forward_candidate(app, state, handed))
                wrong_journal = dict(state)
                wrong_journal["forward_install_journal_sha256"] = "f" * 64
                with self.assertRaisesRegex(MODULE.GateError, "Cannot safely open required file"):
                    MODULE._verified_closed_forward_candidate(app, wrong_journal, handed)

                exact_vhost = vhost_path.read_bytes()
                vhost_path.write_bytes(exact_vhost + b"# drift\n")
                with self.assertRaisesRegex(MODULE.GateError, "exact trusted forward candidate"):
                    MODULE._verified_closed_forward_candidate(app, state, handed)
                vhost_path.write_bytes(exact_vhost)

            # Opening the independent snippet cannot qualify as a closed
            # candidate handoff, even when the candidate files remain exact.
            snippet_path.write_bytes(MODULE.PUBLIC_GATE_OPEN_BYTES)
            def read_gate_snippet(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return snippet_path.read_bytes(), _stat(mode=stat.S_IFREG | 0o644)
                return real_read_regular(path, expected_owner=expected_owner)

            with (
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost_path),
                mock.patch.object(MODULE, "NGINX_MAIN_CONFIG", main_path),
                mock.patch.object(MODULE, "NGINX_SECURITY_SNIPPET", headers_path),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_gate_snippet),
                mock.patch.object(MODULE, "_file_identity", side_effect=file_identity),
                mock.patch.object(MODULE, "__file__", str(trusted_gate_module)),
                self.assertRaisesRegex(MODULE.GateError, "snippet is not exactly closed"),
            ):
                MODULE._verified_closed_forward_candidate(app, state, handed)

    def test_candidate_acceptance_consumer_matches_producer_digest_contract(self) -> None:
        source_sha = "a" * 40
        release_slug = f"gha-123-1-{source_sha[:12]}"
        candidate = Path("/tmp/app/releases") / release_slug
        archive_sha = "b" * 64
        outer_digest = "sha256:" + "c" * 64
        security_digest = "d" * 64

        def producer_value(
            baseline_proof: str | None,
            security_proof: str = security_digest,
        ) -> dict[str, object]:
            return {
                "schema_version": 1,
                "kind": "platform-candidate-acceptance",
                "status": "passed",
                "source_sha": source_sha,
                "release_slug": release_slug,
                "artifact_sha256": archive_sha,
                "outer_artifact_id": "456",
                "outer_artifact_digest": outer_digest,
                "workflow_run_id": "123",
                "workflow_run_attempt": "1",
                "classifier_run_id": "789",
                "classifier_run_attempt": "1",
                "security_provenance_digest": security_proof,
                "baseline_runtime_proof_digest": baseline_proof,
                "public_source_id": "https://old-sparky.com/api/v1/content/patch-index",
                "public_fixture_manifest_sha256": "e" * 64,
                "journey_report_sha256": "f" * 64,
                "cleanup_receipt_sha256": "0" * 64,
                "journeys": list(MODULE.ACCEPTANCE_JOURNEYS),
                "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0},
                "checks": {name: "passed" for name in MODULE.ACCEPTANCE_CHECKS},
            }

        def consume(
            value: dict[str, object], *, allow_database_binding: bool = False,
            operation: str = "install",
        ) -> dict[str, object]:
            raw = PRODUCER._json_bytes(value)
            digest = hashlib.sha256(raw).hexdigest()
            if operation == "rollback":
                transaction = {
                    "operation": operation,
                    "public_gate_target_release": str(candidate),
                    "public_gate_target_source_sha": source_sha,
                    "public_gate_target_artifact_sha256": archive_sha,
                    "public_gate_target_ci_receipt_sha256": digest,
                    "public_gate_target_ci_receipt_path": (
                        f"/tmp/app/shared/candidate-acceptance/{release_slug}/{digest}.json"
                    ),
                }
            else:
                transaction = {
                    "operation": operation,
                    "candidate_release": str(candidate),
                    "candidate_source_sha": source_sha,
                    "candidate_artifact_sha256": archive_sha,
                    "candidate_ci_receipt_sha256": digest,
                }
            with (
                mock.patch.object(MODULE, "_checked_directory"),
                mock.patch.object(
                    MODULE,
                    "_read_regular",
                    return_value=(raw, _stat(mode=stat.S_IFREG | 0o600, uid=0, nlink=1)),
                ),
            ):
                return MODULE._candidate_acceptance_receipt(
                    Path("/tmp/app"), transaction, candidate,
                    allow_database_binding=allow_database_binding,
                )

        expected_template = producer_value(None)
        expected = {
            "source_sha": source_sha,
            "release_slug": release_slug,
            "archive_sha256": archive_sha,
            "outer_artifact_id": "456",
            "outer_artifact_digest": outer_digest,
            "workflow_run_id": "123",
            "workflow_run_attempt": "1",
            "classifier_run_id": "789",
            "classifier_run_attempt": "1",
            "archive_origin_run_id": "123",
            "archive_origin_run_attempt": "1",
            "security_provenance_digest": security_digest,
            "baseline_proof_digest": "none",
            "candidate_receipt_sha256": hashlib.sha256(PRODUCER._json_bytes(expected_template)).hexdigest(),
        }
        produced = PRODUCER.validate_receipt(PRODUCER._json_bytes(expected_template), expected=expected)
        self.assertIsNone(produced["baseline_runtime_proof_digest"])

        accepted = consume(produced)
        self.assertEqual(accepted["outer_artifact_digest"], outer_digest)
        self.assertIsNone(accepted["baseline_runtime_proof_digest"])

        database_bound = producer_value(None)
        database_bound.update({
            "schema_version": 2,
            "database_oid": 16384,
            "database_binding_sha256": "7" * 64,
        })
        with self.assertRaisesRegex(MODULE.GateError, "fields are incomplete"):
            consume(database_bound, operation="rollback")
        with self.assertRaisesRegex(MODULE.GateError, "reserved for an authenticated E rollback target"):
            consume(database_bound, allow_database_binding=True)
        accepted_database_bound = consume(
            database_bound, allow_database_binding=True, operation="rollback",
        )
        self.assertEqual(accepted_database_bound["database_oid"], 16384)

        for field, invalid in (("database_oid", True), ("database_binding_sha256", "bad")):
            with self.subTest(database_binding_field=field), self.assertRaisesRegex(
                MODULE.GateError, "database binding is malformed",
            ):
                invalid_receipt = {**database_bound, field: invalid}
                consume(invalid_receipt, allow_database_binding=True, operation="rollback")

        prefixed_security = "sha256:" + "9" * 64
        prefixed_security_value = producer_value(None, prefixed_security)
        prefixed_security_expected = {
            **expected,
            "security_provenance_digest": prefixed_security,
            "candidate_receipt_sha256": hashlib.sha256(
                PRODUCER._json_bytes(prefixed_security_value)
            ).hexdigest(),
        }
        prefixed_security_produced = PRODUCER.validate_receipt(
            PRODUCER._json_bytes(prefixed_security_value), expected=prefixed_security_expected,
        )
        self.assertEqual(consume(prefixed_security_produced)["security_provenance_digest"], prefixed_security)

        for proof in ("1" * 64, "sha256:" + "2" * 64):
            with self.subTest(baseline_proof=proof[:12]):
                value = producer_value(proof)
                producer_expected = {**expected, "baseline_proof_digest": proof}
                producer_expected["candidate_receipt_sha256"] = hashlib.sha256(PRODUCER._json_bytes(value)).hexdigest()
                produced_with_proof = PRODUCER.validate_receipt(PRODUCER._json_bytes(value), expected=producer_expected)
                accepted_with_proof = consume(produced_with_proof)
                self.assertEqual(accepted_with_proof["baseline_runtime_proof_digest"], proof)

        invalid_receipts = (
            ("outer missing canonical prefix", "outer_artifact_digest", "c" * 64),
            ("outer wrong prefix", "outer_artifact_digest", "sha512:" + "c" * 64),
            ("outer uppercase hex", "outer_artifact_digest", "sha256:" + "C" * 64),
            ("outer wrong length", "outer_artifact_digest", "sha256:" + "c" * 63),
            ("proof wrong prefix", "security_provenance_digest", "sha512:" + "d" * 64),
            ("proof uppercase hex", "security_provenance_digest", "D" * 64),
            ("proof wrong length", "security_provenance_digest", "d" * 63),
            ("security proof missing", "security_provenance_digest", None),
            ("baseline non-null sentinel", "baseline_runtime_proof_digest", "none"),
            ("baseline invalid non-null", "baseline_runtime_proof_digest", "not-a-digest"),
            ("content digest prefix", "journey_report_sha256", "sha256:" + "f" * 64),
            ("content digest uppercase", "journey_report_sha256", "F" * 64),
        )
        for label, field, invalid in invalid_receipts:
            with self.subTest(invalid=label), self.assertRaisesRegex(MODULE.GateError, "digest is malformed"):
                value = producer_value(None)
                value[field] = invalid
                consume(value)

    def test_absent_future_candidate_is_allowed_only_when_internal_phase_allows_it(self) -> None:
        app = Path("/opt/oldsparky/platform")
        candidate = app / "releases" / "gha-123-1-abcdef123456"
        with (
            mock.patch.object(MODULE, "_checked_absolute_directory", return_value=app),
            mock.patch.object(MODULE, "_checked_directory", return_value=_stat(mode=stat.S_IFDIR | 0o755)),
            mock.patch.object(MODULE.os.path, "lexists", return_value=False),
        ):
            self.assertEqual(MODULE._candidate_path(candidate, app, allow_absent=True), (candidate, False))
            with self.assertRaisesRegex(MODULE.GateError, "has not been staged"):
                MODULE._candidate_path(candidate, app, allow_absent=False)

    def test_close_persists_intent_before_vhost_mutation_and_keeps_crash_state(self) -> None:
        app = Path("/tmp") / f"oldsparky-platform-gate-{os.getpid()}-{time.time_ns()}"
        app.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, app, ignore_errors=True)
        shared = app / "shared"
        shared.mkdir(mode=0o700)
        snippet_path = shared / ".release-public-gate-fixture.conf"
        vhost_path = shared / "active-vhost-fixture.conf"
        old = app / "releases" / "old"
        candidate = app / "releases" / "candidate"
        receipt_path = app / "shared" / ".release-public-gate.json"
        transaction_path = app / "shared" / ".release-operation.json"
        transaction = {
            "operation": "install",
            "phase": "quiesce-pending",
            "candidate_release": str(candidate),
            "candidate_source_sha": "b" * 40,
            "candidate_artifact_sha256": "c" * 64,
            "candidate_ci_receipt_sha256": "9" * 64,
            "baseline_compatibility_receipt_sha256": "8" * 64,
            "baseline_ci_receipt_sha256": "9" * 64,
            "current_before": str(old),
            "previous_before": None,
        }
        events: list[tuple[str, object]] = []
        fake_file_stat = _stat(mode=stat.S_IFREG | 0o644, ino=22)
        generation_identity = {
            "control_group": "/system.slice/nginx.service",
            "root_device": 1, "root_inode": 2,
            "slice_device": 1, "slice_inode": 3,
            "group_device": 1, "group_inode": 4,
            "unit_sha256": "a" * 64, "master_pid": 10,
            "processes": [
                {"pid": 10, "start_time": 6},
                {"pid": 11, "start_time": 7},
            ],
        }
        persisted_intents: list[dict[str, object]] = []

        def persist(_path: Path, value: dict[str, object]) -> None:
            events.append(("intent", value["state"]))
            persisted_intents.append(value.copy())

        def mutate(_info: os.stat_result, _digest: str, _content: bytes) -> None:
            self.assertEqual(events, [("intent", "closing")])
            self.assertEqual(persisted_intents[0]["nginx_generation_identity"], generation_identity)
            self.assertEqual(snippet_path.read_bytes(), MODULE.PUBLIC_GATE_CLOSED_BYTES)
            events.append(("vhost", "maintenance"))

        patchers = (
            mock.patch.object(MODULE.os, "geteuid", return_value=0),
            mock.patch.object(MODULE, "_checked_absolute_directory", return_value=app),
            mock.patch.object(MODULE, "_checked_directory", return_value=_stat(mode=stat.S_IFDIR | 0o755)),
            mock.patch.object(MODULE, "_canonical_release", side_effect=lambda path, _app: Path(path)),
            mock.patch.object(MODULE, "_parse_pointer_argument", side_effect=lambda value, _app: None if value == "none" else Path(value)),
            mock.patch.object(MODULE, "_pointer_target", side_effect=[old, None]),
            mock.patch.object(MODULE, "_transaction_state", return_value=(transaction, MODULE._json_bytes(transaction))),
            mock.patch.object(MODULE, "_check_enabled_link"),
            mock.patch.object(MODULE, "_candidate_acceptance_receipt"),
            mock.patch.object(MODULE, "_read_regular", return_value=(b"old nginx config", fake_file_stat)),
            mock.patch.object(MODULE, "_master_pid", return_value=10),
            mock.patch.object(MODULE, "_workers", return_value={11: {"pid": 11, "start_time": 7, "title_sha256": "f" * 64}}),
            mock.patch.object(MODULE, "_nginx_unit_identity", return_value=({"ActiveState": "active"}, "a" * 64, 10)),
            mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value=generation_identity),
            mock.patch.object(MODULE, "_atomic_private_json", side_effect=persist),
            mock.patch.multiple(MODULE, PUBLIC_GATE_SNIPPET=snippet_path, VHOST_AVAILABLE=vhost_path),
            mock.patch.object(MODULE, "_write_vhost_if_unchanged", side_effect=mutate),
            mock.patch.object(
                MODULE.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [MODULE.NGINX_BIN, "-t"], 1, "", "synthetic nginx config failure secret-sentinel"
                ),
            ),
        )
        with contextlib.ExitStack() as patch_stack:
            for patcher in patchers:
                patch_stack.enter_context(patcher)
            stderr = io.StringIO()
            stdout = io.StringIO()
            with contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
                result = MODULE.main([
                    "close", "--diagnostic",
                    "--app-dir", str(app),
                    "--expected-current", str(old),
                    "--expected-previous", "none",
                    "--candidate-release", str(candidate),
                    "--candidate-source-sha", "b" * 40,
                    "--candidate-artifact-sha256", "c" * 64,
                    "--transaction-state", str(transaction_path),
                    "--receipt", str(receipt_path),
                    "--drain-timeout-seconds", "30",
                ])
        self.assertEqual(
            events,
            [("intent", "closing"), ("vhost", "maintenance")],
            f"result={result}; diagnostic={stderr.getvalue()}",
        )
        self.assertEqual(result, 1)
        self.assertEqual(stdout.getvalue(), "")
        diagnostic = stderr.getvalue()
        self.assertIn(
            "RELEASE_GATE_DIAG schema=1 status=failed phase=nginx_config_test\n",
            diagnostic,
        )
        self.assertNotIn("secret-sentinel", diagnostic)
        detail_line = next(
            line for line in diagnostic.splitlines()
            if line.startswith("RELEASE_GATE_PRIVATE_DETAIL schema=1 kind=command_stderr ")
        )
        encoded = detail_line.rsplit(" base64=", 1)[1]
        self.assertLessEqual(len(encoded), 2800)
        self.assertEqual(
            __import__("base64").b64decode(encoded),
            b"synthetic nginx config failure secret-sentinel",
        )
        self.assertIn("public gate failed: diagnostic captured", diagnostic)

    def test_private_gate_detail_is_bounded_and_reports_truncation(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            MODULE._emit_private_gate_detail("command_stderr", b"x" * 3000)
        line = stderr.getvalue().strip()
        self.assertIn("bytes=2048 truncated=true", line)
        self.assertNotIn("x" * 64, line)

    def test_private_origin_stage_probe_uses_pinned_loopback_tls_and_worker_contract(self) -> None:
        candidate = Path("/opt/oldsparky/platform/releases/gha-123-1-aaaaaaaaaaaa")
        certificate = b"exact-origin-certificate-der"
        calls: list[tuple[str, str, bytes, int]] = []

        def https_response(address: str, route: str, pinned: bytes, *, port: int = 443):
            calls.append((address, route, pinned, port))
            if route.startswith("/api/"):
                body = b'{"status":"ok","service":"deadlock-platform-api"}'
                return 200, body, {"content-type": "application/json"}
            return 200, b"<html>candidate</html>", {"content-type": "text/html; charset=utf-8"}

        service_identity = mock.Mock(return_value=({}, True))
        worker_ping = mock.Mock(return_value=True)
        with (
            mock.patch.object(MODULE, "_origin_certificate_der", return_value=certificate) as cert,
            mock.patch.object(MODULE, "_https_response", side_effect=https_response),
            mock.patch.object(
                MODULE.runpy, "run_path",
                return_value={"_service_identity": service_identity, "_worker_ping": worker_ping},
            ),
        ):
            MODULE._private_candidate_listener_probe(candidate)
            self.assertEqual(MODULE.TLS_CERTIFICATE, Path("/opt/oldsparky/platform/shared/tls/old-sparky.com-origin.pem"))
            cert.assert_called_once_with()
            self.assertEqual(calls, [
                ("127.0.0.1", "/api/v1/health/live", certificate, 8443),
                ("127.0.0.1", "/api/v1/health/ready", certificate, 8443),
                ("127.0.0.1", "/", certificate, 8443),
            ])
            service_identity.assert_called_once_with(candidate)
            worker_ping.assert_called_once_with(candidate)

            worker_ping.return_value = False
            with self.assertRaisesRegex(MODULE.GateError, "Private candidate worker is not ready"):
                MODULE._private_candidate_listener_probe(candidate)

    def test_private_https_exchange_is_direct_get_with_canonical_sni_host_and_exact_pin(self) -> None:
        address = "127.0.0.1"
        route = "/api/v1/health/live"
        certificate = b"exact-origin-certificate-der"
        fake_socket = mock.Mock()
        fake_tls = mock.MagicMock()
        fake_tls.__enter__.return_value = fake_tls
        fake_tls.getpeercert.return_value = certificate
        context = mock.Mock()
        context.wrap_socket.return_value = fake_tls
        response = mock.Mock()
        response.status = 200
        response.read.return_value = b'{"status":"ok"}'
        response.getheaders.return_value = [("Content-Type", "application/json")]

        with (
            mock.patch.object(MODULE.socket, "socket", return_value=fake_socket) as socket_create,
            mock.patch.object(MODULE.ssl, "SSLContext", return_value=context) as ssl_context,
            mock.patch.object(MODULE.http.client, "HTTPResponse", return_value=response),
        ):
            status, body, headers = MODULE._https_exchange(
                address, route, certificate, port=8443,
            )

        socket_create.assert_called_once_with(MODULE.socket.AF_INET, MODULE.socket.SOCK_STREAM)
        fake_socket.settimeout.assert_called_once_with(5)
        fake_socket.connect.assert_called_once_with((address, 8443))
        ssl_context.assert_called_once_with(MODULE.ssl.PROTOCOL_TLS_CLIENT)
        self.assertFalse(context.check_hostname)
        self.assertEqual(context.verify_mode, MODULE.ssl.CERT_NONE)
        context.wrap_socket.assert_called_once_with(fake_socket, server_hostname="old-sparky.com")
        fake_tls.getpeercert.assert_called_once_with(binary_form=True)
        fake_tls.sendall.assert_called_once_with(
            b"GET /api/v1/health/live HTTP/1.1\r\n"
            b"Host: old-sparky.com\r\nConnection: close\r\n\r\n"
        )
        fake_socket.close.assert_called_once_with()
        self.assertEqual((status, body, headers), (200, b'{"status":"ok"}', [("Content-Type", "application/json")]))

    def test_origin_certificate_reader_accepts_root_owned_mode_0600_pin(self) -> None:
        der = b"exact-origin-certificate-der"
        pem = b"-----BEGIN CERTIFICATE-----\ntest\n-----END CERTIFICATE-----\n"
        stat_result = _stat(mode=stat.S_IFREG | 0o600, uid=0, nlink=1)
        with (
            mock.patch.object(MODULE, "_checked_directory") as checked_directory,
            mock.patch.object(MODULE, "_read_regular", return_value=(pem, stat_result)) as read_regular,
            mock.patch.object(MODULE.ssl, "PEM_cert_to_DER_cert", return_value=der),
            mock.patch.object(
                MODULE.subprocess, "run",
                return_value=subprocess.CompletedProcess(["openssl"], 0, stdout="", stderr=""),
            ) as openssl,
        ):
            self.assertEqual(MODULE._origin_certificate_der(), der)
        checked_directory.assert_called_once_with(MODULE.TLS_CERTIFICATE.parent, owner=0)
        read_regular.assert_called_once_with(MODULE.TLS_CERTIFICATE, expected_owner=0)
        self.assertEqual(openssl.call_count, 2)
        self.assertTrue(all(call.kwargs["input"] == der for call in openssl.call_args_list))

    def test_candidate_stage_diagnostic_cli_emits_closed_phase_and_redacted_detail(self) -> None:
        args = [
            "stage-candidate-public", "--diagnostic",
            "--app-dir", "/opt/oldsparky/platform",
            "--expected-current", "/opt/oldsparky/platform/releases/old",
            "--expected-previous", "none",
            "--candidate-release", "/opt/oldsparky/platform/releases/new",
            "--transaction-state", "/opt/oldsparky/platform/shared/.release-operation.json",
            "--receipt", "/opt/oldsparky/platform/shared/.release-public-gate.json",
            "--drain-timeout-seconds", "120",
        ]

        def fail_private_probe(**_kwargs):
            MODULE._set_gate_diagnostic_phase("stage_private_origin_probe")
            raise MODULE.GateError("private-origin secret-sentinel")

        stderr = io.StringIO()
        with (
            mock.patch.object(MODULE, "stage_candidate_public", side_effect=fail_private_probe),
            contextlib.redirect_stderr(stderr),
        ):
            result = MODULE.main(args)
        diagnostic = stderr.getvalue()
        self.assertEqual(result, 1)
        self.assertIn(
            "RELEASE_GATE_DIAG schema=1 status=failed phase=stage_private_origin_probe",
            diagnostic,
        )
        self.assertNotIn("private-origin secret-sentinel", diagnostic)
        detail = next(line for line in diagnostic.splitlines() if line.startswith("RELEASE_GATE_PRIVATE_DETAIL "))
        encoded = detail.rsplit(" base64=", 1)[1]
        self.assertEqual(__import__("base64").b64decode(encoded), b"private-origin secret-sentinel")

    def test_stage_diagnostic_forwarder_accepts_only_closed_phase_and_private_detail(self) -> None:
        controller = SCRIPT_PATH.with_name("platform_release_deploy.sh").read_text(encoding="utf-8")
        start = controller.index("forward_public_gate_stage_diagnostic() {")
        end = controller.index("\n}\n", start) + 3
        function = controller[start:end]
        evidence = "\n".join((
            "RELEASE_GATE_DIAG schema=1 status=failed phase=stage_private_origin_probe",
            "RELEASE_GATE_PRIVATE_DETAIL schema=1 kind=validator_error bytes=6 truncated=false base64=c2VjcmV0",
            "RELEASE_GATE_DIAG schema=1 status=failed phase=arbitrary_path",
            "raw secret-sentinel /etc/private",
        ))
        result = subprocess.run(
            ["bash", "-c", function + "\nforward_public_gate_stage_diagnostic \"$1\"\n", "test", evidence],
            check=False, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("phase=stage_private_origin_probe", result.stderr)
        self.assertIn("base64=c2VjcmV0", result.stderr)
        self.assertNotIn("arbitrary_path", result.stderr)
        self.assertNotIn("secret-sentinel", result.stderr)
        stage_start = controller.index("stage_gate_output=\"$(")
        stage_call = controller[stage_start:controller.index("record-candidate-public-stage", stage_start)]
        self.assertIn("--diagnostic", stage_call)
        self.assertIn("forward_public_gate_stage_diagnostic", stage_call)

    def test_new_install_supersedes_opened_p_with_independent_baseline_ci_identity(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as raw_root:
            app = Path(raw_root) / "app"
            shared = app / "shared"
            previous = app / "releases" / "e-release"
            current = app / "releases" / "p-release"
            app.mkdir()
            (shared / "baseline-compatibility" / previous.name).mkdir(parents=True)
            old_baseline = {
                "source_sha": "e" * 40, "release_slug": previous.name,
                "artifact_sha256": "1" * 64, "release_json_sha256": "2" * 64,
                "outer_artifact_id": "10", "outer_artifact_digest": "sha256:" + "3" * 64,
                "run_id": "4", "run_attempt": "5",
            }
            old_candidate = {
                "source_sha": "p" * 40, "release_slug": current.name,
                "artifact_sha256": "4" * 64, "release_json_sha256": "5" * 64,
                "outer_artifact_id": "20", "outer_artifact_digest": "sha256:" + "6" * 64,
                "run_id": "7", "run_attempt": "8",
            }
            compatibility_raw = MODULE._json_bytes({"baseline": old_baseline, "candidate": old_candidate})
            prior_compat_digest = hashlib.sha256(compatibility_raw).hexdigest()
            compatibility_path = shared / "baseline-compatibility" / previous.name / f"{prior_compat_digest}.json"
            compatibility_path.write_bytes(compatibility_raw)
            compatibility_path.chmod(0o600)
            new_baseline = {
                "source_sha": old_candidate["source_sha"],
                "release_slug": current.name,
                "artifact_sha256": old_candidate["artifact_sha256"],
            }
            receipt = {
                "state": "opened", "operation": "install", "app_dir": str(app),
                "candidate_release": str(current), "current_before": str(previous),
                "candidate_source_sha": old_candidate["source_sha"],
                "candidate_artifact_sha256": old_candidate["artifact_sha256"],
                "candidate_ci_receipt_sha256": "a" * 64,
                "baseline_ci_receipt_sha256": "b" * 64,
                "baseline_compatibility_receipt_sha256": prior_compat_digest,
                "candidate_vhost_identity": {"device": 1, "inode": 2},
                "gate_snippet_open_identity": {"device": 3, "inode": 4},
            }
            receipt_raw = MODULE._json_bytes(receipt)
            new_compat_digest = "d" * 64
            state = {"baseline_ci_receipt_sha256": "e" * 64,
                     "baseline_compatibility_receipt_sha256": new_compat_digest}
            verifier_calls: list[dict[str, object]] = []
            namespace = {
                "verify_and_store_baseline_compatibility": lambda **values: None,
                "verify_opened_gate": lambda **values: verifier_calls.append(values),
            }
            real_read = MODULE._read_regular

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_OPEN_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                return real_read(path, expected_owner=expected_owner)

            with (
                mock.patch.object(MODULE, "_saved_install_baseline", return_value=(new_baseline, {}, {})),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: current if name == "current" else previous),
                mock.patch.object(MODULE, "_file_identity", side_effect=[receipt["candidate_vhost_identity"], receipt["gate_snippet_open_identity"]]),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_archive_prior_open_gate", return_value=hashlib.sha256(receipt_raw).hexdigest()),
                mock.patch.object(MODULE.runpy, "run_path", return_value=namespace),
            ):
                digest = MODULE._verify_prior_open_for_new_install(
                    app, state, receipt, receipt_raw, current=current, previous=previous,
                    transaction_state_sha256="f" * 64,
                )
            self.assertEqual(digest, hashlib.sha256(receipt_raw).hexdigest())
            self.assertNotEqual(receipt["candidate_ci_receipt_sha256"], state["baseline_ci_receipt_sha256"])
            self.assertNotEqual(prior_compat_digest, new_compat_digest)
            self.assertEqual(verifier_calls[0]["candidate_receipt_sha256"], receipt["candidate_ci_receipt_sha256"])
            self.assertEqual(verifier_calls[0]["baseline_receipt_sha256"], receipt["baseline_ci_receipt_sha256"])
            historical_calls: list[dict[str, object]] = []
            historical_namespace = {
                "verify_and_store_baseline_compatibility": lambda **values: None,
                "verify_opened_gate": lambda **values: self.fail("generic verifier used for fixed P1"),
                "verify_historical_opened_gate_incident": lambda **values: (
                    historical_calls.append(values)
                    or {"opened_receipt_sha256": hashlib.sha256(receipt_raw).hexdigest()}
                ),
            }
            with (
                mock.patch.object(MODULE, "INCIDENT_PRIOR_P1_RELEASE", current),
                mock.patch.object(MODULE, "INCIDENT_PRIOR_E_RELEASE", previous),
                mock.patch.object(MODULE, "INCIDENT_PRIOR_P1_SOURCE_SHA", old_candidate["source_sha"]),
                mock.patch.object(MODULE, "_saved_install_baseline", return_value=(new_baseline, {}, {})),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: current if name == "current" else previous),
                mock.patch.object(MODULE, "_file_identity", side_effect=[receipt["candidate_vhost_identity"], receipt["gate_snippet_open_identity"]]),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_archive_prior_open_gate", return_value=hashlib.sha256(receipt_raw).hexdigest()),
                mock.patch.object(MODULE.runpy, "run_path", return_value=historical_namespace),
            ):
                MODULE._verify_prior_open_for_new_install(
                    app, state, receipt, receipt_raw, current=current, previous=previous,
                    transaction_state_sha256="f" * 64,
                )
            self.assertEqual(historical_calls, [{
                "_locks_held": True, "_prior_open_transaction_sha256": "f" * 64,
            }])

    def test_new_install_supersedes_baseline_restored_e_with_independent_ci_identity(self) -> None:
        with tempfile.TemporaryDirectory(dir="/root") as raw_root:
            app = Path(raw_root) / "app"
            shared = app / "shared"
            current = app / "releases" / "e-release"
            app.mkdir()
            shared.mkdir()
            old_ci_digest = "a" * 64
            prior_compat_digest = "b" * 64
            proof_fields = {
                "schema_version": 1, "kind": "platform-baseline-current-host-gate", "status": "passed",
                "operation_id": "1" * 32, "gate_receipt_sha256": "2" * 64,
                "transaction_sha256": "3" * 64, "baseline_release": str(current),
                "baseline_source_sha": "e" * 40, "baseline_artifact_sha256": "4" * 64,
                "baseline_ci_receipt_sha256": old_ci_digest,
                "baseline_compatibility_receipt_sha256": prior_compat_digest,
                "candidate_ci_receipt_sha256": "5" * 64, "candidate_unit_config_sha256": "6" * 64,
                "baseline_static_sha256": "7" * 64, "maintenance_config_sha256": "8" * 64,
                "public_listener_inventory_sha256": "9" * 64,
                "service_main_pids": {"deadlock-api.service": 10},
                "checks": {name: True for name in MODULE.REQUIRED_BASELINE_HOST_CHECKS},
                "baseline_timer_active": "active", "baseline_timer_enabled": "enabled",
            }
            proof_raw = MODULE._json_bytes(proof_fields)
            proof_path = shared / ".baseline-current-host-gate.json"
            proof_path.write_bytes(proof_raw)
            proof_path.chmod(0o600)
            receipt = {
                "state": "baseline-restored", "operation": "install", "app_dir": str(app),
                "operation_id": proof_fields["operation_id"], "baseline_target_release": str(current),
                "baseline_target_source_sha": "e" * 40,
                "baseline_target_artifact_sha256": "4" * 64,
                "baseline_target_ci_receipt_sha256": old_ci_digest,
                "baseline_host_proof_sha256": hashlib.sha256(proof_raw).hexdigest(),
                "baseline_compatibility_receipt_sha256": prior_compat_digest,
                "candidate_ci_receipt_sha256": proof_fields["candidate_ci_receipt_sha256"],
                "closed_receipt_sha256": proof_fields["gate_receipt_sha256"],
                "candidate_vhost_identity": {"device": 1, "inode": 2},
                "gate_snippet_open_identity": {"device": 3, "inode": 4},
            }
            receipt_raw = MODULE._json_bytes(receipt)
            new_baseline = {
                "source_sha": receipt["baseline_target_source_sha"],
                "release_slug": current.name,
                "artifact_sha256": receipt["baseline_target_artifact_sha256"],
            }
            new_state = {"baseline_ci_receipt_sha256": "c" * 64}
            fake_candidate = {"source_sha": "p" * 40, "artifact_sha256": "d" * 64}
            real_read = MODULE._read_regular

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_OPEN_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                return real_read(path, expected_owner=expected_owner)

            with (
                mock.patch.object(MODULE, "_saved_install_baseline", return_value=(new_baseline, fake_candidate, {})),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: current if name == "current" else None),
                mock.patch.object(MODULE, "_file_identity", side_effect=[receipt["candidate_vhost_identity"], receipt["gate_snippet_open_identity"]]),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_candidate_acceptance_receipt", return_value={
                    "source_sha": receipt["baseline_target_source_sha"],
                    "artifact_sha256": receipt["baseline_target_artifact_sha256"],
                }) as acceptance,
                mock.patch.object(MODULE, "_read_bound_host_proof", return_value=proof_raw),
                mock.patch.object(MODULE, "_archive_prior_open_gate", return_value=hashlib.sha256(receipt_raw).hexdigest()),
            ):
                digest = MODULE._verify_prior_baseline_restored_for_new_install(
                    app, new_state, receipt, receipt_raw, current=current, previous=None,
                )
            self.assertEqual(digest, hashlib.sha256(receipt_raw).hexdigest())
            self.assertNotEqual(old_ci_digest, new_state["baseline_ci_receipt_sha256"])
            acceptance.assert_called_once()

    @mock.patch.object(MODULE, "_capture_nginx_generation_identity", return_value={
        "control_group": "/system.slice/nginx.service",
        "root_device": 1, "root_inode": 2,
        "slice_device": 1, "slice_inode": 3,
        "group_device": 1, "group_inode": 4,
        "unit_sha256": "6" * 64, "master_pid": 101,
        "processes": [{"pid": 101, "start_time": 6}],
    })
    def test_close_gate_dispatches_authenticated_opened_rollback_supersession(self, _capture_mock) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            app = Path(raw_root) / "app"
            releases = app / "releases"
            shared = app / "shared"
            releases.mkdir(parents=True)
            shared.mkdir()
            e_release = releases / "e-release"
            p_release = releases / "p-release"
            q_release = releases / "q-release"
            e_release.mkdir()
            p_release.mkdir()
            receipt_path = shared / ".release-public-gate.json"
            receipt_path.write_bytes(b"opened rollback receipt\n")
            receipt = {"state": "opened", "operation": "rollback", "operation_id": "a" * 32}
            state = {
                "operation": "install", "phase": "quiesce-pending",
                "candidate_release": str(q_release), "candidate_source_sha": "c" * 40,
                "candidate_artifact_sha256": "1" * 64, "candidate_ci_receipt_sha256": "2" * 64,
                "baseline_ci_receipt_sha256": "3" * 64,
                "baseline_compatibility_receipt_sha256": "4" * 64,
                "current_before": str(e_release), "previous_before": str(p_release),
            }
            receipt_raw = receipt_path.read_bytes()
            stat_value = _stat(mode=stat.S_IFREG | 0o644)
            writes: list[dict[str, object]] = []

            def read_regular(path: Path, *, expected_owner: int | None = None):
                del expected_owner
                if path == receipt_path:
                    return receipt_raw, _stat(mode=stat.S_IFREG | 0o600)
                return b"active nginx configuration\n", stat_value

            with (
                mock.patch.object(MODULE.os, "geteuid", return_value=0),
                mock.patch.object(MODULE, "_checked_absolute_directory", return_value=app),
                mock.patch.object(MODULE, "_checked_directory"),
                mock.patch.object(MODULE, "_transaction_state", return_value=(state, b"transaction")),
                mock.patch.object(MODULE, "_candidate_path", return_value=(q_release, False)),
                mock.patch.object(MODULE, "_load_receipt", return_value=receipt),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: e_release if name == "current" else p_release),
                mock.patch.object(MODULE, "_transaction_candidate_identity", return_value=(str(q_release), "c" * 40, "1" * 64, "2" * 64)),
                mock.patch.object(MODULE, "_candidate_acceptance_receipt", return_value={}),
                mock.patch.object(MODULE, "_verify_prior_open_rollback_for_new_install", return_value="5" * 64) as prior,
                mock.patch.object(MODULE, "_check_enabled_link"),
                mock.patch.object(MODULE, "_nginx_unit_identity", return_value=({"ActiveState": "active"}, "6" * 64, 101)),
                mock.patch.object(MODULE, "_workers", return_value={}),
                mock.patch.object(MODULE, "_atomic_private_json", side_effect=lambda _path, value: writes.append(value.copy())),
                mock.patch.object(MODULE, "_atomic_write_root_file"),
                mock.patch.object(MODULE, "_write_vhost_if_unchanged"),
                mock.patch.object(MODULE, "_run", side_effect=MODULE.GateError("stop after durable close intent")),
            ):
                with self.assertRaisesRegex(MODULE.GateError, "stop after durable close intent"):
                    MODULE.close_gate(
                        app_dir=app, expected_current=str(e_release), expected_previous=str(p_release),
                        candidate_release=q_release, candidate_source_sha="c" * 40,
                        candidate_artifact_sha256="1" * 64,
                        transaction_state_path=shared / ".release-operation.json",
                        receipt_path=receipt_path, drain_timeout_seconds=30,
                    )
            prior.assert_called_once_with(
                app, state, receipt, receipt_raw, current=e_release, previous=p_release,
            )
            self.assertEqual(writes[0]["prior_open_receipt_sha256"], "5" * 64)

    def test_close_gate_adopts_exact_closed_rollback_receipt_before_transaction_bind(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform"
            shared = app / "shared"
            releases = app / "releases"
            shared.mkdir(parents=True)
            releases.mkdir()
            p_release, e_release = releases / "p-release", releases / "e-release"
            p_release.mkdir()
            e_release.mkdir()
            receipt_path = shared / ".release-public-gate.json"
            transaction_path = shared / ".release-operation.json"
            state = {
                "operation": "rollback", "phase": "prepared",
                "public_gate_target_release": str(e_release),
                "public_gate_target_source_sha": "a" * 40,
                "public_gate_target_artifact_sha256": "1" * 64,
                "public_gate_target_ci_receipt_sha256": "2" * 64,
                "baseline_ci_receipt_sha256": "3" * 64,
                "baseline_compatibility_receipt_sha256": "4" * 64,
                "current_before": str(p_release), "previous_before": str(e_release),
            }
            state_raw = MODULE._json_bytes(state)
            maintenance = MODULE.render_maintenance_config()
            proof = {
                "unit": "nginx.service", "unit_sha256": "5" * 64,
                "old_master_pid": 100, "stopped_control_group": "/system.slice/nginx.service",
                "generation_absent": True, "listeners_absent": [80, 443, 8443],
                "new_master_pid": 200, "verified_unix_ns": 6,
            }
            receipt = {
                "schema_version": 2, "state": "closed", "operation": "rollback",
                "operation_id": "b" * 32, "app_dir": str(app),
                "current_before": str(p_release), "previous_before": str(e_release),
                "candidate_release": str(e_release), "candidate_source_sha": "a" * 40,
                "candidate_artifact_sha256": "1" * 64, "candidate_ci_receipt_sha256": "2" * 64,
                "baseline_ci_receipt_sha256": "3" * 64,
                "baseline_compatibility_receipt_sha256": "4" * 64,
                "prior_open_receipt_sha256": "7" * 64,
                "quiesce_state_sha256": hashlib.sha256(state_raw).hexdigest(),
                "vhost_path": str(MODULE.VHOST_AVAILABLE),
                "vhost_before": {"sha256": "8" * 64, "device": 1, "inode": 2, "mode": 0o644, "owner": 0},
                "gate_snippet_before": None, "maintenance_sha256": hashlib.sha256(maintenance).hexdigest(),
                "nginx_master_pid": 100, "old_workers": [], "drain_timeout_seconds": 30,
                "created_unix_ns": 1, "closed_unix_ns": 2,
                "maintenance_vhost_identity": {"sha256": "9" * 64, "mode": 0o644, "owner": 0},
                "closed_receipt_sha256": "c" * 64,
                "gate_snippet_current_identity": {"sha256": "d" * 64, "mode": 0o644, "owner": 0},
                "nginx_generation_stop_proof": proof,
            }
            gate_snippet = Path(temporary) / "public-gate.conf"
            gate_snippet.write_bytes(MODULE.PUBLIC_GATE_CLOSED_BYTES)
            gate_snippet.chmod(0o644)
            vhost = Path(temporary) / "vhost.conf"
            vhost.write_bytes(maintenance)
            vhost.chmod(0o644)
            receipt["vhost_path"] = str(vhost)
            original_raw = MODULE._json_bytes(receipt)
            receipt_path.write_bytes(original_raw)
            receipt_path.chmod(0o600)
            properties = {"ActiveState": "active", "SubState": "running", "MainPID": "200",
                          "ControlGroup": "/system.slice/nginx.service"}
            identity_by_path = {
                vhost: receipt["maintenance_vhost_identity"],
                gate_snippet: receipt["gate_snippet_current_identity"],
            }

            real_read = MODULE._read_regular

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_CLOSED_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                if path == MODULE.VHOST_AVAILABLE:
                    return maintenance, _stat(mode=stat.S_IFREG | 0o644)
                return real_read(path, expected_owner=expected_owner)
            state["baseline_ci_receipt_sha256"] = "e" * 64
            with (
                mock.patch.object(MODULE.os, "geteuid", return_value=0),
                mock.patch.object(MODULE, "PUBLIC_GATE_SNIPPET", gate_snippet),
                mock.patch.object(MODULE, "VHOST_AVAILABLE", vhost),
                mock.patch.object(MODULE, "_transaction_state", return_value=(state, state_raw)),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: p_release if name == "current" else e_release),
                mock.patch.object(MODULE, "_transaction_candidate_identity", return_value=(str(e_release), "a" * 40, "1" * 64, "2" * 64)),
                mock.patch.object(MODULE, "_candidate_acceptance_receipt", return_value={}),
                mock.patch.object(MODULE, "_verify_staged_candidate"),
                mock.patch.object(MODULE, "_check_enabled_link"),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_file_identity", side_effect=lambda path: identity_by_path[path]),
                mock.patch.object(MODULE, "_nginx_unit_identity", return_value=(properties, "5" * 64, 200)),
                mock.patch.object(MODULE, "_check_config_dump"),
                mock.patch.object(MODULE, "_local_probes"),
                mock.patch.object(MODULE, "_atomic_private_json") as persist,
                mock.patch.object(MODULE, "_replace_nginx_generation_with_closed_config") as replace,
            ):
                with self.assertRaisesRegex(MODULE.GateError, "Interrupted public-gate intent"):
                    MODULE.close_gate(
                        app_dir=app, expected_current=str(p_release), expected_previous=str(e_release),
                        candidate_release=e_release, candidate_source_sha="a" * 40,
                        candidate_artifact_sha256="1" * 64, transaction_state_path=transaction_path,
                        receipt_path=receipt_path, drain_timeout_seconds=30,
                    )
                self.assertEqual(receipt_path.read_bytes(), original_raw)
                state["baseline_ci_receipt_sha256"] = "3" * 64
                result = MODULE.close_gate(
                    app_dir=app, expected_current=str(p_release), expected_previous=str(e_release),
                    candidate_release=e_release, candidate_source_sha="a" * 40,
                    candidate_artifact_sha256="1" * 64, transaction_state_path=transaction_path,
                    receipt_path=receipt_path, drain_timeout_seconds=30,
                )
            self.assertEqual(result["operation_id"], receipt["operation_id"])
            self.assertEqual(result["receipt_sha256"], hashlib.sha256(original_raw).hexdigest())
            self.assertEqual(receipt_path.read_bytes(), original_raw)
            persist.assert_not_called()
            replace.assert_not_called()

    def test_opened_rollback_supersession_keeps_old_and_new_acceptance_lineages_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            app = Path(raw_root) / "app"
            shared = app / "shared"
            releases = app / "releases"
            shared.mkdir(parents=True)
            releases.mkdir()
            e_release, p_release = releases / "e-release", releases / "p-release"
            e_release.mkdir()
            p_release.mkdir()
            compatibility_dir = shared / "baseline-compatibility" / e_release.name
            archive_dir = shared / "public-gate-receipts"
            compatibility_dir.mkdir(parents=True)
            archive_dir.mkdir()
            e_tuple = {"source_sha": "a" * 40, "release_slug": e_release.name,
                       "artifact_sha256": "1" * 64, "release_json_sha256": "2" * 64,
                       "outer_artifact_id": "10", "outer_artifact_digest": "sha256:" + "3" * 64,
                       "run_id": "11", "run_attempt": "1"}
            p_tuple = {"source_sha": "b" * 40, "release_slug": p_release.name,
                       "artifact_sha256": "4" * 64, "release_json_sha256": "5" * 64,
                       "outer_artifact_id": "20", "outer_artifact_digest": "sha256:" + "6" * 64,
                       "run_id": "21", "run_attempt": "1"}
            old_compat_raw = MODULE._json_bytes({"baseline": e_tuple, "candidate": p_tuple})
            old_compat_digest = hashlib.sha256(old_compat_raw).hexdigest()
            compatibility_path = compatibility_dir / f"{old_compat_digest}.json"
            compatibility_path.write_bytes(old_compat_raw)
            compatibility_path.chmod(0o600)
            prior_p = {
                "schema_version": 2, "state": "opened", "operation": "install",
                "operation_id": "1" * 32, "app_dir": str(app),
                "candidate_release": str(p_release), "current_before": str(e_release),
                "candidate_source_sha": p_tuple["source_sha"],
                "candidate_artifact_sha256": p_tuple["artifact_sha256"],
                "candidate_ci_receipt_sha256": "7" * 64,
                "baseline_ci_receipt_sha256": "8" * 64,
                "baseline_compatibility_receipt_sha256": old_compat_digest,
            }
            prior_p_closed = dict(prior_p)
            prior_p_closed["state"] = "closed"
            prior_p["closed_receipt_sha256"] = hashlib.sha256(MODULE._json_bytes(prior_p_closed)).hexdigest()
            prior_p_raw = MODULE._json_bytes(prior_p)
            prior_p_digest = hashlib.sha256(prior_p_raw).hexdigest()
            (archive_dir / f"{prior_p_digest}.json").write_bytes(prior_p_raw)
            (archive_dir / f"{prior_p_digest}.json").chmod(0o600)

            receipt = {
                "schema_version": 2, "state": "opened", "operation": "rollback",
                "operation_id": "9" * 32, "app_dir": str(app),
                "candidate_release": str(e_release), "current_before": str(p_release),
                "previous_before": str(e_release), "candidate_source_sha": e_tuple["source_sha"],
                "candidate_artifact_sha256": e_tuple["artifact_sha256"],
                "candidate_ci_receipt_sha256": "a" * 64,
                "baseline_ci_receipt_sha256": "8" * 64,
                "baseline_compatibility_receipt_sha256": old_compat_digest,
                "prior_open_receipt_sha256": prior_p_digest,
                "closed_receipt_sha256": "0" * 64,
                "candidate_vhost_identity": {"inode": 10},
                "gate_snippet_open_identity": {"inode": 11},
            }
            receipt_closed = dict(receipt)
            receipt_closed["state"] = "closed"
            for field in ("opened_unix_ns", "candidate_vhost_identity", "gate_snippet_open_identity"):
                receipt_closed.pop(field, None)
            receipt["closed_receipt_sha256"] = hashlib.sha256(MODULE._json_bytes(receipt_closed)).hexdigest()
            proof = {
                "schema_version": 1,
                "kind": "platform-candidate-host-gate", "status": "passed",
                "operation_id": receipt["operation_id"], "gate_receipt_sha256": receipt["closed_receipt_sha256"],
                "candidate_release": str(e_release), "candidate_source_sha": e_tuple["source_sha"],
                "candidate_artifact_sha256": e_tuple["artifact_sha256"],
                "candidate_ci_receipt_sha256": receipt["candidate_ci_receipt_sha256"],
                "baseline_ci_receipt_sha256": "8" * 64,
                "baseline_compatibility_receipt_sha256": old_compat_digest,
                "current_before": str(p_release), "previous_before": str(e_release),
                "checks": {name: True for name in MODULE.LEGACY_REQUIRED_HOST_CHECKS},
                "public_gate_stage_receipt_sha256": "0" * 64,
                "candidate_vhost_sha256": "1" * 64,
                "candidate_source_vhost_sha256": "2" * 64,
                "candidate_renderer_sha256": "3" * 64,
                "candidate_nginx_dependencies_sha256": "4" * 64,
                "candidate_static_sha256": "c" * 64, "candidate_unit_config_sha256": "d" * 64,
                "public_listener_inventory_sha256": "5" * 64,
            }
            proof_path = shared / MODULE.HOST_PROOF_NAME
            proof_raw = MODULE._json_bytes(proof)
            receipt["candidate_host_proof_sha256"] = hashlib.sha256(proof_raw).hexdigest()
            receipt_raw = MODULE._json_bytes(receipt)
            proof_path.write_bytes(proof_raw)
            proof_path.chmod(0o600)
            new_baseline = {"source_sha": e_tuple["source_sha"], "release_slug": e_release.name,
                            "artifact_sha256": e_tuple["artifact_sha256"]}
            new_state = {"baseline_ci_receipt_sha256": "e" * 64,
                         "baseline_compatibility_receipt_sha256": "f" * 64}
            acceptances = {
                e_release.name: {"source_sha": e_tuple["source_sha"], "artifact_sha256": e_tuple["artifact_sha256"]},
                p_release.name: {"source_sha": p_tuple["source_sha"], "artifact_sha256": p_tuple["artifact_sha256"]},
            }
            acceptance_calls: list[dict[str, object]] = []
            compatibility_calls: list[dict[str, object]] = []
            identities = iter((receipt["candidate_vhost_identity"], receipt["gate_snippet_open_identity"]))
            real_read = MODULE._read_regular

            def read_regular(path: Path, *, expected_owner: int | None = None):
                if path == MODULE.PUBLIC_GATE_SNIPPET:
                    return MODULE.PUBLIC_GATE_OPEN_BYTES, _stat(mode=stat.S_IFREG | 0o644)
                return real_read(path, expected_owner=expected_owner)

            def acceptance(
                _app: Path, identity: dict[str, object], target: Path, *,
                allow_database_binding: bool = False,
            ):
                acceptance_calls.append((identity, target.name, allow_database_binding))
                return acceptances[target.name]

            namespace = {"verify_and_store_baseline_compatibility": lambda **values: compatibility_calls.append(values)}
            with (
                mock.patch.object(MODULE, "_saved_install_baseline", return_value=(new_baseline, {}, {})),
                mock.patch.object(MODULE, "_pointer_target", side_effect=lambda _app, name: e_release if name == "current" else p_release),
                mock.patch.object(MODULE, "_file_identity", side_effect=lambda _path: next(identities)),
                mock.patch.object(MODULE, "_read_regular", side_effect=read_regular),
                mock.patch.object(MODULE, "_candidate_acceptance_receipt", side_effect=acceptance),
                mock.patch.object(MODULE.runpy, "run_path", return_value=namespace),
                mock.patch.object(MODULE, "_candidate_config_inputs", return_value=(b"vhost", b"deps", b"rendered", "a" * 40, "b" * 64)),
                mock.patch.object(MODULE, "_verify_candidate_configs_installed"),
                mock.patch.object(MODULE, "_static_tree_digest", return_value="c" * 64),
                mock.patch.object(MODULE, "_candidate_unit_config_sha", return_value="d" * 64),
                mock.patch.object(MODULE, "_read_bound_host_proof", return_value=proof_raw),
                mock.patch.object(MODULE, "_archive_prior_open_gate", return_value=hashlib.sha256(receipt_raw).hexdigest()),
            ):
                digest = MODULE._verify_prior_open_rollback_for_new_install(
                    app, new_state, receipt, receipt_raw, current=e_release, previous=p_release,
                )
            self.assertEqual(digest, hashlib.sha256(receipt_raw).hexdigest())
            self.assertEqual(len(acceptance_calls), 3)
            self.assertEqual(
                [(name, allow_database_binding) for _identity, name, allow_database_binding in acceptance_calls],
                [(e_release.name, True), (p_release.name, False), (e_release.name, True)],
            )
            self.assertNotEqual(receipt["candidate_ci_receipt_sha256"], new_state["baseline_ci_receipt_sha256"])
            self.assertNotEqual(old_compat_digest, new_state["baseline_compatibility_receipt_sha256"])
            self.assertEqual(compatibility_calls[0]["baseline"]["release_slug"], e_release.name)
            self.assertEqual(compatibility_calls[0]["candidate"]["release_slug"], p_release.name)

    def test_cli_requires_exact_private_gate_and_transaction_inputs(self) -> None:
        incident_precheck = {
            "status": "committed_host_predecessor", "opened_receipt_sha256": "1" * 64,
            "stage_receipt_sha256": "2" * 64, "host_proof_sha256": "3" * 64,
            "candidate_receipt_sha256": "4" * 64, "operation_id": "5" * 32,
            "source_sha": "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c",
            "release_slug": "gha-49409072065-1-1b3b150bd0b6",
        }
        args = MODULE.parse_args(
            [
                "open",
                "--app-dir",
                "/opt/oldsparky/platform",
                "--expected-current",
                "/opt/oldsparky/platform/releases/old",
                "--expected-previous",
                "none",
                "--candidate-release",
                "/opt/oldsparky/platform/releases/new",
                "--transaction-state",
                "/opt/oldsparky/platform/shared/.release-operation.json",
                "--receipt",
                "/opt/oldsparky/platform/shared/.release-public-gate.json",
                "--candidate-pass-receipt",
                "/opt/oldsparky/platform/shared/.candidate-host-gate.json",
            ]
        )
        self.assertEqual(args.command, "open")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MODULE.parse_args(["open", "--app-dir", "/tmp/app"])

        stage_args = MODULE.parse_args(
            [
                "stage-candidate-public",
                "--app-dir", "/opt/oldsparky/platform",
                "--expected-current", "/opt/oldsparky/platform/releases/old",
                "--expected-previous", "none",
                "--candidate-release", "/opt/oldsparky/platform/releases/new",
                "--transaction-state", "/opt/oldsparky/platform/shared/.release-operation.json",
                "--receipt", "/opt/oldsparky/platform/shared/.release-public-gate.json",
                "--drain-timeout-seconds", "120",
            ]
        )
        self.assertEqual(stage_args.command, "stage-candidate-public")
        repair_args = MODULE.parse_args(["repair-incident-open-gate"])
        self.assertEqual(repair_args.command, "repair-incident-open-gate")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            MODULE.parse_args(["repair-incident-open-gate", "--app-dir", "/tmp/app"])

        before = MODULE.PUBLIC_GATE_CLOSED_BYTES
        after = MODULE.PUBLIC_GATE_OPEN_BYTES
        before_stat = os.stat_result((stat.S_IFREG | 0o644, 1, 1, 1, 0, 0, len(before), 0, 0, 0))
        after_stat = os.stat_result((stat.S_IFREG | 0o644, 2, 1, 1, 0, 0, len(after), 0, 0, 0))
        candidate = MODULE.INCIDENT_APP_DIR / "releases" / incident_precheck["release_slug"]
        stage = {
            "candidate_release": str(candidate),
            "candidate_source_sha": incident_precheck["source_sha"],
            "candidate_vhost_sha256": "1" * 64,
            "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64,
            "candidate_nginx_dependencies_sha256": "f" * 64,
            "candidate_static_sha256": "4" * 64,
            "public_listener_inventory_sha256": "5" * 64,
            "candidate_unit_config_sha256": "6" * 64,
            "candidate_unit_config_policy": "stable-config-v1",
        }
        nginx_stage_digests = {
            "candidate_vhost_sha256": "1" * 64,
            "candidate_source_vhost_sha256": "2" * 64,
            "candidate_renderer_sha256": "3" * 64,
            "candidate_nginx_dependencies_sha256": "f" * 64,
            "candidate_static_sha256": "4" * 64,
            "public_listener_inventory_sha256": "5" * 64,
        }
        with (
            mock.patch.object(MODULE, "_load_stage_receipt", return_value=stage),
            mock.patch.object(MODULE, "_stage_receipt_digest", return_value=incident_precheck["stage_receipt_sha256"]),
            mock.patch.object(MODULE, "_check_config_dump", return_value=("a" * 64, [{"listener": 443}] )) as check_dump,
            mock.patch.object(MODULE, "_candidate_config_inputs", return_value=("b" * 64, "f" * 64, b"rendered", "c" * 64, "d" * 64)),
            mock.patch.object(MODULE, "_verify_candidate_configs_installed") as verify_installed,
            mock.patch.object(MODULE, "_candidate_nginx_stage_digests", return_value=nginx_stage_digests) as nginx_projection,
            mock.patch.object(MODULE, "_candidate_stage_digests", side_effect=AssertionError("repair must not recompute unit config")),
        ):
            projection = MODULE._validate_incident_repair_effective_config(
                incident_precheck, candidate, maintenance=True,
            )
        self.assertEqual(projection["effective_config_sha256"], "a" * 64)
        check_dump.assert_called_once_with(maintenance=True, candidate=True)
        verify_installed.assert_called_once_with(candidate, b"rendered")
        nginx_projection.assert_called_once_with(
            candidate, effective_dump_sha256="a" * 64, inventory=[{"listener": 443}],
        )
        with (
            mock.patch.object(MODULE, "_load_stage_receipt", return_value=stage),
            mock.patch.object(MODULE, "_stage_receipt_digest", return_value=incident_precheck["stage_receipt_sha256"]),
            mock.patch.object(MODULE, "_check_config_dump", return_value=("a" * 64, [])),
            mock.patch.object(MODULE, "_candidate_config_inputs", return_value=("b" * 64, "f" * 64, b"rendered", "c" * 64, "d" * 64)),
            mock.patch.object(MODULE, "_verify_candidate_configs_installed"),
            mock.patch.object(MODULE, "_candidate_nginx_stage_digests", return_value={"candidate_nginx_dependencies_sha256": "e" * 64}),
            self.assertRaisesRegex(MODULE.GateError, "differs from P stage"),
        ):
            MODULE._validate_incident_repair_effective_config(
                incident_precheck, candidate, maintenance=True,
            )
        with (
            mock.patch.object(MODULE, "_candidate_nginx_stage_digests", return_value=nginx_stage_digests),
            mock.patch.object(MODULE, "_candidate_unit_config_sha", return_value="7" * 64) as unit_config_digest,
        ):
            full_stage_digests = MODULE._candidate_stage_digests(
                candidate, effective_dump_sha256="a" * 64, inventory=[{"listener": 443}],
            )
        self.assertEqual(full_stage_digests["candidate_unit_config_sha256"], "7" * 64)
        self.assertEqual(full_stage_digests["candidate_unit_config_policy"], MODULE.UNIT_CONFIG_POLICY)
        unit_config_digest.assert_called_once_with(
            candidate.parent.parent,
            stable_policy=MODULE.UNIT_CONFIG_POLICY,
            expected_release=candidate,
        )
        with mock.patch.object(MODULE.os, "geteuid", return_value=0), \
             mock.patch.object(MODULE.runpy, "run_path", return_value={
                 "_active_release_read_locks": lambda **_: contextlib.nullcontext(),
                 "verify_historical_opened_gate_incident": lambda **_: incident_precheck,
             }), \
             mock.patch.object(MODULE, "_validate_incident_repair_runtime"), \
             mock.patch.object(MODULE, "_validate_incident_repair_effective_config", return_value=projection) as validate_projection, \
             mock.patch.object(MODULE, "_read_regular", side_effect=[(before, before_stat), (after, after_stat)]), \
             mock.patch.object(MODULE, "_atomic_write_root_file", return_value={"sha256": MODULE._sha256(after)}), \
             mock.patch.object(MODULE, "_run", side_effect=[""]) as run:
            result = MODULE.repair_incident_open_gate()
        self.assertEqual(result["status"], "repaired")
        self.assertFalse(result["nginx_reload"])
        self.assertEqual([call.args[0] for call in run.call_args_list], [[MODULE.NGINX_BIN, "-t"]])
        self.assertEqual(
            [call.kwargs["maintenance"] for call in validate_projection.call_args_list],
            [True, False],
        )
        with mock.patch.object(MODULE.os, "geteuid", return_value=0), \
             mock.patch.object(MODULE.runpy, "run_path", return_value={
                 "_active_release_read_locks": lambda **_: contextlib.nullcontext(),
                 "verify_historical_opened_gate_incident": lambda **_: {"status": "invalid"},
             }), \
             mock.patch.object(MODULE, "_atomic_write_root_file") as write:
            with self.assertRaises(MODULE.GateError):
                MODULE.repair_incident_open_gate()
        write.assert_not_called()
        opened_stat = os.stat_result((stat.S_IFREG | 0o644, 3, 1, 1, 0, 0, len(after), 0, 0, 0))
        with mock.patch.object(MODULE.os, "geteuid", return_value=0), \
             mock.patch.object(MODULE.runpy, "run_path", return_value={
                 "_active_release_read_locks": lambda **_: contextlib.nullcontext(),
                 "verify_historical_opened_gate_incident": lambda **_: incident_precheck,
             }), \
             mock.patch.object(MODULE, "_validate_incident_repair_runtime"), \
             mock.patch.object(MODULE, "_validate_incident_repair_effective_config", return_value=projection) as validate_projection, \
             mock.patch.object(MODULE, "_read_regular", return_value=(after, opened_stat)), \
             mock.patch.object(MODULE, "_atomic_write_root_file") as write, \
             mock.patch.object(MODULE, "_run") as run:
            already_open = MODULE.repair_incident_open_gate()
        self.assertEqual(already_open["status"], "already_open")
        write.assert_not_called()
        run.assert_not_called()
        validate_projection.assert_called_once_with(
            incident_precheck, candidate, maintenance=False,
        )

    def test_real_nginx_closed_gate_overrides_candidate_locations_and_stays_nocache(self) -> None:
        if shutil.which("nginx") is None:
            self.fail("LOCAL GATE BLOCKED: nginx is required for the isolated public-gate integration test")
        with tempfile.TemporaryDirectory(prefix="platform-public-gate-") as temporary:
            prefix = Path(temporary)
            (prefix / "logs").mkdir()
            (prefix / "conf").mkdir()
            (prefix / "snippets").mkdir()
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                port = reserve.getsockname()[1]
            (prefix / "snippets" / "gate.conf").write_bytes(MODULE.PUBLIC_GATE_CLOSED_BYTES)
            (prefix / "conf" / "nginx.conf").write_text(
                f"""pid {prefix}/logs/nginx.pid;
error_log {prefix}/logs/error.log notice;
daemon off;
events {{ worker_connections 64; }}
http {{
    access_log off;
    server {{
        listen 127.0.0.1:{port};
        server_name localhost;
        include {prefix}/snippets/gate.conf;
        location /candidate {{ return 200 \\\"candidate-bytes\\\"; }}
    }}
}}
""",
                encoding="utf-8",
            )
            binary = shutil.which("nginx") or "nginx"
            checked = subprocess.run(
                [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf", "-t"],
                capture_output=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr.decode(errors="replace"))
            process = subprocess.Popen(
                [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                def request() -> tuple[int, dict[str, str], bytes] | None:
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/candidate", timeout=0.5) as reply:
                            return reply.status, dict(reply.headers.items()), reply.read(1024)
                    except urllib.error.HTTPError as error:
                        return error.code, dict(error.headers.items()), error.read(1024)
                    except OSError:
                        return None

                response: tuple[int, dict[str, str], bytes] | None = None
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail("isolated nginx exited before serving the gate")
                    response = request()
                    if response is None:
                        time.sleep(0.05)
                        continue
                    break
                self.assertIsNotNone(response, "isolated nginx did not become ready")
                assert response is not None
                status, headers, body = response
                self.assertEqual(status, 503)
                self.assertEqual(headers.get("Retry-After"), "60")
                self.assertIn("no-store", headers.get("Cache-Control", ""))
                self.assertLessEqual(len(body), 1024)
                self.assertNotIn(b"candidate-bytes", body)

                snippet = prefix / "snippets" / "gate.conf"
                snippet.write_bytes(MODULE.PUBLIC_GATE_OPEN_BYTES)
                opened = subprocess.run(
                    [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf", "-t"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(opened.returncode, 0, opened.stderr.decode(errors="replace"))
                reloaded = subprocess.run(
                    [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf", "-s", "reload"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(reloaded.returncode, 0, reloaded.stderr.decode(errors="replace"))
                deadline = time.monotonic() + 5
                opened_response = None
                while time.monotonic() < deadline:
                    opened_response = request()
                    if opened_response is not None and opened_response[0] == 200:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(opened_response)
                assert opened_response is not None
                self.assertEqual(opened_response[0], 200)
                self.assertIn(b"candidate-bytes", opened_response[2])

                snippet.write_bytes(MODULE.PUBLIC_GATE_CLOSED_BYTES)
                closed = subprocess.run(
                    [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf", "-t"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(closed.returncode, 0, closed.stderr.decode(errors="replace"))
                reclosed = subprocess.run(
                    [binary, "-p", str(prefix) + "/", "-c", "conf/nginx.conf", "-s", "reload"],
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(reclosed.returncode, 0, reclosed.stderr.decode(errors="replace"))
                deadline = time.monotonic() + 5
                closed_response = None
                while time.monotonic() < deadline:
                    closed_response = request()
                    if closed_response is not None and closed_response[0] == 503:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(closed_response)
                assert closed_response is not None
                self.assertEqual(closed_response[0], 503)
                self.assertIn("no-store", closed_response[1].get("Cache-Control", ""))
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGQUIT)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
