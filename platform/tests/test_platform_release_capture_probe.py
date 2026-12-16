from __future__ import annotations

import base64
from contextlib import redirect_stdout
import hashlib
import io
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import stat
import signal
import sys
import tempfile
import textwrap
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tools import platform_release_capture_probe as probe
from tools import platform_decrypt_maintenance_evidence as diagnostics_decrypt
from tools import platform_live_qa_runtime_install as runtime_installer
from tools import platform_release_systemd_state as systemd_state
from tools import platform_release_availability_probe as availability_probe
from tools import platform_release_timing as release_timing


class FakeSystemdState:
    SYSTEMCTL = "/usr/bin/systemctl"
    subprocess = subprocess

    def __init__(self, *, fail_query: tuple[str, str] | None = None, operation: str = "install", transaction_operation: str | None = None, phase: str = "rollback-runtime-pending") -> None:
        self.events: list[str] = []
        self.fail_query = fail_query
        self.snapshot_active = "active"
        self.snapshot_enabled = "enabled"
        self.operation = operation
        self.transaction_operation = transaction_operation or operation
        self.phase = phase
        self.__verified_sha256__ = "a" * 64
        self.OWNED_UNITS = ("deadlock-api.service",)

    @staticmethod
    def _strict_object(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate key")
            value[key] = item
        return value

    def _validate_systemctl_path(self, path: str) -> str:
        self.events.append("systemctl_path")
        return path

    def _read_transaction(self, path: Path, app_dir: Path):
        self.events.append("transaction")
        previous = str(app_dir / "releases" / "pending") if self.operation == "rollback" else ""
        return ("a" * 32, self.transaction_operation, str(app_dir / "releases" / "old"), previous, {}, {}, {"deadlock-api.service": "active"})

    def _helper_digests(self, release: Path):
        self.events.append("helper_digests")
        return {
            "tools/platform_release_systemd_state.py": self.__verified_sha256__,
            "tools/platform_install_nginx.py": "c" * 64,
            "tools/platform_live_qa_runtime_install.py": "d" * 64,
        }

    def _release_context(self, app_dir: Path, current: str, previous: str):
        self.events.append("capture_context")
        return True

    def _safe_receipt(self, path: Path):
        raise AssertionError("probe must not read or write receipt bytes")

    def _read_receipt(self, path: Path):
        self.events.append("receipt_read")
        return {
            "operation": "rollback",
            "operation_id": "a" * 32,
            "app_dir": str(path.parents[1]),
            "current_before": str(path.parents[1] / "releases" / "old"),
            "previous_before": str(path.parents[1] / "releases" / "pending"),
            "helper_digests": {
                "current_before": {
                    "tools/platform_release_systemd_state.py": self.__verified_sha256__,
                    "tools/platform_install_nginx.py": "c" * 64,
                    "tools/platform_live_qa_runtime_install.py": "d" * 64,
                },
                "previous_before": {
                    "tools/platform_release_systemd_state.py": self.__verified_sha256__,
                    "tools/platform_install_nginx.py": "c" * 64,
                    "tools/platform_live_qa_runtime_install.py": "d" * 64,
                },
            },
            "units": [
                {"name": unit, "active": "active", "enabled": "enabled"}
                for unit in self.OWNED_UNITS
            ],
        }

    def _read_active(self, unit: str) -> str:
        self.events.append("active:" + unit)
        if self.fail_query == ("active", unit):
            raise RuntimeError("private command output must not escape")
        return self.snapshot_active

    def _read_enabled(self, unit: str) -> str:
        self.events.append("enabled:" + unit)
        if self.fail_query == ("enabled", unit):
            raise RuntimeError("private command output must not escape")
        return self.snapshot_enabled

    def _unit_snapshot(self, active_overrides=None):
        self.events.append("unit_snapshot")
        return [{"name": unit, "active": self._read_active(unit), "enabled": self._read_enabled(unit)} for unit in self.OWNED_UNITS]

    def validate(self, path: Path, **kwargs) -> None:
        self.events.append("validate")

    def verify(self, path: Path, **kwargs) -> None:
        self.events.append("verify")
        for unit in self.OWNED_UNITS:
            if self._read_active(unit) != "active" or self._read_enabled(unit) != "enabled":
                raise RuntimeError("unit state mismatch")

    def capture_transaction(self, *args, **kwargs):  # pragma: no cover - must remain unreachable
        raise AssertionError("write-capable capture invoked")

    def capture(self, *args, **kwargs):  # pragma: no cover - must remain unreachable
        raise AssertionError("write-capable capture invoked")

    def _write_receipt(self, *args, **kwargs):  # pragma: no cover - must remain unreachable
        raise AssertionError("receipt writer invoked")

    def restore(self, *args, **kwargs):  # pragma: no cover - must remain unreachable
        raise AssertionError("systemd restore invoked")


class ReleaseCaptureProbeTests(unittest.TestCase):
    def _paths(self, temporary: Path) -> tuple[Path, Path]:
        shared = temporary / "shared"
        shared.mkdir()
        return shared / ".release-operation.json", shared / ".release-systemd-state.json"

    @staticmethod
    def _root_owned_stat(metadata: os.stat_result) -> os.stat_result:
        values = list(metadata)
        values[4] = 0
        values[5] = 0
        return os.stat_result(
            tuple(values),
            {
                "st_atime_ns": metadata.st_atime_ns,
                "st_mtime_ns": metadata.st_mtime_ns,
                "st_ctime_ns": metadata.st_ctime_ns,
            },
        )

    @staticmethod
    def _genuine_diagnostic_fixture(root: Path) -> dict[str, object]:
        app_dir = root / "platform-app"
        releases = app_dir / "releases"
        shared = app_dir / "shared"
        releases.mkdir(parents=True)
        shared.mkdir()
        current = releases / "gha-current-9ceaf09ab7ba"
        previous = releases / "gha-previous-f1154c7dba4f"
        candidate = releases / "gha-candidate-2067f42029d8"
        helper_source = Path(systemd_state.__file__).read_bytes()
        source_by_release = {
            current: probe.DIAGNOSTIC_TARGET_SOURCE_SHA,
            previous: "f1154c7dba4f57bf52f7d7544e97d924c732be94",
            candidate: "2067f42029d8ad5820909b5833c7ee4b9119725e",
        }
        for release, source_sha in source_by_release.items():
            tools = release / "tools"
            tools.mkdir(parents=True)
            (release / "RELEASE.json").write_text(
                json.dumps({"source_git_commit": source_sha}, sort_keys=True) + "\n",
                encoding="ascii",
            )
            for relative in systemd_state.HELPER_RELATIVE_PATHS:
                helper = release / relative
                helper.parent.mkdir(parents=True, exist_ok=True)
                helper.write_bytes(
                    helper_source
                    if relative == "tools/platform_release_systemd_state.py"
                    else b"#!/bin/sh\nexit 0\n"
                )
                helper.chmod(0o755)
        # These are immutable source fixtures for the historical release SHA;
        # the active branch may change these tools without changing that target.
        historical_tools = (
            Path(__file__).parent
            / "fixtures/release-capture/9ceaf09ab7ba/tools"
        )
        for relative in ("platform_health_monitor.py", "platform_disk_policy.py"):
            (current / "tools" / relative).write_bytes(
                (historical_tools / relative).read_bytes()
            )
        current_link = app_dir / "current"
        previous_link = app_dir / "previous"
        current_link.symlink_to(current)
        previous_link.symlink_to(previous)
        transaction = shared / ".release-operation.json"

        def identity(path: Path) -> dict[str, int]:
            metadata = path.lstat()
            return {"dev": metadata.st_dev, "ino": metadata.st_ino}

        operation_id = "c" * 32
        transaction_record = {
            "operation_id": operation_id,
            "version": 2,
            "operation": "install",
            "phase": "recovery-restored",
            "app_dir": str(app_dir),
            "current_before": str(current),
            "previous_before": str(previous),
            "candidate_release": str(candidate),
            "shared_venv": str(shared / "venv"),
            "peer": str(shared / ".venv-install-candidate"),
            "snapshot": str(candidate / ".rollback"),
            "transition": "exchange",
            "shared_before": None,
            "peer_before": identity(candidate),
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
            "quiesced_services": ["deadlock-api", "deadlock-worker", "deadlock-web"],
            "timer_active_before": True,
            "timer_enabled_before": "enabled",
            "systemd_state_before": None,
            "profile_access_cache_purge_proof": None,
        }
        transaction.write_text(json.dumps(transaction_record, sort_keys=True) + "\n", encoding="ascii")
        transaction.chmod(0o600)
        systemctl = root / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
        systemctl.chmod(0o755)
        return {
            "app_dir": app_dir,
            "current": current,
            "previous": previous,
            "candidate": candidate,
            "current_link": current_link,
            "previous_link": previous_link,
            "shared": shared,
            "transaction": transaction,
            "companion": shared / ".release-systemd-state.json",
            "systemctl": systemctl,
            "operation_id": operation_id,
        }

    @staticmethod
    def _tree_snapshot(root: Path) -> dict[str, tuple[str, int, int, int, int, int]]:
        snapshot: dict[str, tuple[str, int, int, int, int, int]] = {}
        for path in sorted(root.rglob("*")):
            relative = str(path.relative_to(root))
            metadata = path.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                content = "link:" + os.readlink(path)
            elif stat.S_ISREG(metadata.st_mode):
                content = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                content = "directory"
            snapshot[relative] = (
                content,
                stat.S_IMODE(metadata.st_mode),
                metadata.st_mtime_ns,
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_size,
            )
        return snapshot

    @staticmethod
    def _private_detail(emitted: BytesIO) -> tuple[dict[str, object], dict[str, object]]:
        marker_line = emitted.getvalue().decode("ascii").strip()
        marker = json.loads(marker_line.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
        return marker, json.loads(base64.b64decode(marker["output_b64"]))

    def _run_genuine_diagnostic(
        self,
        fixture: dict[str, object],
        *,
        fail_query: tuple[str, str] | None = None,
        failure: BaseException | None = None,
        responses: dict[tuple[str, str], list[tuple[int, str] | BaseException]] | None = None,
        deadline_on_call: tuple[str, str, int] | None = None,
        health_ok: bool = True,
        health_returncode: int | None = None,
        health_stdout: bytes | None = None,
        health_failure: BaseException | None = None,
        health_property_failure: tuple[str, str, int] | None = None,
        health_property_overrides: dict[str, str] | None = None,
        health_jobs_output: bytes | None = None,
        health_journal_output: bytes | None = None,
        health_cgroup_contents: str | None = None,
        health_jobs_unbounded: bool = False,
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object], list[tuple[str, str]]]:
        root = Path(fixture["app_dir"]).parent
        actual_identity = (os.geteuid(), os.getegid())
        actual_uid = actual_identity[0]
        systemctl = Path(fixture["systemctl"])
        calls: list[tuple[str, str]] = []
        diagnostic_phase = [False]
        query_counts: dict[tuple[str, str], int] = {}
        health_commands: list[tuple[str, ...]] = []
        health_invocations: list[tuple[tuple[str, ...], dict[str, object]]] = []
        health_processes: list[subprocess.Popen[bytes]] = []

        def state_for(query: str, unit: str) -> tuple[int, str]:
            expected = {
                "deadlock-api.service": ("active", "enabled"),
                "deadlock-worker.service": ("inactive", "disabled"),
                "deadlock-web.service": ("active", "enabled"),
                "deadlock-cloudflare-ips.timer": ("active", "enabled"),
            }
            active, enabled = expected.get(unit, ("inactive", "enabled"))
            if diagnostic_phase[0] and fail_query == (query, unit):
                if failure is not None:
                    raise failure
                return (3, "failed") if query == "is-active" else (1, "disabled")
            if query == "is-active":
                return (0 if active == "active" else 3, active)
            return (0 if enabled in {"enabled", "static"} else 1, enabled)

        real_run = subprocess.run

        def external_boundary(argv, *args, **kwargs):
            if isinstance(argv, (list, tuple)) and argv and argv[0] == str(systemctl):
                action = str(argv[1])
                if action == "show":
                    unit = str(argv[2])
                    field = next(str(arg).split("=", 1)[1] for arg in argv if str(arg).startswith("--property="))
                    health_commands.append(tuple(str(part) for part in argv))
                    health_invocations.append((tuple(str(part) for part in argv), dict(kwargs)))
                    values = {
                        "Id": unit,
                        "FragmentPath": f"/etc/systemd/system/{unit}",
                        "LoadState": "loaded",
                        "ActiveState": "active" if unit.endswith(".timer") else "active",
                        "SubState": "waiting" if unit.endswith(".timer") else "running",
                        "Result": "success",
                        "ExecMainCode": "0",
                        "ExecMainStatus": "0",
                        "MainPID": "1234",
                        "ControlPID": "0",
                        "ControlGroup": "/system.slice/deadlock-health-monitor.service",
                        "UnitFileState": "enabled",
                        "ExecMainStartTimestamp": "Fri 2026-10-17 12:00:00 EEST",
                        "ExecMainExitTimestamp": "",
                        "LastTriggerUSec": "Fri 2026-10-17 12:00:00 EEST",
                        "NextElapseUSecRealtime": "Fri 2026-10-17 13:00:00 EEST",
                    }
                    values.update(health_property_overrides or {})
                    status = health_property_failure[2] if health_property_failure and health_property_failure[:2] == (unit, field) else 0
                    return SimpleNamespace(returncode=status, stdout=values[field] + "\n")
                unit = str(argv[2])
                calls.append((action, unit))
                call_number = query_counts.get((action, unit), 0) if diagnostic_phase[0] else -1
                if diagnostic_phase[0]:
                    query_counts[(action, unit)] = call_number + 1
                if (
                    diagnostic_phase[0]
                    and deadline_on_call == (action, unit, call_number)
                ) or (
                    diagnostic_phase[0]
                    and fail_query == (action, unit)
                    and isinstance(failure, probe.ProbeDeadlineExceeded)
                ):
                    signal.raise_signal(signal.SIGALRM)
                sequence = (responses or {}).get((action, unit), [])
                if diagnostic_phase[0] and call_number < len(sequence):
                    response = sequence[call_number]
                    if isinstance(response, BaseException):
                        raise response
                    returncode, output = response
                else:
                    returncode, output = state_for(action, unit)
                return SimpleNamespace(returncode=returncode, stdout=output + "\n")
            if isinstance(argv, (list, tuple)) and len(argv) >= 3 and str(argv[1]) == "-B" and str(argv[2]).endswith("/platform_health_monitor.py"):
                health_commands.append(tuple(str(part) for part in argv))
                health_invocations.append((tuple(str(part) for part in argv), dict(kwargs)))
                if health_failure is not None:
                    raise health_failure
                report = {
                    "event": "platform_health_monitor",
                    "timestamp": "2026-10-17T12:00:00+03:00",
                    "ok": health_ok,
                    "failed": [] if health_ok else ["disk"],
                    "checks": [
                        {"name": name, "ok": health_ok or name != "disk", "detail": {"free_gib": 6}}
                        for name in probe.HEALTH_CHECK_NAMES
                    ],
                }
                stdout = health_stdout if health_stdout is not None else json.dumps(report).encode("utf-8")
                return subprocess.CompletedProcess(argv, 0 if health_returncode is None and health_ok else (1 if health_returncode is None else health_returncode), stdout=stdout, stderr=b"")
            return real_run(argv, *args, **kwargs)

        real_popen = subprocess.Popen

        def bounded_health_child(argv, *args, **kwargs):
            command = tuple(str(part) for part in argv)
            if command[:2] == (str(systemctl), "list-jobs"):
                health_commands.append(command)
                health_invocations.append((command, dict(kwargs)))
                if health_jobs_unbounded:
                    child_code = "import sys; block=b'X'*8192\nwhile True:\n sys.stdout.buffer.write(block); sys.stdout.buffer.flush()"
                else:
                    body = health_jobs_output if health_jobs_output is not None else b"No jobs running.\n"
                    child_code = "import sys; sys.stdout.buffer.write(bytes.fromhex('" + body.hex() + "'))"
            elif command and command[0] == "/usr/bin/journalctl":
                health_commands.append(command)
                health_invocations.append((command, dict(kwargs)))
                if health_journal_output is None:
                    rows = [
                        {"__REALTIME_TIMESTAMP": str(1792231200000000 + index), "PRIORITY": "6", "MESSAGE": f"health check {index}"}
                        for index in range(10)
                    ]
                    rows[-1]["MESSAGE"] = "Bearer super-secret-token"
                    body = b"".join(json.dumps(row).encode("utf-8") + b"\n" for row in rows)
                else:
                    body = health_journal_output
                child_code = "import sys; sys.stdout.buffer.write(bytes.fromhex('" + body.hex() + "'))"
            elif len(command) >= 3 and command[1] == "-B" and command[2].endswith("/platform_health_monitor.py"):
                health_commands.append(command)
                health_invocations.append((command, dict(kwargs)))
                if health_failure is not None:
                    raise health_failure
                report = {
                    "event": "platform_health_monitor",
                    "timestamp": "2026-10-17T12:00:00+03:00",
                    "ok": health_ok,
                    "failed": [] if health_ok else ["disk"],
                    "checks": [
                        {"name": name, "ok": health_ok or name != "disk", "detail": {"free_gib": 6}}
                        for name in probe.HEALTH_CHECK_NAMES
                    ],
                }
                body = health_stdout if health_stdout is not None else json.dumps(report).encode("utf-8")
                returncode = 0 if health_returncode is None and health_ok else (1 if health_returncode is None else health_returncode)
                child_code = "import sys; sys.stdout.buffer.write(bytes.fromhex('" + body.hex() + "')); sys.exit(" + str(returncode) + ")"
            else:
                return real_popen(argv, *args, **kwargs)
            process = real_popen([sys.executable, "-c", child_code], *args, **kwargs)
            health_processes.append(process)
            return process

        real_lstat = Path.lstat
        real_fstat = os.fstat

        def fixture_path(path: Path) -> bool:
            try:
                return path.resolve(strict=False).is_relative_to(root.resolve())
            except OSError:
                return False

        def trusted_lstat(path: Path, *args, **kwargs):
            metadata = real_lstat(path, *args, **kwargs)
            return self._root_owned_stat(metadata) if fixture_path(path) else metadata

        def trusted_fstat(fd: int):
            metadata = real_fstat(fd)
            try:
                opened_path = Path(f"/proc/self/fd/{fd}").resolve(strict=True)
            except OSError:
                return metadata
            return self._root_owned_stat(metadata) if opened_path.is_relative_to(root.resolve()) else metadata

        cgroup_root = root / "cgroup"
        cgroup_dir = cgroup_root / "system.slice" / "deadlock-health-monitor.service"
        cgroup_dir.mkdir(parents=True)
        cgroup_file = cgroup_dir / "cgroup.procs"
        cgroup_file.write_text(health_cgroup_contents if health_cgroup_contents is not None else "1234\n5678\n", encoding="ascii")
        real_resolve = Path.resolve
        real_open = os.open

        def fixture_resolve(path: Path, *args, **kwargs):
            if path == Path("/sys/fs/cgroup"):
                return cgroup_root
            if path == Path("/sys/fs/cgroup/system.slice/deadlock-health-monitor.service"):
                return cgroup_dir
            return real_resolve(path, *args, **kwargs)

        def fixture_open(path, flags, *args, **kwargs):
            if Path(path) == Path("/sys/fs/cgroup/system.slice/deadlock-health-monitor.service/cgroup.procs"):
                return real_open(cgroup_file, flags, *args, **kwargs)
            return real_open(path, flags, *args, **kwargs)

        emitted = BytesIO()
        real_loader = probe._load_pinned_module

        def load_target_helper(expected_sha256: str):
            module = real_loader(expected_sha256)
            module.SYSTEMCTL = str(systemctl)
            module.SYSTEMCTL_PATH = str(systemctl)
            return module

        with (
            patch.object(Path, "lstat", new=trusted_lstat),
            patch.object(Path, "resolve", new=fixture_resolve),
            patch.object(os, "fstat", new=trusted_fstat),
            patch.object(os, "open", new=fixture_open),
            patch.object(subprocess, "run", side_effect=external_boundary),
            patch.object(subprocess, "Popen", side_effect=bounded_health_child),
            patch.object(systemd_state, "SYSTEMCTL", str(systemctl)),
            patch.object(systemd_state, "SYSTEMCTL_PATH", str(systemctl)),
            patch.object(probe, "APP_DIR", Path(fixture["app_dir"])),
            patch.object(probe, "SHARED_DIR", Path(fixture["shared"])),
            patch.object(probe, "TRANSACTION", Path(fixture["transaction"])),
            patch.object(probe, "SYSTEMD_RECEIPT", Path(fixture["companion"])),
            patch.object(probe, "CURRENT_LINK", Path(fixture["current_link"])),
            patch.object(probe, "SYSTEMD_MODULE", Path(fixture["current_link"]) / "tools/platform_release_systemd_state.py"),
            patch.object(probe, "_load_pinned_module", side_effect=load_target_helper),
            patch.object(probe, "_private_capture_requested", return_value=True),
            patch.object(probe, "_private_report_owner_uid", return_value=actual_uid),
            patch.object(probe, "_trusted_state_owner", return_value=(0, 0)),
            patch.object(probe.sys, "stderr", SimpleNamespace(buffer=emitted)),
        ):
            # Receipt creation is fixture setup; the diagnostic itself runs
            # with the real process identity and only trusted path metadata.
            with patch.object(os, "geteuid", return_value=0):
                systemd_state.capture_transaction(
                    Path(fixture["companion"]),
                    transaction=Path(fixture["transaction"]),
                    app_dir=Path(fixture["app_dir"]),
                    require_helper_manifest=True,
                    helper_release=Path(fixture["current"]),
                )
            if fixture.get("corrupt_receipt_binding"):
                receipt_path = Path(fixture["companion"])
                receipt_record = json.loads(receipt_path.read_text(encoding="ascii"))
                receipt_record["operation_id"] = "d" * 32
                receipt_path.write_text(json.dumps(receipt_record, sort_keys=True) + "\n", encoding="ascii")
                receipt_path.chmod(0o600)
            calls.clear()
            before = self._tree_snapshot(root)
            diagnostic_phase[0] = True
            # This fixture bypasses only the production root-identity gate;
            # the process remains unprivileged and all path checks still run
            # through the trusted metadata adapter above.
            with patch.object(probe.os, "geteuid", return_value=0):
                result = probe.probe(
                    hashlib.sha256(Path(systemd_state.__file__).read_bytes()).hexdigest(),
                    diagnostic_systemd_state=True,
                )
            after = self._tree_snapshot(root)
            marker, detail = self._private_detail(emitted)
        if fixture.get("corrupt_receipt_binding"):
            self.assertEqual(health_commands, [])
        else:
            self.assertTrue(health_commands)
        fixture["health_commands"] = health_commands
        fixture["health_invocations"] = health_invocations
        fixture["health_processes"] = health_processes
        fixture["private_marker_bytes"] = emitted.getvalue()
        self.assertEqual(before, after, "diagnostic capture changed fixture state")
        self.assertTrue(all(action in {"is-active", "is-enabled"} for action, _ in calls))
        return result, marker, detail, calls

    def _run(
        self,
        fake: FakeSystemdState,
        transaction: Path,
        companion: Path,
        *,
        diagnostic_systemd_state: bool = False,
        release_source: str = "a" * 40,
    ):
        app_dir = transaction.parents[1]
        releases = app_dir / "releases"
        releases.mkdir()
        old_release = releases / "old"
        old_release.mkdir()
        (old_release / "RELEASE.json").write_text('{"source_git_commit":"' + release_source + '"}\n', encoding="ascii")
        if fake.operation == "rollback":
            previous_release = releases / "pending"
            previous_release.mkdir()
            (previous_release / "RELEASE.json").write_text('{"source_git_commit":"' + "b" * 40 + '"}\n', encoding="ascii")
            current_release = old_release
            previous_path = str(previous_release)
            (transaction.parent / ".release-operation.json").write_text(
                json.dumps({
                    "operation_id": "a" * 32,
                    "operation": fake.transaction_operation,
                    "phase": fake.phase,
                    "current_before": str(old_release),
                    "previous_before": previous_path,
                }),
                encoding="ascii",
            )
            (transaction.parent / ".release-operation.json").chmod(0o600)
        else:
            current_release = old_release
        current_link = app_dir / "current"
        current_link.symlink_to(current_release)
        if fake.operation == "rollback":
            (app_dir / "previous").symlink_to(previous_release)
        actual_effective_uid = os.geteuid()
        actual_effective_gid = os.getegid()
        effective_uid_patch = patch.object(probe.os, "geteuid", return_value=0)
        with (
            patch.object(probe, "APP_DIR", app_dir),
            patch.object(probe, "SHARED_DIR", transaction.parent),
            patch.object(probe, "TRANSACTION", transaction),
            patch.object(probe, "SYSTEMD_RECEIPT", companion),
            patch.object(probe, "CURRENT_LINK", current_link),
            patch.object(probe, "SHARED_PYTHON", app_dir / "shared/venv/bin/python"),
            patch.object(probe, "_load_pinned_module", return_value=fake),
            patch.object(probe, "_health", return_value={"api_live": True, "api_ready": True, "web_local": True, "public": True}),
            effective_uid_patch,
            patch.object(probe, "_private_report_owner_uid", return_value=actual_effective_uid),
            patch.object(probe, "_trusted_state_owner", return_value=(actual_effective_uid, actual_effective_gid)),
        ):
            return probe.probe(
                fake.__verified_sha256__,
                diagnostic_systemd_state=diagnostic_systemd_state,
            )

    def test_absent_companion_runs_read_only_getters_and_fails_at_exact_unit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            fake = FakeSystemdState(fail_query=("active", "deadlock-api.service"))
            with self.assertRaises(probe.ProbeFailure) as caught:
                self._run(fake, transaction, companion)
            self.assertEqual(caught.exception.check, "unit_active_deadlock-api_service")
            self.assertEqual(
                fake.events,
                ["systemctl_path", "transaction", "helper_digests", "capture_context", "unit_snapshot", "active:deadlock-api.service"],
            )
            self.assertFalse(companion.exists())

    def test_absent_companion_happy_path_runs_both_read_only_unit_getters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            fake = FakeSystemdState()
            result = self._run(fake, transaction, companion)
            self.assertEqual(result["capture_predicate"], "prewrite_predicates_passed")
            self.assertEqual(result["service_active_count"], 1)
            self.assertEqual(result["service_enabled_count"], 1)
            self.assertEqual(
                fake.events,
                ["systemctl_path", "transaction", "helper_digests", "capture_context", "unit_snapshot", "active:deadlock-api.service", "enabled:deadlock-api.service"],
            )
            self.assertFalse(companion.exists())

    def test_probe_uses_actual_pinned_unit_snapshot_with_fixed_unit_list(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            app_dir = transaction.parents[1]
            releases = app_dir / "releases"
            releases.mkdir()
            old_release = releases / "old"
            old_release.mkdir()
            (old_release / "RELEASE.json").write_text('{"source_git_commit":"' + "a" * 40 + '"}\n', encoding="ascii")
            current_link = app_dir / "current"
            current_link.symlink_to(old_release)
            state_tool = systemd_state
            events: list[tuple[str, str]] = []
            active_override = {"deadlock-api.service": "active"}
            transaction_data = ("a" * 32, "install", str(old_release), "", {}, {}, active_override)
            state_tool.__verified_sha256__ = "b" * 64
            with (
                patch.object(probe, "APP_DIR", app_dir),
                patch.object(probe, "CURRENT_LINK", current_link),
                patch.object(probe, "TRANSACTION", transaction),
                patch.object(probe, "SYSTEMD_RECEIPT", companion),
                patch.object(probe, "_load_pinned_module", return_value=state_tool),
                patch.object(state_tool, "_validate_systemctl_path", side_effect=lambda value: value),
                patch.object(state_tool, "_read_transaction", return_value=transaction_data),
                patch.object(state_tool, "_helper_digests", return_value={"tools/platform_release_systemd_state.py": "b" * 64}),
                patch.object(state_tool, "_release_context", return_value=True),
                patch.object(state_tool, "_read_active", side_effect=lambda unit: events.append(("active", unit)) or "active"),
                patch.object(state_tool, "_read_enabled", side_effect=lambda unit: events.append(("enabled", unit)) or "enabled"),
                patch.object(probe, "_health", return_value={"api_live": True, "api_ready": True, "web_local": True, "public": True}),
                patch.object(probe.os, "geteuid", return_value=0),
            ):
                result = probe.probe("b" * 64)
            self.assertEqual(result["service_active_count"], len(systemd_state.OWNED_UNITS))
            self.assertEqual(result["service_enabled_count"], len(systemd_state.OWNED_UNITS))
            self.assertEqual(len([event for event in events if event[0] == "active"]), len(systemd_state.OWNED_UNITS) - 1)
            self.assertEqual(len([event for event in events if event[0] == "enabled"]), len(systemd_state.OWNED_UNITS))
            self.assertTrue(all(unit in systemd_state.OWNED_UNITS for _, unit in events))
        self._assert_actual_pinned_active_getter_reports_only_closed_failure_observation()

    def _assert_actual_pinned_active_getter_reports_only_closed_failure_observation(self) -> None:
        cases = (
            ("failed", 3, "unsupported_state", "failed", 3),
            ("active", 3, "status_mismatch", "active", 3),
            ("active", -1, "status_mismatch", "active", "unavailable"),
            ("active\ninactive", 3, "malformed_output", "multiple", "unavailable"),
            ("raw private command output", OSError("raw private command output"), "command_error", "command_error", "unavailable"),
        )
        target = "deadlock-maintenance.service"
        for stdout, returncode, expected_result, expected_state, expected_rc in cases:
            with self.subTest(expected_result=expected_result), tempfile.TemporaryDirectory() as directory:
                transaction, companion = self._paths(Path(directory))
                app_dir = transaction.parents[1]
                releases = app_dir / "releases"
                releases.mkdir()
                old_release = releases / "old"
                old_release.mkdir()
                (old_release / "RELEASE.json").write_text(
                    '{"source_git_commit":"' + "a" * 40 + '"}\n', encoding="ascii"
                )
                current_link = app_dir / "current"
                current_link.symlink_to(old_release)
                overrides = {unit: "active" for unit in systemd_state.OWNED_UNITS if unit != target}
                transaction_data = ("a" * 32, "install", str(old_release), "", {}, {}, overrides)
                state_tool = systemd_state
                state_tool.__verified_sha256__ = "b" * 64
                systemctl_calls: list[tuple[str, ...]] = []

                def fake_systemctl(args, **kwargs):
                    call = tuple(args[1:])
                    systemctl_calls.append(call)
                    if call == ("is-active", target):
                        if isinstance(returncode, BaseException):
                            raise returncode
                        return SimpleNamespace(returncode=returncode, stdout=stdout)
                    if call[0] == "is-enabled":
                        return SimpleNamespace(returncode=0, stdout="enabled\n")
                    self.fail(f"unexpected systemctl query: {call!r}")

                with (
                    patch.object(probe, "APP_DIR", app_dir),
                    patch.object(probe, "CURRENT_LINK", current_link),
                    patch.object(probe, "TRANSACTION", transaction),
                    patch.object(probe, "SYSTEMD_RECEIPT", companion),
                    patch.object(probe, "_load_pinned_module", return_value=state_tool),
                    patch.object(state_tool, "_validate_systemctl_path", side_effect=lambda value: value),
                    patch.object(state_tool, "_read_transaction", return_value=transaction_data),
                    patch.object(
                        state_tool,
                        "_helper_digests",
                        return_value={"tools/platform_release_systemd_state.py": "b" * 64},
                    ),
                    patch.object(state_tool, "_release_context", return_value=True),
                    patch.object(state_tool.subprocess, "run", side_effect=fake_systemctl),
                    patch.object(probe, "_health", return_value={"api_live": True, "api_ready": True, "web_local": True, "public": True}),
                    patch.object(probe.os, "geteuid", return_value=0),
                ):
                    with self.assertRaises(probe.ProbeFailure) as caught:
                        probe.probe("b" * 64)

                self.assertEqual(caught.exception.check, "unit_active_deadlock-maintenance_service")
                self.assertEqual(caught.exception.error_class, "StateError")
                self.assertEqual(
                    caught.exception.systemd_observation,
                    {
                        "command": "is-active",
                        "unit": target,
                        "result": expected_result,
                        "returncode": expected_rc,
                        "state": expected_state,
                    },
                )
                self.assertEqual(systemctl_calls.count(("is-active", target)), 1)
                self.assertNotIn("raw private command output", json.dumps(caught.exception.systemd_observation))

    def test_enabled_query_failure_reports_exact_unit_and_getter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            fake = FakeSystemdState(fail_query=("enabled", "deadlock-api.service"))
            with self.assertRaises(probe.ProbeFailure) as caught:
                self._run(fake, transaction, companion)
            self.assertEqual(caught.exception.check, "unit_enabled_deadlock-api_service")

    def test_diagnostic_systemd_state_emits_private_success_without_runtime_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = self._genuine_diagnostic_fixture(root)
            result, marker, detail, calls = self._run_genuine_diagnostic(fixture)

            self.assertEqual(
                result,
                {
                    "schema": 1,
                    "kind": "release_capture_probe",
                    "status": "passed",
                    "diagnostic_systemd_state": "passed",
                    "diagnostic_systemd_state_returncode": 0,
                },
            )
            self.assertEqual(marker["component"], "systemd_state_probe")
            self.assertEqual(marker["returncode"], 0)
            self.assertTrue(detail["collection_completed"])
            self.assertEqual(detail["validate_status"], "passed")
            self.assertEqual(detail["verify_status"], "passed")
            self.assertEqual(detail["current_facts_status"], "matched")
            self.assertFalse(detail["historical_cause_proven"])
            self.assertEqual(len(detail["expected_units"]), 13)
            self.assertEqual(detail["expected_units"], detail["observed_units"])
            health = detail["health_monitor"]
            self.assertEqual(
                set(health),
                {"schema", "collection_completed", "started_at_utc", "finished_at_utc", "target_source_sha", "service", "timer", "jobs", "cgroup", "journal", "checker", "failure_phase", "failure_check", "failure_class"},
            )
            self.assertTrue(health["collection_completed"], json.dumps(health, ensure_ascii=False))
            self.assertEqual(health["target_source_sha"], probe.DIAGNOSTIC_TARGET_SOURCE_SHA)
            self.assertEqual(health["service"]["status"], "passed")
            self.assertEqual(health["timer"]["status"], "passed")
            service_properties = health["service"]["properties"]
            timer_properties = health["timer"]["properties"]
            self.assertEqual(
                set(service_properties),
                set(probe.HEALTH_SERVICE_PROPERTIES),
            )
            self.assertEqual(
                set(timer_properties),
                set(probe.HEALTH_TIMER_PROPERTIES),
            )
            show_fields = [
                next(part.split("=", 1)[1] for part in command if part.startswith("--property="))
                for command in fixture["health_commands"]
                if len(command) > 2 and command[1] == "show"
            ]
            self.assertEqual(
                show_fields,
                [*probe.HEALTH_SERVICE_PROPERTIES, *probe.HEALTH_TIMER_PROPERTIES],
            )
            self.assertTrue(all(code == 0 for code in health["service"]["returncodes"].values()))
            self.assertTrue(all(code == 0 for code in health["timer"]["returncodes"].values()))
            self.assertEqual(service_properties["ExecMainStartTimestamp"], "Fri 2026-10-17 12:00:00 EEST")
            self.assertEqual(service_properties["ExecMainExitTimestamp"], "")
            self.assertEqual(timer_properties["LastTriggerUSec"], "Fri 2026-10-17 12:00:00 EEST")
            self.assertEqual(timer_properties["NextElapseUSecRealtime"], "Fri 2026-10-17 13:00:00 EEST")
            self.assertEqual(service_properties["ControlGroup"], "/system.slice/deadlock-health-monitor.service")
            self.assertEqual(health["jobs"], {"status": "passed", "returncode": 0, "count": 0, "rows": [], "truncated": False})
            self.assertEqual(health["cgroup"]["pids"], [1234, 5678])
            self.assertEqual(health["journal"]["total_entries"], 10)
            self.assertEqual(len(health["journal"]["entries"]), probe.MAX_HEALTH_JOURNAL_ROWS)
            self.assertNotIn("super-secret-token", json.dumps(health))
            self.assertEqual(health["checker"]["status"], "reported")
            self.assertEqual(set(health["service"]), {"status", "returncodes", "properties", "failed_property"})
            self.assertEqual(set(health["timer"]), {"status", "returncodes", "properties", "failed_property"})
            self.assertIsNone(health["service"]["failed_property"])
            self.assertIsNone(health["timer"]["failed_property"])
            self.assertEqual(set(health["jobs"]), {"status", "returncode", "count", "rows", "truncated"})
            self.assertEqual(set(health["cgroup"]), {"status", "control_group", "count", "pids", "truncated"})
            self.assertEqual(set(health["journal"]), {"status", "returncode", "total_entries", "entries", "truncated"})
            self.assertEqual(set(health["checker"]), {"status", "returncode", "report"})
            self.assertTrue(health["checker"]["report"]["ok"])
            self.assertEqual(
                hashlib.sha256((Path(fixture["current"]) / "tools/platform_health_monitor.py").read_bytes()).hexdigest(),
                probe.DIAGNOSTIC_HEALTH_MONITOR_SHA256,
            )
            self.assertEqual(
                hashlib.sha256((Path(fixture["current"]) / "tools/platform_disk_policy.py").read_bytes()).hexdigest(),
                probe.DIAGNOSTIC_DISK_POLICY_SHA256,
            )
            checker = next(argv for argv in fixture["health_commands"] if argv[1:2] == ("-B",))
            self.assertEqual(
                checker,
                (str(probe.SHARED_PYTHON), "-B", str(Path(fixture["current"]) / "tools/platform_health_monitor.py"), "--disk-min-free-gib", "5", "--disk-max-used-percent", "85"),
            )
            checker_kwargs = next(kwargs for argv, kwargs in fixture["health_invocations"] if argv == checker)
            self.assertIs(checker_kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(checker_kwargs["stdout"], subprocess.PIPE)
            self.assertIs(checker_kwargs["stderr"], subprocess.PIPE)
            self.assertTrue(checker_kwargs["close_fds"])
            self.assertNotIn("start_new_session", checker_kwargs)
            self.assertEqual(checker_kwargs["env"], {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"})
            self.assertEqual(len(health["started_at_utc"]), 25)
            self.assertEqual(len(health["finished_at_utc"]), 25)
            self.assertTrue(all(argv[1] not in {"start", "stop", "restart", "reset-failed", "daemon-reload"} for argv in fixture["health_commands"] if argv and argv[0] == str(fixture["systemctl"])))
            self.assertEqual(fixture["current"].name, "gha-current-9ceaf09ab7ba")
            self.assertEqual(fixture["candidate"].name, "gha-candidate-2067f42029d8")
            transaction = json.loads(Path(fixture["transaction"]).read_text(encoding="ascii"))
            receipt = json.loads(Path(fixture["companion"]).read_text(encoding="ascii"))
            self.assertEqual((transaction["operation"], transaction["phase"]), ("install", "recovery-restored"))
            self.assertEqual(receipt["operation"], "rollback")
            self.assertEqual(transaction["current_before"], str(fixture["current"]))
            self.assertEqual(transaction["previous_before"], str(fixture["previous"]))
            self.assertNotEqual(transaction["current_before"], transaction["candidate_release"])
            self.assertEqual(
                json.loads((Path(fixture["current"]) / "RELEASE.json").read_text(encoding="ascii"))["source_git_commit"],
                probe.DIAGNOSTIC_TARGET_SOURCE_SHA,
            )
            self.assertEqual(
                json.loads((Path(fixture["previous"]) / "RELEASE.json").read_text(encoding="ascii"))["source_git_commit"],
                "f1154c7dba4f57bf52f7d7544e97d924c732be94",
            )
            self.assertEqual(
                json.loads((Path(fixture["candidate"]) / "RELEASE.json").read_text(encoding="ascii"))["source_git_commit"],
                "2067f42029d8ad5820909b5833c7ee4b9119725e",
            )
            self.assertEqual(stat.S_IMODE(Path(fixture["transaction"]).stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(Path(fixture["companion"]).stat().st_mode), 0o600)
            self.assertEqual(len(calls), 52)  # collector + canonical verify
            self.assertEqual(probe.probe.__kwdefaults__["diagnostic_systemd_state"], False)
            self.assertNotIn("expected_units", json.dumps(result))
            self.assertNotIn("health_monitor", result)
            self.assertNotIn("deadlock-health-monitor.service", json.dumps(result))

            # Exercise every retained section at its current bound with valid
            # Unicode and rows beyond each retention limit. The complete
            # decoded private JSON remains within the 16 KiB capture contract.
            fixture = self._genuine_diagnostic_fixture(root / "maximum-health-evidence")
            long_unit = "u" + "x" * (128 - 1)
            jobs_lines = ["JOB UNIT TYPE STATE"]
            jobs_lines.extend(f"{index} {long_unit} start running" for index in range(1, 11))
            jobs_lines.append("10 jobs listed.")
            journal_rows = [
                {
                    "__REALTIME_TIMESTAMP": str(1792231200000000 + index),
                    "PRIORITY": "6",
                    "MESSAGE": ("x" * probe.MAX_HEALTH_JOURNAL_MESSAGE_CHARS) if index % 2 else "界" * 64,
                }
                for index in range(6)
            ]
            wide_value = "x" * probe.MAX_HEALTH_PROPERTY_VALUE_CHARS
            wide_overrides = {
                field: wide_value
                for field in (*probe.HEALTH_SERVICE_PROPERTIES, *probe.HEALTH_TIMER_PROPERTIES)
                if field not in {"Id", "LoadState", "ActiveState", "ControlGroup", "UnitFileState"}
            }
            checker_report = {
                "event": "platform_health_monitor",
                "timestamp": "2026-10-17T12:00:00+03:00",
                "ok": True,
                "failed": [],
                "checks": [
                    {"name": name, "ok": True, "detail": {"sample": "界" * 18}}
                    for name in probe.HEALTH_CHECK_NAMES
                ],
            }
            result, _marker, detail, _calls = self._run_genuine_diagnostic(
                fixture,
                health_property_overrides=wide_overrides,
                health_jobs_output=("\n".join(jobs_lines) + "\n").encode("ascii"),
                health_journal_output=b"".join(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n" for row in journal_rows),
                health_cgroup_contents="".join(f"{pid}\n" for pid in range(1000, 1040)),
                health_stdout=json.dumps(checker_report, ensure_ascii=False).encode("utf-8"),
            )
            health = detail["health_monitor"]
            self.assertEqual(result["status"], "passed")
            self.assertEqual(len(health["jobs"]["rows"]), probe.MAX_HEALTH_JOB_ROWS)
            self.assertEqual(health["jobs"]["count"], 10)
            self.assertTrue(health["jobs"]["truncated"])
            self.assertTrue(all(len(row["unit"]) <= 128 for row in health["jobs"]["rows"]))
            self.assertEqual(health["cgroup"]["status"], "passed", json.dumps(health["cgroup"], ensure_ascii=False))
            self.assertEqual(len(health["cgroup"]["pids"]), probe.MAX_HEALTH_CGROUP_PIDS)
            self.assertEqual(health["cgroup"]["count"], 40)
            self.assertTrue(health["cgroup"]["truncated"])
            self.assertEqual(len(health["journal"]["entries"]), probe.MAX_HEALTH_JOURNAL_ROWS)
            self.assertTrue(all(len(row["message"]) <= probe.MAX_HEALTH_JOURNAL_MESSAGE_CHARS for row in health["journal"]["entries"]))
            self.assertTrue(all(len(json.dumps(row["message"], ensure_ascii=True, separators=(",", ":")).encode("ascii")) <= probe.MAX_HEALTH_JOURNAL_MESSAGE_JSON_BYTES for row in health["journal"]["entries"]))
            self.assertTrue(health["journal"]["truncated"])
            self.assertEqual(len(health["service"]["properties"]["FragmentPath"].encode("utf-8")), probe.MAX_HEALTH_PROPERTY_BYTES)
            self.assertLessEqual(
                len(json.dumps(health["checker"]["report"], ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")),
                probe.MAX_HEALTH_CHECKER_REPORT_JSON_BYTES,
            )
            retained_private = base64.b64decode(_marker["output_b64"], validate=True)
            self.assertLessEqual(len(retained_private), probe.MAX_PRIVATE_RETAINED_BYTES)
            self.assertLessEqual(len(fixture["private_marker_bytes"]), diagnostics_decrypt.MAX_RUNTIME_REMOTE_STDERR_BYTES)

    def test_diagnostic_systemd_state_preserves_bounded_private_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = self._genuine_diagnostic_fixture(root)
            result, marker, detail, calls = self._run_genuine_diagnostic(
                fixture,
                fail_query=("is-active", systemd_state.OWNED_UNITS[0]),
            )

            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["failed_check"], "diagnostic_mismatch")
            self.assertEqual(result["diagnostic_systemd_state"], "mismatch")
            self.assertEqual(result["diagnostic_systemd_state_returncode"], 1)
            self.assertEqual(marker["component"], "systemd_state_probe")
            self.assertEqual(marker["returncode"], 1)
            self.assertTrue(detail["collection_completed"])
            self.assertEqual(detail["verify_status"], "failed")
            self.assertEqual(detail["current_facts_status"], "mismatch")
            self.assertEqual(detail["mismatch_count"], 1)
            self.assertEqual(detail["observed_units"][0]["active"], "failed")
            self.assertEqual(detail["failure_phase"], "unit_active")
            self.assertEqual(detail["failure_check"], "unit_active")
            self.assertEqual(detail["failure_reason"], "unsupported_state")
            self.assertEqual(detail["failure_class"], "StateError")
            self.assertEqual(detail["failure_unit"], systemd_state.OWNED_UNITS[0])
            self.assertEqual(detail["failure_query"], "active")
            self.assertEqual(detail["failure_rc"], 3)
            self.assertFalse(detail["historical_cause_proven"])
            self.assertEqual(len(calls), 27)  # complete collection, then verify short-circuits
            self.assertNotIn(systemd_state.OWNED_UNITS[0], json.dumps(result))

            changing_observation = {
                ("is-active", systemd_state.OWNED_UNITS[0]): [(3, "failed"), (0, "active")]
            }
            fixture = self._genuine_diagnostic_fixture(root / "verify-pass-after-mismatch")
            result, _marker, detail, _calls = self._run_genuine_diagnostic(
                fixture,
                responses=changing_observation,
                health_ok=False,
            )
            self.assertEqual(result["diagnostic_systemd_state"], "mismatch")
            self.assertEqual(detail["current_facts_status"], "mismatch")
            self.assertEqual(detail["verify_status"], "passed")
            self.assertEqual(detail["failure_reason"], "unsupported_state")
            self.assertEqual(detail["failure_unit"], systemd_state.OWNED_UNITS[0])
            self.assertEqual(detail["failure_phase"], "unit_active")
            self.assertEqual(detail["failure_rc"], 3)
            self.assertTrue(detail["health_monitor"]["collection_completed"], json.dumps(detail["health_monitor"], ensure_ascii=False))
            self.assertEqual(detail["health_monitor"]["checker"]["status"], "reported")
            self.assertFalse(detail["health_monitor"]["checker"]["report"]["ok"])
            self.assertEqual(result["diagnostic_systemd_state"], "mismatch")

    def test_diagnostic_systemd_state_fails_closed_for_unbound_source(self) -> None:
        cases = (
            ("receipt_binding", None, None, "receipt", "existing_receipt_validate"),
            (
                "query_oserror",
                ("is-active", systemd_state.OWNED_UNITS[0]),
                OSError("private systemctl detail"),
                "unit_active",
                "unit_active",
            ),
            (
                "query_timeout",
                ("is-active", systemd_state.OWNED_UNITS[0]),
                subprocess.TimeoutExpired("systemctl", 30),
                "unit_active",
                "unit_active",
            ),
            (
                "collection_malformed",
                None,
                None,
                "unit_active",
                "unit_active",
            ),
            (
                "alarm_deadline",
                ("is-active", systemd_state.OWNED_UNITS[1]),
                probe.ProbeDeadlineExceeded(),
                "unit_active",
                "unit_active",
            ),
            (
                "verify_oserror",
                None,
                None,
                "verify",
                "systemd_verify",
            ),
            (
                "verify_timeout",
                None,
                None,
                "verify",
                "systemd_verify",
            ),
            (
                "verify_malformed",
                None,
                None,
                "verify",
                "systemd_verify",
            ),
            (
                "verify_unsupported",
                None,
                None,
                "verify",
                "systemd_verify",
            ),
            (
                "verify_alarm_deadline",
                None,
                None,
                "verify",
                "systemd_verify",
            ),
        )
        for name, fail_query, failure, expected_phase, expected_check in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                fixture = self._genuine_diagnostic_fixture(Path(directory))
                if name == "receipt_binding":
                    fixture["corrupt_receipt_binding"] = True
                alarm_handler_before = signal.getsignal(signal.SIGALRM)
                first_unit = systemd_state.OWNED_UNITS[0]
                verify_responses = {
                    "verify_oserror": [(0, "active"), OSError("private verify output")],
                    "verify_timeout": [(0, "active"), subprocess.TimeoutExpired("systemctl", 30)],
                    "verify_malformed": [(0, "active"), (0, "active\ninactive")],
                    "verify_unsupported": [(0, "active"), (3, "failed")],
                    "verify_alarm_deadline": [(0, "active")],
                }
                response_map = (
                    {("is-active", first_unit): verify_responses[name]}
                    if name in verify_responses
                    else None
                )
                if name == "collection_malformed":
                    response_map = {
                        ("is-active", first_unit): [(0, "active\ninactive")]
                    }
                result, marker, detail, calls = self._run_genuine_diagnostic(
                    fixture,
                    fail_query=fail_query,
                    failure=failure,
                    responses=response_map,
                    deadline_on_call=("is-active", first_unit, 1)
                    if name == "verify_alarm_deadline"
                    else None,
                )

                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["diagnostic_systemd_state"], "unavailable")
                self.assertEqual(result["diagnostic_systemd_state_returncode"], 1)
                self.assertEqual(marker["returncode"], 1)
                self.assertEqual(detail["historical_cause_proven"], False)
                self.assertEqual(detail["failure_phase"], expected_phase)
                self.assertEqual(detail["failure_check"], expected_check)
                if name == "receipt_binding":
                    self.assertEqual(detail["validate_status"], "failed")
                    self.assertFalse(detail["collection_completed"])
                    self.assertEqual(detail["failure_reason"], "receipt_state_invalid")
                    health = detail["health_monitor"]
                    self.assertIsInstance(health["finished_at_utc"], str)
                    self.assertEqual(health["failure_phase"], "binding")
                    self.assertEqual(health["failure_check"], "target_release")
                    self.assertEqual(health["failure_class"], "exception")
                    diagnostics_decrypt._validate_systemd_diagnostic_payload(
                        json.dumps(detail, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                        marker["returncode"],
                    )
                    self.assertEqual(calls, [])
                    self.assertEqual(fixture["health_commands"], [])
                else:
                    self.assertEqual(detail["validate_status"], "passed")
                    if name.startswith("verify_"):
                        self.assertTrue(detail["collection_completed"])
                        self.assertEqual(detail["current_facts_status"], "matched")
                        self.assertEqual(detail["verify_status"], "unavailable" if name == "verify_alarm_deadline" else "failed")
                        self.assertEqual(detail["failure_phase"], "verify")
                        self.assertEqual(detail["failure_check"], "systemd_verify")
                        self.assertEqual(detail["failure_unit"], first_unit)
                        self.assertEqual(detail["failure_query"], "active")
                        self.assertEqual(len(calls), 27)
                        if name == "verify_oserror":
                            self.assertEqual(detail["failure_class"], "oserror")
                            self.assertEqual(detail["failure_reason"], "command_error")
                            self.assertEqual(detail["failure_rc"], "unavailable")
                        elif name == "verify_timeout":
                            self.assertEqual(detail["failure_class"], "TimeoutExpired")
                            self.assertEqual(detail["failure_reason"], "timeout")
                            self.assertEqual(detail["failure_rc"], "unavailable")
                        elif name == "verify_malformed":
                            self.assertEqual(detail["failure_class"], "StateError")
                            self.assertEqual(detail["failure_reason"], "malformed_output")
                            self.assertEqual(detail["failure_rc"], 0)
                        elif name == "verify_unsupported":
                            self.assertEqual(detail["failure_class"], "StateError")
                            self.assertEqual(detail["failure_reason"], "unsupported_state")
                            self.assertEqual(detail["failure_rc"], 3)
                        else:
                            self.assertEqual(detail["failure_class"], "timeout")
                            self.assertEqual(detail["failure_reason"], "timeout")
                            self.assertEqual(detail["failure_rc"], "unavailable")
                            self.assertEqual(signal.getsignal(signal.SIGALRM), alarm_handler_before)
                            self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
                    else:
                        self.assertFalse(detail["collection_completed"])
                        expected_unit = fail_query[1] if fail_query is not None else first_unit
                        self.assertEqual(detail["failure_unit"], expected_unit)
                        self.assertEqual(detail["failure_query"], "active")
                        self.assertEqual(len(detail["observed_units"]), 1)
                        self.assertEqual(detail["verify_status"], "unavailable")
                        self.assertEqual(
                            calls,
                            [
                                ("is-active", first_unit),
                                ("is-enabled", first_unit),
                                ("is-active", expected_unit),
                            ]
                            if name == "alarm_deadline"
                            else [("is-active", first_unit)],
                        )
                    if name == "query_oserror":
                        self.assertEqual(detail["failure_class"], "oserror")
                        self.assertEqual(detail["failure_reason"], "command_error")
                    elif name == "query_timeout":
                        self.assertEqual(detail["failure_class"], "TimeoutExpired")
                        self.assertEqual(detail["failure_reason"], "timeout")
                    elif name == "collection_malformed":
                        self.assertEqual(detail["failure_class"], "StateError")
                        self.assertEqual(detail["failure_reason"], "malformed_output")
                    elif name == "alarm_deadline":
                        self.assertEqual(detail["failure_class"], "timeout")
                        self.assertEqual(detail["failure_reason"], "timeout")
                        self.assertEqual(detail["failure_unit"], systemd_state.OWNED_UNITS[1])
                        self.assertEqual(signal.getsignal(signal.SIGALRM), alarm_handler_before)
                        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

        # Checker errors remain bounded health evidence and do not change a
        # successful systemd state observation into a health-derived status.
        checker_failures = (
            ("unknown_returncode", {"health_returncode": 2}),
            ("malformed_report", {"health_stdout": b"not-json"}),
            ("oversized_report", {"health_stdout": b"x" * 4097}),
            ("checker_timeout", {"health_failure": subprocess.TimeoutExpired("health-monitor", 30)}),
        )
        for case, kwargs in checker_failures:
            with self.subTest(checker_case=case), tempfile.TemporaryDirectory() as directory:
                fixture = self._genuine_diagnostic_fixture(Path(directory))
                result, _marker, detail, _calls = self._run_genuine_diagnostic(fixture, **kwargs)
                self.assertEqual(result["status"], "passed")
                health = detail["health_monitor"]
                self.assertFalse(health["collection_completed"])
                self.assertEqual(health["checker"]["status"], "unavailable")
                self.assertEqual(health["failure_phase"], "checker")
                self.assertEqual(health["failure_check"], "health_checker")
                if case == "checker_timeout":
                    self.assertEqual(health["failure_class"], "TimeoutExpired")

        # A property failure retains the exact successful prefix and failing
        # field/return code in the private nested evidence.
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._genuine_diagnostic_fixture(Path(directory))
            _result, _marker, detail, _calls = self._run_genuine_diagnostic(
                fixture,
                health_property_failure=(probe.HEALTH_MONITOR_UNIT, "ActiveState", 7),
            )
            service = detail["health_monitor"]["service"]
            self.assertEqual(service["status"], "unavailable")
            self.assertEqual(service["failed_property"], "ActiveState")
            self.assertEqual(set(service["properties"]), {"Id", "FragmentPath", "LoadState"})
            self.assertEqual(service["returncodes"], {"Id": 0, "FragmentPath": 0, "LoadState": 0, "ActiveState": 7})
            self.assertEqual(detail["health_monitor"]["failure_phase"], "properties")
            self.assertEqual(detail["health_monitor"]["failure_check"], "service")

        # Force the real bounded Popen/selector path over its cap. The child
        # writes continuously, so the test verifies direct-child termination
        # and reap rather than merely parsing a large completed buffer.
        with tempfile.TemporaryDirectory() as directory:
            fixture = self._genuine_diagnostic_fixture(Path(directory))
            _result, _marker, detail, _calls = self._run_genuine_diagnostic(
                fixture,
                health_jobs_unbounded=True,
            )
            health = detail["health_monitor"]
            self.assertEqual(health["jobs"]["status"], "unavailable")
            self.assertEqual(health["failure_phase"], "jobs")
            self.assertEqual(health["failure_check"], "health_jobs")
            self.assertEqual(health["failure_class"], "ValueError")
            self.assertTrue(fixture["health_processes"])
            self.assertIsNotNone(fixture["health_processes"][0].poll())

    def test_existing_companion_uses_only_existing_read_validator(self) -> None:
        expected_files = {"platform/tools/helper.py": "a" * 64, "source-sha": "b" * 64}
        matches, result = probe._compare_expected_payload(
            "c" * 64,
            expected_files,
            {"files": dict(expected_files), "payload_tree_sha256": "c" * 64},
        )
        self.assertTrue(matches)
        self.assertEqual(result["runtime_expected_tree"], "passed")
        for actual_files, actual_digest, missing, extra, changed in (
            ({"source-sha": "b" * 64}, "c" * 64, 1, 0, 0),
            ({**expected_files, "runtime/extra": "d" * 64}, "e" * 64, 0, 1, 0),
            ({**expected_files, "source-sha": "e" * 64}, "e" * 64, 0, 0, 1),
        ):
            with self.subTest(expected_tree=(missing, extra, changed)):
                matches, result = probe._compare_expected_payload(
                    "c" * 64,
                    expected_files,
                    {"files": actual_files, "payload_tree_sha256": actual_digest},
                )
                self.assertFalse(matches)
                self.assertEqual(result["runtime_expected_tree"], "failed")
                details = result["private_detail"]
                self.assertEqual((details["missing_count"], details["extra_count"], details["changed_count"]), (missing, extra, changed))

        mismatch_sha = "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d"
        mismatch_target = Path("/releases/immutable-candidate")
        mismatch_manifest = {
            "source_sha": mismatch_sha,
            "release_slug": mismatch_target.name,
            "files": {"runtime/actual.py": "b" * 64},
            "payload_tree_sha256": "d" * 64,
        }
        mismatch_installer = SimpleNamespace(
            _active_release=lambda _app_dir: (mismatch_target, mismatch_sha, mismatch_target.name),
            _read_manifest=lambda: mismatch_manifest,
            _validate_runtime_source=lambda _root, *, source_sha: {"version": 1},
            verify=lambda _app_dir, _source_sha: mismatch_manifest,
        )
        with patch.object(probe, "APP_DIR", Path("/opt/oldsparky/platform")), patch.object(
            probe, "_load_pinned_runtime_installer", return_value=mismatch_installer
        ), patch.object(
            probe, "_expected_liveqa_payload_tree", return_value=("c" * 64, {"runtime/expected.py": "a" * 64})
        ):
            evidence, failed_stage, private_detail = probe._runtime_payload_integrity(
                mismatch_target,
                source_sha=mismatch_sha,
                expected_helper_sha256="e" * 64,
                deadline=probe.time.monotonic() + 30,
            )
        self.assertEqual(failed_stage, "runtime_expected_tree")
        self.assertEqual(evidence["runtime_payload_verify"], "passed")
        self.assertEqual(evidence["runtime_expected_tree"], "failed")
        self.assertEqual(private_detail["reason"], "expected_tree_mismatch")

        source_sha = "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d"
        cache_source_files = {
            "platform/tools/__init__.py": "a" * 64,
            **{
                f"platform/tools/module_{index:02d}.py": f"{index:064x}"
                for index in range(57)
            },
        }
        cache_missing = [
            f"platform/tools/__pycache__/module_{index:02d}.cpython-312.pyc"
            for index in range(57)
        ]
        cache_expected_files = {
            **cache_source_files,
            **{path: "c" * 64 for path in cache_missing},
        }
        cache_manifest = {
            "source_sha": source_sha,
            "release_slug": mismatch_target.name,
            "files": dict(cache_source_files),
            "payload_tree_sha256": "d" * 64,
        }
        cache_installer = SimpleNamespace(
            _active_release=lambda _app_dir: (mismatch_target, source_sha, mismatch_target.name),
            _read_manifest=lambda: cache_manifest,
            _validate_runtime_source=lambda _root, *, source_sha: {"version": 1},
            verify=lambda _app_dir, _source_sha: cache_manifest,
        )
        self.assertTrue(
            probe._all_missing_python_bytecode(
                cache_missing, cache_source_files, source_sha=source_sha
            )
        )
        self.assertFalse(
            probe._all_missing_python_bytecode(
                [*cache_missing, "platform/tools/helper.py"],
                cache_source_files,
                source_sha=source_sha,
            )
        )
        self.assertFalse(
            probe._all_missing_python_bytecode(
                ["platform/tools/__pycache__/unpaired.cpython-311.pyc"],
                cache_source_files,
                source_sha=source_sha,
            )
        )
        with patch.object(probe, "APP_DIR", Path("/opt/oldsparky/platform")), patch.object(
            probe, "_load_pinned_runtime_installer", return_value=cache_installer
        ), patch.object(
            probe,
            "_expected_liveqa_payload_tree",
            return_value=("c" * 64, cache_expected_files),
        ):
            cache_evidence, cache_stage, cache_detail = probe._runtime_payload_integrity(
                mismatch_target,
                source_sha=source_sha,
                expected_helper_sha256="e" * 64,
                deadline=probe.time.monotonic() + 30,
            )
        self.assertEqual(cache_stage, "runtime_expected_tree")
        self.assertEqual(cache_evidence["runtime_payload_verify"], "passed")
        self.assertEqual(cache_detail["missing_count"], 57)
        self.assertEqual(len(cache_detail["missing"]), 57)
        self.assertFalse(cache_detail["missing_paths_truncated"])
        self.assertTrue(cache_detail["all_missing_python_bytecode"])
        self.assertEqual(cache_detail["missing_paths_source_sha"], mismatch_sha)
        many_missing = {
            f"platform/tools/module_{index:02d}.py": f"{index:064x}"
            for index in range(70)
        }
        matches, bounded = probe._compare_expected_payload(
            "c" * 64,
            many_missing,
            {"files": {}, "payload_tree_sha256": "d" * 64},
        )
        self.assertFalse(matches)
        bounded_detail = bounded["private_detail"]
        self.assertEqual(bounded_detail["missing_count"], 70)
        self.assertEqual(len(bounded_detail["missing"]), 64)
        self.assertTrue(bounded_detail["missing_paths_truncated"])
        self.assertLessEqual(
            len(json.dumps(bounded_detail, separators=(",", ":")).encode("ascii")),
            15 * 1024,
        )

        source_sha = "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d"
        for runtime_version in (1, 2, 3):
            with self.subTest(runtime_version=runtime_version), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                release = root / "release"
                (release / "tools").mkdir(parents=True)
                (release / "apps/platform_api/empty/nested").mkdir(parents=True)
                (release / "apps/platform_api/__pycache__").mkdir()
                (release / "deploy").mkdir()
                (release / "tools/helper.py").write_bytes(b"pinned helper\n")
                (release / "apps/platform_api/app.py").write_bytes(b"immutable API source\n")
                (release / "apps/platform_api/__pycache__/app.cpython-312.pyc").write_bytes(b"generated source cache\n")
                (release / "deploy/policy").write_bytes(b"policy\n")
                runtime_source = release / "liveqa-runtime"
                (runtime_source / "web/tests/empty").mkdir(parents=True)
                (runtime_source / "web/__pycache__").mkdir()
                (runtime_source / "node/bin").mkdir(parents=True)
                (runtime_source / "web/package-lock.json").write_bytes(b"lock\n")
                (runtime_source / "web/runtime.py").write_bytes(b"runtime source\n")
                (runtime_source / "web/__pycache__/runtime.cpython-312.pyc").write_bytes(b"runtime cache\n")
                (runtime_source / "web/tests/smoke.spec").write_bytes(b"runtime v" + str(runtime_version).encode() + b"\n")
                sandbox_rel = runtime_installer.RUNTIME_SANDBOX_RELATIVE
                sandbox_path = runtime_source / sandbox_rel
                sandbox_path.parent.mkdir(parents=True, exist_ok=True)
                sandbox_bytes = b"fixture sandbox\n"
                if runtime_version == 1:
                    sandbox_path.write_bytes(sandbox_bytes)
                    sandbox_path.chmod(0o4755)
                if runtime_version in {2, 3}:
                    (runtime_source / "node/bin/node").write_bytes(b"node\n")
                for path in release.rglob("*"):
                    if path.is_dir():
                        path.chmod(0o555)
                    elif path != sandbox_path:
                        path.chmod(0o444)

                original_metadata = runtime_installer._metadata

                def trusted_fixture_metadata(path: Path):
                    actual = original_metadata(path)
                    return SimpleNamespace(
                        st_dev=actual.st_dev,
                        st_ino=actual.st_ino,
                        st_mode=actual.st_mode,
                        st_uid=0,
                        st_gid=0,
                        st_nlink=actual.st_nlink,
                        st_size=actual.st_size,
                        st_mtime_ns=actual.st_mtime_ns,
                    )

                provider = None
                runtime_manifest = {"version": runtime_version}
                patchers = [
                    patch.object(runtime_installer, "TOOL_FILES", ("helper.py",)),
                    patch.object(runtime_installer, "SOURCE_TREES", ("apps/platform_api",)),
                    patch.object(runtime_installer, "SOURCE_FILES", ("deploy/policy",)),
                    patch.object(runtime_installer, "_metadata", side_effect=trusted_fixture_metadata),
                ]
                if runtime_version == 1:
                    patchers.extend(
                        [
                            patch.object(runtime_installer, "CHROMIUM_SANDBOX_SIZE", len(sandbox_bytes)),
                            patch.object(runtime_installer, "CHROMIUM_SANDBOX_SHA256", hashlib.sha256(sandbox_bytes).hexdigest()),
                        ]
                    )
                elif runtime_version == 2:
                    provider = {
                        "version": 1,
                        "provider_sha": "a" * 40,
                        "engine_tree_sha256": "b" * 64,
                        "node_version": "26.3.1",
                        "package_lock_sha256": "c" * 64,
                        "engine_files": {"node/bin/node": "d" * 64},
                    }
                else:
                    provider = {
                        "version": 2,
                        "provider_sha": "a" * 40,
                        "engine_tree_sha256": "b" * 64,
                        "node_version": "26.3.1",
                        "package_lock_sha256": "c" * 64,
                        "engine_files": {"node/bin/node": "d" * 64},
                        "engine_links": {},
                    }
                with patchers[0], patchers[1], patchers[2], patchers[3]:
                    extra = patchers[4:] if len(patchers) > 4 else []
                    for patcher in extra:
                        patcher.start()
                    try:
                        expected_digest, expected_files = probe._expected_liveqa_payload_tree(
                            runtime_installer,
                            release=release,
                            source_sha=source_sha,
                            runtime_provider=provider,
                            runtime_manifest=runtime_manifest,
                            deadline=probe.time.monotonic() + 30,
                        )
                        self.assertNotIn(
                            "platform/apps/platform_api/__pycache__/app.cpython-312.pyc",
                            expected_files,
                        )
                        self.assertIn(
                            "runtime/web/__pycache__/runtime.cpython-312.pyc",
                            expected_files,
                        )
                        legacy_patch = patch.object(
                            runtime_installer, "SOURCE_TREE_CACHE_POLICY", None
                        )
                        with legacy_patch:
                            _, legacy_files = probe._expected_liveqa_payload_tree(
                                runtime_installer,
                                release=release,
                                source_sha=source_sha,
                                runtime_provider=provider,
                                runtime_manifest=runtime_manifest,
                                deadline=probe.time.monotonic() + 30,
                            )
                        self.assertIn(
                            "platform/apps/platform_api/__pycache__/app.cpython-312.pyc",
                            legacy_files,
                        )
                        unknown_policy = patch.object(
                            runtime_installer, "SOURCE_TREE_CACHE_POLICY", "unknown-policy"
                        )
                        with unknown_policy, self.assertRaises(probe.ProbeFailure) as failure:
                            probe._expected_liveqa_payload_tree(
                                runtime_installer,
                                release=release,
                                source_sha=source_sha,
                                runtime_provider=provider,
                                runtime_manifest=runtime_manifest,
                                deadline=probe.time.monotonic() + 30,
                            )
                        self.assertEqual(
                            (failure.exception.check, failure.exception.error_class),
                            ("runtime_expected_tree", "cache_policy"),
                        )
                        payload = root / "payload"
                        for relative in ("platform", "platform/tools", "platform/apps", "platform/apps/platform_api", "platform/apps/platform_api/empty", "platform/apps/platform_api/empty/nested", "runtime", "runtime/web", "runtime/web/tests", "runtime/web/tests/empty", "runtime/node", "runtime/node/bin", "runtime/browsers", "runtime/browsers/chromium-1228", "runtime/browsers/chromium-1228/chrome-linux64"):
                            (payload / relative).mkdir(parents=True, exist_ok=True)
                        source_map = {
                            "platform/tools/helper.py": release / "tools/helper.py",
                            "platform/apps/platform_api/app.py": release / "apps/platform_api/app.py",
                            "platform/deploy/policy": release / "deploy/policy",
                            "runtime/web/package-lock.json": runtime_source / "web/package-lock.json",
                            "runtime/web/runtime.py": runtime_source / "web/runtime.py",
                            "runtime/web/__pycache__/runtime.cpython-312.pyc": runtime_source / "web/__pycache__/runtime.cpython-312.pyc",
                            "runtime/web/tests/smoke.spec": runtime_source / "web/tests/smoke.spec",
                        }
                        if runtime_version == 1:
                            source_map["runtime/" + sandbox_rel.as_posix()] = sandbox_path
                        else:
                            source_map["runtime/node/bin/node"] = runtime_source / "node/bin/node"
                            provider_record = {**provider, "source_sha": source_sha}
                            generated = (json.dumps(provider_record, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                            (payload / "runtime-provider.json").write_bytes(generated)
                        for relative, source in source_map.items():
                            target = payload / relative
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(source.read_bytes())
                            target.chmod(0o4755 if relative == "runtime/" + sandbox_rel.as_posix() else 0o444)
                        (payload / "source-sha").write_text(source_sha + "\n", encoding="ascii")
                        (payload / "source-sha").chmod(0o444)
                        for path in sorted(payload.rglob("*"), reverse=True):
                            if path.is_dir():
                                path.chmod(0o555)
                        payload.chmod(0o555)
                        tree_digest, actual_files = runtime_installer._tree_digest(
                            payload,
                            sandbox_relative=runtime_installer.CHROMIUM_SANDBOX_RELATIVE,
                        )
                        matches, evidence = probe._compare_expected_payload(
                            expected_digest,
                            expected_files,
                            {"files": actual_files, "payload_tree_sha256": tree_digest},
                        )
                    finally:
                        for patcher in reversed(extra):
                            patcher.stop()
                self.assertEqual(actual_files, expected_files)
                expected_directories = {"platform", "platform/tools", "runtime"}
                for relative in expected_files:
                    parent = Path(relative).parent
                    while str(parent) != ".":
                        expected_directories.add(parent.as_posix())
                        parent = parent.parent
                expected_directories.update(
                    {
                        "platform/apps/platform_api/empty",
                        "platform/apps/platform_api/empty/nested",
                        "runtime/web/tests/empty",
                        "runtime/node",
                        "runtime/node/bin",
                    }
                )
                self.assertNotIn(
                    "platform/apps/platform_api/__pycache__", expected_directories
                )
                self.assertIn("runtime/web/__pycache__", expected_directories)
                actual_directories = {
                    path.relative_to(payload).as_posix()
                    for path in payload.rglob("*")
                    if path.is_dir()
                }
                expected_directories.update(
                    {
                        "runtime/browsers",
                        "runtime/browsers/chromium-1228",
                        "runtime/browsers/chromium-1228/chrome-linux64",
                    }
                )
                self.assertEqual(actual_directories, expected_directories)
                reconstructed_digest = hashlib.sha256()
                for relative in sorted(expected_files.keys() | expected_directories, key=runtime_installer._runtime_path_order_key):
                    reconstructed_digest.update(relative.encode("utf-8") + b"\0")
                    if relative in expected_directories:
                        reconstructed_digest.update(b"d\0")
                    else:
                        reconstructed_digest.update(b"f\0" + bytes.fromhex(expected_files[relative]))
                self.assertEqual(reconstructed_digest.hexdigest(), tree_digest)
                self.assertTrue(matches, evidence)
                self.assertEqual(expected_digest, tree_digest)
                self.assertIn("source-sha", expected_files)
                self.assertEqual(
                    "runtime-provider.json" in expected_files,
                    runtime_version in {2, 3},
                )
                self.assertEqual("runtime/" + sandbox_rel.as_posix() in expected_files, runtime_version == 1)
                self.assertNotIn("platform/apps/platform_api/empty/nested", expected_files)
                self.assertNotIn("runtime/web/tests/empty", expected_files)

        private_details: list[tuple[str, dict[str, object]]] = []
        slow_module = SimpleNamespace(_unit_snapshot=lambda _overrides: probe.time.sleep(0.2))
        with patch.object(probe, "_private_capture_requested", return_value=True), patch.object(
            probe,
            "_private_runtime_detail",
            side_effect=lambda component, detail: private_details.append((component, detail)),
        ):
            with self.assertRaises(probe.ProbeFailure) as caught:
                probe._unit_snapshot_with_deadline(
                    slow_module,
                    deadline=probe.time.monotonic() + 0.02,
                    result={},
                )
        self.assertEqual((caught.exception.check, caught.exception.error_class), ("unit_snapshot", "timeout"))
        self.assertEqual(private_details[0][0], "systemd_unit_snapshot")
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.write_text("fixture", encoding="ascii")
            fake = FakeSystemdState(operation="rollback")
            fake.OWNED_UNITS = systemd_state.OWNED_UNITS
            nginx_calls: list[dict[str, object]] = []
            with patch.object(
                probe.subprocess,
                "run",
                side_effect=lambda argv, **kwargs: nginx_calls.append({"argv": argv, **kwargs}) or SimpleNamespace(returncode=0),
            ), patch.object(
                probe,
                "_private_capture_requested",
                return_value=False,
            ), patch.object(
                probe,
                "_runtime_payload_integrity",
                return_value=(
                    {
                        "runtime_payload_verify": "passed",
                        "runtime_payload_verify_returncode": 0,
                        "runtime_expected_tree": "passed",
                        "runtime_expected_tree_returncode": 0,
                    },
                    None,
                    None,
                ),
            ), patch.object(
                probe,
                "_read_stable_state",
                return_value={
                    "operation_id": "a" * 32,
                    "operation": "rollback",
                    "phase": "rollback-runtime-pending",
                    "current_before": str(transaction.parents[1] / "releases/old"),
                    "previous_before": str(transaction.parents[1] / "releases/pending"),
                },
            ):
                result = self._run(fake, transaction, companion)
            self.assertEqual(result["capture_predicate"], "existing_receipt_valid")
            self.assertEqual(result["receipt_present"], True)
            self.assertEqual(result["current_bound"], True)
            self.assertEqual(result["previous_bound"], True)
            self.assertEqual(result["runtime_target"], "old")
            self.assertEqual(result["runtime_target_source"], "a" * 40)
            self.assertEqual(result["runtime_target_helper_sha256"], "c" * 64)
            self.assertEqual(result["runtime_payload_verify"], "passed")
            self.assertEqual(result["runtime_expected_tree"], "passed")
            self.assertEqual(result["nginx_preflight"], "passed")
            self.assertEqual(result["nginx_preflight_returncode"], 0)
            self.assertEqual(result["service_active_count"], 13)
            self.assertEqual(result["service_enabled_count"], 13)
            self.assertIn("validate", fake.events)
            self.assertIn("receipt_read", fake.events)
            self.assertEqual(len(nginx_calls), 1)
            self.assertEqual(
                nginx_calls[0]["argv"],
                [str(transaction.parents[1] / "shared/venv/bin/python"), str(transaction.parents[1] / "releases/old/tools/platform_install_nginx.py"), "--json"],
            )
            self.assertEqual(nginx_calls[0]["env"], {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "PLATFORM_APP_DIR": str(transaction.parents[1]), "PYTHONDONTWRITEBYTECODE": "1"})
            self.assertEqual(nginx_calls[0]["stdout"], subprocess.DEVNULL)
            self.assertEqual(nginx_calls[0]["stderr"], subprocess.DEVNULL)
            self.assertEqual(nginx_calls[0]["timeout"], 60)
            self.assertFalse(any(flag in nginx_calls[0]["argv"] for flag in ("--apply", "--reload")))
            self.assertNotIn("--nginx-bin", nginx_calls[0]["argv"])
            self.assertFalse(any("platform_install_systemd_units" in str(arg) for arg in nginx_calls[0]["argv"]))

        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.write_text("fixture", encoding="ascii")
            fake = FakeSystemdState(
                operation="rollback", transaction_operation="install", phase="recovery-restored",
            )
            fake.OWNED_UNITS = systemd_state.OWNED_UNITS
            nginx_calls: list[dict[str, object]] = []
            with patch.object(
                probe.subprocess,
                "run",
                side_effect=lambda argv, **kwargs: nginx_calls.append({"argv": argv, **kwargs}) or SimpleNamespace(returncode=0),
            ), patch.object(
                probe,
                "_private_capture_requested",
                return_value=False,
            ), patch.object(
                probe,
                "_runtime_payload_integrity",
                return_value=(
                    {
                        "runtime_payload_verify": "passed",
                        "runtime_payload_verify_returncode": 0,
                        "runtime_expected_tree": "passed",
                        "runtime_expected_tree_returncode": 0,
                    },
                    None,
                    None,
                ),
            ), patch.object(
                probe,
                "_read_stable_state",
                return_value={
                    "operation_id": "a" * 32,
                    "operation": "install",
                    "phase": "recovery-restored",
                    "current_before": str(transaction.parents[1] / "releases/old"),
                    "previous_before": str(transaction.parents[1] / "releases/pending"),
                },
            ):
                result = self._run(fake, transaction, companion)
            self.assertEqual(result["runtime_target"], "old")
            self.assertEqual(result["runtime_target_source"], "a" * 40)
            self.assertEqual(len(nginx_calls), 1)
            self.assertEqual(nginx_calls[0]["argv"][1], str(transaction.parents[1] / "releases/old/tools/platform_install_nginx.py"))
            self.assertEqual(fake._read_receipt(companion)["operation"], "rollback")

        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.write_text("fixture", encoding="ascii")
            fake = FakeSystemdState(operation="rollback")
            fake.OWNED_UNITS = systemd_state.OWNED_UNITS
            with patch.object(
                probe.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=17, stdout="private stdout", stderr="private stderr"),
            ), patch.object(
                probe,
                "_private_capture_requested",
                return_value=False,
            ), patch.object(
                probe,
                "_runtime_payload_integrity",
                return_value=(
                    {
                        "runtime_payload_verify": "passed",
                        "runtime_payload_verify_returncode": 0,
                        "runtime_expected_tree": "passed",
                        "runtime_expected_tree_returncode": 0,
                    },
                    None,
                    None,
                ),
            ), patch.object(
                probe,
                "_read_stable_state",
                return_value={
                    "operation_id": "a" * 32,
                    "operation": "rollback",
                    "phase": "rollback-runtime-pending",
                    "current_before": str(transaction.parents[1] / "releases/old"),
                    "previous_before": str(transaction.parents[1] / "releases/pending"),
                },
            ):
                with self.assertRaises(probe.ProbeFailure) as caught:
                    self._run(fake, transaction, companion)
            self.assertEqual(caught.exception.check, "nginx_preflight")
            self.assertEqual(caught.exception.error_class, "child_failure")
            self.assertEqual(caught.exception.safe_fields["nginx_preflight"], "failed")
            self.assertEqual(caught.exception.safe_fields["nginx_preflight_returncode"], 17)
            self.assertNotIn("private", json.dumps(caught.exception.safe_fields))

        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.write_text("fixture", encoding="ascii")
            fake = FakeSystemdState(operation="rollback")
            fake.OWNED_UNITS = systemd_state.OWNED_UNITS
            private_text = b"private nginx failure detail"
            private_output = tempfile.TemporaryFile(mode="w+b")
            private_output.write(private_text)
            private_output.flush()
            emitted = BytesIO()
            with (
                patch.object(probe, "_private_capture_requested", return_value=True),
                patch.object(
                    probe,
                    "_run_private_preflight",
                    return_value=(17, len(private_text), private_output, 0, len(private_text), False),
                ),
                patch.object(
                    probe,
                    "_runtime_payload_integrity",
                    return_value=(
                        {
                            "runtime_payload_verify": "passed",
                            "runtime_payload_verify_returncode": 0,
                            "runtime_expected_tree": "passed",
                            "runtime_expected_tree_returncode": 0,
                        },
                        None,
                        None,
                    ),
                ),
                patch.object(probe.sys, "stderr", SimpleNamespace(buffer=emitted)),
                patch.object(
                    probe,
                    "_read_stable_state",
                    return_value={
                        "operation_id": "a" * 32,
                        "operation": "rollback",
                        "phase": "rollback-runtime-pending",
                        "current_before": str(transaction.parents[1] / "releases/old"),
                        "previous_before": str(transaction.parents[1] / "releases/pending"),
                    },
                ),
            ):
                with self.assertRaises(probe.ProbeFailure):
                    self._run(fake, transaction, companion)
            private_output.close()
            marker = emitted.getvalue().decode("ascii").strip()
            self.assertTrue(marker.startswith("RUNTIME_PRIVATE_CONTEXT "))
            context = json.loads(marker.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
            self.assertEqual(
                set(context),
                {"schema", "route", "component", "guard_id", "returncode", "stream", "output_b64", "total_bytes", "truncated", "retained"},
            )
            self.assertEqual(context["schema"], 1)
            self.assertEqual(context["route"], "capture_probe")
            self.assertEqual(context["component"], "nginx_preflight")
            self.assertIsNone(context["guard_id"])
            self.assertEqual(context["returncode"], 17)
            self.assertEqual(context["stream"], "stderr")
            self.assertEqual(base64.b64decode(context["output_b64"]), private_text)
            self.assertEqual(context["total_bytes"], len(private_text))
            self.assertFalse(context["truncated"])
            self.assertEqual(context["retained"], "tail")

        install_target, install_path, install_validation = probe._receipt_runtime_target({
            "operation": "install",
            "phase": "recovery-restored",
            "current_before": "/opt/oldsparky/platform/releases/current-before",
            "previous_before": "/opt/oldsparky/platform/releases/previous-before",
        })
        self.assertEqual(install_target, "current_before")
        self.assertEqual(install_path, "/opt/oldsparky/platform/releases/current-before")
        self.assertEqual(install_validation, "current_before")

        for invalid_operation in ([], {}):
            with self.assertRaises(probe.ProbeFailure) as caught:
                probe._receipt_runtime_target({
                    "operation": invalid_operation,
                    "phase": "recovery-restored",
                    "current_before": "/opt/oldsparky/platform/releases/current-before",
                    "previous_before": "/opt/oldsparky/platform/releases/previous-before",
                })
            self.assertEqual(caught.exception.check, "existing_receipt_transaction")

        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.write_text("fixture", encoding="ascii")
            fake = FakeSystemdState(operation="rollback", phase="unknown-runtime-phase")
            with patch.object(
                probe,
                "_read_stable_state",
                return_value={
                    "operation_id": "a" * 32,
                    "operation": "rollback",
                    "phase": "unknown-runtime-phase",
                    "current_before": str(transaction.parents[1] / "releases/old"),
                    "previous_before": str(transaction.parents[1] / "releases/pending"),
                },
            ):
                with self.assertRaises(probe.ProbeFailure) as caught:
                    self._run(fake, transaction, companion)
            self.assertEqual(caught.exception.check, "existing_receipt_phase")
            self.assertNotIn("unit_snapshot", fake.events)
            self.assertNotIn("validate", fake.events)

    def test_non_install_transaction_fails_before_helper_manifest_or_unit_queries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            fake = FakeSystemdState(operation="rollback")
            with self.assertRaises(probe.ProbeFailure) as caught:
                self._run(fake, transaction, companion)
            self.assertEqual(caught.exception.check, "install_operation")
            self.assertEqual(fake.events, ["systemctl_path", "transaction"])

    def test_module_symlink_is_rejected_before_read(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actual = root / "actual.py"
            actual.write_text("pass\n", encoding="ascii")
            link = root / "module.py"
            link.symlink_to(actual)
            with self.assertRaises(probe.ProbeFailure) as caught:
                probe._safe_module_bytes(link)
            self.assertEqual(caught.exception.check, "module_metadata")

    def test_companion_symlink_fails_before_loading_systemd_module(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            transaction, companion = self._paths(Path(directory))
            companion.symlink_to(transaction)
            with (
                patch.object(probe, "APP_DIR", transaction.parents[1]),
                patch.object(probe, "SYSTEMD_RECEIPT", companion),
                patch.object(probe.os, "geteuid", return_value=0),
                patch.object(probe, "_load_pinned_module") as load_module,
            ):
                with self.assertRaises(probe.ProbeFailure) as caught:
                    probe.probe("a" * 64)
            self.assertEqual(caught.exception.check, "companion_metadata")
            load_module.assert_not_called()

    def test_untrusted_module_digest_is_rejected_before_execution(self) -> None:
        from types import SimpleNamespace

        fake_metadata = SimpleNamespace(st_dev=1, st_ino=2)
        payload = b"raise AssertionError('must not execute')\n"
        with patch.object(probe, "_safe_module_bytes", return_value=(payload, fake_metadata)):
            with self.assertRaises(probe.ProbeFailure) as caught:
                probe._load_pinned_module("0" * 64)
        self.assertEqual(caught.exception.check, "systemd_module_identity")

    def test_workflow_keeps_existing_mode_default_and_isolates_read_only_path(self) -> None:
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/platform-production-diagnostics.yml").read_text(encoding="utf-8")
        self.assertIn("default: existing", workflow)
        self.assertIn("if: ${{ inputs.mode != 'capture-probe' }}", workflow)
        self.assertIn("if: ${{ inputs.mode == 'capture-probe' }}", workflow)
        probe_path = workflow.split("      - name: Stage read-only probe in a private task directory", 1)[1].split(
            "      - name: Remove production SSH material", 1
        )[0]
        self.assertIn("platform_release_lock_open", probe_path)
        self.assertIn("platform_release_lock_close", probe_path)
        self.assertIn("platform_release_capture_probe.py", workflow)
        self.assertIn("runtime_expected_tree", workflow)
        self.assertIn('set(observation) != {"command", "unit", "result", "returncode", "state"}', workflow)
        self.assertIn('result_class == "unsupported_state"', workflow)
        self.assertIn('result_class == "malformed_output"', workflow)
        encrypt_step = workflow.split(
            "      - name: Encrypt private read-only preflight failure context", 1
        )[1].split("\n      - name: Upload encrypted runtime failure context", 1)[0]
        self.assertIn('if [[ ! -s "$remote_error" ]]; then exit 0; fi', encrypt_step)
        encrypt_script = textwrap.dedent(encrypt_step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            remote_error = runner_temp / "platform-production-capture-probe-error.log"
            github_output = root / "github-output"
            for payload, expected_rc in ((b"", 0), (b"ordinary ssh diagnostic without private marker\n", 2)):
                with self.subTest(remote_error_size=len(payload)):
                    github_output.unlink(missing_ok=True)
                    remote_error.write_bytes(payload)
                    remote_error.chmod(0o600)
                    result = subprocess.run(
                        ["bash", "-c", encrypt_script],
                        capture_output=True,
                        text=True,
                        check=False,
                        env={
                            **os.environ,
                            "RUNNER_TEMP": str(runner_temp),
                            "GITHUB_OUTPUT": str(github_output),
                            "GITHUB_RUN_ID": "12345",
                            "GITHUB_RUN_ATTEMPT": "1",
                            "GITHUB_SHA": "a" * 40,
                            "TARGET_SHA": "a" * 40,
                            "RECIPIENT_CERTIFICATE_PATH": str(root / "unused-recipient.pem"),
                        },
                    )
                    self.assertEqual(result.returncode, expected_rc, result.stderr)
                    self.assertEqual(
                        github_output.read_text(encoding="ascii"),
                        "private_failure_ready=false\n",
                    )
                    self.assertFalse((runner_temp / "platform-release-runtime-failure").exists())
        self._assert_probe_validator_rejects_inconsistent_systemd_observation(workflow)
        for forbidden in (
            "home_content.refresh_home_content",
            "capture_transaction",
            "_write_receipt",
            "systemctl start",
            "systemctl stop",
            "systemctl restart",
            "platform_release_lock_exec.sh",
        ):
            self.assertNotIn(forbidden, probe_path)
        self._assert_capture_probe_stage_feeds_heredoc_to_ssh_before_copy()
        self._assert_remote_cleanup_failure_still_removes_local_ssh_material()

    def _assert_probe_validator_rejects_inconsistent_systemd_observation(self, workflow: str) -> None:
        validator = workflow.split(
            '          /usr/bin/python3 - "$remote_log" "$remote_status" <<\'PY\'\n', 1
        )[1].split("\n          PY\n", 1)[0]
        validator = textwrap.dedent(validator)
        base = {
            "schema": 1,
            "kind": "release_capture_probe",
            "status": "failed",
            "failed_check": "unit_active_deadlock-maintenance_service",
            "error_class": "StateError",
            "health": {"api_live": True, "api_ready": True, "web_local": True, "public": True},
        }
        cases = (
            ({"command": "is-active", "unit": "deadlock-maintenance.service", "result": "status_mismatch", "returncode": 3, "state": "active"}, True, "StateError"),
            ({"command": "is-active", "unit": "deadlock-maintenance.service", "result": "status_mismatch", "returncode": 0, "state": "active"}, False, "StateError"),
            ({"command": "is-active", "unit": "deadlock-maintenance.service", "result": "status_mismatch", "returncode": "unavailable", "state": "active"}, True, "StateError"),
            ({"command": "is-active", "unit": "deadlock-maintenance.service", "result": "unsupported_state", "returncode": 3, "state": "multiple"}, False, "StateError"),
            ({"command": "is-active", "unit": "deadlock-maintenance.service", "result": "status_mismatch", "returncode": 3, "state": "active"}, False, "exception"),
        )
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            for observation, accepted, error_class in cases:
                with self.subTest(observation=observation):
                    report_path.write_text(
                        json.dumps({**base, "error_class": error_class, "systemd_observation": observation}), encoding="ascii"
                    )
                    result = subprocess.run(
                        [sys.executable, "-c", validator, str(report_path), "1"],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    output = result.stdout.removeprefix("PRODUCTION_CAPTURE_PROBE ").strip()
                    parsed = json.loads(output)
                self.assertEqual(
                    parsed.get("failed_check") == "remote_or_transport",
                    not accepted,
                )
            with self.assertRaises(probe.ProbeFailure) as timeout_failure:
                probe._unit_snapshot_with_deadline(
                    SimpleNamespace(_unit_snapshot=lambda _overrides: probe.time.sleep(0.2)),
                    deadline=probe.time.monotonic() + 0.02,
                    result={},
                )
            timeout_report = {
                **base,
                "failed_check": timeout_failure.exception.check,
                "error_class": timeout_failure.exception.error_class,
            }
            report_path.write_text(json.dumps(timeout_report), encoding="ascii")
            result = subprocess.run(
                [sys.executable, "-c", validator, str(report_path), "1"],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(result.stdout.removeprefix("PRODUCTION_CAPTURE_PROBE ").strip())
            self.assertEqual(parsed["failed_check"], "unit_snapshot")
            self.assertEqual(parsed["error_class"], "timeout")
            failed_preflight = {
                "schema": 1,
                "kind": "release_capture_probe",
                "status": "failed",
                "failed_check": "nginx_preflight",
                "error_class": "child_failure",
                "health": base["health"],
                "capture_predicate": "existing_receipt_valid",
                "receipt_present": True,
                "current_bound": True,
                "previous_bound": True,
                "runtime_target": "gha-123-1-abcdef012345",
                "runtime_target_source": "a" * 40,
                "runtime_target_helper_sha256": "b" * 64,
                "service_active_count": 13,
                "service_enabled_count": 12,
                "runtime_payload_verify": "passed",
                "runtime_payload_verify_returncode": 0,
                "runtime_expected_tree": "passed",
                "runtime_expected_tree_returncode": 0,
                "nginx_preflight": "failed",
                "nginx_preflight_returncode": 17,
            }
            report_path.write_text(json.dumps(failed_preflight), encoding="ascii")
            result = subprocess.run(
                [sys.executable, "-c", validator, str(report_path), "1"],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(result.stdout.removeprefix("PRODUCTION_CAPTURE_PROBE ").strip())
            self.assertEqual(parsed["failed_check"], "nginx_preflight")
            self.assertEqual(parsed["nginx_preflight"], "failed")
            self.assertEqual(parsed["nginx_preflight_returncode"], 17)
            failed_preflight["raw_stderr"] = "private command output"
            report_path.write_text(json.dumps(failed_preflight), encoding="ascii")
            result = subprocess.run(
                [sys.executable, "-c", validator, str(report_path), "1"],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(result.stdout.removeprefix("PRODUCTION_CAPTURE_PROBE ").strip())
            self.assertEqual(parsed["failed_check"], "remote_or_transport")
            successful_probe = {
                "schema": 1,
                "kind": "release_capture_probe",
                "status": "passed",
                "health": base["health"],
                "capture_predicate": "existing_receipt_valid",
                "receipt_present": True,
                "current_bound": True,
                "previous_bound": True,
                "service_active_count": 13,
                "service_enabled_count": 12,
                "runtime_target": "gha-123-1-abcdef012345",
                "runtime_target_source": "a" * 40,
                "runtime_target_helper_sha256": "b" * 64,
                "runtime_payload_verify": "passed",
                "runtime_payload_verify_returncode": 0,
                "runtime_expected_tree": "passed",
                "runtime_expected_tree_returncode": 0,
                "nginx_preflight": "passed",
                "nginx_preflight_returncode": 0,
            }
            report_path.write_text(json.dumps(successful_probe), encoding="ascii")
            result = subprocess.run(
                [sys.executable, "-c", validator, str(report_path), "0"],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(result.stdout.removeprefix("PRODUCTION_CAPTURE_PROBE ").strip())
            self.assertEqual(parsed["status"], "passed")
            self.assertEqual(parsed["runtime_expected_tree"], "passed")

    def _assert_capture_probe_stage_feeds_heredoc_to_ssh_before_copy(self) -> None:
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/platform-production-diagnostics.yml").read_text(encoding="utf-8")
        stage_step = workflow.split("      - name: Stage read-only probe in a private task directory", 1)[1].split(
            "      - name: Read-only systemd capture precondition probe", 1
        )[0]
        script = textwrap.dedent(stage_step.split("        run: |\n", 1)[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            ssh_calls = root / "ssh-calls.jsonl"
            scp_calls = root / "scp-calls.jsonl"
            ssh_stub = fake_bin / "ssh"
            ssh_stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "command = sys.argv[-1]\n"
                "body = sys.stdin.read()\n"
                "with Path(os.environ['FAKE_SSH_CALLS']).open('a', encoding='utf-8') as stream:\n"
                "    stream.write(json.dumps({'command': command, 'body': body}) + '\\n')\n"
                "if command.startswith('bash -s -- '):\n"
                "    if 'probe_dir=\"/run/oldsparky-capture-probe-$run_id-$run_attempt\"' not in body or 'mkdir -m 0700' not in body:\n"
                "        raise SystemExit(42)\n"
                "    print('2049:123')\n",
                encoding="utf-8",
            )
            ssh_stub.chmod(0o755)
            scp_stub = fake_bin / "scp"
            scp_stub.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "with Path(os.environ['FAKE_SCP_CALLS']).open('a', encoding='utf-8') as stream:\n"
                "    stream.write(json.dumps(sys.argv[1:]) + '\\n')\n",
                encoding="utf-8",
            )
            scp_stub.chmod(0o755)
            github_env = root / "github-env"
            github_env.touch()
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", script],
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
                    "GITHUB_RUN_ID": "12345",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_ENV": str(github_env),
                    "GITHUB_WORKSPACE": str(Path(__file__).resolve().parents[2]),
                    "SSH_DIR": str(root / "ssh"),
                    "PROD_SSH_HOST": "host.invalid",
                    "PROD_SSH_USER": "operator",
                    "FAKE_SSH_CALLS": str(ssh_calls),
                    "FAKE_SCP_CALLS": str(scp_calls),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [json.loads(line) for line in ssh_calls.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["command"], "bash -s -- '12345' '1'")
            self.assertIn("mkdir -m 0700 -- \"$probe_dir\"", calls[0]["body"])
            self.assertEqual(calls[1]["command"], "chmod 0600 -- '/run/oldsparky-capture-probe-12345-1/probe.py' '/run/oldsparky-capture-probe-12345-1/platform_release_lock.sh'")
            self.assertEqual(calls[1]["body"], "")
            copy_calls = [json.loads(line) for line in scp_calls.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(copy_calls), 2)
            self.assertEqual(
                copy_calls[0][-1],
                "operator@host.invalid:/run/oldsparky-capture-probe-12345-1/probe.py",
            )
            self.assertEqual(
                copy_calls[1][-1],
                "operator@host.invalid:/run/oldsparky-capture-probe-12345-1/platform_release_lock.sh",
            )
            self.assertIn("CAPTURE_PROBE_DIR_ID=2049:123", github_env.read_text(encoding="utf-8"))
        capture_step = workflow.split("      - name: Read-only systemd capture precondition probe", 1)[1].split(
            "      - name: Validate structured production capture report", 1
        )[0]
        self.assertIn("bash -c 'set -euo pipefail; lock=", capture_step)
        self.assertIn("/usr/bin/sha256sum -- \\\"\\$lock\\\"", capture_step)
        self.assertIn('exec bash \\\"\\$lock\\\" --run /usr/bin/bash -s -- \\\"\\$@\\\"', capture_step)
        self.assertIn("timeout --signal=TERM --kill-after=30s 560s", capture_step)
        self.assertNotIn("timeout --foreground", capture_step)
        capture_script = textwrap.dedent(capture_step.split("        run: |\n", 1)[1])
        syntax = subprocess.run(["bash", "-n"], input=capture_script, text=True, capture_output=True, check=False)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        self.assertIn("timeout-minutes: 15", workflow)

    def test_availability_probe_is_fixed_read_only_get_without_body_reads(self) -> None:
        class Response(BytesIO):
            status = 200

            def read(self, *args, **kwargs):
                raise AssertionError("availability probe must not read response bodies")

        class Opener:
            request = None
            timeout = None

            def open(self, request, timeout):
                self.request = request
                self.timeout = timeout
                return Response(b"must not be read")

        opener = Opener()
        result = availability_probe._probe("/api/v1/content/patch-index", opener)
        self.assertEqual(opener.request.full_url, "https://old-sparky.com/api/v1/content/patch-index")
        self.assertEqual(opener.request.get_method(), "GET")
        self.assertEqual(opener.timeout, availability_probe.REQUEST_TIMEOUT_SECONDS)
        self.assertEqual(result["outcome"], "http_success")
        self.assertEqual(result["http_status"], 200)
        self.assertNotIn("body", result)

    def test_release_timing_sidecar_exports_source_bound_partial_phase(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            shared = Path(directory) / "shared"
            shared.mkdir(mode=0o700)
            state = shared / ".release-timing-gha-12345-1-aaaaaaaaaaaa.json"
            identity = {
                "run_id": "12345", "run_attempt": "1", "source_sha": "a" * 40,
                "release_slug": "gha-12345-1-aaaaaaaaaaaa",
            }
            real_lstat = Path.lstat

            def root_owned_lstat(path: Path):
                info = real_lstat(path)
                if path in {shared, state}:
                    return SimpleNamespace(
                        st_mode=info.st_mode,
                        st_uid=0,
                        st_gid=0,
                        st_nlink=info.st_nlink,
                        st_size=info.st_size,
                    )
                return info

            # The production sidecar is root-owned. Backend DB-free contours
            # run unprivileged, so model the trusted host ownership at this
            # filesystem boundary while retaining real modes, links and bytes.
            with patch.object(Path, "lstat", root_owned_lstat):
                release_timing.init(SimpleNamespace(state=str(state), **identity))
                release_timing.record(SimpleNamespace(
                    state=str(state), phase="quiesce", edge="start", operation_id="b" * 32,
                    **identity,
                ))
                release_timing.record(SimpleNamespace(
                    state=str(state), phase="pointer_activation", edge="end",
                    operation_id="b" * 32, **identity,
                ))
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    release_timing.export(SimpleNamespace(
                        state=str(state), outcome="failed", **identity,
                    ))
            marker = stdout.getvalue().strip()
            self.assertTrue(marker.startswith("RELEASE_PHASE_TIMING schema=1 payload_b64="))
            self.assertFalse(state.exists())
            payload = json.loads(base64.b64decode(marker.split("payload_b64=", 1)[1]))
            self.assertEqual(payload["source_sha"], identity["source_sha"])
            self.assertEqual(payload["operation_id"], "b" * 32)
            self.assertEqual(payload["outcome"], "failed")
            self.assertEqual(payload["phase_status"], "partial")
            self.assertIsNone(payload["phases"]["quiesce"]["end_at"])
            self.assertNotIn("pointer_activation", payload["phases"])
            availability = Path(directory) / "availability.json"
            phase_marker = Path(directory) / "phase-marker.txt"
            report = Path(directory) / "report.json"
            phase_marker.write_text(marker + "\n", encoding="ascii")
            samples = [
                {
                    "sequence": 0, "endpoint_name": name, "observed_at": "2026-01-01T00:00:00Z",
                    "elapsed_ms": 15, "endpoint": endpoint, "outcome": "http_success",
                    "http_status": 200, "latency_ms": 5,
                }
                for name, endpoint in availability_probe.ENDPOINTS
            ]
            availability_probe._write_snapshot(availability, {
                "schema": 1, "status": "complete", "origin": availability_probe.ORIGIN,
                **identity, "started_at": "2026-01-01T00:00:00Z", "samples": samples,
                "finished_at": "2026-01-01T00:00:01Z", "elapsed_ms": 1000,
            })
            self.assertEqual(availability_probe.collect(SimpleNamespace(
                availability=str(availability), phase_marker=str(phase_marker), output=str(report),
                **identity,
            )), 0)
            report_value = json.loads(report.read_text(encoding="ascii"))
            self.assertEqual(report_value["source_sha"], identity["source_sha"])
            self.assertEqual(report_value["release_slug"], identity["release_slug"])
            self.assertEqual(report_value["external_availability"]["status"], "observed")
            self.assertEqual(len(report_value["external_availability"]["samples"]), 2)
            self.assertEqual(report_value["release_phases"]["operation_id"], "b" * 32)
            self.assertEqual(report_value["release_phases"]["phase_status"], "partial")

        # Execute the production pointer-transition block itself. A healthy
        # two-pointer upgrade must close the phase only after the durable
        # pointers-switched boundary; a failed transition remains partial.
        deploy_path = Path(__file__).resolve().parents[1] / "tools/platform_release_deploy.sh"
        deploy_source = deploy_path.read_text(encoding="utf-8")
        pointer_start = '\nphase="$(transaction_phase)"\n'
        pointer_end = '\nif [[ "$phase" == "activation-pending" ]]; then'
        self.assertEqual(deploy_source.count(pointer_start), 1)
        self.assertEqual(deploy_source.count(pointer_end), 1)
        pointer_start_index = deploy_source.index(pointer_start)
        pointer_end_index = deploy_source.index(pointer_end, pointer_start_index)
        pointer_block = deploy_source[pointer_start_index + 1 : pointer_end_index]
        self.assertTrue(
            pointer_block.startswith(
                'phase="$(transaction_phase)"\n'
                'if [[ "$phase" == "migration-applied" || "$phase" == "previous-switched" \\\n'
                '  || "$phase" == "current-switched" || "$phase" == "pointers-switched" ]]; then'
            )
        )
        self.assertEqual(pointer_block.count("timing_record pointer_activation start"), 1)
        self.assertEqual(pointer_block.count("timing_record pointer_activation end"), 1)
        shell_fixture = textwrap.dedent("""\
            set -euo pipefail
            phase=migration-applied
            transaction_phase() { printf '%s\\n' "$phase"; }
            set_phase() {
              [[ "$phase" == "$1" ]] || return 1
              [[ "${FAIL_TO:-}" != "$2" ]] || return 1
              phase="$2"
            }
            timing_record() { printf '%s %s\\n' "$1" "$2"; }
        """) + pointer_block + '\nprintf \'FINAL %s\\n\' "$phase"\n'
        with tempfile.TemporaryDirectory() as directory:
            fixture_shared = Path(directory) / "shared"
            fixture_shared.mkdir(mode=0o700)
            fixture_state = fixture_shared / f".release-timing-{identity['release_slug']}.json"
            fixture_real_lstat = Path.lstat

            def fixture_root_owned_lstat(path: Path):
                info = fixture_real_lstat(path)
                if path in {fixture_shared, fixture_state}:
                    return SimpleNamespace(
                        st_mode=info.st_mode,
                        st_uid=0,
                        st_gid=0,
                        st_nlink=info.st_nlink,
                        st_size=info.st_size,
                    )
                return info

            transaction_tool = Path(directory) / "transaction-tool.py"
            transaction_tool.write_text(
                "#!/usr/bin/python3\nraise SystemExit(0)\n", encoding="utf-8"
            )

            def run_pointer_fixture(fail_to: str = "") -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", "-c", shell_fixture],
                    env={
                        **os.environ,
                        "TRANSACTION_TOOL": str(transaction_tool),
                        "TRANSACTION_STATE": str(Path(directory) / "transaction.json"),
                        "CURRENT_BEFORE": "/releases/old",
                        "CANDIDATE": "/releases/candidate",
                        "FAIL_TO": fail_to,
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )

            healthy = run_pointer_fixture()
            self.assertEqual(healthy.returncode, 0, healthy.stderr)
            self.assertEqual(
                healthy.stdout.splitlines(),
                ["pointer_activation start", "pointer_activation end", "FINAL activation-pending"],
            )
            interrupted = run_pointer_fixture("current-switched")
            self.assertEqual(interrupted.returncode, 1, interrupted.stderr)
            self.assertEqual(interrupted.stdout.splitlines(), ["pointer_activation start"])

            # Feed both real shell outcomes through the source-bound sidecar:
            # successful pointer activation is complete; a failed transition
            # remains partial and has no fabricated end timestamp.
            with patch.object(Path, "lstat", fixture_root_owned_lstat):
                for result, expected_status in (
                    (healthy, "complete"),
                    (interrupted, "partial"),
                ):
                    release_timing.init(SimpleNamespace(state=str(fixture_state), **identity))
                    for line in result.stdout.splitlines():
                        if line.startswith("pointer_activation "):
                            _, edge = line.split()
                            release_timing.record(SimpleNamespace(
                                state=str(fixture_state), phase="pointer_activation", edge=edge,
                                operation_id="c" * 32, **identity,
                            ))
                    marker_output = io.StringIO()
                    with redirect_stdout(marker_output):
                        release_timing.export(SimpleNamespace(
                            state=str(fixture_state), outcome="passed", **identity,
                        ))
                    timing_payload = json.loads(base64.b64decode(
                        marker_output.getvalue().strip().split("payload_b64=", 1)[1]
                    ))
                    self.assertEqual(timing_payload["phase_status"], expected_status)
                    pointer_phase = timing_payload["phases"]["pointer_activation"]
                    if expected_status == "complete":
                        self.assertIsNotNone(pointer_phase["end_at"])
                    else:
                        self.assertIsNone(pointer_phase["end_at"])

        # Exercise the deployed workflow's actual source staging, output bridge,
        # checkout cleanup, consumer guard, collection and private cleanup. The
        # fixture is a local Git repository; no Actions, network or SSH services
        # are simulated or contacted.
        repo_root = Path(__file__).resolve().parents[2]
        workflow = (repo_root / ".github/workflows/platform-production-deploy.yml").read_text(
            encoding="utf-8"
        )

        def step_script(name: str) -> str:
            step_start = workflow.rindex(f"      - name: {name}\n")
            run_start = workflow.index("        run: |\n", step_start) + len("        run: |\n")
            next_step = workflow.find("\n      - name: ", run_start)
            if next_step < 0:
                next_step = len(workflow)
            return textwrap.dedent(workflow[run_start:next_step])

        production_match = re.search(
            r"^  production:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(production_match)
        production_job = production_match.group("body")
        job_env_match = re.search(
            r"^    env:\n(?P<env>(?:      [A-Z][A-Z0-9_]*:.*\n)+)",
            production_job,
            re.MULTILINE,
        )
        job_env = set(
            re.findall(r"^      ([A-Z][A-Z0-9_]*):", job_env_match.group("env"), re.MULTILINE)
        ) if job_env_match else set()
        runner_environment = {
            "BASH_REMATCH", "CI", "EPOCHSECONDS", "HOME", "IFS", "OPTIND",
            "PATH", "PWD", "SECONDS", "SHELL", "TEMP", "TMP", "TMPDIR", "USER",
        }
        github_environment = set()
        for match in re.finditer(
            r"^      - name: (?P<name>[^\n]+)\n(?P<body>.*?)(?=^      - name: |\Z)",
            production_job,
            re.MULTILINE | re.DOTALL,
        ):
            step_name = match.group("name")
            step_body = match.group("body")
            run_match = re.search(
                r"^        run: \|\n(?P<run>(?:          .*\n|\n)*)",
                step_body,
                re.MULTILINE,
            )
            if run_match is None:
                continue
            shell = textwrap.dedent(run_match.group("run"))
            step_env_match = re.search(
                r"^        env:\n(?P<env>(?:          [A-Z][A-Z0-9_]*:.*\n)+)",
                step_body,
                re.MULTILINE,
            )
            step_env = set(
                re.findall(
                    r"^          ([A-Z][A-Z0-9_]*):",
                    step_env_match.group("env"),
                    re.MULTILINE,
                )
            ) if step_env_match else set()
            shell_for_scan = re.sub(
                r"<<'(?P<tag>[A-Za-z_][A-Za-z0-9_]*)'\n.*?^\s*(?P=tag)\s*$",
                "",
                shell,
                flags=re.MULTILINE | re.DOTALL,
            )
            assigned = set(
                re.findall(
                    r"^\s*(?:export\s+|readonly\s+|local\s+|declare\s+)?"
                    r"([A-Z][A-Z0-9_]*)=",
                    shell_for_scan,
                    re.MULTILINE,
                )
            )
            assigned.update(
                re.findall(r"^\s*read(?:\s+-[A-Za-z]+)*\s+([A-Z][A-Z0-9_]*)", shell_for_scan, re.MULTILINE)
            )
            references = {
                variable
                for brace, plain in re.findall(
                    r"\$(?:\{([A-Z][A-Z0-9_]*)|([A-Z][A-Z0-9_]*))",
                    shell_for_scan,
                )
                for variable in (brace or plain,)
            }
            available = job_env | step_env | github_environment | runner_environment | assigned
            unresolved = sorted(
                variable
                for variable in references
                if variable not in available
                and not variable.startswith(("GITHUB_", "RUNNER_"))
            )
            self.assertEqual(unresolved, [], f"unbound shell variables in {step_name}")
            if "$GITHUB_ENV" in shell:
                for line in shell.splitlines():
                    if "printf" in line or "echo" in line:
                        github_environment.update(re.findall(r"['\"]([A-Z][A-Z0-9_]*)=", line))
            for tool_ref in re.findall(
                r"(?:\$GITHUB_WORKSPACE/)?(platform/tools/[A-Za-z0-9_.-]+)",
                shell,
            ):
                self.assertTrue((repo_root / tool_ref).is_file(), f"missing {tool_ref} in {step_name}")

        stage_script = step_script("Stage exact-source release timing helper")
        trusted_cleanup_script = step_script("Remove trusted classifier validator")
        deploy_script = step_script("Run production preflight or deployment")
        assembly_script = step_script("Assemble source-bound release timing evidence")
        private_cleanup_script = step_script("Remove private release timing files")
        phase_capture_line = next(
            line.strip()
            for line in deploy_script.splitlines()
            if line.strip().startswith('grep -E \'^RELEASE_PHASE_TIMING schema=1 \'')
        )
        phase_capture_script = (
            'set -euo pipefail\n: > "$phase_marker"\n'
            'chmod 600 "$phase_marker"\n'
            + phase_capture_line + "\n"
        )
        guard_start = deploy_script.index('if [[ "$AVAILABILITY_HELPER_READY" == true')
        guard_end = deploy_script.index(" ]]; then", guard_start) + len(" ]]; then")
        consumer_guard = deploy_script[guard_start:guard_end]
        consumer_script = (
            "set -euo pipefail\n"
            'trusted_probe="$AVAILABILITY_HELPER_PATH"\n'
            + consumer_guard
            + "\n  printf 'consumer_guard=passed\\n'\n"
            + "else\n  printf 'consumer_guard=failed\\n'\n  exit 3\nfi\n"
        )
        self.assertIn(
            "AVAILABILITY_HELPER_READY: ${{ steps.stage_release_timing_helper.outputs.helper_ready }}",
            workflow,
        )
        self.assertIn(
            "AVAILABILITY_HELPER_SHA256: ${{ steps.stage_release_timing_helper.outputs.helper_sha256 }}",
            workflow,
        )
        activation_step_start = workflow.rindex(
            "      - name: Run production preflight or deployment\n"
        )
        activation_env_start = workflow.index("        env:\n", activation_step_start) + len(
            "        env:\n"
        )
        activation_run_start = workflow.index("        run: |\n", activation_env_start)
        activation_env = dict(
            re.findall(
                r"^          ([A-Z][A-Z0-9_]*): (.+)$",
                workflow[activation_env_start:activation_run_start],
                re.MULTILINE,
            )
        )
        self.assertEqual(
            activation_env["TRUSTED_SOURCE_SHA"],
            "${{ steps.trusted_classifier_default.outputs.sha }}",
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trusted_root = root / "trusted-classifier"
            trusted_root.mkdir(mode=0o700)
            helper_rel = Path("platform/tools/platform_release_availability_probe.py")
            trusted_helper = trusted_root / helper_rel
            trusted_helper.parent.mkdir(parents=True)
            trusted_helper.write_bytes(
                (repo_root / helper_rel).read_bytes()
            )
            subprocess.run(["git", "init", "--quiet", str(trusted_root)], check=True)
            subprocess.run(
                ["git", "-C", str(trusted_root), "add", str(helper_rel)],
                check=True,
            )
            subprocess.run(
                [
                    "git", "-C", str(trusted_root), "-c", "user.name=fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "--quiet",
                    "-m", "timing staging fixture",
                ],
                check=True,
            )
            trusted_sha = subprocess.run(
                ["git", "-C", str(trusted_root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            runner_temp = root / "runner-temp"
            runner_temp.mkdir(mode=0o700)
            output_file = root / "github-output"
            output_file.touch(mode=0o600)
            run_id = "12345"
            run_attempt = "1"
            slug = f"gha-{run_id}-{run_attempt}-{trusted_sha[:12]}"
            fixture_env = {
                key: value for key, value in os.environ.items()
                if not key.startswith(("GITHUB_", "ACTIONS_"))
            }
            stage_env = {
                **fixture_env,
                "GITHUB_WORKSPACE": str(root),
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(output_file),
                "GITHUB_RUN_ID": run_id,
                "GITHUB_RUN_ATTEMPT": run_attempt,
                "TRUSTED_SOURCE_SHA": trusted_sha,
            }

            def run_shell(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", "--noprofile", "--norc"],
                    input=script, capture_output=True, text=True, env=env,
                    cwd=repo_root, check=False,
                )

            staged = run_shell(stage_script, stage_env)
            self.assertEqual(staged.returncode, 0, staged.stderr)
            self.assertEqual(staged.stdout, "")
            self.assertEqual(staged.stderr, "")
            stage_outputs = {
                key: value
                for line in output_file.read_text(encoding="ascii").splitlines()
                for key, separator, value in [line.partition("=")]
                if separator
            }
            self.assertEqual(
                set(stage_outputs),
                {"helper_ready", "helper_path", "helper_sha256", "helper_source_sha", "helper_reason"},
            )
            helper_path = Path(stage_outputs["helper_path"])
            helper_dir = runner_temp / f"platform-release-observability-{run_id}-{run_attempt}"
            self.assertEqual(stage_outputs["helper_ready"], "true")
            self.assertEqual(stage_outputs["helper_reason"], "none")
            self.assertEqual(stage_outputs["helper_source_sha"], trusted_sha)
            self.assertEqual(helper_path, helper_dir / "platform_release_availability_probe.py")
            self.assertTrue(helper_path.is_file())
            self.assertFalse(helper_path.is_symlink())
            self.assertEqual(helper_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(helper_dir.stat().st_mode & 0o777, 0o700)
            helper_sha256 = hashlib.sha256(helper_path.read_bytes()).hexdigest()
            self.assertEqual(stage_outputs["helper_sha256"], helper_sha256)

            # Wrong-source input must remain a closed, non-ready outcome.
            negative_output = root / "github-output-negative"
            negative_output.touch(mode=0o600)
            negative_env = {
                **stage_env,
                "GITHUB_OUTPUT": str(negative_output),
                "GITHUB_RUN_ID": "12346",
                "TRUSTED_SOURCE_SHA": "0" * 40,
            }
            rejected = run_shell(stage_script, negative_env)
            self.assertEqual(rejected.returncode, 0, rejected.stderr)
            self.assertEqual(rejected.stderr, "")
            rejected_outputs = {
                key: value
                for line in negative_output.read_text(encoding="ascii").splitlines()
                for key, separator, value in [line.partition("=")]
                if separator
            }
            self.assertEqual(rejected_outputs["helper_ready"], "false")
            self.assertEqual(rejected_outputs["helper_reason"], "source_unavailable")
            self.assertEqual(rejected_outputs["helper_path"], "")
            self.assertFalse(
                (runner_temp / "platform-release-observability-12346-1").exists()
            )

            cleaned_checkout = run_shell(
                trusted_cleanup_script, {**stage_env, "GITHUB_WORKSPACE": str(root)}
            )
            self.assertEqual(cleaned_checkout.returncode, 0, cleaned_checkout.stderr)
            self.assertFalse(trusted_root.exists())
            self.assertTrue(helper_path.is_file())

            expression_values = {
                "${{ steps.trusted_classifier_default.outputs.sha }}": trusted_sha,
                "${{ steps.stage_release_timing_helper.outputs.helper_ready }}": stage_outputs[
                    "helper_ready"
                ],
                "${{ steps.stage_release_timing_helper.outputs.helper_path }}": stage_outputs[
                    "helper_path"
                ],
                "${{ steps.stage_release_timing_helper.outputs.helper_sha256 }}": stage_outputs[
                    "helper_sha256"
                ],
                "${{ steps.stage_release_timing_helper.outputs.helper_source_sha }}": stage_outputs[
                    "helper_source_sha"
                ],
            }
            consumer_env = {
                **stage_env,
                **{
                    key: expression_values[value]
                    for key, value in activation_env.items()
                    if value in expression_values
                },
            }
            self.assertTrue(
                {
                    "TRUSTED_SOURCE_SHA",
                    "AVAILABILITY_HELPER_READY",
                    "AVAILABILITY_HELPER_PATH",
                    "AVAILABILITY_HELPER_SHA256",
                    "AVAILABILITY_HELPER_SOURCE_SHA",
                }.issubset(consumer_env)
            )
            consumed = run_shell(consumer_script, consumer_env)
            self.assertEqual(consumed.returncode, 0, consumed.stderr)
            self.assertEqual(consumed.stdout, "consumer_guard=passed\n")

            availability_path = runner_temp / f"platform-release-availability-{run_id}-{run_attempt}.json"
            phase_path = runner_temp / f"platform-release-phase-{run_id}-{run_attempt}.txt"
            report_path = runner_temp / f"platform-release-timing-{run_id}-{run_attempt}.json"
            samples = [
                {
                    "sequence": 0, "endpoint_name": name, "observed_at": "2026-01-01T00:00:00Z",
                    "elapsed_ms": 15, "endpoint": endpoint, "outcome": "http_success",
                    "http_status": 200, "latency_ms": 5,
                }
                for name, endpoint in availability_probe.ENDPOINTS
            ]
            availability_probe._write_snapshot(availability_path, {
                "schema": 1, "status": "complete", "origin": availability_probe.ORIGIN,
                "run_id": run_id, "run_attempt": run_attempt, "source_sha": trusted_sha,
                "release_slug": slug, "started_at": "2026-01-01T00:00:00Z",
                "samples": samples, "finished_at": "2026-01-01T00:00:01Z", "elapsed_ms": 1000,
            })
            phase_payload = {
                "schema": 1, "run_id": run_id, "run_attempt": run_attempt,
                "source_sha": trusted_sha, "release_slug": slug,
                "operation_id": "c" * 32, "outcome": "passed", "phase_status": "complete",
                "phases": {
                    "quiesce": {
                        "start_at": "2026-01-01T00:00:00Z",
                        "end_at": "2026-01-01T00:00:01Z", "elapsed_ms": 1000,
                    },
                },
            }
            phase_path.write_text(
                "RELEASE_PHASE_TIMING schema=1 payload_b64="
                + base64.b64encode(json.dumps(phase_payload, separators=(",", ":")).encode("ascii")).decode("ascii")
                + "\n",
                encoding="ascii",
            )
            assembled = run_shell(
                assembly_script,
                {
                    **consumer_env,
                    "TARGET_SHA": trusted_sha,
                },
            )
            self.assertEqual(assembled.returncode, 0, assembled.stderr)
            report_value = json.loads(report_path.read_text(encoding="ascii"))
            self.assertEqual(report_value["source_sha"], trusted_sha)
            self.assertEqual(report_value["release_slug"], slug)
            self.assertEqual(report_value["external_availability"]["status"], "observed")
            self.assertEqual(len(report_value["external_availability"]["samples"]), 2)
            self.assertEqual(report_value["release_phases"]["operation_id"], "c" * 32)
            self.assertEqual(report_value["release_phases"]["phase_status"], "complete")

            cleaned_timing = run_shell(
                private_cleanup_script,
                {
                    **consumer_env,
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": run_attempt,
                    "HOST_TOOLS_SHA": trusted_sha,
                    "FRESHNESS_GUARD_READY": "false",
                    "FRESHNESS_GUARD_PATH": "",
                },
            )
            self.assertEqual(cleaned_timing.returncode, 0, cleaned_timing.stderr)
            self.assertFalse(helper_dir.exists())
            self.assertFalse(availability_path.exists())
            self.assertFalse(phase_path.exists())
            self.assertFalse(report_path.exists())

            # The same source-bound staging and collection flow is available
            # to every production job mode that can install a runtime. These
            # modes are test inputs only; no network probe is started.
            trusted_root.mkdir(mode=0o700)
            trusted_helper = trusted_root / helper_rel
            trusted_helper.parent.mkdir(parents=True)
            trusted_helper.write_bytes((repo_root / helper_rel).read_bytes())
            subprocess.run(["git", "init", "--quiet", str(trusted_root)], check=True)
            subprocess.run(["git", "-C", str(trusted_root), "add", str(helper_rel)], check=True)
            subprocess.run(
                [
                    "git", "-C", str(trusted_root), "-c", "user.name=fixture",
                    "-c", "user.email=fixture@example.invalid", "commit", "--quiet",
                    "-m", "timing mode staging fixture",
                ],
                check=True,
            )
            mode_trusted_sha = subprocess.run(
                ["git", "-C", str(trusted_root), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            for mode_index, mode in enumerate(
                ("deploy", "recovery-deploy", "baseline-reconcile"), start=1
            ):
                mode_run_id = str(12400 + mode_index)
                mode_slug = f"gha-{mode_run_id}-1-{mode_trusted_sha[:12]}"
                mode_temp = runner_temp / mode
                mode_temp.mkdir(mode=0o700)
                mode_output = root / f"github-output-{mode}"
                mode_output.touch(mode=0o600)
                mode_env = {
                    **fixture_env,
                    "GITHUB_WORKSPACE": str(root),
                    "RUNNER_TEMP": str(mode_temp),
                    "GITHUB_OUTPUT": str(mode_output),
                    "GITHUB_RUN_ID": mode_run_id,
                    "GITHUB_RUN_ATTEMPT": "1",
                    "TRUSTED_SOURCE_SHA": mode_trusted_sha,
                    "WORKFLOW_MODE": mode,
                    "HOST_TOOLS_SHA": mode_trusted_sha,
                    "FRESHNESS_GUARD_READY": "false",
                    "FRESHNESS_GUARD_PATH": "",
                }
                mode_stage = run_shell(stage_script, mode_env)
                self.assertEqual(mode_stage.returncode, 0, mode_stage.stderr)
                mode_outputs = {
                    key: value
                    for line in mode_output.read_text(encoding="ascii").splitlines()
                    for key, separator, value in [line.partition("=")]
                    if separator
                }
                self.assertEqual(mode_outputs["helper_ready"], "true", mode)
                mode_consumer_env = {
                    **mode_env,
                    "AVAILABILITY_HELPER_READY": mode_outputs["helper_ready"],
                    "AVAILABILITY_HELPER_PATH": mode_outputs["helper_path"],
                    "AVAILABILITY_HELPER_SHA256": mode_outputs["helper_sha256"],
                    "AVAILABILITY_HELPER_SOURCE_SHA": mode_outputs["helper_source_sha"],
                }
                mode_consumer = run_shell(consumer_script, mode_consumer_env)
                self.assertEqual(
                    mode_consumer.returncode, 0, f"{mode}: {mode_consumer.stderr}"
                )

                mode_availability = mode_temp / f"platform-release-availability-{mode_run_id}-1.json"
                mode_phase = mode_temp / f"platform-release-phase-{mode_run_id}-1.txt"
                mode_report = mode_temp / f"platform-release-timing-{mode_run_id}-1.json"
                mode_remote_log = mode_temp / f"platform-production-deploy-remote-{mode_run_id}.log"
                availability_probe._write_snapshot(mode_availability, {
                    "schema": 1, "status": "complete", "origin": availability_probe.ORIGIN,
                    "run_id": mode_run_id, "run_attempt": "1", "source_sha": mode_trusted_sha,
                    "release_slug": mode_slug, "started_at": "2026-01-01T00:00:00Z",
                    "samples": [
                        {
                            "sequence": 0, "endpoint_name": name,
                            "observed_at": "2026-01-01T00:00:00Z", "elapsed_ms": 15,
                            "endpoint": endpoint, "outcome": "http_success",
                            "http_status": 200, "latency_ms": 5,
                        }
                        for name, endpoint in availability_probe.ENDPOINTS
                    ],
                })
                mode_phase_payload = {
                    "schema": 1, "run_id": mode_run_id, "run_attempt": "1",
                    "source_sha": mode_trusted_sha, "release_slug": mode_slug,
                    "operation_id": "d" * 32, "outcome": "passed",
                    "phase_status": "complete",
                    "phases": {"quiesce": {
                        "start_at": "2026-01-01T00:00:00Z",
                        "end_at": "2026-01-01T00:00:01Z", "elapsed_ms": 1000,
                    }},
                }
                mode_phase_line = (
                    "RELEASE_PHASE_TIMING schema=1 payload_b64="
                    + base64.b64encode(
                        json.dumps(mode_phase_payload, separators=(",", ":")).encode("ascii")
                    ).decode("ascii")
                )
                mode_remote_log.write_text(
                    "RELEASE_DEPLOY schema=1 status=passed class=deployment\n"
                    + mode_phase_line + "\n",
                    encoding="ascii",
                )
                captured_phase = run_shell(
                    phase_capture_script,
                    {
                        **mode_env,
                        "remote_log": str(mode_remote_log),
                        "phase_marker": str(mode_phase),
                    },
                )
                self.assertEqual(
                    captured_phase.returncode, 0, f"{mode}: {captured_phase.stderr}"
                )
                self.assertEqual(mode_phase.read_text(encoding="ascii"), mode_phase_line + "\n")
                self.assertEqual(mode_phase.stat().st_mode & 0o777, 0o600)
                mode_assembled = run_shell(
                    assembly_script,
                    {
                        **mode_consumer_env,
                        "TARGET_SHA": mode_trusted_sha,
                    },
                )
                self.assertEqual(
                    mode_assembled.returncode, 0, f"{mode}: {mode_assembled.stderr}"
                )
                mode_report_value = json.loads(mode_report.read_text(encoding="ascii"))
                self.assertEqual(mode_report_value["run_id"], mode_run_id)
                self.assertEqual(mode_report_value["source_sha"], mode_trusted_sha)
                self.assertEqual(mode_report_value["external_availability"]["status"], "observed")
                self.assertEqual(mode_report_value["release_phases"]["operation_id"], "d" * 32)
                self.assertEqual(mode_report_value["release_phases"]["phase_status"], "complete")
                mode_cleaned = run_shell(
                    private_cleanup_script,
                    {
                        **mode_consumer_env,
                        "RUNNER_TEMP": str(mode_temp),
                        "GITHUB_RUN_ID": mode_run_id,
                        "GITHUB_RUN_ATTEMPT": "1",
                    },
                )
                self.assertEqual(
                    mode_cleaned.returncode, 0, f"{mode}: {mode_cleaned.stderr}"
                )
                self.assertFalse(mode_report.exists())

    def test_release_timing_collector_rejects_mismatched_probe_identity(self) -> None:
        identity = {
            "run_id": "12345", "run_attempt": "1", "source_sha": "a" * 40,
            "release_slug": "gha-12345-1-aaaaaaaaaaaa",
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            availability = root / "availability.json"
            availability_probe._write_snapshot(availability, {
                "schema": 1, "status": "complete", "origin": availability_probe.ORIGIN,
                **{**identity, "source_sha": "c" * 40}, "started_at": "2026-01-01T00:00:00Z",
                "samples": [], "finished_at": "2026-01-01T00:00:01Z", "elapsed_ms": 1000,
            })
            report = root / "report.json"
            phase_marker = root / "missing-marker"
            result = availability_probe.collect(SimpleNamespace(
                availability=str(availability), phase_marker=str(phase_marker), output=str(report),
                **identity,
            ))
            self.assertEqual(result, 0)
            value = json.loads(report.read_text(encoding="ascii"))
            self.assertEqual(value["external_availability"], {
                "status": "unavailable", "reason": "missing_or_invalid",
            })
            self.assertEqual(value["release_phases"]["status"], "unavailable")

    def _assert_remote_cleanup_failure_still_removes_local_ssh_material(self) -> None:
        workflow = (Path(__file__).resolve().parents[2] / ".github/workflows/platform-production-diagnostics.yml").read_text(encoding="utf-8")
        cleanup_step = workflow.split("      - name: Remove production SSH material", 1)[1]
        script = textwrap.dedent(cleanup_step.split("        run: |\n", 1)[1]).replace("${{ inputs.mode }}", "capture-probe")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner_temp = root / "runner"
            ssh_dir = runner_temp / "platform-production-diagnostics-ssh"
            fake_bin = root / "bin"
            ssh_dir.mkdir(parents=True)
            fake_bin.mkdir()
            for name in ("id_ed25519", "known_hosts", "config"):
                (ssh_dir / name).write_text("fixture", encoding="ascii")
            ssh = fake_bin / "ssh"
            ssh.write_text("#!/bin/sh\nexit 42\n", encoding="ascii")
            ssh.chmod(0o700)
            github_env = root / "github-env"
            result = subprocess.run(
                ["bash", "-c", script],
                check=False,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_ENV": str(github_env),
                    "GITHUB_RUN_ID": "12345",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "SSH_DIR": str(ssh_dir),
                    "CAPTURE_PROBE_DIR_ID": "1:2",
                    "PROBE_SHA256": "a" * 64,
                    "PROD_SSH_HOST": "host.invalid",
                    "PROD_SSH_USER": "operator",
                },
            )
            self.assertEqual(result.returncode, 42, result.stderr)
            self.assertFalse(ssh_dir.exists())
            self.assertFalse((ssh_dir / "id_ed25519").exists())
            self.assertFalse((ssh_dir / "known_hosts").exists())
            self.assertFalse((ssh_dir / "config").exists())


if __name__ == "__main__":
    unittest.main()
