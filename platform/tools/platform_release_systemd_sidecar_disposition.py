#!/usr/bin/env python3
"""Retire the exact committed P12 recovery sidecar through signed recovery.

This tool has one narrowly pinned incident contract.  It never restores or
changes systemd, the database, release pointers, or public-gate state.  After
the signed controller acquires canonical release locks, it creates only the
fixed private archive directories, moves the retained systemd snapshot with
no-replace semantics, and writes a durable disposition receipt.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import ssl
import time
from typing import Any, Callable


APP_DIR = Path("/opt/oldsparky/platform")
SOURCE_SHA = "58834e2eb0c37330e61b5fdab78aac9f7a1d539e"
DEPLOY_RUN_ID = "49951423152"
DEPLOY_RUN_ATTEMPT = "1"
RELEASE_SLUG = "gha-49951423152-1-58834e2eb0c3"
INSTALL_OPERATION_ID = "4dd02fa0361349498db4239059a2a7c6"
# This is the transaction digest observed and validated before the successful
# same-operation resume.  The original transaction file was then consumed;
# this value is incident evidence, not a digest re-read by this helper.
OBSERVED_PRE_RESUME_TRANSACTION_SHA256 = "ca7017db7ef1b055b8a22709cc067af360e025f75f325ad16d9ae397f1bf9b35"
SIDECAR_SHA256 = "7592bf30f522dd5ad0cdcc8dba0a99a73c16f4e31e16aa924dda307a93f11487"
GATE_OPERATION_ID = "bb80a1d6b8b925d5d1f9454991e9e392"
OPENED_GATE_SHA256 = "513a6e52131e58293d64dd6a3bc7684f0615e359042859c446d0b69d3a49d493"
STAGE_SHA256 = "c2282e3b43ffebb120849d7c3ad04f595349450410fe8fb7d665ff0bc98b999f"
HOST_PROOF_SHA256 = "725e77f6ef6803a3fcf86137be296ce6d331977c5bb2dd5b9781fda079286a8f"
CANDIDATE_CI_RECEIPT_SHA256 = "21c9815f3326fc1ae7dac0f11a71c17f752ca525eb524eb8621f23edf8cb7440"
BASELINE_RELEASE_SLUG = "gha-49858464650-1-7e8168244bda"
BASELINE_CI_RECEIPT_SHA256 = "02559a8d74ebebf8097e8e7e42d6bea85f7f731dc3ef81ff9979b7bf321bc151"
BASELINE_COMPATIBILITY_SHA256 = "27645ef4c96705cd6feb688e7720d1e0caef972c6f6548cceaa395b135191984"
CANDIDATE_ARTIFACT_SHA256 = "23bb7dba1fe2d6d6dce5c39798e92dbe1d45e121423ed15f022596ac0151562f"
ARCHIVE_ROOT = Path("shared/recovery-dispositions/systemd-sidecars")
PENDING_DISPOSITION_NAME = ".disposition.json.pending"
MAX_SIDECAR_BYTES = 64 * 1024
MAX_RECEIPT_BYTES = 32 * 1024
PINNED_HOST_TOOLS_SHA = "5bb288d96229b04415ebce99ecc2f91b137e5fb8"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
DECIMAL = re.compile(r"^[1-9][0-9]{0,31}$")
SIDECAR_KEYS = frozenset({
    "schema", "operation", "operation_id", "app_dir", "current_before",
    "previous_before", "current_before_identity", "previous_before_identity",
    "helper_digests", "units",
})
OWNED_UNITS = (
    "deadlock-api.service", "deadlock-worker.service", "deadlock-web.service",
    "deadlock-maintenance.service", "deadlock-maintenance.timer",
    "deadlock-logrotate.service", "deadlock-logrotate.timer",
    "deadlock-offsite-backup.service", "deadlock-offsite-backup.timer",
    "deadlock-cloudflare-ips.service", "deadlock-cloudflare-ips.timer",
    "deadlock-health-monitor.service", "deadlock-health-monitor.timer",
)
FAILURE_REASONS = frozenset({
    "app_dir", "archive_directory", "archive_exists", "archive_identity",
    "archive_move_failed", "baseline_receipt_binding", "candidate_receipt_binding",
    "competing_operation", "directory_metadata", "disposition_archive_identity",
    "disposition_binding", "disposition_json", "disposition_postcondition",
    "disposition_write", "file_changed", "file_digest", "file_metadata", "file_size",
    "file_unavailable", "gate_evidence_digest", "gate_proof_binding", "incident_binding",
    "loopback_health", "migration_pending", "nginx_config_probe", "noreplace_unavailable",
    "opened_gate_identity", "opened_gate_json", "opened_gate_validation",
    "candidate_host_proof_service_config_unavailable",
    "production_context", "public_health", "recovery_run_identity", "release_pair",
    "release_pointer", "root_required", "runtime_health", "service_probe",
    "sidecar_helper_binding", "sidecar_helper_manifest", "sidecar_identity_schema",
    "sidecar_json", "sidecar_not_retired", "sidecar_release_identity", "sidecar_schema",
    "sidecar_size", "sidecar_transaction_binding", "sidecar_units", "state_unavailable",
})
HISTORICAL_ORPHANED_OPERATION_KEYS = frozenset({
    "app_dir", "baseline_ci_receipt_sha256", "baseline_compatibility_receipt_sha256",
    "candidate_artifact_sha256", "candidate_ci_receipt_sha256", "candidate_host_receipt_sha256",
    "candidate_identity", "candidate_release", "candidate_source_sha", "current_before",
    "current_before_identity", "forward_install_journal_sha256", "operation", "operation_id",
    "peer", "peer_before", "phase", "previous_before", "previous_before_identity",
    "profile_access_cache_purge_proof", "public_gate_operation_id",
    "public_gate_prior_open_receipt_sha256", "public_gate_quiesce_sha256",
    "public_gate_receipt_sha256", "public_gate_stage_receipt_sha256",
    "public_gate_target_artifact_sha256", "public_gate_target_ci_receipt_path",
    "public_gate_target_ci_receipt_sha256", "public_gate_target_release",
    "public_gate_target_source_sha", "quiesced_services", "recovery_authorized_from_phase",
    "remove_env_on_recovery", "service_enabled_before", "service_state_before", "shared_before",
    "shared_venv", "snapshot", "systemd_state_before", "timer_active_before",
    "timer_enabled_before", "transition", "version",
})
# These are retained historical transaction files, not signed receipts. Only
# these exact immutable records may be ignored as inert; the files stay in
# place, and every other operation marker continues to block recovery.
HISTORICAL_ORPHANED_OPERATIONS = {
    ".release-operation.orphaned-recovery-restored-49204972135-1.json": {
        "sha256": "2f0b0eac994080cb57129d414f75f493c4f795e17f41dd445f5899583a942682",
        "size": 2714, "run_id": "49204972135", "run_attempt": "1",
        "operation_id": "fedcd945df114ab890cd093972141c0e",
        "phase": "recovery-restored", "recovery_authorized_from_phase": "migration-failed",
        "candidate_release": "/opt/oldsparky/platform/releases/gha-49204972135-1-746e46048332",
        "candidate_source_sha": "746e46048332478aae2050dcfe21ecf9ce815621",
        "candidate_identity": {"dev": 2049, "ino": 2057726},
    },
    ".release-operation.orphaned-recovery-restored-49258565748-1.json": {
        "sha256": "e06dd18c785defb61d96584173a8773a603cb4909594068d7c8fa20854763558",
        "size": 2716, "run_id": "49258565748", "run_attempt": "1",
        "operation_id": "eaef18cbd4eb495e898b46bf5b197e05",
        "phase": "recovery-restored", "recovery_authorized_from_phase": "activation-pending",
        "candidate_release": "/opt/oldsparky/platform/releases/gha-49258565748-1-9eff2ad90050",
        "candidate_source_sha": "9eff2ad90050888577625555c95440a3f310eed9",
        "candidate_identity": {"dev": 2049, "ino": 2072016},
    },
    ".release-operation.orphaned-staged-49182526112-1.json": {
        "sha256": "b2d9a75ba62d6fe41aeebf2e3992ff3901bd0576e9bce56e0f02eec296deb65a",
        "size": 2457, "run_id": "49182526112", "run_attempt": "1",
        "operation_id": "94dcb964bca0403db1f5dad37463c079",
        "phase": "staged", "recovery_authorized_from_phase": None,
        "candidate_release": "/opt/oldsparky/platform/releases/gha-49182526112-1-80faa7b07a3e",
        "candidate_source_sha": "80faa7b07a3ee2dce2fec6ea6185b57d2eb0e491",
        "candidate_identity": {"dev": 2049, "ino": 2054166},
    },
}
HISTORICAL_RELEASE_PAIR = {
    "current_before": "/opt/oldsparky/platform/releases/gha-46333083805-1-e587696c3e32",
    "current_before_identity": {"dev": 2049, "ino": 2043905},
    "previous_before": "/opt/oldsparky/platform/releases/gha-46328727166-1-a5886cd6c238",
    "previous_before_identity": {"dev": 2049, "ino": 2068422},
}


class DispositionError(ValueError):
    def __init__(self, reason: str, *, write_performed: str = "false"):
        self.reason = reason
        self.write_performed = write_performed
        super().__init__(reason)


def _fail(reason: str) -> None:
    raise DispositionError(reason)


def _json(raw: bytes, reason: str) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                _fail(reason)
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError):
        _fail(reason)
    if not isinstance(value, dict):
        _fail(reason)
    return value


def _canonical(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _read_pinned(path: Path, *, digest: str | None, limit: int, mode: int = 0o600,
                 allow_empty: bool = False, owner_uid: int = 0, owner_gid: int = 0) -> tuple[bytes, os.stat_result]:
    try:
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or stat.S_IMODE(before.st_mode) != mode
                or before.st_uid != owner_uid or before.st_gid != owner_gid or before.st_nlink != 1
                or before.st_size < 0 or (before.st_size == 0 and not allow_empty)
                or before.st_size > limit):
            _fail("file_metadata")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino, opened.st_uid, opened.st_gid, opened.st_mode,
                    opened.st_nlink, opened.st_size) != (
                    before.st_dev, before.st_ino, before.st_uid, before.st_gid, before.st_mode,
                    before.st_nlink, before.st_size):
                _fail("file_changed")
            chunks: list[bytes] = []
            total = 0
            while True:
                block = os.read(fd, min(65536, limit + 1 - total))
                if not block:
                    break
                chunks.append(block)
                total += len(block)
                if total > limit:
                    _fail("file_size")
            raw = b"".join(chunks)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        final = path.lstat()
        identity = (before.st_dev, before.st_ino, before.st_uid, before.st_gid, before.st_mode,
                    before.st_nlink, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        if identity != (after.st_dev, after.st_ino, after.st_uid, after.st_gid, after.st_mode,
                        after.st_nlink, after.st_size, after.st_mtime_ns, after.st_ctime_ns) or identity != (
                final.st_dev, final.st_ino, final.st_uid, final.st_gid, final.st_mode,
                final.st_nlink, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
            _fail("file_changed")
        if ((not raw and not allow_empty) or len(raw) != before.st_size
                or (digest and hashlib.sha256(raw).hexdigest() != digest)):
            _fail("file_digest")
        return raw, before
    except DispositionError:
        raise
    except OSError:
        _fail("file_unavailable")


def _validate_constants(expected: dict[str, str], recovery_run_id: str, recovery_run_attempt: str) -> None:
    fixed = {
        "source_sha": SOURCE_SHA, "run_id": DEPLOY_RUN_ID,
        "run_attempt": DEPLOY_RUN_ATTEMPT, "slug": RELEASE_SLUG,
        "install_operation_id": INSTALL_OPERATION_ID,
        "transaction_sha256": OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
        "sidecar_sha256": SIDECAR_SHA256, "gate_operation_id": GATE_OPERATION_ID,
    }
    if expected != fixed:
        _fail("incident_binding")
    if not DECIMAL.fullmatch(recovery_run_id) or not DECIMAL.fullmatch(recovery_run_attempt):
        _fail("recovery_run_identity")


def _pointer(app: Path, name: str) -> Path:
    path = app / name
    try:
        meta = path.lstat()
        target = os.readlink(path)
        resolved = (path.parent / target).resolve(strict=True)
    except OSError:
        _fail("release_pointer")
    if not stat.S_ISLNK(meta.st_mode) or not resolved.is_dir() or resolved.parent != (app / "releases").resolve(strict=True):
        _fail("release_pointer")
    return resolved


def _safe_directory(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        _fail("state_unavailable")
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) & 0o022 or resolved != path):
        _fail("directory_metadata")
    return info


def _validate_sidecar(raw: bytes, app: Path) -> dict[str, Any]:
    value = _json(raw, "sidecar_json")
    if set(value) != SIDECAR_KEYS or value.get("schema") != 1 or value.get("operation") != "rollback":
        _fail("sidecar_schema")
    if (value.get("operation_id") != INSTALL_OPERATION_ID or value.get("app_dir") != str(app)
            or value.get("current_before") != str(app / "releases" / BASELINE_RELEASE_SLUG)):
        _fail("sidecar_transaction_binding")
    if not isinstance(value.get("previous_before"), str) or not value["previous_before"].startswith(str(app / "releases") + "/"):
        _fail("sidecar_transaction_binding")
    previous_path = Path(value["previous_before"])
    if (not previous_path.is_absolute() or previous_path.parent != app / "releases"
            or not re.fullmatch(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}", previous_path.name)
            or previous_path.resolve(strict=True) != previous_path):
        _fail("sidecar_transaction_binding")
    for field in ("current_before_identity", "previous_before_identity"):
        identity = value.get(field)
        if not isinstance(identity, dict) or set(identity) != {"dev", "ino"}:
            _fail("sidecar_identity_schema")
        if (type(identity.get("dev")) is not int or identity["dev"] < 0
                or type(identity.get("ino")) is not int or identity["ino"] <= 0):
            _fail("sidecar_identity_schema")
    helpers = value.get("helper_digests")
    if (not isinstance(helpers, dict) or set(helpers) != {"current_before"}
            or not isinstance(helpers["current_before"], dict)
            or not helpers["current_before"]
            or any(not isinstance(x, str) or not HEX64.fullmatch(x) for x in helpers["current_before"].values())):
        _fail("sidecar_helper_manifest")
    units = value.get("units")
    if not isinstance(units, list) or len(units) != len(OWNED_UNITS):
        _fail("sidecar_units")
    for expected_name, unit in zip(OWNED_UNITS, units, strict=True):
        if (not isinstance(unit, dict) or set(unit) != {"name", "active", "enabled"}
                or unit.get("name") != expected_name or unit.get("active") not in {"active", "inactive"}
                or unit.get("enabled") not in {"enabled", "disabled", "static"}):
            _fail("sidecar_units")
    return value


def _verify_gate(app: Path) -> dict[str, Any]:
    shared = app / "shared"
    gate_path = shared / ".release-public-gate.json"
    gate_raw, _ = _read_pinned(gate_path, digest=OPENED_GATE_SHA256, limit=256_000)
    gate = _json(gate_raw, "opened_gate_json")
    if gate.get("operation_id") != GATE_OPERATION_ID or gate.get("state") != "opened":
        _fail("opened_gate_identity")
    stage_raw, _ = _read_pinned(shared / ".release-public-gate-stage.json", digest=STAGE_SHA256, limit=64_000)
    proof_raw, _ = _read_pinned(shared / ".candidate-host-gate.json", digest=HOST_PROOF_SHA256, limit=256_000)
    if hashlib.sha256(stage_raw).hexdigest() != STAGE_SHA256 or hashlib.sha256(proof_raw).hexdigest() != HOST_PROOF_SHA256:
        _fail("gate_evidence_digest")
    if gate.get("candidate_host_proof_sha256") != HOST_PROOF_SHA256:
        _fail("gate_proof_binding")
    try:
        baseline_path = shared / "candidate-acceptance" / BASELINE_RELEASE_SLUG / f"{BASELINE_CI_RECEIPT_SHA256}.json"
        baseline_raw, _ = _read_pinned(baseline_path, digest=BASELINE_CI_RECEIPT_SHA256, limit=1_000_000)
        baseline = _json(baseline_raw, "baseline_receipt_json")
        candidate_sha = gate.get("candidate_ci_receipt_sha256")
        if candidate_sha != CANDIDATE_CI_RECEIPT_SHA256:
            _fail("candidate_receipt_binding")
        module_path = _verified_installed_candidate_receipt(app)
        import runpy
        verify = runpy.run_path(str(module_path))["verify_opened_gate"]
        baseline_source_sha = baseline.get("source_sha")
        if (not isinstance(baseline_source_sha, str) or len(baseline_source_sha) != 40
                or not baseline_source_sha.startswith(BASELINE_RELEASE_SLUG.rsplit("-", 1)[1])):
            _fail("baseline_receipt_binding")
        try:
            result = verify(
                app_dir=app, source_sha=SOURCE_SHA, release_slug=RELEASE_SLUG,
                archive_sha256=CANDIDATE_ARTIFACT_SHA256,
                candidate_receipt_sha256=CANDIDATE_CI_RECEIPT_SHA256,
                baseline_source_sha=baseline_source_sha, baseline_release_slug=BASELINE_RELEASE_SLUG,
                baseline_archive_sha256=baseline.get("artifact_sha256"),
                baseline_receipt_sha256=BASELINE_CI_RECEIPT_SHA256,
                baseline_compatibility_receipt_sha256=BASELINE_COMPATIBILITY_SHA256,
            )
        except DispositionError:
            raise
        except Exception:
            _fail("candidate_host_proof_service_config_unavailable")
    except DispositionError:
        raise
    except Exception:
        _fail("opened_gate_validation")
    if result.get("operation_id") != GATE_OPERATION_ID or result.get("state") != "opened":
        _fail("opened_gate_validation")
    return {"gate": gate, "stage_sha256": STAGE_SHA256, "host_proof_sha256": HOST_PROOF_SHA256}


def _verified_installed_candidate_receipt(app: Path) -> Path:
    """Resolve C19's pinned receipt verifier after verifying its whole closure."""
    return _verified_installed_candidate_receipt_for_owner(app, owner_uid=0, owner_gid=0)


