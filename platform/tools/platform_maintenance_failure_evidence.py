#!/usr/bin/env python3
"""Capture private bounded evidence for the owned maintenance unit.

The caller must hold the canonical platform release lock. Capture never
changes systemd or release state. Reset is a separate capability and accepts
only the exact immutable evidence digest emitted by capture.
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import stat
import subprocess
import sys
import time
from typing import Any


UNIT = "deadlock-maintenance.service"
TIMER = "deadlock-maintenance.timer"
PRODUCTION_APP_DIR = "/opt/oldsparky/platform"
P12_SOURCE_SHA = "58834e2eb0c37330e61b5fdab78aac9f7a1d539e"
P12_RELEASE_SLUG = "gha-49951423152-1-58834e2eb0c3"
P9_SOURCE_SHA = "7e8168244bda2cbe713f047c9b6273a0f47d8a8c"
P9_RELEASE_SLUG = "gha-49858464650-1-7e8168244bda"
P12_INSTALL_OPERATION_ID = "4dd02fa0361349498db4239059a2a7c6"
P12_SIDECAR_SHA256 = "7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487"
P12_SIDECAR_SIZE = 2821
P12_TIMER_HEADROOM_SECONDS = 600
P12_TIMER_FRAGMENT = Path("/etc/systemd/system/deadlock-maintenance.timer")
P12_TIMER_FRAGMENT_SHA256 = "defcfd78bfa93d4e56b0f60d3519b38916db08cba2ec99fb9ab277ab5c3a02f4"
P12_SERVICE_FRAGMENT = Path("/etc/systemd/system/deadlock-maintenance.service")
P12_SERVICE_FRAGMENT_SHA256 = "439559d2c504ef24f54965c6a1fec7a87bd2bc9c0f7a4bc7cbd8132cd9173d4b"
P12_UNIT_OWNER_UID = 0
P12_UNIT_OWNER_GID = 0
P12_TIMER_CONFIG_PROPERTIES = (
    "Id", "FragmentPath", "DropInPaths", "NeedDaemonReload", "LoadState", "ActiveState",
    "SubState", "Unit", "UnitFileState", "Persistent", "RandomizedDelayUSec", "AccuracyUSec",
    "TimersCalendar", "TimersMonotonic", "NextElapseUSecMonotonic",
)
P12_SERVICE_CONFIG_PROPERTIES = (
    "Id", "FragmentPath", "DropInPaths", "NeedDaemonReload", "LoadState",
    "UnitFileState", "ExecStart",
)
P12_SERVICE_EXEC_ARGV = (
    "/opt/oldsparky/platform/shared/venv/bin/python",
    "/opt/oldsparky/platform/current/tools/platform_storage_maintenance.py",
    "--apply", "--private-backup-diagnostics", "--scratch-backend", "disk_ext4_image_v1",
    "--protected-backup-manifest", "/opt/oldsparky/platform/shared/backup-retention/protected-dump-files.json",
    "--backup-keep", "1",
    "--protected-release", "gha-38000614899-1-7e5769ba3f85",
    "--protected-release", "gha-37760797674-1-80e457e57081",
    "--protected-release", "gha-38182702358-1-f1154c7dba4f",
    "--release-keep", "2", "--test-artifact-max-age-days", "7",
    "--screenshot-max-age-days", "30", "--failed-build-max-age-days", "1",
    "--minimum-free-gib", "5", "--maximum-used-percent", "90",
)
P12_FAILED_UNIT = {
    "ActiveState": "failed", "SubState": "failed", "Result": "exit-code",
    "ExecMainCode": "1", "ExecMainStatus": "1", "MainPID": "0",
    "UnitFileState": "static",
}
SYSTEMCTL = "/usr/bin/systemctl"
JOURNALCTL = "/usr/bin/journalctl"
SERVICE_PROPERTIES = (
    "ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus",
    "MainPID", "ExecMainPID", "InvocationID", "ControlGroup", "ExecMainStartTimestamp",
    "ExecMainExitTimestamp", "StateChangeTimestamp", "UnitFileState",
)
TIMER_PROPERTIES = (
    "ActiveState", "SubState", "Result", "StateChangeTimestamp",
    "UnitFileState",
)
SYSTEMD_PROPERTIES_BY_UNIT = {UNIT: SERVICE_PROPERTIES, TIMER: TIMER_PROPERTIES}
MAX_PRIVATE_COMMAND_OUTPUT = 4096
MAX_RECEIPT_BYTES = 64 * 1024
MAX_JOURNAL_BYTES = 128 * 1024
MAX_EVIDENCE_BYTES = 256 * 1024
MAX_PRIVATE_TEXT = 1024
HEX64 = re.compile(r"^[0-9a-f]{64}$")
INVOCATION_ID = re.compile(r"^[0-9a-f]{32}$")
SOURCE_SHA = re.compile(r"^[0-9a-f]{40,64}$")
UNIT_STATES = {"active", "inactive", "failed", "activating", "deactivating", "reloading", "maintenance", "unknown"}
SECRET_PATTERN = re.compile(
    r"(?i)\b(password|passwd|token|secret|authorization|cookie|api[_-]?key)\b"
    r"(\s*[:=]\s*|\s+)([^\s,;]+)"
)
BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")


class EvidenceError(ValueError):
    """A closed, non-sensitive evidence operation failure."""

    def __init__(self, message: str, *, private_cause: dict[str, Any] | None = None):
        super().__init__(message)
        self.private_cause = private_cause


_TRANSACTION_VALIDATOR = runpy.run_path(
    str(Path(__file__).resolve().with_name("platform_release_transaction.py"))
)
_SYSTEMD_RECEIPT_VALIDATOR = runpy.run_path(
    str(Path(__file__).resolve().with_name("platform_release_systemd_state.py"))
)


DIAGNOSTIC_CODES = {
    "transaction_receipt": "receipt_invalid",
    "transaction_context": "receipt_binding_mismatch",
    "host_identity": "host_identity_unavailable",
    "systemd_properties": "unit_properties_unavailable",
    "systemd_jobs": "jobs_unavailable_or_malformed",
    "cgroup": "cgroup_unavailable_or_malformed",
    "journal": "journal_unavailable_or_malformed",
    "evidence_write": "evidence_destination_invalid",
    "capture_guard": "capture_guard_failed",
}

RESET_DIAGNOSTIC_STAGES = {
    "helper_input",
    "evidence_validation",
    "release_validation",
    "timer_validation",
    "acknowledgement_validation",
    "acknowledgement_prepare",
    "reset_precondition",
    "acknowledgement_pending",
    "reset_command",
    "reset_postcondition",
    "acknowledgement_update",
    "timer_restore",
    "acknowledgement_complete",
}
RESET_DIAGNOSTIC_CODES = {
    "root_required",
    "evidence_path_invalid",
    "evidence_invalid",
    "release_state_changed",
    "receipt_state_changed",
    "transaction_state_changed",
    "candidate_identity_changed",
    "timer_state_changed",
    "timer_deadline_changed",
    "acknowledgement_invalid",
    "preconditions_changed",
    "unit_state_changed",
    "reset_outcome_uncertain",
    "reset_command_failed",
    "reset_postcondition_failed",
    "timer_restore_failed",
    "systemd_properties_unavailable",
    "systemd_jobs_unavailable",
    "cgroup_unavailable",
    "host_identity_unavailable",
    "io_error",
    "guard_failed",
}
RESET_STAGE_DEFAULT_CODES = {
    "helper_input": "evidence_path_invalid",
    "evidence_validation": "evidence_invalid",
    "release_validation": "release_state_changed",
    "timer_validation": "timer_state_changed",
    "acknowledgement_validation": "acknowledgement_invalid",
    "acknowledgement_prepare": "preconditions_changed",
    "reset_precondition": "preconditions_changed",
    "acknowledgement_pending": "acknowledgement_invalid",
    "reset_command": "reset_command_failed",
    "reset_postcondition": "reset_postcondition_failed",
    "acknowledgement_update": "acknowledgement_invalid",
    "timer_restore": "timer_restore_failed",
    "acknowledgement_complete": "acknowledgement_invalid",
}


def _reset_diagnostic_code(error: BaseException, stage: str) -> str:
    if isinstance(error, OSError):
        return "io_error"
    message = str(error)
    prefixes = (
        ("maintenance reset requires root", "root_required"),
        ("maintenance evidence path", "evidence_path_invalid"),
        ("maintenance evidence", "evidence_invalid"),
        ("fixed P12 maintenance evidence", "evidence_invalid"),
        ("ordinary maintenance evidence", "evidence_invalid"),
        ("release pointers", "release_state_changed"),
        ("release receipts", "receipt_state_changed"),
        ("release transaction", "transaction_state_changed"),
        ("fixed P12 release identity", "candidate_identity_changed"),
        ("release candidate source", "candidate_identity_changed"),
        ("fixed P12 maintenance timer deadline", "timer_deadline_changed"),
        ("fixed P12 maintenance timer", "timer_state_changed"),
        ("maintenance timer", "timer_state_changed"),
        ("maintenance acknowledgement", "acknowledgement_invalid"),
        ("completed maintenance acknowledgement", "acknowledgement_invalid"),
        ("maintenance reset preconditions", "preconditions_changed"),
        ("maintenance reset outcome", "reset_outcome_uncertain"),
        ("maintenance post-reset", "reset_postcondition_failed"),
        ("maintenance failed invocation", "unit_state_changed"),
        ("fixed maintenance reset", "reset_command_failed"),
        ("maintenance reset", "reset_postcondition_failed"),
        ("systemd properties", "systemd_properties_unavailable"),
        ("systemd jobs", "systemd_jobs_unavailable"),
        ("maintenance cgroup", "cgroup_unavailable"),
        ("production host", "host_identity_unavailable"),
    )
    for prefix, code in prefixes:
        if message.startswith(prefix):
            return code
    return RESET_STAGE_DEFAULT_CODES.get(stage, "guard_failed")


def _reset_diagnostic_marker(progress: dict[str, Any], error: BaseException) -> str:
    stage = progress.get("stage")
    if not isinstance(stage, str) or stage not in RESET_DIAGNOSTIC_STAGES:
        stage = "helper_input"
    code = _reset_diagnostic_code(error, stage)
    if code not in RESET_DIAGNOSTIC_CODES:
        code = "guard_failed"
    acknowledgement_may_exist = progress.get("acknowledgement_may_exist", "unknown")
    acknowledgement_write_started = progress.get("acknowledgement_write_started")
    reset_command_started = progress.get("reset_command_started")
    if type(acknowledgement_may_exist) is not bool and acknowledgement_may_exist != "unknown":
        acknowledgement_may_exist = "unknown"
    for name, value in (
        ("acknowledgement_write_started", acknowledgement_write_started),
        ("reset_command_started", reset_command_started),
    ):
        if type(value) is not bool and value != "unknown":
            if name == "acknowledgement_write_started":
                acknowledgement_write_started = "unknown"
            else:
                reset_command_started = "unknown"
    return (
        "MAINTENANCE_RESET schema=1 status=diagnostic "
        f"stage={stage} error_code={code} "
        f"acknowledgement_may_exist={str(acknowledgement_may_exist).lower()} "
        f"acknowledgement_write_started={str(acknowledgement_write_started).lower()} "
        f"reset_command_started={str(reset_command_started).lower()} private=true"
    )


def _diagnostic_class(error: BaseException) -> tuple[str, str]:
    message = str(error)
    if message.startswith(("release receipt", "release operation receipt", "release transaction receipt", "release quiesce receipt")):
        return "transaction_receipt", DIAGNOSTIC_CODES["transaction_receipt"]
    if message.startswith("release transaction") or message.startswith("release pointer"):
        return "transaction_context", DIAGNOSTIC_CODES["transaction_context"]
    if message.startswith("production host"):
        return "host_identity", DIAGNOSTIC_CODES["host_identity"]
    if message.startswith("systemd properties"):
        return "systemd_properties", DIAGNOSTIC_CODES["systemd_properties"]
    if message.startswith("systemd jobs"):
        return "systemd_jobs", DIAGNOSTIC_CODES["systemd_jobs"]
    if message.startswith("maintenance cgroup"):
        return "cgroup", DIAGNOSTIC_CODES["cgroup"]
    if message.startswith("maintenance journal"):
        return "journal", DIAGNOSTIC_CODES["journal"]
    if message.startswith("maintenance evidence"):
        return "evidence_write", DIAGNOSTIC_CODES["evidence_write"]
    return "capture_guard", DIAGNOSTIC_CODES["capture_guard"]


def _diagnostic_payload(args: argparse.Namespace, error: BaseException) -> dict[str, Any]:
    stage, code = _diagnostic_class(error)
    return {
        "schema": 1,
        "kind": "maintenance_failure_diagnostic",
        "source_sha": args.source_sha,
        "bundle_sha256": args.bundle_sha,
        "capture_run_id": args.capture_run_id,
        "capture_run_attempt": args.capture_run_attempt,
        "security_run_id": args.security_run_id,
        "security_run_attempt": args.security_run_attempt,
        "captured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stage": stage,
        "error_code": code,
        "private_cause": (
            error.private_cause
            if isinstance(error, EvidenceError) and error.private_cause
            else _fallback_private_cause(error, getter=stage)
        ),
    }


def _bounded_command_output(value: bytes | None) -> tuple[str, bool]:
    raw = value if isinstance(value, bytes) else b""
    bounded = raw[:MAX_PRIVATE_COMMAND_OUTPUT]
    return base64.b64encode(bounded).decode("ascii"), len(raw) > len(bounded)


def _private_cause(
    *, command: str, getter: str, reason: str, error_message: str,
    exception_class: str = "EvidenceError", unit: str = "none",
    cause: BaseException | None = None,
    returncode: int | None = None, missing: list[str] | None = None,
    extra: list[str] | None = None, stdout: bytes | None = None,
    stderr: bytes | None = None,
) -> dict[str, Any]:
    stdout_b64, stdout_truncated = _bounded_command_output(stdout)
    stderr_b64, stderr_truncated = _bounded_command_output(stderr)
    return {
        "command": command,
        "getter": getter,
        "unit": unit,
        "reason": reason,
        "error_message": str(error_message)[:MAX_PRIVATE_TEXT],
        "exception_class": str(exception_class)[:80],
        "cause_class": type(cause).__name__[:80] if cause is not None else None,
        "cause_message": str(cause)[:MAX_PRIVATE_TEXT] if cause is not None else None,
        "returncode": returncode if type(returncode) is int and -255 <= returncode <= 255 else None,
        "missing_fields": sorted(missing or [])[:32],
        "extra_fields": sorted(extra or [])[:32],
        "stdout_b64": stdout_b64,
        "stdout_truncated": stdout_truncated,
        "stderr_b64": stderr_b64,
        "stderr_truncated": stderr_truncated,
    }


def _fallback_private_cause(error: BaseException, *, getter: str) -> dict[str, Any]:
    return _private_cause(
        command="none", getter=getter, reason="exception",
        error_message=str(error) or type(error).__name__,
        exception_class=type(error).__name__, cause=error.__cause__,
    )


def _systemd_cause(
    *, unit: str, reason: str, error_message: str | None = None,
    returncode: int | None = None, exception_class: str | None = None,
    missing: list[str] | None = None, extra: list[str] | None = None,
    stdout: bytes | None = None, stderr: bytes | None = None,
) -> dict[str, Any]:
    messages = {
        "command_error": "systemd properties command failed",
        "output_too_large": "systemd properties output exceeded its bound",
        "nonzero_exit": "systemd properties could not be read",
        "invalid_utf8": "systemd properties are malformed",
        "malformed_output": "systemd properties are malformed",
        "missing_properties": "systemd properties are incomplete",
    }
    return _private_cause(
        command="systemctl_show", getter="systemd_properties",
        unit="service" if unit == UNIT else "timer", reason=reason,
        error_message=error_message or messages[reason],
        exception_class=exception_class or ("UnicodeDecodeError" if reason == "invalid_utf8" else "EvidenceError"),
        returncode=returncode, missing=missing, extra=extra,
        stdout=stdout, stderr=stderr,
    )


def _command_cause(
    *, command: str, getter: str, reason: str, message: str,
    result: subprocess.CompletedProcess[bytes] | None = None,
    exception_class: str = "EvidenceError", unit: str = "none",
    missing: list[str] | None = None, extra: list[str] | None = None,
    cause: BaseException | None = None,
) -> dict[str, Any]:
    return _private_cause(
        command=command, getter=getter, unit=unit, reason=reason,
        error_message=message, exception_class=exception_class, cause=cause,
        returncode=result.returncode if result is not None else None,
        stdout=result.stdout if result is not None else None,
        stderr=result.stderr if result is not None else None,
        missing=missing, extra=extra,
    )


def _argv_identity(argv: list[str]) -> tuple[str, str, str]:
    if len(argv) >= 3 and argv[:2] == [SYSTEMCTL, "show"] and argv[2] in SYSTEMD_PROPERTIES_BY_UNIT:
        return "systemctl_show", "systemd_properties", "service" if argv[2] == UNIT else "timer"
    if argv == [SYSTEMCTL, "list-jobs", "--no-pager", "--all"]:
        return "systemctl_list_jobs", "systemd_jobs", "none"
    if argv == [SYSTEMCTL, "show", TIMER, "--no-pager", "--property=NextElapseUSecRealtime"]:
        return "systemctl_timer_schedule", "timer_schedule", "timer"
    if argv == [JOURNALCTL, "--unit", UNIT, "--lines=100", "--output=json", "--no-pager", "--quiet", "--since=-24 hours"]:
        return "journalctl_unit", "journal", "service"
    if argv in ([SYSTEMCTL, "stop", TIMER], [SYSTEMCTL, "start", TIMER]):
        return "systemctl_timer_state", "reset", "timer"
    if argv == [SYSTEMCTL, "reset-failed", UNIT]:
        return "systemctl_reset_failed", "reset", "service"
    return "none", "capture_guard", "none"


def _run(
    argv: list[str], *, maximum: int = MAX_JOURNAL_BYTES,
) -> subprocess.CompletedProcess[bytes]:
    command, getter, command_unit = _argv_identity(argv)
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=15,
            env={"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        stdout = exc.stdout if isinstance(exc.stdout, bytes) else None
        stderr = exc.stderr if isinstance(exc.stderr, bytes) else None
        message = {
            "systemctl_show": "systemd properties command failed",
            "systemctl_list_jobs": "systemd jobs command failed",
            "journalctl_unit": "maintenance journal command failed",
            "systemctl_timer_schedule": "maintenance timer schedule command failed",
        }.get(command, "fixed evidence command failed")
        cause = _private_cause(
            command=command, getter=getter, unit=command_unit,
            reason="command_error", error_message=str(exc) or message,
            exception_class="TimeoutExpired" if isinstance(exc, subprocess.TimeoutExpired) else "OSError",
            cause=exc, stdout=stdout, stderr=stderr,
        )
        raise EvidenceError(message, private_cause=cause) from exc
    if len(result.stdout) > maximum:
        message = {
            "systemctl_show": "systemd properties output exceeded its bound",
            "systemctl_list_jobs": "systemd jobs output exceeded its bound",
            "journalctl_unit": "maintenance journal output exceeded its bound",
            "systemctl_timer_schedule": "maintenance timer schedule output exceeded its bound",
        }.get(command, "fixed evidence command output exceeded its bound")
        cause = _private_cause(
            command=command, getter=getter, unit=command_unit,
            reason="output_too_large", error_message=message,
            returncode=result.returncode, stdout=result.stdout, stderr=result.stderr,
        )
        raise EvidenceError(message, private_cause=cause)
    return result


def _strict_json(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError, EvidenceError) as exc:
        raise EvidenceError(f"{label} is invalid") from exc
    if not isinstance(value, dict):
        raise EvidenceError(f"{label} is invalid")
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise EvidenceError("evidence JSON has duplicate keys")
        value[key] = item
    return value


def _read_receipt(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        raise EvidenceError("release receipt is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) & 0o077
        or metadata.st_size > MAX_RECEIPT_BYTES
    ):
        raise EvidenceError("release receipt metadata is unsafe")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise EvidenceError("release receipt cannot be opened") from exc
    try:
        opened = os.fstat(descriptor)
        if opened.st_dev != metadata.st_dev or opened.st_ino != metadata.st_ino or opened.st_nlink != 1:
            raise EvidenceError("release receipt changed while opening")
        chunks = bytearray()
        while len(chunks) <= MAX_RECEIPT_BYTES:
            chunk = os.read(descriptor, MAX_RECEIPT_BYTES + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        after = os.fstat(descriptor)
        if after.st_dev != opened.st_dev or after.st_ino != opened.st_ino or after.st_size != opened.st_size or len(chunks) != opened.st_size:
            raise EvidenceError("release receipt changed while reading")
        raw = bytes(chunks)
    except OSError as exc:
        raise EvidenceError("release receipt cannot be read") from exc
    finally:
        os.close(descriptor)
    return _strict_json(raw, label="release receipt"), hashlib.sha256(raw).hexdigest()


def _pointer(app_dir: Path, name: str) -> str | None:
    path = app_dir / name
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise EvidenceError("release pointer is unavailable") from exc
    if not stat.S_ISLNK(metadata.st_mode):
        raise EvidenceError("release pointer is not a symlink")
    if metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_nlink != 1:
        raise EvidenceError("release pointer metadata is unsafe")
    try:
        target = path.resolve(strict=True)
    except OSError as exc:
        raise EvidenceError("release pointer target is unavailable") from exc
    releases = (app_dir / "releases").resolve(strict=True)
    if target.parent != releases or not target.is_dir():
        raise EvidenceError("release pointer target is outside releases")
    return target.name


def _systemd_properties(unit: str) -> dict[str, str]:
    fields = SYSTEMD_PROPERTIES_BY_UNIT.get(unit)
    if fields is None:
        raise EvidenceError("systemd properties unit is not owned")
    result = _run(
        [SYSTEMCTL, "show", unit, "--no-pager", *(f"--property={field}" for field in fields)],
        maximum=16 * 1024,
    )
    if result.returncode != 0:
        raise EvidenceError(
            "systemd properties could not be read",
            private_cause=_systemd_cause(
                unit=unit, reason="nonzero_exit", returncode=result.returncode,
                stdout=result.stdout, stderr=result.stderr,
            ),
        )
    values: dict[str, str] = {}
    try:
        decoded = result.stdout.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise EvidenceError(
            "systemd properties are malformed",
            private_cause=_systemd_cause(
                unit=unit, reason="invalid_utf8", returncode=result.returncode,
                stdout=result.stdout, stderr=result.stderr,
            ),
        ) from None
    for line in decoded.splitlines():
        key, separator, value = line.partition("=")
        if not separator or key not in fields or key in values or "\x00" in value:
            raise EvidenceError(
                "systemd properties are malformed",
                private_cause=_systemd_cause(
                    unit=unit, reason="malformed_output", returncode=result.returncode,
                    missing=sorted(set(fields) - set(values)),
                    extra=[
                        key if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", key)
                        else "invalid_property_name"
                    ] if key and key not in fields else [],
                    stdout=result.stdout, stderr=result.stderr,
                ),
            )
        values[key] = value[:512]
    if set(values) != set(fields):
        raise EvidenceError(
            "systemd properties are incomplete",
            private_cause=_systemd_cause(
                unit=unit, reason="missing_properties", returncode=result.returncode,
                missing=sorted(set(fields) - set(values)),
                stdout=result.stdout, stderr=result.stderr,
            ),
        )
    if values["ActiveState"] not in UNIT_STATES:
        values["ActiveState"] = "unknown"
    return values


def _timer_next_elapse() -> str:
    result = _run(
        [SYSTEMCTL, "show", TIMER, "--no-pager", "--property=NextElapseUSecRealtime"],
        maximum=1024,
    )
    if result.returncode != 0:
        raise EvidenceError(
            "maintenance timer schedule could not be read",
            private_cause=_command_cause(
                command="systemctl_timer_schedule", getter="timer_schedule",
                reason="nonzero_exit", message="maintenance timer schedule could not be read",
                result=result, unit="timer",
            ),
        )
    try:
        lines = result.stdout.decode("ascii", "strict").splitlines()
    except UnicodeDecodeError as exc:
        raise EvidenceError("maintenance timer schedule is malformed") from exc
    if len(lines) != 1:
        raise EvidenceError("maintenance timer schedule is malformed")
    key, separator, value = lines[0].partition("=")
    if key != "NextElapseUSecRealtime" or not separator or not value or len(value) > 128:
        raise EvidenceError("maintenance timer schedule is malformed")
    return value


def _parse_systemd_properties(
    raw: bytes, *, required: tuple[str, ...], optional: tuple[str, ...] = (),
) -> dict[str, str]:
    try:
        lines = raw.decode("utf-8", "strict").splitlines()
    except UnicodeDecodeError as exc:
        raise EvidenceError("systemd properties are malformed") from exc
    values: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.partition("=")
        if (not separator or key not in {*required, *optional} or key in values or "\x00" in value
                or len(value) > 2048):
            raise EvidenceError("systemd properties are malformed")
        values[key] = value
    if not set(required).issubset(values) or set(values) - set(required) - set(optional):
        raise EvidenceError("systemd properties are incomplete")
    return values


def _p12_unit_fragment_sha256(path: Path, expected_digest: str) -> None:
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
                or before.st_uid != P12_UNIT_OWNER_UID or before.st_gid != P12_UNIT_OWNER_GID
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o644 or before.st_size > 64 * 1024):
            raise EvidenceError("fixed P12 systemd fragment metadata is unsafe")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            identity = (before.st_dev, before.st_ino, before.st_mode, before.st_uid, before.st_gid,
                        before.st_nlink, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            if identity != (opened.st_dev, opened.st_ino, opened.st_mode, opened.st_uid, opened.st_gid,
                            opened.st_nlink, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns):
                raise EvidenceError("fixed P12 systemd fragment changed")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > 64 * 1024:
                    raise EvidenceError("fixed P12 systemd fragment is too large")
                chunks.append(chunk)
            after = os.fstat(fd)
            after_identity = (after.st_dev, after.st_ino, after.st_mode, after.st_uid, after.st_gid,
                              after.st_nlink, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            current = path.lstat()
            current_identity = (current.st_dev, current.st_ino, current.st_mode, current.st_uid,
                                current.st_gid, current.st_nlink, current.st_size,
                                current.st_mtime_ns, current.st_ctime_ns)
            if after_identity != identity or current_identity != identity:
                raise EvidenceError("fixed P12 systemd fragment changed")
            if hashlib.sha256(b"".join(chunks)).hexdigest() != expected_digest:
                raise EvidenceError("fixed P12 systemd fragment digest changed")
        finally:
            os.close(fd)
    except EvidenceError:
        raise
    except OSError as exc:
        raise EvidenceError("fixed P12 systemd fragment is unavailable") from exc


def _p12_exec_start_contract_valid(exec_start: str) -> bool:
    """Validate the exact P12 ExecStart argv and systemd's closed status tuple."""
    expected_exec = (
        f"{{ path={P12_SERVICE_EXEC_ARGV[0]} ; argv[]="
        f"{shlex.join(P12_SERVICE_EXEC_ARGV)} ; ignore_errors=no ; "
    )
    if not exec_start.startswith(expected_exec):
        return False
    dynamic_exec_state = exec_start[len(expected_exec):]
    return re.fullmatch(
        r"start_time=\[[^\]\r\n]{1,128}\] ; stop_time=\[[^\]\r\n]{1,128}\] ; "
        r"pid=[0-9]+ ; code=[A-Za-z_-]{1,32} ; status=-?[0-9]+ \}",
        dynamic_exec_state,
    ) is not None


