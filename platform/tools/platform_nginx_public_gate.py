#!/usr/bin/env python3
"""Fail-closed host maintenance gate for the public Nginx origin.

The gate replaces the live platform vhost with a static 503 configuration and
does not report closure until the replacement answers on every origin listener
and every worker from the prior configuration has exited.  The release driver
owns the larger transaction and supplies the exact proof needed to reopen.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import ssl
import stat
import subprocess
import sys
import time
from collections.abc import Mapping
from typing import Any, cast


NGINX_BIN = "/usr/sbin/nginx"
SYSTEMCTL_BIN = "/usr/bin/systemctl"
NGINX_UNIT_PATH = Path("/usr/lib/systemd/system/nginx.service")
NGINX_PID_FILE = Path("/run/nginx.pid")
PROC_NET_TCP = Path("/proc/net/tcp")
PROC_NET_TCP6 = Path("/proc/net/tcp6")
VHOST_AVAILABLE = Path("/etc/nginx/sites-available/deadlock-platform")
VHOST_ENABLED = Path("/etc/nginx/sites-enabled/deadlock-platform")
PUBLIC_GATE_SNIPPET = Path("/etc/nginx/snippets/oldsparky-public-gate.conf")
NGINX_MAIN_CONFIG = Path("/etc/nginx/nginx.conf")
NGINX_SECURITY_SNIPPET = Path("/etc/nginx/snippets/deadlock-platform-security-headers.conf")
TLS_CERTIFICATE = Path("/opt/oldsparky/platform/shared/tls/old-sparky.com-origin.pem")
TLS_PRIVATE_KEY = Path("/opt/oldsparky/platform/shared/tls/old-sparky.com-origin.key")
INCIDENT_APP_DIR = Path("/opt/oldsparky/platform")
INCIDENT_P_RELEASE_SLUG = "gha-49409072065-1-1b3b150bd0b6"
PROCESS_ROOT = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
MAX_DRAIN_TIMEOUT = 600
MAX_SAFE_READ_BYTES = 8 * 1024 * 1024
MAX_PRIVATE_DIAGNOSTIC_BYTES = 2048
GATE_DIAGNOSTIC_PHASES = frozenset({
    "close_precondition",
    "transaction_precondition",
    "close_receipt_parse",
    "close_transaction_binding",
    "active_vhost_validation",
    "nginx_generation_inventory",
    "close_intent_write",
    "snippet_write",
    "maintenance_vhost_write",
    "nginx_config_test",
    "maintenance_dump_check",
    "nginx_generation_replace",
    "closed_generation_verify",
    "closed_receipt_write",
    "verify_closed_precondition",
    "verify_closed_generation",
    "stage_candidate_precondition",
    "stage_candidate_binding",
    "stage_candidate_acceptance",
    "stage_candidate_config",
    "stage_nginx_config_test",
    "stage_nginx_effective_dump",
    "stage_nginx_reload",
    "stage_nginx_worker_drain",
    "stage_closed_origin_probe",
    "stage_private_origin_probe",
    "stage_receipt_write",
    "unknown",
})
GATE_DIAGNOSTIC_ENABLED = False
GATE_DIAGNOSTIC_PHASE = "unknown"
RECEIPT_SCHEMA = 2
HOST_PROOF_NAME = ".candidate-host-gate.json"
HOST_PROOF_SCHEMA = 3
UNIT_CONFIG_POLICY = "stable-config-v2"
SUPPORTED_UNIT_CONFIG_POLICIES = frozenset({"stable-config-v1", "stable-config-v2"})
INCIDENT_PRIOR_P1_RELEASE = Path("/opt/oldsparky/platform/releases/gha-49409072065-1-1b3b150bd0b6")
INCIDENT_PRIOR_E_RELEASE = Path("/opt/oldsparky/platform/releases/gha-46333083805-1-e587696c3e32")
INCIDENT_PRIOR_P1_SOURCE_SHA = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
PREOPEN_DEPLOY_SMOKE_SCHEMA = 1
PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION = 1
STAGE_RECEIPT_NAME = ".release-public-gate-stage.json"
RECLOSE_MARKER_NAME = ".release-public-gate-reclose.json"
PUBLIC_GATE_CLOSED_BYTES = (
    b"# Managed by platform_nginx_public_gate.py.\n"
    b'add_header Cache-Control "no-store" always;\n'
    b'add_header Retry-After "60" always;\n'
    b'return 503 "platform-origin-maintenance";\n'
)
PUBLIC_GATE_OPEN_BYTES = b"# Public-origin maintenance gate open.\n"
CANDIDATE_READINESS_DIRECTIVES = (
    "satisfy all",
    "allow 127.0.0.1",
    "allow ::1",
    "deny all",
    "auth_basic off",
    "proxy_pass http://platform_api",
    "include /etc/nginx/proxy_params",
    "proxy_set_header X-Forwarded-Proto https",
    "proxy_set_header X-Request-ID $request_id",
    'proxy_set_header X-Platform-SSR-Trace ""',
    'proxy_set_header X-Platform-SSR-Request-Id ""',
    'proxy_set_header X-Platform-SSR-CF-Ray ""',
    'proxy_set_header X-Platform-SSR-Proxy-Start-Ms ""',
    'proxy_set_header X-Platform-SSR-Request-Start-Ms ""',
    'proxy_set_header X-Platform-Timeout-Diagnostic-ID ""',
    "proxy_cache off",
    "include /etc/nginx/snippets/deadlock-platform-security-headers.conf",
    'add_header Cache-Control "no-store" always',
)


def _set_gate_diagnostic_phase(phase: str) -> None:
    global GATE_DIAGNOSTIC_PHASE
    GATE_DIAGNOSTIC_PHASE = phase if phase in GATE_DIAGNOSTIC_PHASES else "unknown"


def _emit_private_gate_detail(kind: str, data: bytes) -> None:
    """Emit bounded, single-line detail for the supervisor's private capture only."""
    allowed_kinds = {"validator_error", "command_stderr"}
    if kind not in allowed_kinds:
        kind = "validator_error"
    sample = data[:MAX_PRIVATE_DIAGNOSTIC_BYTES]
    encoded = base64.b64encode(sample).decode("ascii")
    print(
        "RELEASE_GATE_PRIVATE_DETAIL schema=1 kind={} bytes={} truncated={} base64={}".format(
            kind, len(sample), str(len(data) > len(sample)).lower(), encoded
        ),
        file=sys.stderr,
    )
REQUIRED_HOST_CHECKS = (
    "api_health_live",
    "api_health_ready",
    "api_root_json",
    "web_root_bounded",
    "canonical_host_sni",
    "candidate_static_digest",
    "candidate_nginx_config_valid",
    "final_service_config",
    "profiler_unset",
    "maintenance_all_routes_closed",
    "public_candidate_unreachable",
    "read_only_probe_set",
    "candidate_preopen_deploy_smoke",
    "candidate_readiness_access_policy",
)
REQUIRED_BASELINE_HOST_CHECKS = (
    "api_health_live",
    "api_health_ready",
    "api_root_json",
    "web_root_bounded",
    "canonical_host_sni",
    "candidate_static_digest",
    "candidate_nginx_config_valid",
    "final_service_config",
    "profiler_unset",
    "maintenance_all_routes_closed",
    "public_candidate_unreachable",
    "read_only_probe_set",
)
LEGACY_REQUIRED_HOST_CHECKS = REQUIRED_BASELINE_HOST_CHECKS
PREOPEN_DEPLOY_SMOKE_CHECKS = (
    "release_current",
    "release_previous",
    "shared_env",
    "release_metadata",
    "release_standalone_server",
    "release_standalone_static",
    "release_standalone_cache_sandbox",
    "service:deadlock-api",
    "service:deadlock-worker",
    "service:deadlock-web",
    "service:nginx",
    "env:PLATFORM_DATABASE_URL",
    "env:PLATFORM_WEB_ORIGIN",
    "env:PLATFORM_REDIS_URL",
    "env:PLATFORM_CELERY_BROKER_URL",
    "env:PLATFORM_CELERY_RESULT_BACKEND",
    "database_select_1",
    "direct_api_live",
    "direct_api_ready",
    "direct_web_root",
    "direct_web_css",
    "direct_web_api_ready",
    "edge_api_ready",
    "edge_web_root",
    "edge_web_auth_login",
    "edge_web_auth_register",
    "edge_web_css",
    "edge_security_auth",
    "edge_security_asset_cache_busted",
    "edge_security_apple_icon_cache_busted",
    "edge_security_404",
    "edge_csp_nonce_rotation",
    "edge_csp_report_endpoint",
)
HOST_PROOF_V1_FIELDS = frozenset({
    "schema_version", "kind", "status", "operation_id", "gate_receipt_sha256",
    "candidate_release", "candidate_source_sha", "candidate_artifact_sha256",
    "candidate_ci_receipt_sha256", "current_before", "previous_before", "checks",
    "public_gate_stage_receipt_sha256", "candidate_vhost_sha256",
    "candidate_source_vhost_sha256", "candidate_renderer_sha256",
    "candidate_nginx_dependencies_sha256", "candidate_static_sha256",
    "public_listener_inventory_sha256", "candidate_unit_config_sha256",
    "baseline_compatibility_receipt_sha256", "baseline_ci_receipt_sha256",
})
HOST_PROOF_V2_FIELDS = HOST_PROOF_V1_FIELDS | frozenset({
    "preopen_deploy_smoke", "preopen_deploy_smoke_sha256",
})
HOST_PROOF_V3_FIELDS = HOST_PROOF_V2_FIELDS | frozenset({"candidate_unit_config_policy"})
ACCEPTANCE_JOURNEYS = (
    "candidate:artifact-identity@desktop-chromium",
    "candidate:anonymous-public-routes@desktop-chromium",
    "candidate:public-content-rendering@desktop-chromium",
    "candidate:artifact-identity@pixel-5-chromium",
    "candidate:anonymous-public-routes@pixel-5-chromium",
    "candidate:public-content-rendering@pixel-5-chromium",
    "candidate:artifact-identity@iphone-13-webkit",
    "candidate:anonymous-public-routes@iphone-13-webkit",
    "candidate:public-content-rendering@iphone-13-webkit",
    "candidate:user-workflow@desktop-chromium",
)
ACCEPTANCE_CHECKS = (
    "artifact_identity",
    "isolated_database_migration",
    "candidate_api_and_web",
    "canonical_tls_and_sni",
    "candidate_static_assets",
    "public_patch_source",
    "public_icon_reachability",
    "authenticated_user_journeys",
    "fixture_cleanup",
)


class GateError(RuntimeError):
    pass


def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _json_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex(value: object, lengths: tuple[int, ...]) -> bool:
    return (
        isinstance(value, str)
        and len(value) in lengths
        and all(character in "0123456789abcdef" for character in value)
    )


def _is_sha256_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None


def _is_proof_digest(value: object) -> bool:
    return _is_hex(value, (64,)) or _is_sha256_digest(value)


def _checked_directory(path: Path, *, owner: int | None = None) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError as exc:
        raise GateError(f"Required directory is unavailable: {path}") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise GateError(f"Expected a real directory: {path}")
    if owner is not None and info.st_uid != owner:
        raise GateError(f"Directory has an unexpected owner: {path}")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise GateError(f"Directory is writable by group or other: {path}")
    return info


def _checked_absolute_directory(path: Path) -> Path:
    if not path.is_absolute():
        raise GateError("Application directory must be an absolute canonical path")
    resolved = path.resolve(strict=True)
    if resolved != path:
        raise GateError("Application directory must not contain symlink or traversal components")
    _checked_directory(resolved, owner=0)
    return resolved


def _canonical_release(path: Path, app_dir: Path) -> Path:
    """Accept only a direct immutable release directory under app-dir/releases."""
    app = _checked_absolute_directory(app_dir)
    releases = app / "releases"
    _checked_directory(releases, owner=0)
    if not path.is_absolute() or path.is_symlink():
        raise GateError(f"Release root must not be a symlink: {path}")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GateError(f"Release root is unavailable: {path}") from exc
    if resolved.parent != releases or resolved == releases or path != resolved:
        raise GateError("Release root must be one canonical child of app-dir/releases")
    _checked_directory(resolved, owner=0)
    if stat.S_IMODE(resolved.stat().st_mode) & 0o022:
        raise GateError("Release root is writable by group or other")
    return resolved


def _candidate_path(path: Path, app_dir: Path, *, allow_absent: bool) -> tuple[Path, bool]:
    """Validate one direct release slug, permitting absence only before staging."""
    app = _checked_absolute_directory(app_dir)
    releases = app / "releases"
    _checked_directory(releases, owner=0)
    if (
        not path.is_absolute()
        or path.parent != releases
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", path.name) is None
    ):
        raise GateError("Candidate path must be one canonical release-slug child")
    if path.is_symlink():
        raise GateError("Candidate release path must not be a symlink")
    if not os.path.lexists(path):
        if not allow_absent:
            raise GateError("Candidate release has not been staged")
        return path, False
    resolved = path.resolve(strict=True)
    if resolved != path:
        raise GateError("Candidate path contains symlink or traversal components")
    _checked_directory(path, owner=0)
    if stat.S_IMODE(path.stat().st_mode) & 0o022:
        raise GateError("Candidate release root is writable by group or other")
    return path, True