def _verified_installed_candidate_receipt_for_owner(app: Path, *, owner_uid: int, owner_gid: int) -> Path:
    """Test seam for a synthetic, nonprivileged installed-generation fixture."""
    release = app / "releases" / RELEASE_SLUG
    pin_path = release / "contracts" / "host_tools_pin.json"
    try:
        pin_raw, _ = _read_pinned(pin_path, digest=None, limit=256 * 1024, mode=0o644,
                                  owner_uid=owner_uid, owner_gid=owner_gid)
        pin = _json(pin_raw, "opened_gate_validation")
        if (set(pin) != {"schema", "repository", "host_tools_sha", "closure"}
                or pin.get("schema") != 1 or pin.get("repository") != "StrayForest/old_sparky"
                or pin.get("host_tools_sha") != PINNED_HOST_TOOLS_SHA
                or not isinstance(pin.get("closure"), list) or len(pin["closure"]) != 43):
            _fail("opened_gate_validation")
        generation = app / "shared" / "host-tools" / PINNED_HOST_TOOLS_SHA
        gm = generation.lstat()
        if (not stat.S_ISDIR(gm.st_mode) or stat.S_ISLNK(gm.st_mode)
                or gm.st_uid != owner_uid or gm.st_gid != owner_gid or gm.st_nlink != 2
                or stat.S_IMODE(gm.st_mode) != 0o555):
            _fail("opened_gate_validation")
        expected: dict[str, tuple[int, str]] = {}
        expected_paths: set[str] = set()
        for item in pin["closure"]:
            if (not isinstance(item, dict) or set(item) != {"mode", "path", "sha256"}
                    or item["mode"] not in {0o644, 0o755}
                    or not isinstance(item["path"], str)
                    or not re.fullmatch(r"platform/tools/platform_[A-Za-z0-9_.-]+\.(?:py|sh)", item["path"])
                    or not isinstance(item["sha256"], str) or not HEX64.fullmatch(item["sha256"])
                    or item["path"] in expected_paths):
                _fail("opened_gate_validation")
            expected_paths.add(item["path"])
            expected[Path(item["path"]).name] = (item["mode"], item["sha256"])
        if "platform_candidate_acceptance_receipt.py" not in expected or "platform_workflow_remote_dispatch.py" not in expected:
            _fail("opened_gate_validation")
        actual_names = {p.name for p in generation.iterdir()}
        if actual_names != set(expected) | {"manifest.json", "capabilities.txt"}:
            _fail("opened_gate_validation")
        for name, (source_mode, digest) in expected.items():
            _read_pinned(generation / name, digest=digest, limit=4 * 1024 * 1024,
                         mode=0o555 if source_mode == 0o755 else 0o444,
                         owner_uid=owner_uid, owner_gid=owner_gid)
        _read_pinned(generation / "manifest.json", digest=None, limit=128 * 1024, mode=0o444,
                     owner_uid=owner_uid, owner_gid=owner_gid)
        _read_pinned(generation / "capabilities.txt", digest=None, limit=16 * 1024, mode=0o444,
                     owner_uid=owner_uid, owner_gid=owner_gid)
        return generation / "platform_candidate_acceptance_receipt.py"
    except DispositionError:
        raise
    except Exception:
        _fail("opened_gate_validation")