def _require_p12_timer_contract() -> None:
    """Bind the persistent timer and its target to the reviewed P12 units."""
    timer_result = _run(
        [SYSTEMCTL, "show", TIMER, "--no-pager",
         *(f"--property={field}" for field in P12_TIMER_CONFIG_PROPERTIES)],
        maximum=16 * 1024,
    )
    service_result = _run(
        [SYSTEMCTL, "show", UNIT, "--no-pager",
         *(f"--property={field}" for field in P12_SERVICE_CONFIG_PROPERTIES)],
        maximum=16 * 1024,
    )
    if timer_result.returncode != 0 or service_result.returncode != 0:
        raise EvidenceError("systemd properties could not be read")
    timer_required = tuple(field for field in P12_TIMER_CONFIG_PROPERTIES if field != "TimersMonotonic")
    timer = _parse_systemd_properties(
        timer_result.stdout, required=timer_required, optional=("TimersMonotonic",),
    )
    service = _parse_systemd_properties(service_result.stdout, required=P12_SERVICE_CONFIG_PROPERTIES)
    if "TimersMonotonic" in timer:
        raise EvidenceError("fixed P12 maintenance timer monotonic property is not empty")
    calendar = timer["TimersCalendar"]
    if re.fullmatch(
        r"\{\s+OnCalendar=\*-\*-\* 04:15:00 ; next_elapse="
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [0-9]{4}-[0-9]{2}-[0-9]{2} "
        r"[0-9]{2}:[0-9]{2}:[0-9]{2} [A-Za-z0-9_+-]{1,16}\s+\}",
        calendar,
    ) is None:
        raise EvidenceError("fixed P12 maintenance timer schedule is unsupported")
    if timer != {
        "Id": TIMER,
        "FragmentPath": str(P12_TIMER_FRAGMENT),
        "DropInPaths": "",
        "NeedDaemonReload": "no",
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "waiting",
        "Unit": UNIT,
        "UnitFileState": "enabled",
        "Persistent": "yes",
        "RandomizedDelayUSec": "30min",
        "AccuracyUSec": "1min",
        "TimersCalendar": calendar,
        "NextElapseUSecMonotonic": "0",
    }:
        raise EvidenceError("fixed P12 maintenance timer properties are unsupported")
    if (service["Id"] != UNIT or service["FragmentPath"] != str(P12_SERVICE_FRAGMENT)
            or service["DropInPaths"] != "" or service["NeedDaemonReload"] != "no"
            or service["LoadState"] != "loaded" or service["UnitFileState"] != "static"
            or not _p12_exec_start_contract_valid(service["ExecStart"])):
        raise EvidenceError("fixed P12 maintenance service properties are unsupported")
    _p12_unit_fragment_sha256(P12_TIMER_FRAGMENT, P12_TIMER_FRAGMENT_SHA256)
    _p12_unit_fragment_sha256(P12_SERVICE_FRAGMENT, P12_SERVICE_FRAGMENT_SHA256)


