#!/usr/bin/env python3
"""Validate and persist an exact candidate acceptance receipt on production.

The dispatcher calls this only after it has authenticated and unpacked the
workflow artifact.  The module rebinds every receipt identity to fixed
dispatcher arguments, then stores the exact bytes under a content address.
It grants no routing or deployment authority.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import sys
from typing import Any


APP_DIR = Path("/opt/oldsparky/platform")
PUBLIC_VHOST_PATH = Path("/etc/nginx/sites-available/deadlock-platform")
PUBLIC_GATE_SNIPPET_PATH = Path("/etc/nginx/snippets/oldsparky-public-gate.conf")
SYSTEMD_STATE_HELPER_PATH = Path(__file__).resolve().with_name("platform_release_systemd_state.py")
MAX_RECEIPT_BYTES = 1_000_000
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DECIMAL_RE = re.compile(r"^[1-9][0-9]{0,31}$")
SLUG_RE = re.compile(r"^gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})$")
EXPECTED_KEYS = frozenset({
    "schema_version", "kind", "status", "source_sha", "release_slug",
    "artifact_sha256", "outer_artifact_id", "outer_artifact_digest",
    "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
    "classifier_run_attempt", "security_provenance_digest",
    "baseline_runtime_proof_digest", "public_source_id",
    "public_fixture_manifest_sha256", "journey_report_sha256",
    "cleanup_receipt_sha256", "journeys", "test_counts", "checks",
})
PUBLIC_JOURNEYS = (
    "candidate:artifact-identity",
    "candidate:anonymous-public-routes",
    "candidate:public-content-rendering",
)
PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
EXPECTED_JOURNEYS = tuple(
    f"{journey}@{project}" for project in PROJECTS for journey in PUBLIC_JOURNEYS
) + ("candidate:user-workflow@desktop-chromium",)
EXPECTED_COUNTS = {
    "total": 10,
    "passed": 10,
    "failed": 0,
    "skipped": 0,
    "flaky": 0,
}
EXPECTED_CHECKS = frozenset({
    "artifact_identity", "isolated_database_migration", "candidate_api_and_web",
    "canonical_tls_and_sni", "candidate_static_assets", "public_patch_source",
    "public_icon_reachability", "authenticated_user_journeys", "fixture_cleanup",
})
EXPECTED_HOST_CHECKS = frozenset({
    "api_health_live", "api_health_ready", "api_root_json", "web_root_bounded",
    "canonical_host_sni", "candidate_static_digest", "candidate_nginx_config_valid",
    "final_service_config", "profiler_unset", "maintenance_all_routes_closed",
    "public_candidate_unreachable", "read_only_probe_set",
})
PUBLIC_SOURCE = "https://old-sparky.com/api/v1/content/patch-index"


class ReceiptError(ValueError):
    """A bounded, non-sensitive receipt refusal."""

    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(stage)


def _stop(stage: str) -> None:
    raise ReceiptError(stage)


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _stop("candidate_receipt_duplicate_key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> None:
    _stop("candidate_receipt_non_json_number")


def _json_bytes(value: dict[str, Any]) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and HEX_RE.fullmatch(value) is not None


def _validate_expected(expected: dict[str, str]) -> None:
    if not SHA_RE.fullmatch(expected["source_sha"]):
        _stop("candidate_expected_source_sha_invalid")
    match = SLUG_RE.fullmatch(expected["release_slug"])
    if (
        match is None
        or match.group(1) != expected["archive_origin_run_id"]
        or match.group(2) != expected["archive_origin_run_attempt"]
        or match.group(3) != expected["source_sha"][:12]
    ):
        _stop("candidate_expected_release_identity_invalid")
    for field in (
        "outer_artifact_id", "archive_origin_run_id", "archive_origin_run_attempt",
        "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
        "classifier_run_attempt",
    ):
        if not DECIMAL_RE.fullmatch(expected[field]):
            _stop("candidate_expected_run_identity_invalid")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected["outer_artifact_digest"]):
        _stop("candidate_expected_outer_artifact_digest_invalid")
    for field in ("security_provenance_digest", "baseline_proof_digest"):
        if expected[field] != "none" and not (
            HEX_RE.fullmatch(expected[field])
            or re.fullmatch(r"sha256:[0-9a-f]{64}", expected[field])
        ):
            _stop("candidate_expected_proof_digest_invalid")
    if not HEX_RE.fullmatch(expected["archive_sha256"]):
        _stop("candidate_expected_archive_digest_invalid")
    if not HEX_RE.fullmatch(expected["candidate_receipt_sha256"]):
        _stop("candidate_expected_receipt_digest_invalid")


def validate_receipt(raw: bytes, *, expected: dict[str, str]) -> dict[str, Any]:
    """Validate exact candidate gate bytes against dispatcher-owned identity."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_RECEIPT_BYTES:
        _stop("candidate_receipt_size_invalid")
    _validate_expected(expected)
    try:
        text = raw.decode("utf-8", errors="strict")
        value = json.loads(text, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except ReceiptError:
        raise
    except (UnicodeError, json.JSONDecodeError):
        _stop("candidate_receipt_json_invalid")
    if not isinstance(value, dict) or set(value) != EXPECTED_KEYS:
        _stop("candidate_receipt_fields_invalid")
    if _json_bytes(value) != raw:
        _stop("candidate_receipt_encoding_invalid")
    if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
        _stop("candidate_receipt_schema_invalid")
    if value.get("kind") != "platform-candidate-acceptance" or value.get("status") != "passed":
        _stop("candidate_receipt_status_invalid")

    bindings = {
        "source_sha": expected["source_sha"],
        "release_slug": expected["release_slug"],
        "artifact_sha256": expected["archive_sha256"],
        "outer_artifact_id": expected["outer_artifact_id"],
        "outer_artifact_digest": expected["outer_artifact_digest"],
        "workflow_run_id": expected["workflow_run_id"],
        "workflow_run_attempt": expected["workflow_run_attempt"],
        "classifier_run_id": expected["classifier_run_id"],
        "classifier_run_attempt": expected["classifier_run_attempt"],
    }
    if any(type(value.get(key)) is not str or value[key] != wanted for key, wanted in bindings.items()):
        _stop("candidate_receipt_source_or_run_binding_invalid")
    for key, expected_key in (
        ("security_provenance_digest", "security_provenance_digest"),
        ("baseline_runtime_proof_digest", "baseline_proof_digest"),
    ):
        supplied = expected[expected_key]
        bound = None if supplied == "none" else supplied
        if value.get(key) != bound:
            _stop("candidate_receipt_proof_binding_invalid")

    for key in (
        "artifact_sha256", "public_fixture_manifest_sha256",
        "journey_report_sha256", "cleanup_receipt_sha256",
    ):
        if not _is_sha256(value.get(key)):
            _stop("candidate_receipt_content_digest_invalid")
    if hashlib.sha256(raw).hexdigest() != expected["candidate_receipt_sha256"]:
        _stop("candidate_receipt_artifact_digest_binding_invalid")
    if value.get("public_source_id") != PUBLIC_SOURCE:
        _stop("candidate_receipt_public_source_invalid")
    if value.get("journeys") != list(EXPECTED_JOURNEYS):
        _stop("candidate_receipt_journey_coverage_invalid")
    counts = value.get("test_counts")
    if (
        not isinstance(counts, dict)
        or set(counts) != set(EXPECTED_COUNTS)
        or any(type(counts.get(key)) is not int for key in EXPECTED_COUNTS)
        or counts != EXPECTED_COUNTS
    ):
        _stop("candidate_receipt_test_counts_invalid")
    checks = value.get("checks")
    if (
        not isinstance(checks, dict)
        or set(checks) != EXPECTED_CHECKS
        or any(type(result) is not str or result != "passed" for result in checks.values())
    ):
        _stop("candidate_receipt_checks_invalid")
    return value


def _safe_directory(path: Path, *, create: bool) -> os.stat_result:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if not create:
            _stop("candidate_receipt_store_directory_missing")
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        except OSError:
            _stop("candidate_receipt_store_directory_create_failed")
        try:
            metadata = path.lstat()
        except OSError:
            _stop("candidate_receipt_store_directory_unavailable")
        if stat.S_IMODE(metadata.st_mode) != 0o700:
            _stop("candidate_receipt_store_directory_mode_invalid")
    except OSError:
        _stop("candidate_receipt_store_directory_unavailable")
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        _stop("candidate_receipt_store_directory_unsafe")
    return metadata


def _ensure_store_dir(path: Path, *, final_mode: int = 0o700) -> None:
    # Walk from the trusted absolute root so no existing component can be a
    # symlink or a non-root writable directory.
    if not path.is_absolute():
        _stop("candidate_receipt_store_path_not_absolute")
    current = Path("/")
    for component in path.parts[1:]:
        current = current / component
        _safe_directory(current, create=current == path or current == path.parent)
    metadata = path.lstat()
    if stat.S_IMODE(metadata.st_mode) != final_mode or metadata.st_uid != 0 or metadata.st_gid != 0:
        _stop("candidate_receipt_store_directory_mode_invalid")
    if path.name != "shared":
        for private_directory in (path.parent, path):
            private_metadata = private_directory.lstat()
            if (
                not stat.S_ISDIR(private_metadata.st_mode)
                or private_metadata.st_uid != 0
                or private_metadata.st_gid != 0
                or stat.S_IMODE(private_metadata.st_mode) != 0o700
            ):
                _stop("candidate_receipt_store_directory_mode_invalid")


def _write_all(fd: int, raw: bytes) -> None:
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            _stop("candidate_receipt_store_write_failed")
        view = view[written:]


def _read_existing(path: Path, *, expected_raw: bytes) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        _stop("candidate_receipt_existing_entry_unreadable")
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
            or before.st_size != len(expected_raw)
        ):
            _stop("candidate_receipt_existing_entry_unsafe")
        chunks: list[bytes] = []
        remaining = len(expected_raw) + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if b"".join(chunks) != expected_raw:
            _stop("candidate_receipt_content_address_collision")
        after = os.fstat(fd)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            _stop("candidate_receipt_existing_entry_changed")
    finally:
        os.close(fd)