def _default_host_probe(app: Path) -> dict[str, bool]:
    if os.geteuid() != 0:
        _fail("root_required")
    try:
        result = subprocess.run(["/usr/sbin/nginx", "-t"], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        _fail("nginx_config_probe")
    if result.returncode != 0:
        _fail("nginx_config_probe")
    for unit in ("deadlock-api.service", "deadlock-worker.service", "deadlock-web.service", "nginx.service"):
        try:
            active = subprocess.run(["/usr/bin/systemctl", "is-active", "--quiet", unit],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired):
            _fail("service_probe")
        if active.returncode != 0:
            _fail("service_probe")
    for route in ("/api/v1/health/ready", "/api/v1/content/patch-index"):
        connection = http.client.HTTPConnection("127.0.0.1", 8010, timeout=5)
        try:
            connection.request("GET", route, headers={"Host": "127.0.0.1", "Connection": "close"})
            response = connection.getresponse()
            response.read(64 * 1024)
            if response.status != 200:
                _fail("loopback_health")
        except (OSError, http.client.HTTPException):
            _fail("loopback_health")
        finally:
            connection.close()
    for route in ("/", "/api/v1/content/patch-index"):
        connection = http.client.HTTPSConnection(
            "old-sparky.com", 443, timeout=8, context=ssl.create_default_context(),
        )
        try:
            connection.request("GET", route, headers={"Host": "old-sparky.com", "Connection": "close"})
            response = connection.getresponse()
            response.read(64 * 1024)
            if response.status != 200:
                _fail("public_health")
        except (OSError, http.client.HTTPException):
            _fail("public_health")
        finally:
            connection.close()
    return {"healthy": True, "public_healthy": True}


def _validate_historical_orphaned_operation(path: Path, app: Path) -> dict[str, Any]:
    spec = HISTORICAL_ORPHANED_OPERATIONS.get(path.name)
    if spec is None:
        _fail("competing_operation")
    raw, metadata = _read_pinned(
        path, digest=spec["sha256"], limit=spec["size"], mode=0o600,
    )
    if metadata.st_size != spec["size"]:
        _fail("competing_operation")
    record = _json(raw, "competing_operation")
    if set(record) != HISTORICAL_ORPHANED_OPERATION_KEYS:
        _fail("competing_operation")
    if (type(record.get("version")) is not int or record["version"] != 3
            or record.get("operation") != "install" or record.get("transition") != "exchange"
            or record.get("app_dir") != str(app)
            or record.get("operation_id") != spec["operation_id"]
            or record.get("operation_id") == INSTALL_OPERATION_ID
            or record.get("phase") != spec["phase"]
            or record.get("recovery_authorized_from_phase") != spec["recovery_authorized_from_phase"]
            or record.get("candidate_source_sha") != spec["candidate_source_sha"]):
        _fail("competing_operation")
    expected_filename = (
        f".release-operation.orphaned-{spec['phase']}-{spec['run_id']}-{spec['run_attempt']}.json"
    )
    if path.name != expected_filename:
        _fail("competing_operation")
    source_sha = record["candidate_source_sha"]
    if not isinstance(source_sha, str) or HEX40.fullmatch(source_sha) is None:
        _fail("competing_operation")
    expected_name = (
        f"gha-{spec['run_id']}-{spec['run_attempt']}-{source_sha[:12]}"
    )
    candidate = record.get("candidate_release")
    if (candidate != spec["candidate_release"] or not isinstance(candidate, str)
            or Path(candidate).name != expected_name):
        _fail("competing_operation")
    for key, expected_value in HISTORICAL_RELEASE_PAIR.items():
        if record.get(key) != expected_value:
            _fail("competing_operation")
    shared_venv = record.get("shared_venv")
    peer_value = record.get("peer")
    snapshot_value = record.get("snapshot")
    candidate_path = Path(candidate)
    peer_prefix = f".venv-install-{candidate_path.name}."
    if (shared_venv != str(app / "shared" / "venv")
            or not isinstance(peer_value, str) or not Path(peer_value).is_absolute()
            or Path(peer_value).parent != app / "shared"
            or not Path(peer_value).name.startswith(peer_prefix)
            or os.path.lexists(Path(peer_value))
            or snapshot_value != str(candidate_path / ".rollback/shared-venv-before-install")
            or os.path.lexists(Path(snapshot_value))):
        _fail("competing_operation")
    expected_identities = {
        "candidate_identity": spec["candidate_identity"],
        "current_before_identity": HISTORICAL_RELEASE_PAIR["current_before_identity"],
        "previous_before_identity": HISTORICAL_RELEASE_PAIR["previous_before_identity"],
    }
    for key, expected_value in expected_identities.items():
        identity = record.get(key)
        if (not isinstance(identity, dict) or set(identity) != {"dev", "ino"}
                or type(identity.get("dev")) is not int or type(identity.get("ino")) is not int
                or identity != expected_value):
            _fail("competing_operation")
    if any(record.get(key) is not None for key in (
        "public_gate_target_release", "public_gate_target_source_sha",
        "public_gate_target_artifact_sha256", "public_gate_target_ci_receipt_sha256",
        "public_gate_target_ci_receipt_path",
    )):
        _fail("competing_operation")
    release_paths = (record["current_before"], record["previous_before"], candidate)
    for value in release_paths:
        release_path = Path(value)
        if (not release_path.is_absolute() or release_path.parent != app / "releases"
                or os.path.lexists(release_path)):
            _fail("competing_operation")
    return record


def _validate_historical_release_separation(records: list[dict[str, Any]], current: Path,
                                            previous: Path) -> None:
    live_paths = {current, previous}
    live_identities = {
        (path.stat().st_dev, path.stat().st_ino) for path in live_paths
    }
    for record in records:
        for key in ("current_before", "previous_before", "candidate_release"):
            path = Path(record[key])
            if path in live_paths or os.path.lexists(path):
                _fail("competing_operation")
        for key in ("current_before_identity", "previous_before_identity", "candidate_identity"):
            identity = record[key]
            if (identity["dev"], identity["ino"]) in live_identities:
                _fail("competing_operation")


def _fixed_state(app: Path, expected: dict[str, str], *, host_probe: Callable[[Path], dict[str, bool]],
                 evidence_probe: Callable[[Path], dict[str, Any]],
                 sidecar_validator: Callable[[bytes, Path], dict[str, Any]],
                 require_sidecar: bool,
                 allow_pending_disposition: bool = False) -> tuple[dict[str, Any], os.stat_result | None, bytes | None]:
    if app != APP_DIR:
        # Library callers may supply a fixture path. The CLI remains pinned to APP_DIR.
        if not app.is_absolute():
            _fail("app_dir")
    try:
        for directory in (app, app / "shared", app / "releases"):
            _safe_directory(directory)
        shared = app / "shared"
        for marker in (
            shared / ".release-operation.json",
            shared / ".release-transaction.json",
            shared / ".release-quiesce.json",
            shared / ".release-public-gate-reclose.json",
        ):
            if os.path.lexists(marker):
                _fail("competing_operation")
        for marker in (shared / ".migration-pending.json", shared / ".migration-state.json"):
            if os.path.lexists(marker):
                _fail("migration_pending")
        historical_operations: list[dict[str, Any]] = []
        for item in shared.iterdir():
            if item.name.startswith(".release-operation."):
                historical_operations.append(_validate_historical_orphaned_operation(item, app))
                continue
            if item.name.startswith((".release-transaction.", ".release-quiesce.",
                                     ".release-recovery-pending", ".release-public-gate-reclose.")):
                _fail("competing_operation")
            if item.name.startswith((".migration-pending.", ".migration-state.")):
                _fail("migration_pending")
        current = _pointer(app, "current")
        previous = _pointer(app, "previous")
        p12 = app / "releases" / RELEASE_SLUG
        p9 = app / "releases" / BASELINE_RELEASE_SLUG
        if current != p12.resolve(strict=True) or previous != p9.resolve(strict=True):
            _fail("release_pair")
        _validate_historical_release_separation(historical_operations, current, previous)
        evidence = evidence_probe(app)
        probe = host_probe(app)
        if probe.get("healthy") is not True or probe.get("public_healthy", True) is not True:
            _fail("runtime_health")
        sidecar_path = app / "shared" / ".release-systemd-state.json"
        archive_dir = app / ARCHIVE_ROOT / INSTALL_OPERATION_ID
        archive_path = archive_dir / "systemd-state.json"
        disposition_path = archive_dir / "disposition.json"
        pending_disposition_path = archive_dir / PENDING_DISPOSITION_NAME
        if os.path.lexists(pending_disposition_path) and not allow_pending_disposition:
            _fail("disposition_write")
        _validate_archive_layout(app)
        if require_sidecar:
            raw, metadata = _read_pinned(sidecar_path, digest=SIDECAR_SHA256, limit=MAX_SIDECAR_BYTES)
            sidecar = sidecar_validator(raw, app)
            if metadata.st_size != 2821:
                _fail("sidecar_size")
            for label, path_key in (("current_before_identity", "current_before"),
                                    ("previous_before_identity", "previous_before")):
                recorded = sidecar[label]
                target = Path(sidecar[path_key])
                _safe_directory(target)
                actual = target.stat(follow_symlinks=False)
                if recorded != {"dev": actual.st_dev, "ino": actual.st_ino}:
                    _fail("sidecar_release_identity")
            helper_module = __import__("runpy").run_path(
                str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")))
            if sidecar["helper_digests"]["current_before"] != helper_module["_helper_digests"](
                    Path(sidecar["current_before"])):
                _fail("sidecar_helper_binding")
            return {"evidence": evidence, "archive_path": archive_path, "disposition_path": disposition_path}, metadata, raw
        if sidecar_path.exists() or sidecar_path.is_symlink():
            _fail("sidecar_not_retired")
        raw, metadata = _read_pinned(archive_path, digest=SIDECAR_SHA256, limit=MAX_SIDECAR_BYTES)
        sidecar_validator(raw, app)
        return {"evidence": evidence, "archive_path": archive_path, "disposition_path": disposition_path}, metadata, raw
    except DispositionError:
        raise
    except OSError:
        _fail("state_unavailable")


def _marker(status: str, reason: str, recovery_run_id: str, recovery_run_attempt: str,
            disposition_sha256: str | None, *, write_performed: str = "unknown") -> dict[str, Any]:
    if status not in {"checked", "archived", "already_archived", "failed"}:
        status = "failed"
    if status == "failed":
        safe_reason = reason if isinstance(reason, str) and reason in FAILURE_REASONS else "state_unavailable"
    elif (status, reason) in {
        ("checked", "eligible"),
        ("archived", "committed_p12_resume"),
        ("already_archived", "committed_p12_resume"),
    }:
        safe_reason = reason
    else:
        safe_reason = "state_unavailable"
    if status == "checked":
        safe_write_performed = "false"
    elif status == "archived":
        safe_write_performed = "true"
    elif status == "already_archived":
        safe_write_performed = "false"
    else:
        safe_write_performed = (
            write_performed if write_performed in {"false", "true", "unknown"} else "unknown"
        )
    safe_recovery_run_id = (
        recovery_run_id
        if isinstance(recovery_run_id, str) and DECIMAL.fullmatch(recovery_run_id)
        else "unavailable"
    )
    safe_recovery_run_attempt = (
        recovery_run_attempt
        if isinstance(recovery_run_attempt, str) and DECIMAL.fullmatch(recovery_run_attempt)
        else "unavailable"
    )
    return {
        "schema": 1, "status": status, "write_performed": safe_write_performed,
        "reason": safe_reason,
        "source_sha": SOURCE_SHA, "run_id": DEPLOY_RUN_ID, "run_attempt": DEPLOY_RUN_ATTEMPT,
        "release_slug": RELEASE_SLUG, "recovery_run_id": safe_recovery_run_id,
        "recovery_run_attempt": safe_recovery_run_attempt,
        "install_operation_id": INSTALL_OPERATION_ID, "gate_operation_id": GATE_OPERATION_ID,
        "observed_pre_resume_transaction_sha256": OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
        "sidecar_sha256": SIDECAR_SHA256, "disposition_sha256": disposition_sha256,
    }


def inspect_p12_sidecar(app_dir: Path, recovery_run_id: str, recovery_run_attempt: str, *,
                        host_probe: Callable[[Path], dict[str, bool]] = _default_host_probe,
                        evidence_probe: Callable[[Path], dict[str, Any]] = _verify_gate,
                        sidecar_validator: Callable[[bytes, Path], dict[str, Any]] = _validate_sidecar,
                        expected: dict[str, str] | None = None) -> dict[str, Any]:
    """Read-only validation entrypoint, injectable for isolated synthetic fixtures."""
    expected = expected or {
        "source_sha": SOURCE_SHA, "run_id": DEPLOY_RUN_ID, "run_attempt": DEPLOY_RUN_ATTEMPT,
        "slug": RELEASE_SLUG, "install_operation_id": INSTALL_OPERATION_ID,
        "transaction_sha256": OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
        "sidecar_sha256": SIDECAR_SHA256, "gate_operation_id": GATE_OPERATION_ID,
    }
    _validate_constants(expected, recovery_run_id, recovery_run_attempt)
    state, _meta, _raw = _fixed_state(app_dir, expected, host_probe=host_probe,
                                      evidence_probe=evidence_probe, sidecar_validator=sidecar_validator,
                                      require_sidecar=True)
    return _marker("checked", "eligible", recovery_run_id, recovery_run_attempt, None,
                   write_performed="false")


def _rename_noreplace(source: Path, target: Path, *,
                      collision_reason: str = "archive_exists",
                      failure_reason: str = "archive_move_failed") -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        _fail("noreplace_unavailable")
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    renameat2.restype = ctypes.c_int
    result = renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)  # RENAME_NOREPLACE
    if result != 0:
        err = ctypes.get_errno()
        _fail(collision_reason if err == 17 else failure_reason)


def _write_durable(path: Path, raw: bytes) -> None:
    pending_path = path.with_name(PENDING_DISPOSITION_NAME)
    fd: int | None = None
    created = False
    created_identity: tuple[int, int] | None = None
    try:
        fd = os.open(pending_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
        created = True
        info = os.fstat(fd)
        created_identity = (info.st_dev, info.st_ino)
        try:
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    _fail("disposition_write")
                view = view[written:]
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        finally:
            closing_fd = fd
            fd = None
            os.close(closing_fd)
        _rename_noreplace(
            pending_path, path,
            collision_reason="disposition_write",
            failure_reason="disposition_write",
        )
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except DispositionError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            _discard_incomplete_pending(pending_path, created_identity)
            exc.write_performed = "true"
        raise
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            _discard_incomplete_pending(pending_path, created_identity)
        raise DispositionError("disposition_write", write_performed="true" if created else "false") from exc


def _discard_incomplete_pending(path: Path, identity: tuple[int, int] | None) -> None:
    """Remove only this call's incomplete private temp, leaving retry safe."""
    if identity is None:
        return
    try:
        current = path.lstat()
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != 0 or current.st_gid != 0
                or stat.S_IMODE(current.st_mode) != 0o600 or current.st_nlink != 1
                or (current.st_dev, current.st_ino) != identity):
            return
        os.unlink(path)
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        # A failed cleanup stays visible as a conflicting path and cannot be
        # mistaken for a valid receipt by the next invocation.
        return


def _read_existing_disposition(path: Path, archive_path: Path, *, recovery_run_id: str,
                               recovery_run_attempt: str, app_dir: Path,
                               sidecar_validator: Callable[[bytes, Path], dict[str, Any]]) -> str:
    raw, _ = _read_pinned(archive_path, digest=SIDECAR_SHA256, limit=MAX_SIDECAR_BYTES)
    sidecar_validator(raw, app_dir)
    receipt_raw, _ = _read_pinned(path, digest=None, limit=MAX_RECEIPT_BYTES)
    receipt = _json(receipt_raw, "disposition_json")
    required = {
        "schema", "kind", "status", "reason", "source_sha", "deployment_run_id",
        "deployment_run_attempt", "release_slug", "recovery_run_id", "recovery_run_attempt",
        "install_operation_id", "gate_operation_id", "observed_pre_resume_transaction_sha256",
        "sidecar_sha256", "archived_sidecar_device", "archived_sidecar_inode",
        "archived_sidecar_mode", "archived_sidecar_owner", "opened_gate_sha256", "stage_sha256",
        "host_proof_sha256", "candidate_ci_receipt_sha256", "baseline_ci_receipt_sha256",
        "baseline_compatibility_sha256", "archived_unix_ns",
    }
    if (set(receipt) != required or _canonical(receipt) != receipt_raw or receipt.get("schema") != 1
            or receipt.get("kind") != "platform-systemd-sidecar-disposition"
            or receipt.get("status") != "archived" or receipt.get("reason") != "committed_p12_resume"
            or receipt.get("source_sha") != SOURCE_SHA or receipt.get("deployment_run_id") != DEPLOY_RUN_ID
            or receipt.get("deployment_run_attempt") != DEPLOY_RUN_ATTEMPT
            or receipt.get("release_slug") != RELEASE_SLUG
            or not isinstance(receipt.get("recovery_run_id"), str)
            or not isinstance(receipt.get("recovery_run_attempt"), str)
            or not DECIMAL.fullmatch(receipt.get("recovery_run_id", ""))
            or not DECIMAL.fullmatch(receipt.get("recovery_run_attempt", ""))
            or receipt.get("recovery_run_id") != recovery_run_id
            or int(receipt["recovery_run_attempt"]) > int(recovery_run_attempt)
            or receipt.get("install_operation_id") != INSTALL_OPERATION_ID
            or receipt.get("gate_operation_id") != GATE_OPERATION_ID
            or receipt.get("observed_pre_resume_transaction_sha256") != OBSERVED_PRE_RESUME_TRANSACTION_SHA256
            or receipt.get("sidecar_sha256") != SIDECAR_SHA256
            or receipt.get("opened_gate_sha256") != OPENED_GATE_SHA256
            or receipt.get("stage_sha256") != STAGE_SHA256
            or receipt.get("host_proof_sha256") != HOST_PROOF_SHA256
            or receipt.get("candidate_ci_receipt_sha256") != CANDIDATE_CI_RECEIPT_SHA256
            or receipt.get("baseline_ci_receipt_sha256") != BASELINE_CI_RECEIPT_SHA256
            or receipt.get("baseline_compatibility_sha256") != BASELINE_COMPATIBILITY_SHA256
            or type(receipt.get("archived_sidecar_owner")) is not int or receipt["archived_sidecar_owner"] != 0
            or receipt.get("archived_sidecar_mode") != 0o600
            or type(receipt.get("archived_sidecar_device")) is not int or receipt["archived_sidecar_device"] < 0
            or type(receipt.get("archived_sidecar_inode")) is not int or receipt["archived_sidecar_inode"] <= 0
            or type(receipt.get("archived_unix_ns")) is not int or receipt["archived_unix_ns"] <= 0):
        _fail("disposition_binding")
    archive_meta = archive_path.lstat()
    if (archive_meta.st_dev != receipt["archived_sidecar_device"]
            or archive_meta.st_ino != receipt["archived_sidecar_inode"]):
        _fail("disposition_archive_identity")
    return hashlib.sha256(receipt_raw).hexdigest()


def _validate_archive_layout(app_dir: Path) -> None:
    """Validate the fixed archive parents and incident directory without writes."""
    shared = app_dir / "shared"
    try:
        expected_device = shared.stat().st_dev
    except OSError:
        _fail("archive_directory")
    directories = (
        app_dir / "shared" / "recovery-dispositions",
        app_dir / "shared" / "recovery-dispositions" / "systemd-sidecars",
        app_dir / ARCHIVE_ROOT / INSTALL_OPERATION_ID,
    )
    for directory in directories:
        if not os.path.lexists(directory):
            break
        try:
            info = directory.lstat()
            resolved = directory.resolve(strict=True)
        except OSError:
            _fail("archive_directory")
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != expected_device
                or resolved != directory):
            _fail("archive_directory")
    incident_dir = directories[-1]
    if os.path.lexists(incident_dir):
        try:
            names = {path.name for path in incident_dir.iterdir()}
        except OSError:
            _fail("archive_directory")
        if not names.issubset({"systemd-state.json", "disposition.json", PENDING_DISPOSITION_NAME}):
            _fail("archive_identity")
        pending = incident_dir / PENDING_DISPOSITION_NAME
        if os.path.lexists(pending):
            try:
                _read_pinned(pending, digest=None, limit=MAX_RECEIPT_BYTES, allow_empty=True)
            except DispositionError:
                _fail("disposition_write")