def _timer_next_elapse_utc(value: str) -> datetime:
    match = re.fullmatch(
        r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun) ([0-9]{4}-[0-9]{2}-[0-9]{2}) "
        r"([0-9]{2}:[0-9]{2}:[0-9]{2}) ([A-Za-z0-9_+-]{1,16})",
        value,
    )
    if match is None or match.group(4) not in {*time.tzname, "UTC", "GMT"}:
        raise EvidenceError("maintenance timer deadline is unsupported")
    try:
        local_value = datetime.strptime(
            f"{match.group(2)} {match.group(3)}", "%Y-%m-%d %H:%M:%S",
        )
        if local_value.strftime("%a") != match.group(1):
            raise EvidenceError("maintenance timer weekday is invalid")
        timestamp = time.mktime(local_value.timetuple())
        result = datetime.fromtimestamp(timestamp, timezone.utc)
        local_zone = datetime.fromtimestamp(timestamp).astimezone().tzname()
    except (OverflowError, OSError, ValueError) as exc:
        raise EvidenceError("maintenance timer deadline is invalid") from exc
    if local_zone != match.group(4):
        raise EvidenceError("maintenance timer timezone changed")
    return result


def _require_p12_timer_headroom(value: str) -> None:
    deadline = _timer_next_elapse_utc(value)
    if deadline - datetime.now(timezone.utc) <= timedelta(seconds=P12_TIMER_HEADROOM_SECONDS):
        raise EvidenceError("fixed P12 maintenance timer has insufficient catch-up headroom")