def _persist(raw: bytes, *, store_dir: Path, slug: str, digest: str,
             collection: str = "candidate-acceptance") -> Path:
    if collection not in {"candidate-acceptance", "baseline-compatibility"}:
        _stop("candidate_receipt_store_collection_invalid")
    directory = store_dir / collection / slug
    _ensure_store_dir(directory)
    path = directory / f"{digest}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        _read_existing(path, expected_raw=raw)
        return path
    except OSError:
        _stop("candidate_receipt_store_create_failed")
    try:
        os.fchown(fd, 0, 0)
        os.fchmod(fd, 0o600)
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_gid != 0 or stat.S_IMODE(metadata.st_mode) != 0o600 or metadata.st_nlink != 1:
            _stop("candidate_receipt_store_file_unsafe")
        _write_all(fd, raw)
        os.fsync(fd)
    except OSError:
        _stop("candidate_receipt_store_write_failed")
    finally:
        os.close(fd)
    try:
        directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        _read_existing(path, expected_raw=raw)
    except OSError:
        _stop("candidate_receipt_store_sync_failed")
    return path


def read_private_input(path: Path) -> bytes:
    if not path.is_absolute():
        _stop("candidate_receipt_input_path_not_absolute")
    current = Path("/")
    for component in path.parts[1:-1]:
        current = current / component
        try:
            metadata = current.lstat()
        except OSError:
            _stop("candidate_receipt_input_parent_unavailable")
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            _stop("candidate_receipt_input_parent_unsafe")
    try:
        before_path = path.lstat()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        _stop("candidate_receipt_input_unavailable")
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != 0
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_nlink != 1
            or before.st_size < 1
            or before.st_size > MAX_RECEIPT_BYTES
            or (before.st_dev, before.st_ino) != (before_path.st_dev, before_path.st_ino)
        ):
            _stop("candidate_receipt_input_unsafe")
        chunks: list[bytes] = []
        remaining = MAX_RECEIPT_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(fd)
        if len(raw) > MAX_RECEIPT_BYTES or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or len(raw) != before.st_size:
            _stop("candidate_receipt_input_changed")
        return raw
    finally:
        os.close(fd)