def _verify_staged_candidate(path: Path, source_sha: str) -> None:
    metadata_path = path / "RELEASE.json"
    raw, info = _read_regular(metadata_path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o444 or info.st_nlink != 1:
        raise GateError("Staged release metadata owner, mode, or link count is unsafe")
    try:
        metadata = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GateError("Staged release metadata is malformed") from exc
    if (
        not isinstance(metadata, dict)
        or metadata.get("release_slug") != path.name
        or metadata.get("source_git_commit") != source_sha
        or type(metadata.get("artifact_format_version")) is not int
        or metadata.get("artifact_format_version") != 1
    ):
        raise GateError("Staged release metadata does not match the closed gate candidate")


def _read_regular(path: Path, *, expected_owner: int | None = None) -> tuple[bytes, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise GateError(f"Cannot safely open required file: {path}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GateError(f"Expected a regular file: {path}")
        if expected_owner is not None and info.st_uid != expected_owner:
            raise GateError(f"File has an unexpected owner: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            block = os.read(fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_SAFE_READ_BYTES:
                raise GateError("A required gate input exceeds its safe size limit")
            chunks.append(block)
        return b"".join(chunks), info
    finally:
        os.close(fd)


def _atomic_private_json(path: Path, value: dict[str, Any]) -> None:
    parent = path.parent
    _checked_directory(parent, owner=0)
    if path.exists() or path.is_symlink():
        _, info = _read_regular(path, expected_owner=0)
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise GateError("Existing public gate receipt must have mode 0600")
    temp = parent / f".{path.name}.{secrets.token_hex(12)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags, 0o600)
    try:
        os.fchown(fd, 0, 0)
        content = _json_bytes(value)
        offset = 0
        while offset < len(content):
            written = os.write(fd, content[offset:])
            if written <= 0:
                raise GateError("Could not persist the public gate receipt")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)
    directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _load_receipt(path: Path) -> dict[str, Any]:
    raw, info = _read_regular(path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise GateError("Public gate receipt owner or mode is unsafe")
    try:
        value = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Public gate receipt is malformed") from exc
    if not isinstance(value, dict) or value.get("schema_version") != RECEIPT_SCHEMA:
        raise GateError("Unsupported public gate receipt schema")
    if value.get("state") not in ("closing", "closed", "opened", "baseline-restored", "emergency-stopping", "failed-closed"):
        raise GateError("Public gate receipt state is invalid")
    required = {
        "schema_version",
        "state",
        "operation",
        "operation_id",
        "app_dir",
        "current_before",
        "previous_before",
        "candidate_release",
        "candidate_source_sha",
        "candidate_artifact_sha256",
        "candidate_ci_receipt_sha256",
        "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256",
        "prior_open_receipt_sha256",
        "quiesce_state_sha256",
        "vhost_path",
        "vhost_before",
        "gate_snippet_before",
        "maintenance_sha256",
        "nginx_master_pid",
        "old_workers",
        "drain_timeout_seconds",
        "created_unix_ns",
    }
    state_fields = {
        "closing": set(),
        "closed": {"closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256", "gate_snippet_current_identity", "nginx_generation_stop_proof"},
        "opened": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "gate_snippet_current_identity", "nginx_generation_stop_proof", "opened_unix_ns", "candidate_vhost_identity",
            "gate_snippet_open_identity", "candidate_host_proof_sha256", "closing_intent_sha256",
        },
        "baseline-restored": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "gate_snippet_current_identity", "nginx_generation_stop_proof",
            "baseline_restored_unix_ns", "baseline_target_release", "baseline_target_source_sha",
            "baseline_target_artifact_sha256", "baseline_target_ci_receipt_sha256",
            "baseline_host_proof_sha256", "candidate_vhost_identity", "gate_snippet_open_identity",
        },
        "emergency-stopping": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "emergency_stop_requested_unix_ns",
        },
        "failed-closed": {
            "closed_unix_ns", "maintenance_vhost_identity", "closed_receipt_sha256",
            "emergency_stop_requested_unix_ns", "emergency_stop_proof",
        },
    }
    optional_closing_fields = {"nginx_generation_identity"} if value["state"] == "closing" else set()
    extras = set(value) - required - state_fields[value["state"]] - optional_closing_fields
    if required - set(value) or extras:
        raise GateError("Public gate receipt fields are incomplete or unexpected")
    if not _is_hex(value["operation_id"], (32,)) or not _is_hex(value["maintenance_sha256"], (64,)):
        raise GateError("Public gate receipt identity is malformed")
    if "nginx_generation_identity" in value:
        generation_identity = _validate_nginx_generation_identity(value["nginx_generation_identity"])
        if generation_identity["master_pid"] != value.get("nginx_master_pid"):
            raise GateError("Closing receipt generation identity differs from its master PID")
    if not _is_hex(value.get("baseline_compatibility_receipt_sha256"), (64,)):
        raise GateError("Public gate compatibility receipt digest is malformed")
    if not _is_hex(value.get("baseline_ci_receipt_sha256"), (64,)):
        raise GateError("Public gate baseline CI receipt digest is malformed")
    if not _is_hex(value.get("candidate_ci_receipt_sha256"), (64,)):
        raise GateError("Public gate candidate CI receipt digest is malformed")
    if value.get("prior_open_receipt_sha256") is not None and not _is_hex(
        value.get("prior_open_receipt_sha256"), (64,)
    ):
        raise GateError("Public gate prior-open receipt digest is malformed")
    if value["operation"] not in {"install", "rollback"}:
        raise GateError("Public gate receipt operation is unsupported")
    if value["state"] in {"opened", "baseline-restored", "emergency-stopping", "failed-closed"} and not _is_hex(
        value.get("closed_receipt_sha256"), (64,)
    ):
        raise GateError("Public gate closed-state digest is malformed")
    if value["state"] == "opened" and not _is_hex(value.get("candidate_host_proof_sha256"), (64,)):
        raise GateError("Opened public gate host-proof digest is malformed")
    if value["state"] == "opened" and not _is_hex(value.get("closing_intent_sha256"), (64,)):
        raise GateError("Opened public gate closing-intent digest is malformed")
    if value["state"] in {"closed", "opened", "baseline-restored"}:
        proof = value.get("nginx_generation_stop_proof")
        proof_fields = {
            "unit", "unit_sha256", "old_master_pid", "stopped_control_group",
            "generation_absent", "listeners_absent", "new_master_pid", "verified_unix_ns",
        }
        if (not isinstance(proof, dict) or set(proof) != proof_fields
                or proof.get("unit") != "nginx.service"
                or not _is_hex(proof.get("unit_sha256"), (64,))
                or type(proof.get("old_master_pid")) is not int or proof.get("old_master_pid", 0) <= 1
                or proof.get("stopped_control_group") != "/system.slice/nginx.service"
                or proof.get("generation_absent") is not True
                or proof.get("listeners_absent") != [80, 443, 8443]
                or type(proof.get("new_master_pid")) is not int or proof.get("new_master_pid", 0) <= 1
                or proof.get("new_master_pid") == proof.get("old_master_pid")
                or type(proof.get("verified_unix_ns")) is not int):
            raise GateError("Closed Nginx generation boundary proof is malformed")
    if value["state"] == "baseline-restored":
        for field in ("baseline_target_artifact_sha256", "baseline_target_ci_receipt_sha256", "baseline_host_proof_sha256"):
            if not _is_hex(value.get(field), (64,)):
                raise GateError("Baseline-restored public gate receipt digest is malformed")
        if (not isinstance(value.get("baseline_target_release"), str)
                or not _is_hex(value.get("baseline_target_source_sha"), (40, 64))
                or type(value.get("baseline_restored_unix_ns")) is not int):
            raise GateError("Baseline-restored public gate receipt identity is malformed")
    if value["state"] == "failed-closed":
        proof = value.get("emergency_stop_proof")
        proof_fields = {
            "unit", "unit_path", "unit_sha256", "main_pid_before_stop",
            "active_state_after_stop", "sub_state_after_stop", "listeners_absent",
            "verified_unix_ns",
        }
        if (
            not isinstance(proof, dict)
            or set(proof) != proof_fields
            or proof.get("unit") != "nginx.service"
            or proof.get("unit_path") != str(NGINX_UNIT_PATH)
            or not _is_hex(proof.get("unit_sha256"), (64,))
            or type(proof.get("main_pid_before_stop")) is not int
            or proof.get("main_pid_before_stop", 0) <= 1
            or proof.get("active_state_after_stop") != "inactive"
            or proof.get("sub_state_after_stop") != "dead"
            or proof.get("listeners_absent") != [80, 443, 8443]
            or type(proof.get("verified_unix_ns")) is not int
            or type(value.get("emergency_stop_requested_unix_ns")) is not int
        ):
            raise GateError("Emergency Nginx stop evidence is incomplete or malformed")
    return value


def _load_stage_receipt(path: Path, app_dir: Path) -> dict[str, Any]:
    expected = app_dir / "shared" / STAGE_RECEIPT_NAME
    if path != expected:
        raise GateError("Stage receipt must use the canonical shared stage-receipt path")
    raw, info = _read_regular(path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise GateError("Stage receipt owner or mode is unsafe")
    try:
        value = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GateError("Stage receipt is malformed") from exc
    fields = {
        "schema_version",
        "kind",
        "operation_id",
        "closed_receipt_sha256",
        "candidate_release",
        "candidate_source_sha",
        "candidate_artifact_sha256",
        "candidate_ci_receipt_sha256",
        "candidate_vhost_sha256",
        "candidate_source_vhost_sha256",
        "candidate_renderer_sha256",
        "candidate_nginx_dependencies_sha256",
        "candidate_static_sha256",
        "public_listener_inventory_sha256",
        "candidate_unit_config_sha256",
    }
    base_fields = set(fields)
    stable_fields = base_fields | {"candidate_unit_config_policy"}
    if (
        not isinstance(value, dict)
        or frozenset(value) not in {frozenset(base_fields), frozenset(stable_fields)}
        or type(value.get("schema_version")) is not int
        or value.get("schema_version") != (2 if "candidate_unit_config_policy" in value else 1)
        or value.get("kind") != "platform-public-gate-stage"
        or ("candidate_unit_config_policy" in value and value.get("candidate_unit_config_policy") not in SUPPORTED_UNIT_CONFIG_POLICIES)
    ):
        raise GateError("Stage receipt schema is unsupported")
    for field in set(value) - {"schema_version", "kind", "operation_id", "candidate_release", "candidate_source_sha", "candidate_unit_config_policy"}:
        if not _is_hex(value.get(field), (64,)):
            raise GateError("Stage receipt contains a malformed digest")
    if not _is_hex(value.get("operation_id"), (32,)) or not _is_hex(value.get("candidate_source_sha"), (40, 64)):
        raise GateError("Stage receipt candidate identity is malformed")
    return value


def _stage_receipt_digest(path: Path) -> str:
    raw, _ = _read_regular(path, expected_owner=0)
    return _sha256(raw)


def _run(command: list[str], *, timeout: float) -> str:
    try:
        result = subprocess.run(
            command,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as exc:
        if GATE_DIAGNOSTIC_ENABLED and isinstance(exc.stderr, (str, bytes)):
            detail = exc.stderr if isinstance(exc.stderr, bytes) else exc.stderr.encode("utf-8", errors="replace")
            _emit_private_gate_detail("command_stderr", detail)
        raise GateError("A bounded Nginx gate command timed out") from exc
    if result.returncode:
        if GATE_DIAGNOSTIC_ENABLED:
            _emit_private_gate_detail("command_stderr", result.stderr.encode("utf-8", errors="replace"))
        raise GateError(f"Nginx gate command failed ({Path(command[0]).name})")
    return result.stdout


def _process_identity(pid: int) -> tuple[int, str] | None:
    process = PROCESS_ROOT / str(pid)
    try:
        stat_text = (process / "stat").read_text(encoding="ascii")
        # comm may contain spaces and parentheses; fields after the final ')'
        # start with state (field 3), making starttime field 22 index 19.
        fields = stat_text[stat_text.rfind(")") + 2 :].split()
        start_time = int(fields[19])
        state = fields[0]
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (PermissionError, ValueError, OSError) as exc:
        raise GateError("Cannot verify a recorded Nginx process identity") from exc
    return start_time, state


def _proc_identity(pid: int) -> tuple[int, str] | None:
    process = PROCESS_ROOT / str(pid)
    identity = _process_identity(pid)
    if identity is None:
        return None
    try:
        cmdline = (process / "cmdline").read_bytes().replace(b"\0", b" ").decode(
            "utf-8", errors="replace"
        ).strip()
    except (FileNotFoundError, ProcessLookupError):
        return None
    except (PermissionError, OSError) as exc:
        raise GateError("Cannot inspect an Nginx worker process") from exc
    if "nginx: worker process" not in cmdline:
        return None
    return identity[0], cmdline


def _workers(master_pid: int) -> dict[int, dict[str, Any]]:
    children = PROCESS_ROOT / str(master_pid) / "task" / str(master_pid) / "children"
    try:
        pids = [int(piece) for piece in children.read_text(encoding="ascii").split()]
    except (FileNotFoundError, PermissionError, ValueError, OSError) as exc:
        raise GateError("Cannot inspect Nginx worker processes") from exc
    workers: dict[int, dict[str, Any]] = {}
    for pid in pids:
        identity = _proc_identity(pid)
        if identity:
            start_time, title = identity
            workers[pid] = {"pid": pid, "start_time": start_time, "title_sha256": _sha256(title.encode())}
    if not workers:
        raise GateError("No live Nginx worker processes were found")
    return workers


def _cgroup2_root_identity() -> tuple[int, int]:
    root = CGROUP_ROOT
    try:
        root_info = root.lstat()
        controllers_info = (root / "cgroup.controllers").lstat()
    except OSError as exc:
        raise GateError("Dedicated Nginx cgroup v2 hierarchy is unavailable") from exc
    if (stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode)
            or stat.S_ISLNK(controllers_info.st_mode) or not stat.S_ISREG(controllers_info.st_mode)):
        raise GateError("Dedicated Nginx cgroup v2 hierarchy is unsupported")
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
    except OSError as exc:
        raise GateError("Cannot verify the Nginx cgroup v2 mount") from exc

    def unescape_mount_field(value: str) -> str:
        return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)

    cgroup2_mounts = []
    for line in mountinfo.splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        left = before.split()
        right = after.split()
        if len(left) > 4 and right and right[0] == "cgroup2":
            cgroup2_mounts.append(unescape_mount_field(left[4]))
    if str(root) not in cgroup2_mounts:
        raise GateError("Nginx cgroup v2 mount identity is unsupported")
    return root_info.st_dev, root_info.st_ino


def _read_cgroup_generation_members(group: Path) -> set[int]:
    pending = [group]
    members: set[int] = set()
    while pending:
        directory = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise GateError("Cannot read the dedicated Nginx cgroup tree") from exc
        process_file = directory / "cgroup.procs"
        try:
            process_info = process_file.lstat()
            raw = process_file.read_text(encoding="ascii")
        except OSError as exc:
            raise GateError("Cannot read the dedicated Nginx cgroup process list") from exc
        if stat.S_ISLNK(process_info.st_mode) or not stat.S_ISREG(process_info.st_mode):
            raise GateError("Dedicated Nginx cgroup process list is not a regular control file")
        for line in raw.splitlines():
            if not line:
                continue
            if re.fullmatch(r"[1-9][0-9]*", line) is None:
                raise GateError("Dedicated Nginx cgroup process list is malformed")
            pid = int(line)
            if pid in members:
                raise GateError("Nginx process appears in multiple cgroup levels")
            members.add(pid)
        for entry in entries:
            try:
                entry_stat = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise GateError("Cannot inspect the dedicated Nginx cgroup tree") from exc
            if stat.S_ISLNK(entry_stat.st_mode):
                raise GateError("Dedicated Nginx cgroup tree contains a symlink")
            if stat.S_ISDIR(entry_stat.st_mode):
                pending.append(Path(entry.path))
    return members


def _capture_nginx_generation_identity(
    properties: dict[str, str], unit_digest: str, master_pid: int,
) -> dict[str, Any]:
    control_group = properties.get("ControlGroup")
    if control_group != "/system.slice/nginx.service":
        raise GateError("Active Nginx unit has no exact dedicated control group")
    root_device, root_inode = _cgroup2_root_identity()
    system_slice = CGROUP_ROOT / "system.slice"
    group = system_slice / "nginx.service"
    try:
        slice_info = system_slice.lstat()
        group_info = group.lstat()
    except OSError as exc:
        raise GateError("Active Nginx cgroup identity is unavailable") from exc
    if (stat.S_ISLNK(slice_info.st_mode) or not stat.S_ISDIR(slice_info.st_mode)
            or stat.S_ISLNK(group_info.st_mode) or not stat.S_ISDIR(group_info.st_mode)):
        raise GateError("Active Nginx cgroup identity is unsafe")
    try:
        master_identity = _process_identity(master_pid)
    except GateError:
        raise
    if master_identity is None or master_identity[1] == "Z":
        raise GateError("Active Nginx master process identity is unavailable")
    workers = _workers(master_pid)
    identities: dict[int, int] = {master_pid: master_identity[0]}
    identities.update({pid: int(value["start_time"]) for pid, value in workers.items()})
    members = _read_cgroup_generation_members(group)
    if members != set(identities):
        raise GateError("Active Nginx unit cgroup does not match its master and worker processes")
    second_members = _read_cgroup_generation_members(group)
    group_after = group.lstat()
    if (second_members != members or (group_after.st_dev, group_after.st_ino) !=
            (group_info.st_dev, group_info.st_ino)):
        raise GateError("Active Nginx cgroup changed during generation inventory")
    for pid, start_time in identities.items():
        current = _process_identity(pid)
        if current is None or current[0] != start_time or current[1] == "Z":
            raise GateError("Active Nginx process generation changed during inventory")
    return {
        "control_group": control_group,
        "root_device": root_device,
        "root_inode": root_inode,
        "slice_device": slice_info.st_dev,
        "slice_inode": slice_info.st_ino,
        "group_device": group_info.st_dev,
        "group_inode": group_info.st_ino,
        "unit_sha256": unit_digest,
        "master_pid": master_pid,
        "processes": [
            {"pid": pid, "start_time": start_time}
            for pid, start_time in sorted(identities.items())
        ],
    }


def _validate_nginx_generation_identity(value: object) -> dict[str, Any]:
    fields = {
        "control_group", "root_device", "root_inode", "slice_device", "slice_inode",
        "group_device", "group_inode", "unit_sha256", "master_pid", "processes",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise GateError("Nginx generation identity is incomplete")
    if (value.get("control_group") != "/system.slice/nginx.service"
            or not _is_hex(value.get("unit_sha256"), (64,))
            or type(value.get("master_pid")) is not int or value.get("master_pid", 0) <= 1):
        raise GateError("Nginx generation identity is malformed")
    for key in ("root_device", "root_inode", "slice_device", "slice_inode", "group_device", "group_inode"):
        if type(value.get(key)) is not int or value.get(key, -1) < 0:
            raise GateError("Nginx cgroup identity is malformed")
    processes = value.get("processes")
    if not isinstance(processes, list) or not processes:
        raise GateError("Nginx generation process inventory is malformed")
    seen: set[int] = set()
    found_master = False
    for process in processes:
        if (not isinstance(process, dict) or set(process) != {"pid", "start_time"}
                or type(process.get("pid")) is not int or process.get("pid", 0) <= 1
                or type(process.get("start_time")) is not int or process.get("start_time", -1) < 0
                or process["pid"] in seen):
            raise GateError("Nginx generation process inventory is malformed")
        seen.add(process["pid"])
        found_master = found_master or process["pid"] == value["master_pid"]
    if not found_master:
        raise GateError("Nginx generation process inventory omits its master")
    return value


def _master_pid() -> int:
    raw, _ = _read_regular(NGINX_PID_FILE, expected_owner=0)
    try:
        pid = int(raw.strip())
    except ValueError as exc:
        raise GateError("Nginx master PID file is malformed") from exc
    try:
        comm = (PROCESS_ROOT / str(pid) / "comm").read_text(encoding="ascii").strip()
    except OSError as exc:
        raise GateError("Nginx master process is unavailable") from exc
    if pid < 2 or comm != "nginx":
        raise GateError("Nginx master PID identity is invalid")
    return pid


def _listen_signature(conf: bytes) -> None:
    text = conf.decode("utf-8", errors="strict")
    normalized = "\n".join(line.split("#", 1)[0].strip() for line in text.splitlines())
    required = (
        "listen 80 default_server;",
        "listen [::]:80 default_server;",
        "listen 443 ssl http2 default_server;",
        "listen [::]:443 ssl http2 default_server;",
    )
    missing = [directive for directive in required if directive not in normalized]
    if not any(
        line.startswith("server_name ") and "old-sparky.com" in line
        for line in normalized.splitlines()
    ):
        missing.append("server_name old-sparky.com")
    if missing:
        raise GateError("Maintenance configuration is missing a required listener or directive")
    if not any(line.startswith("return 503") for line in normalized.splitlines()):
        raise GateError("Maintenance configuration must return 503")
    if "proxy_pass" in normalized or "root " in normalized or "alias " in normalized:
        raise GateError("Maintenance configuration must not serve an upstream or filesystem root")


def _public_server_blocks(config_text: str) -> list[str]:
    blocks: list[str] = []
    active: list[str] | None = None
    active_start_depth = 0
    depth = 0
    quote: str | None = None
    escaped = False
    for raw_line in config_text.splitlines():
        line = raw_line.split("#", 1)[0]
        if active is None and line.strip() == "server {":
            active = [line]
            active_start_depth = depth
        elif active is not None:
            active.append(line)
        index = 0
        while index < len(line):
            char = line[index]
            if escaped:
                escaped = False
            elif char == "\\" and quote:
                escaped = True
            elif char in ('"', "'"):
                quote = None if quote == char else (char if quote is None else quote)
            elif quote is None and char == "{":
                depth += 1
            elif quote is None and char == "}":
                depth -= 1
                if depth < 0:
                    raise GateError("Nginx config dump has unbalanced braces")
                if active is not None and depth == active_start_depth:
                    blocks.append("\n".join(active))
                    active = None
            index += 1
    if depth or active is not None:
        raise GateError("Nginx config dump has unbalanced server blocks")
    return blocks


def _listen_endpoint(line: str) -> str:
    pieces = line.strip().rstrip(";").split()
    if len(pieces) < 2 or pieces[0] != "listen":
        raise GateError("Nginx listener directive is malformed")
    endpoint = pieces[1]
    if endpoint.startswith("[::]:"):
        return endpoint
    if endpoint.startswith("127.0.0.1:"):
        return endpoint
    if endpoint.isdigit():
        return endpoint
    raise GateError("Nginx contains an unapproved listener address")


def _server_inventory(
    config_text: str, *, maintenance: bool, candidate: bool
) -> list[dict[str, Any]]:
    blocks = _public_server_blocks(config_text)
    inventory: list[dict[str, Any]] = []
    allowed = {"80", "[::]:80", "443", "[::]:443"}
    if candidate:
        allowed.add("127.0.0.1:8443")
    counts: dict[str, int] = {}
    private_blocks = 0
    for block in blocks:
        lines = block.splitlines()
        directives = [line.strip() for line in lines]
        listen_lines = [line for line in directives if line.startswith("listen ")]
        if not listen_lines:
            raise GateError("Every server block must declare an explicit listener")
        endpoints = [_listen_endpoint(line) for line in listen_lines]
        if any(endpoint not in allowed for endpoint in endpoints):
            raise GateError("Nginx server inventory contains an unexpected listener or port")
        for endpoint in endpoints:
            counts[endpoint] = counts.get(endpoint, 0) + 1
        is_private = "127.0.0.1:8443" in endpoints
        is_public = any(endpoint in {"80", "[::]:80", "443", "[::]:443"} for endpoint in endpoints)
        if is_private:
            private_blocks += 1
            if endpoints != ["127.0.0.1:8443"]:
                raise GateError("Private candidate listener must bind only to IPv4 loopback")
            if not any(
                line.startswith("server_name ")
                and set(line.rstrip(";").split()[1:]) == {"old-sparky.com"}
                for line in directives
            ):
                raise GateError("Private candidate listener lacks canonical host routing")
        include_scopes = _directive_scopes(block, f"include {PUBLIC_GATE_SNIPPET};")
        gate_includes = len(include_scopes)
        if is_public:
            statements = _server_level_statements(block)
            if candidate and (
                include_scopes != [1]
                or not statements
                or statements[0] != f"include {PUBLIC_GATE_SNIPPET}"
            ):
                raise GateError("Every candidate public server block must include the gate once at server scope")
            if not candidate and gate_includes > 1:
                raise GateError("Public server block repeats the maintenance gate include")
            if maintenance and not candidate:
                server_level_returns = [
                    line for line in lines
                    if re.match(r"^\s{4}return 503(?:\s|;)", line)
                ]
                if not server_level_returns:
                    raise GateError("An effective public Nginx server block is not closed")
                if any(line.startswith(("proxy_pass ", "root ", "alias ")) for line in directives):
                    raise GateError("An effective public Nginx server block can serve candidate content")
        inventory.append(
            {
                "listen": sorted(endpoints),
                "server_name": sorted(
                    token.rstrip(";")
                    for line in directives if line.startswith("server_name ")
                    for token in line.split()[1:]
                ),
                "public": is_public,
                "private_candidate": is_private,
                "gate_include_count": gate_includes,
            }
        )
    expected_counts = {"80": 1, "[::]:80": 1, "443": 1, "[::]:443": 1}
    if candidate:
        expected_counts.update({"80": 2, "[::]:80": 2, "127.0.0.1:8443": 1})
        if private_blocks != 1:
            raise GateError("Candidate inventory must contain exactly one loopback private listener")
    if counts != expected_counts:
        raise GateError("Nginx listener inventory differs from the reviewed platform topology")
    return sorted(inventory, key=lambda row: (row["listen"], row["server_name"]))


def _directive_scopes(block: str, expected: str) -> list[int]:
    """Return brace depths for exact directives, respecting quotes/comments."""
    depth = 0
    quote: str | None = None
    escaped = False
    comment = False
    token: list[str] = []
    scopes: list[int] = []
    expected_statement = expected.rstrip(";")
    for char in block:
        if comment:
            if char == "\n":
                comment = False
                if token and "".join(token).strip() == expected_statement:
                    scopes.append(depth)
                token.clear()
            continue
        if escaped:
            token.append(char)
            escaped = False
            continue
        if quote is not None:
            token.append(char)
            if char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            token.append(char)
        elif char == "#":
            comment = True
        elif char == "{":
            depth += 1
            token.clear()
        elif char == "}":
            depth -= 1
            if depth < 0:
                raise GateError("Candidate server block has unbalanced braces")
            token.clear()
        elif char == ";":
            if "".join(token).strip() == expected_statement:
                scopes.append(depth)
            token.clear()
        else:
            token.append(char)
    if quote is not None or depth != 0:
        raise GateError("Candidate server block has malformed quoting or braces")
    return scopes


def _server_level_statements(block: str) -> list[str]:
    depth = 0
    quote: str | None = None
    escaped = False
    comment = False
    token: list[str] = []
    statements: list[str] = []
    for char in block:
        if comment:
            if char == "\n":
                comment = False
            continue
        if escaped:
            token.append(char)
            escaped = False
        elif quote is not None:
            token.append(char)
            if char == "\\":
                escaped = True
            elif char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
            token.append(char)
        elif char == "#":
            comment = True
        elif char == "{":
            depth += 1
            token.clear()
        elif char == "}":
            depth -= 1
            token.clear()
        elif char == ";":
            if depth == 1:
                statements.append("".join(token).strip())
            token.clear()
        else:
            token.append(char)
    return statements


def _validate_public_config_dump(config_text: str, *, maintenance: bool, candidate: bool = False) -> list[dict[str, Any]]:
    if candidate and re.search(r"(?im)^\s*(?:error_page|recursive_error_pages)\b", config_text):
        raise GateError("Candidate Nginx config has a 503 internal redirect that can bypass the gate")
    inventory = _server_inventory(config_text, maintenance=maintenance, candidate=candidate)
    if maintenance and not candidate:
        if any(not row["public"] for row in inventory):
            raise GateError("Closed maintenance config contains an unreviewed nonpublic listener")
    return inventory


def _candidate_readiness_access_policy_digest(rendered_vhost: bytes) -> str:
    """Require the exact rendered readiness route with loopback-only access."""
    try:
        text = rendered_vhost.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GateError("Rendered candidate Nginx config is not UTF-8") from exc

    location_pattern = re.compile(
        r"(?m)^[ \t]*location[ \t]+=[ \t]+/api/v1/health/ready[ \t]*\{"
    )
    matching_blocks: list[tuple[str, str]] = []
    for server_block in _public_server_blocks(text):
        matches = list(location_pattern.finditer(server_block))
        for match in matches:
            depth = 1
            quote: str | None = None
            escaped = False
            comment = False
            end = match.end()
            while end < len(server_block):
                char = server_block[end]
                if comment:
                    if char == "\n":
                        comment = False
                elif escaped:
                    escaped = False
                elif quote is not None:
                    if char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                elif char in ("'", '"'):
                    quote = char
                elif char == "#":
                    comment = True
                elif char == "{":
                    depth += 1
                    if depth > 1:
                        raise GateError("Candidate readiness location contains a nested block")
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        matching_blocks.append((server_block, server_block[match.end():end]))
                        break
                end += 1
            if depth != 0:
                raise GateError("Candidate readiness location is unbalanced")
    if len(matching_blocks) != 1:
        raise GateError("Candidate Nginx config must contain one readiness access policy")

    server_block, location_body = matching_blocks[0]
    if "127.0.0.1:8443" in server_block:
        raise GateError("Candidate readiness policy is attached to the private listener")
    server_statements = _server_level_statements(server_block)
    if any(
        directive.startswith(("auth_request ", "auth_request_set "))
        for directive in server_statements
    ):
        raise GateError("Candidate readiness route inherits an alternate authorization path")
    statements = _server_level_statements("server {\n" + location_body + "\n}")
    if tuple(statements) != CANDIDATE_READINESS_DIRECTIVES:
        raise GateError("Candidate readiness route differs from the exact reviewed directive set")

    return _sha256(_json_bytes({
        "rendered_vhost_sha256": _sha256(rendered_vhost),
        "route": "/api/v1/health/ready",
        "satisfy": "all",
        "allow": ["127.0.0.1", "::1"],
        "deny": "all",
    }))


def _check_config_dump(*, maintenance: bool, candidate: bool = False) -> tuple[str, list[dict[str, Any]]]:
    try:
        result = subprocess.run(
            [NGINX_BIN, "-T"],
            check=False,
            text=True,
            capture_output=True,
            timeout=30,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired as exc:
        if GATE_DIAGNOSTIC_ENABLED and isinstance(exc.stderr, (str, bytes)):
            detail = exc.stderr if isinstance(exc.stderr, bytes) else exc.stderr.encode("utf-8", errors="replace")
            _emit_private_gate_detail("command_stderr", detail)
        raise GateError("Nginx config dump timed out safely") from exc
    if result.returncode:
        if GATE_DIAGNOSTIC_ENABLED:
            _emit_private_gate_detail("command_stderr", result.stderr.encode("utf-8", errors="replace"))
        raise GateError("Nginx config dump failed")
    dumped = result.stdout + "\n" + result.stderr
    inventory = _validate_public_config_dump(dumped, maintenance=maintenance, candidate=candidate)
    normalized = dumped.replace(
        PUBLIC_GATE_OPEN_BYTES.decode("ascii"),
        PUBLIC_GATE_CLOSED_BYTES.decode("ascii"),
    )
    return _sha256(normalized.encode()), inventory


def _candidate_nginx_sources(candidate: Path) -> list[tuple[str, Path]]:
    return [
        ("deploy/nginx/deadlock-platform.conf", candidate / "deploy/nginx/deadlock-platform.conf"),
        ("deploy/nginx/nginx.conf", candidate / "deploy/nginx/nginx.conf"),
        (
            "deploy/nginx/snippets/deadlock-platform-security-headers.conf",
            candidate / "deploy/nginx/snippets/deadlock-platform-security-headers.conf",
        ),
    ]


def _trusted_candidate_renderer() -> tuple[Any, bytes]:
    installer_path = Path(__file__).resolve().with_name("platform_install_nginx.py")
    try:
        data, info = _read_regular(installer_path, expected_owner=0)
    except GateError:
        raise
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise GateError("Trusted Nginx renderer permissions are unsafe")
    spec = importlib.util.spec_from_file_location("platform_trusted_nginx_installer", installer_path)
    if spec is None or spec.loader is None:
        raise GateError("Trusted Nginx renderer cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    render = getattr(module, "render_candidate_vhost", None)
    if not callable(render):
        raise GateError("Trusted Nginx renderer API is missing")
    return render, data


def _candidate_config_inputs(candidate: Path, *, effective_dump_sha256: str = "") -> tuple[str, str, bytes, str, str]:
    source_rows: list[tuple[str, str]] = []
    source_vhost = b""
    for relative, path in _candidate_nginx_sources(candidate):
        data, info = _read_regular(path, expected_owner=0)
        if stat.S_IMODE(info.st_mode) & 0o022 or info.st_nlink != 1:
            raise GateError("Candidate Nginx dependency metadata is unsafe")
        if relative.endswith("deadlock-platform.conf"):
            source_vhost = data
        source_rows.append((relative, _sha256(data)))
    renderer, renderer_bytes = _trusted_candidate_renderer()
    try:
        rendered_vhost = renderer(source_vhost, candidate)
    except Exception as exc:
        raise GateError("Trusted Nginx renderer rejected the candidate vhost") from exc
    dependency = {
        "sources": source_rows,
        "renderer_sha256": _sha256(renderer_bytes),
        "effective_dump_sha256": effective_dump_sha256,
        "gate_snippet_sha256": _sha256(PUBLIC_GATE_CLOSED_BYTES),
    }
    return (
        _sha256(rendered_vhost), _sha256(_json_bytes(dependency)), rendered_vhost,
        _sha256(source_vhost), _sha256(renderer_bytes),
    )


def _validate_candidate_main_source(candidate: Path) -> None:
    path = candidate / "deploy" / "nginx" / "nginx.conf"
    raw, _ = _read_regular(path, expected_owner=0)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GateError("Candidate Nginx main config is not UTF-8") from exc
    includes = [line.strip()[8:-1].strip() for line in text.splitlines() if line.strip().startswith("include ") and line.strip().endswith(";")]
    allowed = {
        "/etc/nginx/modules-enabled/*.conf",
        "/etc/nginx/mime.types",
        "/etc/nginx/conf.d/*.conf",
        "/etc/nginx/sites-enabled/*",
    }
    if set(includes) != allowed or len(includes) != len(allowed):
        raise GateError("Candidate Nginx main config has an unexpected include or listener source")


def _verify_candidate_configs_installed(candidate: Path, rendered_vhost: bytes) -> None:
    active_vhost, _ = _read_regular(VHOST_AVAILABLE, expected_owner=0)
    active_main, _ = _read_regular(NGINX_MAIN_CONFIG, expected_owner=0)
    active_headers, _ = _read_regular(NGINX_SECURITY_SNIPPET, expected_owner=0)
    source = {relative: path for relative, path in _candidate_nginx_sources(candidate)}
    expected_main, _ = _read_regular(source["deploy/nginx/nginx.conf"], expected_owner=0)
    expected_headers, _ = _read_regular(
        source["deploy/nginx/snippets/deadlock-platform-security-headers.conf"],
        expected_owner=0,
    )
    if (
        _sha256(active_vhost) != _sha256(rendered_vhost)
        or _sha256(active_main) != _sha256(expected_main)
        or _sha256(active_headers) != _sha256(expected_headers)
    ):
        raise GateError("Installed Nginx configuration does not match the exact candidate dependencies")


def _static_tree_digest(candidate: Path) -> str:
    root = candidate / "apps" / "platform_web" / ".next" / "static"
    try:
        root_info = root.lstat()
    except OSError as exc:
        raise GateError("Candidate static asset tree is unavailable") from exc
    if (
        not stat.S_ISDIR(root_info.st_mode)
        or stat.S_ISLNK(root_info.st_mode)
        or root_info.st_uid != 0
        or stat.S_IMODE(root_info.st_mode) & 0o022
    ):
        raise GateError("Candidate static asset root metadata is unsafe")
    rows: list[tuple[str, int, str]] = []
    total_bytes = 0
    for directory, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        directory_path = Path(directory)
        for dirname in list(dirnames):
            child = directory_path / dirname
            child_info = child.lstat()
            if (
                not stat.S_ISDIR(child_info.st_mode)
                or stat.S_ISLNK(child_info.st_mode)
                or child_info.st_uid != 0
                or stat.S_IMODE(child_info.st_mode) & 0o022
            ):
                raise GateError("Candidate static tree contains an unsafe directory")
        for filename in filenames:
            path = directory_path / filename
            data, info = _read_regular(path, expected_owner=0)
            if stat.S_IMODE(info.st_mode) & 0o022 or info.st_nlink != 1:
                raise GateError("Candidate static asset has unsafe owner, mode, or links")
            total_bytes += len(data)
            if len(rows) >= 50_000 or total_bytes > 512 * 1024 * 1024:
                raise GateError("Candidate static tree exceeds its bounded inventory")
            rows.append((path.relative_to(root).as_posix(), len(data), _sha256(data)))
    rows.sort()
    if not rows:
        raise GateError("Candidate static tree is empty")
    return _sha256(_json_bytes({"files": rows}))


def render_maintenance_config() -> bytes:
    """Render static denial for every HTTP/HTTPS host and path on both families."""
    content = f'''# Generated by platform_nginx_public_gate.py; do not edit.
server {{
    listen 80 default_server;
    listen [::]:80 default_server;
    server_name _;
    add_header Cache-Control "no-store" always;
    add_header Retry-After "60" always;
    default_type text/plain;
    return 503 "platform-origin-maintenance";
}}
server {{
    listen 443 ssl http2 default_server;
    listen [::]:443 ssl http2 default_server;
    server_name _ old-sparky.com;
    ssl_certificate {TLS_CERTIFICATE};
    ssl_certificate_key {TLS_PRIVATE_KEY};
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_session_tickets off;
    add_header Cache-Control "no-store" always;
    add_header Retry-After "60" always;
    default_type text/plain;
    return 503 "platform-origin-maintenance";
}}
'''.encode("ascii")
    _listen_signature(content)
    return content


def _origin_certificate_der() -> bytes:
    _checked_directory(TLS_CERTIFICATE.parent, owner=0)
    cert, _ = _read_regular(TLS_CERTIFICATE, expected_owner=0)
    try:
        pem = cert.decode("ascii")
        der = ssl.PEM_cert_to_DER_cert(pem)
    except (UnicodeDecodeError, ValueError) as exc:
        raise GateError("Configured origin certificate is malformed") from exc
    if isinstance(der, str):
        import base64

        der = base64.b64decode(der)
    host_check = subprocess.run(
        ["/usr/bin/openssl", "x509", "-inform", "DER", "-in", "/dev/stdin", "-noout", "-checkhost", "old-sparky.com"],
        input=der,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if host_check.returncode:
        raise GateError("Configured origin certificate is invalid for the canonical host")
    expiry = subprocess.run(
        ["/usr/bin/openssl", "x509", "-inform", "DER", "-in", "/dev/stdin", "-noout", "-checkend", "0"],
        input=der,
        capture_output=True,
        check=False,
        timeout=10,
    )
    if expiry.returncode:
        raise GateError("Configured origin certificate is expired")
    return der


def _https_exchange(
    address: str,
    route: str,
    expected_certificate: bytes,
    *,
    port: int = 443,
    method: str = "GET",
    request_headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, bytes, list[tuple[str, str]]]:
    if (
        method not in {"GET", "POST"}
        or not route.startswith("/")
        or "\r" in route
        or "\n" in route
        or not route.isascii()
        or any(ord(char) <= 32 or ord(char) >= 127 for char in route)
        or len(route) > 8192
        or not isinstance(body, bytes)
        or len(body) > 64 * 1024
    ):
        raise GateError("Private candidate request is outside its bounded contract")
    headers = {"Host": "old-sparky.com", "Connection": "close"}
    for name, value in (request_headers or {}).items():
        if (
            name.lower() not in {"content-type"}
            or not name.isascii()
            or not value.isascii()
            or "\r" in name
            or "\n" in name
            or "\r" in value
            or "\n" in value
        ):
            raise GateError("Private candidate request header is not allowlisted")
        headers[name] = value
    if method == "POST":
        headers["Content-Length"] = str(len(body))
    elif body:
        raise GateError("Private candidate GET request cannot carry a body")

    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(5)
    try:
        sock.connect((address, port, 0, 0) if family == socket.AF_INET6 else (address, port))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        with context.wrap_socket(sock, server_hostname="old-sparky.com") as tls:
            if tls.getpeercert(binary_form=True) != expected_certificate:
                raise GateError("Local Nginx served a certificate outside the configured exact pin")
            request_head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
            tls.sendall(f"{method} {route} HTTP/1.1\r\n{request_head}\r\n".encode("ascii") + body)
            response = http.client.HTTPResponse(tls)
            response.begin()
            body = response.read(1024 * 1024 + 1)
            if len(body) > 1024 * 1024:
                raise GateError("Local origin probe response exceeded its bounded size")
            return response.status, body, response.getheaders()
    except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
        raise GateError("Canonical-SNI local origin TLS probe failed") from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _https_response(
    address: str,
    route: str,
    expected_certificate: bytes,
    *,
    port: int = 443,
) -> tuple[int, bytes, dict[str, str]]:
    status, body, headers = _https_exchange(
        address,
        route,
        expected_certificate,
        port=port,
    )
    return status, body, {key.lower(): value for key, value in headers}


def _http_response(address: str, route: str, *, port: int = 80) -> tuple[int, bytes, dict[str, str]]:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(5)
    try:
        sock.connect((address, port, 0, 0) if family == socket.AF_INET6 else (address, port))
        sock.sendall(
            f"GET {route} HTTP/1.1\r\nHost: old-sparky.com\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        body = response.read(1025)
        if len(body) > 1024:
            raise GateError("Local HTTP probe response exceeded its bounded size")
        return response.status, body, {key.lower(): value for key, value in response.getheaders()}
    except (OSError, http.client.HTTPException) as exc:
        raise GateError("Local IPv4/IPv6 origin HTTP probe failed") from exc
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _local_probes() -> None:
    # These loopback probes prove the closed maintenance route only. Candidate
    # acceptance is completed against the private origin before the gate opens.
    routes = ("/", "/api/v1/health/ready", "/_next/static/", "/robots.txt")
    certificate = _origin_certificate_der()
    for address in ("127.0.0.1", "::1"):
        for route in routes:
            status, body, headers = _http_response(address, route)
            if status != 503 or body != b"platform-origin-maintenance":
                raise GateError("An HTTP origin listener is not serving the maintenance response")
            if headers.get("cache-control") != "no-store":
                raise GateError("HTTP maintenance response is not marked no-store")
            status, body, headers = _https_response(address, route, certificate)
            if status != 503 or body != b"platform-origin-maintenance":
                raise GateError("A TLS origin listener is not serving the maintenance response")
            if headers.get("cache-control") != "no-store":
                raise GateError("TLS maintenance response is not marked no-store")


def _check_enabled_link() -> None:
    _checked_directory(VHOST_AVAILABLE.parent, owner=0)
    _checked_directory(VHOST_ENABLED.parent, owner=0)
    try:
        info = VHOST_ENABLED.lstat()
    except OSError as exc:
        raise GateError("Nginx platform vhost is not enabled") from exc
    if not stat.S_ISLNK(info.st_mode) or os.readlink(VHOST_ENABLED) != str(VHOST_AVAILABLE):
        raise GateError("Enabled platform vhost link has an unexpected target")
    if info.st_uid != 0:
        raise GateError("Enabled platform vhost link must be root-owned")


def _write_vhost_if_unchanged(expected_stat: os.stat_result, expected_digest: str, content: bytes) -> None:
    _checked_directory(VHOST_AVAILABLE.parent, owner=0)
    current, current_stat = _read_regular(VHOST_AVAILABLE, expected_owner=0)
    if (current_stat.st_dev, current_stat.st_ino) != (expected_stat.st_dev, expected_stat.st_ino):
        raise GateError("Nginx vhost identity changed after gate intent was persisted")
    if _sha256(current) != expected_digest:
        raise GateError("Nginx vhost bytes changed after gate intent was persisted")
    temp = VHOST_AVAILABLE.parent / f".{VHOST_AVAILABLE.name}.{secrets.token_hex(12)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        os.fchown(fd, 0, 0)
        os.write(fd, content)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, VHOST_AVAILABLE)
    directory_fd = os.open(VHOST_AVAILABLE.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _atomic_write_root_file(path: Path, content: bytes, *, mode: int = 0o644) -> dict[str, Any]:
    _checked_directory(path.parent, owner=0)
    if path.exists() or path.is_symlink():
        current, current_info = _read_regular(path, expected_owner=0)
        if stat.S_IMODE(current_info.st_mode) & 0o022:
            raise GateError(f"Managed Nginx file is writable by group or other: {path}")
        if current == content and stat.S_IMODE(current_info.st_mode) == mode:
            return _file_identity(path)
    temp = path.parent / f".{path.name}.{secrets.token_hex(12)}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, mode)
        offset = 0
        while offset < len(content):
            written = os.write(fd, content[offset:])
            if written <= 0:
                raise GateError("Could not persist managed Nginx configuration")
            offset += written
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return _file_identity(path)


def _old_workers_drained(old: dict[int, dict[str, Any]]) -> bool:
    for pid, recorded in old.items():
        current = _process_identity(pid)
        if current and current[0] == recorded["start_time"] and current[1] != "Z":
            return False
    return True


def _wait_for_drain(old: dict[int, dict[str, Any]], timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _old_workers_drained(old):
            return
        time.sleep(0.2)
    raise GateError("Prior Nginx workers did not drain before the bounded deadline")


def _wait_for_active_closed_nginx(unit_digest: str, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            properties, observed_digest, master = _nginx_unit_identity(active=True)
            if observed_digest != unit_digest:
                raise GateError("Dedicated Nginx unit changed during maintenance closure")
            if master > 1 and properties.get("ActiveState") == "active":
                _master_pid()
                return
        except GateError:
            raise
        except OSError:
            pass
        time.sleep(0.2)
    raise GateError("Nginx did not start the validated maintenance configuration before the bounded deadline")


def _pointer_target(app_dir: Path, name: str) -> Path | None:
    path = app_dir / name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise GateError(f"Cannot inspect {name} release pointer") from exc
    if not stat.S_ISLNK(info.st_mode):
        raise GateError(f"{name} release pointer must be a symlink")
    target_text = os.readlink(path)
    target = Path(target_text)
    if not target.is_absolute():
        target = app_dir / target
    resolved = _canonical_release(target, app_dir)
    return resolved


def _parse_pointer_argument(value: str, app_dir: Path) -> Path | None:
    if value == "none":
        return None
    path = Path(value)
    if not path.is_absolute():
        raise GateError("Release pointer arguments must be absolute paths or the none sentinel")
    return _canonical_release(path, app_dir)


def _transaction_state(path: Path, app_dir: Path) -> tuple[dict[str, Any], bytes]:
    expected = app_dir / "shared" / ".release-operation.json"
    if path != expected:
        raise GateError("Transaction state must use the canonical shared release-operation path")
    _checked_directory(expected.parent, owner=0)
    raw, info = _read_regular(path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise GateError("Release transaction owner or mode is unsafe")
    try:
        state = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Release transaction state is malformed") from exc
    if not isinstance(state, dict):
        raise GateError("Release transaction state is malformed")
    return state, raw


def _verify_bindings(
    receipt: dict[str, Any],
    app_dir: Path,
    expected_current: str,
    expected_previous: str,
    candidate_release: Path,
    *,
    check_pointers: bool = True,
) -> None:
    app = _checked_absolute_directory(app_dir)
    if receipt.get("app_dir") != str(app):
        raise GateError("Public gate receipt belongs to a different application root")
    expected = _parse_pointer_argument(expected_current, app)
    previous = _parse_pointer_argument(expected_previous, app)
    candidate, _ = _candidate_path(candidate_release, app, allow_absent=True)
    if receipt.get("current_before") != (str(expected) if expected else None):
        raise GateError("Public gate receipt current-release binding differs")
    if receipt.get("previous_before") != (str(previous) if previous else None):
        raise GateError("Public gate receipt previous-release binding differs")
    if receipt.get("candidate_release") != str(candidate):
        raise GateError("Public gate receipt candidate-release binding differs")
    if receipt.get("vhost_path") != str(VHOST_AVAILABLE):
        raise GateError("Public gate receipt Nginx vhost path differs")
    if check_pointers and (
        _pointer_target(app, "current") != expected or _pointer_target(app, "previous") != previous
    ):
        raise GateError("Release pointers changed from their public-gate bindings")


def _verify_post_switch_pointers(app_dir: Path, receipt: dict[str, Any]) -> None:
    app = _checked_absolute_directory(app_dir)
    candidate = Path(receipt["candidate_release"])
    old_current = Path(receipt["current_before"]) if receipt["current_before"] else None
    old_previous = Path(receipt["previous_before"]) if receipt["previous_before"] else None
    expected_current = candidate
    expected_previous = old_current if old_current is not None else old_previous
    if (
        _pointer_target(app, "current") != expected_current
        or _pointer_target(app, "previous") != expected_previous
    ):
        raise GateError("Active release pointers do not match the transaction-bound candidate activation")


def _validate_transaction_gate_binding(
    state: dict[str, Any], receipt: dict[str, Any], receipt_digest: str, *, phase: str
) -> None:
    if state.get("phase") != phase or state.get("operation") != receipt.get("operation"):
        raise GateError("Release transaction is not at the required public-gate phase")
    if state.get("public_gate_operation_id") != receipt.get("operation_id"):
        raise GateError("Release transaction gate operation binding differs")
    if state.get("public_gate_receipt_sha256") != receipt_digest:
        raise GateError("Release transaction gate receipt digest differs")
    if state.get("public_gate_quiesce_sha256") != receipt.get("quiesce_state_sha256"):
        raise GateError("Release transaction quiesce-state digest differs")
    if state.get("baseline_compatibility_receipt_sha256") != receipt.get("baseline_compatibility_receipt_sha256"):
        raise GateError("Release transaction baseline compatibility digest differs")
    target_path, target_source, target_artifact, target_ci_receipt = _transaction_candidate_identity(state)
    if str(target_path) != receipt.get("candidate_release"):
        raise GateError("Release transaction candidate path binding differs")
    if target_source != receipt.get("candidate_source_sha"):
        raise GateError("Release transaction candidate source SHA binding differs")
    if target_artifact != receipt.get("candidate_artifact_sha256"):
        raise GateError("Release transaction candidate artifact digest binding differs")
    if target_ci_receipt != receipt.get("candidate_ci_receipt_sha256"):
        raise GateError("Release transaction candidate CI receipt binding differs")
    if state.get("baseline_ci_receipt_sha256") != receipt.get("baseline_ci_receipt_sha256"):
        raise GateError("Release transaction baseline CI receipt digest differs")
    if state.get("current_before") != receipt.get("current_before"):
        raise GateError("Release transaction current pointer snapshot differs")
    if state.get("previous_before") != receipt.get("previous_before"):
        raise GateError("Release transaction previous pointer snapshot differs")


def _validate_stage_binding(
    state: dict[str, Any],
    receipt: dict[str, Any],
    stage: dict[str, Any],
    stage_digest: str,
    closed_digest: str,
    *,
    require_digest: bool,
) -> None:
    if state.get("operation") not in {"install", "rollback"}:
        raise GateError("Public gate stage transaction operation is unsupported")
    if state.get("operation") != receipt.get("operation"):
        raise GateError("Public gate stage transaction operation differs from the closed receipt")
    if state.get("operation") == "install" and state.get("phase") not in {"nginx-pending", "host-smoke-passed", "nginx-applied"}:
        raise GateError("Candidate public config may only stage at the install nginx-pending phase")
    if state.get("operation") == "rollback" and state.get("phase") not in {
        "services-restarted", "host-smoke-passed", "nginx-applied",
    }:
        raise GateError("Rollback public config may only stage after target services restart")
    if state.get("public_gate_operation_id") != receipt.get("operation_id"):
        raise GateError("Transaction gate operation identity differs")
    target_path, target_source, target_artifact, target_ci_receipt = _transaction_candidate_identity(state)
    if str(target_path) != receipt.get("candidate_release"):
        raise GateError("Transaction candidate path differs from the closed gate receipt")
    if target_source != receipt.get("candidate_source_sha"):
        raise GateError("Transaction candidate source differs from the closed gate receipt")
    if target_artifact != receipt.get("candidate_artifact_sha256"):
        raise GateError("Transaction candidate artifact differs from the closed gate receipt")
    if target_ci_receipt != receipt.get("candidate_ci_receipt_sha256"):
        raise GateError("Transaction candidate CI receipt differs from the closed gate receipt")
    for field in ("operation_id", "candidate_release", "candidate_source_sha", "candidate_artifact_sha256"):
        if field in stage and stage.get(field) != receipt.get(field):
            raise GateError(f"Stage receipt {field} differs from the closed gate receipt")
    if stage.get("candidate_ci_receipt_sha256") != receipt.get("candidate_ci_receipt_sha256"):
        raise GateError("Stage receipt candidate CI receipt digest differs")
    if stage.get("closed_receipt_sha256") != closed_digest:
        raise GateError("Stage receipt does not bind the exact closed gate receipt")
    if state.get("public_gate_receipt_sha256") != closed_digest:
        raise GateError("Transaction does not bind the exact closed gate receipt")
    if state.get("public_gate_quiesce_sha256") != receipt.get("quiesce_state_sha256"):
        raise GateError("Transaction quiesce digest differs from the closed gate receipt")
    if state.get("baseline_compatibility_receipt_sha256") != receipt.get("baseline_compatibility_receipt_sha256"):
        raise GateError("Transaction baseline compatibility digest differs from the closed gate receipt")
    if state.get("baseline_ci_receipt_sha256") != receipt.get("baseline_ci_receipt_sha256"):
        raise GateError("Transaction baseline CI receipt differs from the closed gate receipt")
    bound_stage = state.get("public_gate_stage_receipt_sha256")
    if require_digest and bound_stage != stage_digest:
        raise GateError("Transaction does not bind the exact public-gate stage receipt")
    if bound_stage is not None and bound_stage != stage_digest:
        raise GateError("Transaction public-gate stage receipt digest differs")


def _transaction_candidate_identity(transaction: dict[str, Any]) -> tuple[str, str, str, str]:
    if transaction.get("operation") == "rollback":
        values = (
            transaction.get("public_gate_target_release"),
            transaction.get("public_gate_target_source_sha"),
            transaction.get("public_gate_target_artifact_sha256"),
            transaction.get("public_gate_target_ci_receipt_sha256"),
        )
    else:
        values = (
            transaction.get("candidate_release"),
            transaction.get("candidate_source_sha"),
            transaction.get("candidate_artifact_sha256"),
            transaction.get("candidate_ci_receipt_sha256"),
        )
    if not all(isinstance(value, str) and value for value in values):
        raise GateError("Transaction candidate identity fields are incomplete")
    return values  # type: ignore[return-value]


def _archive_prior_open_gate(app: Path, raw: bytes) -> str:
    digest = _sha256(raw)
    directory = app / "shared" / "public-gate-receipts"
    if not directory.exists():
        os.mkdir(directory, 0o700)
        _fsync_directory(directory.parent)
    _checked_directory(directory, owner=0)
    target = directory / f"{digest}.json"
    if target.exists() or target.is_symlink():
        existing, info = _read_regular(target, expected_owner=0)
        if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or existing != raw:
            raise GateError("Prior public gate evidence content address conflicts")
        return digest
    temp = directory / f".{digest}.{secrets.token_hex(8)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(temp, flags, 0o600)
    try:
        os.fchown(descriptor, 0, 0)
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise GateError("Prior public gate evidence could not be archived")
            view = view[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.link(temp, target, follow_symlinks=False)
    temp.unlink()
    _fsync_directory(directory)
    return digest


def _verify_prior_open_install(
    app: Path, state: dict[str, Any], receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path, transaction_state_sha256: str,
) -> str:
    if (
        receipt.get("state") != "opened" or receipt.get("operation") != "install"
        or receipt.get("app_dir") != str(app)
        or receipt.get("candidate_release") != str(current)
        or _pointer_target(app, "current") != current
        or _pointer_target(app, "previous") != previous
        or receipt.get("candidate_source_sha") != state.get("candidate_source_sha")
        or receipt.get("candidate_artifact_sha256") != state.get("candidate_artifact_sha256")
        or receipt.get("candidate_ci_receipt_sha256") != state.get("candidate_ci_receipt_sha256")
        or receipt.get("baseline_ci_receipt_sha256") != state.get("baseline_ci_receipt_sha256")
        or receipt.get("baseline_compatibility_receipt_sha256") != state.get("baseline_compatibility_receipt_sha256")
    ):
        raise GateError("Prior opened install receipt does not bind the current P/E pair")
    candidate_identity = receipt.get("candidate_vhost_identity")
    gate_identity = receipt.get("gate_snippet_open_identity")
    if (
        candidate_identity != _file_identity(VHOST_AVAILABLE)
        or gate_identity != _file_identity(PUBLIC_GATE_SNIPPET)
        or _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_OPEN_BYTES
    ):
        raise GateError("Prior opened P gate files drifted before rollback closure")
    verifier_path = Path(__file__).resolve().with_name("platform_candidate_acceptance_receipt.py")
    try:
        namespace = runpy.run_path(str(verifier_path))
        namespace["APP_DIR"] = app
        verifier = namespace.get("verify_opened_gate")
        if not callable(verifier):
            raise GateError("Prior opened gate verifier is unavailable")
        if (
            current == INCIDENT_PRIOR_P1_RELEASE
            and previous == INCIDENT_PRIOR_E_RELEASE
            and receipt.get("candidate_source_sha") == INCIDENT_PRIOR_P1_SOURCE_SHA
        ):
            incident = namespace["verify_historical_opened_gate_incident"](
                _locks_held=True,
                _prior_open_transaction_sha256=transaction_state_sha256,
            )
            if incident.get("opened_receipt_sha256") != _sha256(raw):
                raise GateError("Historical P1 opened receipt differs from the fixed incident graph")
        else:
            verifier(
                app_dir=app,
                source_sha=str(state.get("candidate_source_sha")),
                release_slug=current.name,
                archive_sha256=str(state.get("candidate_artifact_sha256")),
                candidate_receipt_sha256=str(state.get("candidate_ci_receipt_sha256")),
                baseline_source_sha=str(state.get("public_gate_target_source_sha")),
                baseline_release_slug=previous.name,
                baseline_archive_sha256=str(state.get("public_gate_target_artifact_sha256")),
                baseline_receipt_sha256=str(state.get("public_gate_target_ci_receipt_sha256")),
                baseline_compatibility_receipt_sha256=str(state.get("baseline_compatibility_receipt_sha256")),
            )
    except Exception as exc:
        raise GateError("Prior opened P acceptance and compatibility proof is invalid") from exc
    return _archive_prior_open_gate(app, raw)


def _saved_install_baseline(state: dict[str, Any], app: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    transaction_path = Path(__file__).resolve().with_name("platform_release_transaction.py")
    try:
        helpers = runpy.run_path(str(transaction_path))
        verifier = helpers.get("_verify_saved_baseline_authority")
        if not callable(verifier):
            raise GateError("Saved baseline verifier is unavailable")
        baseline, candidate, compatibility = verifier(state, app)
        if not all(isinstance(value, dict) for value in (baseline, candidate, compatibility)):
            raise GateError("Saved baseline authority is malformed")
        return baseline, candidate, compatibility
    except GateError:
        raise
    except Exception as exc:
        raise GateError("New install baseline acceptance and compatibility are invalid") from exc


def _verify_prior_open_for_new_install(
    app: Path, state: dict[str, Any], receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path, transaction_state_sha256: str,
) -> str:
    """Verify an opened P independently from the new install's P baseline receipt."""
    if (receipt.get("state") != "opened" or receipt.get("operation") != "install"
            or receipt.get("app_dir") != str(app) or receipt.get("candidate_release") != str(current)
            or receipt.get("current_before") != str(previous)
            or _pointer_target(app, "current") != current or _pointer_target(app, "previous") != previous):
        raise GateError("Prior opened P does not match the new install's authenticated baseline archive")
    baseline, _candidate, _new_compatibility = _saved_install_baseline(state, app)
    if (baseline.get("release_slug") != current.name
            or baseline.get("source_sha") != receipt.get("candidate_source_sha")
            or baseline.get("artifact_sha256") != receipt.get("candidate_artifact_sha256")):
        raise GateError("New P baseline acceptance differs from the prior opened P archive")
    if (receipt.get("candidate_vhost_identity") != _file_identity(VHOST_AVAILABLE)
            or receipt.get("gate_snippet_open_identity") != _file_identity(PUBLIC_GATE_SNIPPET)
            or _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_OPEN_BYTES):
        raise GateError("Prior opened P files drifted before the next install")
    prior_baseline_receipt = receipt.get("baseline_ci_receipt_sha256")
    prior_compatibility_digest = receipt.get("baseline_compatibility_receipt_sha256")
    if not _is_hex(prior_baseline_receipt, (64,)) or not _is_hex(prior_compatibility_digest, (64,)):
        raise GateError("Prior P gate has incomplete E acceptance bindings")
    compatibility_path = (
        app / "shared" / "baseline-compatibility" / previous.name / f"{prior_compatibility_digest}.json"
    )
    compatibility_raw, compatibility_stat = _read_regular(compatibility_path, expected_owner=0)
    if (stat.S_IMODE(compatibility_stat.st_mode) != 0o600 or compatibility_stat.st_nlink != 1
            or _sha256(compatibility_raw) != prior_compatibility_digest):
        raise GateError("Prior E-to-P compatibility receipt identity is unsafe")
    try:
        prior_compatibility = json.loads(compatibility_raw, object_pairs_hook=_json_no_duplicates)
        old_baseline = prior_compatibility["baseline"]
        old_candidate = prior_compatibility["candidate"]
        receipt_helpers = runpy.run_path(str(Path(__file__).resolve().with_name("platform_candidate_acceptance_receipt.py")))
        compatibility_verifier = receipt_helpers.get("verify_and_store_baseline_compatibility")
        if not callable(compatibility_verifier):
            raise GateError("Prior compatibility verifier is unavailable")
        compatibility_verifier(
            app_dir=app, raw=compatibility_raw, receipt_sha256=prior_compatibility_digest,
            baseline=old_baseline, candidate=old_candidate, persist=False,
        )
        if (old_baseline.get("release_slug") != previous.name
                or old_candidate.get("release_slug") != current.name
                or old_candidate.get("source_sha") != receipt.get("candidate_source_sha")
                or old_candidate.get("artifact_sha256") != receipt.get("candidate_artifact_sha256")):
            raise GateError("Prior E-to-P compatibility tuple differs from the live P/E pair")
        opened_verifier = receipt_helpers.get("verify_opened_gate")
        if not callable(opened_verifier):
            raise GateError("Prior opened-gate verifier is unavailable")
        if (
            current == INCIDENT_PRIOR_P1_RELEASE
            and previous == INCIDENT_PRIOR_E_RELEASE
            and receipt.get("candidate_source_sha") == INCIDENT_PRIOR_P1_SOURCE_SHA
        ):
            incident = receipt_helpers["verify_historical_opened_gate_incident"](
                _locks_held=True,
                _prior_open_transaction_sha256=transaction_state_sha256,
            )
            if incident.get("opened_receipt_sha256") != _sha256(raw):
                raise GateError("Historical P1 opened receipt differs from the fixed incident graph")
        else:
            opened_verifier(
                app_dir=app,
                source_sha=str(receipt.get("candidate_source_sha")),
                release_slug=current.name,
                archive_sha256=str(receipt.get("candidate_artifact_sha256")),
                candidate_receipt_sha256=str(receipt.get("candidate_ci_receipt_sha256")),
                baseline_source_sha=str(old_baseline.get("source_sha")),
                baseline_release_slug=previous.name,
                baseline_archive_sha256=str(old_baseline.get("artifact_sha256")),
                baseline_receipt_sha256=prior_baseline_receipt,
                baseline_compatibility_receipt_sha256=prior_compatibility_digest,
            )
    except GateError:
        raise
    except Exception as exc:
        raise GateError("Prior opened P acceptance and E-to-P compatibility are invalid") from exc
    return _archive_prior_open_gate(app, raw)


def _verify_prior_open_rollback_for_new_install(
    app: Path, state: dict[str, Any], receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path,
) -> str:
    """Validate a completed P-to-E rollback before a later E-to-Q install."""
    if (receipt.get("state") != "opened" or receipt.get("operation") != "rollback"
            or receipt.get("app_dir") != str(app) or receipt.get("candidate_release") != str(current)
            or receipt.get("current_before") != str(previous)
            or receipt.get("previous_before") != str(current)
            or _pointer_target(app, "current") != current or _pointer_target(app, "previous") != previous):
        raise GateError("Prior opened rollback does not bind the live E/P pointer pair")
    baseline, _candidate, _new_compatibility = _saved_install_baseline(state, app)
    if (baseline.get("release_slug") != current.name
            or baseline.get("source_sha") != receipt.get("candidate_source_sha")
            or baseline.get("artifact_sha256") != receipt.get("candidate_artifact_sha256")):
        raise GateError("New E baseline acceptance differs from the prior rollback target archive")
    if (receipt.get("candidate_vhost_identity") != _file_identity(VHOST_AVAILABLE)
            or receipt.get("gate_snippet_open_identity") != _file_identity(PUBLIC_GATE_SNIPPET)
            or _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_OPEN_BYTES):
        raise GateError("Prior rollback public files drifted before the next install")
    # The opened receipt carries the immutable digest of the closed state,
    # while opening adds identities/timestamps to the receipt bytes. The
    # exact opened bytes are archived below; the closed digest is verified by
    # the host proof, so it cannot be recomputed from this augmented object.
    if not _is_hex(receipt.get("closed_receipt_sha256"), (64,)):
        raise GateError("Prior rollback opened receipt has no closed-state binding")

    old_ci_digest = receipt.get("candidate_ci_receipt_sha256")
    old_compatibility_digest = receipt.get("baseline_compatibility_receipt_sha256")
    old_baseline_ci_digest = receipt.get("baseline_ci_receipt_sha256")
    if not all(_is_hex(value, (64,)) for value in (old_ci_digest, old_compatibility_digest, old_baseline_ci_digest)):
        raise GateError("Prior rollback acceptance bindings are incomplete")
    old_target = _candidate_acceptance_receipt(app, {
        "operation": "rollback",
        "public_gate_target_release": str(current),
        "public_gate_target_source_sha": receipt.get("candidate_source_sha"),
        "public_gate_target_artifact_sha256": receipt.get("candidate_artifact_sha256"),
        "public_gate_target_ci_receipt_sha256": old_ci_digest,
        "public_gate_target_ci_receipt_path": str(
            app / "shared" / "candidate-acceptance" / current.name / f"{old_ci_digest}.json"
        ),
    }, current, allow_database_binding=True)
    if (old_target.get("source_sha") != receipt.get("candidate_source_sha")
            or old_target.get("artifact_sha256") != receipt.get("candidate_artifact_sha256")):
        raise GateError("Prior rollback E acceptance receipt differs from its gate identity")

    prior_digest = receipt.get("prior_open_receipt_sha256")
    if not _is_hex(prior_digest, (64,)):
        raise GateError("Prior rollback has no archived P opening authority")
    prior_path = app / "shared" / "public-gate-receipts" / f"{prior_digest}.json"
    prior_raw, prior_info = _read_regular(prior_path, expected_owner=0)
    if stat.S_IMODE(prior_info.st_mode) != 0o600 or prior_info.st_nlink != 1 or _sha256(prior_raw) != prior_digest:
        raise GateError("Prior P opening authority is not the exact archived receipt")
    try:
        prior = json.loads(prior_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Archived P opening authority is malformed") from exc
    if (not isinstance(prior, dict) or prior.get("state") != "opened" or prior.get("operation") != "install"
            or prior.get("candidate_release") != str(previous)
            or prior.get("current_before") != str(current)
            or prior.get("baseline_ci_receipt_sha256") != old_baseline_ci_digest
            or prior.get("baseline_compatibility_receipt_sha256") != old_compatibility_digest):
        raise GateError("Archived P opening authority differs from the completed rollback lineage")
    if not _is_hex(prior.get("closed_receipt_sha256"), (64,)):
        raise GateError("Archived P opening authority has no closed-state binding")
    p_ci_digest = prior.get("candidate_ci_receipt_sha256")
    if not _is_hex(p_ci_digest, (64,)):
        raise GateError("Archived P opening authority has no acceptance digest")
    prior_p = _candidate_acceptance_receipt(app, {
        "operation": "rollback",
        "public_gate_target_release": str(previous),
        "public_gate_target_source_sha": prior.get("candidate_source_sha"),
        "public_gate_target_artifact_sha256": prior.get("candidate_artifact_sha256"),
        "public_gate_target_ci_receipt_sha256": p_ci_digest,
        "public_gate_target_ci_receipt_path": str(
            app / "shared" / "candidate-acceptance" / previous.name / f"{p_ci_digest}.json"
        ),
    }, previous, allow_database_binding=False)
    if (prior_p.get("source_sha") != prior.get("candidate_source_sha")
            or prior_p.get("artifact_sha256") != prior.get("candidate_artifact_sha256")):
        raise GateError("Archived P acceptance receipt differs from its opened-gate identity")
    compatibility_path = (
        app / "shared" / "baseline-compatibility" / current.name / f"{old_compatibility_digest}.json"
    )
    compatibility_raw, compatibility_info = _read_regular(compatibility_path, expected_owner=0)
    if (stat.S_IMODE(compatibility_info.st_mode) != 0o600 or compatibility_info.st_nlink != 1
            or _sha256(compatibility_raw) != old_compatibility_digest):
        raise GateError("Prior E-to-P compatibility receipt identity is unsafe")
    try:
        compatibility = json.loads(compatibility_raw, object_pairs_hook=_json_no_duplicates)
        old_baseline_tuple = compatibility["baseline"]
        old_p_tuple = compatibility["candidate"]
        verifier_namespace = runpy.run_path(
            str(Path(__file__).resolve().with_name("platform_candidate_acceptance_receipt.py"))
        )
        compatibility_verifier = verifier_namespace.get("verify_and_store_baseline_compatibility")
        if not callable(compatibility_verifier):
            raise GateError("Prior compatibility verifier is unavailable")
        compatibility_verifier(
            app_dir=app, raw=compatibility_raw, receipt_sha256=old_compatibility_digest,
            baseline=old_baseline_tuple, candidate=old_p_tuple, persist=False,
        )
        if (old_baseline_tuple.get("release_slug") != current.name
                or old_baseline_tuple.get("source_sha") != receipt.get("candidate_source_sha")
                or old_baseline_tuple.get("artifact_sha256") != receipt.get("candidate_artifact_sha256")
                or old_p_tuple.get("release_slug") != previous.name
                or old_p_tuple.get("source_sha") != prior.get("candidate_source_sha")
                or old_p_tuple.get("artifact_sha256") != prior.get("candidate_artifact_sha256")):
            raise GateError("Prior E-to-P compatibility tuple differs from archived gate lineage")
        prior_e_ci = prior.get("baseline_ci_receipt_sha256")
        if not _is_hex(prior_e_ci, (64,)):
            raise GateError("Archived P opening authority has no E acceptance digest")
        prior_e = _candidate_acceptance_receipt(app, {
            "operation": "rollback",
            "public_gate_target_release": str(current),
            "public_gate_target_source_sha": old_baseline_tuple.get("source_sha"),
            "public_gate_target_artifact_sha256": old_baseline_tuple.get("artifact_sha256"),
            "public_gate_target_ci_receipt_sha256": prior_e_ci,
            "public_gate_target_ci_receipt_path": str(
                app / "shared" / "candidate-acceptance" / current.name / f"{prior_e_ci}.json"
            ),
        }, current, allow_database_binding=True)
        if (prior_e.get("source_sha") != old_baseline_tuple.get("source_sha")
                or prior_e.get("artifact_sha256") != old_baseline_tuple.get("artifact_sha256")):
            raise GateError("Archived E acceptance receipt differs from the E-to-P compatibility identity")
    except GateError:
        raise
    except Exception as exc:
        raise GateError("Prior E-to-P compatibility receipt is malformed") from exc

    proof_digest = receipt.get("candidate_host_proof_sha256")
    if not _is_hex(proof_digest, (64,)):
        raise GateError("Prior rollback host proof digest is missing")
    proof_raw = _read_bound_host_proof(
        app, HOST_PROOF_NAME, cast(str, proof_digest),
        cast(str, receipt.get("operation_id")), "platform-candidate-host-gate",
    )
    try:
        proof = json.loads(proof_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Prior rollback host proof is malformed") from exc
    preopen = _validate_candidate_host_proof_contract(proof, allow_legacy_prior_open=True)
    checks = proof.get("checks") if isinstance(proof, dict) else None
    if (not isinstance(proof, dict) or proof.get("kind") != "platform-candidate-host-gate"
            or proof.get("status") != "passed" or proof.get("operation_id") != receipt.get("operation_id")
            or proof.get("gate_receipt_sha256") != receipt.get("closed_receipt_sha256")
            or proof.get("candidate_release") != str(current)
            or proof.get("candidate_source_sha") != receipt.get("candidate_source_sha")
            or proof.get("candidate_artifact_sha256") != receipt.get("candidate_artifact_sha256")
            or proof.get("candidate_ci_receipt_sha256") != old_ci_digest
            or proof.get("baseline_ci_receipt_sha256") != old_baseline_ci_digest
            or proof.get("baseline_compatibility_receipt_sha256") != old_compatibility_digest
            or proof.get("current_before") != str(previous)
            or proof.get("previous_before") != str(current)
            or not isinstance(checks, dict)):
        raise GateError("Prior rollback host proof does not bind the exact E target")
    _source_vhost, _dependencies, rendered, _source_sha, _renderer_sha = _candidate_config_inputs(current)
    _verify_candidate_configs_installed(current, rendered)
    if preopen is not None:
        _validate_preopen_deploy_smoke_binding(preopen, receipt, current, rendered)
    if proof.get("candidate_static_sha256") != _static_tree_digest(current):
        raise GateError("Prior rollback host proof static identity drifted")
    unit_policy = proof.get("candidate_unit_config_policy")
    if proof.get("candidate_unit_config_sha256") != _candidate_unit_config_sha(
        app,
        stable_policy=_unit_config_policy_argument(unit_policy),
        expected_release=Path(str(proof.get("candidate_release"))) if unit_policy == "stable-config-v2" else None,
    ):
        raise GateError("Prior rollback host proof service configuration drifted")
    return _archive_prior_open_gate(app, raw)


def _verify_prior_baseline_restored_for_new_install(
    app: Path, state: dict[str, Any], receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path | None,
) -> str:
    """Verify an open E recovery receipt before a later independent install."""
    if (receipt.get("state") != "baseline-restored" or receipt.get("operation") != "install"
            or receipt.get("app_dir") != str(app) or receipt.get("baseline_target_release") != str(current)
            or _pointer_target(app, "current") != current or _pointer_target(app, "previous") != previous
            or receipt.get("candidate_vhost_identity") != _file_identity(VHOST_AVAILABLE)
            or receipt.get("gate_snippet_open_identity") != _file_identity(PUBLIC_GATE_SNIPPET)
            or _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_OPEN_BYTES):
        raise GateError("Prior baseline-restored E gate does not bind the live release")
    baseline, _candidate, _new_compatibility = _saved_install_baseline(state, app)
    if (baseline.get("release_slug") != current.name
            or baseline.get("source_sha") != receipt.get("baseline_target_source_sha")
            or baseline.get("artifact_sha256") != receipt.get("baseline_target_artifact_sha256")):
        raise GateError("New baseline acceptance differs from the prior restored E archive")
    prior_ci_digest = receipt.get("baseline_target_ci_receipt_sha256")
    proof_digest = receipt.get("baseline_host_proof_sha256")
    if not _is_hex(prior_ci_digest, (64,)) or not _is_hex(proof_digest, (64,)):
        raise GateError("Prior baseline-restored E authority is incomplete")
    prior_acceptance = _candidate_acceptance_receipt(app, {
        "operation": "rollback",
        "public_gate_target_release": str(current),
        "public_gate_target_source_sha": receipt.get("baseline_target_source_sha"),
        "public_gate_target_artifact_sha256": receipt.get("baseline_target_artifact_sha256"),
        "public_gate_target_ci_receipt_sha256": prior_ci_digest,
        "public_gate_target_ci_receipt_path": str(
            app / "shared" / "candidate-acceptance" / current.name / f"{prior_ci_digest}.json"
        ),
    }, current, allow_database_binding=True)
    if (prior_acceptance.get("source_sha") != receipt.get("baseline_target_source_sha")
            or prior_acceptance.get("artifact_sha256") != receipt.get("baseline_target_artifact_sha256")):
        raise GateError("Prior E acceptance receipt differs from its restored gate proof")
    proof_raw = _read_bound_host_proof(
        app, ".baseline-current-host-gate.json", cast(str, proof_digest),
        cast(str, receipt.get("operation_id")), "platform-baseline-current-host-gate",
    )
    try:
        proof = json.loads(proof_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Prior E host proof is malformed") from exc
    checks = proof.get("checks") if isinstance(proof, dict) else None
    proof_fields = {
        "schema_version", "kind", "status", "operation_id", "gate_receipt_sha256", "transaction_sha256",
        "baseline_release", "baseline_source_sha", "baseline_artifact_sha256", "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256", "candidate_ci_receipt_sha256", "candidate_unit_config_sha256",
        "baseline_static_sha256", "maintenance_config_sha256", "public_listener_inventory_sha256",
        "service_main_pids", "checks", "baseline_timer_active", "baseline_timer_enabled",
    }
    if (not isinstance(proof, dict) or set(proof) != proof_fields or proof.get("schema_version") != 1
            or proof.get("kind") != "platform-baseline-current-host-gate"
            or proof.get("status") != "passed" or proof.get("operation_id") != receipt.get("operation_id")
            or proof.get("baseline_release") != str(current)
            or proof.get("baseline_source_sha") != receipt.get("baseline_target_source_sha")
            or proof.get("baseline_artifact_sha256") != receipt.get("baseline_target_artifact_sha256")
            or proof.get("baseline_ci_receipt_sha256") != prior_ci_digest
            or proof.get("baseline_compatibility_receipt_sha256") != receipt.get("baseline_compatibility_receipt_sha256")
            or proof.get("candidate_ci_receipt_sha256") != receipt.get("candidate_ci_receipt_sha256")
            or proof.get("gate_receipt_sha256") != receipt.get("closed_receipt_sha256")
            or not all(_is_hex(proof.get(field), (64,)) for field in (
                "transaction_sha256", "candidate_unit_config_sha256", "baseline_static_sha256",
                "maintenance_config_sha256", "public_listener_inventory_sha256",
            ))
            or not isinstance(checks, dict) or set(checks) != set(REQUIRED_BASELINE_HOST_CHECKS)
            or any(value is not True for value in checks.values())):
        raise GateError("Prior E host proof does not bind the exact baseline-restored identity")
    return _archive_prior_open_gate(app, raw)


def _handoff_closed_forward_install(
    app: Path, state: dict[str, Any], state_raw: bytes, receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path,
) -> dict[str, Any]:
    """Bind an already-closed failed P activation to its typed P-to-E rollback."""
    forward, candidate_vhost_active, old_receipt_digest = _closed_forward_install_binding(
        app, state, receipt, raw, current=current, previous=previous,
    )
    if _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_CLOSED_BYTES:
        raise GateError("Closed forward gate snippet drifted before rollback handoff")
    if candidate_vhost_active:
        prior_candidate = Path(cast(str, forward.get("candidate_release")))
        try:
            _source_sha, _dependency_sha, prior_rendered, _vhost_sha, _renderer_sha = _candidate_config_inputs(prior_candidate)
            _verify_candidate_configs_installed(prior_candidate, prior_rendered)
        except Exception as exc:
            raise GateError("Forward P candidate config is not the exact trusted closed generation") from exc
    if receipt.get("maintenance_sha256") != _sha256(render_maintenance_config()):
        raise GateError("Closed forward maintenance renderer digest drifted before rollback handoff")
    _check_enabled_link()
    _run([NGINX_BIN, "-t"], timeout=30)
    # A resumed P install may already have the exact candidate vhost installed
    # behind the closed snippet. In that case the Nginx dump must be validated
    # as a candidate config (including its single gate include), not as the
    # plain maintenance vhost whose server block contains a literal 503.
    _check_config_dump(maintenance=True, candidate=candidate_vhost_active)
    _local_probes()
    _archive_prior_open_gate(app, raw)
    unit_properties, unit_digest, master = _nginx_unit_identity(active=True)
    generation = receipt.get("nginx_generation_stop_proof")
    if (not isinstance(generation, dict) or unit_digest != generation.get("unit_sha256")
            or master != generation.get("new_master_pid") or unit_properties.get("ActiveState") != "active"):
        raise GateError("Closed forward Nginx generation changed before rollback handoff")
    target_path, target_source, target_artifact, target_ci = _transaction_candidate_identity(state)
    maintenance_bytes, maintenance_stat = _read_regular(VHOST_AVAILABLE, expected_owner=0)
    handed = {
        **receipt,
        "state": "closed",
        "operation": "rollback",
        "operation_id": secrets.token_hex(16),
        "current_before": str(current),
        "previous_before": str(previous),
        "candidate_release": target_path,
        "candidate_source_sha": target_source,
        "candidate_artifact_sha256": target_artifact,
        "candidate_ci_receipt_sha256": target_ci,
        "baseline_ci_receipt_sha256": state.get("baseline_ci_receipt_sha256"),
        "baseline_compatibility_receipt_sha256": state.get("baseline_compatibility_receipt_sha256"),
        "prior_open_receipt_sha256": None,
        "quiesce_state_sha256": _sha256(state_raw),
        "nginx_master_pid": master,
        "old_workers": [],
        "created_unix_ns": time.time_ns(),
        "closed_unix_ns": time.time_ns(),
        "closed_receipt_sha256": old_receipt_digest,
        "vhost_before": {
            "sha256": _sha256(maintenance_bytes),
            "device": maintenance_stat.st_dev, "inode": maintenance_stat.st_ino,
            "mode": stat.S_IMODE(maintenance_stat.st_mode), "owner": maintenance_stat.st_uid,
        },
        "gate_snippet_before": _file_identity(PUBLIC_GATE_SNIPPET),
        "maintenance_vhost_identity": _file_identity(VHOST_AVAILABLE),
        "gate_snippet_current_identity": _file_identity(PUBLIC_GATE_SNIPPET),
    }
    _atomic_private_json(app / "shared" / ".release-public-gate.json", handed)
    return handed


def _closed_forward_install_binding(
    app: Path, state: dict[str, Any], receipt: dict[str, Any], raw: bytes,
    *, current: Path, previous: Path,
) -> tuple[dict[str, Any], bool, str]:
    """Validate the immutable install lineage and identify an exact P vhost behind CLOSED."""
    forward_digest = state.get("forward_install_journal_sha256")
    if not _is_hex(forward_digest, (64,)):
        raise GateError("Pending-install rollback has no content-addressed forward journal")
    forward_path = app / "shared" / "forward-release-evidence" / f"{forward_digest}.json"
    forward_raw, forward_stat = _read_regular(forward_path, expected_owner=0)
    if (stat.S_IMODE(forward_stat.st_mode) != 0o600 or forward_stat.st_nlink != 1
            or _sha256(forward_raw) != forward_digest):
        raise GateError("Archived forward install journal identity is unsafe")
    try:
        forward = json.loads(forward_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Archived forward install journal is malformed") from exc
    old_receipt_digest = _sha256(raw)
    if (not isinstance(forward, dict) or forward.get("operation") != "install"
            or forward.get("recovery_authorized_from_phase") not in {
                "activation-pending", "services-restarted", "nginx-pending", "host-smoke-passed",
                "nginx-applied", "smoke-passed", "systemd-activation-pending", "systemd-activated",
                "activation-committed",
            }
            or forward.get("public_gate_receipt_sha256") != old_receipt_digest
            or forward.get("public_gate_operation_id") != receipt.get("operation_id")
            or receipt.get("state") != "closed" or receipt.get("operation") != "install"
            or receipt.get("candidate_release") != forward.get("candidate_release")
            or receipt.get("candidate_source_sha") != forward.get("candidate_source_sha")
            or receipt.get("candidate_artifact_sha256") != forward.get("candidate_artifact_sha256")
            or receipt.get("candidate_ci_receipt_sha256") != forward.get("candidate_ci_receipt_sha256")
            or receipt.get("baseline_ci_receipt_sha256") != forward.get("baseline_ci_receipt_sha256")
            or receipt.get("baseline_compatibility_receipt_sha256") != forward.get("baseline_compatibility_receipt_sha256")
            or receipt.get("quiesce_state_sha256") != forward.get("public_gate_quiesce_sha256")
            or _pointer_target(app, "current") != current or _pointer_target(app, "previous") != previous
            or current.name != Path(cast(str, forward.get("candidate_release"))).name
            or previous != Path(cast(str, forward.get("current_before")))):
        raise GateError("Closed P gate and saved forward journal do not bind the live P/E pair")
    current_vhost_identity = _file_identity(VHOST_AVAILABLE)
    candidate_vhost_active = receipt.get("maintenance_vhost_identity") != current_vhost_identity
    return forward, candidate_vhost_active, old_receipt_digest


def _verified_closed_forward_candidate(
    app: Path, state: dict[str, Any], receipt: dict[str, Any],
) -> bool:
    """Prove a rollback-prepared closed P vhost before using candidate dump rules."""
    if state.get("operation") != "rollback" or state.get("phase") != "prepared":
        return False
    if receipt.get("operation") != "rollback" or receipt.get("state") != "closed":
        return False
    closed_digest = receipt.get("closed_receipt_sha256")
    if not _is_hex(closed_digest, (64,)):
        raise GateError("Rollback closed gate has no forward install receipt digest")
    archived_path = app / "shared" / "public-gate-receipts" / f"{closed_digest}.json"
    try:
        archived_raw, archived_info = _read_regular(archived_path, expected_owner=0)
    except GateError as exc:
        raise GateError("Rollback closed gate has no archived forward install receipt") from exc
    if (
        stat.S_IMODE(archived_info.st_mode) != 0o600
        or archived_info.st_nlink != 1
        or _sha256(archived_raw) != closed_digest
    ):
        raise GateError("Archived forward install receipt identity is unsafe")
    # Validate the archived receipt with the same closed schema and identity
    # checks used for the live canonical receipt. Its content hash alone does
    # not make an otherwise malformed receipt valid lineage evidence.
    try:
        archived_receipt = _load_receipt(archived_path)
    except GateError as exc:
        raise GateError("Archived forward install receipt is malformed") from exc
    if (
        not isinstance(archived_receipt, dict)
        or archived_receipt.get("operation") != "install"
        or archived_receipt.get("state") != "closed"
        or receipt.get("candidate_release") != receipt.get("previous_before")
        or Path(cast(str, receipt.get("current_before"))) != Path(cast(str, archived_receipt.get("candidate_release")))
        or Path(cast(str, receipt.get("previous_before"))) != Path(cast(str, archived_receipt.get("current_before")))
    ):
        raise GateError("Rollback gate does not bind the exact forward P/E pointer pair")
    current = Path(cast(str, receipt.get("current_before")))
    previous = Path(cast(str, receipt.get("previous_before")))
    forward, candidate_vhost_active, _ = _closed_forward_install_binding(
        app, state, archived_receipt, archived_raw, current=current, previous=previous,
    )
    if not candidate_vhost_active:
        return False
    prior_candidate = Path(cast(str, forward.get("candidate_release")))
    try:
        _verify_staged_candidate(prior_candidate, str(forward.get("candidate_source_sha", "")))
        _candidate_acceptance_receipt(app, forward, prior_candidate, allow_database_binding=False)
        _source_sha, _dependency_sha, rendered, _vhost_sha, _renderer_sha = _candidate_config_inputs(prior_candidate)
        _verify_candidate_configs_installed(prior_candidate, rendered)
    except Exception as exc:
        raise GateError("Rollback closed P vhost is not the exact trusted forward candidate") from exc
    if receipt.get("maintenance_vhost_identity") != _file_identity(VHOST_AVAILABLE):
        raise GateError("Rollback closed P vhost identity differs from its receipt")
    if _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_CLOSED_BYTES:
        raise GateError("Rollback closed P gate snippet is not exactly closed")
    return True


def _candidate_acceptance_receipt(
    app: Path, transaction: dict[str, Any], candidate: Path, *,
    allow_database_binding: bool = False,
) -> dict[str, Any]:
    target_path, target_source, target_artifact, digest = _transaction_candidate_identity(transaction)
    if transaction.get("operation") not in {"install", "rollback"}:
        raise GateError("Transaction operation cannot use candidate acceptance authority")
    if allow_database_binding and transaction.get("operation") != "rollback":
        raise GateError("Database-bound acceptance is reserved for an authenticated E rollback target")
    if not _is_hex(digest, (64,)):
        raise GateError("Rollback/recovery has no exact candidate acceptance receipt digest")
    acceptance_root = app / "shared" / "candidate-acceptance"
    path = acceptance_root / candidate.name / f"{digest}.json"
    if transaction.get("operation") == "rollback" and transaction.get("public_gate_target_ci_receipt_path") != str(path):
        raise GateError("Rollback transaction acceptance-receipt path is not canonical")
    if str(candidate) != target_path:
        raise GateError("Candidate path differs from its transaction acceptance identity")
    _checked_directory(acceptance_root, owner=0)
    _checked_directory(path.parent, owner=0)
    raw, info = _read_regular(path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or _sha256(raw) != digest:
        raise GateError("Candidate acceptance receipt owner, mode, or exact digest is invalid")
    try:
        value = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GateError("Candidate acceptance receipt is malformed") from exc
    required = {
        "schema_version", "kind", "status", "source_sha", "release_slug", "artifact_sha256",
        "outer_artifact_id", "outer_artifact_digest", "workflow_run_id", "workflow_run_attempt",
        "classifier_run_id", "classifier_run_attempt", "security_provenance_digest",
        "baseline_runtime_proof_digest", "public_source_id", "public_fixture_manifest_sha256",
        "journey_report_sha256", "cleanup_receipt_sha256", "journeys", "test_counts", "checks",
    }
    schema_version = value.get("schema_version") if isinstance(value, dict) else None
    if (
        not isinstance(value, dict)
        or type(schema_version) is not int or schema_version not in {1, 2}
        or (schema_version == 2 and not allow_database_binding)
    ):
        raise GateError("Candidate acceptance receipt fields are incomplete or unexpected")
    if schema_version == 2:
        required |= {"database_oid", "database_binding_sha256"}
    if set(value) != required:
        raise GateError("Candidate acceptance receipt fields are incomplete or unexpected")
    if (
        value.get("schema_version") != schema_version
        or value.get("kind") != "platform-candidate-acceptance"
        or value.get("status") != "passed"
        or value.get("release_slug") != candidate.name
        or value.get("source_sha") != target_source
        or value.get("artifact_sha256") != target_artifact
    ):
        raise GateError("Candidate acceptance receipt does not bind the exact release")
    positive = ("outer_artifact_id", "workflow_run_id", "workflow_run_attempt", "classifier_run_id", "classifier_run_attempt")
    if any(
        not isinstance(value.get(field), str)
        or re.fullmatch(r"[1-9][0-9]*", value[field]) is None
        for field in positive
    ):
        raise GateError("Candidate acceptance receipt run identities are malformed")
    if not _is_sha256_digest(value.get("outer_artifact_digest")):
        raise GateError("Candidate acceptance receipt digest is malformed")
    if schema_version == 2 and (
        type(value.get("database_oid")) is not int
        or not 1 <= cast(int, value["database_oid"]) <= 0xFFFFFFFF
        or not _is_hex(value.get("database_binding_sha256"), (64,))
    ):
        raise GateError("Candidate acceptance database binding is malformed")
    if not _is_proof_digest(value.get("security_provenance_digest")):
        raise GateError("Candidate acceptance receipt digest is malformed")
    baseline_proof_digest = value.get("baseline_runtime_proof_digest")
    if baseline_proof_digest is not None and not _is_proof_digest(baseline_proof_digest):
        raise GateError("Candidate acceptance receipt digest is malformed")
    content_digest_fields = (
        "public_fixture_manifest_sha256", "journey_report_sha256", "cleanup_receipt_sha256",
    )
    if any(not _is_hex(value.get(field), (64,)) for field in content_digest_fields):
        raise GateError("Candidate acceptance receipt digest is malformed")
    if value.get("public_source_id") != "https://old-sparky.com/api/v1/content/patch-index":
        raise GateError("Candidate acceptance source identity is unexpected")
    if value.get("journeys") != list(ACCEPTANCE_JOURNEYS):
        raise GateError("Candidate acceptance journey inventory differs")
    counts = value.get("test_counts")
    expected_counts = {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
    if (
        not isinstance(counts, dict)
        or set(counts) != set(expected_counts)
        or any(type(counts[key]) is not int for key in expected_counts)
        or counts != expected_counts
    ):
        raise GateError("Candidate acceptance test counts are not an exact 10/10 pass")
    checks = value.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(ACCEPTANCE_CHECKS):
        raise GateError("Candidate acceptance checks are incomplete")
    if any(status != "passed" for status in checks.values()):
        raise GateError("Candidate acceptance contains a failed check")
    return value


def _candidate_stage_digests(
    candidate: Path,
    *,
    effective_dump_sha256: str,
    inventory: list[dict[str, Any]],
) -> dict[str, str]:
    digests = _candidate_nginx_stage_digests(
        candidate, effective_dump_sha256=effective_dump_sha256, inventory=inventory,
    )
    digests.update({
        "candidate_unit_config_sha256": _candidate_unit_config_sha(
            candidate.parent.parent, stable_policy=UNIT_CONFIG_POLICY, expected_release=candidate,
        ),
        "candidate_unit_config_policy": UNIT_CONFIG_POLICY,
    })
    return digests


def _candidate_nginx_stage_digests(
    candidate: Path,
    *,
    effective_dump_sha256: str,
    inventory: list[dict[str, Any]],
) -> dict[str, str]:
    """Project only the Nginx/static/listener stage fields, without systemd."""
    vhost_sha, dependencies_sha, _, source_sha, renderer_sha = _candidate_config_inputs(
        candidate,
        effective_dump_sha256=effective_dump_sha256,
    )
    return {
        "candidate_vhost_sha256": vhost_sha,
        "candidate_source_vhost_sha256": source_sha,
        "candidate_renderer_sha256": renderer_sha,
        "candidate_nginx_dependencies_sha256": dependencies_sha,
        "candidate_static_sha256": _static_tree_digest(candidate),
        "public_listener_inventory_sha256": _sha256(_json_bytes({"servers": inventory})),
    }


def _check_gate_snippet_closed() -> None:
    data, info = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
    if data != PUBLIC_GATE_CLOSED_BYTES or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1:
        raise GateError("Independent public-origin gate snippet is not exactly closed")


def _private_candidate_listener_probe(candidate: Path) -> None:
    certificate = _origin_certificate_der()
    for route in ("/api/v1/health/live", "/api/v1/health/ready"):
        status, body, headers = _https_response("127.0.0.1", route, certificate, port=8443)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise GateError("Private candidate API readiness response is invalid") from exc
        if (status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok"
                or payload.get("service") != "deadlock-platform-api"
                or "application/json" not in headers.get("content-type", "").lower()):
            raise GateError("Private candidate API is not ready")
    status, body, headers = _https_response("127.0.0.1", "/", certificate, port=8443)
    if status != 200 or len(body) > 1024 * 1024 or "text/html" not in headers.get("content-type", "").lower():
        raise GateError("Private candidate web is not ready")
    try:
        smoke = runpy.run_path(str(Path(__file__).resolve().with_name("platform_candidate_host_smoke.py")))
        smoke["_service_identity"](candidate)
        if smoke["_worker_ping"](candidate) is not True:
            raise GateError("Private candidate worker is not ready")
    except GateError:
        raise
    except Exception as exc:
        raise GateError("Final candidate API/web/worker readiness could not be revalidated") from exc


def stage_candidate_public(
    *,
    app_dir: Path,
    expected_current: str,
    expected_previous: str,
    candidate_release: Path,
    transaction_state_path: Path,
    receipt_path: Path,
    drain_timeout_seconds: int,
) -> dict[str, Any]:
    _set_gate_diagnostic_phase("stage_candidate_precondition")
    if os.geteuid() != 0:
        raise GateError("Public gate operations require root")
    if not 1 <= drain_timeout_seconds <= MAX_DRAIN_TIMEOUT:
        raise GateError("Drain timeout is outside the supported bounded range")
    app = _checked_absolute_directory(app_dir)
    candidate = _canonical_release(candidate_release, app)
    if receipt_path != app / "shared" / ".release-public-gate.json":
        raise GateError("Gate receipt must use the canonical shared receipt path")
    _checked_directory(app / "shared", owner=0)
    gate_receipt = _load_receipt(receipt_path)
    if gate_receipt.get("state") != "closed":
        raise GateError("Candidate public config may stage only behind a closed gate")
    transaction, _ = _transaction_state(transaction_state_path, app)
    operation = transaction.get("operation")
    if operation not in {"install", "rollback"}:
        raise GateError("Candidate public config transaction operation is unsupported")
    if operation == "install" and transaction.get("phase") != "nginx-pending":
        raise GateError("Candidate public config may stage only after install staging")
    if operation == "rollback" and transaction.get("phase") != "services-restarted":
        raise GateError("Rollback public config may stage only after target services restart")
    _verify_bindings(
        gate_receipt,
        app,
        expected_current,
        expected_previous,
        candidate,
        check_pointers=False,
    )
    # Both install and rollback stage candidate public configuration only after
    # pointer activation. The receipt still binds the immutable before-state,
    # while the live topology must be the exact post-switch candidate pair.
    _verify_post_switch_pointers(app, gate_receipt)
    _set_gate_diagnostic_phase("stage_candidate_binding")
    closed_bytes, _ = _read_regular(receipt_path, expected_owner=0)
    closed_digest = _sha256(closed_bytes)
    _validate_transaction_gate_binding(
        transaction,
        gate_receipt,
        closed_digest,
        phase=str(transaction["phase"]),
    )
    target_path, target_source, target_artifact, target_ci_receipt = _transaction_candidate_identity(transaction)
    if (
        target_path != str(candidate)
        or target_source != gate_receipt.get("candidate_source_sha")
        or target_artifact != gate_receipt.get("candidate_artifact_sha256")
        or target_ci_receipt != gate_receipt.get("candidate_ci_receipt_sha256")
    ):
        raise GateError("Transaction candidate source/artifact identity differs")
    _set_gate_diagnostic_phase("stage_candidate_acceptance")
    _candidate_acceptance_receipt(
        app, transaction, candidate,
        allow_database_binding=(
            transaction.get("operation") == "rollback"
            and transaction.get("public_gate_target_release") == str(candidate)
        ),
    )

    _set_gate_diagnostic_phase("stage_candidate_config")
    _check_gate_snippet_closed()
    candidate_vhost = candidate / "deploy" / "nginx" / "deadlock-platform.conf"
    vhost_source, _ = _read_regular(candidate_vhost, expected_owner=0)
    try:
        vhost_source.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GateError("Candidate Nginx vhost is not UTF-8") from exc
    _candidate_vhost_sha, _candidate_dependencies_sha, rendered_vhost, _source_sha, _renderer_sha = _candidate_config_inputs(candidate)
    try:
        rendered_text = rendered_vhost.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise GateError("Trusted rendered candidate Nginx config is not UTF-8") from exc
    _validate_public_config_dump(rendered_text, maintenance=False, candidate=True)
    _candidate_readiness_access_policy_digest(rendered_vhost)
    _validate_candidate_main_source(candidate)
    _static_tree_digest(candidate)
    _check_gate_snippet_closed()
    _verify_candidate_configs_installed(candidate, rendered_vhost)
    _set_gate_diagnostic_phase("stage_nginx_config_test")
    _run([NGINX_BIN, "-t"], timeout=30)
    _set_gate_diagnostic_phase("stage_nginx_effective_dump")
    effective_sha256, inventory = _check_config_dump(maintenance=True, candidate=True)
    _check_gate_snippet_closed()
    old_workers = _workers(_master_pid())
    _set_gate_diagnostic_phase("stage_nginx_reload")
    _run([NGINX_BIN, "-s", "reload"], timeout=30)
    _set_gate_diagnostic_phase("stage_nginx_worker_drain")
    _wait_for_drain(old_workers, drain_timeout_seconds)
    _set_gate_diagnostic_phase("stage_closed_origin_probe")
    _local_probes()
    _check_gate_snippet_closed()
    _set_gate_diagnostic_phase("stage_private_origin_probe")
    _private_candidate_listener_probe(candidate)
    effective_sha256, inventory = _check_config_dump(maintenance=True, candidate=True)
    _set_gate_diagnostic_phase("stage_receipt_write")
    digests = _candidate_stage_digests(
        candidate,
        effective_dump_sha256=effective_sha256,
        inventory=inventory,
    )
    stage = {
        "schema_version": 2,
        "kind": "platform-public-gate-stage",
        "operation_id": gate_receipt["operation_id"],
        "closed_receipt_sha256": closed_digest,
        "candidate_release": str(candidate),
        "candidate_source_sha": gate_receipt["candidate_source_sha"],
        "candidate_artifact_sha256": gate_receipt["candidate_artifact_sha256"],
        "candidate_ci_receipt_sha256": gate_receipt["candidate_ci_receipt_sha256"],
        **digests,
    }
    stage_path = app / "shared" / STAGE_RECEIPT_NAME
    _atomic_private_json(stage_path, stage)
    stage["receipt_sha256"] = _stage_receipt_digest(stage_path)
    return stage


def _validate_stage_receipt_for_transaction(
    app: Path,
    candidate: Path,
    transaction: dict[str, Any],
    gate_receipt: dict[str, Any],
    *,
    gate_closed: bool,
    require_transaction_digest: bool,
) -> tuple[dict[str, Any], str]:
    stage_path = app / "shared" / STAGE_RECEIPT_NAME
    stage = _load_stage_receipt(stage_path, app)
    stage_digest = _stage_receipt_digest(stage_path)
    closed_receipt_path = app / "shared" / ".release-public-gate.json"
    closed_digest = _closed_receipt_digest(gate_receipt, closed_receipt_path)
    _validate_stage_binding(
        transaction,
        gate_receipt,
        stage,
        stage_digest,
        closed_digest,
        require_digest=require_transaction_digest,
    )
    if gate_closed:
        _check_gate_snippet_closed()
    else:
        gate_data, gate_info = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
        if gate_data != PUBLIC_GATE_OPEN_BYTES or stat.S_IMODE(gate_info.st_mode) != 0o644:
            raise GateError("Public gate snippet is not in the expected opened state")
    effective_sha, inventory = _check_config_dump(maintenance=gate_closed, candidate=True)
    candidate_vhost = candidate / "deploy" / "nginx" / "deadlock-platform.conf"
    _vhost_bytes, _ = _read_regular(candidate_vhost, expected_owner=0)
    _candidate_vhost_sha, _candidate_dependencies_sha, rendered_vhost, _source_sha, _renderer_sha = _candidate_config_inputs(candidate)
    _verify_candidate_configs_installed(candidate, rendered_vhost)
    current_digests = _candidate_stage_digests(
        candidate,
        effective_dump_sha256=effective_sha,
        inventory=inventory,
    )
    for field, value in current_digests.items():
        if stage.get(field) != value:
            raise GateError(f"Candidate Nginx/static identity drifted after stage: {field}")
    _private_candidate_listener_probe(candidate)
    return stage, stage_digest


def _closed_receipt_digest(receipt: dict[str, Any], path: Path) -> str:
    state = receipt.get("state")
    if state == "opened":
        digest = receipt.get("closed_receipt_sha256")
        if not _is_hex(digest, (64,)):
            raise GateError("Public gate receipt closed-state digest is malformed")
        return digest
    if state == "closed":
        return _sha256(_read_regular(path, expected_owner=0)[0])
    raise GateError("Public gate receipt has no closed-state binding")


def _verify_closed_receipt_is_live(receipt: dict[str, Any], receipt_path: Path) -> str:
    """Prove an already-closed receipt is still the live edge before adoption."""
    if receipt.get("state") != "closed":
        raise GateError("Only a persisted closed gate receipt may be adopted")
    _check_gate_snippet_closed()
    if receipt.get("maintenance_vhost_identity") != _file_identity(VHOST_AVAILABLE):
        raise GateError("Persisted closed maintenance vhost identity drifted")
    proof = receipt.get("nginx_generation_stop_proof")
    if not isinstance(proof, dict):
        raise GateError("Persisted closed receipt has no Nginx generation proof")
    properties, unit_digest, master = _nginx_unit_identity(active=True)
    if (properties.get("ControlGroup") != proof.get("stopped_control_group")
            or unit_digest != proof.get("unit_sha256")
            or master != proof.get("new_master_pid")
            or master == proof.get("old_master_pid")):
        raise GateError("Persisted closed Nginx generation proof is no longer live")
    if receipt.get("gate_snippet_current_identity") != _file_identity(PUBLIC_GATE_SNIPPET):
        raise GateError("Persisted closed gate snippet identity drifted")
    _check_config_dump(maintenance=True)
    _local_probes()
    raw, _ = _read_regular(receipt_path, expected_owner=0)
    return _sha256(raw)


def close_gate(
    *,
    app_dir: Path,
    expected_current: str,
    expected_previous: str,
    candidate_release: Path,
    candidate_source_sha: str,
    candidate_artifact_sha256: str,
    transaction_state_path: Path,
    receipt_path: Path,
    drain_timeout_seconds: int,
) -> dict[str, Any]:
    _set_gate_diagnostic_phase("close_precondition")
    if os.geteuid() != 0:
        raise GateError("Public gate operations require root")
    if not 1 <= drain_timeout_seconds <= MAX_DRAIN_TIMEOUT:
        raise GateError("Drain timeout is outside the supported bounded range")
    app = _checked_absolute_directory(app_dir)
    _checked_directory(app, owner=0)
    old_root = _parse_pointer_argument(expected_current, app)
    previous_root = _parse_pointer_argument(expected_previous, app)
    state, state_raw = _transaction_state(transaction_state_path, app)
    _set_gate_diagnostic_phase("transaction_precondition")
    if not _is_hex(state.get("baseline_compatibility_receipt_sha256"), (64,)):
        raise GateError("Transaction has no exact baseline compatibility receipt binding")
    if not _is_hex(state.get("baseline_ci_receipt_sha256"), (64,)):
        raise GateError("Transaction has no exact baseline CI receipt binding")
    operation = state.get("operation")
    if operation == "install":
        candidate, candidate_exists = _candidate_path(candidate_release, app, allow_absent=True)
        if candidate_exists:
            raise GateError("Install candidate directory must remain absent until the gate is durably closed")
        if state.get("phase") != "quiesce-pending":
            raise GateError("Install transaction is not durably prepared for quiesce")
    elif operation == "rollback":
        candidate, candidate_exists = _candidate_path(candidate_release, app, allow_absent=False)
        if state.get("phase") != "prepared":
            raise GateError("Rollback transaction is not durably prepared for public closure")
    else:
        raise GateError("Release transaction operation is unsupported for public gate closure")
    if old_root is not None and old_root == candidate:
        raise GateError("Current and candidate release roots must differ")
    if not _is_hex(candidate_source_sha, (40, 64)) or not _is_hex(candidate_artifact_sha256, (64,)):
        raise GateError("Candidate source or artifact digest is malformed")
    shared = app / "shared"
    _checked_directory(shared, owner=0)
    if receipt_path.parent != shared or receipt_path.name != ".release-public-gate.json":
        raise GateError("Gate receipt must use the canonical shared receipt path")
    resuming: dict[str, Any] | None = None
    prior_open_digest: str | None = None
    closed_forward: tuple[dict[str, Any], bytes] | None = None
    _set_gate_diagnostic_phase("close_receipt_parse")
    if receipt_path.exists() or receipt_path.is_symlink():
        prior_raw, _prior_stat = _read_regular(receipt_path, expected_owner=0)
        existing = _load_receipt(receipt_path)
        if existing.get("state") == "closing":
            resuming = existing
            prior_open_digest = existing.get("prior_open_receipt_sha256")
        elif operation == "install" and existing.get("state") == "opened":
            if old_root is None or previous_root is None:
                raise GateError("A new install cannot supersede an opened receipt without both release pointers")
            if existing.get("operation") == "install":
                prior_open_digest = _verify_prior_open_for_new_install(
                    app, state, existing, prior_raw, current=old_root, previous=previous_root,
                    transaction_state_sha256=_sha256(state_raw),
                )
            elif existing.get("operation") == "rollback":
                prior_open_digest = _verify_prior_open_rollback_for_new_install(
                    app, state, existing, prior_raw, current=old_root, previous=previous_root
                )
            else:
                raise GateError("Prior opened gate operation cannot be superseded by a new install")
        elif operation == "install" and existing.get("state") == "baseline-restored":
            prior_open_digest = _verify_prior_baseline_restored_for_new_install(
                app, state, existing, prior_raw, current=cast(Path, old_root), previous=previous_root
            )
        elif operation == "rollback" and existing.get("state") == "opened":
            prior_open_digest = _verify_prior_open_install(
                    app, state, existing, prior_raw, current=old_root, previous=previous_root,
                    transaction_state_sha256=_sha256(state_raw),
            )
        elif (operation == "rollback" and existing.get("state") == "closed"
              and existing.get("operation") == "install"):
            closed_forward = (existing, prior_raw)
        elif (operation == "rollback" and existing.get("state") == "closed"
              and existing.get("operation") == "rollback"):
            # The controller may crash after this rollback close is durable
            # but before bind-public-gate-close updates the journal. Reuse the
            # same closed intent only; the later binder checks its complete
            # candidate/baseline/quiesce tuple against the unchanged prepared
            # transaction before any runtime mutation.
            resuming = existing
            prior_open_digest = existing.get("prior_open_receipt_sha256")
        else:
            raise GateError("A public gate receipt already exists; recover it before closing again")
    _set_gate_diagnostic_phase("close_transaction_binding")
    if _pointer_target(app, "current") != old_root or _pointer_target(app, "previous") != previous_root:
        raise GateError("Release pointers do not match the expected pre-quiesce identities")
    target_path, target_source, target_artifact, target_ci_receipt = _transaction_candidate_identity(state)
    if target_path != str(candidate):
        raise GateError("Release transaction candidate path differs")
    if target_source != candidate_source_sha:
        raise GateError("Release transaction candidate source SHA differs")
    if target_artifact != candidate_artifact_sha256:
        raise GateError("Release transaction candidate artifact digest differs")
    if state.get("current_before") != (str(old_root) if old_root else None):
        raise GateError("Release transaction current pointer snapshot differs")
    if state.get("previous_before") != (str(previous_root) if previous_root else None):
        raise GateError("Release transaction previous pointer snapshot differs")
    _candidate_acceptance_receipt(
        app, state, candidate,
        allow_database_binding=(
            state.get("operation") == "rollback"
            and state.get("public_gate_target_release") == str(candidate)
        ),
    )
    if operation == "rollback":
        _verify_staged_candidate(candidate, candidate_source_sha)
        if closed_forward is not None:
            return _handoff_closed_forward_install(
                app, state, state_raw, closed_forward[0], closed_forward[1],
                current=old_root, previous=cast(Path, previous_root),
            )
    _set_gate_diagnostic_phase("active_vhost_validation")
    _check_enabled_link()
    old_config, old_stat = _read_regular(VHOST_AVAILABLE, expected_owner=0)
    if stat.S_IMODE(old_stat.st_mode) & 0o022:
        raise GateError("Active Nginx vhost is writable by group or other")
    maintenance = render_maintenance_config()
    if resuming is not None:
        _verify_bindings(resuming, app, expected_current, expected_previous, candidate)
        if (
            resuming.get("operation") != operation
            or
            resuming.get("candidate_source_sha") != candidate_source_sha
            or resuming.get("candidate_artifact_sha256") != candidate_artifact_sha256
            or resuming.get("baseline_compatibility_receipt_sha256") != state.get("baseline_compatibility_receipt_sha256")
            or resuming.get("baseline_ci_receipt_sha256") != state.get("baseline_ci_receipt_sha256")
            or resuming.get("candidate_ci_receipt_sha256") != target_ci_receipt
            or resuming.get("prior_open_receipt_sha256") != prior_open_digest
            or resuming.get("quiesce_state_sha256") != _sha256(state_raw)
            or resuming.get("maintenance_sha256") != _sha256(maintenance)
        ):
            raise GateError("Interrupted public-gate intent no longer matches the transaction")
        if operation == "rollback" and resuming.get("state") == "closed":
            # A close may have committed immediately before the journal binder
            # ran. Adopt that exact receipt after proving its still-live closed
            # generation; do not replace its immutable receipt or restart Nginx.
            digest = _verify_closed_receipt_is_live(resuming, receipt_path)
            adopted = dict(resuming)
            adopted["receipt_sha256"] = digest
            return adopted
        intent = resuming
        saved_generation_identity = intent.get("nginx_generation_identity")
        if saved_generation_identity is not None:
            generation_identity = _validate_nginx_generation_identity(saved_generation_identity)
            try:
                properties, _digest, master = _nginx_unit_identity(active=True)
            except GateError:
                stopped, stopped_digest, _ = _nginx_unit_identity(active=False)
                if stopped_digest != generation_identity["unit_sha256"]:
                    raise GateError("Dedicated Nginx unit changed during interrupted generation stop")
                _assert_nginx_unit_generation_absent(stopped, generation_identity)
                _assert_public_listeners_absent()
                master = generation_identity["master_pid"]
            else:
                current_identity = _capture_nginx_generation_identity(properties, _digest, master)
                if current_identity != generation_identity:
                    raise GateError("Nginx generation changed after its durable pre-stop identity was recorded")
        else:
            try:
                properties, _digest, master = _nginx_unit_identity(active=True)
                old_workers = _workers(master)
                generation_identity = _capture_nginx_generation_identity(properties, _digest, master)
            except GateError as exc:
                raise GateError("Interrupted close has no durable pre-stop Nginx generation identity") from exc
            if master != intent.get("nginx_master_pid"):
                raise GateError("Legacy closing receipt master differs from the active Nginx generation")
            intent["nginx_generation_identity"] = generation_identity
            _set_gate_diagnostic_phase("close_intent_write")
            _atomic_private_json(receipt_path, intent)
        old_workers = {
            int(worker["pid"]): worker for worker in intent.get("old_workers", [])
            if isinstance(worker, dict) and type(worker.get("pid")) is int
        }
        active_bytes, active_stat = _read_regular(VHOST_AVAILABLE, expected_owner=0)
        active_digest = _sha256(active_bytes)
        if active_digest != intent["maintenance_sha256"]:
            before = intent["vhost_before"]
            if active_digest != before.get("sha256") or (active_stat.st_dev, active_stat.st_ino) != (
                before.get("device"), before.get("inode")
            ):
                raise GateError("Interrupted Nginx gate has unexpected active-vhost drift")
            _set_gate_diagnostic_phase("maintenance_vhost_write")
            _write_vhost_if_unchanged(active_stat, active_digest, maintenance)
    else:
        _set_gate_diagnostic_phase("nginx_generation_inventory")
        _unit_properties, _unit_digest, master = _nginx_unit_identity(active=True)
        old_workers = _workers(master)
        generation_identity = _capture_nginx_generation_identity(_unit_properties, _unit_digest, master)
        intent = {
            "schema_version": RECEIPT_SCHEMA,
            "state": "closing",
            "operation": operation,
            "operation_id": secrets.token_hex(16),
            "app_dir": str(app),
            "current_before": str(old_root) if old_root else None,
            "previous_before": str(previous_root) if previous_root else None,
            "candidate_release": str(candidate),
            "candidate_source_sha": candidate_source_sha,
            "candidate_artifact_sha256": candidate_artifact_sha256,
            "candidate_ci_receipt_sha256": target_ci_receipt,
            "baseline_compatibility_receipt_sha256": state.get("baseline_compatibility_receipt_sha256"),
            "baseline_ci_receipt_sha256": state.get("baseline_ci_receipt_sha256"),
            "prior_open_receipt_sha256": prior_open_digest,
            "quiesce_state_sha256": _sha256(state_raw),
            "vhost_path": str(VHOST_AVAILABLE),
            "vhost_before": {
                "sha256": _sha256(old_config),
                "device": old_stat.st_dev,
                "inode": old_stat.st_ino,
                "mode": stat.S_IMODE(old_stat.st_mode),
                "owner": old_stat.st_uid,
            },
            "gate_snippet_before": _optional_file_identity(PUBLIC_GATE_SNIPPET),
            "maintenance_sha256": _sha256(maintenance),
            "nginx_master_pid": master,
            "old_workers": list(old_workers.values()),
            "nginx_generation_identity": generation_identity,
            "drain_timeout_seconds": drain_timeout_seconds,
            "created_unix_ns": time.time_ns(),
        }
        # Durable intent precedes every on-disk Nginx mutation.
        _set_gate_diagnostic_phase("close_intent_write")
        _atomic_private_json(receipt_path, intent)
        _set_gate_diagnostic_phase("snippet_write")
        _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_CLOSED_BYTES)
        _set_gate_diagnostic_phase("maintenance_vhost_write")
        _write_vhost_if_unchanged(old_stat, _sha256(old_config), maintenance)
    _set_gate_diagnostic_phase("snippet_write")
    _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_CLOSED_BYTES)
    _set_gate_diagnostic_phase("nginx_config_test")
    _run([NGINX_BIN, "-t"], timeout=30)
    _set_gate_diagnostic_phase("maintenance_dump_check")
    _check_config_dump(maintenance=True)
    # Stop the old master generation before starting from the persistent closed
    # config. This closes the respawn window between worker enumeration and reload.
    _set_gate_diagnostic_phase("nginx_generation_replace")
    generation_proof = _replace_nginx_generation_with_closed_config(
        drain_timeout_seconds,
        candidate=candidate_exists,
        expected_master=master,
        pre_stop_identity=generation_identity,
    )
    # Disk parsing is only one part of closure; live probes and exact old-worker
    # exit prove the loaded generation actually denies every tested route.
    _set_gate_diagnostic_phase("closed_generation_verify")
    result = dict(intent)
    result.pop("nginx_generation_identity", None)
    result["state"] = "closed"
    result["closed_unix_ns"] = time.time_ns()
    result["maintenance_vhost_identity"] = _file_identity(VHOST_AVAILABLE)
    intent_bytes, _ = _read_regular(receipt_path, expected_owner=0)
    result["closed_receipt_sha256"] = _sha256(intent_bytes)
    result["gate_snippet_current_identity"] = _file_identity(PUBLIC_GATE_SNIPPET)
    result["nginx_generation_stop_proof"] = generation_proof
    _set_gate_diagnostic_phase("closed_receipt_write")
    _atomic_private_json(receipt_path, result)
    final_receipt, _ = _read_regular(receipt_path, expected_owner=0)
    result["receipt_sha256"] = _sha256(final_receipt)
    return result


def _file_identity(path: Path) -> dict[str, Any]:
    data, info = _read_regular(path, expected_owner=0)
    return {
        "sha256": _sha256(data),
        "mode": stat.S_IMODE(info.st_mode),
        "owner": info.st_uid,
    }


def _optional_file_identity(path: Path) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    return _file_identity(path)


def verify_closed(
    *,
    app_dir: Path,
    expected_current: str,
    expected_previous: str,
    candidate_release: Path,
    transaction_state_path: Path,
    receipt_path: Path,
) -> dict[str, Any]:
    _set_gate_diagnostic_phase("verify_closed_precondition")
    receipt = _load_receipt(receipt_path)
    app = _checked_absolute_directory(app_dir)
    state, _ = _transaction_state(transaction_state_path, app)
    reclose_marker = _resume_reclose_marker(receipt_path, receipt, 120)
    phase = state.get("phase")
    operation = state.get("operation")
    allowed_phases = {
        "install": {"quiesce-pending", "staged", "nginx-pending"},
        "rollback": {
            "prepared", "venv-transitioned", "current-switched", "pointers-switched",
            "rollback-runtime-pending", "rollback-cache-purged", "services-restarted",
            "rollback-runtime-applied",
        },
    }
    if operation not in allowed_phases or phase not in allowed_phases[operation]:
        raise GateError("Release transaction phase is not permitted for public gate verification")
    candidate, candidate_exists = _candidate_path(
        candidate_release,
        app,
        allow_absent=(operation == "install" and phase == "quiesce-pending"),
    )
    if operation == "install" and phase == "quiesce-pending" and candidate_exists:
        raise GateError("Candidate appeared before the pre-quiesce closed-gate proof")
    if operation == "rollback" or phase in {"staged", "nginx-pending"}:
        _verify_staged_candidate(candidate, receipt.get("candidate_source_sha", ""))
    if phase in {"nginx-pending", "services-restarted"}:
        _validate_stage_receipt_for_transaction(
            app,
            candidate,
            state,
            receipt,
            gate_closed=True,
            require_transaction_digest=True,
        )
    rollback_pre_switch = operation == "rollback" and phase == "prepared"
    rollback_venv_transitioned = operation == "rollback" and phase == "venv-transitioned"
    rollback_current_switched = operation == "rollback" and phase == "current-switched"
    rollback_post_switch = operation == "rollback" and phase in {
        "pointers-switched", "rollback-runtime-pending", "rollback-cache-purged",
        "services-restarted", "rollback-runtime-applied",
    }
    _verify_bindings(
        receipt,
        app_dir,
        expected_current,
        expected_previous,
        candidate_release,
        check_pointers=operation != "rollback",
    )
    if rollback_pre_switch:
        if (_pointer_target(app, "current") != Path(cast(str, receipt.get("current_before")))
                or _pointer_target(app, "previous") != Path(cast(str, receipt.get("previous_before")))):
            raise GateError("Pre-switch rollback pointers changed before public recovery")
    elif rollback_venv_transitioned:
        if (_pointer_target(app, "current") not in {
                Path(cast(str, receipt.get("current_before"))),
                Path(cast(str, receipt.get("candidate_release"))),
            }
                or _pointer_target(app, "previous") != Path(cast(str, receipt.get("previous_before")))):
            raise GateError("Venv-transition rollback pointers are not an exact adjacent state")
    elif rollback_current_switched:
        if (_pointer_target(app, "current") != Path(cast(str, receipt.get("candidate_release")))
                or _pointer_target(app, "previous") not in {
                    Path(cast(str, receipt.get("previous_before"))),
                    Path(cast(str, receipt.get("current_before"))),
                }):
            raise GateError("Intermediate rollback pointers do not match current-switched phase")
    elif rollback_post_switch:
        _verify_post_switch_pointers(app, receipt)
    if receipt.get("state") != "closed" and not (
        receipt.get("state") == "opened" and reclose_marker is not None and reclose_marker.get("state") == "closed"
    ):
        raise GateError("Public origin gate is not durably closed")
    gate_bytes, gate_info = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
    if gate_bytes != PUBLIC_GATE_CLOSED_BYTES or stat.S_IMODE(gate_info.st_mode) != 0o644:
        raise GateError("Independent public gate snippet is not durably closed")
    if receipt.get("maintenance_sha256") != _sha256(render_maintenance_config()):
        raise GateError("Maintenance configuration digest does not match the approved renderer")
    expected_vhost_identity = (
        reclose_marker.get("maintenance_vhost_identity")
        if reclose_marker is not None and reclose_marker.get("state") == "closed"
        else receipt.get("maintenance_vhost_identity")
    )
    if expected_vhost_identity != _file_identity(VHOST_AVAILABLE):
        raise GateError("Maintenance vhost identity drifted after closure")
    active_vhost, _active_vhost_info = _read_regular(VHOST_AVAILABLE, expected_owner=0)
    closed_candidate_config = False
    if active_vhost != render_maintenance_config():
        # A failed forward P install can leave its exact candidate vhost
        # installed behind the already-closed snippet. During the typed
        # rollback's prepared phase, accept that topology only when the
        # rollback receipt, archived forward CLOSED receipt, forward journal,
        # candidate acceptance and installed C-rendered files all agree.
        closed_candidate_config = _verified_closed_forward_candidate(app, state, receipt)
    _check_enabled_link()
    _set_gate_diagnostic_phase("verify_closed_generation")
    _run([NGINX_BIN, "-t"], timeout=30)
    _check_config_dump(maintenance=True, candidate=closed_candidate_config)
    proof = (
        reclose_marker["generation_stop_proof"]
        if reclose_marker is not None and reclose_marker.get("state") == "closed"
        else receipt["nginx_generation_stop_proof"]
    )
    _unit_properties, unit_digest, master = _nginx_unit_identity(active=True)
    if (unit_digest != proof.get("unit_sha256") or master != proof.get("new_master_pid")
            or master == proof.get("old_master_pid")):
        raise GateError("Closed Nginx generation identity changed after closure")
    expected_snippet_identity = (
        reclose_marker.get("gate_snippet_current_identity")
        if reclose_marker is not None and reclose_marker.get("state") == "closed"
        else receipt.get("gate_snippet_current_identity")
    )
    if expected_snippet_identity != _file_identity(PUBLIC_GATE_SNIPPET):
        raise GateError("Closed public gate snippet identity drifted")
    _local_probes()
    receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
    transaction_receipt_digest = (
        reclose_marker.get("transaction_gate_receipt_sha256")
        if reclose_marker is not None else _sha256(receipt_raw)
    )
    _validate_transaction_gate_binding(state, receipt, cast(str, transaction_receipt_digest), phase=phase)
    return receipt


def _read_bound_host_proof(
    app: Path, proof_name: str, proof_digest: str, operation_id: str, kind: str,
) -> bytes:
    """Resolve a host proof only by its persisted digest and operation identity."""
    module_path = Path(__file__).resolve().with_name("platform_candidate_acceptance_receipt.py")
    try:
        resolver = runpy.run_path(str(module_path))["read_bound_host_proof"]
        return resolver(
            app / "shared", proof_name=proof_name, proof_sha256=proof_digest,
            operation_id=operation_id, kind=kind,
        )
    except Exception as exc:
        if isinstance(exc, GateError):
            raise
        raise GateError("Exact archived host proof is unavailable or invalid") from exc


def _candidate_unit_config_sha(
    app_dir: Path, *, stable_policy: bool | str = False,
    expected_release: Path | None = None,
) -> str:
    systemd_state = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")))
    return systemd_state["candidate_unit_config_digest"](
        app_dir, stable_policy=stable_policy, expected_release=expected_release,
    )


def _unit_config_policy_argument(policy: object) -> bool | str:
    """Keep v1's bool API while allowing the explicit v2 source projection."""
    if policy is None:
        return False
    if policy == "stable-config-v1":
        return True
    if policy == "stable-config-v2":
        return policy
    raise GateError("Candidate unit configuration policy is unsupported")


def _validate_candidate_host_proof_contract(
    proof: object,
    *,
    allow_legacy_prior_open: bool = False,
) -> dict[str, Any] | None:
    """Validate the versioned proof envelope; legacy is read-only historical authority."""
    if not isinstance(proof, dict) or type(proof.get("schema_version")) is not int:
        raise GateError("Candidate host proof schema is malformed")
    if proof.get("kind") != "platform-candidate-host-gate" or proof.get("status") != "passed":
        raise GateError("Candidate host proof is not a persisted PASS")
    checks = proof.get("checks")
    if not isinstance(checks, dict):
        raise GateError("Candidate host proof check set is malformed")

    if proof["schema_version"] == 1:
        if (
            not allow_legacy_prior_open
            or set(proof) != HOST_PROOF_V1_FIELDS
            or set(checks) != set(LEGACY_REQUIRED_HOST_CHECKS)
            or any(value is not True for value in checks.values())
        ):
            raise GateError("Legacy candidate host proof is not valid for this operation")
        return None

    if proof["schema_version"] == 2 and set(proof) == HOST_PROOF_V2_FIELDS:
        proof_fields = HOST_PROOF_V2_FIELDS
    elif proof["schema_version"] == 3 and set(proof) == HOST_PROOF_V3_FIELDS:
        proof_fields = HOST_PROOF_V3_FIELDS
    else:
        raise GateError("Candidate host proof contains missing or unexpected fields")
    if set(checks) != set(REQUIRED_HOST_CHECKS) or any(value is not True for value in checks.values()):
        raise GateError("Candidate host proof check set is incomplete, unknown or failed")
    if proof_fields is HOST_PROOF_V3_FIELDS and proof.get("candidate_unit_config_policy") not in SUPPORTED_UNIT_CONFIG_POLICIES:
        raise GateError("Candidate host proof unit configuration policy is unsupported")

    preopen = proof.get("preopen_deploy_smoke")
    if not isinstance(preopen, dict) or set(preopen) != {
        "schema_version", "kind", "status", "operation_id", "candidate_release",
        "candidate_source_sha", "candidate_artifact_sha256", "candidate_ci_receipt_sha256",
        "expected_csp_mode", "check_set_version", "check_ids", "checks", "result_sha256",
        "private_edge",
    }:
        raise GateError("Candidate pre-open deploy-smoke receipt is missing or malformed")
    if (
        type(preopen.get("schema_version")) is not int
        or preopen.get("schema_version") != PREOPEN_DEPLOY_SMOKE_SCHEMA
        or preopen.get("kind") != "platform-candidate-preopen-deploy-smoke"
        or preopen.get("status") != "passed"
        or not isinstance(preopen.get("operation_id"), str)
        or re.fullmatch(r"[0-9a-f]{32}", preopen["operation_id"]) is None
        or not isinstance(preopen.get("candidate_release"), str)
        or not Path(preopen["candidate_release"]).is_absolute()
        or not _is_hex(preopen.get("candidate_source_sha"), (40,))
        or not _is_hex(preopen.get("candidate_artifact_sha256"), (64,))
        or not _is_hex(preopen.get("candidate_ci_receipt_sha256"), (64,))
        or preopen.get("expected_csp_mode") != "enforce"
        or type(preopen.get("check_set_version")) is not int
        or preopen.get("check_set_version") != PREOPEN_DEPLOY_SMOKE_CHECK_SET_VERSION
        or not isinstance(preopen.get("check_ids"), list)
        or preopen.get("check_ids") != list(PREOPEN_DEPLOY_SMOKE_CHECKS)
        or not _is_hex(preopen.get("result_sha256"), (64,))
    ):
        raise GateError("Candidate pre-open deploy-smoke source or mode binding differs")
    preopen_checks = preopen.get("checks")
    if (
        not isinstance(preopen_checks, dict)
        or set(preopen_checks) != set(PREOPEN_DEPLOY_SMOKE_CHECKS)
        or any(value is not True for value in preopen_checks.values())
    ):
        raise GateError("Candidate pre-open deploy-smoke check set is incomplete or failed")
    private_edge = preopen.get("private_edge")
    if not isinstance(private_edge, dict) or set(private_edge) != {
        "scheme", "host", "connect_address", "port", "tls_server_name",
        "certificate_sha256", "readiness_policy_sha256",
    }:
        raise GateError("Candidate pre-open private-edge binding is malformed")
    if (
        private_edge.get("scheme") != "https"
        or private_edge.get("host") != "old-sparky.com"
        or private_edge.get("connect_address") != "127.0.0.1"
        or type(private_edge.get("port")) is not int
        or private_edge.get("port") != 8443
        or private_edge.get("tls_server_name") != "old-sparky.com"
        or not _is_hex(private_edge.get("certificate_sha256"), (64,))
        or not _is_hex(private_edge.get("readiness_policy_sha256"), (64,))
    ):
        raise GateError("Candidate pre-open private-edge target is not the pinned loopback endpoint")
    if proof.get("preopen_deploy_smoke_sha256") != _sha256(_json_bytes(preopen)):
        raise GateError("Candidate host proof does not bind the exact pre-open deploy-smoke receipt")
    return preopen


def _validate_preopen_deploy_smoke_binding(
    preopen: dict[str, Any],
    receipt: dict[str, Any],
    candidate: Path,
    rendered_vhost: bytes,
) -> None:
    if (
        preopen.get("operation_id") != receipt.get("operation_id")
        or preopen.get("candidate_release") != str(candidate)
        or preopen.get("candidate_source_sha") != receipt.get("candidate_source_sha")
        or preopen.get("candidate_artifact_sha256") != receipt.get("candidate_artifact_sha256")
        or preopen.get("candidate_ci_receipt_sha256") != receipt.get("candidate_ci_receipt_sha256")
    ):
        raise GateError("Candidate pre-open deploy-smoke source binding differs")
    private_edge = preopen["private_edge"]
    try:
        certificate_digest = _sha256(_origin_certificate_der())
        readiness_policy_digest = _candidate_readiness_access_policy_digest(rendered_vhost)
    except Exception as exc:
        raise GateError("Candidate private-edge certificate or readiness policy cannot be revalidated") from exc
    if (
        private_edge.get("certificate_sha256") != certificate_digest
        or private_edge.get("readiness_policy_sha256") != readiness_policy_digest
    ):
        raise GateError("Candidate pre-open certificate or rendered readiness policy binding differs")


def _validate_host_proof(
    proof: dict[str, Any],
    proof_raw: bytes,
    state: dict[str, Any],
    receipt: dict[str, Any],
    receipt_digest: str,
    stage: dict[str, Any],
    stage_digest: str,
    candidate: Path,
) -> None:
    preopen = _validate_candidate_host_proof_contract(proof)
    if preopen is None:
        raise GateError("New candidate open requires a schema-2 host proof")
    fields = {
        "operation_id": receipt.get("operation_id"),
        "gate_receipt_sha256": receipt_digest,
        "candidate_release": str(candidate),
        "candidate_source_sha": receipt.get("candidate_source_sha"),
        "candidate_artifact_sha256": receipt.get("candidate_artifact_sha256"),
        "candidate_ci_receipt_sha256": receipt.get("candidate_ci_receipt_sha256"),
        "current_before": receipt.get("current_before"),
        "previous_before": receipt.get("previous_before"),
        "public_gate_stage_receipt_sha256": stage_digest,
        "candidate_vhost_sha256": stage.get("candidate_vhost_sha256"),
        "candidate_source_vhost_sha256": stage.get("candidate_source_vhost_sha256"),
        "candidate_renderer_sha256": stage.get("candidate_renderer_sha256"),
        "candidate_nginx_dependencies_sha256": stage.get("candidate_nginx_dependencies_sha256"),
        "candidate_static_sha256": stage.get("candidate_static_sha256"),
        "public_listener_inventory_sha256": stage.get("public_listener_inventory_sha256"),
        "baseline_compatibility_receipt_sha256": receipt.get("baseline_compatibility_receipt_sha256"),
        "baseline_ci_receipt_sha256": receipt.get("baseline_ci_receipt_sha256"),
    }
    for field, expected in fields.items():
        if proof.get(field) != expected:
            raise GateError(f"Candidate host proof {field} binding differs")

    try:
        _vhost_sha, _dependencies_sha, rendered_vhost, _source_sha, _renderer_sha = _candidate_config_inputs(candidate)
        _validate_preopen_deploy_smoke_binding(preopen, receipt, candidate, rendered_vhost)
    except Exception as exc:
        raise GateError("Candidate private-edge certificate or readiness policy cannot be revalidated") from exc
    unit_config_digest = proof.get("candidate_unit_config_sha256")
    if not _is_hex(unit_config_digest, (64,)):
        raise GateError("Candidate host proof service configuration digest is malformed")
    unit_policy = proof.get("candidate_unit_config_policy")
    stable_policy = unit_policy in SUPPORTED_UNIT_CONFIG_POLICIES
    if stable_policy != (stage.get("candidate_unit_config_policy") in SUPPORTED_UNIT_CONFIG_POLICIES) or (
        stable_policy and stage.get("candidate_unit_config_policy") != unit_policy
    ):
        raise GateError("Candidate host proof unit configuration policy differs from its stage")
    try:
        current_unit_config_digest = _candidate_unit_config_sha(
            Path(str(state["app_dir"])), stable_policy=_unit_config_policy_argument(unit_policy),
            expected_release=candidate if unit_policy == "stable-config-v2" else None,
        )
        if stable_policy:
            systemd_state = runpy.run_path(
                str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")),
            )
            systemd_state["validate_candidate_unit_runtime_state"]()
    except Exception as exc:
        raise GateError("Final systemd service configuration cannot be revalidated") from exc
    if current_unit_config_digest != unit_config_digest:
        raise GateError("Final systemd service configuration changed after host smoke")
    proof_digest = _sha256(proof_raw)
    if state.get("candidate_host_receipt_sha256") != proof_digest:
        raise GateError("Release transaction does not bind the exact candidate host proof")
    if state.get("public_gate_operation_id") != receipt.get("operation_id"):
        raise GateError("Release transaction gate operation binding differs")
    if state.get("operation") != receipt.get("operation"):
        raise GateError("Release transaction operation differs from the closed gate receipt")
    if state.get("public_gate_receipt_sha256") != receipt_digest:
        raise GateError("Release transaction gate receipt digest differs")
    if state.get("public_gate_quiesce_sha256") != receipt.get("quiesce_state_sha256"):
        raise GateError("Release transaction quiesce-state digest differs")
    if state.get("public_gate_stage_receipt_sha256") != stage_digest:
        raise GateError("Release transaction does not bind the exact public-gate stage receipt")
    if stage.get("closed_receipt_sha256") != receipt_digest:
        raise GateError("Stage receipt does not bind the exact closed gate receipt")
    target_path, target_source, target_artifact, target_ci_receipt = _transaction_candidate_identity(state)
    if str(target_path) != receipt.get("candidate_release"):
        raise GateError("Release transaction candidate path binding differs")
    if target_source != receipt.get("candidate_source_sha"):
        raise GateError("Release transaction candidate source SHA binding differs")
    if target_artifact != receipt.get("candidate_artifact_sha256"):
        raise GateError("Release transaction candidate artifact digest binding differs")
    if target_ci_receipt != receipt.get("candidate_ci_receipt_sha256"):
        raise GateError("Release transaction candidate acceptance digest binding differs")
    if state.get("current_before") != receipt.get("current_before"):
        raise GateError("Release transaction current pointer snapshot differs")
    if state.get("previous_before") != receipt.get("previous_before"):
        raise GateError("Release transaction previous pointer snapshot differs")


def _restore_gate_closed_after_open_failure(
    timeout: int, receipt_path: Path, receipt: dict[str, Any],
) -> dict[str, Any]:
    """Re-establish closure after recording a replayable intent outside the gate receipt."""
    marker_path = _reclose_marker_path(receipt)
    receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
    marker = _load_reclose_marker(marker_path, receipt=receipt, receipt_raw=receipt_raw)
    if marker is not None and marker.get("state") in {"emergency-stopping", "failed-closed"}:
        raise GateError("Nginx emergency-stop marker forbids reactivation")
    pre_stop_identity: dict[str, Any] | None = None
    if marker is not None and marker.get("state") == "reclosing":
        old_master = cast(int, marker["old_master_pid"])
        stored_identity = marker.get("pre_stop_identity")
        if stored_identity is not None:
            pre_stop_identity = _validate_nginx_generation_identity(stored_identity)
            if pre_stop_identity["master_pid"] != old_master:
                raise GateError("Nginx reclose marker master identity differs from its cgroup proof")
    if pre_stop_identity is None:
        properties, unit_digest, old_master = _nginx_unit_identity(active=True)
        pre_stop_identity = _capture_nginx_generation_identity(properties, unit_digest, old_master)
    _persist_reclose_marker(
        marker_path, receipt, receipt_raw, state="reclosing", old_master_pid=old_master,
        pre_stop_identity=pre_stop_identity,
    )
    _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_CLOSED_BYTES)
    _run([NGINX_BIN, "-t"], timeout=30)
    _check_config_dump(maintenance=True, candidate=True)
    proof = _replace_nginx_generation_with_closed_config(
        timeout, candidate=True, expected_master=old_master,
        pre_stop_identity=pre_stop_identity,
    )
    _persist_reclose_marker(marker_path, receipt, receipt_raw, state="closed", generation_proof=proof)
    return proof


def _systemd_properties(unit: str) -> dict[str, str]:
    result = _run(
        [
            SYSTEMCTL_BIN,
            "show",
            unit,
            "--no-pager",
            "--property=LoadState,ActiveState,SubState,MainPID,FragmentPath,DropInPaths,User,Group,ControlGroup",
        ],
        timeout=10,
    )
    properties: dict[str, str] = {}
    for line in result.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            properties[key] = value
    return properties


def _nginx_unit_identity(*, active: bool) -> tuple[dict[str, str], str, int]:
    unit_data, unit_stat = _read_regular(NGINX_UNIT_PATH, expected_owner=0)
    if stat.S_IMODE(unit_stat.st_mode) != 0o644 or unit_stat.st_nlink != 1:
        raise GateError("Dedicated Nginx unit file identity is unsafe")
    required_lines = {
        "Type=forking",
        "PIDFile=/run/nginx.pid",
        "ExecStartPre=/usr/sbin/nginx -t -q -g 'daemon on; master_process on;'",
        "ExecStart=/usr/sbin/nginx -g 'daemon on; master_process on;'",
        "ExecReload=/usr/sbin/nginx -g 'daemon on; master_process on;' -s reload",
        "ExecStop=-/sbin/start-stop-daemon --quiet --stop --retry QUIT/5 --pidfile /run/nginx.pid",
        "KillMode=mixed",
    }
    if not required_lines.issubset(set(unit_data.decode("utf-8", errors="strict").splitlines())):
        raise GateError("Dedicated Nginx unit commands differ from the reviewed platform edge")
    properties = _systemd_properties("nginx.service")
    if (
        properties.get("LoadState") != "loaded"
        or properties.get("FragmentPath") != str(NGINX_UNIT_PATH)
        or properties.get("DropInPaths") not in ("", "-", "[]")
        or properties.get("User") not in ("", "root")
        or properties.get("Group") not in ("", "root")
    ):
        raise GateError("Nginx systemd unit is not the dedicated platform edge unit")
    if active:
        if properties.get("ActiveState") != "active" or properties.get("SubState") != "running":
            raise GateError("Nginx systemd edge is not active before emergency stop")
        try:
            main_pid = int(properties.get("MainPID", "0"))
        except ValueError as exc:
            raise GateError("Nginx systemd master identity is malformed") from exc
        if main_pid != _master_pid():
            raise GateError("Nginx systemd master identity differs from the active config process")
    else:
        if properties.get("ActiveState") != "inactive" or properties.get("SubState") != "dead":
            raise GateError("Nginx systemd edge did not reach the inactive state")
        if properties.get("MainPID") not in ("0", ""):
            raise GateError("Nginx systemd still reports a live master process")
        main_pid = 0
    return properties, _sha256(unit_data), main_pid


def _assert_public_listeners_absent() -> None:
    for path in (PROC_NET_TCP, PROC_NET_TCP6):
        try:
            lines = path.read_text(encoding="ascii").splitlines()[1:]
        except OSError as exc:
            raise GateError("Cannot verify public origin listeners after Nginx stop") from exc
        for line in lines:
            columns = line.split()
            if len(columns) < 4 or columns[3] != "0A":
                continue
            try:
                port = int(columns[1].rsplit(":", 1)[1], 16)
            except (IndexError, ValueError) as exc:
                raise GateError("Kernel TCP listener inventory is malformed") from exc
            if port in (80, 443, 8443):
                raise GateError("An origin listener remains after emergency Nginx stop")


def _assert_nginx_unit_generation_absent(
    properties: dict[str, str], identity: dict[str, Any],
) -> None:
    identity = _validate_nginx_generation_identity(identity)
    control_group = properties.get("ControlGroup")
    if control_group not in ("", identity["control_group"]):
        raise GateError("Stopped Nginx unit changed its dedicated control group")
    if _cgroup2_root_identity() != (identity["root_device"], identity["root_inode"]):
        raise GateError("Nginx cgroup v2 mount changed during generation stop")
    root = CGROUP_ROOT
    system_slice = root / "system.slice"
    try:
        slice_info = system_slice.lstat()
    except OSError as exc:
        raise GateError("Stopped Nginx system.slice identity is unavailable") from exc
    if (stat.S_ISLNK(slice_info.st_mode)
            or (slice_info.st_dev, slice_info.st_ino) != (identity["slice_device"], identity["slice_inode"])):
        raise GateError("Stopped Nginx system.slice identity changed")
    group = system_slice / "nginx.service"
    try:
        group_info = group.lstat()
    except FileNotFoundError:
        group_info = None
    except OSError as exc:
        raise GateError("Cannot verify the stopped Nginx cgroup path") from exc
    if group_info is not None:
        if (stat.S_ISLNK(group_info.st_mode) or not stat.S_ISDIR(group_info.st_mode)
                or (group_info.st_dev, group_info.st_ino) !=
                (identity["group_device"], identity["group_inode"])):
            raise GateError("Stopped Nginx cgroup identity changed")
        if _read_cgroup_generation_members(group):
            raise GateError("An Nginx unit process remains after stop")
    for process in identity["processes"]:
        current = _process_identity(process["pid"])
        if current is not None and current[0] == process["start_time"] and current[1] != "Z":
            raise GateError("A recorded Nginx generation process remains after stop")


def _replace_nginx_generation_with_closed_config(
    timeout: int, *, candidate: bool, expected_master: int | None = None,
    pre_stop_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stop the complete edge generation, prove absence, then start closed config."""
    try:
        properties, unit_digest, old_master = _nginx_unit_identity(active=True)
    except GateError:
        if pre_stop_identity is None:
            raise GateError("Inactive Nginx cannot be resumed without a persisted pre-stop generation proof")
        stopped, unit_digest, _ = _nginx_unit_identity(active=False)
        pre_stop_identity = _validate_nginx_generation_identity(pre_stop_identity)
        old_master = pre_stop_identity["master_pid"]
        if expected_master is not None and old_master != expected_master:
            raise GateError("Persisted Nginx generation proof differs from the expected master")
        if unit_digest != pre_stop_identity["unit_sha256"]:
            raise GateError("Dedicated Nginx unit changed during interrupted generation stop")
        _assert_nginx_unit_generation_absent(stopped, pre_stop_identity)
        _assert_public_listeners_absent()
    else:
        if expected_master is not None and old_master != expected_master:
            raise GateError("Nginx master generation changed before maintenance closure")
        current_identity = _capture_nginx_generation_identity(properties, unit_digest, old_master)
        if pre_stop_identity is not None and current_identity != _validate_nginx_generation_identity(pre_stop_identity):
            raise GateError("Nginx generation changed after its pre-stop identity was captured")
        pre_stop_identity = current_identity
        _set_gate_diagnostic_phase("nginx_generation_replace")
        _run([SYSTEMCTL_BIN, "stop", "nginx.service"], timeout=timeout)
        stopped, stopped_digest, _ = _nginx_unit_identity(active=False)
        if stopped_digest != unit_digest:
            raise GateError("Dedicated Nginx unit changed during maintenance closure")
        _assert_nginx_unit_generation_absent(stopped, pre_stop_identity)
        _assert_public_listeners_absent()
    _set_gate_diagnostic_phase("nginx_config_test")
    _run([NGINX_BIN, "-t"], timeout=30)
    _set_gate_diagnostic_phase("maintenance_dump_check")
    _check_config_dump(maintenance=True, candidate=candidate)
    stopped, stopped_digest, _ = _nginx_unit_identity(active=False)
    if stopped_digest != unit_digest:
        raise GateError("Dedicated Nginx unit changed before closed-generation start")
    _assert_nginx_unit_generation_absent(stopped, pre_stop_identity)
    _assert_public_listeners_absent()
    _set_gate_diagnostic_phase("nginx_generation_replace")
    _run([SYSTEMCTL_BIN, "start", "nginx.service"], timeout=timeout)
    _set_gate_diagnostic_phase("closed_generation_verify")
    _wait_for_active_closed_nginx(unit_digest, timeout)
    _local_probes()
    return {
        "unit": "nginx.service",
        "unit_sha256": unit_digest,
        "old_master_pid": old_master,
        "stopped_control_group": pre_stop_identity["control_group"],
        "generation_absent": True,
        "listeners_absent": [80, 443, 8443],
        "new_master_pid": _master_pid(),
        "verified_unix_ns": time.time_ns(),
    }


def _reclose_marker_path(receipt: dict[str, Any]) -> Path:
    app = Path(cast(str, receipt.get("app_dir")))
    return app / "shared" / RECLOSE_MARKER_NAME


def _load_reclose_marker(path: Path, *, receipt: dict[str, Any], receipt_raw: bytes) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    raw, info = _read_regular(path, expected_owner=0)
    if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise GateError("Nginx reclose marker permissions are unsafe")
    try:
        marker = json.loads(raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Nginx reclose marker is malformed") from exc
    base_fields = {
        "schema_version", "kind", "state", "operation_id", "gate_receipt_sha256",
        "closed_receipt_sha256", "transaction_gate_receipt_sha256", "requested_unix_ns",
    }
    state_fields = {
        "reclosing": {"old_master_pid"},
        "closed": {"generation_stop_proof", "maintenance_vhost_identity", "gate_snippet_current_identity", "closed_unix_ns"},
        "emergency-stopping": {"emergency_stop_requested_unix_ns"},
        "failed-closed": {"emergency_stop_requested_unix_ns", "emergency_stop_proof", "closed_unix_ns"},
    }
    if not isinstance(marker, dict) or marker.get("state") not in state_fields:
        raise GateError("Nginx reclose marker state is unsupported")
    expected_keys = base_fields | state_fields[marker["state"]]
    marker_schema = marker.get("schema_version")
    marker_v2_fields = {
        "reclosing": {"old_master_pid", "pre_stop_identity"},
        "emergency-stopping": {"emergency_stop_requested_unix_ns", "pre_stop_identity"},
        "failed-closed": {
            "emergency_stop_requested_unix_ns", "emergency_stop_proof", "closed_unix_ns",
            "pre_stop_identity",
        },
    }
    if marker_schema == 2 and marker.get("state") in marker_v2_fields:
        expected_keys = base_fields | marker_v2_fields[marker["state"]]
    if (set(marker) != expected_keys or marker_schema not in {1, 2}
            or marker.get("kind") != "platform-nginx-reclose-marker"
            or marker.get("operation_id") != receipt.get("operation_id")
            or marker.get("closed_receipt_sha256") != receipt.get("closed_receipt_sha256")
            or not _is_hex(marker.get("gate_receipt_sha256"), (64,))
            or not _is_hex(marker.get("transaction_gate_receipt_sha256"), (64,))
            or type(marker.get("requested_unix_ns")) is not int):
        raise GateError("Nginx reclose marker does not bind the exact gate operation")
    if marker["state"] == "reclosing" and (
        type(marker.get("old_master_pid")) is not int or marker.get("old_master_pid", 0) <= 1
    ):
        raise GateError("Nginx reclose intent has no exact serving master identity")
    if marker_schema == 2 and marker["state"] == "reclosing":
        identity = _validate_nginx_generation_identity(marker.get("pre_stop_identity"))
        if identity["master_pid"] != marker["old_master_pid"]:
            raise GateError("Nginx reclose intent does not bind its exact master cgroup")
    if marker_schema == 2 and marker["state"] in {"emergency-stopping", "failed-closed"}:
        _validate_nginx_generation_identity(marker.get("pre_stop_identity"))
    receipt_digest = _sha256(receipt_raw)
    # Once the open receipt was committed, its immutable closed-state digest
    # still links the marker to the same gate even though receipt bytes changed.
    if marker.get("gate_receipt_sha256") != receipt_digest and not (
        receipt.get("state") in {"opened", "baseline-restored"}
        and marker.get("state") == "closed"
        and receipt.get("closed_receipt_sha256") == marker.get("closed_receipt_sha256")
    ):
        raise GateError("Nginx reclose marker receipt digest differs")
    if marker["state"] == "closed":
        proof = marker.get("generation_stop_proof")
        if not isinstance(proof, dict) or set(proof) != {
            "unit", "unit_sha256", "old_master_pid", "stopped_control_group", "generation_absent",
            "listeners_absent", "new_master_pid", "verified_unix_ns",
        }:
            raise GateError("Nginx reclose generation proof is malformed")
        if (proof.get("unit") != "nginx.service" or not _is_hex(proof.get("unit_sha256"), (64,))
                or type(proof.get("old_master_pid")) is not int or proof.get("old_master_pid", 0) <= 1
                or proof.get("stopped_control_group") != "/system.slice/nginx.service"
                or proof.get("generation_absent") is not True or proof.get("listeners_absent") != [80, 443, 8443]
                or type(proof.get("new_master_pid")) is not int or proof.get("new_master_pid", 0) <= 1
                or proof.get("old_master_pid") == proof.get("new_master_pid")):
            raise GateError("Nginx reclose generation proof is invalid")
    return marker


def _persist_reclose_marker(
    path: Path, receipt: dict[str, Any], receipt_raw: bytes, *, state: str,
    generation_proof: dict[str, Any] | None = None, old_master_pid: int | None = None,
    pre_stop_identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    app = Path(cast(str, receipt.get("app_dir")))
    transaction_path = app / "shared" / ".release-operation.json"
    transaction, _transaction_raw = _transaction_state(transaction_path, app)
    if transaction.get("public_gate_operation_id") != receipt.get("operation_id"):
        raise GateError("Reclose marker transaction operation binding differs")
    transaction_gate_digest = transaction.get("public_gate_receipt_sha256")
    if not _is_hex(transaction_gate_digest, (64,)):
        raise GateError("Reclose marker has no typed transaction gate binding")
    marker: dict[str, Any] = {
        "schema_version": 2,
        "kind": "platform-nginx-reclose-marker",
        "state": state,
        "operation_id": receipt["operation_id"],
        "gate_receipt_sha256": _sha256(receipt_raw),
        "closed_receipt_sha256": _closed_receipt_digest(receipt, path.parent / ".release-public-gate.json"),
        "transaction_gate_receipt_sha256": transaction_gate_digest,
        "requested_unix_ns": time.time_ns(),
    }
    if state == "closed":
        if generation_proof is None:
            raise GateError("Nginx closed reclose marker requires its generation proof")
        marker.update({
            "generation_stop_proof": generation_proof,
            "maintenance_vhost_identity": _file_identity(VHOST_AVAILABLE),
            "gate_snippet_current_identity": _file_identity(PUBLIC_GATE_SNIPPET),
            "closed_unix_ns": time.time_ns(),
        })
    elif state == "reclosing":
        if type(old_master_pid) is not int or old_master_pid <= 1:
            raise GateError("Nginx reclose intent requires the serving master PID")
        if pre_stop_identity is None:
            raise GateError("Nginx reclose intent requires its pre-stop cgroup identity")
        pre_stop_identity = _validate_nginx_generation_identity(pre_stop_identity)
        if pre_stop_identity["master_pid"] != old_master_pid:
            raise GateError("Nginx reclose intent master differs from its cgroup identity")
        marker["old_master_pid"] = old_master_pid
        marker["pre_stop_identity"] = pre_stop_identity
    elif state == "emergency-stopping":
        if pre_stop_identity is None:
            raise GateError("Emergency-stop intent requires its pre-stop cgroup identity")
        marker["pre_stop_identity"] = _validate_nginx_generation_identity(pre_stop_identity)
        marker["emergency_stop_requested_unix_ns"] = time.time_ns()
    _atomic_private_json(path, marker)
    return marker


def _clear_reclose_marker(receipt_path: Path, receipt: dict[str, Any]) -> None:
    marker_path = _reclose_marker_path(receipt)
    if not os.path.lexists(marker_path):
        return
    receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
    marker = _load_reclose_marker(marker_path, receipt=receipt, receipt_raw=receipt_raw)
    if marker is None or marker.get("state") != "closed":
        raise GateError("Only a verified closed reclose marker may be cleared after opening")
    marker_path.unlink()
    _fsync_directory(marker_path.parent)


def _resume_reclose_marker(receipt_path: Path, receipt: dict[str, Any], timeout: int) -> dict[str, Any] | None:
    marker_path = _reclose_marker_path(receipt)
    receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
    marker = _load_reclose_marker(marker_path, receipt=receipt, receipt_raw=receipt_raw)
    if marker is None:
        return None
    app = Path(cast(str, receipt["app_dir"]))
    transaction, _ = _transaction_state(app / "shared" / ".release-operation.json", app)
    if (transaction.get("public_gate_operation_id") != marker.get("operation_id")
            or transaction.get("public_gate_receipt_sha256") != marker.get("transaction_gate_receipt_sha256")):
        raise GateError("Nginx reclose marker differs from the typed transaction binding")
    if marker.get("state") in {"emergency-stopping", "failed-closed"}:
        _emergency_stop_nginx(receipt_path, receipt)
        raise GateError("Nginx emergency-stop marker forbids opening")
    if marker.get("state") == "reclosing":
        # An inactive generation can be resumed only from the exact pre-stop
        # cgroup/process identity stored before the stop command.
        _restore_gate_closed_after_open_failure(
            timeout, receipt_path, receipt,
        )
        receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
        marker = _load_reclose_marker(marker_path, receipt=receipt, receipt_raw=receipt_raw)
    if marker is None or marker.get("state") != "closed":
        raise GateError("Nginx reclose marker did not reach verified closed state")
    gate_bytes = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0]
    if gate_bytes == PUBLIC_GATE_OPEN_BYTES:
        # A crash may happen after the next validated open reload but before
        # the opened receipt commit. The caller must revalidate that open path.
        return marker
    proof = cast(dict[str, Any], marker["generation_stop_proof"])
    if (marker.get("maintenance_vhost_identity") != _file_identity(VHOST_AVAILABLE)
            or marker.get("gate_snippet_current_identity") != _file_identity(PUBLIC_GATE_SNIPPET)
            or gate_bytes != PUBLIC_GATE_CLOSED_BYTES):
        raise GateError("Nginx closed reclose marker files drifted")
    unit_properties, unit_digest, master = _nginx_unit_identity(active=True)
    if (unit_properties.get("ControlGroup") != proof.get("stopped_control_group")
            or unit_digest != proof.get("unit_sha256") or master != proof.get("new_master_pid")):
        raise GateError("Nginx live generation differs from the verified reclose marker")
    _local_probes()
    return marker


def _emergency_stop_nginx(receipt_path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    receipt_raw, _ = _read_regular(receipt_path, expected_owner=0)
    marker_path = _reclose_marker_path(receipt)
    existing_marker = _load_reclose_marker(marker_path, receipt=receipt, receipt_raw=receipt_raw)
    try:
        properties, unit_digest, main_pid = _nginx_unit_identity(active=True)
        pre_stop_identity = _capture_nginx_generation_identity(properties, unit_digest, main_pid)
        active = True
    except GateError:
        stopped, unit_digest, _ = _nginx_unit_identity(active=False)
        stored_identity = existing_marker.get("pre_stop_identity") if existing_marker else None
        if stored_identity is None:
            raise GateError("Inactive Nginx has no persisted emergency-stop generation identity")
        pre_stop_identity = _validate_nginx_generation_identity(stored_identity)
        _assert_nginx_unit_generation_absent(stopped, pre_stop_identity)
        _assert_public_listeners_absent()
        active = False
        main_pid = pre_stop_identity["master_pid"]
    _closed_receipt_digest(receipt, receipt_path)
    intent = _persist_reclose_marker(
        marker_path, receipt, receipt_raw, state="emergency-stopping",
        pre_stop_identity=pre_stop_identity,
    )
    # The separate durable marker precedes both snippet mutation and unit stop.
    _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_CLOSED_BYTES)
    if active:
        _run([SYSTEMCTL_BIN, "stop", "nginx.service"], timeout=20)
    stopped_properties, stopped_unit_digest, _ = _nginx_unit_identity(active=False)
    if stopped_unit_digest != unit_digest:
        raise GateError("Dedicated Nginx unit changed during emergency stop")
    _assert_nginx_unit_generation_absent(stopped_properties, pre_stop_identity)
    _assert_public_listeners_absent()
    gate_data, gate_info = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
    if gate_data != PUBLIC_GATE_CLOSED_BYTES or stat.S_IMODE(gate_info.st_mode) != 0o644:
        raise GateError("Emergency Nginx stop did not retain the closed gate snippet")
    failed = dict(intent)
    failed["state"] = "failed-closed"
    failed["emergency_stop_requested_unix_ns"] = intent["requested_unix_ns"]
    failed["closed_unix_ns"] = time.time_ns()
    failed.update(
        {
            "emergency_stop_proof": {
                "unit": "nginx.service",
                "unit_path": str(NGINX_UNIT_PATH),
                "unit_sha256": unit_digest,
                "main_pid_before_stop": main_pid,
                "active_state_after_stop": stopped_properties["ActiveState"],
                "sub_state_after_stop": stopped_properties["SubState"],
                "listeners_absent": [80, 443, 8443],
                "verified_unix_ns": time.time_ns(),
            },
        }
    )
    _atomic_private_json(marker_path, failed)
    return failed


def _restore_closed_or_stop(
    receipt_path: Path, receipt: dict[str, Any], timeout: int
) -> None:
    try:
        _restore_gate_closed_after_open_failure(timeout, receipt_path, receipt)
    except (GateError, OSError, subprocess.SubprocessError) as close_error:
        try:
            _emergency_stop_nginx(receipt_path, receipt)
        except (GateError, OSError, subprocess.SubprocessError) as stop_error:
            raise GateError(
                "Public gate closure could not be verified; retain the operation and do not retry activation"
            ) from stop_error
        raise GateError(
            "Public gate closure reload failed; nginx.service was stopped and the release remains failed"
        ) from close_error


def _record_opened(
    receipt_path: Path, receipt: dict[str, Any], receipt_digest: str,
    host_proof_digest: str,
) -> dict[str, Any]:
    if (
        receipt.get("state") != "closed"
        or not isinstance(receipt.get("closed_receipt_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", receipt["closed_receipt_sha256"])
        or not re.fullmatch(r"[0-9a-f]{64}", receipt_digest)
    ):
        raise GateError("Closed gate receipt intent is unavailable or malformed")
    opened = dict(receipt)
    opened["state"] = "opened"
    opened["closing_intent_sha256"] = receipt["closed_receipt_sha256"]
    opened["closed_receipt_sha256"] = receipt_digest
    opened["opened_unix_ns"] = time.time_ns()
    opened["candidate_vhost_identity"] = _file_identity(VHOST_AVAILABLE)
    opened["gate_snippet_open_identity"] = _file_identity(PUBLIC_GATE_SNIPPET)
    opened["candidate_host_proof_sha256"] = host_proof_digest
    _atomic_private_json(receipt_path, opened)
    _clear_reclose_marker(receipt_path, opened)
    return opened


def open_gate(
    *,
    app_dir: Path,
    expected_current: str,
    expected_previous: str,
    candidate_release: Path,
    transaction_state_path: Path,
    receipt_path: Path,
    candidate_pass_receipt: Path,
    drain_timeout_seconds: int = 120,
) -> dict[str, Any]:
    if os.geteuid() != 0:
        raise GateError("Public gate operations require root")
    if not 1 <= drain_timeout_seconds <= MAX_DRAIN_TIMEOUT:
        raise GateError("Drain timeout is outside the supported bounded range")
    app = _checked_absolute_directory(app_dir)
    _checked_directory(app, owner=0)
    candidate = _canonical_release(candidate_release, app)
    if receipt_path != app / "shared" / ".release-public-gate.json":
        raise GateError("Gate receipt must use the canonical shared receipt path")
    if candidate_pass_receipt != app / "shared" / HOST_PROOF_NAME:
        raise GateError("Candidate host proof must use the canonical private shared path")
    _checked_directory(app / "shared", owner=0)
    receipt = _load_receipt(receipt_path)
    _resume_reclose_marker(receipt_path, receipt, drain_timeout_seconds)
    _verify_staged_candidate(candidate, receipt.get("candidate_source_sha", ""))
    if receipt.get("state") not in {"closed", "opened"}:
        raise GateError("Public gate receipt is not in a recoverable closed/opened state")
    _verify_bindings(
        receipt,
        app,
        expected_current,
        expected_previous,
        candidate,
        check_pointers=False,
    )
    # At open time current must have advanced to the bound candidate, while the
    # receipt continues to identify the immutable before-promotion pointers.
    if _pointer_target(app, "current") != candidate:
        raise GateError("Candidate release is not the active current pointer")
    previous_before = _parse_pointer_argument(expected_previous, app)
    old_current = _parse_pointer_argument(expected_current, app)
    expected_live_previous = old_current if old_current is not None else previous_before
    if _pointer_target(app, "previous") != expected_live_previous:
        raise GateError("Previous release pointer changed unexpectedly before opening")
    state, _ = _transaction_state(transaction_state_path, app)
    receipt_digest = _closed_receipt_digest(receipt, receipt_path)
    if state.get("phase") not in {"host-smoke-passed", "nginx-applied"} or state.get("operation") not in {"install", "rollback"}:
        raise GateError("Candidate transaction has no final persisted host PASS")
    _candidate_acceptance_receipt(
        app, state, candidate,
        allow_database_binding=(
            state.get("operation") == "rollback"
            and state.get("public_gate_target_release") == str(candidate)
        ),
    )
    proof_raw, proof_info = _read_regular(candidate_pass_receipt, expected_owner=0)
    if stat.S_IMODE(proof_info.st_mode) != 0o600 or proof_info.st_nlink != 1:
        raise GateError("Candidate host proof owner or mode is unsafe")
    try:
        proof = json.loads(proof_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Candidate host proof is malformed") from exc
    if not isinstance(proof, dict):
        raise GateError("Candidate host proof is malformed")
    gate_is_closed = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] == PUBLIC_GATE_CLOSED_BYTES
    try:
        stage, stage_digest = _validate_stage_receipt_for_transaction(
            app,
            candidate,
            state,
            receipt,
            gate_closed=gate_is_closed,
            require_transaction_digest=True,
        )
        _validate_host_proof(proof, proof_raw, state, receipt, receipt_digest, stage, stage_digest, candidate)
    except GateError:
        if not gate_is_closed:
            _restore_closed_or_stop(receipt_path, receipt, drain_timeout_seconds)
        raise
    host_proof_digest = _sha256(proof_raw)
    if receipt.get("state") == "opened" and receipt.get("candidate_host_proof_sha256") != host_proof_digest:
        raise GateError("Opened public gate does not bind the exact host proof")
    _run([NGINX_BIN, "-t"], timeout=30)
    _validate_stage_receipt_for_transaction(
        app,
        candidate,
        state,
        receipt,
        gate_closed=(
            _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0]
            == PUBLIC_GATE_CLOSED_BYTES
        ),
        require_transaction_digest=True,
    )
    gate_bytes, _ = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
    if gate_bytes == PUBLIC_GATE_OPEN_BYTES:
        if receipt.get("state") == "opened":
            # Candidate acceptance and private host proof are already durable.
            # Public-origin checks after this point are availability monitoring,
            # not another condition for the publication receipt.
            _clear_reclose_marker(receipt_path, receipt)
            return receipt
        return _record_opened(receipt_path, receipt, receipt_digest, host_proof_digest)
    if gate_bytes != PUBLIC_GATE_CLOSED_BYTES:
        raise GateError("Public gate snippet has unexpected bytes")
    _local_probes()
    old_workers = _workers(_master_pid())
    try:
        _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_OPEN_BYTES)
        _run([NGINX_BIN, "-t"], timeout=30)
        _check_config_dump(maintenance=False, candidate=True)
        _run([NGINX_BIN, "-s", "reload"], timeout=30)
        _wait_for_drain(old_workers, drain_timeout_seconds)
        opened = _record_opened(receipt_path, receipt, receipt_digest, host_proof_digest)
        return opened
    except (GateError, OSError, subprocess.SubprocessError) as open_error:
        try:
            _restore_closed_or_stop(receipt_path, receipt, drain_timeout_seconds)
        except (GateError, OSError, subprocess.SubprocessError):
            pass
        raise open_error


def open_baseline_current(
    *, app_dir: Path, transaction_state_path: Path, receipt_path: Path,
    candidate_pass_receipt: Path, drain_timeout_seconds: int,
) -> dict[str, Any]:
    """Open unchanged E only from the typed pre-switch recovery proof."""
    if os.geteuid() != 0 or not 1 <= drain_timeout_seconds <= MAX_DRAIN_TIMEOUT:
        raise GateError("Baseline-current gate operation is not authorized")
    app = _checked_absolute_directory(app_dir)
    if candidate_pass_receipt != app / "shared" / ".baseline-current-host-gate.json":
        raise GateError("Baseline-current host proof must use the canonical shared path")
    state, state_raw = _transaction_state(transaction_state_path, app)
    if state.get("operation") != "install" or state.get("phase") != "baseline-current-restore-pending":
        raise GateError("Install transaction is not at baseline-current restore pending")
    receipt = _load_receipt(receipt_path)
    _resume_reclose_marker(receipt_path, receipt, drain_timeout_seconds)
    receipt_raw, receipt_info = _read_regular(receipt_path, expected_owner=0)
    receipt_digest = _sha256(receipt_raw)
    if (stat.S_IMODE(receipt_info.st_mode) != 0o600 or receipt.get("state") != "closed"
            or receipt.get("operation") != "install" or receipt.get("app_dir") != str(app)
            or receipt.get("operation_id") != state.get("public_gate_operation_id")
            or receipt_digest != state.get("public_gate_receipt_sha256")
            or receipt.get("quiesce_state_sha256") != state.get("public_gate_quiesce_sha256")
            or receipt.get("baseline_ci_receipt_sha256") != state.get("baseline_ci_receipt_sha256")
            or receipt.get("baseline_compatibility_receipt_sha256") != state.get("baseline_compatibility_receipt_sha256")):
        raise GateError("Closed gate does not bind the saved E recovery journal")
    current = Path(cast(str, state.get("current_before")))
    previous = Path(cast(str, state["previous_before"])) if state.get("previous_before") else None
    if _pointer_target(app, "current") != current or _pointer_target(app, "previous") != previous:
        raise GateError("Baseline-current recovery pointers changed")
    helpers = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_transaction.py")))
    try:
        baseline, _candidate, _compatibility = helpers["_verify_saved_baseline_authority"](state, app)
    except Exception as exc:
        raise GateError("Saved E acceptance and compatibility authority is invalid") from exc
    proof_raw, proof_info = _read_regular(candidate_pass_receipt, expected_owner=0)
    if stat.S_IMODE(proof_info.st_mode) != 0o600 or proof_info.st_nlink != 1:
        raise GateError("Baseline-current host proof owner or mode is unsafe")
    try:
        proof = json.loads(proof_raw, object_pairs_hook=_json_no_duplicates)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError("Baseline-current host proof is malformed") from exc
    proof_keys = {
        "schema_version", "kind", "status", "operation_id", "gate_receipt_sha256", "transaction_sha256",
        "baseline_release", "baseline_source_sha", "baseline_artifact_sha256", "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256", "candidate_ci_receipt_sha256", "candidate_unit_config_sha256",
        "baseline_static_sha256",
        "maintenance_config_sha256", "public_listener_inventory_sha256", "service_main_pids", "checks",
        "baseline_timer_active", "baseline_timer_enabled",
    }
    checks = proof.get("checks") if isinstance(proof, dict) else None
    expected_checks = set(REQUIRED_BASELINE_HOST_CHECKS)
    if (not isinstance(proof, dict) or set(proof) != proof_keys or proof.get("schema_version") != 1
            or proof.get("kind") != "platform-baseline-current-host-gate" or proof.get("status") != "passed"
            or not isinstance(checks, dict) or set(checks) != expected_checks or any(value is not True for value in checks.values())
            or proof.get("operation_id") != receipt.get("operation_id")
            or proof.get("gate_receipt_sha256") != receipt_digest
            or proof.get("transaction_sha256") != _sha256(state_raw)
            or proof.get("baseline_release") != str(current)
            or proof.get("baseline_source_sha") != baseline.get("source_sha")
            or proof.get("baseline_artifact_sha256") != baseline.get("artifact_sha256")
            or proof.get("baseline_ci_receipt_sha256") != state.get("baseline_ci_receipt_sha256")
            or proof.get("baseline_compatibility_receipt_sha256") != state.get("baseline_compatibility_receipt_sha256")
            or proof.get("candidate_ci_receipt_sha256") != state.get("candidate_ci_receipt_sha256")
            or proof.get("baseline_timer_active") != ("active" if state.get("timer_active_before") is True else "inactive")
            or proof.get("baseline_timer_enabled") != state.get("timer_enabled_before")):
        raise GateError("Baseline-current host proof does not bind exact E recovery authority")
    _vhost_sha, _dep_sha, rendered, _source_sha, _renderer_sha = _candidate_config_inputs(current)
    _verify_candidate_configs_installed(current, rendered)
    if proof.get("baseline_static_sha256") != _static_tree_digest(current):
        raise GateError("Baseline-current static asset tree changed after host proof")
    try:
        smoke = runpy.run_path(str(Path(__file__).resolve().with_name("platform_candidate_host_smoke.py")))
        services, _profiler_clear = smoke["_service_identity"](current)
        timer = smoke["_systemctl_properties"]("deadlock-cloudflare-ips.timer")
        if (smoke["_worker_ping"](current) is not True
                or proof.get("service_main_pids") != {unit: value["main_pid"] for unit, value in services.items()}
                or timer.get("ActiveState") != proof.get("baseline_timer_active")
                or timer.get("UnitFileState") != proof.get("baseline_timer_enabled")
                or proof.get("candidate_unit_config_sha256") != _candidate_unit_config_sha(
                    app,
                    stable_policy=_unit_config_policy_argument(proof.get("candidate_unit_config_policy")),
                    expected_release=current if proof.get("candidate_unit_config_policy") == "stable-config-v2" else None,
                )):
            raise GateError("Baseline-current service identities changed after host proof")
    except GateError:
        raise
    except Exception as exc:
        raise GateError("Baseline-current services could not be revalidated before opening") from exc
    gate_bytes = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0]
    if gate_bytes not in {PUBLIC_GATE_CLOSED_BYTES, PUBLIC_GATE_OPEN_BYTES}:
        raise GateError("Public gate snippet has unexpected bytes during baseline-current resume")
    if gate_bytes == PUBLIC_GATE_OPEN_BYTES:
        _run([NGINX_BIN, "-t"], timeout=30)
        _check_config_dump(maintenance=False, candidate=True)
    else:
        _run([NGINX_BIN, "-t"], timeout=30)
        closed_config_digest, closed_listener_digest = _check_config_dump(maintenance=True, candidate=True)
        if (proof.get("maintenance_config_sha256") != closed_config_digest
                or proof.get("public_listener_inventory_sha256") != closed_listener_digest):
            raise GateError("Baseline-current host proof no longer matches the loaded closed config")
        _local_probes()
        old_workers = _workers(_master_pid())
        try:
            _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_OPEN_BYTES)
            _run([NGINX_BIN, "-t"], timeout=30)
            _check_config_dump(maintenance=False, candidate=True)
            _run([NGINX_BIN, "-s", "reload"], timeout=30)
            _wait_for_drain(old_workers, drain_timeout_seconds)
        except (GateError, OSError, subprocess.SubprocessError) as open_error:
            _restore_closed_or_stop(receipt_path, receipt, drain_timeout_seconds)
            raise open_error
    restored = dict(receipt)
    restored.update({
        "state": "baseline-restored",
        "baseline_restored_unix_ns": time.time_ns(),
        "baseline_target_release": str(current),
        "baseline_target_source_sha": str(baseline.get("source_sha")),
        "baseline_target_artifact_sha256": str(baseline.get("artifact_sha256")),
        "baseline_target_ci_receipt_sha256": str(state.get("baseline_ci_receipt_sha256")),
        "baseline_host_proof_sha256": _sha256(proof_raw),
        "candidate_vhost_identity": _file_identity(VHOST_AVAILABLE),
        "gate_snippet_open_identity": _file_identity(PUBLIC_GATE_SNIPPET),
    })
    _atomic_private_json(receipt_path, restored)
    _clear_reclose_marker(receipt_path, restored)
    return restored


def stage_baseline_current(
    *, app_dir: Path, transaction_state_path: Path, receipt_path: Path, drain_timeout_seconds: int,
) -> dict[str, Any]:
    """Load trusted C-rendered E configuration while the origin remains closed."""
    if os.geteuid() != 0 or not 1 <= drain_timeout_seconds <= MAX_DRAIN_TIMEOUT:
        raise GateError("Baseline-current staging arguments are invalid")
    app = _checked_absolute_directory(app_dir)
    state, _ = _transaction_state(transaction_state_path, app)
    if state.get("operation") != "install" or state.get("phase") != "baseline-current-restore-pending":
        raise GateError("Install transaction is not ready for baseline-current staging")
    receipt = _load_receipt(receipt_path)
    receipt_raw, _receipt_stat = _read_regular(receipt_path, expected_owner=0)
    if (receipt.get("state") != "closed" or receipt.get("operation") != "install"
            or receipt.get("operation_id") != state.get("public_gate_operation_id")
            or _sha256(receipt_raw) != state.get("public_gate_receipt_sha256")
            or receipt.get("quiesce_state_sha256") != state.get("public_gate_quiesce_sha256")
            or receipt.get("baseline_ci_receipt_sha256") != state.get("baseline_ci_receipt_sha256")
            or receipt.get("baseline_compatibility_receipt_sha256") != state.get("baseline_compatibility_receipt_sha256")):
        raise GateError("Closed gate does not bind baseline-current staging")
    baseline = Path(cast(str, state["current_before"]))
    previous = Path(cast(str, state["previous_before"])) if state.get("previous_before") else None
    if _pointer_target(app, "current") != baseline or _pointer_target(app, "previous") != previous:
        raise GateError("Release pointers changed before baseline-current staging")
    transaction = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_transaction.py")))
    try:
        transaction["_verify_saved_baseline_authority"](state, app)
    except Exception as exc:
        raise GateError("Saved E acceptance and compatibility authority is invalid") from exc
    if _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)[0] != PUBLIC_GATE_CLOSED_BYTES:
        raise GateError("Public gate is not closed during baseline-current staging")
    _check_enabled_link()
    _vhost_sha, _dependency_sha, rendered, _source_sha, _renderer_sha = _candidate_config_inputs(baseline)
    _verify_candidate_configs_installed(baseline, rendered)
    _run([NGINX_BIN, "-t"], timeout=30)
    _check_config_dump(maintenance=True, candidate=True)
    workers = _workers(_master_pid())
    _run([SYSTEMCTL_BIN, "reload", "nginx.service"], timeout=drain_timeout_seconds)
    _wait_for_drain(workers, drain_timeout_seconds)
    _local_probes()
    _check_config_dump(maintenance=True, candidate=True)
    _private_candidate_listener_probe(baseline)
    return {"operation_id": receipt["operation_id"], "candidate_release": str(baseline), "state": "staged-closed"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Close or verify the platform public-origin maintenance gate")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("close", "verify-closed", "stage-candidate-public", "open"):
        command = commands.add_parser(name)
        command.add_argument("--app-dir", type=Path, required=True)
        command.add_argument("--expected-current", required=True)
        command.add_argument("--expected-previous", required=True)
        command.add_argument("--candidate-release", type=Path, required=True)
        command.add_argument("--transaction-state", type=Path, required=True)
        command.add_argument("--receipt", type=Path, required=True)
        if name == "close":
            command.add_argument("--candidate-source-sha", required=True)
            command.add_argument("--candidate-artifact-sha256", required=True)
            command.add_argument("--drain-timeout-seconds", type=int, required=True)
            command.add_argument("--diagnostic", action="store_true")
        elif name == "verify-closed":
            command.add_argument("--diagnostic", action="store_true")
        elif name == "stage-candidate-public":
            command.add_argument("--drain-timeout-seconds", type=int, required=True)
            command.add_argument("--diagnostic", action="store_true")
        elif name == "open":
            command.add_argument("--candidate-pass-receipt", type=Path, required=True)
            command.add_argument("--drain-timeout-seconds", type=int, default=120)
    baseline = commands.add_parser("open-baseline-current")
    baseline.add_argument("--app-dir", type=Path, required=True)
    baseline.add_argument("--transaction-state", type=Path, required=True)
    baseline.add_argument("--receipt", type=Path, required=True)
    baseline.add_argument("--candidate-pass-receipt", type=Path, required=True)
    baseline.add_argument("--drain-timeout-seconds", type=int, default=120)
    stage_baseline = commands.add_parser("stage-baseline-current")
    stage_baseline.add_argument("--app-dir", type=Path, required=True)
    stage_baseline.add_argument("--transaction-state", type=Path, required=True)
    stage_baseline.add_argument("--receipt", type=Path, required=True)
    stage_baseline.add_argument("--drain-timeout-seconds", type=int, default=120)
    commands.add_parser("repair-incident-open-gate")
    return parser.parse_args(argv)


def repair_incident_open_gate() -> dict[str, Any]:
    """Restore only the exact P1 gate snippet after the fixed incident precheck."""
    if os.geteuid() != 0:
        raise GateError("incident gate repair requires root")
    helpers = runpy.run_path(str(Path(__file__).resolve().with_name("platform_candidate_acceptance_receipt.py")))
    try:
        with helpers["_active_release_read_locks"](exclusive=True):
            precheck = helpers["verify_historical_opened_gate_incident"](
                _allow_exact_closed_snippet=True, _locks_held=True,
            )
            if precheck.get("status") != "committed_host_predecessor":
                raise GateError("incident gate repair proof is incomplete")
            _validate_incident_repair_runtime()
            before_raw, before = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
            if before_raw not in {PUBLIC_GATE_OPEN_BYTES, PUBLIC_GATE_CLOSED_BYTES}:
                raise GateError("incident gate snippet is outside the exact repair precondition")
            if (
                stat.S_IMODE(before.st_mode) != 0o644 or before.st_uid != 0
                or before.st_gid != 0 or before.st_nlink != 1
            ):
                raise GateError("incident gate snippet metadata is unsafe")
            candidate = INCIDENT_APP_DIR / "releases" / INCIDENT_P_RELEASE_SLUG
            expected_config = _validate_incident_repair_effective_config(
                precheck, candidate, maintenance=before_raw == PUBLIC_GATE_CLOSED_BYTES,
            )
            if before_raw == PUBLIC_GATE_OPEN_BYTES:
                return {
                    "schema": 1, "status": "already_open",
                    "release_slug": "gha-49409072065-1-1b3b150bd0b6",
                    "before_sha256": _sha256(before_raw), "after_sha256": _sha256(before_raw),
                    **expected_config,
                    "mode": 0o644, "nginx_reload": False,
                    "opened_receipt_sha256": precheck["opened_receipt_sha256"],
                    "stage_receipt_sha256": precheck["stage_receipt_sha256"],
                    "host_proof_sha256": precheck["host_proof_sha256"],
                    "candidate_receipt_sha256": precheck["candidate_receipt_sha256"],
                    "operation_id": precheck["operation_id"],
                }
            written = _atomic_write_root_file(PUBLIC_GATE_SNIPPET, PUBLIC_GATE_OPEN_BYTES, mode=0o644)
            _run([NGINX_BIN, "-t"], timeout=30)
            repaired_config = _validate_incident_repair_effective_config(
                precheck, candidate, maintenance=False,
            )
            if repaired_config != expected_config:
                raise GateError("incident Nginx projection changed during snippet repair")
            after_raw, after = _read_regular(PUBLIC_GATE_SNIPPET, expected_owner=0)
            if (
                after_raw != PUBLIC_GATE_OPEN_BYTES or stat.S_IMODE(after.st_mode) != 0o644
                or after.st_uid != 0 or after.st_gid != 0 or after.st_nlink != 1
                or written.get("sha256") != _sha256(PUBLIC_GATE_OPEN_BYTES)
            ):
                raise GateError("incident gate snippet identity differs after repair")
            return {
                "schema": 1, "status": "repaired",
                "release_slug": "gha-49409072065-1-1b3b150bd0b6",
                "before_sha256": _sha256(before_raw), "after_sha256": _sha256(after_raw),
                **repaired_config,
                "mode": 0o644, "nginx_reload": False,
                "opened_receipt_sha256": precheck["opened_receipt_sha256"],
                "stage_receipt_sha256": precheck["stage_receipt_sha256"],
                "host_proof_sha256": precheck["host_proof_sha256"],
                "candidate_receipt_sha256": precheck["candidate_receipt_sha256"],
                "operation_id": precheck["operation_id"],
            }
    except (OSError, KeyError) as exc:
        raise GateError("incident gate repair precondition failed") from exc


def _validate_incident_repair_runtime() -> None:
    _run([NGINX_BIN, "-t"], timeout=30)
    status = _run([
        SYSTEMCTL_BIN, "show", "nginx.service", "-p", "ActiveState", "-p", "SubState", "--value",
    ], timeout=10).splitlines()
    if status != ["active", "running"]:
        raise GateError("Nginx service is not active and running")
    certificate = _origin_certificate_der()
    root_status, _, _ = _https_response("127.0.0.1", "/", certificate)
    live_status, live_body, _ = _https_response("127.0.0.1", "/api/v1/health/live", certificate)
    try:
        live_payload = json.loads(live_body.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GateError("origin API readiness response is invalid") from exc
    if (
        root_status != 200 or live_status != 200 or not isinstance(live_payload, dict)
        or live_payload.get("status") != "ok"
        or live_payload.get("service") != "deadlock-platform-api"
    ):
        raise GateError("origin is not serving the committed site and API")


def _validate_incident_repair_effective_config(
    precheck: dict[str, Any], candidate: Path, *, maintenance: bool,
) -> dict[str, str]:
    """Prove the fixed P release is the only Nginx disk drift before repair."""
    expected_source = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
    if (
        candidate != INCIDENT_APP_DIR / "releases" / INCIDENT_P_RELEASE_SLUG
        or precheck.get("source_sha") != expected_source
        or precheck.get("release_slug") != candidate.name
    ):
        raise GateError("incident Nginx candidate identity is invalid")
    stage_path = INCIDENT_APP_DIR / "shared" / STAGE_RECEIPT_NAME
    stage = _load_stage_receipt(stage_path, INCIDENT_APP_DIR)
    if (
        _stage_receipt_digest(stage_path) != precheck.get("stage_receipt_sha256")
        or stage.get("candidate_release") != str(candidate)
        or stage.get("candidate_source_sha") != expected_source
    ):
        raise GateError("incident Nginx stage identity is invalid")
    effective_sha256, inventory = _check_config_dump(
        maintenance=maintenance, candidate=True,
    )
    _vhost_sha256, _dependencies_sha256, rendered_vhost, _source_sha, _renderer_sha = (
        _candidate_config_inputs(candidate, effective_dump_sha256=effective_sha256)
    )
    _verify_candidate_configs_installed(candidate, rendered_vhost)
    expected_digests = _candidate_nginx_stage_digests(
        candidate, effective_dump_sha256=effective_sha256, inventory=inventory,
    )
    nginx_stage_fields = (
        "candidate_vhost_sha256", "candidate_source_vhost_sha256",
        "candidate_renderer_sha256", "candidate_nginx_dependencies_sha256",
        "candidate_static_sha256", "public_listener_inventory_sha256",
    )
    if any(stage.get(name) != expected_digests.get(name) for name in nginx_stage_fields):
        raise GateError("incident Nginx effective configuration differs from P stage")
    return {
        "effective_config_sha256": effective_sha256,
        "candidate_nginx_dependencies_sha256": expected_digests[
            "candidate_nginx_dependencies_sha256"
        ],
    }


def main(argv: list[str] | None = None) -> int:
    global GATE_DIAGNOSTIC_ENABLED, GATE_DIAGNOSTIC_PHASE
    GATE_DIAGNOSTIC_ENABLED = False
    GATE_DIAGNOSTIC_PHASE = "unknown"
    try:
        args = parse_args(argv)
        GATE_DIAGNOSTIC_ENABLED = bool(getattr(args, "diagnostic", False))
        GATE_DIAGNOSTIC_PHASE = "unknown"
        if args.command == "repair-incident-open-gate":
            result = repair_incident_open_gate()
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.command == "close":
            result = close_gate(
                app_dir=args.app_dir,
                expected_current=args.expected_current,
                expected_previous=args.expected_previous,
                candidate_release=args.candidate_release,
                candidate_source_sha=args.candidate_source_sha,
                candidate_artifact_sha256=args.candidate_artifact_sha256,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
                drain_timeout_seconds=args.drain_timeout_seconds,
            )
        elif args.command == "verify-closed":
            result = verify_closed(
                app_dir=args.app_dir,
                expected_current=args.expected_current,
                expected_previous=args.expected_previous,
                candidate_release=args.candidate_release,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
            )
        elif args.command == "open-baseline-current":
            result = open_baseline_current(
                app_dir=args.app_dir,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
                candidate_pass_receipt=args.candidate_pass_receipt,
                drain_timeout_seconds=args.drain_timeout_seconds,
            )
        elif args.command == "stage-baseline-current":
            result = stage_baseline_current(
                app_dir=args.app_dir,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
                drain_timeout_seconds=args.drain_timeout_seconds,
            )
        elif args.command == "stage-candidate-public":
            result = stage_candidate_public(
                app_dir=args.app_dir,
                expected_current=args.expected_current,
                expected_previous=args.expected_previous,
                candidate_release=args.candidate_release,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
                drain_timeout_seconds=args.drain_timeout_seconds,
            )
        else:
            result = open_gate(
                app_dir=args.app_dir,
                expected_current=args.expected_current,
                expected_previous=args.expected_previous,
                candidate_release=args.candidate_release,
                transaction_state_path=args.transaction_state,
                receipt_path=args.receipt,
                candidate_pass_receipt=args.candidate_pass_receipt,
                drain_timeout_seconds=args.drain_timeout_seconds,
            )
        receipt_raw, _ = _read_regular(args.receipt, expected_owner=0)
        print(
            json.dumps(
                {
                    "state": "staged" if args.command == "stage-candidate-public" else result["state"],
                    "operation_id": result["operation_id"],
                    "receipt_sha256": _sha256(receipt_raw),
                    **({"stage_receipt_sha256": result["receipt_sha256"]} if args.command == "stage-candidate-public" else {}),
                },
                sort_keys=True,
            )
        )
        GATE_DIAGNOSTIC_ENABLED = False
        return 0
    except (GateError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if GATE_DIAGNOSTIC_ENABLED:
            phase = GATE_DIAGNOSTIC_PHASE if GATE_DIAGNOSTIC_PHASE in GATE_DIAGNOSTIC_PHASES else "unknown"
            print(
                f"RELEASE_GATE_DIAG schema=1 status=failed phase={phase}",
                file=sys.stderr,
            )
            _emit_private_gate_detail("validator_error", str(exc).encode("utf-8", errors="replace"))
            print("public gate failed: diagnostic captured", file=sys.stderr)
        else:
            print(f"public gate failed: {exc}", file=sys.stderr)
        GATE_DIAGNOSTIC_ENABLED = False
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