def _queued_jobs() -> list[dict[str, str]]:
    result = _run([SYSTEMCTL, "list-jobs", "--no-pager", "--all"], maximum=32 * 1024)
    if result.returncode != 0:
        message = "systemd jobs could not be read"
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="nonzero_exit",
            message=message, result=result,
        ))
    try:
        decoded = result.stdout.decode("utf-8", "strict")
    except UnicodeDecodeError as exc:
        message = "systemd jobs output is not valid UTF-8"
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="invalid_utf8",
            message=message, result=result, exception_class=type(exc).__name__, cause=exc,
        )) from exc
    if result.stdout == b"No jobs running.\n":
        return []
    lines = decoded.splitlines()
    if not lines or lines[0].split() != ["JOB", "UNIT", "TYPE", "STATE"]:
        message = "systemd jobs output is malformed"
        header = lines[0].split() if lines else []
        expected = ["JOB", "UNIT", "TYPE", "STATE"]
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="malformed_header",
            message=message, result=result,
            missing=[item for item in expected if item not in header],
            extra=[item for item in header if item not in expected],
        ))
    jobs: list[dict[str, str]] = []
    listed_count: int | None = None
    for line in lines[1:]:
        fields = line.split()
        if len(fields) == 3 and fields[1] in {"job", "jobs"} and fields[2] == "listed." and fields[0].isdecimal():
            if listed_count is not None:
                message = "systemd jobs summary is malformed"
                raise EvidenceError(message, private_cause=_command_cause(
                    command="systemctl_list_jobs", getter="systemd_jobs", reason="duplicate_summary",
                    message=message, result=result,
                ))
            listed_count = int(fields[0])
            continue
        if len(fields) != 4 or not fields[0].isdecimal() or not re.fullmatch(r"[A-Za-z0-9_.@:-]{1,255}", fields[1]) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fields[2]) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fields[3]):
            message = "systemd job row is malformed"
            raise EvidenceError(message, private_cause=_command_cause(
                command="systemctl_list_jobs", getter="systemd_jobs", reason="malformed_row",
                message=message, result=result,
            ))
        jobs.append({"unit": fields[1], "job_type": fields[2], "job_state": fields[3]})
    if listed_count is None:
        message = "systemd jobs summary is missing"
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="missing_summary",
            message=message, result=result, missing=["summary"],
        ))
    if listed_count == 0:
        message = "systemd jobs zero table is not the expected empty-queue form"
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="unexpected_zero_table",
            message=message, result=result,
        ))
    if listed_count != len(jobs):
        message = "systemd jobs summary does not match rows"
        raise EvidenceError(message, private_cause=_command_cause(
            command="systemctl_list_jobs", getter="systemd_jobs", reason="count_mismatch",
            message=message, result=result,
        ))
    return jobs


def _validate_transaction_context(
    app_dir: Path, current: str | None, previous: str | None,
    operation: dict[str, Any] | None, systemd: dict[str, Any] | None,
) -> str | None:
    quiesce_path = app_dir / "shared/.release-quiesce.json"
    try:
        quiesce_path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise EvidenceError("release quiesce receipt is unavailable") from exc
    else:
        raise EvidenceError("release quiesce receipt is present")
    if operation is None:
        if systemd is not None:
            raise EvidenceError("release transaction receipt pair is incomplete")
        return None
    try:
        operation = _TRANSACTION_VALIDATOR["_validate_record"](
            app_dir / "shared/.release-operation.json", operation,
        )
    except Exception as exc:
        raise EvidenceError("release transaction receipt schema is invalid") from exc
    companion_present = systemd is not None
    if (
        operation.get("version") != _TRANSACTION_VALIDATOR["STATE_VERSION"]
        or operation.get("phase") != "recovery-restored"
        or operation.get("operation") not in {"install", "rollback"}
        or operation.get("app_dir") != str(app_dir)
        or (not companion_present and operation.get("systemd_state_before") is not None)
    ):
        raise EvidenceError("release transaction receipt schema is not the expected restored state")
    current_before = Path(operation["current_before"]).name if operation.get("current_before") else None
    previous_before = Path(operation["previous_before"]).name if operation.get("previous_before") else None
    candidate_path = Path(operation["candidate_release"])
    if (
        current != current_before or previous != previous_before
        or candidate_path.parent != app_dir / "releases"
    ):
        raise EvidenceError("release transaction receipt does not match restored pointers")
    if companion_present:
        try:
            canonical_systemd = _SYSTEMD_RECEIPT_VALIDATOR["_read_receipt"](
                app_dir / "shared/.release-systemd-state.json"
            )
        except Exception as exc:
            raise EvidenceError("release transaction systemd receipt is invalid") from exc
        if (
            canonical_systemd != systemd
            or systemd.get("operation_id") != operation.get("operation_id")
            or systemd.get("app_dir") != str(app_dir)
            or systemd.get("current_before") != operation.get("current_before")
            or systemd.get("previous_before") != operation.get("previous_before")
            or systemd.get("current_before_identity") != operation.get("current_before_identity")
            or systemd.get("previous_before_identity") != operation.get("previous_before_identity")
        ):
            raise EvidenceError("release transaction systemd receipt binding is invalid")
    if not _TRANSACTION_VALIDATOR["_lexists"](candidate_path):
        return None
    try:
        candidate_identity = _TRANSACTION_VALIDATOR["_quarantine_release_identity"](candidate_path)
    except Exception as exc:
        raise EvidenceError("release candidate identity is invalid") from exc
    candidate_source_sha = candidate_identity.get("source_sha") if isinstance(candidate_identity, dict) else None
    if not isinstance(candidate_source_sha, str) or re.fullmatch(r"[0-9a-f]{40}", candidate_source_sha) is None:
        raise EvidenceError("release candidate source identity is invalid")
    return candidate_source_sha