def _discard_stale_pending_disposition(path: Path, writes: _WriteOutcome) -> None:
    raw, observed = _read_pinned(path, digest=None, limit=MAX_RECEIPT_BYTES, allow_empty=True)
    del raw
    current = path.lstat()
    if (current.st_dev, current.st_ino, current.st_uid, current.st_gid,
            stat.S_IMODE(current.st_mode), current.st_nlink, current.st_size,
            current.st_mtime_ns, current.st_ctime_ns) != (
                observed.st_dev, observed.st_ino, observed.st_uid, observed.st_gid,
                stat.S_IMODE(observed.st_mode), observed.st_nlink, observed.st_size,
                observed.st_mtime_ns, observed.st_ctime_ns):
        _fail("file_changed")
    writes.begin()
    try:
        os.unlink(path)
        writes.completed()
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        _fail("disposition_write")


def retire_p12_sidecar(app_dir: Path, recovery_run_id: str, recovery_run_attempt: str, *,
                       host_probe: Callable[[Path], dict[str, bool]] = _default_host_probe,
                       evidence_probe: Callable[[Path], dict[str, Any]] = _verify_gate,
                       sidecar_validator: Callable[[bytes, Path], dict[str, Any]] = _validate_sidecar,
                       expected: dict[str, str] | None = None) -> dict[str, Any]:
    """Archive the exact sidecar once; enclosing signed controller owns locks."""
    writes = _WriteOutcome()
    try:
        return _retire_p12_sidecar(app_dir, recovery_run_id, recovery_run_attempt,
                                   host_probe=host_probe, evidence_probe=evidence_probe,
                                   sidecar_validator=sidecar_validator, expected=expected,
                                   writes=writes)
    except DispositionError as exc:
        if exc.write_performed == "true":
            writes.completed()
        exc.write_performed = writes.value
        raise
    except Exception as exc:
        raise DispositionError("state_unavailable", write_performed=writes.value) from exc


