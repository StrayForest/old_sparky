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
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import sys
from typing import Any, cast


APP_DIR = Path("/opt/oldsparky/platform")
RELEASE_LOCK_PATH = Path("/run/lock/oldsparky-platform-release.lock")
RETAINED_LOAD_LOCK_PATH = Path("/run/lock/oldsparky-retained-load-matrix.lock")
PUBLIC_VHOST_PATH = Path("/etc/nginx/sites-available/deadlock-platform")
PUBLIC_GATE_SNIPPET_PATH = Path("/etc/nginx/snippets/oldsparky-public-gate.conf")
SYSTEMD_STATE_HELPER_PATH = Path(__file__).resolve().with_name("platform_release_systemd_state.py")
CGROUP_ROOT = Path("/sys/fs/cgroup")
INCIDENT_C968_TOOLS_DIR = Path(
    "/opt/oldsparky/platform/shared/host-tools/968017b49ddbd8b7acef64ab3cb6a94fc18b2c98"
)
INCIDENT_P_RELEASE_SLUG = "gha-49409072065-1-1b3b150bd0b6"
INCIDENT_E_RELEASE_SLUG = "gha-46333083805-1-e587696c3e32"
INCIDENT_P_SOURCE_SHA = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
INCIDENT_P_RECORDED_UNIT_CONFIG_SHA256 = "60340eaf8b124be7e071251bc54b2b97955db1a5cb55dbba7d96a5dc937b6299"
INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_POLICY = "stable-config-v2"
INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_SHA256 = "d9f28bafd37c4a5abbf8e74fdb4aa00159a41c072450cb8f86f88c3eeb4b1c69"
MAX_RECEIPT_BYTES = 1_000_000
MAX_COMPATIBILITY_REVISION_COUNT = 200_000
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
EXPECTED_KEYS_WITH_DATABASE_BINDING = EXPECTED_KEYS | frozenset({
    "database_oid", "database_binding_sha256",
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


def validate_receipt(
    raw: bytes, *, expected: dict[str, Any], allow_database_binding: bool = False,
) -> dict[str, Any]:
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
    if not isinstance(value, dict):
        _stop("candidate_receipt_fields_invalid")
    if _json_bytes(value) != raw:
        _stop("candidate_receipt_encoding_invalid")
    if type(value.get("schema_version")) is not int or value["schema_version"] not in {1, 2}:
        _stop("candidate_receipt_schema_invalid")
    expected_keys = EXPECTED_KEYS if value["schema_version"] == 1 else EXPECTED_KEYS_WITH_DATABASE_BINDING
    if set(value) != expected_keys or (value["schema_version"] == 2 and not allow_database_binding):
        _stop("candidate_receipt_fields_invalid")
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
    if value["schema_version"] == 2:
        database_oid = value.get("database_oid")
        database_binding_sha256 = value.get("database_binding_sha256")
        if (
            type(database_oid) is not int or not 1 <= database_oid <= 0xFFFFFFFF
            or not _is_sha256(database_binding_sha256)
            or ("database_oid" in expected and database_oid != expected["database_oid"])
            or (
                "database_binding_sha256" in expected
                and database_binding_sha256 != expected["database_binding_sha256"]
            )
        ):
            _stop("candidate_receipt_database_binding_invalid")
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


def verify_and_store_bytes(
    *,
    app_dir: Path,
    raw: bytes,
    expected: dict[str, Any],
    allow_database_binding: bool = False,
) -> dict[str, str]:
    if os.geteuid() != 0:
        _stop("candidate_receipt_root_required")
    if app_dir != APP_DIR:
        _stop("candidate_receipt_app_dir_invalid")
    if allow_database_binding and (
        type(expected.get("database_oid")) is not int
        or not 1 <= expected["database_oid"] <= 0xFFFFFFFF
        or not _is_sha256(expected.get("database_binding_sha256"))
    ):
        _stop("candidate_receipt_database_binding_invalid")
    value = validate_receipt(
        raw, expected=expected, allow_database_binding=allow_database_binding,
    )
    if allow_database_binding and value.get("schema_version") != 2:
        _stop("candidate_receipt_fields_invalid")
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
BASELINE_COMPATIBILITY_V2_KEYS = BASELINE_COMPATIBILITY_KEYS | frozenset({"runtime_proof_sha256", "runtime"})
COMPATIBILITY_IDENTITY_KEYS = frozenset({"source_sha", "release_slug", "artifact_sha256", "release_json_sha256", "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt"})
COMPATIBILITY_ALEMBIC_KEYS = frozenset({"baseline_head", "candidate_head", "baseline_revisions_sha256", "candidate_revisions_sha256", "revision_count"})
COMPATIBILITY_ALEMBIC_V2_KEYS = COMPATIBILITY_ALEMBIC_KEYS | frozenset({"candidate_revision_count", "added_revision"})
COMPATIBILITY_ADDED_REVISION_KEYS = frozenset({"revision", "down_revision", "path", "sha256"})
COMPATIBILITY_RUNTIME_KEYS = frozenset({
    "schema_version", "kind", "status", "workflow_run_id", "workflow_run_attempt", "job_id",
    "database_name", "database_schema", "database_oid", "postgres_service_id_sha256",
    "database_binding_sha256", "baseline_acceptance_receipt_sha256", "baseline_source_sha",
    "baseline_archive_sha256", "baseline_head", "pre_migration_head", "candidate_source_sha",
    "candidate_archive_sha256", "candidate_head", "post_migration_head",
    "candidate_migration_receipt_sha256", "post_migration_acceptance_receipt_sha256",
    "journey_report_sha256", "cleanup_receipt_sha256", "journeys", "test_counts",
})
COMPATIBILITY_CHECKS = {
    "authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
    "single_alembic_head": "passed", "exact_revision_inventory": "passed",
}
COMPATIBILITY_V2_CHECKS = {
    "authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
    "single_alembic_head": "passed", "unchanged_baseline_revision_prefix": "passed",
    "single_direct_candidate_child": "passed", "candidate_migration_applied": "passed",
    "baseline_runtime_on_candidate_schema": "passed", "fixture_cleanup": "passed",
}
RUNTIME_TEST_COUNTS = {"total": 10, "passed": 10, "failed": 0, "skipped": 0}


def _validate_compatibility_identity(raw: object, expected: dict[str, str]) -> None:
    if not isinstance(raw, dict) or set(raw) != COMPATIBILITY_IDENTITY_KEYS:
        _stop("baseline_compatibility_identity_invalid")
    slug = raw.get("release_slug")
    match = SLUG_RE.fullmatch(slug) if isinstance(slug, str) else None
    if (
        any(type(raw.get(field)) is not str for field in COMPATIBILITY_IDENTITY_KEYS)
        or raw != expected or match is None
        or match.group(1) != raw.get("run_id")
        or match.group(2) != raw.get("run_attempt")
        or match.group(3) != raw.get("source_sha", "")[:12]
        or not SHA_RE.fullmatch(raw.get("source_sha", ""))
        or not HEX_RE.fullmatch(raw.get("artifact_sha256", ""))
        or not HEX_RE.fullmatch(raw.get("release_json_sha256", ""))
        or not re.fullmatch(r"[1-9][0-9]{0,31}", raw.get("outer_artifact_id", ""))
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", raw.get("outer_artifact_digest", ""))
    ):
        _stop("baseline_compatibility_identity_binding_invalid")


def validate_baseline_compatibility_value(
    value: dict[str, Any], receipt_sha256: object, *,
    baseline: dict[str, str], candidate: dict[str, str],
    baseline_receipt: dict[str, Any] | None = None,
    baseline_receipt_sha256: str | None = None,
    candidate_receipt: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Validate the single canonical E-to-P compatibility receipt contract."""
    if not isinstance(value, dict):
        _stop("baseline_compatibility_receipt_schema_invalid")
    schema_version = value.get("schema_version")
    expected_keys = BASELINE_COMPATIBILITY_KEYS if schema_version == 1 else BASELINE_COMPATIBILITY_V2_KEYS
    if (
        type(schema_version) is not int or schema_version not in {1, 2}
        or set(value) != expected_keys
        or value.get("kind") != "platform-candidate-baseline-compatibility"
        or value.get("status") != "passed"
    ):
        _stop("baseline_compatibility_receipt_schema_invalid")
    if not isinstance(receipt_sha256, str) or not HEX_RE.fullmatch(receipt_sha256):
        _stop("baseline_compatibility_receipt_size_or_digest_invalid")
    if hashlib.sha256(_json_bytes(value)).hexdigest() != receipt_sha256:
        _stop("baseline_compatibility_receipt_digest_invalid")
    _validate_compatibility_identity(value.get("baseline"), baseline)
    _validate_compatibility_identity(value.get("candidate"), candidate)
    if schema_version == 2 and any(
        baseline[field] == candidate[field]
        for field in ("source_sha", "release_slug", "artifact_sha256", "release_json_sha256",
                      "outer_artifact_id", "outer_artifact_digest")
    ):
        _stop("baseline_compatibility_archive_independence_invalid")

    alembic = value.get("alembic")
    expected_alembic_keys = COMPATIBILITY_ALEMBIC_KEYS if schema_version == 1 else COMPATIBILITY_ALEMBIC_V2_KEYS
    if not isinstance(alembic, dict) or set(alembic) != expected_alembic_keys:
        _stop("baseline_compatibility_alembic_schema_invalid")
    baseline_head = alembic.get("baseline_head")
    candidate_head = alembic.get("candidate_head")
    if (
        not isinstance(baseline_head, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", baseline_head)
        or not isinstance(candidate_head, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", candidate_head)
        or not _is_sha256(alembic.get("baseline_revisions_sha256"))
        or not _is_sha256(alembic.get("candidate_revisions_sha256"))
        or type(alembic.get("revision_count")) is not int or alembic["revision_count"] < 0
    ):
        _stop("baseline_compatibility_alembic_binding_invalid")

    if schema_version == 1:
        if (
            baseline_head != candidate_head
            or alembic["baseline_revisions_sha256"] != alembic["candidate_revisions_sha256"]
        ):
            _stop("baseline_compatibility_alembic_binding_invalid")
        checks = value.get("checks")
        if not isinstance(checks, dict) or set(checks) != set(COMPATIBILITY_CHECKS) or checks != COMPATIBILITY_CHECKS:
            _stop("baseline_compatibility_checks_invalid")
        return dict(value), receipt_sha256

    if (
        baseline_head == candidate_head
        or alembic["baseline_revisions_sha256"] == alembic["candidate_revisions_sha256"]
        or alembic["revision_count"] < 1
        or type(alembic.get("candidate_revision_count")) is not int
        or alembic["candidate_revision_count"] != alembic["revision_count"] + 1
        or alembic["candidate_revision_count"] > MAX_COMPATIBILITY_REVISION_COUNT
    ):
        _stop("baseline_compatibility_alembic_binding_invalid")
    added = alembic.get("added_revision")
    if (
        not isinstance(added, dict) or set(added) != COMPATIBILITY_ADDED_REVISION_KEYS
        or added.get("revision") != candidate_head
        or added.get("down_revision") != [baseline_head]
        or type(added.get("revision")) is not str
        or not isinstance(added.get("path"), str)
        or re.fullmatch(r"alembic/versions/[A-Za-z0-9][A-Za-z0-9_.-]{0,254}\.py", added["path"]) is None
        or not _is_sha256(added.get("sha256"))
    ):
        _stop("baseline_compatibility_direct_child_invalid")

    runtime = value.get("runtime")
    if not isinstance(runtime, dict) or set(runtime) != COMPATIBILITY_RUNTIME_KEYS:
        _stop("baseline_compatibility_runtime_schema_invalid")
    if (
        type(runtime.get("schema_version")) is not int or runtime["schema_version"] != 1
        or runtime.get("kind") != "platform-candidate-baseline-runtime-compatibility"
        or runtime.get("status") != "passed"
        or runtime.get("job_id") != "baseline-candidate-acceptance"
        or runtime.get("database_name") != "platformdb_test"
        or runtime.get("database_schema") != "platform"
        or type(runtime.get("database_oid")) is not int or not 1 <= runtime["database_oid"] <= 0xFFFFFFFF
    ):
        _stop("baseline_compatibility_runtime_binding_invalid")
    for field in ("workflow_run_id", "workflow_run_attempt"):
        if type(runtime.get(field)) is not str or not DECIMAL_RE.fullmatch(runtime[field]):
            _stop("baseline_compatibility_runtime_binding_invalid")
    for field in (
        "postgres_service_id_sha256", "database_binding_sha256", "baseline_acceptance_receipt_sha256",
        "baseline_archive_sha256", "candidate_archive_sha256", "candidate_migration_receipt_sha256",
        "post_migration_acceptance_receipt_sha256", "journey_report_sha256", "cleanup_receipt_sha256",
    ):
        if not _is_sha256(runtime.get(field)):
            _stop("baseline_compatibility_runtime_digest_invalid")
    for field in ("baseline_source_sha", "candidate_source_sha"):
        source_sha = runtime.get(field)
        if not isinstance(source_sha, str) or not SHA_RE.fullmatch(source_sha):
            _stop("baseline_compatibility_runtime_identity_invalid")
    if (
        runtime["baseline_source_sha"] != baseline["source_sha"]
        or runtime["baseline_archive_sha256"] != baseline["artifact_sha256"]
        or runtime["candidate_source_sha"] != candidate["source_sha"]
        or runtime["candidate_archive_sha256"] != candidate["artifact_sha256"]
        or runtime.get("baseline_head") != baseline_head
        or runtime.get("pre_migration_head") != baseline_head
        or runtime.get("candidate_head") != candidate_head
        or runtime.get("post_migration_head") != candidate_head
    ):
        _stop("baseline_compatibility_runtime_identity_invalid")

    binding_raw = json.dumps({
        "schema": "platformdb-test-binding-v1",
        "workflow_run_id": runtime["workflow_run_id"],
        "workflow_run_attempt": runtime["workflow_run_attempt"],
        "job_id": runtime["job_id"],
        "postgres_service_id_sha256": runtime["postgres_service_id_sha256"],
        "database_name": runtime["database_name"],
        "database_schema": runtime["database_schema"],
        "database_oid": runtime["database_oid"],
    }, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")
    if hashlib.sha256(binding_raw).hexdigest() != runtime["database_binding_sha256"]:
        _stop("baseline_compatibility_database_binding_invalid")
    if (
        baseline_receipt is None or baseline_receipt_sha256 != runtime["baseline_acceptance_receipt_sha256"]
        or type(baseline_receipt.get("schema_version")) is not int
        or baseline_receipt.get("schema_version") != 2
        or baseline_receipt.get("database_oid") != runtime["database_oid"]
        or baseline_receipt.get("database_binding_sha256") != runtime["database_binding_sha256"]
        or baseline_receipt.get("source_sha") != baseline["source_sha"]
        or baseline_receipt.get("artifact_sha256") != baseline["artifact_sha256"]
        or baseline_receipt.get("workflow_run_id") != runtime["workflow_run_id"]
        or baseline_receipt.get("workflow_run_attempt") != runtime["workflow_run_attempt"]
    ):
        _stop("baseline_compatibility_baseline_receipt_binding_invalid")
    if candidate_receipt is not None and (
        candidate_receipt.get("schema_version") != 1
        or candidate_receipt.get("workflow_run_id") != runtime["workflow_run_id"]
        or candidate_receipt.get("workflow_run_attempt") != runtime["workflow_run_attempt"]
    ):
        _stop("baseline_compatibility_candidate_receipt_binding_invalid")
    if runtime.get("journeys") != list(EXPECTED_JOURNEYS):
        _stop("baseline_compatibility_runtime_journey_coverage_invalid")
    counts = runtime.get("test_counts")
    if (
        not isinstance(counts, dict) or set(counts) != set(RUNTIME_TEST_COUNTS)
        or any(type(counts.get(key)) is not int for key in RUNTIME_TEST_COUNTS)
        or counts != RUNTIME_TEST_COUNTS
    ):
        _stop("baseline_compatibility_runtime_test_counts_invalid")
    if hashlib.sha256(_json_bytes(runtime)).hexdigest() != value.get("runtime_proof_sha256"):
        _stop("baseline_compatibility_runtime_proof_digest_invalid")
    checks = value.get("checks")
    if not isinstance(checks, dict) or set(checks) != set(COMPATIBILITY_V2_CHECKS) or checks != COMPATIBILITY_V2_CHECKS:
        _stop("baseline_compatibility_checks_invalid")
    return dict(value), receipt_sha256


def verify_and_store_baseline_compatibility(*, app_dir: Path, raw: bytes,
                                            receipt_sha256: str,
                                            baseline: dict[str, str],
                                            candidate: dict[str, str],
                                            persist: bool = True) -> dict[str, str]:
    """Persist the authenticated E-to-P schema compatibility proof."""
    if os.geteuid() != 0 or app_dir != APP_DIR:
        _stop("baseline_compatibility_store_authority_invalid")
    if len(raw) > MAX_RECEIPT_BYTES or not raw or not HEX_RE.fullmatch(receipt_sha256):
        _stop("baseline_compatibility_receipt_size_or_digest_invalid")
    value = _strict_json(raw, "baseline_compatibility_receipt_json_invalid")
    if not isinstance(value, dict):
        _stop("baseline_compatibility_receipt_schema_invalid")
    if _json_bytes(value) != raw or hashlib.sha256(raw).hexdigest() != receipt_sha256:
        _stop("baseline_compatibility_receipt_digest_invalid")
    if value.get("schema_version") == 2:
        _validate_compatibility_identity(value.get("baseline"), baseline)
        _validate_compatibility_identity(value.get("candidate"), candidate)
    baseline_receipt: dict[str, Any] | None = None
    baseline_receipt_sha256: str | None = None
    if value.get("schema_version") == 2:
        runtime = value.get("runtime")
        if (
            not isinstance(runtime, dict)
            or not isinstance(runtime.get("baseline_acceptance_receipt_sha256"), str)
            or not HEX_RE.fullmatch(runtime["baseline_acceptance_receipt_sha256"])
        ):
            _stop("baseline_compatibility_baseline_receipt_binding_invalid")
        baseline_receipt_sha256 = runtime["baseline_acceptance_receipt_sha256"]
        baseline_receipt_raw = _read_root_private(
            app_dir / "shared" / "candidate-acceptance" / baseline["release_slug"]
            / f"{baseline_receipt_sha256}.json",
            limit=MAX_RECEIPT_BYTES,
        )
        baseline_receipt = _strict_json(baseline_receipt_raw, "baseline_compatibility_baseline_receipt_invalid")
        baseline_match = SLUG_RE.fullmatch(baseline["release_slug"])
        if baseline_match is None:
            _stop("baseline_compatibility_identity_binding_invalid")
        expected_baseline_receipt = {
            "source_sha": baseline["source_sha"], "release_slug": baseline["release_slug"],
            "archive_sha256": baseline["artifact_sha256"],
            "outer_artifact_id": baseline["outer_artifact_id"],
            "outer_artifact_digest": baseline["outer_artifact_digest"],
            "archive_origin_run_id": baseline_match.group(1),
            "archive_origin_run_attempt": baseline_match.group(2),
            "workflow_run_id": baseline_receipt.get("workflow_run_id"),
            "workflow_run_attempt": baseline_receipt.get("workflow_run_attempt"),
            "classifier_run_id": baseline_receipt.get("classifier_run_id"),
            "classifier_run_attempt": baseline_receipt.get("classifier_run_attempt"),
            "security_provenance_digest": baseline_receipt.get("security_provenance_digest") or "none",
            "baseline_proof_digest": baseline_receipt.get("baseline_runtime_proof_digest") or "none",
            "candidate_receipt_sha256": baseline_receipt_sha256,
            "database_oid": runtime.get("database_oid"),
            "database_binding_sha256": runtime.get("database_binding_sha256"),
        }
        if any(
            type(expected_baseline_receipt.get(field)) is not str
            for field in (
                "workflow_run_id", "workflow_run_attempt", "classifier_run_id",
                "classifier_run_attempt", "security_provenance_digest", "baseline_proof_digest",
            )
        ):
            _stop("baseline_compatibility_baseline_receipt_invalid")
        validate_receipt(
            baseline_receipt_raw, expected=expected_baseline_receipt,
            allow_database_binding=True,
        )
    validate_baseline_compatibility_value(
        value, receipt_sha256, baseline=baseline, candidate=candidate,
        baseline_receipt=baseline_receipt, baseline_receipt_sha256=baseline_receipt_sha256,
    )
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


def _candidate_unit_config_digest(app_dir: Path, *, trusted_tools_dir: Path | None = None) -> str:
    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
    if trusted_tools_dir is not None and trusted_tools_dir != INCIDENT_C968_TOOLS_DIR:
        _stop("candidate_gate_unit_config_tools_identity_invalid")
    return module["candidate_unit_config_digest"](app_dir, trusted_tools_dir=trusted_tools_dir)


def _candidate_unit_stable_config_digest(app_dir: Path) -> str:
    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
    return module["candidate_unit_config_digest"](app_dir, stable_policy=True)


def _candidate_unit_stable_config_v2_digest(app_dir: Path, expected_release: Path) -> str:
    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
    return module["candidate_unit_config_digest"](
        app_dir, stable_policy="stable-config-v2", expected_release=expected_release,
    )


def _incident_current_unit_config_digest(
    current_module: dict[str, Any], app_dir: Path, expected_release: Path,
    *, validate_runtime: bool = True,
) -> str:
    """Check live runtime policy separately from the stable incident config hash."""
    if validate_runtime:
        try:
            current_module["validate_candidate_unit_runtime_state"]()
        except Exception:
            _stop("candidate_gate_incident_runtime_state_invalid")
    try:
        digest = current_module["candidate_unit_config_digest"](
            app_dir,
            trusted_tools_dir=INCIDENT_C968_TOOLS_DIR,
            stable_policy=INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_POLICY,
            expected_release=expected_release,
        )
    except Exception:
        _stop("candidate_gate_unit_config_live_rows_invalid")
    if not isinstance(digest, str) or not HEX_RE.fullmatch(digest):
        _stop("candidate_gate_unit_config_live_rows_invalid")
    return digest


def _validate_candidate_unit_runtime_state() -> None:
    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
    module["validate_candidate_unit_runtime_state"]()


def _validated_incident_current_unit_config_digest(
    app_dir: Path, expected_release: Path, *, repair_precheck: bool = False,
) -> str:
    """Validate the live P/C968 unit rows against reviewed immutable inputs."""
    if app_dir != APP_DIR or INCIDENT_C968_TOOLS_DIR.name != "968017b49ddbd8b7acef64ab3cb6a94fc18b2c98":
        _stop("candidate_gate_unit_config_tools_identity_invalid")
    if expected_release != app_dir / "releases" / INCIDENT_P_RELEASE_SLUG:
        _stop("candidate_gate_incident_release_source_invalid")
    for path, expected_mode in (
        (INCIDENT_C968_TOOLS_DIR.parent, 0o755),
        (INCIDENT_C968_TOOLS_DIR, 0o555),
    ):
        try:
            before = path.lstat()
            after = path.lstat()
        except OSError:
            _stop("candidate_gate_unit_config_pinned_source_invalid")
        if (
            not stat.S_ISDIR(before.st_mode)
            or before.st_uid != 0 or before.st_gid != 0
            or stat.S_IMODE(before.st_mode) != expected_mode
            or before.st_nlink < 2
            or (before.st_dev, before.st_ino, before.st_ctime_ns, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns)
        ):
            _stop("candidate_gate_unit_config_pinned_source_invalid")
    manifest_path = INCIDENT_C968_TOOLS_DIR / "manifest.json"
    manifest_raw = _read_root_private(manifest_path, limit=128_000, mode=0o444)
    manifest_sha256 = "b008512fd0fc12c1133096f54b27fe6a320281364acd74457aa742d1b6cbeae6"
    if hashlib.sha256(manifest_raw).hexdigest() != manifest_sha256:
        _stop("candidate_gate_unit_config_pinned_manifest_invalid")
    manifest = _strict_json(manifest_raw, "candidate_gate_unit_config_pinned_manifest_invalid")
    helper_entry = next((
        entry for entry in manifest.get("files", [])
        if isinstance(entry, dict) and entry.get("path") == "platform_release_systemd_state.py"
    ), None)
    if (
        manifest.get("generation") != INCIDENT_C968_TOOLS_DIR.name
        or manifest.get("source_sha") != INCIDENT_C968_TOOLS_DIR.name
        or not isinstance(helper_entry, dict)
        or helper_entry.get("sha256") != "dae7641856a209961cd2f10d1e3881599abe200ed868fc4755b4d9a452ccc0a1"
        or helper_entry.get("mode") != 0o555
        or "platform_release_systemd_state.py" not in manifest.get("components", {}).get("candidate_release_control", [])
    ):
        _stop("candidate_gate_unit_config_pinned_manifest_invalid")
    pinned_path = INCIDENT_C968_TOOLS_DIR / "platform_release_systemd_state.py"
    pinned_raw = _read_root_private(pinned_path, limit=512_000, mode=0o555)
    pinned_sha256 = "dae7641856a209961cd2f10d1e3881599abe200ed868fc4755b4d9a452ccc0a1"
    if hashlib.sha256(pinned_raw).hexdigest() != pinned_sha256:
        _stop("candidate_gate_unit_config_pinned_source_invalid")
    pinned_namespace: dict[str, Any] = {
        "__file__": str(pinned_path), "__name__": "_pinned_c968_systemd_state",
    }
    try:
        exec(compile(pinned_raw, str(pinned_path), "exec"), pinned_namespace)
        pinned_render = pinned_namespace["render_trusted_cloudflare_service"](app_dir)
        live_cloudflare_raw = _read_root_private(
            Path("/etc/systemd/system/deadlock-cloudflare-ips.service"),
            limit=128_000,
            mode=0o644,
        )
        current_module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))
        current_render = current_module["render_trusted_cloudflare_service"](
            app_dir, tools_dir=INCIDENT_C968_TOOLS_DIR,
        )
    except Exception:
        _stop("candidate_gate_unit_config_pinned_source_invalid")
    if live_cloudflare_raw != pinned_render or current_render != pinned_render:
        _stop("candidate_gate_unit_config_cloudflare_template_invalid")
    if repair_precheck:
        _validate_incident_runtime_with_quiescent_cf_failure(current_module)
    return _incident_current_unit_config_digest(
        current_module, app_dir, expected_release, validate_runtime=not repair_precheck,
    )


def _validate_incident_runtime_with_quiescent_cf_failure(current_module: dict[str, Any]) -> None:
    """Keep every P runtime invariant strict while admitting its exact idle CF failure."""
    show = current_module["_fixed_show"]
    simple = ("deadlock-api.service", "deadlock-web.service", "deadlock-worker.service")
    for unit in simple:
        value = show(unit, ("Id", "ActiveState", "SubState", "UnitFileState"))
        if value != {"Id": unit, "ActiveState": "active", "SubState": "running", "UnitFileState": "enabled"}:
            _stop("candidate_gate_incident_runtime_state_invalid")
    oneshots = (
        "deadlock-maintenance.service", "deadlock-logrotate.service",
        "deadlock-offsite-backup.service", "deadlock-health-monitor.service",
        "deadlock-operator-storage-retention.service",
    )
    for unit in oneshots:
        value = show(unit, ("Id", "ActiveState", "SubState", "UnitFileState", "Result", "ExecMainCode", "ExecMainStatus"))
        inactive = value.get("ActiveState") == "inactive" and value.get("SubState") == "dead"
        complete = value.get("ActiveState") == "active" and value.get("SubState") == "exited" and value.get("Result") == "success" and value.get("ExecMainCode") == "1" and value.get("ExecMainStatus") == "0"
        if value.get("Id") != unit or value.get("UnitFileState") != "static" or not (inactive or complete):
            _stop("candidate_gate_incident_runtime_state_invalid")
    for unit in ("deadlock-cloudflare-ips.timer", "deadlock-maintenance.timer", "deadlock-logrotate.timer", "deadlock-health-monitor.timer", "deadlock-operator-storage-retention.timer"):
        value = show(unit, ("Id", "ActiveState", "SubState", "UnitFileState"))
        if value != {"Id": unit, "ActiveState": "active", "SubState": "waiting", "UnitFileState": "enabled"}:
            _stop("candidate_gate_incident_runtime_state_invalid")
    backup_timer = show("deadlock-offsite-backup.timer", ("Id", "ActiveState", "SubState", "UnitFileState"))
    if backup_timer != {"Id": "deadlock-offsite-backup.timer", "ActiveState": "inactive", "SubState": "dead", "UnitFileState": "disabled"}:
        _stop("candidate_gate_incident_runtime_state_invalid")
    cf = show("deadlock-cloudflare-ips.service", ("Id", "ActiveState", "SubState", "UnitFileState", "Result", "ExecMainCode", "ExecMainStatus", "MainPID", "ControlPID", "ControlGroup", "TasksCurrent"))
    if (
        cf.get("Id") != "deadlock-cloudflare-ips.service" or cf.get("ActiveState") != "failed"
        or cf.get("SubState") != "failed" or cf.get("UnitFileState") != "static"
        or cf.get("Result") != "exit-code" or cf.get("ExecMainCode") != "1"
        or cf.get("ExecMainStatus") != "1" or cf.get("MainPID") != "0"
        or cf.get("ControlPID") != "0"
        or cf.get("ControlGroup") not in {"", "/system.slice/deadlock-cloudflare-ips.service"}
        or cf.get("TasksCurrent") not in {"0", "[not set]"}
    ):
        _stop("candidate_gate_incident_cf_failure_state_invalid")
    try:
        jobs = current_module["_fixed_jobs"]()
        if cf["ControlGroup"]:
            cgroup = CGROUP_ROOT / "system.slice/deadlock-cloudflare-ips.service"
            events = (cgroup / "cgroup.events").read_text(encoding="ascii")
            pids = (cgroup / "cgroup.procs").read_text(encoding="ascii")
        else:
            events, pids = "populated 0", ""
    except Exception:
        _stop("candidate_gate_incident_cf_quiescence_unavailable")
    if jobs:
        _stop("candidate_gate_incident_cf_job_pending")
    if "populated 0" not in events.splitlines() or pids.strip():
        _stop("candidate_gate_incident_cf_cgroup_not_empty")


def _incident_closed_snippet_matches(
    raw: bytes, metadata: os.stat_result, opened_identity: object,
) -> bool:
    return (
        raw == (
            b"# Managed by platform_nginx_public_gate.py.\n"
            b'add_header Cache-Control "no-store" always;\n'
            b'add_header Retry-After "60" always;\n'
            b'return 503 "platform-origin-maintenance";\n'
        )
        and isinstance(opened_identity, dict)
        and set(opened_identity) == {"sha256", "mode", "owner"}
        and opened_identity.get("sha256") == "a8e87d6b47e842d6451a63624ce715fdd1a65935244d486e89bb7e58843b904b"
        and opened_identity.get("mode") == 0o644 and opened_identity.get("owner") == 0
        and hashlib.sha256(raw).hexdigest() == "35859d7866f306bdafd4c29ccb0758da66871e2f765c4856650cdedd9d8b21de"
        and stat.S_IMODE(metadata.st_mode) == 0o644 and metadata.st_uid == 0
        and metadata.st_gid == 0 and metadata.st_nlink == 1
    )


def verify_opened_gate(*, app_dir: Path, source_sha: str, release_slug: str,
                       archive_sha256: str, candidate_receipt_sha256: str,
                       baseline_source_sha: str, baseline_release_slug: str,
                       baseline_archive_sha256: str, baseline_receipt_sha256: str,
                       baseline_compatibility_receipt_sha256: str,
                       _allow_anchored_historical_closed_digest: bool = False,
                       _historical_unit_config_tools_dir: Path | None = None,
                       _allow_exact_incident_closed_snippet: bool = False) -> dict[str, str]:
    """Independently verify the durable opened gate after transaction cleanup."""
    if os.geteuid() != 0:
        _stop("candidate_gate_root_required")
    if app_dir != APP_DIR or not SHA_RE.fullmatch(source_sha):
        _stop("candidate_gate_expected_identity_invalid")
    if _allow_anchored_historical_closed_digest and (
        source_sha != "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
        or release_slug != "gha-49409072065-1-1b3b150bd0b6"
        or _historical_unit_config_tools_dir != INCIDENT_C968_TOOLS_DIR
    ):
        _stop("candidate_gate_historical_digest_exception_identity_invalid")
    if _allow_exact_incident_closed_snippet and (
        not _allow_anchored_historical_closed_digest
        or source_sha != "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
        or release_slug != "gha-49409072065-1-1b3b150bd0b6"
    ):
        _stop("candidate_gate_incident_snippet_exception_identity_invalid")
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
        set(gate) not in (gate_required, gate_required | {"closing_intent_sha256"})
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
        "opened_unix_ns", "candidate_vhost_identity",
        "gate_snippet_open_identity", "candidate_host_proof_sha256",
    ):
        closed.pop(field)
    closing_intent_digest = gate.pop("closing_intent_sha256", None)
    closed.pop("closing_intent_sha256", None)
    if closing_intent_digest is not None:
        if not isinstance(closing_intent_digest, str) or not HEX_RE.fullmatch(closing_intent_digest):
            _stop("candidate_gate_closing_intent_digest_invalid")
        closed["closed_receipt_sha256"] = closing_intent_digest
    else:
        closed.pop("closed_receipt_sha256")
    reconstructed_digest = hashlib.sha256(_json_bytes(closed)).hexdigest()
    if (
        reconstructed_digest != gate["closed_receipt_sha256"]
        and not (
            _allow_anchored_historical_closed_digest
            and source_sha == "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
            and release_slug == "gha-49409072065-1-1b3b150bd0b6"
            and gate.get("closed_receipt_sha256")
            == "4bb20215b1e4cadc866e2e80763518ea024ee3b881e33be7e8cfb6e8f7ff9aa7"
            and closing_intent_digest is None
        )
    ):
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
    gate_helpers = runpy.run_path(
        str(Path(__file__).resolve().with_name("platform_nginx_public_gate.py"))
    )
    try:
        preopen = gate_helpers["_validate_candidate_host_proof_contract"](
            proof,
            allow_legacy_prior_open=True,
        )
    except Exception:
        _stop("candidate_host_proof_binding_invalid")
    if (
        proof.get("operation_id") != gate["operation_id"]
        or proof.get("gate_receipt_sha256") != gate["closed_receipt_sha256"]
        or proof.get("candidate_release") != str(candidate_path)
        or proof.get("candidate_source_sha") != source_sha
        or proof.get("candidate_artifact_sha256") != archive_sha256
        or proof.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
        or proof.get("baseline_compatibility_receipt_sha256") != baseline_compatibility_receipt_sha256
        or proof.get("baseline_ci_receipt_sha256") != baseline_receipt_sha256
    ):
        _stop("candidate_host_proof_binding_invalid")
    if preopen is not None:
        if (
            preopen.get("operation_id") != gate["operation_id"]
            or preopen.get("candidate_release") != str(candidate_path)
            or preopen.get("candidate_source_sha") != source_sha
            or preopen.get("candidate_artifact_sha256") != archive_sha256
            or preopen.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
            or preopen.get("expected_csp_mode") != "enforce"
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
        if _historical_unit_config_tools_dir is not None:
            if (
                not _allow_anchored_historical_closed_digest
                or unit_config_sha != INCIDENT_P_RECORDED_UNIT_CONFIG_SHA256
                or _validated_incident_current_unit_config_digest(
                    app_dir, candidate_path, repair_precheck=_allow_exact_incident_closed_snippet,
                )
                != INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_SHA256
            ):
                _stop("candidate_gate_historical_unit_config_unverifiable")
        elif proof.get("candidate_unit_config_policy") == "stable-config-v1":
            if _candidate_unit_stable_config_digest(app_dir) != unit_config_sha:
                _stop("candidate_host_proof_service_config_changed")
            _validate_candidate_unit_runtime_state()
        elif proof.get("candidate_unit_config_policy") == "stable-config-v2":
            if _candidate_unit_stable_config_v2_digest(app_dir, candidate_path) != unit_config_sha:
                _stop("candidate_host_proof_service_config_changed")
            _validate_candidate_unit_runtime_state()
        elif proof.get("candidate_unit_config_policy") is None:
            if _candidate_unit_config_digest(app_dir) != unit_config_sha:
                _stop("candidate_host_proof_service_config_changed")
        else:
            _stop("candidate_host_proof_unit_config_policy_invalid")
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
    unit_config_policy = proof.get("candidate_unit_config_policy")
    stable_policy = unit_config_policy in {"stable-config-v1", "stable-config-v2"}
    if stable_policy:
        stage_keys.add("candidate_unit_config_policy")
    if (
        set(stage) != stage_keys or type(stage.get("schema_version")) is not int
        or stage.get("schema_version") != (2 if stable_policy else 1)
        or stage.get("kind") != "platform-public-gate-stage"
        or (stable_policy and stage.get("candidate_unit_config_policy") != unit_config_policy)
        or stage.get("operation_id") != gate["operation_id"]
        or stage.get("closed_receipt_sha256") != gate["closed_receipt_sha256"]
        or stage.get("candidate_release") != str(candidate_path)
        or stage.get("candidate_source_sha") != source_sha
        or stage.get("candidate_artifact_sha256") != archive_sha256
        or stage.get("candidate_ci_receipt_sha256") != candidate_receipt_sha256
        or (stable_policy and stage.get("candidate_unit_config_policy") != unit_config_policy)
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
        exact_closed_incident_snippet = (
            _allow_exact_incident_closed_snippet
            and actual_path == PUBLIC_GATE_SNIPPET_PATH
            and _incident_closed_snippet_matches(actual_raw, actual_stat, identity)
        )
        if (
            hashlib.sha256(actual_raw).hexdigest() != identity["sha256"]
            or stat.S_IMODE(actual_stat.st_mode) != identity["mode"]
            or actual_stat.st_uid != identity["owner"]
        ) and not exact_closed_incident_snippet:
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
    validate_receipt(baseline_raw, expected=baseline_expected, allow_database_binding=True)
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
    if (
        receipt.get("schema_version") != 1
        or (compatibility.get("schema_version") == 1 and baseline_value.get("schema_version") != 1)
        or (compatibility.get("schema_version") == 2 and baseline_value.get("schema_version") != 2)
    ):
        _stop("baseline_compatibility_candidate_receipt_schema_invalid")
    if compatibility.get("schema_version") == 2:
        runtime = compatibility.get("runtime")
        if (
            not isinstance(runtime, dict)
            or runtime.get("workflow_run_id") != receipt.get("workflow_run_id")
            or runtime.get("workflow_run_attempt") != receipt.get("workflow_run_attempt")
            or runtime.get("workflow_run_id") != baseline_value.get("workflow_run_id")
            or runtime.get("workflow_run_attempt") != baseline_value.get("workflow_run_attempt")
        ):
            _stop("baseline_compatibility_runtime_workflow_binding_invalid")
    return {"state": "opened", "source_sha": source_sha, "release_slug": release_slug,
            "artifact_sha256": archive_sha256, "candidate_receipt_sha256": candidate_receipt_sha256,
            "operation_id": gate["operation_id"], "closed_receipt_sha256": gate["closed_receipt_sha256"],
            "candidate_unit_config_sha256": unit_config_sha,
            "candidate_unit_config_policy": unit_config_policy,
            "baseline_compatibility_receipt_sha256": baseline_compatibility_receipt_sha256,
            "baseline_ci_receipt_sha256": baseline_receipt_sha256}


def _stable_release_pointer(path: Path, expected: Path, stage: str) -> tuple[int, int, int, int, str]:
    try:
        before = path.lstat()
        target = os.readlink(path)
        resolved = path.resolve(strict=True)
        after = path.lstat()
    except OSError:
        _stop(stage)
    if (
        not stat.S_ISLNK(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
        or before.st_nlink != 1
        or (before.st_dev, before.st_ino, before.st_ctime_ns, before.st_mtime_ns)
        != (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns)
        or os.readlink(path) != target
        or not target.startswith(str(APP_DIR / "releases") + "/")
        or resolved != expected
    ):
        _stop(stage)
    return before.st_dev, before.st_ino, before.st_ctime_ns, before.st_mtime_ns, target


@contextmanager
def _active_release_read_locks(*, exclusive: bool = False):
    """Hold canonical locks in production order while reading the release proof."""
    lock_root = RELEASE_LOCK_PATH.parent
    descriptors: list[int] = []
    identities: list[tuple[Path, tuple[int, ...], int]] = []

    def identity(metadata: os.stat_result) -> tuple[int, ...]:
        return (
            metadata.st_dev, metadata.st_ino, metadata.st_mode, metadata.st_uid,
            metadata.st_gid, metadata.st_nlink, metadata.st_size,
            metadata.st_mtime_ns, metadata.st_ctime_ns,
        )

    try:
        try:
            root_before = lock_root.lstat()
            root_mode = stat.S_IMODE(root_before.st_mode)
            if (
                not stat.S_ISDIR(root_before.st_mode) or root_before.st_uid != 0
                or (root_mode & 0o022 and not root_mode & 0o1000)
                or lock_root.resolve(strict=True) != lock_root
            ):
                _stop("active_release_lock_root_invalid")
            # Match the order held by production deploy and retained-load operations.
            for path in (RELEASE_LOCK_PATH, RETAINED_LOAD_LOCK_PATH):
                before = path.lstat()
                if (
                    not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_gid != 0
                    or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                ):
                    _stop("active_release_lock_file_invalid")
                descriptor = os.open(
                    path,
                    os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_NONBLOCK", 0),
                )
                descriptors.append(descriptor)
                opened = os.fstat(descriptor)
                if identity(opened) != identity(before):
                    _stop("active_release_lock_file_changed")
                try:
                    fcntl.flock(
                        descriptor,
                        (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB,
                    )
                except OSError:
                    _stop("active_release_lock_busy")
                after = path.lstat()
                if identity(after) != identity(opened):
                    _stop("active_release_lock_file_changed")
                identities.append((path, identity(opened), descriptor))
        except OSError:
            _stop("active_release_lock_unavailable")
        yield
        for path, expected, descriptor in identities:
            try:
                unchanged = identity(os.fstat(descriptor)) == expected and identity(path.lstat()) == expected
            except OSError:
                unchanged = False
            if not unchanged:
                _stop("active_release_lock_file_changed")
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _verify_active_release_under_lock(*, app_dir: Path, source_sha: str, release_slug: str,
                          release_json_sha256: str, archive_sha256: str,
                          candidate_receipt_sha256: str, baseline_source_sha: str,
                          baseline_release_slug: str, baseline_release_json_sha256: str,
                          baseline_archive_sha256: str, baseline_receipt_sha256: str,
                          baseline_compatibility_receipt_sha256: str,
                          run_id: str, run_attempt: str,
                          classifier_run_id: str, classifier_run_attempt: str) -> dict[str, Any]:
    """Reconfirm a committed release after a lost deploy marker, without writes."""
    if os.geteuid() != 0 or app_dir != APP_DIR:
        _stop("active_release_verification_root_or_path_invalid")
    run_slug = f"gha-{run_id}-{run_attempt}-{source_sha[:12]}"
    if (
        not SHA_RE.fullmatch(source_sha) or not HEX_RE.fullmatch(release_json_sha256)
        or not HEX_RE.fullmatch(archive_sha256) or not HEX_RE.fullmatch(candidate_receipt_sha256)
        or not SHA_RE.fullmatch(baseline_source_sha) or not HEX_RE.fullmatch(baseline_release_json_sha256)
        or not HEX_RE.fullmatch(baseline_archive_sha256) or not HEX_RE.fullmatch(baseline_receipt_sha256)
        or not HEX_RE.fullmatch(baseline_compatibility_receipt_sha256)
        or not DECIMAL_RE.fullmatch(run_id) or not DECIMAL_RE.fullmatch(run_attempt)
        or not DECIMAL_RE.fullmatch(classifier_run_id) or not DECIMAL_RE.fullmatch(classifier_run_attempt)
        or release_slug != run_slug
    ):
        _stop("active_release_verification_expected_identity_invalid")
    current_path = APP_DIR / "releases" / release_slug
    baseline_path = APP_DIR / "releases" / baseline_release_slug
    current_pointer = _stable_release_pointer(APP_DIR / "current", current_path, "active_release_current_pointer_invalid")
    previous_pointer = _stable_release_pointer(APP_DIR / "previous", baseline_path, "active_release_previous_pointer_invalid")
    shared = APP_DIR / "shared"
    if any(os.path.lexists(shared / name) for name in (
        ".release-operation.json", ".release-systemd-state.json", ".release-transaction.json",
    )):
        _stop("active_release_transaction_pending")

    def verify_release_json(path: Path, expected_sha: str, expected_source: str, expected_slug: str) -> None:
        raw = _read_root_private(path / "RELEASE.json", limit=64_000, mode=None)
        if hashlib.sha256(raw).hexdigest() != expected_sha:
            _stop("active_release_manifest_digest_invalid")
        value = _strict_json(raw, "active_release_manifest_invalid")
        if value.get("source_git_commit") != expected_source or value.get("release_slug") != expected_slug:
            _stop("active_release_manifest_binding_invalid")

    verify_release_json(current_path, release_json_sha256, source_sha, release_slug)
    verify_release_json(baseline_path, baseline_release_json_sha256, baseline_source_sha, baseline_release_slug)
    verified = verify_opened_gate(
        app_dir=app_dir, source_sha=source_sha, release_slug=release_slug,
        archive_sha256=archive_sha256, candidate_receipt_sha256=candidate_receipt_sha256,
        baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
        baseline_archive_sha256=baseline_archive_sha256,
        baseline_receipt_sha256=baseline_receipt_sha256,
        baseline_compatibility_receipt_sha256=baseline_compatibility_receipt_sha256,
    )
    candidate_raw = _read_root_private(
        shared / "candidate-acceptance" / release_slug / f"{candidate_receipt_sha256}.json",
        limit=MAX_RECEIPT_BYTES,
    )
    candidate = _strict_json(candidate_raw, "active_release_candidate_receipt_invalid")
    if (
        candidate.get("workflow_run_id") != run_id
        or candidate.get("workflow_run_attempt") != run_attempt
        or candidate.get("classifier_run_id") != classifier_run_id
        or candidate.get("classifier_run_attempt") != classifier_run_attempt
    ):
        _stop("active_release_workflow_identity_invalid")

    gate_module = runpy.run_path(str(Path(__file__).resolve().with_name("platform_nginx_public_gate.py")))
    certificate = gate_module["_origin_certificate_der"]()
    for route in ("/api/v1/health/live", "/api/v1/health/ready"):
        status, body, headers = gate_module["_https_response"]("127.0.0.1", route, certificate)
        if status != 200 or len(body) > 1024 * 1024:
            _stop("active_release_http_health_invalid")
        if route.endswith("/ready"):
            if "application/json" not in headers.get("content-type", "").lower():
                _stop("active_release_http_health_invalid")
            try:
                health = _strict_json(body, "active_release_http_health_invalid")
            except ReceiptError:
                raise
            if health.get("status") != "ok" or health.get("service") != "deadlock-platform-api":
                _stop("active_release_http_health_invalid")
    status, body, headers = gate_module["_https_response"]("127.0.0.1", "/", certificate)
    if status != 200 or len(body) > 1024 * 1024 or "text/html" not in headers.get("content-type", "").lower():
        _stop("active_release_web_health_invalid")
    systemd_state = runpy.run_path(str(Path(__file__).resolve().with_name("platform_release_systemd_state.py")))
    verified_policy = verified.get("candidate_unit_config_policy")
    if verified_policy == "stable-config-v2":
        active_unit_digest = systemd_state["candidate_unit_config_digest"](
            app_dir, stable_policy="stable-config-v2", expected_release=current_path,
        )
    elif verified_policy == "stable-config-v1":
        active_unit_digest = systemd_state["candidate_unit_config_digest"](app_dir, stable_policy=True)
    elif verified_policy is None:
        active_unit_digest = systemd_state["candidate_unit_config_digest"](app_dir)
    else:
        _stop("active_release_unit_config_policy_invalid")
    if active_unit_digest != verified.get("candidate_unit_config_sha256"):
        _stop("active_release_systemd_config_changed_during_verification")
    if verified_policy in {"stable-config-v1", "stable-config-v2"}:
        systemd_state["validate_candidate_unit_runtime_state"]()

    if (
        _stable_release_pointer(APP_DIR / "current", current_path, "active_release_current_pointer_changed")
        != current_pointer
        or _stable_release_pointer(APP_DIR / "previous", baseline_path, "active_release_previous_pointer_changed")
        != previous_pointer
        or any(os.path.lexists(shared / name) for name in (
            ".release-operation.json", ".release-systemd-state.json", ".release-transaction.json",
        ))
    ):
        _stop("active_release_state_changed_during_verification")
    return {
        "schema": 1,
        "status": "opened_release_verified",
        "source_sha": source_sha,
        "release_slug": release_slug,
        "release_json_sha256": release_json_sha256,
        "archive_sha256": archive_sha256,
        "candidate_receipt_sha256": candidate_receipt_sha256,
        "candidate_unit_config_sha256": verified["candidate_unit_config_sha256"],
        "baseline_source_sha": baseline_source_sha,
        "baseline_release_slug": baseline_release_slug,
        "baseline_release_json_sha256": baseline_release_json_sha256,
        "baseline_receipt_sha256": baseline_receipt_sha256,
        "baseline_compatibility_receipt_sha256": baseline_compatibility_receipt_sha256,
        "workflow_run_id": run_id,
        "workflow_run_attempt": run_attempt,
        "classifier_run_id": classifier_run_id,
        "classifier_run_attempt": classifier_run_attempt,
        "operation_id": verified["operation_id"],
        "opened_receipt_sha256": hashlib.sha256(_read_root_private(shared / ".release-public-gate.json", limit=256_000)).hexdigest(),
        "host_proof_sha256": hashlib.sha256(_read_root_private(shared / ".candidate-host-gate.json", limit=256_000)).hexdigest(),
        "transaction_pending": False,
        "systemd_runtime_policy_validated": True,
        "http_health_validated": True,
        "write_performed": False,
    }


def verify_active_release(*, app_dir: Path, source_sha: str, release_slug: str,
                          release_json_sha256: str, archive_sha256: str,
                          candidate_receipt_sha256: str, baseline_source_sha: str,
                          baseline_release_slug: str, baseline_release_json_sha256: str,
                          baseline_archive_sha256: str, baseline_receipt_sha256: str,
                          baseline_compatibility_receipt_sha256: str,
                          run_id: str, run_attempt: str,
                          classifier_run_id: str, classifier_run_attempt: str) -> dict[str, Any]:
    with _active_release_read_locks():
        return _verify_active_release_under_lock(
            app_dir=app_dir, source_sha=source_sha, release_slug=release_slug,
            release_json_sha256=release_json_sha256, archive_sha256=archive_sha256,
            candidate_receipt_sha256=candidate_receipt_sha256,
            baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
            baseline_release_json_sha256=baseline_release_json_sha256,
            baseline_archive_sha256=baseline_archive_sha256,
            baseline_receipt_sha256=baseline_receipt_sha256,
            baseline_compatibility_receipt_sha256=baseline_compatibility_receipt_sha256,
            run_id=run_id, run_attempt=run_attempt,
            classifier_run_id=classifier_run_id,
            classifier_run_attempt=classifier_run_attempt,
        )


def _project_candidate_receipt(
    raw: bytes,
    *,
    source_sha: str,
    release_slug: str,
    receipt_sha256: str,
    archive_sha256: str,
    allow_database_binding: bool = False,
) -> dict[str, Any]:
    if hashlib.sha256(raw).hexdigest() != receipt_sha256:
        _stop("active_release_receipt_projection_digest_invalid")
    value = _strict_json(raw, "active_release_receipt_projection_json_invalid")
    match = SLUG_RE.fullmatch(release_slug)
    if match is None:
        _stop("active_release_receipt_projection_identity_invalid")
    expected = {
        "source_sha": source_sha,
        "release_slug": release_slug,
        "archive_sha256": archive_sha256,
        "outer_artifact_id": value.get("outer_artifact_id"),
        "outer_artifact_digest": value.get("outer_artifact_digest"),
        "archive_origin_run_id": match.group(1),
        "archive_origin_run_attempt": match.group(2),
        "workflow_run_id": value.get("workflow_run_id"),
        "workflow_run_attempt": value.get("workflow_run_attempt"),
        "classifier_run_id": value.get("classifier_run_id"),
        "classifier_run_attempt": value.get("classifier_run_attempt"),
        "security_provenance_digest": value.get("security_provenance_digest") or "none",
        "baseline_proof_digest": value.get("baseline_runtime_proof_digest") or "none",
        "candidate_receipt_sha256": receipt_sha256,
    }
    validate_receipt(raw, expected=expected, allow_database_binding=allow_database_binding)
    return value


def verify_active_release_from_receipts(*, app_dir: Path, source_sha: str,
                                        release_slug: str, run_id: str,
                                        run_attempt: str) -> dict[str, Any]:
    """Reconfirm the active release from retained root-owned receipts only.

    The four caller inputs identify the original deploy attempt. Every remaining
    verifier input is projected from the stable opened gate, immutable release
    manifests, and content-addressed root-owned CI receipts; no deployment
    packet or writable recovery capability is accepted.
    """
    if os.geteuid() != 0 or app_dir != APP_DIR:
        _stop("active_release_verification_root_or_path_invalid")
    slug_match = SLUG_RE.fullmatch(release_slug)
    if (
        not SHA_RE.fullmatch(source_sha) or slug_match is None
        or slug_match.group(3) != source_sha[:12]
        or slug_match.group(1) != run_id or slug_match.group(2) != run_attempt
        or not DECIMAL_RE.fullmatch(run_id) or not DECIMAL_RE.fullmatch(run_attempt)
    ):
        _stop("active_release_verification_expected_identity_invalid")

    with _active_release_read_locks():
        shared = app_dir / "shared"
        gate_raw = _read_root_private(shared / ".release-public-gate.json", limit=256_000)
        gate = _strict_json(gate_raw, "active_release_gate_projection_invalid")
        if (
            gate.get("state") != "opened"
            or gate.get("candidate_source_sha") != source_sha
            or gate.get("candidate_release") != str(app_dir / "releases" / release_slug)
        ):
            _stop("active_release_gate_projection_binding_invalid")
        candidate_archive_sha = gate.get("candidate_artifact_sha256")
        candidate_receipt_sha = gate.get("candidate_ci_receipt_sha256")
        baseline_receipt_sha = gate.get("baseline_ci_receipt_sha256")
        compatibility_sha = gate.get("baseline_compatibility_receipt_sha256")
        if any(not isinstance(value, str) or not HEX_RE.fullmatch(value) for value in (
            candidate_archive_sha, candidate_receipt_sha, baseline_receipt_sha, compatibility_sha,
        )):
            _stop("active_release_gate_projection_digest_invalid")

        candidate_path = app_dir / "releases" / release_slug
        candidate_manifest_raw = _read_root_private(candidate_path / "RELEASE.json", limit=64_000, mode=None)
        candidate_manifest = _strict_json(candidate_manifest_raw, "active_release_manifest_invalid")
        if (
            candidate_manifest.get("source_git_commit") != source_sha
            or candidate_manifest.get("release_slug") != release_slug
        ):
            _stop("active_release_manifest_binding_invalid")

        previous_path = app_dir / "previous"
        try:
            pointer_before = previous_path.lstat()
            previous_target = os.readlink(previous_path)
            previous_resolved = previous_path.resolve(strict=True)
            pointer_after = previous_path.lstat()
        except OSError:
            _stop("active_release_previous_pointer_invalid")
        if (
            not stat.S_ISLNK(pointer_before.st_mode) or pointer_before.st_uid != 0
            or pointer_before.st_gid != 0 or pointer_before.st_nlink != 1
            or (pointer_before.st_dev, pointer_before.st_ino, pointer_before.st_mtime_ns, pointer_before.st_ctime_ns)
            != (pointer_after.st_dev, pointer_after.st_ino, pointer_after.st_mtime_ns, pointer_after.st_ctime_ns)
            or not previous_target.startswith(str(app_dir / "releases") + "/")
            or previous_target != str(app_dir / "releases" / Path(previous_target).name)
            or previous_resolved != Path(previous_target)
        ):
            _stop("active_release_previous_pointer_invalid")
        baseline_release_slug = Path(previous_target).name
        baseline_slug_match = SLUG_RE.fullmatch(baseline_release_slug)
        if baseline_slug_match is None:
            _stop("active_release_baseline_identity_invalid")
        baseline_path = app_dir / "releases" / baseline_release_slug
        baseline_manifest_raw = _read_root_private(baseline_path / "RELEASE.json", limit=64_000, mode=None)
        baseline_manifest = _strict_json(baseline_manifest_raw, "active_release_baseline_manifest_invalid")
        baseline_source_sha = baseline_manifest.get("source_git_commit")
        if (
            not isinstance(baseline_source_sha, str)
            or baseline_manifest.get("release_slug") != baseline_release_slug
            or baseline_slug_match.group(3) != baseline_source_sha[:12]
            or not SHA_RE.fullmatch(baseline_source_sha)
        ):
            _stop("active_release_baseline_manifest_binding_invalid")

        candidate_receipt_raw = _read_root_private(
            shared / "candidate-acceptance" / release_slug / f"{candidate_receipt_sha}.json",
            limit=MAX_RECEIPT_BYTES,
        )
        candidate_receipt = _project_candidate_receipt(
            candidate_receipt_raw, source_sha=source_sha, release_slug=release_slug,
            receipt_sha256=candidate_receipt_sha, archive_sha256=candidate_archive_sha,
        )
        if (
            candidate_receipt.get("workflow_run_id") != run_id
            or candidate_receipt.get("workflow_run_attempt") != run_attempt
        ):
            _stop("active_release_workflow_identity_invalid")
        baseline_receipt_raw = _read_root_private(
            shared / "candidate-acceptance" / baseline_release_slug / f"{baseline_receipt_sha}.json",
            limit=MAX_RECEIPT_BYTES,
        )
        baseline_receipt_projection = _strict_json(
            baseline_receipt_raw, "active_release_baseline_receipt_invalid",
        )
        baseline_archive_sha = baseline_receipt_projection.get("artifact_sha256")
        if not isinstance(baseline_archive_sha, str) or not HEX_RE.fullmatch(baseline_archive_sha):
            _stop("active_release_baseline_receipt_invalid")
        _project_candidate_receipt(
            baseline_receipt_raw, source_sha=baseline_source_sha,
            release_slug=baseline_release_slug, receipt_sha256=baseline_receipt_sha,
            archive_sha256=baseline_archive_sha, allow_database_binding=True,
        )

        result = _verify_active_release_under_lock(
            app_dir=app_dir, source_sha=source_sha, release_slug=release_slug,
            release_json_sha256=hashlib.sha256(candidate_manifest_raw).hexdigest(),
            archive_sha256=candidate_archive_sha, candidate_receipt_sha256=candidate_receipt_sha,
            baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
            baseline_release_json_sha256=hashlib.sha256(baseline_manifest_raw).hexdigest(),
            baseline_archive_sha256=baseline_archive_sha, baseline_receipt_sha256=baseline_receipt_sha,
            baseline_compatibility_receipt_sha256=compatibility_sha,
            run_id=run_id, run_attempt=run_attempt,
            classifier_run_id=candidate_receipt["classifier_run_id"],
            classifier_run_attempt=candidate_receipt["classifier_run_attempt"],
        )
    return {**result, "workflow_conclusion_attested": False}


def _validate_historical_prior_open_transaction(shared: Path, expected_sha256: str) -> dict[str, Any]:
    if not HEX_RE.fullmatch(expected_sha256):
        _stop("candidate_gate_historical_transaction_binding_invalid")
    if os.path.lexists(shared / ".release-transaction.json"):
        _stop("candidate_gate_historical_transaction_binding_invalid")
    raw = _read_root_private(shared / ".release-operation.json", limit=64_000)
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        _stop("candidate_gate_historical_transaction_binding_invalid")
    record = _strict_json(raw, "candidate_gate_historical_transaction_invalid")
    operation = record.get("operation")
    phase = record.get("phase")
    expected_current = str(APP_DIR / "releases" / INCIDENT_P_RELEASE_SLUG)
    expected_previous = str(APP_DIR / "releases" / INCIDENT_E_RELEASE_SLUG)
    if (
        record.get("app_dir") != str(APP_DIR)
        or record.get("current_before") != expected_current
        or record.get("previous_before") != expected_previous
        or (operation, phase) not in {
            ("install", "quiesce-pending"),
            ("rollback", "prepared"),
        }
    ):
        _stop("candidate_gate_historical_transaction_binding_invalid")
    # Reuse the trusted transaction module's canonical schema validator rather
    # than inventing a second key list. Quiesce records intentionally have no
    # operation_id; prepared rollback records use the full transaction schema
    # and require one.
    transaction_path = Path(__file__).resolve().with_name("platform_release_transaction.py")
    try:
        transaction_helpers = runpy.run_path(str(transaction_path))
        if operation == "install":
            validator = transaction_helpers.get("_validate_quiesce_record_schema")
            if not callable(validator):
                _stop("candidate_gate_historical_transaction_schema_unavailable")
            record = validator(record)
        else:
            validator = transaction_helpers.get("_validate_record")
            if not callable(validator):
                _stop("candidate_gate_historical_transaction_schema_unavailable")
            record = validator(shared / ".release-operation.json", record)
    except ReceiptError:
        raise
    except Exception as exc:
        raise ReceiptError("candidate_gate_historical_transaction_binding_invalid") from exc
    return record


def verify_historical_opened_gate_incident(
    *, _allow_exact_closed_snippet: bool = False, _locks_held: bool = False,
    _prior_open_transaction_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify the one retained P incident from authenticated host artifacts.

    Its finalized closed receipt preimage was not retained. The immutable
    stage/host/opened graph still binds the opaque closed digest, so this
    narrowly fixed verifier reports that limitation explicitly and never
    promotes the failed GitHub deployment job to success.
    """
    if _prior_open_transaction_sha256 is not None and not _locks_held:
        _stop("candidate_gate_historical_transaction_lock_required")
    if _prior_open_transaction_sha256 is not None and _allow_exact_closed_snippet:
        _stop("candidate_gate_historical_transaction_binding_invalid")
    if not _locks_held:
        with _active_release_read_locks(exclusive=True):
            return verify_historical_opened_gate_incident(
                _allow_exact_closed_snippet=_allow_exact_closed_snippet,
                _locks_held=True,
                _prior_open_transaction_sha256=_prior_open_transaction_sha256,
            )
    if os.geteuid() != 0:
        _stop("candidate_gate_root_required")
    source_sha = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
    release_slug = "gha-49409072065-1-1b3b150bd0b6"
    release_json_sha256 = "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c"
    archive_sha256 = "9d6a544832c716ab78d6dd9b9f11fd8abff6eec68cb207f14904608674cd859a"
    candidate_receipt_sha256 = "b31f603a324626a2b235af1908e07d6b8489ea83858307373b1e96f5f80ae551"
    baseline_source_sha = "e587696c3e320ae32484d5b3ba826b94745af5ec"
    baseline_release_slug = "gha-46333083805-1-e587696c3e32"
    baseline_archive_sha256 = "8f79ea09cd5fdda5cae0f812fa7ded6a5ede7d03893037dc1b6112a63e0610c2"
    baseline_receipt_sha256 = "e256345f8bc63fa8401ecafff493f264fcf066b9c5d04b04b9072da0187846af"
    compatibility_sha256 = "1146294007f76f94da0a2775c7fc5ba0e2eb6d1b26275cad0756f934ec80b5a5"
    expected_opened_sha256 = "c354b79db74d171b7abe107176c8fea2ab0c857095f1c8738eb7aecea6f0bd78"
    expected_closed_sha256 = "4bb20215b1e4cadc866e2e80763518ea024ee3b881e33be7e8cfb6e8f7ff9aa7"
    expected_stage_sha256 = "4539c44c2dc1ea6ba68d979828d352f043d30a9cdffbb38adb036913a5c2cf9d"
    expected_host_proof_sha256 = "06302a43bb0248affe01d538c2faa13c470065c03b463dc193cd377f7423c965"
    expected_preopen_sha256 = "867cac23dc350a0bd995201caf9276532c92ff32f094b4d258d9b0ea96339dcf"
    expected_operation_id = "a66c62d212cbd491444f5b39f6fc9746"
    expected_closed_ns = 1797288447228932385
    expected_opened_ns = 1797288589189726593

    shared = APP_DIR / "shared"
    current = APP_DIR / "current"
    previous = APP_DIR / "previous"
    try:
        def verify_pointer(path: Path, expected: Path, stage: str) -> None:
            try:
                before = path.lstat()
                target = os.readlink(path)
                resolved = path.resolve(strict=True)
                after = path.lstat()
            except OSError:
                _stop(stage)
            if (
                not stat.S_ISLNK(before.st_mode)
                or before.st_uid != 0 or before.st_gid != 0 or before.st_nlink != 1
                or (before.st_dev, before.st_ino, before.st_ctime_ns, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_ctime_ns, after.st_mtime_ns)
                or os.readlink(path) != target
                or not target.startswith("/opt/oldsparky/platform/releases/")
                or resolved != expected
            ):
                _stop(stage)

        verify_pointer(current, APP_DIR / "releases" / release_slug, "candidate_gate_incident_current_pointer_invalid")
        verify_pointer(previous, APP_DIR / "releases" / baseline_release_slug, "candidate_gate_incident_previous_pointer_invalid")
        allowed_transaction = _prior_open_transaction_sha256 is not None
        for marker in (
            shared / ".release-systemd-state.json",
            shared / ".release-public-gate-reclose.json",
            shared / ".migration-pending.json",
        ):
            if os.path.lexists(marker):
                _stop("candidate_gate_incident_transaction_pending")
        operation_path = shared / ".release-operation.json"
        legacy_transaction_path = shared / ".release-transaction.json"
        if allowed_transaction:
            if os.path.lexists(legacy_transaction_path):
                _stop("candidate_gate_incident_transaction_pending")
            _validate_historical_prior_open_transaction(shared, cast(str, _prior_open_transaction_sha256))
        elif os.path.lexists(operation_path) or os.path.lexists(legacy_transaction_path):
            _stop("candidate_gate_incident_transaction_pending")
        release_raw = _read_root_private(current.resolve(strict=True) / "RELEASE.json", limit=64_000, mode=None)
        if hashlib.sha256(release_raw).hexdigest() != release_json_sha256:
            _stop("candidate_gate_incident_release_digest_invalid")
        release_value = _strict_json(release_raw, "candidate_gate_incident_release_json_invalid")
        if release_value.get("source_git_commit") != source_sha or release_value.get("release_slug") != release_slug:
            _stop("candidate_gate_incident_release_binding_invalid")
        opened_raw = _read_root_private(shared / ".release-public-gate.json", limit=256_000)
        if hashlib.sha256(opened_raw).hexdigest() != expected_opened_sha256:
            _stop("candidate_gate_incident_opened_digest_invalid")
        stage_raw = _read_root_private(shared / ".release-public-gate-stage.json", limit=256_000)
        if hashlib.sha256(stage_raw).hexdigest() != expected_stage_sha256:
            _stop("candidate_gate_incident_stage_digest_invalid")
        proof_raw = read_bound_host_proof(
            shared, proof_name=".candidate-host-gate.json", proof_sha256=expected_host_proof_sha256,
            operation_id=expected_operation_id, kind="platform-candidate-host-gate",
        )
        proof_value = _strict_json(proof_raw, "candidate_gate_incident_host_proof_json_invalid")
        stage_value = _strict_json(stage_raw, "candidate_gate_incident_stage_json_invalid")
        gate_value = _strict_json(opened_raw, "candidate_gate_incident_opened_json_invalid")
        preopen = proof_value.get("preopen_deploy_smoke")
        if not isinstance(preopen, dict):
            _stop("candidate_gate_incident_preopen_proof_invalid")
        preopen_raw = _json_bytes(preopen)
        if hashlib.sha256(preopen_raw).hexdigest() != expected_preopen_sha256:
            _stop("candidate_gate_incident_preopen_digest_invalid")
        candidate_raw = _read_root_private(
            shared / "candidate-acceptance" / release_slug / f"{candidate_receipt_sha256}.json",
            limit=MAX_RECEIPT_BYTES,
        )
        candidate_value = _strict_json(candidate_raw, "candidate_gate_incident_candidate_receipt_invalid")
        compatibility_raw = _read_root_private(
            shared / "baseline-compatibility" / baseline_release_slug / f"{compatibility_sha256}.json",
            limit=MAX_RECEIPT_BYTES,
        )
        if hashlib.sha256(compatibility_raw).hexdigest() != compatibility_sha256:
            _stop("candidate_gate_incident_compatibility_digest_invalid")
        operation_id = gate_value.get("operation_id")
        if (
            operation_id != expected_operation_id
            or gate_value.get("closed_unix_ns") != expected_closed_ns
            or gate_value.get("opened_unix_ns") != expected_opened_ns
            or gate_value.get("closed_receipt_sha256") != expected_closed_sha256
            or gate_value.get("candidate_host_proof_sha256") != expected_host_proof_sha256
            or stage_value.get("closed_receipt_sha256") != expected_closed_sha256
            or stage_value.get("operation_id") != operation_id
            or proof_value.get("gate_receipt_sha256") != expected_closed_sha256
            or proof_value.get("public_gate_stage_receipt_sha256") != expected_stage_sha256
            or proof_value.get("preopen_deploy_smoke_sha256") != expected_preopen_sha256
            or candidate_value.get("security_provenance_digest") != "f359012e7c493731dbd879f3cd96cc5a4a49de06e684e73f7aa087dad759a053"
        ):
            _stop("candidate_gate_incident_graph_binding_invalid")
        verified = verify_opened_gate(
            app_dir=APP_DIR, source_sha=source_sha, release_slug=release_slug,
            archive_sha256=archive_sha256, candidate_receipt_sha256=candidate_receipt_sha256,
            baseline_source_sha=baseline_source_sha, baseline_release_slug=baseline_release_slug,
            baseline_archive_sha256=baseline_archive_sha256, baseline_receipt_sha256=baseline_receipt_sha256,
            baseline_compatibility_receipt_sha256=compatibility_sha256,
            _allow_anchored_historical_closed_digest=True,
            _historical_unit_config_tools_dir=INCIDENT_C968_TOOLS_DIR,
            _allow_exact_incident_closed_snippet=_allow_exact_closed_snippet,
        )
        if verified.get("operation_id") != expected_operation_id:
            _stop("candidate_gate_incident_graph_binding_invalid")
        if not isinstance(preopen.get("checks"), dict) or sum(value is True for value in preopen["checks"].values()) != 33:
            _stop("candidate_gate_incident_preopen_checks_invalid")
        host_checks = proof_value.get("checks")
        if not isinstance(host_checks, dict) or sum(value is True for value in host_checks.values()) != 14:
            _stop("candidate_gate_incident_host_checks_invalid")
    except OSError:
        _stop("candidate_gate_incident_evidence_unavailable")

    return {
        "schema": 1,
        "status": "committed_host_predecessor",
        "source_sha": source_sha,
        "release_slug": release_slug,
        "release_json_sha256": release_json_sha256,
        "archive_sha256": archive_sha256,
        "outer_artifact_id": candidate_value["outer_artifact_id"],
        "outer_artifact_digest": candidate_value["outer_artifact_digest"],
        "candidate_receipt_sha256": candidate_receipt_sha256,
        "security_provenance_digest": candidate_value["security_provenance_digest"],
        "security_run_id": candidate_value["classifier_run_id"],
        "security_run_attempt": candidate_value["classifier_run_attempt"],
        "baseline_source_sha": baseline_source_sha,
        "baseline_release_slug": baseline_release_slug,
        "baseline_archive_sha256": baseline_archive_sha256,
        "baseline_receipt_sha256": baseline_receipt_sha256,
        "baseline_compatibility_receipt_sha256": compatibility_sha256,
        "operation_id": expected_operation_id,
        "gate_closed_unix_ns": expected_closed_ns,
        "gate_opened_unix_ns": expected_opened_ns,
        "closed_receipt_sha256": expected_closed_sha256,
        "opened_receipt_sha256": expected_opened_sha256,
        "stage_receipt_sha256": expected_stage_sha256,
        "host_proof_sha256": expected_host_proof_sha256,
        "preopen_smoke_sha256": expected_preopen_sha256,
        "host_checks_passed": 14,
        "preopen_checks_passed": 33,
        "transaction_pending": False,
        "deploy_workflow_conclusion_attested": False,
        "historical_closed_receipt_preimage_available": False,
        "historical_candidate_unit_config_sha256": INCIDENT_P_RECORDED_UNIT_CONFIG_SHA256,
        "historical_candidate_unit_config_reproducible": False,
        "current_candidate_unit_config_sha256": INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_SHA256,
        "current_candidate_unit_config_validated": True,
        "current_candidate_unit_config_policy": INCIDENT_P_CURRENT_STABLE_UNIT_CONFIG_POLICY,
        "current_candidate_unit_config_host_tools_sha": INCIDENT_C968_TOOLS_DIR.name,
    }


def verify_incident_gate_repair_precheck() -> dict[str, Any]:
    """Fixed, exclusive-lock proof check for the single closed-snippet repair."""
    result = verify_historical_opened_gate_incident(_allow_exact_closed_snippet=True)
    return {
        **result,
        "repair_precheck": True,
        "snippet_sha256": "35859d7866f306bdafd4c29ccb0758da66871e2f765c4856650cdedd9d8b21de",
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    file_command = commands.add_parser("verify-and-store")
    stdin_command = commands.add_parser("verify-and-store-stdin")
    baseline_stdin_command = commands.add_parser("verify-and-store-baseline-stdin")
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
    active_command = commands.add_parser("verify-active-release")
    for name in (
        "app-dir", "expected-source-sha", "expected-release-slug", "expected-release-json-sha256",
        "expected-archive-sha256", "expected-candidate-receipt-sha256", "expected-baseline-source-sha",
        "expected-baseline-release-slug", "expected-baseline-release-json-sha256",
        "expected-baseline-archive-sha256", "expected-baseline-receipt-sha256",
        "expected-baseline-compatibility-receipt-sha256", "expected-run-id", "expected-run-attempt",
        "expected-classifier-run-id", "expected-classifier-run-attempt",
    ):
        active_command.add_argument(f"--{name}", required=True)
    receipt_active_command = commands.add_parser("verify-active-release-from-receipts")
    for name in ("app-dir", "expected-source-sha", "expected-release-slug", "expected-run-id", "expected-run-attempt"):
        receipt_active_command.add_argument(f"--{name}", required=True)
    compatibility_command = commands.add_parser("verify-baseline-compatibility-stdin")
    compatibility_command.add_argument("--app-dir", required=True)
    compatibility_command.add_argument("--expected-baseline-b64", required=True)
    compatibility_command.add_argument("--expected-candidate-b64", required=True)
    compatibility_command.add_argument("--expected-receipt-sha256", required=True)
    commands.add_parser("verify-incident-gate-repair-precheck")
    for command in (file_command, stdin_command, baseline_stdin_command):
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
    baseline_stdin_command.add_argument("--expected-database-oid", required=True, type=int)
    baseline_stdin_command.add_argument("--expected-database-binding-sha256", required=True)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = _parse_args(argv)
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
        elif arguments.command == "verify-incident-gate-repair-precheck":
            result = verify_incident_gate_repair_precheck()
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
        elif arguments.command == "verify-active-release":
            result = verify_active_release(
                app_dir=Path(arguments.app_dir), source_sha=arguments.expected_source_sha,
                release_slug=arguments.expected_release_slug,
                release_json_sha256=arguments.expected_release_json_sha256,
                archive_sha256=arguments.expected_archive_sha256,
                candidate_receipt_sha256=arguments.expected_candidate_receipt_sha256,
                baseline_source_sha=arguments.expected_baseline_source_sha,
                baseline_release_slug=arguments.expected_baseline_release_slug,
                baseline_release_json_sha256=arguments.expected_baseline_release_json_sha256,
                baseline_archive_sha256=arguments.expected_baseline_archive_sha256,
                baseline_receipt_sha256=arguments.expected_baseline_receipt_sha256,
                baseline_compatibility_receipt_sha256=arguments.expected_baseline_compatibility_receipt_sha256,
                run_id=arguments.expected_run_id, run_attempt=arguments.expected_run_attempt,
                classifier_run_id=arguments.expected_classifier_run_id,
                classifier_run_attempt=arguments.expected_classifier_run_attempt,
            )
        elif arguments.command == "verify-active-release-from-receipts":
            result = verify_active_release_from_receipts(
                app_dir=Path(arguments.app_dir), source_sha=arguments.expected_source_sha,
                release_slug=arguments.expected_release_slug, run_id=arguments.expected_run_id,
                run_attempt=arguments.expected_run_attempt,
            )
        elif arguments.command in {
            "verify-and-store", "verify-and-store-stdin", "verify-and-store-baseline-stdin",
        }:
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
            if arguments.command == "verify-and-store":
                result = verify_and_store(
                    app_dir=Path(arguments.app_dir),
                    receipt_input=Path(arguments.receipt_input),
                    expected=expected,
                )
            else:
                allow_database_binding = arguments.command == "verify-and-store-baseline-stdin"
                if allow_database_binding:
                    expected["database_oid"] = arguments.expected_database_oid
                    expected["database_binding_sha256"] = arguments.expected_database_binding_sha256
                raw = sys.stdin.buffer.read(MAX_RECEIPT_BYTES + 1)
                if len(raw) > MAX_RECEIPT_BYTES:
                    _stop("candidate_receipt_size_invalid")
                result = verify_and_store_bytes(
                    app_dir=Path(arguments.app_dir),
                    raw=raw,
                    expected=expected,
                    allow_database_binding=allow_database_binding,
                )
    except ReceiptError as exc:
        print(f"candidate acceptance receipt refused: {exc.stage}", file=sys.stderr)
        return 1
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