def _validate_p12_sidecar_only_context(
    app_dir: Path,
    current: str | None,
    previous: str | None,
    operation: dict[str, Any] | None,
    systemd: dict[str, Any] | None,
    systemd_sha: str | None,
) -> dict[str, Any]:
    """Validate the one committed P12 state with its retained systemd sidecar.

    This is deliberately separate from the ordinary transaction validator:
    the P12 install operation receipt was consumed by successful same-op
    resume, while the exact companion remains until its signed disposition.
    """
    expected_app = Path(PRODUCTION_APP_DIR)
    if app_dir != expected_app or operation is not None:
        raise EvidenceError("release transaction receipt pair is incomplete")
    if current != P12_RELEASE_SLUG or previous != P9_RELEASE_SLUG:
        raise EvidenceError("release transaction pointers do not match the fixed P12 state")
    if systemd is None or systemd_sha != P12_SIDECAR_SHA256:
        raise EvidenceError("release systemd sidecar does not match the fixed P12 state")

    shared = app_dir / "shared"
    for name in (
        ".release-operation.json", ".release-transaction.json", ".release-quiesce.json",
        ".release-public-gate-reclose.json", ".migration-pending.json", ".migration-state.json",
    ):
        if os.path.lexists(shared / name):
            raise EvidenceError("release transaction marker is present")

    historical: list[dict[str, Any]] = []
    try:
        sidecar_helpers = runpy.run_path(
            str(Path(__file__).resolve().with_name("platform_release_systemd_sidecar_disposition.py"))
        )
        validate_historical = sidecar_helpers["_validate_historical_orphaned_operation"]
        validate_separation = sidecar_helpers["_validate_historical_release_separation"]
        for item in shared.iterdir():
            if item.name.startswith(".release-operation.orphaned-"):
                historical.append(validate_historical(item, app_dir))
            elif item.name != ".release-systemd-state.json" and item.name.startswith((
                ".release-operation.", ".release-transaction.", ".release-quiesce.",
                ".release-recovery-pending", ".release-public-gate-reclose.",
                ".release-systemd-state.",
            )):
                raise EvidenceError("release transaction marker is present")
            elif item.name.startswith((".migration-pending.", ".migration-state.")):
                raise EvidenceError("migration state marker is present")
        p12_path = app_dir / "releases" / P12_RELEASE_SLUG
        p9_path = app_dir / "releases" / P9_RELEASE_SLUG
        current_identity = _TRANSACTION_VALIDATOR["_quarantine_release_identity"](p12_path)
        previous_identity = _TRANSACTION_VALIDATOR["_quarantine_release_identity"](p9_path)
        if (current_identity is None or current_identity.get("source_sha") != P12_SOURCE_SHA
                or current_identity.get("slug") != P12_RELEASE_SLUG
                or previous_identity is None or previous_identity.get("source_sha") != P9_SOURCE_SHA
                or previous_identity.get("slug") != P9_RELEASE_SLUG):
            raise EvidenceError("release pointer target identity does not match the fixed P12 state")
        validate_separation(historical, p12_path, p9_path)

        sidecar_path = shared / ".release-systemd-state.json"
        sidecar_meta = sidecar_path.lstat()
        if (
            not stat.S_ISREG(sidecar_meta.st_mode)
            or stat.S_ISLNK(sidecar_meta.st_mode)
            or sidecar_meta.st_uid != 0
            or sidecar_meta.st_gid != 0
            or sidecar_meta.st_nlink != 1
            or stat.S_IMODE(sidecar_meta.st_mode) != 0o600
            or sidecar_meta.st_size != P12_SIDECAR_SIZE
        ):
            raise EvidenceError("release systemd sidecar metadata is unsafe")
        validated_sidecar, validated_sidecar_sha = _read_receipt(sidecar_path)
        canonical_sidecar = _SYSTEMD_RECEIPT_VALIDATOR["_read_receipt"](sidecar_path)
        after = sidecar_path.lstat()
        if ((sidecar_meta.st_dev, sidecar_meta.st_ino, sidecar_meta.st_size, sidecar_meta.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise EvidenceError("release systemd sidecar changed during validation")
        if (validated_sidecar_sha != P12_SIDECAR_SHA256
                or validated_sidecar != systemd or canonical_sidecar != systemd):
            raise EvidenceError("release systemd sidecar content changed")
        if (
            systemd.get("operation") != "rollback"
            or systemd.get("operation_id") != P12_INSTALL_OPERATION_ID
            or systemd.get("app_dir") != str(app_dir)
            or systemd.get("current_before") != str(p9_path)
            or systemd.get("current_before_identity") != {
                "dev": previous_identity["dev"], "ino": previous_identity["ino"],
            }
        ):
            raise EvidenceError("release systemd sidecar binding does not match P12")
        previous_before = systemd.get("previous_before")
        if (not isinstance(previous_before, str) or not Path(previous_before).is_absolute()
                or Path(previous_before).parent != app_dir / "releases"):
            raise EvidenceError("release systemd sidecar predecessor binding is invalid")
        historical_previous = _TRANSACTION_VALIDATOR["_quarantine_release_identity"](Path(previous_before))
        if (historical_previous is None or Path(previous_before).name in {P12_RELEASE_SLUG, P9_RELEASE_SLUG}
                or systemd.get("previous_before_identity") != {
                    "dev": historical_previous["dev"], "ino": historical_previous["ino"],
                }):
            raise EvidenceError("release systemd sidecar predecessor identity changed")
        expected_helpers = _SYSTEMD_RECEIPT_VALIDATOR["_helper_digests"](p9_path)
        if systemd.get("helper_digests") != {"current_before": expected_helpers}:
            raise EvidenceError("release systemd sidecar helper binding changed")
    except EvidenceError:
        raise
    except Exception as exc:
        raise EvidenceError("fixed P12 systemd sidecar state is unavailable") from exc

    return {
        "candidate_release": str(p12_path),
        "candidate_identity": {"dev": current_identity["dev"], "ino": current_identity["ino"]},
        "candidate_source_sha": P12_SOURCE_SHA,
        "peer": P9_RELEASE_SLUG,
        "peer_identity": {"dev": previous_identity["dev"], "ino": previous_identity["ino"]},
    }


def _cgroup_members(control_group: str) -> list[int]:
    if control_group == "":
        return []
    if not control_group or control_group == "/" or ".." in Path(control_group).parts:
        message = "maintenance cgroup identity is invalid"
        raise EvidenceError(message, private_cause=_private_cause(
            command="cgroup_read", getter="cgroup", unit="service",
            reason="invalid_identity", error_message=message,
        ))
    root = Path("/sys/fs/cgroup")
    directory = root / control_group.lstrip("/")
    try:
        directory.resolve(strict=True).relative_to(root.resolve(strict=True))
        with (directory / "cgroup.procs").open("rb") as stream:
            raw_bytes = stream.read(16 * 1024 + 1)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        message = "maintenance cgroup state is unavailable"
        raise EvidenceError(message, private_cause=_private_cause(
            command="cgroup_read", getter="cgroup", unit="service",
            reason="unavailable", error_message=message,
            exception_class=type(exc).__name__, cause=exc,
        )) from exc
    if len(raw_bytes) > 16 * 1024:
        message = "maintenance cgroup state exceeded its bound"
        raise EvidenceError(message, private_cause=_private_cause(
            command="cgroup_read", getter="cgroup", unit="service",
            reason="output_too_large", error_message=message, stdout=raw_bytes,
        ))
    try:
        raw = raw_bytes.decode("ascii", "strict")
    except UnicodeDecodeError as exc:
        message = "maintenance cgroup state is malformed"
        raise EvidenceError(message, private_cause=_private_cause(
            command="cgroup_read", getter="cgroup", unit="service",
            reason="invalid_ascii", error_message=message,
            exception_class=type(exc).__name__, cause=exc, stdout=raw_bytes,
        )) from exc
    members: list[int] = []
    for item in raw.splitlines():
        if not item.isdecimal() or len(item) > 10:
            message = "maintenance cgroup state is malformed"
            raise EvidenceError(message, private_cause=_private_cause(
                command="cgroup_read", getter="cgroup", unit="service",
                reason="malformed_pid", error_message=message, stdout=raw_bytes,
            ))
        members.append(int(item))
    if len(members) > 256:
        message = "maintenance cgroup member count exceeded its bound"
        raise EvidenceError(message, private_cause=_private_cause(
            command="cgroup_read", getter="cgroup", unit="service",
            reason="too_many_members", error_message=message, stdout=raw_bytes,
        ))
    return members


def _journal() -> list[dict[str, Any]]:
    result = _run(
        [JOURNALCTL, "--unit", UNIT, "--lines=100", "--output=json", "--no-pager", "--quiet", "--since=-24 hours"],
        maximum=MAX_JOURNAL_BYTES,
    )
    if result.returncode != 0:
        message = "maintenance journal could not be read"
        raise EvidenceError(message, private_cause=_command_cause(
            command="journalctl_unit", getter="journal", reason="nonzero_exit",
            message=message, result=result,
        ))
    entries: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        try:
            row = _strict_json(line, label="maintenance journal entry")
        except Exception as exc:
            message = "maintenance journal entry is malformed"
            raise EvidenceError(message, private_cause=_command_cause(
                command="journalctl_unit", getter="journal", reason="malformed_entry",
                message=message, result=result,
                exception_class=type(exc).__name__, cause=exc,
            )) from exc
        # Journal messages are retained only in the private evidence artifact.
        # Never write them to stdout, Actions logs, or a committed file.
        entry = {
            "realtime_timestamp": str(row.get("__REALTIME_TIMESTAMP", ""))[:24],
            "priority": str(row.get("PRIORITY", ""))[:2],
            "message": BEARER_PATTERN.sub("Bearer [REDACTED]", SECRET_PATTERN.sub(r"\1\2[REDACTED]", str(row.get("MESSAGE", ""))))[:4096],
        }
        entries.append(entry)
    if len(entries) > 100:
        message = "maintenance journal row count exceeded its bound"
        raise EvidenceError(message, private_cause=_command_cause(
            command="journalctl_unit", getter="journal", reason="too_many_entries",
            message=message, result=result,
        ))
    return entries


def _atomic_private_file(path: Path, raw: bytes) -> None:
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise EvidenceError("maintenance evidence exceeded its bound")
    if path.exists() or path.is_symlink():
        raise EvidenceError("maintenance evidence destination already exists")
    parent = path.parent.lstat()
    if (
        not stat.S_ISDIR(parent.st_mode)
        or stat.S_ISLNK(parent.st_mode)
        or parent.st_uid != 0
        or parent.st_gid != 0
        or stat.S_IMODE(parent.st_mode) != 0o700
    ):
        raise EvidenceError("maintenance evidence directory is unsafe")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _durable_evidence_path(
    app_dir: Path, source_sha: str, capture_run_id: str, capture_run_attempt: str,
    *, create: bool,
) -> Path:
    if not SOURCE_SHA.fullmatch(source_sha):
        raise EvidenceError("maintenance evidence source identity is invalid")
    run_id_pattern = re.compile(r"^[1-9][0-9]{0,31}$")
    if not run_id_pattern.fullmatch(capture_run_id) or not run_id_pattern.fullmatch(capture_run_attempt):
        raise EvidenceError("maintenance capture run identity is invalid")
    app_dir = app_dir.resolve(strict=True)
    shared = app_dir / "shared"
    recovery = shared / ".release-recovery"
    for directory, expected_mode in ((shared, None), (recovery, 0o755)):
        try:
            metadata = directory.lstat()
        except OSError as exc:
            raise EvidenceError("maintenance evidence directory is unavailable") from exc
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or (expected_mode is not None and stat.S_IMODE(metadata.st_mode) != expected_mode)
        ):
            raise EvidenceError("maintenance evidence directory is unsafe")
    directory = recovery / "maintenance-failure-evidence"
    if create and not os.path.lexists(directory):
        try:
            directory.mkdir(mode=0o700)
            os.chown(directory, 0, 0)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
        except OSError as exc:
            raise EvidenceError("maintenance evidence directory cannot be created") from exc
    try:
        metadata = directory.lstat()
    except OSError as exc:
        raise EvidenceError("maintenance evidence directory is unavailable") from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise EvidenceError("maintenance evidence directory is unsafe")
    return directory / f"{source_sha}-{capture_run_id}-{capture_run_attempt}.json"


def _acknowledgement_path(
    app_dir: Path, source_sha: str, capture_run_id: str,
    capture_run_attempt: str, *, create: bool,
) -> Path:
    shared = app_dir / "shared"
    recovery = shared / ".release-recovery"
    for directory, expected_mode in ((shared, None), (recovery, 0o755)):
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or (expected_mode is not None and stat.S_IMODE(metadata.st_mode) != expected_mode)
        ):
            raise EvidenceError("maintenance acknowledgement directory is unsafe")
    directory = recovery / "maintenance-failure-acknowledgements"
    if create and not os.path.lexists(directory):
        try:
            directory.mkdir(mode=0o700)
            os.chown(directory, 0, 0)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise EvidenceError("maintenance acknowledgement directory is unsafe")
    return directory / f"{source_sha}-{capture_run_id}-{capture_run_attempt}.json"