class _WriteOutcome:
    """Track observed writes and distinguish them from interrupted syscalls."""

    def __init__(self) -> None:
        self.value = "false"
        self.observed = False

    def begin(self) -> None:
        if not self.observed:
            self.value = "unknown"

    def completed(self) -> None:
        self.observed = True
        self.value = "true"

    def definitely_not_written(self) -> None:
        if not self.observed:
            self.value = "false"


def _retire_p12_sidecar(app_dir: Path, recovery_run_id: str, recovery_run_attempt: str, *,
                        host_probe: Callable[[Path], dict[str, bool]],
                        evidence_probe: Callable[[Path], dict[str, Any]],
                        sidecar_validator: Callable[[bytes, Path], dict[str, Any]],
                        expected: dict[str, str] | None,
                        writes: _WriteOutcome) -> dict[str, Any]:
    """Implementation split lets the public wrapper report partial-write state."""
    expected = expected or {
        "source_sha": SOURCE_SHA, "run_id": DEPLOY_RUN_ID, "run_attempt": DEPLOY_RUN_ATTEMPT,
        "slug": RELEASE_SLUG, "install_operation_id": INSTALL_OPERATION_ID,
        "transaction_sha256": OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
        "sidecar_sha256": SIDECAR_SHA256, "gate_operation_id": GATE_OPERATION_ID,
    }
    _validate_constants(expected, recovery_run_id, recovery_run_attempt)
    sidecar_path = app_dir / "shared" / ".release-systemd-state.json"
    archive_path = app_dir / ARCHIVE_ROOT / INSTALL_OPERATION_ID / "systemd-state.json"
    disposition_path = app_dir / ARCHIVE_ROOT / INSTALL_OPERATION_ID / "disposition.json"
    pending_path = app_dir / ARCHIVE_ROOT / INSTALL_OPERATION_ID / PENDING_DISPOSITION_NAME
    source_exists = os.path.lexists(sidecar_path)
    archive_exists = os.path.lexists(archive_path)
    disposition_exists = os.path.lexists(disposition_path)
    pending_exists = os.path.lexists(pending_path)
    _validate_archive_layout(app_dir)
    if source_exists and (archive_exists or disposition_exists or pending_exists):
        _fail("archive_exists")
    if not source_exists and not archive_exists and (disposition_exists or pending_exists):
        _fail("disposition_binding")
    if not source_exists and archive_exists and disposition_exists and pending_exists:
        _fail("archive_exists")
    if not source_exists and archive_exists and pending_exists and not disposition_exists:
        _state, _meta, archived_raw = _fixed_state(
            app_dir, expected, host_probe=host_probe, evidence_probe=evidence_probe,
            sidecar_validator=sidecar_validator, require_sidecar=False,
            allow_pending_disposition=True,
        )
        if archived_raw is None:
            _fail("archive_identity")
        _discard_stale_pending_disposition(pending_path, writes)
        pending_exists = False
    if not source_exists and archive_exists and disposition_exists:
        _state, _meta, _raw = _fixed_state(app_dir, expected, host_probe=host_probe,
                                           evidence_probe=evidence_probe, sidecar_validator=sidecar_validator,
                                           require_sidecar=False)
        receipt_sha = _read_existing_disposition(
            disposition_path, archive_path, recovery_run_id=recovery_run_id,
            recovery_run_attempt=recovery_run_attempt, app_dir=app_dir,
            sidecar_validator=sidecar_validator,
        )
        return _marker("already_archived", "committed_p12_resume", recovery_run_id,
                       recovery_run_attempt, receipt_sha, write_performed="false")
    if not source_exists and archive_exists and not disposition_exists and not pending_exists:
        _state, _meta, archived_raw = _fixed_state(
            app_dir, expected, host_probe=host_probe, evidence_probe=evidence_probe,
            sidecar_validator=sidecar_validator, require_sidecar=False,
        )
        if archived_raw is None:
            _fail("archive_identity")
        archive_meta = archive_path.lstat()
        disposition_raw = _build_disposition(recovery_run_id, recovery_run_attempt, archive_meta)
        writes.begin()
        _write_durable(disposition_path, disposition_raw)
        writes.completed()
        _fixed_state(app_dir, expected, host_probe=host_probe, evidence_probe=evidence_probe,
                     sidecar_validator=sidecar_validator, require_sidecar=False)
        digest = hashlib.sha256(disposition_raw).hexdigest()
        _read_pinned(disposition_path, digest=digest, limit=MAX_RECEIPT_BYTES)
        return _marker("archived", "committed_p12_resume", recovery_run_id,
                       recovery_run_attempt, digest, write_performed=writes.value)
    state, metadata, raw = _fixed_state(app_dir, expected, host_probe=host_probe,
                                        evidence_probe=evidence_probe, sidecar_validator=sidecar_validator,
                                        require_sidecar=True)
    assert metadata is not None and raw is not None
    source = app_dir / "shared" / ".release-systemd-state.json"
    archive_path: Path = state["archive_path"]
    disposition_path: Path = state["disposition_path"]
    archive_dir = archive_path.parent
    # Create each missing directory with private permissions; reject symlink,
    # writable-by-group/world, or cross-device locations.
    root = app_dir / "shared"
    for directory in (root / "recovery-dispositions", root / "recovery-dispositions" / "systemd-sidecars", archive_dir):
        try:
            if not directory.exists():
                writes.begin()
                try:
                    os.mkdir(directory, 0o700)
                except FileExistsError:
                    writes.definitely_not_written()
                else:
                    writes.completed()
                parent_fd = os.open(directory.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
                try:
                    os.fsync(parent_fd)
                finally:
                    os.close(parent_fd)
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                    or stat.S_IMODE(info.st_mode) != 0o700 or info.st_dev != metadata.st_dev):
                _fail("archive_directory")
        except OSError:
            _fail("archive_directory")
    writes.begin()
    try:
        _rename_noreplace(source, archive_path)
    except DispositionError:
        writes.definitely_not_written()
        raise
    writes.completed()
    for directory in (source.parent, archive_dir):
        dfd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    moved_raw, moved_meta = _read_pinned(archive_path, digest=SIDECAR_SHA256, limit=MAX_SIDECAR_BYTES)
    if (moved_raw != raw or (moved_meta.st_dev, moved_meta.st_ino) != (metadata.st_dev, metadata.st_ino)):
        _fail("archive_identity")
    disposition_raw = _build_disposition(recovery_run_id, recovery_run_attempt, moved_meta)
    writes.begin()
    _write_durable(disposition_path, disposition_raw)
    writes.completed()
    # Revalidate every live binding after the move; permit only the exact
    # archived bytes and matching durable record now that the source is gone.
    _fixed_state(app_dir, expected, host_probe=host_probe, evidence_probe=evidence_probe,
                 sidecar_validator=sidecar_validator,
                 require_sidecar=False)
    receipt_raw, _ = _read_pinned(disposition_path, digest=hashlib.sha256(disposition_raw).hexdigest(), limit=MAX_RECEIPT_BYTES)
    if receipt_raw != disposition_raw:
        _fail("disposition_postcondition")
    return _marker("archived", "committed_p12_resume", recovery_run_id, recovery_run_attempt,
                   hashlib.sha256(disposition_raw).hexdigest(), write_performed=writes.value)