def verify_and_store_bytes(*, app_dir: Path, raw: bytes, expected: dict[str, str]) -> dict[str, str]:
    if os.geteuid() != 0:
        _stop("candidate_receipt_root_required")
    if app_dir != APP_DIR:
        _stop("candidate_receipt_app_dir_invalid")
    value = validate_receipt(raw, expected=expected)
    digest = hashlib.sha256(raw).hexdigest()
    store_root = app_dir / "shared"
    try:
        store_mode = stat.S_IMODE(store_root.lstat().st_mode)
    except OSError:
        _stop("candidate_receipt_store_directory_unavailable")
    _ensure_store_dir(store_root, final_mode=store_mode)
    destination = _persist(raw, store_dir=store_root, slug=value["release_slug"], digest=digest)
    return {
        "path": str(destination),
        "sha256": digest,
        "source_sha": value["source_sha"],
        "release_slug": value["release_slug"],
        "artifact_sha256": value["artifact_sha256"],
    }


BASELINE_COMPATIBILITY_KEYS = frozenset({"schema_version", "kind", "status", "baseline", "candidate", "alembic", "checks"})
COMPATIBILITY_IDENTITY_KEYS = frozenset({"source_sha", "release_slug", "artifact_sha256", "release_json_sha256", "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt"})
COMPATIBILITY_ALEMBIC_KEYS = frozenset({"baseline_head", "candidate_head", "baseline_revisions_sha256", "candidate_revisions_sha256", "revision_count"})
COMPATIBILITY_CHECKS = {
    "authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
    "single_alembic_head": "passed", "exact_revision_inventory": "passed",
}


def verify_and_store_baseline_compatibility(*, app_dir: Path, raw: bytes,
                                            receipt_sha256: str,
                                            baseline: dict[str, str],
                                            candidate: dict[str, str],
                                            persist: bool = True) -> dict[str, str]:
    """Persist the authenticated, exact E-to-P schema compatibility proof."""
    if os.geteuid() != 0 or app_dir != APP_DIR:
        _stop("baseline_compatibility_store_authority_invalid")
    if len(raw) > MAX_RECEIPT_BYTES or not raw or not HEX_RE.fullmatch(receipt_sha256):
        _stop("baseline_compatibility_receipt_size_or_digest_invalid")
    value = _strict_json(raw, "baseline_compatibility_receipt_json_invalid")
    if _json_bytes(value) != raw or hashlib.sha256(raw).hexdigest() != receipt_sha256:
        _stop("baseline_compatibility_receipt_digest_invalid")
    if (
        set(value) != BASELINE_COMPATIBILITY_KEYS
        or type(value.get("schema_version")) is not int or value.get("schema_version") != 1
        or value.get("kind") != "platform-candidate-baseline-compatibility"
        or value.get("status") != "passed"
    ):
        _stop("baseline_compatibility_receipt_schema_invalid")
    for key, expected in (("baseline", baseline), ("candidate", candidate)):
        identity = value.get(key)
        if not isinstance(identity, dict) or set(identity) != COMPATIBILITY_IDENTITY_KEYS:
            _stop("baseline_compatibility_identity_invalid")
        slug = identity.get("release_slug")
        match = SLUG_RE.fullmatch(slug) if isinstance(slug, str) else None
        if (
            any(type(identity.get(field)) is not str for field in COMPATIBILITY_IDENTITY_KEYS)
            or identity != expected or match is None
            or match.group(1) != identity.get("run_id")
            or match.group(2) != identity.get("run_attempt")
            or match.group(3) != identity.get("source_sha", "")[:12]
            or not SHA_RE.fullmatch(identity.get("source_sha", ""))
            or not HEX_RE.fullmatch(identity.get("artifact_sha256", ""))
            or not HEX_RE.fullmatch(identity.get("release_json_sha256", ""))
            or not re.fullmatch(r"[1-9][0-9]{0,31}", identity.get("outer_artifact_id", ""))
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity.get("outer_artifact_digest", ""))
        ):
            _stop("baseline_compatibility_identity_binding_invalid")
    alembic = value.get("alembic")
    if not isinstance(alembic, dict) or set(alembic) != COMPATIBILITY_ALEMBIC_KEYS:
        _stop("baseline_compatibility_alembic_schema_invalid")
    if (
        not isinstance(alembic.get("baseline_head"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alembic["baseline_head"])
        or alembic.get("baseline_head") != alembic.get("candidate_head")
        or not HEX_RE.fullmatch(alembic.get("baseline_revisions_sha256", ""))
        or alembic.get("baseline_revisions_sha256") != alembic.get("candidate_revisions_sha256")
        or not HEX_RE.fullmatch(alembic.get("candidate_revisions_sha256", ""))
        or type(alembic.get("revision_count")) is not int or alembic["revision_count"] < 0
    ):
        _stop("baseline_compatibility_alembic_binding_invalid")
    checks = value.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(COMPATIBILITY_CHECKS) or checks != COMPATIBILITY_CHECKS:
        _stop("baseline_compatibility_checks_invalid")
    shared = app_dir / "shared"
    try:
        shared_mode = stat.S_IMODE(shared.lstat().st_mode)
    except OSError:
        _stop("baseline_compatibility_store_unavailable")
    _ensure_store_dir(shared, final_mode=shared_mode)
    destination = shared / "baseline-compatibility" / baseline["release_slug"] / f"{receipt_sha256}.json"
    if persist:
        destination = _persist(
            raw, store_dir=shared, slug=baseline["release_slug"], digest=receipt_sha256,
            collection="baseline-compatibility",
        )
    else:
        _read_existing(destination, expected_raw=raw)
    return {"path": str(destination), "sha256": receipt_sha256}


def verify_and_store(*, app_dir: Path, receipt_input: Path, expected: dict[str, str]) -> dict[str, str]:
    return verify_and_store_bytes(
        app_dir=app_dir,
        raw=read_private_input(receipt_input),
        expected=expected,
    )


def _read_root_private(path: Path, *, limit: int, mode: int | None = 0o600) -> bytes:
    try:
        if not path.is_absolute():
            _stop("candidate_gate_file_path_invalid")
        current = Path("/")
        for component in path.parts[1:-1]:
            current = current / component
            component_info = current.lstat()
            if (
                not stat.S_ISDIR(component_info.st_mode) or stat.S_ISLNK(component_info.st_mode)
                or component_info.st_uid != 0 or component_info.st_gid != 0
                or component_info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            ):
                _stop("candidate_gate_parent_unsafe")
        parent = path.parent.lstat()
        if (
            not stat.S_ISDIR(parent.st_mode) or stat.S_ISLNK(parent.st_mode)
            or parent.st_uid != 0 or parent.st_gid != 0
            or parent.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        ):
            _stop("candidate_gate_parent_unsafe")
        path_before = path.lstat()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        _stop("candidate_gate_file_unavailable")
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
            or (mode is not None and stat.S_IMODE(before.st_mode) != mode) or before.st_nlink != 1
            or before.st_size < 1 or before.st_size > limit
            or (before.st_dev, before.st_ino) != (path_before.st_dev, path_before.st_ino)
        ):
            _stop("candidate_gate_file_unsafe")
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        after = os.fstat(fd)
        if (
            len(raw) != before.st_size
            or len(raw) > limit
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        ):
            _stop("candidate_gate_file_changed")
        return raw
    finally:
        os.close(fd)


