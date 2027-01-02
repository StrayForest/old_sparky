#!/usr/bin/env python3
"""Run full browser acceptance against the exact immutable release artifact.

This runner intentionally receives no production credentials.  It creates a
short-lived test database runtime, exposes it only on a private canonical TLS
origin, and emits a closed receipt after fixture cleanup has been proven.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
import http.client

if __package__ == "tools":
    from tools import platform_candidate_acceptance_handoff as handoff
    from tools import platform_candidate_baseline as candidate_baseline
    from tools.platform_validate_release_artifact import (
        LIVE_QA_SANDBOX_SHA256,
        LIVE_QA_SANDBOX_SIZE,
    )
else:
    import platform_candidate_acceptance_handoff as handoff
    import platform_candidate_baseline as candidate_baseline
    from platform_validate_release_artifact import (
        LIVE_QA_SANDBOX_SHA256,
        LIVE_QA_SANDBOX_SIZE,
    )


SHA_RE = re.compile(r"^[a-f0-9]{40}$")
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
SLUG_RE = re.compile(r"^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[a-f0-9]{12}$")
ORIGIN = "https://candidate.local.test:8443"
# Candidate acceptance failed on the parent. Its predecessor remains installed
# and owns maintenance. The older content receipts grant no deployment authority.
_FAILED_ACCEPTANCE_SOURCE = "43a80b0511078639d18a9fa8aedf1fe5f2dffd0e"
_FAILED_ACCEPTANCE_RUN = "53274755443"
_RETAINED_BASELINE = {
    "source_sha": "75f96f00966be913eb0dae949021d099e9050e87",
    "release_slug": "gha-53270184348-1-75f96f00966b",
    "artifact_sha256": "0404334be61590b4f77bcd2f145d150b42163fe66b803bd4b5039211fa4fd5d2",
    "release_json_sha256": "66a0ddfcc7ec461a517be14440d79d18b5325483316d683f2b2b06730b03b2bc",
    "outer_artifact_id": "18455270160",
    "outer_artifact_digest": "sha256:2cba4592e4a85ede6fa26688a9a91688d68e0bb1a3ae1cd60191a00b99e75959",
    "run_id": "53270184348",
    "run_attempt": "1",
}
_PUBLIC_JOURNEYS = (
    "candidate:artifact-identity",
    "candidate:anonymous-public-routes",
    "candidate:public-content-rendering",
)
_PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
_CANDIDATE_FIXTURE_CREATED_COUNTS = {
    "users": 14,
    "sessions": 42,
    "player_profiles": 14,
    "deadlock_profiles": 14,
    "tournaments": 2,
    "redis_keys": 8,
}
_CANDIDATE_FIXTURE_ABSENCE_COUNTS = {
    "users": 0,
    "sessions": 0,
    "player_profiles": 0,
    "deadlock_profiles": 0,
    "tournaments": 0,
    "audit_logs": 0,
    "redis_keys": 0,
}
REQUIRED_JOURNEYS = [
    f"{journey}@{project}"
    for project in _PROJECTS
    for journey in _PUBLIC_JOURNEYS
    ] + ["candidate:user-workflow@desktop-chromium"]
MAX_ARCHIVE_BYTES = 2_000_000_000
_CANDIDATE_WORKER_QUEUE = "deadlock-platform-default"
_CANDIDATE_TASK_WORKER_ENV_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "PYTHONPATH", "PLATFORM_ROOT_DIR",
    "PLATFORM_APP_DIR", "PLATFORM_SHARED_DIR", "PLATFORM_PYTHON_BIN",
    "PLATFORM_ENVIRONMENT", "PLATFORM_LOG_LEVEL", "PLATFORM_DATABASE_URL",
    "PLATFORM_DB_SCHEMA", "PLATFORM_REDIS_URL", "PLATFORM_CELERY_BROKER_URL",
    "PLATFORM_CELERY_RESULT_BACKEND",
)
_CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV = "PLATFORM_CANDIDATE_REDIS_BASELINE_SERVICE_ID"
_CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV = "PLATFORM_CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID"
_CANDIDATE_REDIS_PORTS = (6379, 6380)
_CANDIDATE_WORKER_READINESS_SCRIPT = (
    "import sys; "
    "from apps.platform_worker.worker import celery_app; "
    "node = sys.argv[1]; "
    "inspect = celery_app.control.inspect(timeout=5, destination=[node]); "
    "pings = inspect.ping() or {}; queues = inspect.active_queues() or {}; "
    "active = queues.get(node); "
    "ready = (pings == {node: {'ok': 'pong'}} and isinstance(active, list) "
    "and len(active) == 1 and isinstance(active[0], dict) "
    "and active[0].get('name') == 'deadlock-platform-default'); "
    "raise SystemExit(0 if ready else 1)"
)
CHROMIUM_SANDBOX_INSTALL_ROOT = Path("/usr/local/lib")
CHROMIUM_SANDBOX_DIRECTORY_MODE = 0o711
CHROMIUM_SANDBOX_FILE_MODE = 0o4755
CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT = r'''
import hashlib, json, os, re, stat, sys
from pathlib import Path

BASE = Path("/usr/local/lib")
RELATIVE = Path("chromium-1228/chrome-linux64/chrome_sandbox")
EXPECTED_SIZE = 15232
EXPECTED_SHA256 = "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
RUN_ID = re.compile(r"^[1-9][0-9]{0,31}-[1-9][0-9]{0,8}$")
RUNTIME_TOKEN = re.compile(r"^[a-f0-9]{32}$")
PROTOCOL_PREFIX = "OSCS1:"
DIAGNOSTIC_REASONS = {
    "request_invalid", "root_parent_unsafe", "source_unavailable", "source_identity",
    "source_hash_mismatch", "destination_collision", "privileged_permission", "copy_failed",
    "copy_identity", "copy_hash_mismatch", "helper_mode_failed", "runtime_directory_failed",
    "cleanup_identity", "cleanup_failed", "internal_error",
}
CURRENT_STAGE = "request"
if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
    sys.stdout.write(PROTOCOL_PREFIX + "request_invalid\n")
    raise SystemExit(1)
O_DIRECTORY = os.O_DIRECTORY
O_NOFOLLOW = os.O_NOFOLLOW

def fail(reason="internal_error"):
    if reason not in DIAGNOSTIC_REASONS:
        reason = "internal_error"
    sys.stdout.write(PROTOCOL_PREFIX + reason + "\n")
    sys.stdout.flush()
    raise SystemExit(1)

def open_directory(path, require_root=False, invalid_reason="internal_error"):
    raw = str(path)
    normalized = os.path.normpath(raw)
    if not os.path.isabs(raw) or raw != normalized:
        fail(invalid_reason)
    descriptor = os.open("/", os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        for component in Path(raw).parts[1:]:
            if component in {"", ".", ".."}:
                fail(invalid_reason)
            child = os.open(component, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=descriptor)
            item = os.fstat(child)
            if not stat.S_ISDIR(item.st_mode) or (require_root and (item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022)):
                os.close(child)
                fail(invalid_reason)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise

def check_root_parent(path):
    global CURRENT_STAGE
    CURRENT_STAGE = "root_parent"
    descriptor = open_directory(path, require_root=True, invalid_reason="root_parent_unsafe")
    try:
        item = os.fstat(descriptor)
        if not stat.S_ISDIR(item.st_mode) or item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022:
            fail("root_parent_unsafe")
    finally:
        os.close(descriptor)

def role_ok(value):
    return isinstance(value, str) and value in {"target", "baseline"}

def runtime_name(run_id, role, token):
    return "oldsparky-candidate-chromium-sandbox-" + run_id + "-" + role + "-" + token

def ownership_marker(run_id, role, token):
    return ("platform-candidate-chromium-sandbox-v1\n" + run_id + "\n" + role + "\n" + token + "\n").encode("ascii")

def same_identity(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)

def rollback_install(base_fd, directory_name, directory_identity, marker_identity, helper_identity):
    if directory_identity is None:
        return
    try:
        current = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
        if not stat.S_ISDIR(current.st_mode) or not same_identity(current, directory_identity):
            return
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        try:
            opened = os.fstat(directory_fd)
            if not same_identity(opened, directory_identity):
                return
            for name, identity in (("chrome_sandbox", helper_identity), (".owner", marker_identity)):
                if identity is None:
                    continue
                try:
                    item = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_nlink != 1 or not same_identity(item, identity):
                    return
                os.unlink(name, dir_fd=directory_fd)
            if os.listdir(directory_fd):
                return
        finally:
            os.close(directory_fd)
        os.rmdir(directory_name, dir_fd=base_fd)
        os.fsync(base_fd)
    except OSError:
        return

def source_bytes(browser_cache_root, runner_temp, runner_uid, role):
    global CURRENT_STAGE
    CURRENT_STAGE = "source"
    if (not isinstance(browser_cache_root, str) or not os.path.isabs(browser_cache_root)
            or not isinstance(runner_temp, str) or not os.path.isabs(runner_temp)):
        fail("source_identity")
    if (os.path.normpath(browser_cache_root) != browser_cache_root
            or os.path.normpath(runner_temp) != runner_temp):
        fail("source_identity")
    cache_path = Path(browser_cache_root)
    temp_path = Path(runner_temp)
    expected_cache = {
        "target": "platform-candidate-playwright-browsers",
        "baseline": "platform-baseline-playwright-browsers",
    }.get(role)
    if expected_cache is None or cache_path.parent != temp_path or cache_path.name != expected_cache:
        fail("source_identity")
    temp_fd = open_directory(runner_temp, invalid_reason="source_identity")
    try:
        temp_info = os.fstat(temp_fd)
        if not stat.S_ISDIR(temp_info.st_mode) or temp_info.st_uid != runner_uid:
            fail("source_identity")
    finally:
        os.close(temp_fd)
    directory_fd = open_directory(browser_cache_root, invalid_reason="source_identity")
    root_info = os.fstat(directory_fd)
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != runner_uid:
        os.close(directory_fd)
        fail("source_identity")
    try:
        for component in RELATIVE.parts[:-1]:
            child = os.open(component, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child
        fd = os.open(RELATIVE.parts[-1], os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != runner_uid or before.st_nlink != 1 or before.st_size != EXPECTED_SIZE:
            fail("source_identity")
        chunks = []
        remaining = EXPECTED_SIZE + 1
        while remaining:
            chunk = os.read(fd, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(fd)
        data = b"".join(chunks)
        if (before.st_dev, before.st_ino, before.st_size) != (after.st_dev, after.st_ino, after.st_size):
            fail("source_identity")
        if len(data) != EXPECTED_SIZE or hashlib.sha256(data).hexdigest() != EXPECTED_SHA256:
            fail("source_hash_mismatch")
        return data
    finally:
        os.close(fd)

def install(value):
    global CURRENT_STAGE
    CURRENT_STAGE = "request"
    if (
        set(value) != {
            "action", "browser_cache_root", "runner_temp", "run_id", "role", "runner_uid", "runtime_token"
        }
        or not isinstance(value["run_id"], str) or RUN_ID.fullmatch(value["run_id"]) is None
        or not role_ok(value["role"]) or not isinstance(value["runtime_token"], str)
        or RUNTIME_TOKEN.fullmatch(value["runtime_token"]) is None
    ):
        fail("request_invalid")
    if type(value["runner_uid"]) is not int or value["runner_uid"] <= 0:
        fail("request_invalid")
    check_root_parent(BASE)
    data = source_bytes(
        value["browser_cache_root"], value["runner_temp"], value["runner_uid"], value["role"]
    )
    CURRENT_STAGE = "root_parent"
    base_fd = open_directory(BASE, require_root=True, invalid_reason="root_parent_unsafe")
    directory_name = runtime_name(value["run_id"], value["role"], value["runtime_token"])
    directory_fd = None
    marker_fd = None
    helper_fd = None
    directory_identity = None
    marker_identity = None
    helper_identity = None
    try:
        CURRENT_STAGE = "destination"
        os.mkdir(directory_name, 0o700, dir_fd=base_fd)
        directory_identity = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        if not same_identity(os.fstat(directory_fd), directory_identity):
            fail("copy_identity")
        os.fchown(directory_fd, 0, 0)
        CURRENT_STAGE = "staging"
        marker_fd = os.open(".owner", os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        marker_identity = os.fstat(marker_fd)
        marker = ownership_marker(value["run_id"], value["role"], value["runtime_token"])
        marker_view = memoryview(marker)
        while marker_view:
            written = os.write(marker_fd, marker_view)
            if written <= 0:
                fail("copy_failed")
            marker_view = marker_view[written:]
        os.fsync(marker_fd)
        os.close(marker_fd)
        marker_fd = None
        helper_fd = os.open("chrome_sandbox", os.O_RDWR | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o700, dir_fd=directory_fd)
        helper_identity = os.fstat(helper_fd)
        os.fchown(helper_fd, 0, 0)
        view = memoryview(data)
        while view:
            written = os.write(helper_fd, view)
            if written <= 0:
                fail("copy_failed")
            view = view[written:]
        os.fsync(helper_fd)
        before_mode = os.fstat(helper_fd)
        os.lseek(helper_fd, 0, os.SEEK_SET)
        copied = bytearray()
        while True:
            chunk = os.read(helper_fd, 4096)
            if not chunk:
                break
            copied.extend(chunk)
        if (
            not stat.S_ISREG(before_mode.st_mode) or before_mode.st_uid != 0 or before_mode.st_gid != 0
            or before_mode.st_nlink != 1 or stat.S_IMODE(before_mode.st_mode) != 0o700
            or before_mode.st_size != EXPECTED_SIZE
        ):
            fail("copy_identity")
        if hashlib.sha256(copied).hexdigest() != EXPECTED_SHA256:
            fail("copy_hash_mismatch")
        CURRENT_STAGE = "helper_mode"
        os.fchmod(helper_fd, 0o4755)
        os.fsync(helper_fd)
        after_mode = os.fstat(helper_fd)
        if (
            not stat.S_ISREG(after_mode.st_mode) or after_mode.st_uid != 0 or after_mode.st_gid != 0
            or after_mode.st_nlink != 1 or stat.S_IMODE(after_mode.st_mode) != 0o4755
            or after_mode.st_size != EXPECTED_SIZE
        ):
            fail("helper_mode_failed")
        CURRENT_STAGE = "runtime_directory"
        os.fchmod(directory_fd, 0o711)
        os.fsync(directory_fd)
        os.fsync(base_fd)
    except BaseException:
        rollback_install(base_fd, directory_name, directory_identity, marker_identity, helper_identity)
        raise
    finally:
        if helper_fd is not None:
            os.close(helper_fd)
        if marker_fd is not None:
            os.close(marker_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(base_fd)

def cleanup(value):
    global CURRENT_STAGE
    CURRENT_STAGE = "request"
    if (
        set(value) != {"action", "run_id", "role", "runtime_token"}
        or not isinstance(value["run_id"], str) or RUN_ID.fullmatch(value["run_id"]) is None
        or not role_ok(value["role"]) or not isinstance(value["runtime_token"], str)
        or RUNTIME_TOKEN.fullmatch(value["runtime_token"]) is None
    ):
        fail("request_invalid")
    check_root_parent(BASE)
    CURRENT_STAGE = "cleanup"
    base_fd = open_directory(BASE, require_root=True, invalid_reason="root_parent_unsafe")
    directory_name = runtime_name(value["run_id"], value["role"], value["runtime_token"])
    try:
        directory_info = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.close(base_fd)
        return
    try:
        if (
            not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != 0 or directory_info.st_gid != 0
            or stat.S_IMODE(directory_info.st_mode) not in {0o700, 0o711}
        ):
            fail("cleanup_identity")
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        try:
            entries = os.listdir(directory_fd)
            if ".owner" not in entries or len(entries) not in {1, 2} or set(entries) - {"chrome_sandbox", ".owner"}:
                fail("cleanup_identity")
            marker_info = os.stat(".owner", dir_fd=directory_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != 0 or marker_info.st_gid != 0
                or marker_info.st_nlink != 1 or stat.S_IMODE(marker_info.st_mode) != 0o600
            ):
                fail("cleanup_identity")
            marker_fd = os.open(".owner", os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
            try:
                marker_opened = os.fstat(marker_fd)
                marker_bytes = os.read(marker_fd, 256)
                if not same_identity(marker_info, marker_opened) or marker_bytes != ownership_marker(
                    value["run_id"], value["role"], value["runtime_token"]
                ):
                    fail("cleanup_identity")
            finally:
                os.close(marker_fd)
            if "chrome_sandbox" in entries:
                item = os.stat("chrome_sandbox", dir_fd=directory_fd, follow_symlinks=False)
                mode = stat.S_IMODE(item.st_mode)
                if (
                    not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_gid != 0
                    or item.st_nlink != 1 or mode not in {0o700, 0o4755}
                    or item.st_size > EXPECTED_SIZE or (mode == 0o4755 and item.st_size != EXPECTED_SIZE)
                ):
                    fail("cleanup_identity")
                helper_fd = os.open("chrome_sandbox", os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    helper_opened = os.fstat(helper_fd)
                    if not same_identity(item, helper_opened):
                        fail("cleanup_identity")
                    if mode == 0o4755:
                        digest = hashlib.sha256()
                        for chunk in iter(lambda: os.read(helper_fd, 4096), b""):
                            digest.update(chunk)
                        if digest.hexdigest() != EXPECTED_SHA256:
                            fail("cleanup_identity")
                finally:
                    os.close(helper_fd)
                os.unlink("chrome_sandbox", dir_fd=directory_fd)
            os.unlink(".owner", dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        os.rmdir(directory_name, dir_fd=base_fd)
        os.fsync(base_fd)
    finally:
        os.close(base_fd)

try:
    value = json.load(sys.stdin)
    if not isinstance(value, dict):
        fail("request_invalid")
    action = value.get("action")
    if action == "install":
        install(value)
    elif action == "cleanup":
        cleanup(value)
    else:
        fail("request_invalid")
except SystemExit:
    raise
except (json.JSONDecodeError, UnicodeDecodeError):
    fail("request_invalid")
except FileExistsError:
    fail("destination_collision" if CURRENT_STAGE == "destination" else "cleanup_failed")
except PermissionError:
    fail("privileged_permission")
except OSError:
    failure = {
        "root_parent": "root_parent_unsafe", "source": "source_unavailable",
        "destination": "privileged_permission", "staging": "copy_failed",
        "helper_mode": "helper_mode_failed", "runtime_directory": "runtime_directory_failed",
        "cleanup": "cleanup_failed",
    }.get(CURRENT_STAGE, "internal_error")
    fail(failure)
except Exception:
    fail("internal_error")
'''
CANDIDATE_SANDBOX_HELPER_REASONS = frozenset({
    "request_invalid",
    "root_parent_unsafe",
    "source_unavailable",
    "source_identity",
    "source_hash_mismatch",
    "destination_collision",
    "privileged_permission",
    "copy_failed",
    "copy_identity",
    "copy_hash_mismatch",
    "helper_mode_failed",
    "runtime_directory_failed",
    "cleanup_identity",
    "cleanup_failed",
    "internal_error",
})
CANDIDATE_ERROR_STAGES = frozenset({
    "candidate_acceptance",
    "runner_identity",
    "candidate_artifact",
    "chromium_sandbox_request",
    "chromium_sandbox_source",
    "chromium_sandbox_precondition",
    "chromium_sandbox_install",
    "chromium_sandbox_staging",
    "chromium_sandbox_validation",
    "chromium_sandbox_cleanup",
    "browser_environment",
    "browser_trust",
    "database_migration",
    "database_binding",
    "candidate_services",
    "candidate_gateway",
    "public_fixture",
    "browser_journeys",
    "candidate_report",
    "candidate_cleanup",
})
CANDIDATE_ERROR_REASONS = frozenset({
    "candidate_error",
    "unexpected_error",
    "command_failed",
    "command_timeout",
    "command_unavailable",
    "identity_mismatch",
    "artifact_unavailable",
    "artifact_size_invalid",
    "artifact_digest_mismatch",
    "artifact_staging_failed",
    "artifact_validation_failed",
    "venv_create_failed",
    "offline_wheel_install_failed",
    "release_identity_invalid",
    "baseline_runtime_proof_invalid",
    "privileged_exit",
    "privileged_protocol",
    "privileged_unavailable",
    "privileged_timeout",
    "helper_unavailable",
    "helper_identity",
    "helper_metadata",
    "no_new_privileges",
    "runtime_directory_invalid",
    "mount_unavailable",
    "mount_nosuid",
    "mount_noexec",
    "browser_cache_unavailable",
    "browser_cache_invalid",
    "browser_cache_outside_temp",
    "browser_sandbox_path_invalid",
    "host_alias_failed",
    "certificate_failed",
    "nss_database_failed",
    "migration_failed",
    "migration_head_unavailable",
    "migration_head_invalid",
    "migration_head_mismatch",
    "database_identity_unavailable",
    "database_identity_invalid",
    "database_binding_invalid",
    "database_binding_mismatch",
    "api_start_failed",
    "web_start_failed",
    "worker_start_failed",
    "worker_readiness_failed",
    "worker_unavailable",
    "service_readiness_failed",
    "gateway_setup_failed",
    "fixture_setup_failed",
    "browser_journeys_failed",
    "report_invalid",
    "cleanup_failed",
    "postgres_service_id",
    "postgres_service_inspect",
    "postgres_service_state",
    "postgres_service_endpoint",
    "redis_service_id",
    "redis_service_inspect",
    "redis_service_state",
    "redis_service_endpoint",
    "redis_identity_unavailable",
    "redis_identity_invalid",
    *CANDIDATE_SANDBOX_HELPER_REASONS,
})
CANDIDATE_CLEANUP_COMPONENTS = frozenset({
    "workspace",
    "gateway",
    "gateway_thread",
    "candidate_processes",
    "browser_processes",
    "fixture",
    "session",
    "hosts",
    "ca",
    "chromium_sandbox",
})
CANDIDATE_CLEANUP_OUTCOMES = frozenset({
    "identity_invalid",
    "unsafe_root",
    "identity_mismatch",
    "foreign_owner",
    "cross_device",
    "unsafe_entry",
    "state_unavailable",
    "scan_failed",
    "mode_update_failed",
    "remove_failed",
    "remains",
    "cleanup_failed",
    "deferred",
    "not_empty",
    "shutdown_failed",
    "close_failed",
    "join_failed",
    "restore_failed",
    "unlink_failed",
})


class CandidateError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        stage_code: str = "candidate_acceptance",
        reason_code: str = "candidate_error",
    ) -> None:
        super().__init__(message)
        self.stage_code = stage_code if stage_code in CANDIDATE_ERROR_STAGES else "candidate_acceptance"
        self.reason_code = reason_code if reason_code in CANDIDATE_ERROR_REASONS else "candidate_error"
        self.cleanup_failed = False
        self.cleanup_component: str | None = None
        self.cleanup_outcome: str | None = None


def _validate_security_provenance_requirement(
    workflow_mode: str,
    security_digest: str,
) -> None:
    if workflow_mode not in {"deploy", "recovery-deploy", "baseline-reconcile"}:
        return
    if not security_digest or not HEX_RE.fullmatch(
        security_digest.removeprefix("sha256:")
    ):
        raise CandidateError(
            "candidate release lacks valid exact security provenance",
            stage_code="candidate_artifact",
            reason_code="identity_mismatch",
        )


def _validate_baseline_runtime_proof_policy(
    workflow_mode: str,
    proof_digest: str,
    proof_required: str | None,
) -> None:
    if proof_required not in (None, "true", "false"):
        raise CandidateError(
            "baseline runtime proof requirement is malformed",
            stage_code="candidate_artifact",
            reason_code="baseline_runtime_proof_invalid",
        )
    if proof_digest and not HEX_RE.fullmatch(proof_digest.removeprefix("sha256:")):
        raise CandidateError(
            "baseline runtime proof digest is malformed",
            stage_code="candidate_artifact",
            reason_code="baseline_runtime_proof_invalid",
        )
    if workflow_mode == "baseline-reconcile" and proof_required != "false" and not proof_digest:
        raise CandidateError(
            "candidate release lacks required baseline runtime proof",
            stage_code="candidate_artifact",
            reason_code="baseline_runtime_proof_invalid",
        )


def _validate_candidate_acceptance_ci_identity(args: argparse.Namespace) -> None:
    expected_job = {
        "target": "target-candidate-acceptance",
        "baseline": "baseline-candidate-acceptance",
    }.get(args.role)
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REPOSITORY") != "StrayForest/old_sparky"
        or os.environ.get("GITHUB_WORKFLOW") != "Platform production deploy"
        or os.environ.get("GITHUB_JOB") != expected_job
        or not re.fullmatch(r"[1-9][0-9]{0,31}", args.github_run_id)
        or not re.fullmatch(r"[1-9][0-9]{0,8}", args.github_run_attempt)
        or os.environ.get("GITHUB_RUN_ID") != args.github_run_id
        or os.environ.get("GITHUB_RUN_ATTEMPT") != args.github_run_attempt
    ):
        raise CandidateError(
            "candidate acceptance requires its exact GitHub Actions job identity",
            stage_code="runner_identity",
            reason_code="identity_mismatch",
        )


def _retained_fixture_authorized(args: argparse.Namespace) -> bool:
    """Only the verified automatic successor may consume the retained public responses."""
    target = os.environ.get("TARGET_SHA", "")
    raw = os.environ.get("ARCHIVE_ORIGINS", "")
    if (
        args.role not in {"target", "baseline"}
        or args.workflow_mode != "deploy" or os.environ.get("WORKFLOW_MODE") != "deploy"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_REF") != "refs/heads/dev"
        or os.environ.get("GITHUB_ACTOR") != "github-actions[bot]"
        or not SHA_RE.fullmatch(target) or os.environ.get("GITHUB_SHA") != target
        or os.environ.get("TARGET_FIRST_PARENT_SHA") != _FAILED_ACCEPTANCE_SOURCE
        or target in {_FAILED_ACCEPTANCE_SOURCE, _RETAINED_BASELINE["source_sha"]}
        or args.github_run_id in {_FAILED_ACCEPTANCE_RUN, _RETAINED_BASELINE["run_id"]}
        or args.github_run_attempt != "1"
        or not raw or len(raw) >= handoff.MAX_ORIGIN_DESCRIPTOR_BYTES
    ):
        return False
    try:
        _validate_candidate_acceptance_ci_identity(args)
        # The Jobs API authenticated the canonical origins including their final newline.
        origins = handoff._validate_origins(
            (raw + "\n").encode("ascii"), os.environ.get("EXPECTED_ARCHIVE_ORIGINS_SHA256", ""), target,
        )
    except (CandidateError, handoff.HandoffError, UnicodeEncodeError):
        return False
    candidate = origins["candidate"]
    served = candidate if args.role == "target" else origins["baseline"]
    return (
        origins["baseline"] == _RETAINED_BASELINE
        and candidate["run_id"] == args.github_run_id
        and candidate["run_attempt"] == args.github_run_attempt
        and served["source_sha"] == args.expected_source_sha
        and served["release_slug"] == args.release_slug
        and served["artifact_sha256"] == args.archive_sha256
        and served["outer_artifact_id"] == args.outer_artifact_id
        and served["outer_artifact_digest"] == args.outer_artifact_digest
    )


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int,
    stage_code: str = "candidate_acceptance", reason_code: str = "command_failed",
) -> None:
    try:
        result = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CandidateError(
            "candidate command timed out",
            stage_code=stage_code,
            reason_code="command_timeout",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate command is unavailable",
            stage_code=stage_code,
            reason_code="command_unavailable",
        ) from exc
    if result.returncode:
        raise CandidateError(
            "candidate command failed",
            stage_code=stage_code,
            reason_code=reason_code,
        )


def _candidate_task_worker_node(run_id: str, role: str) -> str:
    if re.fullmatch(r"[1-9][0-9]{0,31}-[1-9][0-9]{0,8}", run_id) is None or role not in {"target", "baseline"}:
        raise CandidateError(
            "candidate worker identity is malformed",
            stage_code="candidate_services",
            reason_code="worker_start_failed",
        )
    return f"candidate-qa-{run_id}-{role}@localhost"


def _candidate_task_worker_env(source: dict[str, str], *, redis_port: int) -> dict[str, str]:
    if any(key not in source for key in _CANDIDATE_TASK_WORKER_ENV_KEYS):
        raise CandidateError(
            "candidate task worker environment is incomplete",
            stage_code="candidate_services",
            reason_code="worker_start_failed",
        )
    worker_env = {key: source[key] for key in _CANDIDATE_TASK_WORKER_ENV_KEYS}
    worker_env["PLATFORM_RUNTIME_SERVICE"] = "worker"
    worker_env["PLATFORM_WORKER_CONCURRENCY"] = "1"
    redis_url, broker_url, result_backend_url = _candidate_redis_urls(redis_port)
    if (
        worker_env["PLATFORM_ENVIRONMENT"] != "test"
        or worker_env["PLATFORM_DB_SCHEMA"] != "platform"
        or worker_env["PLATFORM_REDIS_URL"] != redis_url
        or worker_env["PLATFORM_CELERY_BROKER_URL"] != broker_url
        or worker_env["PLATFORM_CELERY_RESULT_BACKEND"] != result_backend_url
    ):
        raise CandidateError(
            "candidate task worker environment is not isolated",
            stage_code="candidate_services",
            reason_code="worker_start_failed",
        )
    return worker_env


def _candidate_task_worker_argv(python: Path, node: str) -> list[str]:
    return [
        str(python), "-m", "celery", "-A", "apps.platform_worker.worker:celery_app",
        "worker", "--queues", _CANDIDATE_WORKER_QUEUE, "--concurrency", "1",
        "--hostname", node, "--loglevel", "WARNING",
    ]


def _start_candidate_task_worker(
    python: Path, *, cwd: Path, env: dict[str, str], run_id: str, role: str,
) -> tuple[subprocess.Popen[bytes], str]:
    node = _candidate_task_worker_node(run_id, role)
    try:
        process = subprocess.Popen(
            _candidate_task_worker_argv(python, node), cwd=cwd, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate task worker could not start",
            stage_code="candidate_services",
            reason_code="worker_start_failed",
        ) from exc
    return process, node


def _wait_candidate_task_worker(
    process: subprocess.Popen[bytes], *, python: Path, cwd: Path, env: dict[str, str], node: str,
    timeout: float = 30,
) -> None:
    probe = [str(python), "-c", _CANDIDATE_WORKER_READINESS_SCRIPT, node]
    deadline = time.monotonic() + timeout
    while True:
        if process.poll() is not None:
            raise CandidateError(
                "candidate task worker exited before readiness",
                stage_code="candidate_services",
                reason_code="worker_start_failed",
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CandidateError(
                "candidate task worker did not become ready",
                stage_code="candidate_services",
                reason_code="worker_readiness_failed",
            )
        try:
            result = subprocess.run(
                probe, cwd=cwd, env=env, timeout=min(12, remaining), check=False,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            result = None
        except (OSError, subprocess.SubprocessError) as exc:
            raise CandidateError(
                "candidate task worker readiness is unavailable",
                stage_code="candidate_services",
                reason_code="worker_unavailable",
            ) from exc
        if result is not None and result.returncode == 0:
            return
        if process.poll() is not None:
            raise CandidateError(
                "candidate task worker exited before readiness",
                stage_code="candidate_services",
                reason_code="worker_start_failed",
            )
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))


def _sudo_python(script: str, data: bytes = b"") -> None:
    result = subprocess.run(
        ["sudo", "-n", "/usr/bin/python3", "-I", "-c", script],
        input=data,
        env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
        timeout=30,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise CandidateError("candidate runner host setup failed")


def _candidate_sandbox_failure_stage(reason: str, action: str) -> str:
    if reason == "request_invalid":
        return "chromium_sandbox_request"
    if reason in {"source_unavailable", "source_identity", "source_hash_mismatch"}:
        return "chromium_sandbox_source"
    if reason in {"root_parent_unsafe", "destination_collision"}:
        return "chromium_sandbox_precondition"
    if reason in {"copy_identity", "copy_hash_mismatch"}:
        return "chromium_sandbox_staging"
    if reason in {"cleanup_identity", "cleanup_failed"} or action == "cleanup":
        return "chromium_sandbox_cleanup"
    return "chromium_sandbox_install"


def _sudo_candidate_chromium_sandbox(script: str, data: bytes, *, action: str) -> None:
    if action not in {"install", "cleanup"}:
        raise CandidateError(
            "candidate Chromium sandbox action is invalid",
            stage_code="chromium_sandbox_request",
            reason_code="request_invalid",
        )
    default_stage = "chromium_sandbox_cleanup" if action == "cleanup" else "chromium_sandbox_install"
    try:
        result = subprocess.run(
            ["sudo", "-n", "/usr/bin/python3", "-I", "-c", script],
            input=data,
            env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
            timeout=30,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise CandidateError(
            "candidate Chromium sandbox helper timed out",
            stage_code=default_stage,
            reason_code="privileged_timeout",
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate Chromium sandbox helper is unavailable",
            stage_code=default_stage,
            reason_code="privileged_unavailable",
        ) from exc

    output = result.stdout
    if not isinstance(output, bytes) or len(output) > 128:
        raise CandidateError(
            "candidate Chromium sandbox helper protocol is invalid",
            stage_code=default_stage,
            reason_code="privileged_protocol",
        )
    if result.returncode == 0:
        if output:
            raise CandidateError(
                "candidate Chromium sandbox helper protocol is invalid",
                stage_code=default_stage,
                reason_code="privileged_protocol",
            )
        return
    if not output:
        raise CandidateError(
            "candidate Chromium sandbox helper failed",
            stage_code=default_stage,
            reason_code="privileged_exit",
        )
    try:
        line = output.decode("ascii")
    except UnicodeDecodeError as exc:
        raise CandidateError(
            "candidate Chromium sandbox helper protocol is invalid",
            stage_code=default_stage,
            reason_code="privileged_protocol",
        ) from exc
    prefix = "OSCS1:"
    if not line.endswith("\n") or line.count("\n") != 1 or not line.startswith(prefix):
        raise CandidateError(
            "candidate Chromium sandbox helper protocol is invalid",
            stage_code=default_stage,
            reason_code="privileged_protocol",
        )
    reason = line[len(prefix):-1]
    if reason not in CANDIDATE_SANDBOX_HELPER_REASONS:
        raise CandidateError(
            "candidate Chromium sandbox helper protocol is invalid",
            stage_code=default_stage,
            reason_code="privileged_protocol",
        )
    raise CandidateError(
        "candidate Chromium sandbox helper refused its operation",
        stage_code=_candidate_sandbox_failure_stage(reason, action),
        reason_code=reason,
    )


def _candidate_chromium_sandbox_directory(run_id: str, role: str, runtime_token: str) -> Path:
    if (not re.fullmatch(r"[1-9][0-9]{0,31}-[1-9][0-9]{0,8}", run_id)
            or role not in {"target", "baseline"}
            or not re.fullmatch(r"[a-f0-9]{32}", runtime_token)):
        raise CandidateError("candidate Chromium sandbox identity is invalid")
    return CHROMIUM_SANDBOX_INSTALL_ROOT / (
        f"oldsparky-candidate-chromium-sandbox-{run_id}-{role}-{runtime_token}"
    )


def _candidate_chromium_sandbox_mount_options(path: Path) -> set[str]:
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError) as exc:
        raise CandidateError(
            "candidate Chromium sandbox mount state is unavailable",
            stage_code="chromium_sandbox_validation",
            reason_code="mount_unavailable",
        ) from exc
    target = path.absolute()
    matches: list[tuple[int, set[str]]] = []
    for line in lines:
        fields = line.split()
        try:
            separator = fields.index("-")
            mountpoint = (fields[4].replace("\\040", " ").replace("\\011", "\t")
                          .replace("\\012", "\n").replace("\\134", "\\"))
            mount_path = Path(mountpoint)
            if target == mount_path or mount_path in target.parents:
                options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
                matches.append((len(mount_path.parts), options))
        except (IndexError, ValueError):
            continue
    if not matches:
        raise CandidateError(
            "candidate Chromium sandbox mount is unavailable",
            stage_code="chromium_sandbox_validation",
            reason_code="mount_unavailable",
        )
    return max(matches, key=lambda match: match[0])[1]


def _validate_candidate_chromium_sandbox(
    path: Path, *, runner_temp: Path, run_id: str, role: str, runtime_token: str
) -> None:
    if os.geteuid() == 0:
        raise CandidateError(
            "candidate Chromium browser must run as a non-root user",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_metadata",
        )
    expected_directory = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    if path != expected_directory / "chrome_sandbox":
        raise CandidateError(
            "candidate Chromium sandbox identity differs",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_identity",
        )
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CandidateError(
            "candidate Chromium sandbox helper is unavailable",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_unavailable",
        ) from exc
    if resolved != path or runner_temp == path or runner_temp in path.parents:
        raise CandidateError(
            "candidate Chromium sandbox helper is not in an immutable system path",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_identity",
        )
    current = Path("/")
    for part in path.parts[1:-1]:
        current = current / part
        try:
            item = os.lstat(current)
        except OSError as exc:
            raise CandidateError(
                "candidate Chromium sandbox path is unavailable",
                stage_code="chromium_sandbox_validation",
                reason_code="helper_unavailable",
            ) from exc
        if (not stat.S_ISDIR(item.st_mode) or stat.S_ISLNK(item.st_mode)
                or item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022
                or not os.access(current, os.X_OK)):
            raise CandidateError(
                "candidate Chromium sandbox path or ancestry is invalid",
                stage_code="chromium_sandbox_validation",
                reason_code="helper_identity",
            )
    try:
        item = os.stat(path, follow_symlinks=False)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            data = stream.read(LIVE_QA_SANDBOX_SIZE + 1)
            after = os.fstat(stream.fileno())
        status = Path("/proc/self/status").read_text(encoding="ascii")
    except (OSError, UnicodeError) as exc:
        raise CandidateError(
            "candidate Chromium sandbox helper cannot be verified",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_unavailable",
        ) from exc
    no_new_privs = [line.split(":", 1)[1].strip() for line in status.splitlines() if line.startswith("NoNewPrivs:")]
    if (
        not stat.S_ISREG(item.st_mode)
        or item.st_uid != 0
        or item.st_gid != 0
        or item.st_nlink != 1
        or stat.S_IMODE(item.st_mode) != CHROMIUM_SANDBOX_FILE_MODE
        or item.st_size != LIVE_QA_SANDBOX_SIZE
        or (item.st_dev, item.st_ino) != (before.st_dev, before.st_ino)
        or (before.st_dev, before.st_ino, before.st_size) != (after.st_dev, after.st_ino, after.st_size)
        or len(data) != LIVE_QA_SANDBOX_SIZE
        or hashlib.sha256(data).hexdigest() != LIVE_QA_SANDBOX_SHA256
        or no_new_privs != ["0"]
    ):
        reason = "no_new_privileges" if no_new_privs != ["0"] else "helper_metadata"
        raise CandidateError(
            "candidate Chromium sandbox helper or privilege state is invalid",
            stage_code="chromium_sandbox_validation",
            reason_code=reason,
        )
    try:
        directory_info = os.stat(expected_directory, follow_symlinks=False)
    except OSError as exc:
        raise CandidateError(
            "candidate Chromium sandbox runtime directory is unavailable",
            stage_code="chromium_sandbox_validation",
            reason_code="runtime_directory_invalid",
        ) from exc
    if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != 0 or directory_info.st_gid != 0
            or stat.S_IMODE(directory_info.st_mode) != CHROMIUM_SANDBOX_DIRECTORY_MODE
            or not os.access(expected_directory, os.X_OK)):
        raise CandidateError(
            "candidate Chromium sandbox runtime directory is invalid",
            stage_code="chromium_sandbox_validation",
            reason_code="runtime_directory_invalid",
        )
    if not os.access(path, os.X_OK):
        raise CandidateError(
            "candidate Chromium sandbox helper is not executable",
            stage_code="chromium_sandbox_validation",
            reason_code="helper_metadata",
        )
    mount_options = _candidate_chromium_sandbox_mount_options(path)
    if "nosuid" in mount_options:
        raise CandidateError(
            "candidate Chromium sandbox helper mount forbids set-id execution",
            stage_code="chromium_sandbox_validation",
            reason_code="mount_nosuid",
        )
    if "noexec" in mount_options:
        raise CandidateError(
            "candidate Chromium sandbox helper mount forbids execution",
            stage_code="chromium_sandbox_validation",
            reason_code="mount_noexec",
        )


def _install_candidate_chromium_sandbox(
    browser_cache_root: Path, *, run_id: str, role: str, runtime_token: str, runner_temp: Path
) -> Path:
    try:
        destination = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    except CandidateError as exc:
        raise CandidateError(
            "candidate Chromium sandbox request is invalid",
            stage_code="chromium_sandbox_request",
            reason_code="request_invalid",
        ) from exc
    if runner_temp == destination or runner_temp in destination.parents:
        raise CandidateError(
            "candidate Chromium sandbox destination is inside runner temporary storage",
            stage_code="chromium_sandbox_precondition",
            reason_code="root_parent_unsafe",
        )
    try:
        canonical_cache_root = browser_cache_root.resolve(strict=True)
        canonical_runner_temp = runner_temp.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CandidateError(
            "candidate Chromium sandbox browser cache is unavailable",
            stage_code="chromium_sandbox_source",
            reason_code="source_unavailable",
        ) from exc
    expected_cache_name = {
        "target": "platform-candidate-playwright-browsers",
        "baseline": "platform-baseline-playwright-browsers",
    }.get(role)
    if (
        expected_cache_name is None
        or canonical_cache_root != browser_cache_root
        or canonical_runner_temp != runner_temp
        or canonical_cache_root.parent != canonical_runner_temp
        or canonical_cache_root.name != expected_cache_name
        or not canonical_cache_root.is_dir()
    ):
        raise CandidateError(
            "candidate Chromium sandbox browser cache identity is invalid",
            stage_code="chromium_sandbox_source",
            reason_code="source_identity",
        )
    payload = {
        "action": "install",
        "browser_cache_root": str(canonical_cache_root),
        "runner_temp": str(canonical_runner_temp),
        "run_id": run_id,
        "role": role,
        "runner_uid": os.geteuid(),
        "runtime_token": runtime_token,
    }
    try:
        _sudo_candidate_chromium_sandbox(
            CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT,
            json.dumps(payload, sort_keys=True).encode("ascii"),
            action="install",
        )
    except CandidateError as exc:
        if exc.reason_code != "destination_collision":
            try:
                _cleanup_candidate_chromium_sandbox(run_id=run_id, role=role, runtime_token=runtime_token)
            except Exception:
                # Cleanup refuses paths without the exact root-owned marker.
                exc.cleanup_failed = True
        raise
    try:
        _validate_candidate_chromium_sandbox(
            destination / "chrome_sandbox", runner_temp=runner_temp,
            run_id=run_id, role=role, runtime_token=runtime_token,
        )
    except Exception as exc:
        try:
            _cleanup_candidate_chromium_sandbox(run_id=run_id, role=role, runtime_token=runtime_token)
        except Exception:
            if isinstance(exc, CandidateError):
                exc.cleanup_failed = True
                raise
            raise CandidateError(
                "candidate Chromium sandbox validation and cleanup failed",
                stage_code="chromium_sandbox_validation",
                reason_code="helper_metadata",
            ) from exc
        raise
    return destination / "chrome_sandbox"


def _cleanup_candidate_chromium_sandbox(*, run_id: str, role: str, runtime_token: str) -> None:
    try:
        destination = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    except CandidateError as exc:
        raise CandidateError(
            "candidate Chromium sandbox cleanup request is invalid",
            stage_code="chromium_sandbox_request",
            reason_code="request_invalid",
        ) from exc
    payload = {"action": "cleanup", "run_id": run_id, "role": role, "runtime_token": runtime_token}
    _sudo_candidate_chromium_sandbox(
        CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT,
        json.dumps(payload, sort_keys=True).encode("ascii"),
        action="cleanup",
    )
    try:
        os.lstat(destination)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise CandidateError(
            "candidate Chromium sandbox cleanup state is unavailable",
            stage_code="chromium_sandbox_cleanup",
            reason_code="cleanup_failed",
        ) from exc
    raise CandidateError(
        "candidate Chromium sandbox cleanup left its runtime directory",
        stage_code="chromium_sandbox_cleanup",
        reason_code="cleanup_failed",
    )


def _process_group_exists(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_candidate_process_group(
    process: subprocess.Popen[bytes], *, wait_timeout: float = 5,
) -> bool:
    process_group_id = process.pid
    if _process_group_exists(process_group_id):
        try:
            os.killpg(process_group_id, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=wait_timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                return False
        deadline = time.monotonic() + 5
        while _process_group_exists(process_group_id) and time.monotonic() < deadline:
            time.sleep(0.05)
        if _process_group_exists(process_group_id):
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 5
            while _process_group_exists(process_group_id) and time.monotonic() < deadline:
                time.sleep(0.05)
    return not _process_group_exists(process_group_id)


def _terminate_browser_process_group(process: subprocess.Popen[bytes]) -> bool:
    return _terminate_candidate_process_group(process)


def _run_browser_tests(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int, state: dict[str, bool]
) -> None:
    state["process_group_empty"] = True
    process = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, stdin=subprocess.DEVNULL)
    state["process_group_empty"] = False
    timed_out = False
    return_code: int | None = None
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        state["process_group_empty"] = _terminate_browser_process_group(process)
    if not state["process_group_empty"]:
        raise CandidateError(
            "candidate browser processes did not exit",
            stage_code="browser_journeys",
            reason_code="cleanup_failed",
        )
    if timed_out:
        raise CandidateError(
            "candidate browser journeys timed out",
            stage_code="browser_journeys",
            reason_code="command_timeout",
        )
    if return_code:
        raise CandidateError(
            "candidate browser journeys failed",
            stage_code="browser_journeys",
            reason_code="browser_journeys_failed",
        )


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = _canonical_json_bytes(payload)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _canonical_json_sha256(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


class CandidateGateway(ThreadingHTTPServer):
    daemon_threads = True
    # The compatibility gate serves E twice in one job on this fixed port.
    # Permit reuse after a prior connection on this local port enters TIME_WAIT;
    # an active listener still fails bind and cannot be displaced.
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        candidate_root: Path,
        api_port: int,
        web_port: int,
        archive_sha256: str,
    ):
        self.candidate_root = candidate_root
        self.api_port = api_port
        self.web_port = web_port
        self.archive_sha256 = archive_sha256
        super().__init__(address, CandidateHandler)


def _candidate_identity_payload(candidate_root: Path, archive_sha256: str) -> bytes:
    if not isinstance(archive_sha256, str) or not HEX_RE.fullmatch(archive_sha256):
        raise CandidateError(
            "candidate archive identity digest is malformed",
            stage_code="candidate_gateway",
            reason_code="identity_mismatch",
        )
    release_path = candidate_root / "RELEASE.json"
    release_info = json.loads(release_path.read_text(encoding="ascii"))
    body = json.dumps({
        "schema_version": 1,
        "source_sha": release_info["source_git_commit"],
        "release_slug": release_info["release_slug"],
        "release_json_sha256": _sha(release_path),
        "artifact_digest": archive_sha256,
    }, sort_keys=True, separators=(",", ":")).encode()
    return body


class CandidateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CandidateGateway

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _handle(self) -> None:
        response_attempted = False
        phase = "request_validation"
        connection: http.client.HTTPConnection | None = None

        def send_error_once(status: int) -> None:
            nonlocal response_attempted, phase
            # Mark the attempt before BaseHTTPRequestHandler writes it. If the
            # client has gone away, no second HTTP response can be sent safely.
            response_attempted = True
            phase = "downstream_error"
            self.send_error(status)

        try:
            if self.headers.get("Host") != "candidate.local.test:8443":
                send_error_once(421)
                return
            parsed = urlsplit(self.path)
            if parsed.path == "/_candidate/identity":
                body = _candidate_identity_payload(
                    self.server.candidate_root, self.server.archive_sha256
                )
                response_attempted = True
                phase = "downstream_headers"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                phase = "downstream_body"
                self.wfile.write(body)
                self.close_connection = True
                return
            upstream_port = self.server.api_port if parsed.path.startswith("/api/") else self.server.web_port
            connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=30)
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() not in {"host", "connection", "content-length", "transfer-encoding"}}
            headers.update({"Host": "candidate.local.test:8443", "X-Forwarded-Host": "candidate.local.test:8443",
                            "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"})
            phase = "request_body"
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 5_000_000:
                send_error_once(413)
                return
            body = self.rfile.read(size) if size else None
            phase = "upstream_request"
            connection.request(self.command, self.path, body=body, headers=headers)
            phase = "upstream_headers"
            response = connection.getresponse()
            phase = "upstream_body"
            payload = response.read(16_000_001)
            if len(payload) > 16_000_000:
                send_error_once(502)
                return
            response_attempted = True
            phase = "downstream_headers"
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length", "server", "date"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            phase = "downstream_body"
            self.wfile.write(payload)
            self.close_connection = True
        except (OSError, http.client.HTTPException) as exc:
            self.close_connection = True
            _emit_candidate_gateway_failure(phase, exc, response_attempted=response_attempted)
            if not response_attempted:
                try:
                    send_error_once(502)
                except (OSError, http.client.HTTPException) as response_exc:
                    self.close_connection = True
                    _emit_candidate_gateway_failure(
                        "downstream_error", response_exc, response_attempted=True
                    )
        finally:
            if connection is not None:
                connection.close()

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle


_CANDIDATE_GATEWAY_PHASES = frozenset({
    "request_validation",
    "request_body",
    "upstream_request",
    "upstream_headers",
    "upstream_body",
    "downstream_headers",
    "downstream_body",
    "downstream_error",
})


def _candidate_gateway_error_class(error: BaseException) -> str:
    if isinstance(error, ssl.SSLEOFError):
        return "tls_eof"
    if isinstance(error, ssl.SSLError):
        return "tls_error"
    if isinstance(error, BrokenPipeError):
        return "broken_pipe"
    if isinstance(error, ConnectionResetError):
        return "connection_reset"
    if isinstance(error, http.client.HTTPException):
        return "http_exception"
    if isinstance(error, OSError):
        return "os_error"
    return "other_error"


def _emit_candidate_gateway_failure(
    phase: str, error: BaseException, *, response_attempted: bool
) -> None:
    safe_phase = phase if phase in _CANDIDATE_GATEWAY_PHASES else "request_validation"
    line = (
        "candidate-gateway: request_failure "
        f"phase={safe_phase} error_class={_candidate_gateway_error_class(error)} "
            f"response_attempted={'true' if response_attempted else 'false'}"
    )
    try:
        print(line, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        # A broken diagnostic sink must not emit a raw traceback. The browser
        # still observes an incomplete request, which keeps acceptance failed.
        pass


def _wait_http(url: str, *, timeout: float, env: dict[str, str]) -> None:
    import urllib.error
    import urllib.request
    deadline = time.monotonic() + timeout
    context = ssl.create_default_context()
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3, context=context) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(1)
    raise CandidateError(
        "candidate readiness timed out",
        reason_code="service_readiness_failed",
    )


def _host_alias() -> bytes:
    hosts = Path("/etc/hosts")
    try:
        original = hosts.read_bytes()
        text = original.decode("ascii")
    except (OSError, UnicodeError) as exc:
        raise CandidateError(
            "candidate hostname file cannot be verified",
            stage_code="browser_trust",
            reason_code="host_alias_failed",
        ) from exc
    if any("candidate.local.test" in line.split("#", 1)[0] for line in text.splitlines()):
        raise CandidateError(
            "candidate hostname already exists",
            stage_code="browser_trust",
            reason_code="host_alias_failed",
        )
    try:
        _sudo_python(
            "import os, pathlib, tempfile; p=pathlib.Path('/etc/hosts'); old=p.read_bytes(); "
            "incoming=__import__('sys').stdin.buffer.read(); "
            "assert incoming == old; t=p.with_name('.hosts-candidate-'+str(os.getpid())); "
            "t.write_bytes(old + b'\\n127.0.0.1 candidate.local.test\\n'); os.chmod(t, 0o644); "
            "os.chown(t, 0, 0); os.replace(t, p)", original
        )
    except (OSError, subprocess.SubprocessError, CandidateError) as exc:
        raise CandidateError(
            "candidate hostname setup failed",
            stage_code="browser_trust",
            reason_code="host_alias_failed",
        ) from exc
    return original


def _tls_certificate(directory: Path) -> Path:
    key = directory / "candidate.key"
    certificate = directory / "candidate.crt"
    try:
        _run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=candidate.local.test",
            "-addext", "subjectAltName=DNS:candidate.local.test",
            "-addext", "basicConstraints=critical,CA:TRUE",
        ], cwd=directory, env=os.environ.copy(), timeout=30)
        os.chmod(key, 0o600)
        trusted = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
        subprocess.run(
            ["sudo", "-n", "install", "-o", "root", "-g", "root", "-m", "0644", str(certificate), str(trusted)],
            check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        subprocess.run(["sudo", "-n", "update-ca-certificates"], check=True, timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, CandidateError) as exc:
        raise CandidateError(
            "candidate certificate setup failed",
            stage_code="browser_trust",
            reason_code="certificate_failed",
        ) from exc
    return certificate


def _install_candidate_ca_in_chromium_nss(certificate: Path, *, home: Path) -> Path:
    database = home / ".local" / "share" / "pki" / "nssdb"
    try:
        database.mkdir(parents=True, mode=0o700)
        os.chmod(database, 0o700)
        database_arg = f"sql:{database}"
        command_options = {
            "cwd": home,
            "env": {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C", "LC_ALL": "C"},
            "timeout": 30,
            "check": True,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        subprocess.run(
            ["certutil", "-N", "-d", database_arg, "--empty-password"],
            **command_options,
        )
        subprocess.run(
            ["certutil", "-A", "-d", database_arg, "-n", "OldSparky candidate local",
             "-t", "P,,", "-i", str(certificate)],
            **command_options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate browser certificate trust setup failed",
            stage_code="browser_trust",
            reason_code="nss_database_failed",
        ) from exc
    return database


def _candidate_playwright_browsers_path(runner_temp: Path, *, role: str) -> str:
    configured = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if not configured:
        raise CandidateError(
            "candidate browser cache path is unavailable",
            stage_code="browser_environment",
            reason_code="browser_cache_unavailable",
        )
    path = Path(configured)
    if not path.is_absolute():
        raise CandidateError(
            "candidate browser cache path is invalid",
            stage_code="browser_environment",
            reason_code="browser_cache_invalid",
        )
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CandidateError(
            "candidate browser cache directory is unavailable",
            stage_code="browser_environment",
            reason_code="browser_cache_unavailable",
        ) from exc
    if (path != resolved or not resolved.is_dir() or runner_temp not in resolved.parents):
        reason = "browser_cache_invalid" if path != resolved or not resolved.is_dir() else "browser_cache_outside_temp"
        raise CandidateError(
            "candidate browser cache directory is outside runner temporary storage",
            stage_code="browser_environment",
            reason_code=reason,
        )
    expected_name = {
        "target": "platform-candidate-playwright-browsers",
        "baseline": "platform-baseline-playwright-browsers",
    }.get(role)
    if expected_name is None or resolved.parent != runner_temp or resolved.name != expected_name:
        raise CandidateError(
            "candidate browser cache identity is invalid",
            stage_code="browser_environment",
            reason_code="browser_cache_invalid",
        )
    return str(resolved)


def _candidate_web_env(child_env: dict[str, str], *, role: str) -> dict[str, str]:
    web_env = {**child_env, "PLATFORM_CANDIDATE_ROLE": role}
    # The immutable predecessor enables an external script unless explicitly disabled.
    if role == "baseline" and child_env["PLATFORM_CANDIDATE_SOURCE_SHA"] == "313b4f702248f8d320fb0f47cb156c45ff048826":
        web_env["PLATFORM_ADSENSE_ENABLED"] = "false"
    return web_env


def _candidate_browser_env(
    child_env: dict[str, str], report_path: Path, *, runner_temp: Path,
    chromium_sandbox_path: Path, browser_cache_root: str,
) -> dict[str, str]:
    if not chromium_sandbox_path.is_absolute() or chromium_sandbox_path.name != "chrome_sandbox":
        raise CandidateError(
            "candidate Chromium sandbox helper path is invalid",
            stage_code="browser_environment",
            reason_code="browser_sandbox_path_invalid",
        )
    cache_path = Path(browser_cache_root)
    if not cache_path.is_absolute() or cache_path == runner_temp or runner_temp not in cache_path.parents:
        raise CandidateError(
            "candidate browser cache path is outside runner temporary storage",
            stage_code="browser_environment",
            reason_code="browser_cache_outside_temp",
        )
    if not cache_path.is_dir():
        raise CandidateError(
            "candidate browser cache directory is unavailable",
            stage_code="browser_environment",
            reason_code="browser_cache_unavailable",
        )
    browser_env = dict(child_env)
    browser_env["PLAYWRIGHT_BROWSERS_PATH"] = browser_cache_root
    browser_env["CHROME_DEVEL_SANDBOX"] = str(chromium_sandbox_path)
    browser_env["NODE_USE_SYSTEM_CA"] = "1"
    browser_env["PLATFORM_CANDIDATE_REPORT"] = str(report_path)
    return browser_env


def _validate_report(path: Path, *, source_sha: str, release_slug: str, run_id: str,
                     fixture_receipt: Path, session_file: Path) -> tuple[dict[str, Any], str]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        fixture = json.loads(fixture_receipt.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError("candidate report or cleanup receipt is unavailable") from exc
    expected = {"schema_version", "status", "source_sha", "release_slug", "run_id",
                "test_counts", "test_identity_sha256", "journeys", "cleanup_receipt_sha256",
                "public_fixture_manifest_sha256", "public_source_id"}
    if set(report) != expected or report.get("schema_version") != 1 or report.get("status") != "passed":
        raise CandidateError("candidate journey report schema or status failed")
    if report.get("source_sha") != source_sha or report.get("release_slug") != release_slug or report.get("run_id") != run_id:
        raise CandidateError("candidate journey report source identity differs")
    counts = report.get("test_counts")
    if (not isinstance(counts, dict) or set(counts) != {"total", "passed", "failed", "skipped", "flaky"}
            or any(type(value) is not int for value in counts.values())
            or counts != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
            or report.get("journeys") != REQUIRED_JOURNEYS
            or not HEX_RE.fullmatch(str(report.get("test_identity_sha256")))
            or not HEX_RE.fullmatch(str(report.get("public_fixture_manifest_sha256")))):
        raise CandidateError("candidate journey coverage is incomplete")
    if report.get("public_source_id") != "https://old-sparky.com/api/v1/content/patch-index":
        raise CandidateError("candidate public content source identity is invalid")
    if report.get("cleanup_receipt_sha256") != _sha(fixture_receipt):
        raise CandidateError("candidate cleanup receipt digest differs")
    if session_file.exists() or session_file.is_symlink():
        raise CandidateError("candidate fixture session material remains after cleanup")
    cleanup = fixture.get("cleanup") if isinstance(fixture, dict) else None
    created_counts = fixture.get("created_counts") if isinstance(fixture, dict) else None
    absence_counts = cleanup.get("absence_counts") if isinstance(cleanup, dict) else None
    if (
        not isinstance(fixture, dict)
        or fixture.get("schema_version") != 1
        or fixture.get("source_sha") != source_sha
        or fixture.get("marker") != run_id
        or not isinstance(created_counts, dict)
        or set(created_counts) != set(_CANDIDATE_FIXTURE_CREATED_COUNTS)
        or any(type(value) is not int for value in created_counts.values())
        or created_counts != _CANDIDATE_FIXTURE_CREATED_COUNTS
        or not isinstance(cleanup, dict)
        or cleanup.get("status") != "passed"
        or cleanup.get("exact_created_rows_absent") is not True
        or cleanup.get("session_file_absent") is not True
        or not isinstance(absence_counts, dict)
        or set(absence_counts) != set(_CANDIDATE_FIXTURE_ABSENCE_COUNTS)
        or any(type(value) is not int for value in absence_counts.values())
        or absence_counts != _CANDIDATE_FIXTURE_ABSENCE_COUNTS
    ):
        raise CandidateError("candidate fixture cleanup proof failed")
    return report, _sha(path)


def _acceptance_staging_paths(root: Path, release_slug: str) -> tuple[Path, Path]:
    archive_copy = root / f"{release_slug}.tar.gz"
    checksum = archive_copy.with_name(f"{archive_copy.name}.sha256")
    return archive_copy, checksum


def _candidate_test_database_url(test_password: str) -> str:
    return (
        "postgresql+asyncpg://platform_candidate:"
        f"{test_password}@127.0.0.1:5432/platformdb_test"
    )


def _candidate_postgres_server_address(service_id: str) -> str:
    if re.fullmatch(r"[a-f0-9]{64}", service_id) is None:
        raise CandidateError(
            "candidate PostgreSQL service identity is malformed",
            stage_code="candidate_services",
            reason_code="postgres_service_id",
        )
    inspect_format = (
        '{{.Id}}{{"\\n"}}'
        '{{.State.Running}}{{range .NetworkSettings.Networks}}{{"\\n"}}'
        "{{.IPAddress}}{{end}}"
    )
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", inspect_format, service_id],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            stage_code="candidate_services",
            reason_code="postgres_service_inspect",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            stage_code="candidate_services",
            reason_code="postgres_service_inspect",
        )
    rows = result.stdout.splitlines()
    if len(rows) < 2 or rows[0] != service_id or rows[1] != "true":
        raise CandidateError(
            "candidate PostgreSQL service identity is invalid",
            stage_code="candidate_services",
            reason_code="postgres_service_state",
        )
    addresses = {row.strip() for row in rows[2:] if row.strip()}
    if len(addresses) != 1:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is ambiguous",
            stage_code="candidate_services",
            reason_code="postgres_service_endpoint",
        )
    try:
        address = ipaddress.ip_address(next(iter(addresses)))
    except ValueError as exc:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is invalid",
            stage_code="candidate_services",
            reason_code="postgres_service_endpoint",
        ) from exc
    rfc1918 = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    if not isinstance(address, ipaddress.IPv4Address) or not any(address in network for network in rfc1918):
        raise CandidateError(
            "candidate PostgreSQL service endpoint is outside its private network",
            stage_code="candidate_services",
            reason_code="postgres_service_endpoint",
        )
    return address.compressed


def _candidate_redis_service_binding(service_id: str, host_port: int) -> None:
    if re.fullmatch(r"[a-f0-9]{64}", service_id) is None or host_port not in _CANDIDATE_REDIS_PORTS:
        raise CandidateError(
            "candidate Redis service identity is malformed",
            stage_code="candidate_services",
            reason_code="redis_service_id",
        )
    inspect_format = (
        '{{.Id}}{{"\\n"}}'
        '{{.State.Running}}{{"\\n"}}'
        '{{range (index .HostConfig.PortBindings "6379/tcp")}}{{.HostIp}}:{{.HostPort}}{{end}}'
    )
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", inspect_format, service_id],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate Redis service identity is unavailable",
            stage_code="candidate_services",
            reason_code="redis_service_inspect",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate Redis service identity is unavailable",
            stage_code="candidate_services",
            reason_code="redis_service_inspect",
        )
    rows = result.stdout.splitlines()
    if len(rows) != 3 or rows[0] != service_id or rows[1] != "true":
        raise CandidateError(
            "candidate Redis service identity is invalid",
            stage_code="candidate_services",
            reason_code="redis_service_state",
        )
    if rows[2] != f"127.0.0.1:{host_port}":
        raise CandidateError(
            "candidate Redis service endpoint differs",
            stage_code="candidate_services",
            reason_code="redis_service_endpoint",
        )


def _validate_candidate_redis_services() -> None:
    baseline_service_id = os.environ.get(_CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV, "")
    post_migration_service_id = os.environ.get(
        _CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV,
        "",
    )
    if (
        re.fullmatch(r"[a-f0-9]{64}", baseline_service_id) is None
        or re.fullmatch(r"[a-f0-9]{64}", post_migration_service_id) is None
        or baseline_service_id == post_migration_service_id
    ):
        raise CandidateError(
            "candidate Redis service identities are invalid",
            stage_code="candidate_services",
            reason_code="redis_service_id",
        )
    _candidate_redis_service_binding(baseline_service_id, 6379)
    _candidate_redis_service_binding(post_migration_service_id, 6380)


_REDIS_STATE_SCRIPT = r'''
import asyncio, json, os
from redis.asyncio import Redis

async def main():
    client = Redis.from_url(os.environ["PLATFORM_REDIS_URL"], decode_responses=True)
    try:
        info = await client.info(section="server")
        client_info = await client.client_info()
        print(json.dumps({
            "run_id": info.get("run_id"),
            "version": info.get("redis_version"),
            "db": client_info.get("db"),
            "key_count": await client.dbsize(),
        }, sort_keys=True, separators=(",", ":")))
    finally:
        await client.aclose()

asyncio.run(main())
'''


def _candidate_redis_state(python: Path, *, cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [str(python), "-c", _REDIS_STATE_SCRIPT],
            cwd=cwd,
            env=env,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate Redis identity is unavailable",
            stage_code="candidate_services",
            reason_code="redis_identity_unavailable",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate Redis identity is unavailable",
            stage_code="candidate_services",
            reason_code="redis_identity_unavailable",
        )
    try:
        value = json.loads(result.stdout)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(
            "candidate Redis identity is malformed",
            stage_code="candidate_services",
            reason_code="redis_identity_invalid",
        ) from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"run_id", "version", "db", "key_count"}
        or not isinstance(value.get("run_id"), str)
        or re.fullmatch(r"[a-f0-9]{40}", value["run_id"]) is None
        or not isinstance(value.get("version"), str)
        or not value["version"]
        or type(value.get("db")) is not int
        or value["db"] != 15
        or type(value.get("key_count")) is not int
        or value["key_count"] != 0
    ):
        raise CandidateError(
            "candidate Redis identity or initial namespace is invalid",
            stage_code="candidate_services",
            reason_code="redis_identity_invalid",
        )
    return value


def _candidate_redis_identity_digest(state: dict[str, Any]) -> str:
    identity = {key: state[key] for key in ("run_id", "version", "db")}
    return hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _candidate_redis_urls(port: int) -> tuple[str, str, str]:
    if type(port) is not int or port not in _CANDIDATE_REDIS_PORTS:
        raise CandidateError(
            "candidate Redis endpoint is outside the fixed service set",
            stage_code="candidate_services",
            reason_code="redis_service_endpoint",
        )
    return (
        f"redis://127.0.0.1:{port}/15",
        f"redis://127.0.0.1:{port}/14",
        f"redis://127.0.0.1:{port}/13",
    )


def _candidate_fixture_redis_identity_digest(path: Path) -> str:
    try:
        fixture = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(
            "candidate Redis cleanup identity is unavailable",
            stage_code="candidate_report",
            reason_code="report_invalid",
        ) from exc
    digest = fixture.get("redis_identity_digest") if isinstance(fixture, dict) else None
    if not isinstance(digest, str) or not HEX_RE.fullmatch(digest):
        raise CandidateError(
            "candidate Redis cleanup identity is invalid",
            stage_code="candidate_report",
            reason_code="report_invalid",
        )
    return digest


_DATABASE_STATE_SCRIPT = r'''
import asyncio, json, os
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def main():
    engine = create_async_engine(
        os.environ["PLATFORM_DATABASE_URL"],
        connect_args={"server_settings": {"search_path": "platform"}},
    )
    try:
        async with engine.connect() as connection:
            identity = (await connection.execute(text(
                "SELECT current_database(), "
                "(SELECT oid FROM pg_database WHERE datname = current_database()), "
                "current_schema()"
            ))).one()
            versions = (await connection.execute(text(
                "SELECT version_num FROM public.alembic_version ORDER BY version_num"
            ))).scalars().all()
        print(json.dumps({
            "database_name": identity[0],
            "database_oid": identity[1],
            "database_schema": identity[2],
            "version_rows": list(versions),
        }, sort_keys=True, separators=(",", ":")))
    finally:
        await engine.dispose()

asyncio.run(main())
'''


def _candidate_database_state(python: Path, *, cwd: Path, env: dict[str, str]) -> dict[str, Any]:
    try:
        result = subprocess.run(
            [str(python), "-c", _DATABASE_STATE_SCRIPT],
            cwd=cwd,
            env=env,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate database identity is unavailable",
            stage_code="database_binding",
            reason_code="database_identity_unavailable",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate database identity is unavailable",
            stage_code="database_binding",
            reason_code="database_identity_unavailable",
        )
    try:
        value = json.loads(result.stdout)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(
            "candidate database identity is malformed",
            stage_code="database_binding",
            reason_code="database_identity_invalid",
        ) from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"database_name", "database_oid", "database_schema", "version_rows"}
        or value.get("database_name") != "platformdb_test"
        or type(value.get("database_oid")) is not int
        or value["database_oid"] <= 0
        or value.get("database_schema") != "platform"
        or not isinstance(value.get("version_rows"), list)
        or len(value["version_rows"]) != 1
        or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", item)
               for item in value["version_rows"])
    ):
        raise CandidateError(
            "candidate database identity is invalid",
            stage_code="database_binding",
            reason_code="database_identity_invalid",
        )
    return value


def _candidate_source_heads(python: Path, *, cwd: Path, env: dict[str, str]) -> list[str]:
    script = (
        "import json; from alembic.config import Config; "
        "from alembic.script import ScriptDirectory; "
        "print(json.dumps(sorted(ScriptDirectory.from_config(Config('alembic.ini')).get_heads())))"
    )
    try:
        result = subprocess.run(
            [str(python), "-c", script], cwd=cwd, env=env, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate Alembic source head is unavailable",
            stage_code="database_migration",
            reason_code="migration_head_unavailable",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate Alembic source head is unavailable",
            stage_code="database_migration",
            reason_code="migration_head_unavailable",
        )
    try:
        heads = json.loads(result.stdout)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(
            "candidate Alembic source head is malformed",
            stage_code="database_migration",
            reason_code="migration_head_invalid",
        ) from exc
    if (
        not isinstance(heads, list)
        or not heads
        or any(not isinstance(head, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", head) for head in heads)
        or heads != sorted(set(heads))
    ):
        raise CandidateError(
            "candidate Alembic source head is invalid",
            stage_code="database_migration",
            reason_code="migration_head_invalid",
        )
    return heads


def _database_binding_context(args: argparse.Namespace, service_id: str) -> dict[str, str]:
    service_id_sha256 = hashlib.sha256(service_id.encode("ascii")).hexdigest()
    return {
        "workflow_run_id": args.github_run_id,
        "workflow_run_attempt": args.github_run_attempt,
        "job_id": "baseline-candidate-acceptance",
        "postgres_service_id_sha256": service_id_sha256,
        "database_name": "platformdb_test",
        "database_schema": "platform",
    }


def _database_state_binding(state: dict[str, Any], context: dict[str, str]) -> str:
    if (
        state.get("database_name") != context["database_name"]
        or state.get("database_schema") != context["database_schema"]
    ):
        raise CandidateError(
            "candidate database binding target differs",
            stage_code="database_binding",
            reason_code="database_binding_mismatch",
        )
    try:
        return candidate_baseline.compute_database_binding_sha256(
            **context,
            database_oid=state["database_oid"],
        )
    except (TypeError, ValueError) as exc:
        raise CandidateError(
            "candidate database binding inputs are invalid",
            stage_code="database_binding",
            reason_code="database_binding_invalid",
        ) from exc


def _safe_candidate_error_line(error: Exception) -> str:
    if not isinstance(error, CandidateError):
        # Keep unexpected diagnostics to a fixed class enum; never emit the
        # exception class name, message, path, or stack.
        if isinstance(error, json.JSONDecodeError):
            error_class = "json_error"
        elif isinstance(error, subprocess.SubprocessError):
            error_class = "subprocess_error"
        elif isinstance(error, OSError):
            error_class = "os_error"
        else:
            error_class = "other_error"
        line = (
            "candidate-acceptance: failed stage=candidate_acceptance "
            f"reason=unexpected_error error_class={error_class}"
        )
        if getattr(error, "cleanup_failed", False) or getattr(error, "candidate_cleanup_failed", False):
            line += " cleanup=cleanup_failed"
        component = getattr(error, "candidate_cleanup_component", None)
        outcome = getattr(error, "candidate_cleanup_outcome", None)
        if component in CANDIDATE_CLEANUP_COMPONENTS and outcome in CANDIDATE_CLEANUP_OUTCOMES:
            line += f" cleanup_component={component} cleanup_outcome={outcome}"
        return line
    line = f"candidate-acceptance: failed stage={error.stage_code} reason={error.reason_code}"
    if getattr(error, "cleanup_failed", False):
        line += " cleanup=cleanup_failed"
        component = error.cleanup_component
        outcome = error.cleanup_outcome
        if component in CANDIDATE_CLEANUP_COMPONENTS and outcome in CANDIDATE_CLEANUP_OUTCOMES:
            line += f" cleanup_component={component} cleanup_outcome={outcome}"
    return line


def _candidate_workspace_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        runner_temp_info = os.stat(runner_temp, follow_symlinks=False)
        runner_uid = os.geteuid()
        runner_temp_mode = stat.S_IMODE(runner_temp_info.st_mode)
        if (
            not stat.S_ISDIR(runner_temp_info.st_mode)
            or runner_temp_info.st_uid != runner_uid
            or (runner_temp_mode & 0o300) != 0o300
            or (runner_temp_mode & 0o022) != 0
            or not path.is_absolute()
            or path.parent != runner_temp
            or not path.name.startswith((".candidate-acceptance-work-", ".candidate-baseline-runtime-work-"))
        ):
            return None
        info = os.lstat(path)
    except (KeyError, OSError, RuntimeError):
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != runner_uid
        or info.st_dev != runner_temp_info.st_dev
    ):
        return None
    return info.st_dev, info.st_ino, info.st_uid


def _remove_candidate_workspace(
    path: Path,
    *,
    expected_identity: tuple[int, int, int] | None,
) -> str | None:
    if expected_identity is None:
        return "identity_invalid"
    try:
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        runner_temp_info = os.stat(runner_temp, follow_symlinks=False)
        runner_uid = os.geteuid()
        runner_temp_mode = stat.S_IMODE(runner_temp_info.st_mode)
        if (
            not stat.S_ISDIR(runner_temp_info.st_mode)
            or runner_temp_info.st_uid != runner_uid
            or (runner_temp_mode & 0o300) != 0o300
            or (runner_temp_mode & 0o022) != 0
            or not path.is_absolute()
            or path.parent != runner_temp
            or not path.name.startswith((".candidate-acceptance-work-", ".candidate-baseline-runtime-work-"))
        ):
            return "unsafe_root"
        root_info = os.lstat(path)
    except FileNotFoundError:
        return None
    except (KeyError, OSError, RuntimeError):
        return "state_unavailable"

    root_identity = (root_info.st_dev, root_info.st_ino, root_info.st_uid)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return "unsafe_root"
    if root_identity != expected_identity:
        return "identity_mismatch"
    if root_info.st_uid != runner_uid:
        return "foreign_owner"
    if root_info.st_dev != runner_temp_info.st_dev:
        return "cross_device"

    directories: list[tuple[Path, tuple[int, int, int]]] = []

    def raise_walk_error(error: OSError) -> None:
        raise error

    def is_root_owned_staging_file(entry_path: Path) -> bool:
        relative_parent = entry_path.parent.relative_to(path)
        if relative_parent not in {Path("."), Path("candidate")}:
            return False
        name = entry_path.name
        for suffix in (".tar.gz", ".tar.gz.sha256"):
            if name.endswith(suffix) and SLUG_RE.fullmatch(name[:-len(suffix)]):
                return True
        return False

    def validate_entry(entry_path: Path, info: os.stat_result, *, directory: bool) -> str | None:
        if stat.S_ISLNK(info.st_mode):
            return (
                "unsafe_entry"
                if info.st_uid not in {runner_uid, 0} or info.st_dev != root_info.st_dev or info.st_nlink != 1
                else None
            )
        if info.st_dev != root_info.st_dev:
            return "cross_device"
        if directory:
            mode = stat.S_IMODE(info.st_mode)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != runner_uid
                or (mode & 0o500) != 0o500
                or (mode & 0o022) != 0
                or (mode & 0o7000) != 0
            ):
                return "foreign_owner" if stat.S_ISDIR(info.st_mode) and info.st_uid != runner_uid else "unsafe_entry"
            directories.append((entry_path, (info.st_dev, info.st_ino, info.st_uid)))
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "unsafe_entry"
        if info.st_uid != runner_uid and not (info.st_uid == 0 and is_root_owned_staging_file(entry_path)):
            return "foreign_owner"
        return None

    try:
        for current, dirnames, filenames in os.walk(
            path, topdown=True, onerror=raise_walk_error, followlinks=False,
        ):
            current_path = Path(current)
            current_info = os.lstat(current_path)
            if current_path == path and (
                current_info.st_dev, current_info.st_ino, current_info.st_uid
            ) != expected_identity:
                return "identity_mismatch"
            invalid = validate_entry(current_path, current_info, directory=True)
            if invalid is not None:
                return invalid
            traversable_directories: list[str] = []
            for name in dirnames:
                entry_path = current_path / name
                info = os.lstat(entry_path)
                invalid = validate_entry(
                    entry_path, info, directory=not stat.S_ISLNK(info.st_mode),
                )
                if invalid is not None:
                    return invalid
                if not stat.S_ISLNK(info.st_mode):
                    traversable_directories.append(name)
            for name in filenames:
                entry_path = current_path / name
                info = os.lstat(entry_path)
                invalid = validate_entry(entry_path, info, directory=False)
                if invalid is not None:
                    return invalid
            dirnames[:] = traversable_directories
    except OSError:
        return "scan_failed"

    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
        return "state_unavailable"
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_flags |= getattr(os, "O_CLOEXEC", 0)
    if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
        return "state_unavailable"
    for directory_path, expected_directory_identity in directories:
        descriptor: int | None = None
        outcome: str | None = None
        close_failed = False
        try:
            descriptor = os.open(directory_path, directory_flags)
            info = os.fstat(descriptor)
            identity = (info.st_dev, info.st_ino, info.st_uid)
            if identity != expected_directory_identity or not stat.S_ISDIR(info.st_mode):
                outcome = "identity_mismatch"
            elif info.st_uid != runner_uid:
                outcome = "foreign_owner"
            elif info.st_dev != root_info.st_dev:
                outcome = "cross_device"
            else:
                mode = stat.S_IMODE(info.st_mode)
                if not mode & stat.S_IWUSR:
                    os.fchmod(descriptor, mode | stat.S_IWUSR)
                    after = os.fstat(descriptor)
                    if (after.st_dev, after.st_ino, after.st_uid) != expected_directory_identity:
                        outcome = "identity_mismatch"
                    elif not stat.S_IMODE(after.st_mode) & stat.S_IWUSR:
                        outcome = "mode_update_failed"
        except OSError:
            outcome = "mode_update_failed"
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    close_failed = True
        if close_failed:
            return "mode_update_failed"
        if outcome is not None:
            return outcome

    try:
        current_root = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "state_unavailable"
    if (current_root.st_dev, current_root.st_ino, current_root.st_uid) != expected_identity:
        return "identity_mismatch"
    if stat.S_ISLNK(current_root.st_mode) or not stat.S_ISDIR(current_root.st_mode):
        return "unsafe_root"
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError:
        return "remove_failed"
    try:
        os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return "state_unavailable"
    return "remains"


def _mark_candidate_cleanup_failure(
    error: BaseException,
    component: str,
    outcome: str,
) -> None:
    if isinstance(error, CandidateError):
        error.cleanup_failed = True
        if error.cleanup_component is None and component in CANDIDATE_CLEANUP_COMPONENTS:
            error.cleanup_component = component
        if error.cleanup_outcome is None and outcome in CANDIDATE_CLEANUP_OUTCOMES:
            error.cleanup_outcome = outcome
        return
    try:
        setattr(error, "candidate_cleanup_failed", True)
        existing_component = getattr(error, "candidate_cleanup_component", None)
        existing_outcome = getattr(error, "candidate_cleanup_outcome", None)
        if existing_component not in CANDIDATE_CLEANUP_COMPONENTS and component in CANDIDATE_CLEANUP_COMPONENTS:
            setattr(error, "candidate_cleanup_component", component)
        if existing_outcome not in CANDIDATE_CLEANUP_OUTCOMES and outcome in CANDIDATE_CLEANUP_OUTCOMES:
            setattr(error, "candidate_cleanup_outcome", outcome)
    except (AttributeError, TypeError):
        pass


def _stage_default_failure_reason(stage: str) -> str:
    return {
        "candidate_artifact": "artifact_validation_failed",
        "chromium_sandbox_install": "privileged_exit",
        "chromium_sandbox_validation": "helper_metadata",
        "browser_environment": "browser_cache_invalid",
        "browser_trust": "certificate_failed",
        "database_migration": "migration_failed",
        "candidate_services": "service_readiness_failed",
        "candidate_gateway": "gateway_setup_failed",
        "public_fixture": "fixture_setup_failed",
        "browser_journeys": "browser_journeys_failed",
        "candidate_report": "report_invalid",
        "candidate_cleanup": "cleanup_failed",
    }.get(stage, "unexpected_error")


def _validate_staged_release_artifact(
    *,
    root: Path,
    archive_copy: Path,
    checksum: Path,
    app: Path,
    validator: Path,
    release_slug: str,
    expected_source_sha: str,
    owner: int,
    group: int,
) -> None:
    try:
        subprocess.run(
            [
                "sudo", "-n", "chown", "root:root", str(root), str(archive_copy),
                str(checksum), str(app),
            ],
            check=True,
            timeout=30,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "sudo", "-n",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
            ],
            check=True,
            timeout=120,
        )
        subprocess.run(
            [
                "sudo", "-n",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
                "--extract-to", str(app),
            ],
            check=True,
            timeout=180,
        )
    finally:
        try:
            subprocess.run(
                ["sudo", "-n", "chown", f"{owner}:{group}", str(root)],
                check=True,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            subprocess.run(
                ["sudo", "-n", "chown", "-R", f"{owner}:{group}", str(app)],
                check=True,
                timeout=120,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def _stage_compatibility_candidate(
    args: argparse.Namespace,
    *,
    staging_root: Path,
    env: dict[str, str],
) -> tuple[Path, Path, list[str]]:
    archive_path = args.compatibility_candidate_archive
    try:
        archive = archive_path.resolve(strict=True)
        archive_size = archive.stat().st_size
        archive_digest = _sha(archive)
    except OSError as exc:
        raise CandidateError(
            "candidate schema compatibility archive is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_unavailable",
        ) from exc
    if archive_size > MAX_ARCHIVE_BYTES or archive_digest != args.compatibility_candidate_archive_sha256:
        raise CandidateError(
            "candidate schema compatibility archive identity differs",
            stage_code="candidate_artifact",
            reason_code="artifact_digest_mismatch",
        )
    if (
        not SHA_RE.fullmatch(args.compatibility_candidate_source_sha)
        or not SLUG_RE.fullmatch(args.compatibility_candidate_release_slug)
        or not re.fullmatch(r"[1-9][0-9]{0,31}", args.compatibility_candidate_outer_artifact_id)
        or not HEX_RE.fullmatch(args.compatibility_candidate_outer_artifact_digest.removeprefix("sha256:"))
    ):
        raise CandidateError(
            "candidate schema compatibility identity is malformed",
            stage_code="candidate_artifact",
            reason_code="release_identity_invalid",
        )
    try:
        candidate_root = staging_root / "candidate"
        candidate_root.mkdir(mode=0o700)
        archive_copy, checksum = _acceptance_staging_paths(candidate_root, args.compatibility_candidate_release_slug)
        checksum.write_text(f"{args.compatibility_candidate_archive_sha256}  {archive_copy.name}\n", encoding="ascii")
        shutil.copyfile(archive, archive_copy)
        app = candidate_root / "app"
        app.mkdir(mode=0o700)
    except OSError as exc:
        raise CandidateError(
            "candidate schema compatibility staging failed",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        ) from exc
    validator = Path(__file__).resolve().with_name("platform_validate_release_artifact.py")
    try:
        _validate_staged_release_artifact(
            root=candidate_root,
            archive_copy=archive_copy,
            checksum=checksum,
            app=app,
            validator=validator,
            release_slug=args.compatibility_candidate_release_slug,
            expected_source_sha=args.compatibility_candidate_source_sha,
            owner=os.geteuid(),
            group=os.getegid(),
        )
    except Exception as exc:
        raise CandidateError(
            "candidate schema compatibility archive validation failed",
            stage_code="candidate_artifact",
            reason_code="artifact_validation_failed",
        ) from exc
    archive_copy.unlink()
    checksum.unlink()
    candidate = app / args.compatibility_candidate_release_slug
    try:
        metadata = json.loads((candidate / "RELEASE.json").read_text(encoding="ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError(
            "candidate schema compatibility manifest is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_validation_failed",
        ) from exc
    if (
        not isinstance(metadata, dict)
        or metadata.get("source_git_commit") != args.compatibility_candidate_source_sha
        or metadata.get("release_slug") != args.compatibility_candidate_release_slug
        or _sha(archive) != args.compatibility_candidate_archive_sha256
    ):
        raise CandidateError(
            "candidate schema compatibility archive identity differs",
            stage_code="candidate_artifact",
            reason_code="identity_mismatch",
        )
    venv = candidate_root / "venv"
    _run(
        [sys.executable, "-m", "venv", str(venv)], cwd=candidate,
        env=env, timeout=60, stage_code="candidate_artifact", reason_code="venv_create_failed",
    )
    _run(
        [str(venv / "bin" / "pip"), "install", "--no-index", "--find-links", str(candidate / "wheelhouse"),
         "--requirement", str(candidate / "requirements-platform.freeze.txt")],
        cwd=candidate, env=env, timeout=600,
        stage_code="candidate_artifact", reason_code="offline_wheel_install_failed",
    )
    runtime_env = dict(env)
    runtime_env.update({
        "PATH": f"{venv / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}",
        "PYTHONPATH": str(candidate),
        "PLATFORM_ROOT_DIR": str(candidate),
        "PLATFORM_ENV_FILE": "/dev/null",
    })
    heads = _candidate_source_heads(venv / "bin" / "python", cwd=candidate, env=runtime_env)
    if len(heads) != 1:
        raise CandidateError(
            "candidate Alembic source must have one head",
            stage_code="database_migration",
            reason_code="migration_head_invalid",
        )
    return candidate, venv, heads


def run_acceptance(
    args: argparse.Namespace,
    *,
    migration_mode: str = "upgrade",
    redis_port: int = 6379,
    expected_schema_head: str | None = None,
    database_binding: dict[str, str] | None = None,
    receipt_output_override: Path | None = None,
) -> dict[str, Any]:
    _validate_candidate_acceptance_ci_identity(args)
    expected_redis_port = 6380 if migration_mode == "preserve" else 6379
    if migration_mode not in {"upgrade", "preserve"} or (
        migration_mode == "preserve" and (
            args.role != "baseline"
            or not expected_schema_head
            or database_binding is None
            or receipt_output_override is None
        )
    ) or type(redis_port) is not int or redis_port != expected_redis_port:
        raise CandidateError(
            "candidate acceptance mode or Redis endpoint is invalid",
            stage_code="runner_identity",
            reason_code="identity_mismatch",
        )
    if database_binding is not None and args.role != "baseline":
        raise CandidateError(
            "database-bound acceptance is restricted to the baseline job",
            stage_code="runner_identity",
            reason_code="identity_mismatch",
        )
    receipt_output_path = receipt_output_override or args.receipt_output
    if not receipt_output_path.is_absolute() or receipt_output_path.exists() or receipt_output_path.is_symlink():
        raise CandidateError(
            "candidate receipt output must be absolute and fresh",
            stage_code="candidate_report",
            reason_code="report_invalid",
        )
    try:
        archive = args.release_archive.resolve(strict=True)
        archive_size = archive.stat().st_size
        archive_digest = _sha(archive)
    except OSError as exc:
        raise CandidateError(
            "candidate archive is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_unavailable",
        ) from exc
    if archive_size > MAX_ARCHIVE_BYTES:
        raise CandidateError(
            "candidate archive is oversized",
            stage_code="candidate_artifact",
            reason_code="artifact_size_invalid",
        )
    if archive_digest != args.archive_sha256:
        raise CandidateError(
            "candidate archive digest differs",
            stage_code="candidate_artifact",
            reason_code="artifact_digest_mismatch",
        )
    if not SHA_RE.fullmatch(args.expected_source_sha) or not SLUG_RE.fullmatch(args.release_slug):
        raise CandidateError(
            "candidate release identity is malformed",
            stage_code="candidate_artifact",
            reason_code="release_identity_invalid",
        )
    postgres_service_id = os.environ.get("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID", "")
    postgres_server_address = _candidate_postgres_server_address(postgres_service_id)
    root: Path | None = None
    root_identity: tuple[int, int, int] | None = None
    try:
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        root = Path(tempfile.mkdtemp(prefix=".candidate-acceptance-work-", dir=runner_temp))
        root_identity = _candidate_workspace_identity(root)
        if root_identity is None:
            raise OSError("candidate workspace identity is invalid")
        os.chmod(root, 0o700)
    except Exception as exc:
        error = CandidateError(
            "candidate runner temporary storage is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        )
        if root is not None:
            outcome = _remove_candidate_workspace(root, expected_identity=root_identity)
            if outcome is not None:
                _mark_candidate_cleanup_failure(error, "workspace", outcome)
        raise error from exc
    if root is None or root_identity is None:
        raise CandidateError(
            "candidate runner temporary storage is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        )
    owner = os.geteuid()
    validator = Path(__file__).resolve().with_name("platform_validate_release_artifact.py")
    archive_copy, checksum = _acceptance_staging_paths(root, args.release_slug)
    try:
        checksum.write_text(f"{args.archive_sha256}  {archive_copy.name}\n", encoding="ascii")
        shutil.copyfile(archive, archive_copy)
        app = root / "app"
        app.mkdir(mode=0o700)
    except OSError as exc:
        error = CandidateError(
            "candidate artifact staging failed",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        )
        outcome = _remove_candidate_workspace(root, expected_identity=root_identity)
        if outcome is not None:
            _mark_candidate_cleanup_failure(error, "workspace", outcome)
        raise error from exc
    try:
        _validate_staged_release_artifact(
            root=root,
            archive_copy=archive_copy,
            checksum=checksum,
            app=app,
            validator=validator,
            release_slug=args.release_slug,
            expected_source_sha=args.expected_source_sha,
            owner=owner,
            group=os.getegid(),
        )
    except Exception as exc:
        error = CandidateError(
            "candidate artifact validation failed",
            stage_code="candidate_artifact",
            reason_code="artifact_validation_failed",
        )
        outcome = _remove_candidate_workspace(root, expected_identity=root_identity)
        if outcome is not None:
            _mark_candidate_cleanup_failure(error, "workspace", outcome)
        raise error from exc
    try:
        for path in (archive_copy, checksum):
            path.unlink()
        candidate = app / args.release_slug
        release_file = candidate / "RELEASE.json"
        try:
            metadata = json.loads(release_file.read_text(encoding="ascii"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CandidateError(
                "candidate release manifest is unavailable",
                stage_code="candidate_artifact",
                reason_code="artifact_validation_failed",
            ) from exc
        if (
            not isinstance(metadata, dict)
            or metadata.get("source_git_commit") != args.expected_source_sha
            or metadata.get("release_slug") != args.release_slug
        ):
            raise CandidateError(
                "candidate extracted manifest identity differs",
                stage_code="candidate_artifact",
                reason_code="identity_mismatch",
            )
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise CandidateError(
                "candidate archive is oversized",
                stage_code="candidate_artifact",
                reason_code="artifact_size_invalid",
            )

        venv = root / "venv"
        _run(
            [sys.executable, "-m", "venv", str(venv)], cwd=candidate,
            env=os.environ.copy(), timeout=60, stage_code="candidate_artifact", reason_code="venv_create_failed",
        )
        _run([str(venv / "bin" / "pip"), "install", "--no-index", "--find-links", str(candidate / "wheelhouse"),
              "--requirement", str(candidate / "requirements-platform.freeze.txt")], cwd=candidate,
             env=os.environ.copy(), timeout=600, stage_code="candidate_artifact", reason_code="offline_wheel_install_failed")
    except BaseException as exc:
        outcome = _remove_candidate_workspace(root, expected_identity=root_identity)
        if outcome is not None:
            _mark_candidate_cleanup_failure(exc, "workspace", outcome)
        raise

    test_password = "candidate-ci-only-password"
    db_url = _candidate_test_database_url(test_password)
    redis_url, redis_broker_url, redis_result_backend_url = _candidate_redis_urls(redis_port)
    run_id = f"{args.github_run_id}-{args.github_run_attempt}"
    chromium_sandbox_runtime_token = secrets.token_hex(16)
    fixture_dir = root / "public-fixture"
    manifest_path = fixture_dir / "manifest.json"
    report_path = root / "journeys.json"
    receipt_path = root / "fixture-cleanup.json"
    session_path = root / "session-state.json"
    child_env = {
        "PATH": f"{venv / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(candidate),
        "PLATFORM_ROOT_DIR": str(candidate), "PLATFORM_APP_DIR": str(root),
        "PLATFORM_SHARED_DIR": str(root), "PLATFORM_PYTHON_BIN": str(venv / "bin" / "python"),
        "PLATFORM_NODE_BIN": shutil.which("node") or "/usr/bin/node",
        "PLATFORM_ENVIRONMENT": "test", "PLATFORM_LOG_LEVEL": "WARNING",
        "PLATFORM_DATABASE_URL": db_url, "PLATFORM_DB_SCHEMA": "platform",
        "PLATFORM_REDIS_URL": redis_url,
        "PLATFORM_CELERY_BROKER_URL": redis_broker_url,
        "PLATFORM_CELERY_RESULT_BACKEND": redis_result_backend_url,
        "PLATFORM_WEB_ORIGIN": ORIGIN, "PLATFORM_COOKIE_SECURE": "true",
        "PLATFORM_SECRET_KEY": secrets.token_urlsafe(48),
        "PLATFORM_SESSION_COOKIE_NAME": "__Host-platform_candidate_session",
        "PLATFORM_TURNSTILE_MODE": "off", "PLATFORM_CSRF_ENABLED": "true",
        "PLATFORM_AUTH_RATE_LIMIT_ENABLED": "false", "PLATFORM_PUBLIC_REGISTRATION_ENABLED": "false",
        "PLATFORM_API_HOST": "127.0.0.1", "PLATFORM_API_PORT": "8010",
        "PLATFORM_API_WORKERS": "1", "PLATFORM_API_FORWARDED_ALLOW_IPS": "127.0.0.1",
        "PLATFORM_WEB_BIND_HOST": "127.0.0.1", "PLATFORM_WEB_PORT": "3000",
        "PLATFORM_WEB_WORKERS": "1", "PLATFORM_API_INTERNAL_ORIGIN": "http://127.0.0.1:8010",
        "PLATFORM_WEB_SERVER_AUTH_TRANSPORT": "node", "PLATFORM_WEB_NEXT_COMPRESSION": "false",
        "PLATFORM_CANDIDATE_SOURCE_SHA": args.expected_source_sha,
        "PLATFORM_CANDIDATE_RUN_ID": run_id, "PLATFORM_CANDIDATE_ROOT": str(candidate),
        "PLATFORM_CANDIDATE_ORIGIN": ORIGIN,
        "PLATFORM_CANDIDATE_FIXTURE_RECEIPT": str(receipt_path),
        "PLATFORM_CANDIDATE_SESSION_FILE": str(session_path),
        "PLATFORM_CANDIDATE_REPORT": str(report_path),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR": str(fixture_dir),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST": str(manifest_path),
        "PLATFORM_CANDIDATE_ARCHIVE_SHA256": args.archive_sha256,
    }
    web_env = _candidate_web_env(child_env, role=args.role)
    fixture_env = dict(child_env)
    fixture_env["PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR"] = postgres_server_address
    processes: list[subprocess.Popen[bytes]] = []
    task_worker: subprocess.Popen[bytes] | None = None
    gateway: CandidateGateway | None = None
    fixture_setup_started = False
    fixture_cleanup_complete = False
    gateway_thread: threading.Thread | None = None
    hosts_original: bytes | None = None
    trusted_ca = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
    # The harness and Playwright contract come from the authenticated P
    # checkout that launched this job. The served API/web runtime remains the
    # exact archive selected above (E for --role baseline).
    fixture = Path(__file__).resolve().with_name("platform_candidate_qa_fixtures.py")
    chromium_sandbox_installed = False
    chromium_sandbox_path: Path | None = None
    browser_process_state = {"process_group_empty": True}
    current_stage = "chromium_sandbox_install"
    primary_error: CandidateError | None = None
    source_head: str | None = None
    bound_database_oid: int | None = None
    bound_database_sha256: str | None = None
    expected_database_rows: list[str] | None = None
    try:
        # Chromium keeps its normal namespace sandbox. Its pinned set-id helper
        # lives outside runner-writable storage and is removed after the browser
        # process group exits.
        current_stage = "browser_environment"
        browser_cache_root = Path(_candidate_playwright_browsers_path(runner_temp, role=args.role))
        current_stage = "chromium_sandbox_install"
        chromium_sandbox_path = _install_candidate_chromium_sandbox(
            browser_cache_root, run_id=run_id, role=args.role,
            runtime_token=chromium_sandbox_runtime_token, runner_temp=runner_temp,
        )
        chromium_sandbox_installed = True
        current_stage = "browser_environment"
        browser_env = _candidate_browser_env(
            web_env, report_path, runner_temp=runner_temp,
            chromium_sandbox_path=chromium_sandbox_path,
            browser_cache_root=str(browser_cache_root),
        )
        # Establish browser trust before migrations or candidate services start.
        # The certificate trust DB is scoped to this run's private HOME.
        current_stage = "browser_trust"
        hosts_original = _host_alias()
        cert = _tls_certificate(root)
        _install_candidate_ca_in_chromium_nss(cert, home=root)
        current_stage = "database_migration"
        if migration_mode == "upgrade":
            _run(
                [str(venv / "bin" / "python"), "-m", "alembic", "upgrade", "head"], cwd=candidate,
                env=child_env, timeout=600, stage_code="database_migration", reason_code="migration_failed",
            )
        else:
            current_stage = "database_binding"
        if database_binding is not None:
            if migration_mode == "upgrade":
                source_heads = _candidate_source_heads(venv / "bin" / "python", cwd=candidate, env=child_env)
                if len(source_heads) != 1:
                    raise CandidateError(
                        "baseline Alembic source must have one head",
                        stage_code="database_migration",
                        reason_code="migration_head_invalid",
                    )
                source_head = source_heads[0]
                expected_database_rows = [source_head]
            else:
                if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", expected_schema_head or ""):
                    raise CandidateError(
                        "preserved database head is invalid",
                        stage_code="database_binding",
                        reason_code="migration_head_invalid",
                    )
                expected_database_rows = [str(expected_schema_head)]
            state = _candidate_database_state(venv / "bin" / "python", cwd=candidate, env=child_env)
            if state["version_rows"] != expected_database_rows:
                raise CandidateError(
                    "candidate database migration head differs",
                    stage_code="database_binding",
                    reason_code="migration_head_mismatch",
                )
            bound_database_oid = state["database_oid"]
            bound_database_sha256 = _database_state_binding(state, database_binding)
        current_stage = "candidate_services"
        worker_env = _candidate_task_worker_env(child_env, redis_port=redis_port)
        api = subprocess.Popen([str(candidate / "tools" / "platform_run_api.sh")], cwd=candidate,
                               env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(api)
        web = subprocess.Popen([str(candidate / "tools" / "platform_run_web.sh")], cwd=candidate,
                               env=web_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(web)
        _wait_http("http://127.0.0.1:8010/api/v1/health/ready", timeout=90, env=child_env)
        task_worker, worker_node = _start_candidate_task_worker(
            venv / "bin" / "python", cwd=candidate, env=worker_env, run_id=run_id, role=args.role,
        )
        processes.append(task_worker)
        _wait_candidate_task_worker(
            task_worker, python=venv / "bin" / "python", cwd=candidate, env=worker_env, node=worker_node,
        )
        current_stage = "candidate_gateway"
        gateway = CandidateGateway(
            ("127.0.0.1", 8443), candidate, 8010, 3000, args.archive_sha256
        )
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, root / "candidate.key")
        def require_candidate_sni(_socket: ssl.SSLSocket, server_name: str | None, _context: ssl.SSLContext) -> None:
            if server_name != "candidate.local.test":
                raise ssl.SSLError("candidate TLS SNI identity mismatch")
        tls.set_servername_callback(require_candidate_sni)
        gateway.socket = tls.wrap_socket(gateway.socket, server_side=True)
        gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        gateway_thread.start()
        _wait_http(f"{ORIGIN}/_candidate/identity", timeout=15, env=child_env)

        current_stage = "public_fixture"
        fetch_env = dict(fixture_env)
        if _retained_fixture_authorized(args):
            fetch_env["PLATFORM_CANDIDATE_75F9_OWNER"] = (
                f"{_RETAINED_BASELINE['run_id']}.{_RETAINED_BASELINE['run_attempt']}.{_RETAINED_BASELINE['source_sha']}"
            )
        _run([sys.executable, str(fixture), "fetch-public", "--output-dir", str(fixture_dir),
              "--manifest", str(manifest_path), "--expected-source-sha", args.expected_source_sha,
              "--run-id", run_id], cwd=candidate, env=fetch_env, timeout=120,
             stage_code="public_fixture", reason_code="fixture_setup_failed")
        fixture_setup_started = True
        _run([str(venv / "bin" / "python"), str(fixture), "prepare", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=120,
             stage_code="public_fixture", reason_code="fixture_setup_failed")
        # Rendering / can populate Redis and the Next.js feed cache. Seed the captured feed first.
        current_stage = "candidate_services"
        _wait_http("http://127.0.0.1:3000/", timeout=90, env=child_env)
        web_dir = Path(__file__).resolve().parents[1] / "apps" / "platform_web"
        current_stage = "browser_journeys"
        _run_browser_tests(
            [str(web_dir / "node_modules" / ".bin" / "playwright"), "test", "--config",
             "tests/candidate-release/playwright.config.ts"],
            cwd=web_dir, env=browser_env, timeout=2400, state=browser_process_state,
        )
        if task_worker is not None:
            try:
                task_worker_stopped = _terminate_candidate_process_group(task_worker, wait_timeout=10)
            except Exception as exc:
                raise CandidateError(
                    "candidate task worker process group could not be reaped",
                    stage_code="candidate_services",
                    reason_code="cleanup_failed",
                ) from exc
            if not task_worker_stopped:
                raise CandidateError(
                    "candidate task worker process group did not exit",
                    stage_code="candidate_services",
                    reason_code="cleanup_failed",
                )
        current_stage = "public_fixture"
        _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180,
             stage_code="public_fixture", reason_code="fixture_setup_failed")
        fixture_cleanup_complete = True
        current_stage = "candidate_report"
        _run([str(venv / "bin" / "python"), str(fixture), "finalize-report", "--receipt", str(receipt_path),
              "--report", str(report_path), "--expected-source-sha", args.expected_source_sha,
              "--expected-marker", run_id, "--session-file", str(session_path)], cwd=candidate,
             env=fixture_env, timeout=60, stage_code="candidate_report", reason_code="report_invalid")
        report, report_digest = _validate_report(report_path, source_sha=args.expected_source_sha,
                                                 release_slug=args.release_slug, run_id=run_id,
                                                 fixture_receipt=receipt_path, session_file=session_path)
        redis_identity_digest = _candidate_fixture_redis_identity_digest(receipt_path)
        public_manifest_digest = _sha(manifest_path)
        if database_binding is not None:
            final_state = _candidate_database_state(venv / "bin" / "python", cwd=candidate, env=child_env)
            final_binding = _database_state_binding(final_state, database_binding)
            if (
                final_state["database_oid"] != bound_database_oid
                or final_binding != bound_database_sha256
                or final_state["version_rows"] != expected_database_rows
            ):
                raise CandidateError(
                    "candidate database binding changed during acceptance",
                    stage_code="database_binding",
                    reason_code="database_binding_mismatch",
                )
        receipt = {
            "schema_version": 2 if database_binding is not None else 1,
            "kind": "platform-candidate-acceptance",
            "status": "passed",
            "source_sha": args.expected_source_sha,
            "release_slug": args.release_slug,
            "artifact_sha256": args.archive_sha256,
            "outer_artifact_id": args.outer_artifact_id,
            "outer_artifact_digest": args.outer_artifact_digest,
            "workflow_run_id": args.github_run_id,
            "workflow_run_attempt": args.github_run_attempt,
            "classifier_run_id": args.classifier_run_id,
            "classifier_run_attempt": args.classifier_run_attempt,
            "security_provenance_digest": args.security_provenance_digest or None,
            "baseline_runtime_proof_digest": args.baseline_runtime_proof_digest or None,
            "public_source_id": report["public_source_id"],
            "public_fixture_manifest_sha256": public_manifest_digest,
            "journey_report_sha256": report_digest,
            "cleanup_receipt_sha256": _sha(receipt_path),
            "journeys": REQUIRED_JOURNEYS,
            "test_counts": report["test_counts"],
            "checks": {
                "artifact_identity": "passed", "isolated_database_migration": "passed",
                "candidate_api_and_web": "passed", "canonical_tls_and_sni": "passed",
                "candidate_static_assets": "passed", "public_patch_source": "passed",
                "public_icon_reachability": "passed", "authenticated_user_journeys": "passed",
                "fixture_cleanup": "passed",
            },
        }
        if database_binding is not None:
            receipt["database_oid"] = bound_database_oid
            receipt["database_binding_sha256"] = bound_database_sha256
        _write_private_json(receipt_output_path, receipt)
    except CandidateError as exc:
        if exc.stage_code == "candidate_acceptance":
            exc.stage_code = current_stage
        if exc.reason_code == "candidate_error":
            exc.reason_code = _stage_default_failure_reason(exc.stage_code)
        primary_error = exc
        raise
    except Exception as exc:
        primary_error = CandidateError(
            "candidate acceptance operation failed",
            stage_code=current_stage,
            reason_code=_stage_default_failure_reason(current_stage),
        )
        raise primary_error from exc
    finally:
        cleanup_failures: list[tuple[str, str]] = []
        candidate_process_groups_empty = True
        if gateway:
            try:
                gateway.shutdown()
            except Exception:
                cleanup_failures.append(("gateway", "shutdown_failed"))
            try:
                gateway.server_close()
            except Exception:
                cleanup_failures.append(("gateway", "close_failed"))
        if gateway_thread is not None:
            try:
                gateway_thread.join(timeout=5)
            except Exception:
                candidate_process_groups_empty = False
                cleanup_failures.append(("gateway_thread", "join_failed"))
            if gateway_thread.is_alive():
                candidate_process_groups_empty = False
                cleanup_failures.append(("gateway_thread", "not_empty"))
        for process in reversed(processes):
            try:
                process_group_empty = _terminate_candidate_process_group(process, wait_timeout=10)
            except Exception:
                process_group_empty = False
            if not process_group_empty:
                candidate_process_groups_empty = False
                cleanup_failures.append(("candidate_processes", "not_empty"))
        all_candidate_processes_empty = candidate_process_groups_empty and browser_process_state["process_group_empty"]
        if fixture_setup_started and not fixture_cleanup_complete:
            if all_candidate_processes_empty and receipt_path.exists():
                try:
                    _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
                          "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180,
                         stage_code="public_fixture", reason_code="fixture_setup_failed")
                    fixture_cleanup_complete = True
                except Exception:
                    cleanup_failures.append(("fixture", "cleanup_failed"))
            else:
                cleanup_failures.append(("fixture", "deferred"))
        if all_candidate_processes_empty:
            try:
                session_path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_failures.append(("session", "unlink_failed"))
        if hosts_original is not None and all_candidate_processes_empty:
            try:
                _sudo_python(
                    "import os, pathlib; p=pathlib.Path('/etc/hosts'); incoming=__import__('sys').stdin.buffer.read(); "
                    "t=p.with_name('.hosts-candidate-restore-'+str(os.getpid())); t.write_bytes(incoming); "
                    "os.chmod(t, 0o644); os.chown(t, 0, 0); os.replace(t, p)", hosts_original
                )
            except Exception:
                cleanup_failures.append(("hosts", "restore_failed"))
        if all_candidate_processes_empty:
            try:
                subprocess.run(["sudo", "-n", "rm", "-f", "--", str(trusted_ca)], check=True, timeout=30,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                subprocess.run(["sudo", "-n", "update-ca-certificates"], check=True, timeout=30,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                cleanup_failures.append(("ca", "cleanup_failed"))
        if not browser_process_state["process_group_empty"]:
            cleanup_failures.append(("browser_processes", "not_empty"))
        elif chromium_sandbox_installed:
            try:
                _cleanup_candidate_chromium_sandbox(
                    run_id=run_id, role=args.role, runtime_token=chromium_sandbox_runtime_token
                )
            except Exception:
                cleanup_failures.append(("chromium_sandbox", "cleanup_failed"))
        fixture_state_closed = not fixture_setup_started or fixture_cleanup_complete
        if all_candidate_processes_empty and fixture_state_closed:
            outcome = _remove_candidate_workspace(root, expected_identity=root_identity)
            if outcome is not None:
                cleanup_failures.append(("workspace", outcome))
        else:
            cleanup_failures.append(("workspace", "deferred"))
        if cleanup_failures:
            cleanup_component, cleanup_outcome = cleanup_failures[0]
            if primary_error is not None:
                _mark_candidate_cleanup_failure(primary_error, cleanup_component, cleanup_outcome)
            else:
                error = CandidateError(
                    "candidate acceptance cleanup failed",
                    stage_code="candidate_cleanup",
                    reason_code="cleanup_failed",
                )
                _mark_candidate_cleanup_failure(error, cleanup_component, cleanup_outcome)
                raise error
    return {
        "receipt": receipt,
        "source_head": source_head,
        "database_oid": bound_database_oid,
        "database_binding_sha256": bound_database_sha256,
        "journey_report_sha256": report_digest,
        "cleanup_receipt_sha256": receipt["cleanup_receipt_sha256"],
        "redis_identity_digest": redis_identity_digest,
    }


def _classify_baseline_candidate_archives(args: argparse.Namespace) -> tuple[str, str, str]:
    def identity(
        *, archive_path: Path, archive_sha256: str, source_sha: str, release_slug: str,
        outer_artifact_id: str, outer_artifact_digest: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, tuple[str, ...]]]]:
        slug = candidate_baseline.SLUG_RE.fullmatch(release_slug)
        if slug is None:
            raise CandidateError(
                "baseline runtime compatibility release slug is invalid",
                stage_code="candidate_artifact",
                reason_code="identity_mismatch",
            )
        canonical_outer_digest = f"sha256:{outer_artifact_digest.removeprefix('sha256:')}"
        try:
            return candidate_baseline._archive_identity(
                archive_path=archive_path,
                expected_sha256=archive_sha256,
                source_sha=source_sha,
                release_slug=release_slug,
                outer_artifact_id=outer_artifact_id,
                outer_artifact_digest=canonical_outer_digest,
                run_id=slug.group(1),
                run_attempt=slug.group(2),
            )
        except candidate_baseline.BaselineError as exc:
            raise CandidateError(
                "baseline runtime compatibility archive inventory failed",
                stage_code="candidate_artifact",
                reason_code="artifact_validation_failed",
            ) from exc

    baseline, baseline_revisions, _ = identity(
        archive_path=args.release_archive,
        archive_sha256=args.archive_sha256,
        source_sha=args.expected_source_sha,
        release_slug=args.release_slug,
        outer_artifact_id=args.outer_artifact_id,
        outer_artifact_digest=args.outer_artifact_digest,
    )
    candidate, candidate_revisions, candidate_revision_metadata = identity(
        archive_path=args.compatibility_candidate_archive,
        archive_sha256=args.compatibility_candidate_archive_sha256,
        source_sha=args.compatibility_candidate_source_sha,
        release_slug=args.compatibility_candidate_release_slug,
        outer_artifact_id=args.compatibility_candidate_outer_artifact_id,
        outer_artifact_digest=args.compatibility_candidate_outer_artifact_digest,
    )
    try:
        change_kind, _added_revision = candidate_baseline.classify_revision_compatibility(
            baseline_head=baseline["head"],
            baseline_revisions=baseline_revisions,
            candidate_head=candidate["head"],
            candidate_revisions=candidate_revisions,
            candidate_revision_metadata=candidate_revision_metadata,
        )
    except candidate_baseline.BaselineError as exc:
        raise CandidateError(
            "baseline runtime compatibility revisions are not a supported change",
            stage_code="database_migration",
            reason_code="migration_head_mismatch",
        ) from exc
    return change_kind, baseline["head"], candidate["head"]


def run_baseline_runtime_compatibility(args: argparse.Namespace) -> None:
    if args.role != "baseline":
        raise CandidateError(
            "baseline schema compatibility requires the baseline job role",
            stage_code="runner_identity",
            reason_code="identity_mismatch",
        )
    _validate_candidate_acceptance_ci_identity(args)
    change_kind, inventory_baseline_head, inventory_candidate_head = _classify_baseline_candidate_archives(args)
    if change_kind == "same_head":
        run_acceptance(args)
        return
    if change_kind != "single_direct_child":
        raise CandidateError(
            "baseline runtime compatibility revision change is unsupported",
            stage_code="database_migration",
            reason_code="migration_head_mismatch",
        )
    _validate_candidate_redis_services()
    runtime_root: Path | None = None
    runtime_root_identity: tuple[int, int, int] | None = None
    try:
        runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
        proof_parent = args.runtime_proof_output.parent.resolve(strict=True)
        receipt_parent = args.receipt_output.parent.resolve(strict=True)
        if runner_temp not in proof_parent.parents or runner_temp not in receipt_parent.parents:
            raise CandidateError(
                "baseline runtime proof outputs must remain in runner temporary storage",
                stage_code="candidate_report",
                reason_code="report_invalid",
            )
        runtime_root = Path(tempfile.mkdtemp(prefix=".candidate-baseline-runtime-work-", dir=runner_temp))
        runtime_root_identity = _candidate_workspace_identity(runtime_root)
        if runtime_root_identity is None:
            raise OSError("baseline runtime workspace identity is invalid")
        os.chmod(runtime_root, 0o700)
    except CandidateError:
        raise
    except (KeyError, OSError, RuntimeError) as exc:
        error = CandidateError(
            "baseline runtime compatibility workspace is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        )
        if runtime_root is not None:
            outcome = _remove_candidate_workspace(runtime_root, expected_identity=runtime_root_identity)
            if outcome is not None:
                _mark_candidate_cleanup_failure(error, "workspace", outcome)
        raise error from exc
    if runtime_root is None:
        raise CandidateError(
            "baseline runtime compatibility workspace is unavailable",
            stage_code="candidate_artifact",
            reason_code="artifact_staging_failed",
        )
    if (
        not args.runtime_proof_output.is_absolute()
        or args.runtime_proof_output.exists()
        or args.runtime_proof_output.is_symlink()
    ):
        error = CandidateError(
            "baseline runtime proof output must be absolute and fresh",
            stage_code="candidate_report",
            reason_code="report_invalid",
        )
        outcome = _remove_candidate_workspace(runtime_root, expected_identity=runtime_root_identity)
        if outcome is not None:
            _mark_candidate_cleanup_failure(error, "workspace", outcome)
        raise error
    postgres_service_id = os.environ.get("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID", "")
    try:
        _candidate_postgres_server_address(postgres_service_id)
        binding_context = _database_binding_context(args, postgres_service_id)
        setup_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(runtime_root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
    except BaseException as exc:
        outcome = _remove_candidate_workspace(runtime_root, expected_identity=runtime_root_identity)
        if outcome is not None:
            _mark_candidate_cleanup_failure(exc, "workspace", outcome)
        raise
    candidate: Path | None = None
    candidate_venv: Path | None = None
    primary_error: BaseException | None = None
    try:
        candidate, candidate_venv, candidate_heads = _stage_compatibility_candidate(
            args, staging_root=runtime_root, env=setup_env,
        )
        if len(candidate_heads) != 1:
            raise CandidateError(
                "candidate Alembic source must have one head",
                stage_code="database_migration",
                reason_code="migration_head_invalid",
            )
        candidate_head = candidate_heads[0]
        if candidate_head != inventory_candidate_head:
            raise CandidateError(
                "candidate Alembic source head differs from its authenticated archive inventory",
                stage_code="database_migration",
                reason_code="migration_head_mismatch",
            )
        db_url = _candidate_test_database_url("candidate-ci-only-password")
        redis_url, broker_url, result_backend_url = _candidate_redis_urls(6379)
        migration_env = {
            **setup_env,
            "PATH": f"{candidate_venv / 'bin'}:{setup_env['PATH']}",
            "PYTHONPATH": str(candidate),
            "PLATFORM_ROOT_DIR": str(candidate),
            "PLATFORM_APP_DIR": str(runtime_root),
            "PLATFORM_SHARED_DIR": str(runtime_root),
            "PLATFORM_PYTHON_BIN": str(candidate_venv / "bin" / "python"),
            "PLATFORM_ENV_FILE": "/dev/null",
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_LOG_LEVEL": "WARNING",
            "PLATFORM_DATABASE_URL": db_url,
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_REDIS_URL": redis_url,
            "PLATFORM_CELERY_BROKER_URL": broker_url,
            "PLATFORM_CELERY_RESULT_BACKEND": result_backend_url,
            "PLATFORM_SECRET_KEY": secrets.token_urlsafe(48),
        }
        baseline_redis_state = _candidate_redis_state(
            candidate_venv / "bin" / "python", cwd=candidate, env=migration_env,
        )
        post_migration_redis_url, post_migration_broker_url, post_migration_result_backend_url = (
            _candidate_redis_urls(6380)
        )
        post_migration_redis_state = _candidate_redis_state(
            candidate_venv / "bin" / "python",
            cwd=candidate,
            env={
                **migration_env,
                "PLATFORM_REDIS_URL": post_migration_redis_url,
                "PLATFORM_CELERY_BROKER_URL": post_migration_broker_url,
                "PLATFORM_CELERY_RESULT_BACKEND": post_migration_result_backend_url,
            },
        )
        if baseline_redis_state["run_id"] == post_migration_redis_state["run_id"]:
            raise CandidateError(
                "candidate Redis services do not have distinct server identities",
                stage_code="candidate_services",
                reason_code="redis_identity_invalid",
            )
        baseline_redis_identity_digest = _candidate_redis_identity_digest(baseline_redis_state)
        post_migration_redis_identity_digest = _candidate_redis_identity_digest(post_migration_redis_state)
        first = run_acceptance(
            args,
            redis_port=6379,
            database_binding=binding_context,
        )
        if first.get("redis_identity_digest") != baseline_redis_identity_digest:
            raise CandidateError(
                "baseline acceptance Redis identity differs from its job service",
                stage_code="candidate_services",
                reason_code="redis_identity_invalid",
            )
        baseline_head = first["source_head"]
        baseline_database_oid = first["database_oid"]
        baseline_binding_sha256 = first["database_binding_sha256"]
        if not isinstance(baseline_head, str) or baseline_head != inventory_baseline_head:
            raise CandidateError(
                "baseline Alembic source head differs from its authenticated archive inventory",
                stage_code="database_migration",
                reason_code="migration_head_mismatch",
            )
        baseline_receipt_sha256 = _sha(args.receipt_output)
        pre_migration_state = _candidate_database_state(
            candidate_venv / "bin" / "python", cwd=candidate, env=migration_env,
        )
        pre_binding_sha256 = _database_state_binding(pre_migration_state, binding_context)
        pre_migration_head_rows = pre_migration_state["version_rows"]
        if (
            pre_migration_state["database_oid"] != baseline_database_oid
            or pre_binding_sha256 != baseline_binding_sha256
            or pre_migration_head_rows != [baseline_head]
        ):
            raise CandidateError(
                "baseline database state changed before candidate migration",
                stage_code="database_binding",
                reason_code="database_binding_mismatch",
            )
        _run(
            [str(candidate_venv / "bin" / "python"), "-m", "alembic", "upgrade", "head"],
            cwd=candidate,
            env=migration_env,
            timeout=600,
            stage_code="database_migration",
            reason_code="migration_failed",
        )
        post_migration_state = _candidate_database_state(
            candidate_venv / "bin" / "python", cwd=candidate, env=migration_env,
        )
        post_binding_sha256 = _database_state_binding(post_migration_state, binding_context)
        if (
            post_migration_state["database_oid"] != baseline_database_oid
            or post_binding_sha256 != baseline_binding_sha256
            or post_migration_state["version_rows"] != [candidate_head]
        ):
            raise CandidateError(
                "candidate migration did not preserve the bound database or reach its exact head",
                stage_code="database_migration",
                reason_code="migration_head_mismatch",
            )
        migration_receipt = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-schema-migration",
            "status": "passed",
            "workflow_run_id": args.github_run_id,
            "workflow_run_attempt": args.github_run_attempt,
            "job_id": "baseline-candidate-acceptance",
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": baseline_database_oid,
            "postgres_service_id_sha256": binding_context["postgres_service_id_sha256"],
            "database_binding_sha256": baseline_binding_sha256,
            "candidate_source_sha": args.compatibility_candidate_source_sha,
            "candidate_archive_sha256": args.compatibility_candidate_archive_sha256,
            "pre_migration_head": baseline_head,
            "post_migration_head": candidate_head,
        }
        migration_receipt_sha256 = _canonical_json_sha256(migration_receipt)
        second_receipt_path = runtime_root / "post-migration-acceptance-receipt.json"
        second = run_acceptance(
            args,
            migration_mode="preserve",
            redis_port=6380,
            expected_schema_head=candidate_head,
            database_binding=binding_context,
            receipt_output_override=second_receipt_path,
        )
        if second.get("redis_identity_digest") != post_migration_redis_identity_digest:
            raise CandidateError(
                "post-migration acceptance Redis identity differs from its job service",
                stage_code="candidate_services",
                reason_code="redis_identity_invalid",
            )
        if (
            second["database_oid"] != baseline_database_oid
            or second["database_binding_sha256"] != baseline_binding_sha256
        ):
            raise CandidateError(
                "post-migration baseline acceptance left the bound database",
                stage_code="database_binding",
                reason_code="database_binding_mismatch",
            )
        second_report = second["receipt"].get("test_counts")
        if (
            not isinstance(second_report, dict)
            or second_report != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
        ):
            raise CandidateError(
                "post-migration baseline journey counts are incomplete",
                stage_code="candidate_report",
                reason_code="report_invalid",
            )
        runtime_proof = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-runtime-compatibility",
            "status": "passed",
            "workflow_run_id": args.github_run_id,
            "workflow_run_attempt": args.github_run_attempt,
            "job_id": "baseline-candidate-acceptance",
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": baseline_database_oid,
            "postgres_service_id_sha256": binding_context["postgres_service_id_sha256"],
            "database_binding_sha256": baseline_binding_sha256,
            "baseline_acceptance_receipt_sha256": baseline_receipt_sha256,
            "baseline_source_sha": args.expected_source_sha,
            "baseline_archive_sha256": args.archive_sha256,
            "baseline_head": baseline_head,
            "pre_migration_head": pre_migration_head_rows[0],
            "candidate_source_sha": args.compatibility_candidate_source_sha,
            "candidate_archive_sha256": args.compatibility_candidate_archive_sha256,
            "candidate_head": candidate_head,
            "post_migration_head": post_migration_state["version_rows"][0],
            "candidate_migration_receipt_sha256": migration_receipt_sha256,
            "post_migration_acceptance_receipt_sha256": _sha(second_receipt_path),
            "journey_report_sha256": second["journey_report_sha256"],
            "cleanup_receipt_sha256": second["cleanup_receipt_sha256"],
            "journeys": REQUIRED_JOURNEYS,
            "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
        }
        _write_private_json(args.runtime_proof_output, runtime_proof)
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        outcome = _remove_candidate_workspace(runtime_root, expected_identity=runtime_root_identity)
        if outcome is not None:
            if primary_error is not None:
                _mark_candidate_cleanup_failure(primary_error, "workspace", outcome)
            else:
                error = CandidateError(
                    "baseline runtime compatibility workspace cleanup failed",
                    stage_code="candidate_cleanup",
                    reason_code="cleanup_failed",
                )
                _mark_candidate_cleanup_failure(error, "workspace", outcome)
                raise error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--release-slug", required=True)
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--workflow-mode", choices=("deploy", "recovery-deploy", "baseline-reconcile"), required=True)
    parser.add_argument("--outer-artifact-id", required=True)
    parser.add_argument("--outer-artifact-digest", required=True)
    parser.add_argument("--github-run-id", required=True)
    parser.add_argument("--github-run-attempt", required=True)
    parser.add_argument("--classifier-run-id", required=True)
    parser.add_argument("--classifier-run-attempt", required=True)
    parser.add_argument("--security-provenance-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-required", choices=("true", "false"), default=None)
    parser.add_argument("--role", choices=("target", "baseline"), default="target")
    parser.add_argument("--receipt-output", type=Path, required=True)
    parser.add_argument("--compatibility-candidate-archive", type=Path)
    parser.add_argument("--compatibility-candidate-archive-sha256")
    parser.add_argument("--compatibility-candidate-release-slug")
    parser.add_argument("--compatibility-candidate-source-sha")
    parser.add_argument("--compatibility-candidate-outer-artifact-id")
    parser.add_argument("--compatibility-candidate-outer-artifact-digest")
    parser.add_argument("--runtime-proof-output", type=Path)
    args = parser.parse_args()
    try:
        for field in ("archive_sha256", "outer_artifact_digest"):
            if not HEX_RE.fullmatch(getattr(args, field).removeprefix("sha256:")):
                raise CandidateError(
                    "candidate artifact digest is malformed",
                    stage_code="candidate_artifact",
                    reason_code="identity_mismatch",
                )
        _validate_security_provenance_requirement(
            args.workflow_mode,
            args.security_provenance_digest,
        )
        _validate_baseline_runtime_proof_policy(
            args.workflow_mode,
            args.baseline_runtime_proof_digest,
            args.baseline_runtime_proof_required,
        )
        if not args.receipt_output.is_absolute() or args.receipt_output.exists() or args.receipt_output.is_symlink():
            raise CandidateError(
                "candidate receipt output must be absolute and fresh",
                stage_code="candidate_report",
                reason_code="report_invalid",
            )
        compatibility_values = (
            args.compatibility_candidate_archive,
            args.compatibility_candidate_archive_sha256,
            args.compatibility_candidate_release_slug,
            args.compatibility_candidate_source_sha,
            args.compatibility_candidate_outer_artifact_id,
            args.compatibility_candidate_outer_artifact_digest,
            args.runtime_proof_output,
        )
        compatibility_selected = any(value is not None for value in compatibility_values)
        if compatibility_selected and not all(value is not None for value in compatibility_values):
            raise CandidateError(
                "baseline runtime compatibility inputs are incomplete",
                stage_code="candidate_artifact",
                reason_code="identity_mismatch",
            )
        if compatibility_selected:
            run_baseline_runtime_compatibility(args)
        else:
            run_acceptance(args)
        return 0
    except (CandidateError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(_safe_candidate_error_line(exc), file=sys.stderr)
        return 1
    except Exception as exc:
        print(_safe_candidate_error_line(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