def _build_disposition(recovery_run_id: str, recovery_run_attempt: str,
                       moved_meta: os.stat_result) -> bytes:
    disposition = {
        "schema": 1, "kind": "platform-systemd-sidecar-disposition",
        "status": "archived", "reason": "committed_p12_resume",
        "source_sha": SOURCE_SHA, "deployment_run_id": DEPLOY_RUN_ID,
        "deployment_run_attempt": DEPLOY_RUN_ATTEMPT, "release_slug": RELEASE_SLUG,
        "recovery_run_id": recovery_run_id, "recovery_run_attempt": recovery_run_attempt,
        "install_operation_id": INSTALL_OPERATION_ID, "gate_operation_id": GATE_OPERATION_ID,
        "observed_pre_resume_transaction_sha256": OBSERVED_PRE_RESUME_TRANSACTION_SHA256,
        "sidecar_sha256": SIDECAR_SHA256, "archived_sidecar_device": moved_meta.st_dev,
        "archived_sidecar_inode": moved_meta.st_ino, "archived_sidecar_mode": stat.S_IMODE(moved_meta.st_mode),
        "archived_sidecar_owner": moved_meta.st_uid, "opened_gate_sha256": OPENED_GATE_SHA256,
        "stage_sha256": STAGE_SHA256, "host_proof_sha256": HOST_PROOF_SHA256,
        "candidate_ci_receipt_sha256": CANDIDATE_CI_RECEIPT_SHA256,
        "baseline_ci_receipt_sha256": BASELINE_CI_RECEIPT_SHA256,
        "baseline_compatibility_sha256": BASELINE_COMPATIBILITY_SHA256,
        "archived_unix_ns": time.time_ns(),
    }
    return _canonical(disposition)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check-p12-orphaned", "retire-p12-orphaned"):
        cmd = commands.add_parser(name)
        cmd.add_argument("--app-dir", type=Path, required=True)
        cmd.add_argument("--expected-source-sha", required=True)
        cmd.add_argument("--expected-run-id", required=True)
        cmd.add_argument("--expected-run-attempt", required=True)
        cmd.add_argument("--expected-slug", required=True)
        cmd.add_argument("--expected-install-operation-id", required=True)
        cmd.add_argument("--expected-transaction-sha256", required=True)
        cmd.add_argument("--expected-sidecar-sha256", required=True)
        cmd.add_argument("--expected-gate-operation-id", required=True)
        cmd.add_argument("--recovery-run-id", required=True)
        cmd.add_argument("--recovery-run-attempt", required=True)
    return parser