def read_bound_host_proof(
    shared: Path, *, proof_name: str, proof_sha256: str,
    operation_id: str, kind: str,
) -> bytes:
    """Resolve one exact host proof from its canonical slot or digest archive."""
    archive_names = {
        ".candidate-host-gate.json": "candidate-host-evidence",
        ".baseline-current-host-gate.json": "baseline-current-host-evidence",
    }
    if (proof_name not in archive_names or not HEX_RE.fullmatch(proof_sha256)
            or re.fullmatch(r"[0-9a-f]{32}", operation_id) is None
            or kind not in {"platform-candidate-host-gate", "platform-baseline-current-host-gate"}):
        _stop("candidate_host_proof_expected_identity_invalid")
    canonical = shared / proof_name
    archive = shared / archive_names[proof_name] / f"{proof_sha256}.json"
    selected: Path = archive
    if os.path.lexists(canonical):
        canonical_raw = _read_root_private(canonical, limit=256_000)
        if hashlib.sha256(canonical_raw).hexdigest() == proof_sha256:
            selected = canonical
    raw = _read_root_private(selected, limit=256_000)
    if hashlib.sha256(raw).hexdigest() != proof_sha256:
        _stop("candidate_host_proof_digest_invalid")
    proof = _strict_json(raw, "candidate_host_proof_json_invalid")
    if proof.get("operation_id") != operation_id or proof.get("kind") != kind or proof.get("status") != "passed":
        _stop("candidate_host_proof_binding_invalid")
    return raw