def _write_acknowledgement(path: Path, value: dict[str, Any], *, create: bool) -> None:
    raw = (json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise EvidenceError("maintenance acknowledgement exceeded its bound")
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary_name = f".{path.name}.tmp-{secrets.token_hex(8)}"
    try:
        directory = os.fstat(parent_fd)
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != 0 or stat.S_IMODE(directory.st_mode) != 0o700:
            raise EvidenceError("maintenance acknowledgement directory changed")
        existing = None
        try:
            existing = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        if create and existing is not None:
            raise EvidenceError("maintenance acknowledgement already exists")
        if not create and (
            existing is None
            or not stat.S_ISREG(existing.st_mode)
            or existing.st_uid != 0
            or existing.st_nlink != 1
            or stat.S_IMODE(existing.st_mode) != 0o600
        ):
            raise EvidenceError("maintenance acknowledgement metadata is unsafe")
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            if existing is not None:
                current = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
                if (current.st_dev, current.st_ino) != (existing.st_dev, existing.st_ino):
                    raise EvidenceError("maintenance acknowledgement changed during update")
            os.replace(temporary_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
        except BaseException:
            try:
                os.unlink(temporary_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            raise
    finally:
        os.close(parent_fd)


def _read_acknowledgement(path: Path) -> dict[str, Any]:
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_size > MAX_EVIDENCE_BYTES
    ):
        raise EvidenceError("maintenance acknowledgement metadata is unsafe")
    return _strict_json(path.read_bytes(), label="maintenance acknowledgement")


def _timer_snapshot_matches(
    observed: dict[str, str], expected: dict[str, str], *, active: bool,
) -> bool:
    return (
        observed.get("ActiveState") == ("active" if active else "inactive")
        and observed.get("UnitFileState") == expected.get("UnitFileState")
        and observed.get("Result") == expected.get("Result")
    )


def _reset_postcondition(
    observed: dict[str, str], failed: dict[str, str],
) -> bool:
    return (
        observed.get("ActiveState") == "inactive"
        and observed.get("SubState") == "dead"
        and observed.get("Result") == "success"
        and observed.get("MainPID") == "0"
        and observed.get("InvocationID") == failed.get("InvocationID")
        and observed.get("ExecMainCode") == failed.get("ExecMainCode")
        and observed.get("ExecMainStatus") == failed.get("ExecMainStatus")
        and observed.get("ExecMainPID") == failed.get("ExecMainPID")
        and observed.get("ExecMainStartTimestamp") == failed.get("ExecMainStartTimestamp")
        and observed.get("ExecMainExitTimestamp") == failed.get("ExecMainExitTimestamp")
        and observed.get("ControlGroup") == failed.get("ControlGroup")
    )


def _ack_matches_evidence(
    acknowledgement: dict[str, Any], evidence_value: dict[str, Any], *,
    source_sha: str, bundle_sha: str, evidence_sha: str,
    capture_run_id: str, capture_run_attempt: str,
    security_run_id: str, security_run_attempt: str,
) -> bool:
    required = {
        "schema", "kind", "source_sha", "bundle_sha256", "capture_run_id",
        "capture_run_attempt", "security_run_id", "security_run_attempt",
        "host_id_sha256", "evidence_sha256", "phase", "pointers", "receipts",
        "unit", "timer", "timer_was_active", "timer_was_enabled", "post_reset_unit",
    }
    return (
        set(acknowledgement) == required
        and acknowledgement.get("schema") == 1
        and acknowledgement.get("kind") == "maintenance_failure_acknowledgement"
        and acknowledgement.get("source_sha") == source_sha
        and acknowledgement.get("bundle_sha256") == bundle_sha
        and acknowledgement.get("capture_run_id") == capture_run_id
        and acknowledgement.get("capture_run_attempt") == capture_run_attempt
        and acknowledgement.get("security_run_id") == security_run_id
        and acknowledgement.get("security_run_attempt") == security_run_attempt
        and acknowledgement.get("host_id_sha256") == evidence_value.get("host_id_sha256")
        and acknowledgement.get("evidence_sha256") == evidence_sha
        and acknowledgement.get("phase") in {"prepared", "reset_pending", "unit_reset", "complete"}
        and acknowledgement.get("pointers") == evidence_value.get("pointers")
        and acknowledgement.get("receipts") == evidence_value.get("receipts")
        and acknowledgement.get("unit") == evidence_value.get("unit")
        and acknowledgement.get("timer") == evidence_value.get("timer")
        and type(acknowledgement.get("timer_was_active")) is bool
        and type(acknowledgement.get("timer_was_enabled")) is bool
        and (
            acknowledgement.get("post_reset_unit") is None
            or (
                isinstance(acknowledgement.get("post_reset_unit"), dict)
                and set(acknowledgement["post_reset_unit"]) == set(SERVICE_PROPERTIES)
                and all(isinstance(item, str) for item in acknowledgement["post_reset_unit"].values())
            )
        )
    )


def capture(
    *, app_dir: Path, source_sha: str, bundle_sha: str, output: Path,
    capture_run_id: str, capture_run_attempt: str,
    security_run_id: str, security_run_attempt: str,
) -> tuple[str, dict[str, Any]]:
    if os.geteuid() != 0:
        raise EvidenceError("maintenance evidence requires root")
    if not SOURCE_SHA.fullmatch(source_sha) or not HEX64.fullmatch(bundle_sha):
        raise EvidenceError("maintenance source identity is invalid")
    run_id_pattern = re.compile(r"^[1-9][0-9]{0,31}$")
    if any(not run_id_pattern.fullmatch(item) for item in (
        capture_run_id, capture_run_attempt, security_run_id, security_run_attempt,
    )):
        raise EvidenceError("maintenance workflow run identity is invalid")
    app_dir = app_dir.resolve(strict=True)
    current = _pointer(app_dir, "current")
    previous = _pointer(app_dir, "previous")
    operation, operation_sha = _read_receipt(app_dir / "shared/.release-operation.json")
    systemd, systemd_sha = _read_receipt(app_dir / "shared/.release-systemd-state.json")
    p12_state: dict[str, Any] | None = None
    if operation is None and systemd is not None:
        p12_state = _validate_p12_sidecar_only_context(
            app_dir, current, previous, operation, systemd, systemd_sha,
        )
        candidate_source_sha = P12_SOURCE_SHA
    else:
        candidate_source_sha = _validate_transaction_context(app_dir, current, previous, operation, systemd)
    try:
        host_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    except OSError as exc:
        raise EvidenceError("production host identity is unavailable") from exc
    if not re.fullmatch(r"[0-9a-f]{32}", host_id):
        raise EvidenceError("production host identity is invalid")
    unit = _systemd_properties(UNIT)
    timer = _systemd_properties(TIMER)
    jobs = _queued_jobs()
    pids = _cgroup_members(unit["ControlGroup"])
    journal = _journal()
    timer_next_elapse = None
    if unit["ActiveState"] != "failed":
        raise EvidenceError("maintenance service is not in the observed failed state")
    if not INVOCATION_ID.fullmatch(unit["InvocationID"]) or unit["InvocationID"] == "0" * 32:
        raise EvidenceError("maintenance service invocation identity is unavailable")
    if p12_state is not None:
        _require_p12_timer_contract()
        timer_next_elapse = _timer_next_elapse()
        _require_p12_timer_headroom(timer_next_elapse)
        if (
            any(unit.get(key) != value for key, value in P12_FAILED_UNIT.items())
            or timer.get("ActiveState") != "active"
            or timer.get("SubState") != "waiting"
            or timer.get("UnitFileState") != "enabled"
            or jobs
            or pids
        ):
            raise EvidenceError("fixed P12 maintenance failure state is not idle and eligible")
    payload = {
        "schema": 3 if p12_state is not None else 2,
        "kind": "maintenance_failure_evidence",
        "source_sha": source_sha,
        "bundle_sha256": bundle_sha,
        "capture_run_id": capture_run_id,
        "capture_run_attempt": capture_run_attempt,
        "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt,
        "host_id_sha256": hashlib.sha256(host_id.encode("ascii")).hexdigest(),
        "captured_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "app_dir": str(app_dir),
        "pointers": {"current": current, "previous": previous},
        "receipts": {
            "transaction_state": (
                "p12_sidecar_only" if p12_state is not None
                else "idle" if operation is None else "recovery_restored"
            ),
            "operation_sha256": operation_sha,
            "systemd_sha256": systemd_sha,
            "operation_id": (
                P12_INSTALL_OPERATION_ID if p12_state else operation.get("operation_id") if operation else None
            ),
            "operation": "p12_sidecar_only" if p12_state else operation.get("operation") if operation else None,
            "phase": "committed-resume" if p12_state else operation.get("phase") if operation else None,
            "candidate_release": (
                p12_state["candidate_release"] if p12_state else operation.get("candidate_release") if operation else None
            ),
            "candidate_identity": (
                p12_state["candidate_identity"] if p12_state else operation.get("candidate_identity") if operation else None
            ),
            "candidate_source_sha": candidate_source_sha,
            "peer": p12_state["peer"] if p12_state else operation.get("peer") if operation else None,
            "companion_present": systemd is not None,
        },
        "unit": unit,
        "timer": timer,
        "queued_jobs": jobs,
        "cgroup_pids": pids,
        "journal": journal,
    }
    if p12_state is not None:
        payload["receipts"]["peer_identity"] = p12_state["peer_identity"]
        payload["timer_next_elapse"] = timer_next_elapse
    raw = (json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    expected_output = _durable_evidence_path(
        app_dir, source_sha, capture_run_id, capture_run_attempt, create=True,
    )
    if output != expected_output:
        raise EvidenceError("maintenance evidence destination is not source/run bound")
    _atomic_private_file(expected_output, raw)
    return hashlib.sha256(raw).hexdigest(), payload


def _receipt_evidence_is_valid(receipts: object, app_dir: object) -> bool:
    if not isinstance(receipts, dict) or not isinstance(app_dir, str):
        return False
    common_keys = {
        "transaction_state", "operation_sha256", "systemd_sha256", "operation_id",
        "operation", "phase", "candidate_release", "candidate_identity",
        "candidate_source_sha", "peer", "companion_present",
    }
    state = receipts.get("transaction_state")
    expected_keys = common_keys | ({"peer_identity"} if state == "p12_sidecar_only" else set())
    if set(receipts) != expected_keys:
        return False
    if receipts.get("transaction_state") == "idle":
        return all(
            receipts.get(key) is None
            for key in (
                "operation_sha256", "systemd_sha256", "operation_id", "operation",
                "phase", "candidate_release", "candidate_identity",
                "candidate_source_sha", "peer",
            )
        ) and receipts.get("companion_present") is False
    if receipts.get("transaction_state") == "p12_sidecar_only":
        candidate_identity = receipts.get("candidate_identity")
        peer_identity = receipts.get("peer_identity")
        return (
            app_dir == PRODUCTION_APP_DIR
            and receipts.get("operation_sha256") is None
            and receipts.get("systemd_sha256") == P12_SIDECAR_SHA256
            and receipts.get("operation_id") == P12_INSTALL_OPERATION_ID
            and receipts.get("operation") == "p12_sidecar_only"
            and receipts.get("phase") == "committed-resume"
            and receipts.get("candidate_release") == str(Path(app_dir) / "releases" / P12_RELEASE_SLUG)
            and receipts.get("candidate_source_sha") == P12_SOURCE_SHA
            and receipts.get("peer") == P9_RELEASE_SLUG
            and receipts.get("companion_present") is True
            and isinstance(candidate_identity, dict)
            and set(candidate_identity) == {"dev", "ino"}
            and type(candidate_identity.get("dev")) is int
            and candidate_identity["dev"] >= 0
            and type(candidate_identity.get("ino")) is int
            and candidate_identity["ino"] > 0
            and isinstance(peer_identity, dict)
            and set(peer_identity) == {"dev", "ino"}
            and type(peer_identity.get("dev")) is int
            and peer_identity["dev"] >= 0
            and type(peer_identity.get("ino")) is int
            and peer_identity["ino"] > 0
        )
    if receipts.get("transaction_state") != "recovery_restored":
        return False
    candidate_identity = receipts.get("candidate_identity")
    candidate_release = receipts.get("candidate_release")
    candidate_source = receipts.get("candidate_source_sha")
    return (
        isinstance(receipts.get("operation_sha256"), str)
        and HEX64.fullmatch(receipts["operation_sha256"]) is not None
        and type(receipts.get("companion_present")) is bool
        and (
            (receipts["companion_present"] is True
             and isinstance(receipts.get("systemd_sha256"), str)
             and HEX64.fullmatch(receipts["systemd_sha256"]) is not None)
            or (receipts["companion_present"] is False and receipts.get("systemd_sha256") is None)
        )
        and receipts.get("operation") in {"install", "rollback"}
        and receipts.get("phase") == "recovery-restored"
        and isinstance(receipts.get("operation_id"), str)
        and re.fullmatch(r"[0-9a-f]{32}", receipts["operation_id"]) is not None
        and isinstance(candidate_release, str)
        and Path(candidate_release).parent == Path(app_dir) / "releases"
        and isinstance(candidate_identity, dict)
        and set(candidate_identity) == {"dev", "ino"}
        and type(candidate_identity.get("dev")) is int
        and candidate_identity["dev"] >= 0
        and type(candidate_identity.get("ino")) is int
        and candidate_identity["ino"] > 0
        and isinstance(receipts.get("peer"), str)
        and (
            candidate_source is None
            or (isinstance(candidate_source, str) and re.fullmatch(r"[0-9a-f]{40}", candidate_source) is not None)
        )
    )


def _validate_evidence(
    path: Path, expected_sha: str, *, source_sha: str, bundle_sha: str,
    capture_run_id: str, capture_run_attempt: str,
    security_run_id: str, security_run_attempt: str,
) -> dict[str, Any]:
    if not HEX64.fullmatch(expected_sha):
        raise EvidenceError("maintenance evidence digest is invalid")
    metadata = path.lstat()
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_size > MAX_EVIDENCE_BYTES
    ):
        raise EvidenceError("maintenance evidence metadata is unsafe")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha:
        raise EvidenceError("maintenance evidence digest does not match")
    value = _strict_json(raw, label="maintenance evidence")
    base_keys = {
        "schema", "kind", "source_sha", "bundle_sha256", "capture_run_id",
        "capture_run_attempt", "security_run_id", "security_run_attempt",
        "host_id_sha256", "captured_at_utc", "app_dir", "pointers", "receipts",
        "unit", "timer", "queued_jobs", "cgroup_pids", "journal",
    }
    expected_keys = base_keys | ({"timer_next_elapse"} if value.get("schema") == 3 else set())
    run_id_pattern = re.compile(r"^[1-9][0-9]{0,31}$")
    try:
        host_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    except OSError as exc:
        raise EvidenceError("production host identity is unavailable") from exc
    if (
        set(value) != expected_keys
        or type(value.get("schema")) is not int
        or value.get("schema") not in {2, 3}
        or value.get("kind") != "maintenance_failure_evidence"
        or value.get("source_sha") != source_sha
        or value.get("bundle_sha256") != bundle_sha
        or not isinstance(value.get("capture_run_id"), str)
        or not run_id_pattern.fullmatch(value["capture_run_id"])
        or not isinstance(value.get("capture_run_attempt"), str)
        or not run_id_pattern.fullmatch(value["capture_run_attempt"])
        or not isinstance(value.get("security_run_id"), str)
        or not run_id_pattern.fullmatch(value["security_run_id"])
        or not isinstance(value.get("security_run_attempt"), str)
        or not run_id_pattern.fullmatch(value["security_run_attempt"])
        or value.get("capture_run_id") != capture_run_id
        or value.get("capture_run_attempt") != capture_run_attempt
        or value.get("security_run_id") != security_run_id
        or value.get("security_run_attempt") != security_run_attempt
        or value.get("host_id_sha256") != hashlib.sha256(host_id.encode("ascii")).hexdigest()
        or value.get("app_dir") != PRODUCTION_APP_DIR
        or not isinstance(value.get("pointers"), dict)
        or set(value["pointers"]) != {"current", "previous"}
        or not isinstance(value.get("receipts"), dict)
        or not _receipt_evidence_is_valid(value.get("receipts"), value.get("app_dir"))
        or not isinstance(value.get("unit"), dict)
        or not isinstance(value.get("timer"), dict)
        or not isinstance(value.get("journal"), list)
        or set(value.get("unit", {})) != set(SERVICE_PROPERTIES)
        or set(value.get("timer", {})) != set(TIMER_PROPERTIES)
        or any(item is not None and (not isinstance(item, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", item) is None) for item in value.get("pointers", {}).values())
        or (value["receipts"].get("candidate_source_sha") is not None and (not isinstance(value["receipts"]["candidate_source_sha"], str) or re.fullmatch(r"[0-9a-f]{40}", value["receipts"]["candidate_source_sha"]) is None))
        or (value["receipts"].get("transaction_state") == "recovery_restored" and Path(value["receipts"]["candidate_release"]).parent != Path(value["app_dir"]) / "releases")
        or len(value["journal"]) > 100
        or any(not isinstance(row, dict) or set(row) != {"realtime_timestamp", "priority", "message"} or not all(isinstance(row[key], str) for key in row) or len(row["message"]) > 4096 for row in value["journal"])
        or value.get("unit", {}).get("ActiveState") != "failed"
        or not isinstance(value.get("unit", {}).get("InvocationID"), str)
        or not INVOCATION_ID.fullmatch(value["unit"]["InvocationID"])
        or value["unit"]["InvocationID"] == "0" * 32
        or not isinstance(value.get("queued_jobs"), list)
        or len(value["queued_jobs"]) > 256
        or any(not isinstance(row, dict) or set(row) != {"unit", "job_type", "job_state"} or any(not isinstance(row[key], str) or len(row[key]) > 255 for key in row) for row in value["queued_jobs"])
        or not isinstance(value.get("cgroup_pids"), list)
        or len(value["cgroup_pids"]) > 256
        or any(type(pid) is not int or pid < 0 for pid in value["cgroup_pids"])
    ):
        raise EvidenceError("maintenance evidence does not authorize reset")
    if value["receipts"].get("transaction_state") == "p12_sidecar_only":
        if (
            value.get("schema") != 3
            or value["pointers"] != {"current": P12_RELEASE_SLUG, "previous": P9_RELEASE_SLUG}
            or any(value["unit"].get(key) != expected for key, expected in P12_FAILED_UNIT.items())
            or value["timer"].get("ActiveState") != "active"
            or value["timer"].get("SubState") != "waiting"
            or value["timer"].get("UnitFileState") != "enabled"
            or value["queued_jobs"]
            or value["cgroup_pids"]
        ):
            raise EvidenceError("fixed P12 maintenance evidence does not authorize reset")
        _require_p12_timer_contract()
        timer_next_elapse = value.get("timer_next_elapse")
        if not isinstance(timer_next_elapse, str):
            raise EvidenceError("fixed P12 maintenance timer deadline is unavailable")
        _require_p12_timer_headroom(timer_next_elapse)
    elif value.get("schema") != 2:
        raise EvidenceError("ordinary maintenance evidence schema is invalid")
    return value


def reset_failed(
    *, app_dir: Path, source_sha: str, bundle_sha: str, evidence: Path, evidence_sha: str,
    capture_run_id: str, capture_run_attempt: str,
    security_run_id: str, security_run_attempt: str,
    diagnostic_progress: dict[str, Any] | None = None,
) -> dict[str, Any]:
    progress = diagnostic_progress if diagnostic_progress is not None else {}
    progress.setdefault("acknowledgement_may_exist", "unknown")
    progress.setdefault("acknowledgement_write_started", False)
    progress.setdefault("reset_command_started", False)
    progress["stage"] = "helper_input"
    if os.geteuid() != 0:
        raise EvidenceError("maintenance reset requires root")
    expected_evidence = _durable_evidence_path(
        app_dir, source_sha, capture_run_id, capture_run_attempt, create=False,
    )
    if evidence != expected_evidence:
        raise EvidenceError("maintenance evidence path is not source/run bound")
    progress["stage"] = "evidence_validation"
    evidence_value = _validate_evidence(
        expected_evidence, evidence_sha, source_sha=source_sha, bundle_sha=bundle_sha,
        capture_run_id=capture_run_id, capture_run_attempt=capture_run_attempt,
        security_run_id=security_run_id, security_run_attempt=security_run_attempt,
    )
    app_dir = app_dir.resolve(strict=True)
    progress["stage"] = "release_validation"
    if _pointer(app_dir, "current") != evidence_value["pointers"].get("current") or _pointer(app_dir, "previous") != evidence_value["pointers"].get("previous"):
        raise EvidenceError("release pointers changed after evidence capture")
    current_operation, current_operation_sha = _read_receipt(app_dir / "shared/.release-operation.json")
    current_systemd, current_systemd_sha = _read_receipt(app_dir / "shared/.release-systemd-state.json")
    receipts = evidence_value["receipts"]
    if current_operation_sha != receipts.get("operation_sha256") or current_systemd_sha != receipts.get("systemd_sha256"):
        raise EvidenceError("release receipts changed after evidence capture")
    if receipts.get("transaction_state") == "p12_sidecar_only":
        p12_state = _validate_p12_sidecar_only_context(
            app_dir, evidence_value["pointers"].get("current"),
            evidence_value["pointers"].get("previous"), current_operation,
            current_systemd, current_systemd_sha,
        )
        if (
            p12_state["candidate_release"] != receipts.get("candidate_release")
            or p12_state["candidate_identity"] != receipts.get("candidate_identity")
            or p12_state["candidate_source_sha"] != receipts.get("candidate_source_sha")
            or p12_state["peer"] != receipts.get("peer")
            or p12_state["peer_identity"] != receipts.get("peer_identity")
        ):
            raise EvidenceError("fixed P12 release identity changed after evidence capture")
        candidate_source_sha = P12_SOURCE_SHA
    elif receipts.get("transaction_state") == "idle":
        if current_operation is not None or current_systemd is not None:
            raise EvidenceError("release transaction receipt presence changed")
        candidate_source_sha = _validate_transaction_context(
            app_dir, evidence_value["pointers"].get("current"),
            evidence_value["pointers"].get("previous"), current_operation, current_systemd,
        )
    elif current_operation is None or (current_systemd is not None) != receipts.get("companion_present"):
        raise EvidenceError("release transaction receipt presence changed")
    else:
        candidate_source_sha = _validate_transaction_context(
            app_dir, evidence_value["pointers"].get("current"),
            evidence_value["pointers"].get("previous"), current_operation, current_systemd,
        )
    if candidate_source_sha != receipts.get("candidate_source_sha"):
        raise EvidenceError("release candidate source changed after evidence capture")
    progress["stage"] = "timer_validation"
    timer_expected = evidence_value["timer"]
    p12_timer_guard = receipts.get("transaction_state") == "p12_sidecar_only"
    timer_next_elapse = evidence_value.get("timer_next_elapse") if p12_timer_guard else None
    if p12_timer_guard:
        _require_p12_timer_contract()
        if (not isinstance(timer_next_elapse, str)
                or _timer_next_elapse() != timer_next_elapse):
            raise EvidenceError("fixed P12 maintenance timer deadline changed after capture")
        _require_p12_timer_headroom(timer_next_elapse)
    timer_was_active = timer_expected["ActiveState"] == "active"
    timer_was_enabled = timer_expected["UnitFileState"] == "enabled"
    timer_unchanged_stopped = not timer_was_active and timer_expected["ActiveState"] == "inactive" and timer_expected["UnitFileState"] in {"disabled", "masked"}
    if not ((timer_was_active and timer_was_enabled) or timer_unchanged_stopped):
        raise EvidenceError("maintenance timer state is not eligible for acknowledgement")
    host_id = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    progress["stage"] = "acknowledgement_validation"
    acknowledgement_path = _acknowledgement_path(
        app_dir, source_sha, capture_run_id, capture_run_attempt, create=True,
    )
    acknowledgement_present = acknowledgement_path.exists() or acknowledgement_path.is_symlink()
    progress["acknowledgement_may_exist"] = acknowledgement_present
    if acknowledgement_present:
        acknowledgement = _read_acknowledgement(acknowledgement_path)
        if not _ack_matches_evidence(
            acknowledgement, evidence_value, source_sha=source_sha, bundle_sha=bundle_sha,
            evidence_sha=evidence_sha, capture_run_id=capture_run_id,
            capture_run_attempt=capture_run_attempt, security_run_id=security_run_id,
            security_run_attempt=security_run_attempt,
        ) or acknowledgement.get("timer_was_active") is not timer_was_active or acknowledgement.get("timer_was_enabled") is not timer_was_enabled:
            raise EvidenceError("maintenance acknowledgement binding changed")
    else:
        progress["stage"] = "acknowledgement_prepare"
        unit = _systemd_properties(UNIT)
        timer = _systemd_properties(TIMER)
        jobs = _queued_jobs()
        pids = _cgroup_members(unit["ControlGroup"])
        if unit != evidence_value["unit"] or timer != timer_expected or jobs or pids:
            raise EvidenceError("maintenance reset preconditions changed")
        acknowledgement = {
            "schema": 1,
            "kind": "maintenance_failure_acknowledgement",
            "source_sha": source_sha,
            "bundle_sha256": bundle_sha,
            "capture_run_id": capture_run_id,
            "capture_run_attempt": capture_run_attempt,
            "security_run_id": security_run_id,
            "security_run_attempt": security_run_attempt,
            "host_id_sha256": hashlib.sha256(host_id.encode("ascii")).hexdigest(),
            "evidence_sha256": evidence_sha,
            "phase": "prepared",
            "pointers": evidence_value["pointers"],
            "receipts": evidence_value["receipts"],
            "unit": evidence_value["unit"],
            "timer": timer_expected,
            "timer_was_active": timer_was_active,
            "timer_was_enabled": timer_was_enabled,
            "post_reset_unit": None,
        }
        progress["acknowledgement_may_exist"] = True
        progress["acknowledgement_write_started"] = True
        _write_acknowledgement(acknowledgement_path, acknowledgement, create=True)

    if acknowledgement["phase"] == "complete":
        progress["stage"] = "acknowledgement_complete"
        unit = _systemd_properties(UNIT)
        timer = _systemd_properties(TIMER)
        if p12_timer_guard:
            _require_p12_timer_contract()
        if (
            unit != acknowledgement["post_reset_unit"]
            or not _reset_postcondition(unit, acknowledgement["unit"])
            or (timer_was_active and not _timer_snapshot_matches(timer, timer_expected, active=True))
            or (not timer_was_active and timer != timer_expected)
            or (p12_timer_guard and _timer_next_elapse() != timer_next_elapse)
        ):
            raise EvidenceError("completed maintenance acknowledgement state changed")
        return evidence_value

    try:
        progress["stage"] = "reset_precondition"
        unit = _systemd_properties(UNIT)
        timer = _systemd_properties(TIMER)
        jobs = _queued_jobs()
        pids = _cgroup_members(unit["ControlGroup"])
        if jobs or pids or (p12_timer_guard and (
            timer != timer_expected or _timer_next_elapse() != timer_next_elapse
        )):
            raise EvidenceError("maintenance reset preconditions changed")
        if acknowledgement["phase"] == "reset_pending" and _reset_postcondition(unit, acknowledgement["unit"]):
            acknowledgement["phase"] = "unit_reset"
            acknowledgement["post_reset_unit"] = unit
            progress["stage"] = "acknowledgement_update"
            progress["acknowledgement_write_started"] = True
            _write_acknowledgement(acknowledgement_path, acknowledgement, create=False)
        elif acknowledgement["phase"] == "reset_pending":
            progress["stage"] = "reset_precondition"
            raise EvidenceError("maintenance reset outcome is unconfirmed; capture fresh evidence before another attempt")
        elif acknowledgement["phase"] == "unit_reset":
            if unit != acknowledgement["post_reset_unit"] or not _reset_postcondition(unit, acknowledgement["unit"]):
                raise EvidenceError("maintenance post-reset service state changed")
        elif unit != acknowledgement["unit"] or unit["ActiveState"] != "failed" or unit["MainPID"] != "0":
            raise EvidenceError("maintenance failed invocation changed before acknowledgement")

        if acknowledgement["phase"] == "prepared":
            if p12_timer_guard:
                _require_p12_timer_contract()
            timer = _systemd_properties(TIMER)
            if timer_was_active and not p12_timer_guard:
                if _timer_snapshot_matches(timer, timer_expected, active=True):
                    result = _run([SYSTEMCTL, "stop", TIMER], maximum=4096)
                    if result.returncode != 0:
                        raise EvidenceError("fixed maintenance timer pause failed")
                elif not _timer_snapshot_matches(timer, timer_expected, active=False):
                    raise EvidenceError("maintenance timer is not safely paused")
                timer = _systemd_properties(TIMER)
                if not _timer_snapshot_matches(timer, timer_expected, active=False):
                    raise EvidenceError("maintenance timer pause postcondition failed")
            elif timer != timer_expected:
                raise EvidenceError("maintenance timer changed before acknowledgement")
            unit = _systemd_properties(UNIT)
            timer = _systemd_properties(TIMER)
            jobs = _queued_jobs()
            pids = _cgroup_members(unit["ControlGroup"])
            if (
                unit != acknowledgement["unit"]
                or unit["ActiveState"] != "failed"
                or unit["MainPID"] != "0"
                or jobs
                or pids
                or (p12_timer_guard and (
                    timer != timer_expected or _timer_next_elapse() != timer_next_elapse
                ))
                or (timer_was_active and not p12_timer_guard
                    and not _timer_snapshot_matches(timer, timer_expected, active=False))
                or (not timer_was_active and timer != timer_expected)
            ):
                raise EvidenceError("maintenance reset preconditions changed")
            acknowledgement["phase"] = "reset_pending"
            progress["stage"] = "acknowledgement_pending"
            progress["acknowledgement_write_started"] = True
            _write_acknowledgement(acknowledgement_path, acknowledgement, create=False)
            progress["stage"] = "reset_command"
            progress["reset_command_started"] = True
            reset_result = _run([SYSTEMCTL, "reset-failed", UNIT], maximum=4096)
            progress["stage"] = "reset_postcondition"
            if p12_timer_guard:
                _require_p12_timer_contract()
            unit_after = _systemd_properties(UNIT)
            jobs_after = _queued_jobs()
            pids_after = _cgroup_members(unit_after["ControlGroup"])
            if not _reset_postcondition(unit_after, acknowledgement["unit"]) or jobs_after or pids_after:
                if reset_result.returncode != 0:
                    raise EvidenceError("fixed maintenance reset failed")
                raise EvidenceError("maintenance reset postcondition failed")
            acknowledgement["phase"] = "unit_reset"
            acknowledgement["post_reset_unit"] = unit_after
            progress["stage"] = "acknowledgement_update"
            progress["acknowledgement_write_started"] = True
            _write_acknowledgement(acknowledgement_path, acknowledgement, create=False)
    finally:
        prior_stage = progress.get("stage")
        prior_exception_active = sys.exc_info()[0] is not None
        if timer_was_active and not p12_timer_guard:
            progress["stage"] = "timer_restore"
            timer_now = _systemd_properties(TIMER)
            if _timer_snapshot_matches(timer_now, timer_expected, active=False):
                restore = _run([SYSTEMCTL, "start", TIMER], maximum=4096)
                restored = _systemd_properties(TIMER)
                if restore.returncode != 0 or not _timer_snapshot_matches(restored, timer_expected, active=True):
                    raise EvidenceError("maintenance timer restoration failed")
            elif not _timer_snapshot_matches(timer_now, timer_expected, active=True):
                raise EvidenceError("maintenance timer restoration state is unsafe")
        elif p12_timer_guard:
            progress["stage"] = "timer_restore"
            _require_p12_timer_contract()
            timer_now = _systemd_properties(TIMER)
            if (not _timer_snapshot_matches(timer_now, timer_expected, active=True)
                    or _timer_next_elapse() != timer_next_elapse):
                raise EvidenceError("fixed P12 maintenance timer changed during acknowledgement")
        if prior_exception_active:
            progress["stage"] = prior_stage

    progress["stage"] = "acknowledgement_complete"
    if p12_timer_guard:
        _require_p12_timer_contract()
        if (_systemd_properties(TIMER) != timer_expected
                or _timer_next_elapse() != timer_next_elapse):
            raise EvidenceError("fixed P12 maintenance timer changed after acknowledgement")
    elif acknowledgement["phase"] == "unit_reset" and timer_was_active:
        timer = _systemd_properties(TIMER)
        if not _timer_snapshot_matches(timer, timer_expected, active=True):
            raise EvidenceError("maintenance timer restoration is incomplete")
    elif not timer_was_active and _systemd_properties(TIMER) != timer_expected:
        raise EvidenceError("maintenance timer state changed")
    acknowledgement["phase"] = "complete"
    progress["acknowledgement_write_started"] = True
    _write_acknowledgement(acknowledgement_path, acknowledgement, create=False)
    return evidence_value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Private maintenance failure evidence and guarded reset")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("capture_maintenance_failure", "reset_maintenance_failed"):
        command = commands.add_parser(action)
        command.add_argument("--app-dir", type=Path, required=True)
        command.add_argument("--source-sha", required=True)
        command.add_argument("--bundle-sha", required=True)
        if action == "capture_maintenance_failure":
            command.add_argument("--capture-run-id", required=True)
            command.add_argument("--capture-run-attempt", required=True)
            command.add_argument("--security-run-id", required=True)
            command.add_argument("--security-run-attempt", required=True)
        else:
            command.add_argument("--evidence-sha256", required=True)
            command.add_argument("--capture-run-id", required=True)
            command.add_argument("--capture-run-attempt", required=True)
            command.add_argument("--security-run-id", required=True)
            command.add_argument("--security-run-attempt", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args: argparse.Namespace | None = None
    output: Path | None = None
    reset_progress: dict[str, Any] = {
        "stage": "helper_input",
        "acknowledgement_may_exist": "unknown",
        "acknowledgement_write_started": False,
        "reset_command_started": False,
    }
    try:
        args = _parser().parse_args(argv)
        if args.action == "capture_maintenance_failure":
            output = _durable_evidence_path(
                args.app_dir, args.source_sha, args.capture_run_id,
                args.capture_run_attempt, create=True,
            )
            digest, payload = capture(
                app_dir=args.app_dir, source_sha=args.source_sha,
                bundle_sha=args.bundle_sha, output=output,
                capture_run_id=args.capture_run_id,
                capture_run_attempt=args.capture_run_attempt,
                security_run_id=args.security_run_id,
                security_run_attempt=args.security_run_attempt,
            )
            marker = (
                "MAINTENANCE_EVIDENCE schema=1 status=captured "
                f"evidence_sha256={digest} service_state=failed invocation_bound=true "
                f"timer_active={str(payload['timer']['ActiveState'] == 'active').lower()} "
                f"timer_enabled={str(payload['timer']['UnitFileState'] == 'enabled').lower()} "
                f"queued_job_count={len(payload['queued_jobs'])} "
                f"cgroup_member_count={len(payload['cgroup_pids'])} "
                "host_bound=true historical_cause=unknown"
            )
            if payload["receipts"]["transaction_state"] == "p12_sidecar_only":
                marker += (
                    f" transaction_state=p12_sidecar_only sidecar_sha256={P12_SIDECAR_SHA256}"
                    " timer_catchup_guard=passed"
                )
            print(marker)
            return 0
        reset_progress["stage"] = "helper_input"
        evidence_path = _durable_evidence_path(
            args.app_dir, args.source_sha, args.capture_run_id,
            args.capture_run_attempt, create=False,
        )
        reset_evidence = reset_failed(
            app_dir=args.app_dir, source_sha=args.source_sha, bundle_sha=args.bundle_sha,
            evidence=evidence_path, evidence_sha=args.evidence_sha256,
            capture_run_id=args.capture_run_id,
            capture_run_attempt=args.capture_run_attempt,
            security_run_id=args.security_run_id,
            security_run_attempt=args.security_run_attempt,
            diagnostic_progress=reset_progress,
        )
        marker = "MAINTENANCE_RESET schema=1 status=complete mode=current_state_acknowledgement unit=deadlock-maintenance.service"
        if reset_evidence["receipts"]["transaction_state"] == "p12_sidecar_only":
            marker += (
                f" transaction_state=p12_sidecar_only sidecar_sha256={P12_SIDECAR_SHA256}"
                " timer_catchup_guard=passed"
            )
        print(marker)
        return 0
    except Exception as exc:
        diagnostic_written = False
        if args is not None and args.action == "capture_maintenance_failure" and output is not None:
            try:
                payload = _diagnostic_payload(args, exc)
                raw = (json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                _atomic_private_file(output, raw)
                diagnostic_written = True
            except Exception:
                pass
        if diagnostic_written:
            stage, code = _diagnostic_class(exc)
            print(f"MAINTENANCE_EVIDENCE schema=1 status=diagnostic stage={stage} error_code={code} private=true", file=sys.stderr)
        elif args is not None and args.action == "reset_maintenance_failed":
            print(_reset_diagnostic_marker(reset_progress, exc), file=sys.stderr)
        else:
            print("MAINTENANCE_EVIDENCE schema=1 status=failed error_code=capture_guard_failed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