def _validate_recovery_context(app_dir: Path) -> None:
    trusted_generation = os.environ.get("RECOVERY_TRUSTED_GENERATION", "")
    if (os.geteuid() != 0 or app_dir != APP_DIR
            or os.environ.get("PLATFORM_RELEASE_LOCK_SUPERVISED") != "1"
            or os.environ.get("PLATFORM_RETAINED_LOAD_LOCK_SUPERVISED") != "1"
            or not trusted_generation
            or Path(trusted_generation) != Path(__file__).resolve().parent):
        _fail("production_context")
    generation_tools = Path(trusted_generation)
    generation_meta = generation_tools.lstat()
    if (not stat.S_ISDIR(generation_meta.st_mode) or generation_meta.st_uid != 0
            or stat.S_IMODE(generation_meta.st_mode) != 0o555
            or generation_tools.resolve(strict=True) != generation_tools):
        _fail("production_context")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        _validate_recovery_context(args.app_dir)
        expected = {
            "source_sha": args.expected_source_sha, "run_id": args.expected_run_id,
            "run_attempt": args.expected_run_attempt, "slug": args.expected_slug,
            "install_operation_id": args.expected_install_operation_id,
            "transaction_sha256": args.expected_transaction_sha256,
            "sidecar_sha256": args.expected_sidecar_sha256,
            "gate_operation_id": args.expected_gate_operation_id,
        }
        if args.command == "check-p12-orphaned":
            marker = inspect_p12_sidecar(args.app_dir, args.recovery_run_id, args.recovery_run_attempt, expected=expected)
        else:
            marker = retire_p12_sidecar(args.app_dir, args.recovery_run_id, args.recovery_run_attempt, expected=expected)
        print("RELEASE_SYSTEMD_SIDECAR " + " ".join(f"{key}={value if value is not None else 'unavailable'}" for key, value in marker.items()))
        return 0
    except DispositionError as exc:
        marker = _marker("failed", exc.reason, getattr(args, "recovery_run_id", "0"),
                         getattr(args, "recovery_run_attempt", "0"), None,
                         write_performed=exc.write_performed)
        print("RELEASE_SYSTEMD_SIDECAR " + " ".join(f"{key}={value if value is not None else 'unavailable'}" for key, value in marker.items()))
        return 1
    except Exception:
        marker = _marker("failed", "state_unavailable", getattr(args, "recovery_run_id", "0"),
                         getattr(args, "recovery_run_attempt", "0"), None,
                         write_performed="unknown")
        print("RELEASE_SYSTEMD_SIDECAR " + " ".join(f"{key}={value if value is not None else 'unavailable'}" for key, value in marker.items()))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