def _strict_json(raw: bytes, stage: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except ReceiptError:
        raise
    except (UnicodeError, json.JSONDecodeError):
        _stop(stage)
    if not isinstance(value, dict):
        _stop(stage)
    return value


def _candidate_unit_config_digest(app_dir: Path) -> str:
    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
    return module["candidate_unit_config_digest"](app_dir)


def verify_opened_gate(*, app_dir: Path, source_sha: str, release_slug: str,
                       archive_sha256: str, candidate_receipt_sha256: str,
                       baseline_source_sha: str, baseline_release_slug: str,
                       baseline_archive_sha256: str, baseline_receipt_sha256: str,
                       baseline_compatibility_receipt_sha256: str) -> dict[str, str]:
    """Independently verify the durable opened gate after transaction cleanup."""
    if os.geteuid() != 0:
        _stop("candidate_gate_root_required")
    if app_dir != APP_DIR or not SHA_RE.fullmatch(source_sha):
        _stop("candidate_gate_expected_identity_invalid")
    slug_match = SLUG_RE.fullmatch(release_slug)
    if slug_match is None or slug_match.group(3) != source_sha[:12]:
        _stop("candidate_gate_expected_identity_invalid")
    if not HEX_RE.fullmatch(archive_sha256) or not HEX_RE.fullmatch(candidate_receipt_sha256):
        _stop("candidate_gate_expected_digest_invalid")
    baseline_match = SLUG_RE.fullmatch(baseline_release_slug)
    if (
        not SHA_RE.fullmatch(baseline_source_sha) or baseline_match is None
        or baseline_match.group(3) != baseline_source_sha[:12]
        or not HEX_RE.fullmatch(baseline_archive_sha256)
        or not HEX_RE.fullmatch(baseline_receipt_sha256)
        or not HEX_RE.fullmatch(baseline_compatibility_receipt_sha256)
    ):
        _stop("candidate_gate_expected_baseline_identity_invalid")

    shared = app_dir / "shared"
    gate_path = shared / ".release-public-gate.json"
    proof_path = shared / ".candidate-host-gate.json"
    gate_raw = _read_root_private(gate_path, limit=256_000)
    gate = _strict_json(gate_raw, "candidate_gate_receipt_json_invalid")
    gate_required = {
        "schema_version", "state", "operation", "operation_id", "app_dir", "current_before",
        "previous_before", "candidate_release", "candidate_source_sha", "candidate_artifact_sha256",
        "candidate_ci_receipt_sha256",
        "baseline_ci_receipt_sha256",
        "baseline_compatibility_receipt_sha256",
        "candidate_host_proof_sha256",
        "prior_open_receipt_sha256", "quiesce_state_sha256", "vhost_path", "vhost_before", "gate_snippet_before",
        "maintenance_sha256", "nginx_master_pid", "old_workers", "drain_timeout_seconds",
        "created_unix_ns", "closed_unix_ns", "maintenance_vhost_identity",
        "closed_receipt_sha256", "gate_snippet_current_identity", "nginx_generation_stop_proof",
        "opened_unix_ns", "candidate_vhost_identity", "gate_snippet_open_identity",
    }
    candidate_path = app_dir / "releases" / release_slug
    if (
        set(gate) != gate_required
        or type(gate.get("schema_version")) is not int
        or gate.get("schema_version") != 2 or gate.get("state") != "opened"
        or gate.get("operation") != "install" or gate.get("app_dir") != str(app_dir)
        or gate.get("candidate_release") != str(candidate_path)
        or gate.get("candidate_source_sha") != source_sha
        or gate.get("candidate_artifact_sha256") != archive_sha256
        or gate.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
        or not isinstance(gate.get("operation_id"), str)
        or re.fullmatch(r"[0-9a-f]{32}", gate["operation_id"]) is None
        or type(gate.get("opened_unix_ns")) is not int or gate["opened_unix_ns"] <= 0
        or type(gate.get("closed_unix_ns")) is not int or gate["closed_unix_ns"] <= 0
        or not isinstance(gate.get("closed_receipt_sha256"), str)
        or not HEX_RE.fullmatch(gate["closed_receipt_sha256"])
        or gate.get("baseline_compatibility_receipt_sha256") != baseline_compatibility_receipt_sha256
        or gate.get("baseline_ci_receipt_sha256") != baseline_receipt_sha256
    ):
        _stop("candidate_gate_receipt_binding_invalid")
    prior_open_digest = gate.get("prior_open_receipt_sha256")
    if prior_open_digest is not None and (
        not isinstance(prior_open_digest, str) or not HEX_RE.fullmatch(prior_open_digest)
    ):
        _stop("candidate_gate_prior_open_receipt_invalid")
    generation = gate.get("nginx_generation_stop_proof")
    generation_keys = {
        "unit", "unit_sha256", "old_master_pid", "stopped_control_group",
        "generation_absent", "listeners_absent", "new_master_pid", "verified_unix_ns",
    }
    if (
        not isinstance(generation, dict) or set(generation) != generation_keys
        or generation.get("unit") != "nginx.service"
        or not isinstance(generation.get("unit_sha256"), str)
        or not HEX_RE.fullmatch(generation["unit_sha256"])
        or type(generation.get("old_master_pid")) is not int
        or generation["old_master_pid"] <= 1
        or generation["old_master_pid"] != gate.get("nginx_master_pid")
        or not isinstance(generation.get("stopped_control_group"), str)
        or not generation["stopped_control_group"]
        or generation.get("generation_absent") is not True
        or generation.get("listeners_absent") != [80, 443, 8443]
        or type(generation.get("new_master_pid")) is not int
        or generation["new_master_pid"] <= 1
        or generation["new_master_pid"] == generation["old_master_pid"]
        or type(generation.get("verified_unix_ns")) is not int
        or generation["verified_unix_ns"] <= 0
        or generation["verified_unix_ns"] > gate.get("closed_unix_ns", 0)
    ):
        _stop("candidate_gate_generation_proof_invalid")
    closed_snippet_identity = gate.get("gate_snippet_current_identity")
    if (
        not isinstance(closed_snippet_identity, dict)
        or set(closed_snippet_identity) != {"sha256", "mode", "owner"}
        or not isinstance(closed_snippet_identity.get("sha256"), str)
        or not HEX_RE.fullmatch(closed_snippet_identity["sha256"])
        or type(closed_snippet_identity.get("mode")) is not int
        or closed_snippet_identity.get("mode") != 0o644
        or type(closed_snippet_identity.get("owner")) is not int
        or closed_snippet_identity.get("owner") != 0
    ):
        _stop("candidate_gate_closed_snippet_identity_invalid")
    if _json_bytes(gate) != gate_raw:
        _stop("candidate_gate_receipt_encoding_invalid")
    closed = dict(gate)
    closed["state"] = "closed"
    for field in (
        "closed_receipt_sha256", "opened_unix_ns", "candidate_vhost_identity",
        "gate_snippet_open_identity", "candidate_host_proof_sha256",
    ):
        closed.pop(field)
    if hashlib.sha256(_json_bytes(closed)).hexdigest() != gate["closed_receipt_sha256"]:
        _stop("candidate_gate_closed_receipt_digest_invalid")
    for field in ("maintenance_vhost_identity", "candidate_vhost_identity", "gate_snippet_open_identity"):
        identity = gate.get(field)
        if not isinstance(identity, dict) or set(identity) != {"sha256", "mode", "owner"}:
            _stop("candidate_gate_file_identity_invalid")
        if (
            not isinstance(identity.get("sha256"), str) or not HEX_RE.fullmatch(identity["sha256"])
            or type(identity.get("mode")) is not int or identity.get("owner") != 0
        ):
            _stop("candidate_gate_file_identity_invalid")

    proof_digest = gate.get("candidate_host_proof_sha256")
    if not isinstance(proof_digest, str) or not HEX_RE.fullmatch(proof_digest):
        _stop("candidate_host_proof_digest_invalid")
    proof_raw = read_bound_host_proof(
        shared, proof_name=proof_path.name, proof_sha256=proof_digest,
        operation_id=gate["operation_id"], kind="platform-candidate-host-gate",
    )
    proof = _strict_json(proof_raw, "candidate_host_proof_json_invalid")
    proof_keys = {
        "schema_version", "kind", "status", "operation_id", "gate_receipt_sha256",
        "candidate_release", "candidate_source_sha", "candidate_artifact_sha256", "current_before",
        "candidate_ci_receipt_sha256",
        "previous_before", "checks", "public_gate_stage_receipt_sha256", "candidate_vhost_sha256",
        "candidate_source_vhost_sha256", "candidate_renderer_sha256",
        "candidate_nginx_dependencies_sha256", "candidate_static_sha256", "public_listener_inventory_sha256",
        "candidate_unit_config_sha256",
        "baseline_compatibility_receipt_sha256",
        "baseline_ci_receipt_sha256",
    }
    checks = proof.get("checks")
    if (
        set(proof) != proof_keys or type(proof.get("schema_version")) is not int
        or proof.get("schema_version") != 1 or proof.get("kind") != "platform-candidate-host-gate"
        or proof.get("status") != "passed" or not isinstance(checks, dict)
        or set(checks) != EXPECTED_HOST_CHECKS or any(value is not True for value in checks.values())
        or proof.get("operation_id") != gate["operation_id"]
        or proof.get("gate_receipt_sha256") != gate["closed_receipt_sha256"]
        or proof.get("candidate_release") != str(candidate_path)
        or proof.get("candidate_source_sha") != source_sha
        or proof.get("candidate_artifact_sha256") != archive_sha256
        or proof.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
        or proof.get("baseline_compatibility_receipt_sha256") != baseline_compatibility_receipt_sha256
        or proof.get("baseline_ci_receipt_sha256") != baseline_receipt_sha256
    ):
        _stop("candidate_host_proof_binding_invalid")
    for field in ("candidate_vhost_sha256", "candidate_nginx_dependencies_sha256", "candidate_static_sha256", "public_listener_inventory_sha256", "public_gate_stage_receipt_sha256"):
        if not isinstance(proof.get(field), str) or not HEX_RE.fullmatch(proof[field]):
            _stop("candidate_host_proof_digest_invalid")
    unit_config_sha = proof.get("candidate_unit_config_sha256")
    if not isinstance(unit_config_sha, str) or not HEX_RE.fullmatch(unit_config_sha):
        _stop("candidate_host_proof_digest_invalid")
    for field in ("candidate_source_vhost_sha256", "candidate_renderer_sha256"):
        if not isinstance(proof.get(field), str) or not HEX_RE.fullmatch(proof[field]):
            _stop("candidate_host_proof_digest_invalid")
    try:
        if _candidate_unit_config_digest(app_dir) != unit_config_sha:
            _stop("candidate_host_proof_service_config_changed")
    except ReceiptError:
        raise
    except Exception:
        _stop("candidate_host_proof_service_config_unavailable")
    stage_path = shared / ".release-public-gate-stage.json"
    stage_raw = _read_root_private(stage_path, limit=64_000)
    stage = _strict_json(stage_raw, "candidate_gate_stage_json_invalid")
    stage_keys = {
        "schema_version", "kind", "operation_id", "closed_receipt_sha256", "candidate_release",
        "candidate_source_sha", "candidate_artifact_sha256", "candidate_ci_receipt_sha256",
        "candidate_vhost_sha256",
        "candidate_source_vhost_sha256", "candidate_renderer_sha256",
        "candidate_nginx_dependencies_sha256", "candidate_static_sha256", "public_listener_inventory_sha256",
        "candidate_unit_config_sha256",
    }
    if (
        set(stage) != stage_keys or type(stage.get("schema_version")) is not int
        or stage.get("schema_version") != 1 or stage.get("kind") != "platform-public-gate-stage"
        or stage.get("operation_id") != gate["operation_id"]
        or stage.get("closed_receipt_sha256") != gate["closed_receipt_sha256"]
        or stage.get("candidate_release") != str(candidate_path)
        or stage.get("candidate_source_sha") != source_sha
        or stage.get("candidate_artifact_sha256") != archive_sha256
        or stage.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
        or stage.get("candidate_vhost_sha256") != gate["candidate_vhost_identity"]["sha256"]
        or hashlib.sha256(stage_raw).hexdigest() != proof.get("public_gate_stage_receipt_sha256")
        or any(stage.get(field) != proof.get(field) for field in (
            "candidate_vhost_sha256", "candidate_source_vhost_sha256", "candidate_renderer_sha256",
            "candidate_nginx_dependencies_sha256", "candidate_static_sha256", "public_listener_inventory_sha256",
            "candidate_unit_config_sha256",
        ))
    ):
        _stop("candidate_gate_stage_binding_invalid")
    for actual_path, identity_key in (
        (PUBLIC_VHOST_PATH, "candidate_vhost_identity"),
        (PUBLIC_GATE_SNIPPET_PATH, "gate_snippet_open_identity"),
    ):
        actual_raw = _read_root_private(actual_path, limit=8 * 1024 * 1024, mode=None)
        actual_stat = actual_path.stat(follow_symlinks=False)
        identity = gate[identity_key]
        if (
            hashlib.sha256(actual_raw).hexdigest() != identity["sha256"]
            or stat.S_IMODE(actual_stat.st_mode) != identity["mode"]
            or actual_stat.st_uid != identity["owner"]
        ):
            _stop("candidate_gate_active_configuration_changed")

    store_path = shared / "candidate-acceptance" / release_slug / f"{candidate_receipt_sha256}.json"
    receipt_raw = _read_root_private(store_path, limit=MAX_RECEIPT_BYTES)
    receipt = _strict_json(receipt_raw, "candidate_receipt_store_json_invalid")
    self_expected = {
        "source_sha": receipt.get("source_sha"), "release_slug": receipt.get("release_slug"),
        "archive_sha256": receipt.get("artifact_sha256"), "outer_artifact_id": receipt.get("outer_artifact_id"),
        "outer_artifact_digest": receipt.get("outer_artifact_digest"),
        "archive_origin_run_id": slug_match.group(1), "archive_origin_run_attempt": slug_match.group(2),
        "workflow_run_id": receipt.get("workflow_run_id"), "workflow_run_attempt": receipt.get("workflow_run_attempt"),
        "classifier_run_id": receipt.get("classifier_run_id"), "classifier_run_attempt": receipt.get("classifier_run_attempt"),
        "security_provenance_digest": receipt.get("security_provenance_digest") or "none",
        "baseline_proof_digest": receipt.get("baseline_runtime_proof_digest") or "none",
        "candidate_receipt_sha256": candidate_receipt_sha256,
    }
    validate_receipt(receipt_raw, expected=self_expected)
    if (
        hashlib.sha256(receipt_raw).hexdigest() != candidate_receipt_sha256
        or receipt.get("source_sha") != source_sha or receipt.get("release_slug") != release_slug
        or receipt.get("artifact_sha256") != archive_sha256
    ):
        _stop("candidate_receipt_opened_gate_binding_invalid")
    baseline_receipt_path = shared / "candidate-acceptance" / baseline_release_slug / f"{baseline_receipt_sha256}.json"
    baseline_raw = _read_root_private(baseline_receipt_path, limit=MAX_RECEIPT_BYTES)
    baseline_value = _strict_json(baseline_raw, "baseline_candidate_receipt_json_invalid")
    baseline_expected = {
        "source_sha": baseline_value.get("source_sha"), "release_slug": baseline_value.get("release_slug"),
        "archive_sha256": baseline_value.get("artifact_sha256"), "outer_artifact_id": baseline_value.get("outer_artifact_id"),
        "outer_artifact_digest": baseline_value.get("outer_artifact_digest"),
        "archive_origin_run_id": baseline_match.group(1), "archive_origin_run_attempt": baseline_match.group(2),
        "workflow_run_id": baseline_value.get("workflow_run_id"), "workflow_run_attempt": baseline_value.get("workflow_run_attempt"),
        "classifier_run_id": baseline_value.get("classifier_run_id"), "classifier_run_attempt": baseline_value.get("classifier_run_attempt"),
        "security_provenance_digest": baseline_value.get("security_provenance_digest") or "none",
        "baseline_proof_digest": baseline_value.get("baseline_runtime_proof_digest") or "none",
        "candidate_receipt_sha256": baseline_receipt_sha256,
    }
    validate_receipt(baseline_raw, expected=baseline_expected)
    if (
        hashlib.sha256(baseline_raw).hexdigest() != baseline_receipt_sha256
        or baseline_value.get("source_sha") != baseline_source_sha
        or baseline_value.get("release_slug") != baseline_release_slug
        or baseline_value.get("artifact_sha256") != baseline_archive_sha256
    ):
        _stop("baseline_candidate_receipt_opened_gate_binding_invalid")
    compatibility_path = shared / "baseline-compatibility" / baseline_release_slug / f"{baseline_compatibility_receipt_sha256}.json"
    compatibility_raw = _read_root_private(compatibility_path, limit=MAX_RECEIPT_BYTES)
    compatibility = _strict_json(compatibility_raw, "baseline_compatibility_receipt_json_invalid")
    baseline_identity = compatibility.get("baseline")
    candidate_identity = compatibility.get("candidate")
    if (
        not isinstance(baseline_identity, dict) or not isinstance(candidate_identity, dict)
        or any(baseline_identity.get(field) != baseline_value.get(receipt_field) for field, receipt_field in (
            ("source_sha", "source_sha"), ("release_slug", "release_slug"),
            ("artifact_sha256", "artifact_sha256"), ("outer_artifact_id", "outer_artifact_id"),
            ("outer_artifact_digest", "outer_artifact_digest"),
        ))
        or any(candidate_identity.get(field) != receipt.get(receipt_field) for field, receipt_field in (
            ("source_sha", "source_sha"), ("release_slug", "release_slug"),
            ("artifact_sha256", "artifact_sha256"), ("outer_artifact_id", "outer_artifact_id"),
            ("outer_artifact_digest", "outer_artifact_digest"),
        ))
    ):
        _stop("baseline_compatibility_receipt_origin_binding_invalid")
    verify_and_store_baseline_compatibility(
        app_dir=app_dir, raw=compatibility_raw,
        receipt_sha256=baseline_compatibility_receipt_sha256,
        baseline=baseline_identity, candidate=candidate_identity, persist=False,
    )
    return {"state": "opened", "source_sha": source_sha, "release_slug": release_slug,
            "artifact_sha256": archive_sha256, "candidate_receipt_sha256": candidate_receipt_sha256,
            "operation_id": gate["operation_id"], "closed_receipt_sha256": gate["closed_receipt_sha256"],
            "baseline_compatibility_receipt_sha256": baseline_compatibility_receipt_sha256,
            "baseline_ci_receipt_sha256": baseline_receipt_sha256}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    file_command = commands.add_parser("verify-and-store")
    stdin_command = commands.add_parser("verify-and-store-stdin")
    opened_command = commands.add_parser("verify-opened")
    opened_command.add_argument("--app-dir", required=True)
    opened_command.add_argument("--expected-source-sha", required=True)
    opened_command.add_argument("--expected-release-slug", required=True)
    opened_command.add_argument("--expected-archive-sha256", required=True)
    opened_command.add_argument("--expected-candidate-receipt-sha256", required=True)
    opened_command.add_argument("--expected-baseline-source-sha", required=True)
    opened_command.add_argument("--expected-baseline-release-slug", required=True)
    opened_command.add_argument("--expected-baseline-archive-sha256", required=True)
    opened_command.add_argument("--expected-baseline-receipt-sha256", required=True)
    opened_command.add_argument("--expected-baseline-compatibility-receipt-sha256", required=True)
    compatibility_command = commands.add_parser("verify-baseline-compatibility-stdin")
    compatibility_command.add_argument("--app-dir", required=True)
    compatibility_command.add_argument("--expected-baseline-b64", required=True)
    compatibility_command.add_argument("--expected-candidate-b64", required=True)
    compatibility_command.add_argument("--expected-receipt-sha256", required=True)
    for command in (file_command, stdin_command):
        command.add_argument("--app-dir", required=True)
        command.add_argument("--expected-source-sha", required=True)
        command.add_argument("--expected-release-slug", required=True)
        command.add_argument("--expected-archive-sha256", required=True)
        command.add_argument("--expected-outer-artifact-id", required=True)
        command.add_argument("--expected-outer-artifact-digest", required=True)
        command.add_argument("--expected-archive-origin-run-id", required=True)
        command.add_argument("--expected-archive-origin-run-attempt", required=True)
        command.add_argument("--expected-workflow-run-id", required=True)
        command.add_argument("--expected-workflow-run-attempt", required=True)
        command.add_argument("--expected-classifier-run-id", required=True)
        command.add_argument("--expected-classifier-run-attempt", required=True)
        command.add_argument("--expected-security-provenance-digest", required=True)
        command.add_argument("--expected-baseline-proof-digest", required=True)
        command.add_argument("--expected-candidate-receipt-sha256", required=True)
    file_command.add_argument("--receipt-input", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = _parse_args(argv)
    expected = {
        "source_sha": arguments.expected_source_sha,
        "release_slug": arguments.expected_release_slug,
        "archive_sha256": arguments.expected_archive_sha256,
        "outer_artifact_id": arguments.expected_outer_artifact_id,
        "outer_artifact_digest": arguments.expected_outer_artifact_digest,
        "archive_origin_run_id": arguments.expected_archive_origin_run_id,
        "archive_origin_run_attempt": arguments.expected_archive_origin_run_attempt,
        "workflow_run_id": arguments.expected_workflow_run_id,
        "workflow_run_attempt": arguments.expected_workflow_run_attempt,
        "classifier_run_id": arguments.expected_classifier_run_id,
        "classifier_run_attempt": arguments.expected_classifier_run_attempt,
        "security_provenance_digest": arguments.expected_security_provenance_digest,
        "baseline_proof_digest": arguments.expected_baseline_proof_digest,
        "candidate_receipt_sha256": arguments.expected_candidate_receipt_sha256,
    }
    try:
        if arguments.command == "verify-baseline-compatibility-stdin":
            try:
                baseline = _strict_json(base64.b64decode(arguments.expected_baseline_b64, validate=True), "baseline_compatibility_expected_identity_invalid")
                candidate = _strict_json(base64.b64decode(arguments.expected_candidate_b64, validate=True), "baseline_compatibility_expected_identity_invalid")
            except (ValueError, binascii.Error):
                _stop("baseline_compatibility_expected_identity_invalid")
            if set(baseline) != COMPATIBILITY_IDENTITY_KEYS or set(candidate) != COMPATIBILITY_IDENTITY_KEYS:
                _stop("baseline_compatibility_expected_identity_invalid")
            raw = sys.stdin.buffer.read(MAX_RECEIPT_BYTES + 1)
            if len(raw) > MAX_RECEIPT_BYTES:
                _stop("baseline_compatibility_receipt_size_or_digest_invalid")
            result = verify_and_store_baseline_compatibility(
                app_dir=Path(arguments.app_dir), raw=raw,
                receipt_sha256=arguments.expected_receipt_sha256,
                baseline=baseline, candidate=candidate,
            )
        elif arguments.command == "verify-opened":
            result = verify_opened_gate(
                app_dir=Path(arguments.app_dir),
                source_sha=arguments.expected_source_sha,
                release_slug=arguments.expected_release_slug,
                archive_sha256=arguments.expected_archive_sha256,
                candidate_receipt_sha256=arguments.expected_candidate_receipt_sha256,
                baseline_source_sha=arguments.expected_baseline_source_sha,
                baseline_release_slug=arguments.expected_baseline_release_slug,
                baseline_archive_sha256=arguments.expected_baseline_archive_sha256,
                baseline_receipt_sha256=arguments.expected_baseline_receipt_sha256,
                baseline_compatibility_receipt_sha256=arguments.expected_baseline_compatibility_receipt_sha256,
            )
        elif arguments.command == "verify-and-store":
            result = verify_and_store(
                app_dir=Path(arguments.app_dir),
                receipt_input=Path(arguments.receipt_input),
                expected=expected,
            )
        else:
            raw = sys.stdin.buffer.read(MAX_RECEIPT_BYTES + 1)
            if len(raw) > MAX_RECEIPT_BYTES:
                _stop("candidate_receipt_size_invalid")
            result = verify_and_store_bytes(
                app_dir=Path(arguments.app_dir),
                raw=raw,
                expected=expected,
            )
    except ReceiptError as exc:
        print(f"candidate acceptance receipt refused: {exc.stage}", file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
