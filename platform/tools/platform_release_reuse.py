#!/usr/bin/env python3
"""Validate and repackage a canonical release without rebuilding its payload.

The reuse input is an exact archive from the trusted Security workflow.  This
module checks the archive and its source-bound manifest before extraction,
rejects runtime-slug references in payload paths or bytes, and changes only the
two release identity fields when preparing a production release tree.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from typing import Any


TOOLS_ROOT = Path(__file__).resolve().parent
if str(TOOLS_ROOT) not in sys.path:
    sys.path.insert(0, str(TOOLS_ROOT))

import platform_validate_release_artifact as artifact_validator  # noqa: E402


MANIFEST_SCHEMA = 1
MANIFEST_KIND = "platform-canonical-release-reuse"
MANIFEST_MAX_BYTES = 64 * 1024
MAX_CHECKSUM_BYTES = 256
MAX_SCAN_MEMBER_BYTES = artifact_validator.MAX_MEMBER_BYTES
MAX_SCAN_BYTES = artifact_validator.MAX_EXPANDED_BYTES
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA64 = re.compile(r"[0-9a-f]{64}\Z")
RUN_ID = re.compile(r"[1-9][0-9]{0,31}\Z")
SOURCE_SLUG = re.compile(r"gha-runtime-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9]{8}T[0-9]{6}Z\Z")
DEPLOY_SLUG = re.compile(r"gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}\Z")
TIMESTAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z\Z")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}\Z")
INPUT_FILES = (
    ".github/workflows/platform-security.yml",
    ".github/actions/platform-release-build/action.yml",
    ".github/actions/platform-release-build/build.sh",
    "platform/apps/platform_web/package.json",
    "platform/apps/platform_web/package-lock.json",
    "platform/requirements-platform.txt",
    "platform/requirements-platform.lock.txt",
    "platform/tools/platform_build_release.sh",
    "platform/tools/platform_build_live_qa_runtime.py",
    "platform/tools/platform_live_qa_guard.py",
    "platform/tools/platform_validate_release_artifact.py",
    "platform/tools/platform_validate_wheelhouse.py",
    "platform/tools/platform_release_venv_capacity.py",
    "platform/tools/platform_release_reuse.py",
    "platform/tools/platform_security_release_reuse.py",
    "platform/tools/platform_workflow_provenance.py",
)
MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "kind",
        "repository",
        "source_sha",
        "security_run_id",
        "security_run_attempt",
        "producer_job",
        "compression",
        "python_contract",
        "source_release_slug",
        "source_release_ref",
        "source_built_at_utc",
        "source_web_build_id",
        "source_node_version",
        "source_npm_version",
        "source_archive_sha256",
        "source_release_json_sha256",
        "input_sha256",
    }
)
DIAGNOSTIC_REASONS = frozenset(
    {
        "archive-empty",
        "archive-member-path",
        "archive-member-size",
        "archive-member-unavailable",
        "archive-read",
        "archive-root",
        "archive-size-limit",
        "checksum-encoding",
        "checksum-mismatch",
        "checksum-shape",
        "file-changed",
        "file-metadata",
        "file-open",
        "file-read",
        "file-size-limit",
        "file-unavailable",
        "manifest-inputs",
        "manifest-input-digests",
        "manifest-input-fingerprints",
        "manifest-input-mismatch",
        "pax-linkpath-member-mismatch",
        "pax-path-member-mismatch",
        "release-identity",
        "release-manifest-changed",
        "release-manifest-invalid",
        "release-manifest-member",
        "release-manifest-read",
        "release-manifest-shape",
        "release-manifest-size",
        "release-manifest-unavailable",
        "runtime-slug-link-reference",
        "runtime-slug-manifest-key",
        "runtime-slug-manifest-value",
        "runtime-slug-owner-reference",
        "runtime-slug-path-reference",
        "runtime-slug-pax-reference",
        "runtime-slug-reference",
        "source-release-slug",
    }
)


class ReuseError(ValueError):
    """The canonical archive cannot be safely reused."""


def _fail(reason: str) -> ReuseError:
    return ReuseError(reason)


def diagnostic_reason(error: BaseException) -> str:
    """Return a closed, path-free failure code for workflow diagnostics."""

    if isinstance(error, ReuseError):
        reason = str(error)
        if reason in DIAGNOSTIC_REASONS:
            return reason
    if isinstance(error, artifact_validator.ArtifactError):
        return "canonical-archive-validation"
    if isinstance(error, (tarfile.TarError, EOFError)):
        return "archive-format"
    if isinstance(error, OSError):
        return "filesystem-validation"
    return "validation"


def _stable_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_gid,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _read_regular(path: Path, *, maximum_bytes: int) -> bytes:
    try:
        before = path.lstat()
    except OSError as exc:
        raise _fail("file-unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or before.st_nlink != 1
        or before.st_size < 0
        or before.st_size > maximum_bytes
    ):
        raise _fail("file-metadata")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise _fail("file-open") from exc
    try:
        opened = os.fstat(descriptor)
        if _stable_identity(opened) != _stable_identity(before):
            raise _fail("file-changed")
        payload = bytearray()
        while len(payload) <= maximum_bytes:
            chunk = os.read(descriptor, min(1024 * 1024, maximum_bytes + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
        after = os.fstat(descriptor)
        current = path.lstat()
        if (
            len(payload) > maximum_bytes
            or _stable_identity(after) != _stable_identity(opened)
            or _stable_identity(current) != _stable_identity(opened)
        ):
            raise _fail("file-changed")
        return bytes(payload)
    except OSError as exc:
        raise _fail("file-read") from exc
    finally:
        os.close(descriptor)


def _hash_regular(path: Path, *, maximum_bytes: int) -> tuple[str, int]:
    try:
        before = path.lstat()
    except OSError as exc:
        raise _fail("file-unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or before.st_nlink != 1
        or before.st_size < 0
        or before.st_size > maximum_bytes
    ):
        raise _fail("file-metadata")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise _fail("file-open") from exc
    try:
        opened = os.fstat(descriptor)
        if _stable_identity(opened) != _stable_identity(before):
            raise _fail("file-changed")
        digest = hashlib.sha256()
        size = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            size += len(chunk)
            if size > maximum_bytes:
                raise _fail("file-size-limit")
            digest.update(chunk)
        after = os.fstat(descriptor)
        current = path.lstat()
        if (
            size != opened.st_size
            or _stable_identity(after) != _stable_identity(opened)
            or _stable_identity(current) != _stable_identity(opened)
        ):
            raise _fail("file-changed")
        return digest.hexdigest(), size
    except OSError as exc:
        raise _fail("file-read") from exc
    finally:
        os.close(descriptor)


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _fail("json-duplicate-key")
        result[key] = value
    return result


def _decode_json(raw: bytes, *, label: str) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ReuseError) as exc:
        raise _fail(f"{label}-invalid") from exc
    if not isinstance(value, dict):
        raise _fail(f"{label}-shape")
    return value


def _sha256_file(path: Path, *, maximum_bytes: int) -> str:
    return _hash_regular(path, maximum_bytes=maximum_bytes)[0]


def _validate_checksum(artifact: Path, checksum: Path) -> str:
    checksum_raw = _read_regular(checksum, maximum_bytes=MAX_CHECKSUM_BYTES)
    try:
        checksum_text = checksum_raw.decode("ascii")
    except UnicodeError as exc:
        raise _fail("checksum-encoding") from exc
    match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)\n?", checksum_text)
    if match is None or match.group(2) != artifact.name:
        raise _fail("checksum-shape")
    digest, size = _hash_regular(artifact, maximum_bytes=artifact_validator.MAX_ARCHIVE_BYTES)
    if digest != match.group(1):
        raise _fail("checksum-mismatch")
    return digest


def input_fingerprints(repository_root: Path) -> dict[str, str]:
    if not repository_root.is_absolute():
        raise _fail("repository-root")
    result: dict[str, str] = {}
    for relative in INPUT_FILES:
        path = repository_root / relative
        result[relative] = _sha256_file(path, maximum_bytes=16 * 1024 * 1024)
    return result


def _release_json(artifact: Path, *, release_slug: str) -> tuple[dict[str, Any], bytes]:
    try:
        with tarfile.open(artifact, mode="r:gz") as archive:
            member = archive.getmember(f"{release_slug}/RELEASE.json")
            if not member.isreg() or member.size > artifact_validator.MAX_RELEASE_JSON_BYTES:
                raise _fail("release-manifest-member")
            stream = archive.extractfile(member)
            if stream is None:
                raise _fail("release-manifest-unavailable")
            with stream:
                raw = stream.read(artifact_validator.MAX_RELEASE_JSON_BYTES + 1)
            if len(raw) > artifact_validator.MAX_RELEASE_JSON_BYTES:
                raise _fail("release-manifest-size")
    except (OSError, KeyError, tarfile.TarError) as exc:
        raise _fail("release-manifest-read") from exc
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, ReuseError) as exc:
        raise _fail("release-manifest-invalid") from exc
    if not isinstance(payload, dict):
        raise _fail("release-manifest-shape")
    return payload, raw


def _scan_chunk_stream(stream: Any, needles: tuple[bytes, ...]) -> None:
    previous = b""
    while True:
        chunk = stream.read(1024 * 1024)
        if not chunk:
            return
        candidate = previous + chunk
        if any(needle in candidate for needle in needles):
            raise _fail("runtime-slug-reference")
        overlap = max((len(item) for item in needles), default=1) - 1
        previous = candidate[-overlap:] if overlap > 0 else b""


def _scan_json_strings(value: Any, *, slug: str, release_ref: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str) or slug in key or release_ref in key:
                raise _fail("runtime-slug-manifest-key")
            if key == "release_slug" and item == slug:
                continue
            if key == "release_ref" and item == release_ref:
                continue
            _scan_json_strings(item, slug=slug, release_ref=release_ref)
    elif isinstance(value, list):
        for item in value:
            _scan_json_strings(item, slug=slug, release_ref=release_ref)
    elif isinstance(value, str) and (slug in value or release_ref in value):
        raise _fail("runtime-slug-manifest-value")


def scan_archive_runtime_slug(
    artifact: Path,
    *,
    release_slug: str,
    release_ref: str,
) -> int:
    """Reject references outside the release root and identity fields."""

    needles = tuple(value.encode("ascii") for value in (release_slug, release_ref) if value)
    total = 0
    try:
        with tarfile.open(artifact, mode="r:gz") as archive:
            for member in archive:
                prefix = f"{release_slug}/"
                if member.name == release_slug:
                    relative_name = ""
                elif member.name.startswith(prefix):
                    relative_name = member.name[len(prefix) :]
                else:
                    raise _fail("archive-root")
                if release_slug in relative_name or release_ref in relative_name:
                    raise _fail("runtime-slug-path-reference")
                if any(value in member.linkname for value in (release_slug, release_ref)):
                    raise _fail("runtime-slug-link-reference")
                if any(
                    value in identity
                    for identity in (member.uname, member.gname)
                    for value in (release_slug, release_ref)
                ):
                    raise _fail("runtime-slug-owner-reference")
                for key, value in member.pax_headers.items():
                    if release_slug in key or release_ref in key:
                        raise _fail("runtime-slug-pax-reference")
                    if key == "path" and value.startswith(prefix):
                        if release_slug in value[len(prefix) :] or release_ref in value[len(prefix) :]:
                            raise _fail("runtime-slug-pax-reference")
                    elif key == "linkpath" and value == member.linkname:
                        if release_slug in value or release_ref in value:
                            raise _fail("runtime-slug-pax-reference")
                    elif release_slug in value or release_ref in value:
                        raise _fail("runtime-slug-pax-reference")
                if member.isfile():
                    if member.size < 0 or member.size > MAX_SCAN_MEMBER_BYTES:
                        raise _fail("archive-member-size")
                    total += member.size
                    if total > MAX_SCAN_BYTES:
                        raise _fail("archive-size-limit")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise _fail("archive-member-unavailable")
                    with stream:
                        if member.name == f"{release_slug}/RELEASE.json":
                            raw = stream.read(artifact_validator.MAX_RELEASE_JSON_BYTES + 1)
                            if len(raw) > artifact_validator.MAX_RELEASE_JSON_BYTES:
                                raise _fail("release-manifest-size")
                            payload = _decode_json(raw, label="release-manifest")
                            _scan_json_strings(payload, slug=release_slug, release_ref=release_ref)
                        else:
                            _scan_chunk_stream(stream, needles)
    except ReuseError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise _fail("archive-read") from exc
    return total


def create_manifest(
    *,
    repository_root: Path,
    artifact: Path,
    checksum: Path,
    release_slug: str,
    repository: str,
    source_sha: str,
    security_run_id: str,
    security_run_attempt: str,
    compression: str,
    python_contract: str,
) -> dict[str, Any]:
    if (
        REPOSITORY.fullmatch(repository) is None
        or SHA40.fullmatch(source_sha) is None
        or RUN_ID.fullmatch(security_run_id) is None
        or RUN_ID.fullmatch(security_run_attempt) is None
        or SOURCE_SLUG.fullmatch(release_slug) is None
        or compression != "true"
        or python_contract != "3.12 linux x86_64"
        or artifact.name != f"{release_slug}.tar.gz"
    ):
        raise _fail("manifest-inputs")
    archive_sha = _validate_checksum(artifact, checksum)
    validated = artifact_validator.validate_archive(
        artifact,
        release_slug=release_slug,
        expected_source_commit=source_sha,
    )
    release, release_raw = _release_json(artifact, release_slug=release_slug)
    release_ref = f"gha-runtime-{security_run_id}-{security_run_attempt}"
    if (
        release.get("source_git_commit") != source_sha
        or release.get("release_slug") != release_slug
        or release.get("release_ref") != release_ref
        or not isinstance(release.get("built_at_utc"), str)
        or release_slug != f"{release_ref}-{release.get('built_at_utc')}"
        or not isinstance(release.get("web_build_id"), str)
        or release.get("node_version") != "26.3.1"
        or release.get("npm_version") != "11.16.0"
    ):
        raise _fail("release-identity")
    total = scan_archive_runtime_slug(artifact, release_slug=release_slug, release_ref=release_ref)
    # validate_archive enforces the full release contract, including all
    # artifact members, symlinks, Python lock/freeze and wheelhouse contents.
    if validated != release:
        raise _fail("release-manifest-changed")
    manifest = {
        "schema_version": MANIFEST_SCHEMA,
        "kind": MANIFEST_KIND,
        "repository": repository,
        "source_sha": source_sha,
        "security_run_id": security_run_id,
        "security_run_attempt": security_run_attempt,
        "producer_job": "release-runtime-real",
        "compression": compression,
        "python_contract": python_contract,
        "source_release_slug": release_slug,
        "source_release_ref": release_ref,
        "source_built_at_utc": release["built_at_utc"],
        "source_web_build_id": release["web_build_id"],
        "source_node_version": release["node_version"],
        "source_npm_version": release["npm_version"],
        "source_archive_sha256": archive_sha,
        "source_release_json_sha256": hashlib.sha256(release_raw).hexdigest(),
        "input_sha256": input_fingerprints(repository_root),
    }
    if total < 1:
        raise _fail("archive-empty")
    return manifest


def _validate_manifest(
    raw: bytes,
    *,
    repository_root: Path,
    repository: str,
    source_sha: str,
    security_run_id: str,
    security_run_attempt: str,
    source_release_slug: str,
    source_release_ref: str,
    source_archive_sha256: str,
    source_release_json_sha256: str,
) -> dict[str, Any]:
    manifest = _decode_json(raw, label="reuse-manifest")
    if set(manifest) != MANIFEST_KEYS:
        raise _fail("manifest-fields")
    if (
        type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != MANIFEST_SCHEMA
        or manifest.get("kind") != MANIFEST_KIND
        or manifest.get("repository") != repository
        or manifest.get("source_sha") != source_sha
        or manifest.get("security_run_id") != security_run_id
        or manifest.get("security_run_attempt") != security_run_attempt
        or manifest.get("producer_job") != "release-runtime-real"
        or manifest.get("compression") != "true"
        or manifest.get("python_contract") != "3.12 linux x86_64"
        or manifest.get("source_release_slug") != source_release_slug
        or manifest.get("source_release_ref") != source_release_ref
        or manifest.get("source_archive_sha256") != source_archive_sha256
        or manifest.get("source_release_json_sha256") != source_release_json_sha256
        or manifest.get("source_node_version") != "26.3.1"
        or manifest.get("source_npm_version") != "11.16.0"
        or not isinstance(manifest.get("source_built_at_utc"), str)
        or TIMESTAMP.fullmatch(manifest["source_built_at_utc"]) is None
        or not isinstance(manifest.get("source_web_build_id"), str)
        or artifact_validator.WEB_BUILD_ID_PATTERN.fullmatch(manifest["source_web_build_id"]) is None
    ):
        raise _fail("manifest-binding")
    fingerprints = manifest.get("input_sha256")
    if not isinstance(fingerprints, dict) or set(fingerprints) != set(INPUT_FILES):
        raise _fail("manifest-input-fingerprints")
    if any(not isinstance(value, str) or SHA64.fullmatch(value) is None for value in fingerprints.values()):
        raise _fail("manifest-input-digests")
    if fingerprints != input_fingerprints(repository_root):
        raise _fail("manifest-input-mismatch")
    return manifest


def prepare_reuse_tree(
    *,
    repository_root: Path,
    artifact: Path,
    checksum: Path,
    manifest_path: Path,
    output_tree: Path,
    metadata_output: Path,
    source_release_slug: str,
    target_release_slug: str,
    repository: str,
    source_sha: str,
    security_run_id: str,
    security_run_attempt: str,
) -> dict[str, Any]:
    if (
        SHA40.fullmatch(source_sha) is None
        or REPOSITORY.fullmatch(repository) is None
        or SOURCE_SLUG.fullmatch(source_release_slug) is None
        or DEPLOY_SLUG.fullmatch(target_release_slug) is None
        or not target_release_slug.endswith(f"-{source_sha[:12]}")
        or RUN_ID.fullmatch(security_run_id) is None
        or RUN_ID.fullmatch(security_run_attempt) is None
        or artifact.name != f"{source_release_slug}.tar.gz"
        or not output_tree.is_absolute()
        or not metadata_output.is_absolute()
        or output_tree.parent != metadata_output.parent
    ):
        raise _fail("prepare-inputs")
    source_ref = source_release_ref(security_run_id, security_run_attempt)
    source_timestamp = source_release_slug.rsplit("-", 1)[-1]
    if source_release_slug != f"{source_ref}-{source_timestamp}" or TIMESTAMP.fullmatch(source_timestamp) is None:
        raise _fail("source-release-slug")
    archive_sha = _validate_checksum(artifact, checksum)
    release, release_raw = _release_json(artifact, release_slug=source_release_slug)
    source_ref = source_release_ref(security_run_id, security_run_attempt)
    if hashlib.sha256(release_raw).hexdigest() != _sha64_from_manifest(manifest_path, "source_release_json_sha256"):
        raise _fail("release-manifest-digest")
    manifest_raw = _read_regular(manifest_path, maximum_bytes=MANIFEST_MAX_BYTES)
    _validate_manifest(
        manifest_raw,
        repository_root=repository_root,
        repository=repository,
        source_sha=source_sha,
        security_run_id=security_run_id,
        security_run_attempt=security_run_attempt,
        source_release_slug=source_release_slug,
        source_release_ref=source_ref,
        source_archive_sha256=archive_sha,
        source_release_json_sha256=hashlib.sha256(release_raw).hexdigest(),
    )
    if (
        release.get("source_git_commit") != source_sha
        or release.get("release_slug") != source_release_slug
        or release.get("release_ref") != source_ref
        or release.get("built_at_utc") != _manifest_text(manifest_raw, "source_built_at_utc")
        or release.get("web_build_id") != _manifest_text(manifest_raw, "source_web_build_id")
    ):
        raise _fail("source-release-identity")
    try:
        tree_before = output_tree.lstat()
        if (
            not stat.S_ISDIR(tree_before.st_mode)
            or stat.S_ISLNK(tree_before.st_mode)
            or tree_before.st_nlink < 2
            or any(output_tree.iterdir())
        ):
            raise _fail("output-tree-metadata")
        output_parent = output_tree.parent.resolve(strict=True)
        if output_tree.parent != output_parent:
            raise _fail("output-parent-metadata")
    except OSError as exc:
        raise _fail("output-tree-unavailable") from exc

    free = shutil.disk_usage(output_tree.parent).free
    expanded_bytes = _archive_expanded_size(artifact)
    required = artifact.stat().st_size * 2 + expanded_bytes + 512 * 1024 * 1024
    if free < required:
        raise _fail("reuse-space-bound")

    temporary_root = Path(
        tempfile.mkdtemp(prefix=f".{target_release_slug}.reuse-", dir=output_tree.parent)
    )
    try:
        validated = artifact_validator.validate_archive(
            artifact,
            release_slug=source_release_slug,
            extract_to=temporary_root,
            expected_source_commit=source_sha,
        )
        if validated != release:
            raise _fail("source-release-changed")
        source_tree = temporary_root / source_release_slug
        target_tree = temporary_root / target_release_slug
        os.rename(source_tree, target_tree)
        release_path = target_tree / "RELEASE.json"
        changed = dict(release)
        changed["release_slug"] = target_release_slug
        changed["release_ref"] = target_release_slug
        release_bytes = (
            json.dumps(changed, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
        ).encode("ascii")
        descriptor = os.open(
            release_path,
            os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            view = memoryview(release_bytes)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise _fail("release-manifest-write")
                view = view[written:]
            os.fchmod(descriptor, 0o444)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if output_tree.exists() or output_tree.is_symlink():
            output_tree.rmdir()
        os.rename(target_tree, output_tree)
        result = {
            "schema": 1,
            "source_archive_sha256": archive_sha,
            "source_release_json_sha256": hashlib.sha256(release_raw).hexdigest(),
            "source_release_slug": source_release_slug,
            "target_release_slug": target_release_slug,
            "source_git_commit": source_sha,
            "built_at_utc": release["built_at_utc"],
            "web_build_id": release["web_build_id"],
            "node_version": release["node_version"],
            "npm_version": release["npm_version"],
            "python_venv_install_evidence": release.get("python_venv_install_evidence"),
        }
        _write_json_exclusive(metadata_output, result, mode=0o600)
        return result
    except BaseException:
        if output_tree.exists() and output_tree.is_dir() and not output_tree.is_symlink():
            shutil.rmtree(output_tree)
        raise
    finally:
        if temporary_root.exists() and temporary_root.is_dir() and not temporary_root.is_symlink():
            shutil.rmtree(temporary_root)


def source_release_ref(run_id: str, attempt: str) -> str:
    if RUN_ID.fullmatch(run_id) is None or RUN_ID.fullmatch(attempt) is None:
        raise _fail("security-run-identity")
    return f"gha-runtime-{run_id}-{attempt}"


def _sha64_from_manifest(path: Path, key: str) -> str:
    payload = _decode_json(_read_regular(path, maximum_bytes=MANIFEST_MAX_BYTES), label="reuse-manifest")
    value = payload.get(key)
    if not isinstance(value, str) or SHA64.fullmatch(value) is None:
        raise _fail("manifest-digest")
    return value


def _manifest_text(raw: bytes, key: str) -> str:
    payload = _decode_json(raw, label="reuse-manifest")
    value = payload.get(key)
    if not isinstance(value, str):
        raise _fail("manifest-value")
    return value


def _archive_expanded_size(artifact: Path) -> int:
    total = 0
    member_count = 0
    try:
        with tarfile.open(artifact, mode="r:gz") as archive:
            for member in archive:
                member_count += 1
                if member_count > artifact_validator.MAX_MEMBERS:
                    raise _fail("archive-member-count")
                if member.isfile():
                    total += member.size
                    if member.size > MAX_SCAN_MEMBER_BYTES or total > MAX_SCAN_BYTES:
                        raise _fail("archive-expanded-size")
    except (OSError, tarfile.TarError) as exc:
        raise _fail("archive-read") from exc
    return total


def _normalized_member_relative_path(
    member: tarfile.TarInfo,
    *,
    release_slug: str,
    release_ref: str,
) -> str:
    """Return a canonical member path relative to the exact release root."""

    try:
        validated_path = artifact_validator._safe_member_path(
            member.name,
            release_slug=release_slug,
        )
    except artifact_validator.ArtifactError as exc:
        raise _fail("archive-member-path") from exc
    member_name = str(validated_path)
    if member_name == release_slug:
        return ""
    prefix = f"{release_slug}/"
    if not member_name.startswith(prefix):
        raise _fail("archive-root")
    relative = member_name[len(prefix) :]
    if release_slug in relative or release_ref in relative:
        raise _fail("runtime-slug-path-reference")
    return relative


def _normalized_member_pax_headers(
    member: tarfile.TarInfo,
    *,
    release_slug: str,
    release_ref: str,
) -> tuple[tuple[str, str], ...]:
    """Normalize only the redundant PAX path encoding for a member name.

    The member name is already validated and included in the normalized
    inventory. GNU tar may encode that same path in a PAX ``path`` header for
    one release slug length but not another, so its presence is not payload
    metadata. All other PAX fields remain part of the equivalence proof.
    """

    normalized: list[tuple[str, str]] = []
    for key, value in member.pax_headers.items():
        if release_slug in key or release_ref in key:
            raise _fail("runtime-slug-pax-reference")
        if key == "path":
            canonical_paths = {member.name}
            if member.isdir():
                # GNU tar's canonical POSIX form retains one directory slash
                # in PAX.path; tarfile removes it from TarInfo.name.
                canonical_paths.add(f"{member.name}/")
            if value not in canonical_paths:
                raise _fail("pax-path-member-mismatch")
            continue
        if key == "linkpath" and value != member.linkname:
            raise _fail("pax-linkpath-member-mismatch")
        if release_slug in value or release_ref in value:
            raise _fail("runtime-slug-pax-reference")
        normalized.append((key, value))
    return tuple(sorted(normalized))


def _write_json_exclusive(path: Path, payload: dict[str, Any], *, mode: int) -> None:
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    if len(raw) > MANIFEST_MAX_BYTES:
        raise _fail("metadata-size")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, mode)
    try:
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise _fail("metadata-write")
            view = view[written:]
        os.fchmod(descriptor, mode)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _inventory(
    artifact: Path,
    *,
    release_slug: str,
    release_ref: str,
    expected_source_sha: str,
) -> tuple[dict[str, tuple[Any, ...]], dict[str, Any], tuple[tuple[str, str], ...]]:
    payload = artifact_validator.validate_archive(
        artifact,
        release_slug=release_slug,
        expected_source_commit=expected_source_sha,
    )
    records: dict[str, tuple[Any, ...]] = {}
    total = 0
    needles = (release_slug.encode("ascii"), release_ref.encode("ascii"))
    try:
        with tarfile.open(artifact, mode="r:gz") as archive:
            archive_pax: list[tuple[str, str]] = []
            for key, value in archive.pax_headers.items():
                if release_slug in key or release_ref in key or release_slug in value or release_ref in value:
                    raise _fail("runtime-slug-global-pax-reference")
                archive_pax.append((key, value))
            for member in archive:
                relative = _normalized_member_relative_path(
                    member,
                    release_slug=release_slug,
                    release_ref=release_ref,
                )
                if any(value in member.linkname for value in (release_slug, release_ref)):
                    raise _fail("runtime-slug-link-reference")
                if any(
                    value in identity
                    for identity in (member.uname, member.gname)
                    for value in (release_slug, release_ref)
                ):
                    raise _fail("runtime-slug-owner-reference")
                normalized_pax = _normalized_member_pax_headers(
                    member,
                    release_slug=release_slug,
                    release_ref=release_ref,
                )
                kind = "dir" if member.isdir() else "file" if member.isfile() else "symlink" if member.issym() else "other"
                if kind == "other":
                    raise _fail("archive-member-type")
                if kind == "file":
                    total += member.size
                    if member.size > MAX_SCAN_MEMBER_BYTES or total > MAX_SCAN_BYTES:
                        raise _fail("archive-expanded-size")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise _fail("archive-member-unavailable")
                    digest = hashlib.sha256()
                    size = 0
                    previous = b""
                    release_json_raw = bytearray() if relative == "RELEASE.json" else None
                    with stream:
                        while chunk := stream.read(1024 * 1024):
                            size += len(chunk)
                            if size > member.size:
                                raise _fail("archive-member-size")
                            digest.update(chunk)
                            if release_json_raw is not None:
                                if len(release_json_raw) + len(chunk) > artifact_validator.MAX_RELEASE_JSON_BYTES:
                                    raise _fail("release-manifest-size")
                                release_json_raw.extend(chunk)
                            else:
                                candidate = previous + chunk
                                if any(needle in candidate for needle in needles):
                                    raise _fail("runtime-slug-reference")
                                overlap = max(len(item) for item in needles) - 1
                                previous = candidate[-overlap:] if overlap > 0 else b""
                    if size != member.size:
                        raise _fail("archive-member-size")
                    if release_json_raw is not None:
                        release_document = _decode_json(
                            bytes(release_json_raw), label="release-manifest"
                        )
                        if release_document != payload:
                            raise _fail("release-manifest-validator-mismatch")
                        _scan_json_strings(
                            release_document,
                            slug=release_slug,
                            release_ref=release_ref,
                        )
                        canonical_release_raw = (
                            json.dumps(
                                release_document,
                                indent=2,
                                sort_keys=True,
                                ensure_ascii=True,
                            )
                            + "\n"
                        ).encode("ascii")
                        if bytes(release_json_raw) != canonical_release_raw:
                            raise _fail("release-manifest-noncanonical-bytes")
                    content_digest = digest.hexdigest()
                else:
                    content_digest = member.linkname if kind == "symlink" else ""
                records[relative] = (
                    kind,
                    member.type,
                    member.mode,
                    member.uid,
                    member.gid,
                    member.uname,
                    member.gname,
                    member.mtime,
                    member.devmajor,
                    member.devminor,
                    normalized_pax,
                    member.size,
                    content_digest,
                )
    except (OSError, tarfile.TarError) as exc:
        raise _fail("archive-read") from exc
    return records, payload, tuple(sorted(archive_pax))


def compare_archives(
    *,
    source_archive: Path,
    source_slug: str,
    target_archive: Path,
    target_slug: str,
    expected_source_sha: str,
) -> int:
    if (
        SOURCE_SLUG.fullmatch(source_slug) is None
        or DEPLOY_SLUG.fullmatch(target_slug) is None
        or SHA40.fullmatch(expected_source_sha) is None
        or not target_slug.endswith(f"-{expected_source_sha[:12]}")
    ):
        raise _fail("equivalence-inputs")
    source_ref = source_release_ref_from_slug(source_slug)
    source_files, source, source_archive_pax = _inventory(
        source_archive,
        release_slug=source_slug,
        release_ref=source_ref,
        expected_source_sha=expected_source_sha,
    )
    target_files, target, target_archive_pax = _inventory(
        target_archive,
        release_slug=target_slug,
        release_ref=target_slug,
        expected_source_sha=expected_source_sha,
    )
    if source_archive_pax != target_archive_pax:
        raise _fail("equivalence-global-pax")
    if set(source_files) != set(target_files):
        raise _fail("equivalence-member-set")
    compared = 0
    for path in sorted(source_files):
        left = source_files[path]
        right = target_files[path]
        if path == "RELEASE.json":
            if left[:11] != right[:11]:
                raise _fail("equivalence-release-metadata")
            normalized_left = dict(source)
            normalized_right = dict(target)
            normalized_left["release_slug"] = normalized_right["release_slug"] = "<release-slug>"
            normalized_left["release_ref"] = normalized_right["release_ref"] = "<release-ref>"
            if normalized_left != normalized_right:
                raise _fail("equivalence-release-fields")
        elif left != right:
            raise _fail("equivalence-content")
        compared += 1
    if source.get("release_slug") != source_slug or target.get("release_slug") != target_slug:
        raise _fail("equivalence-release-identity")
    return compared


def _write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    if set(manifest) != MANIFEST_KEYS:
        raise _fail("manifest-fields")
    _write_json_exclusive(path, manifest, mode=0o600)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    create = subparsers.add_parser("create-manifest")
    create.add_argument("--repository-root", type=Path, required=True)
    create.add_argument("--artifact", type=Path, required=True)
    create.add_argument("--checksum", type=Path, required=True)
    create.add_argument("--release-slug", required=True)
    create.add_argument("--repository", required=True)
    create.add_argument("--source-sha", required=True)
    create.add_argument("--security-run-id", required=True)
    create.add_argument("--security-run-attempt", required=True)
    create.add_argument("--compression", required=True)
    create.add_argument("--python-contract", required=True)
    create.add_argument("--output", type=Path, required=True)

    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("--repository-root", type=Path, required=True)
    prepare.add_argument("--artifact", type=Path, required=True)
    prepare.add_argument("--checksum", type=Path, required=True)
    prepare.add_argument("--manifest", type=Path, required=True)
    prepare.add_argument("--output-tree", type=Path, required=True)
    prepare.add_argument("--metadata-output", type=Path, required=True)
    prepare.add_argument("--source-release-slug", required=True)
    prepare.add_argument("--target-release-slug", required=True)
    prepare.add_argument("--repository", required=True)
    prepare.add_argument("--source-sha", required=True)
    prepare.add_argument("--security-run-id", required=True)
    prepare.add_argument("--security-run-attempt", required=True)

    compare = subparsers.add_parser("compare")
    compare.add_argument("--source-archive", type=Path, required=True)
    compare.add_argument("--source-slug", required=True)
    compare.add_argument("--target-archive", type=Path, required=True)
    compare.add_argument("--target-slug", required=True)
    compare.add_argument("--expected-source-sha", required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "create-manifest":
            manifest = create_manifest(
                repository_root=args.repository_root,
                artifact=args.artifact,
                checksum=args.checksum,
                release_slug=args.release_slug,
                repository=args.repository,
                source_sha=args.source_sha,
                security_run_id=args.security_run_id,
                security_run_attempt=args.security_run_attempt,
                compression=args.compression,
                python_contract=args.python_contract,
            )
            _write_manifest(args.output, manifest)
            print(f"RELEASE_REUSE_INPUT schema=1 status=passed source_archive_sha256={manifest['source_archive_sha256']}")
            return 0
        if args.command == "prepare":
            result = prepare_reuse_tree(
                repository_root=args.repository_root,
                artifact=args.artifact,
                checksum=args.checksum,
                manifest_path=args.manifest,
                output_tree=args.output_tree,
                metadata_output=args.metadata_output,
                source_release_slug=args.source_release_slug,
                target_release_slug=args.target_release_slug,
                repository=args.repository,
                source_sha=args.source_sha,
                security_run_id=args.security_run_id,
                security_run_attempt=args.security_run_attempt,
            )
            print(f"RELEASE_REUSE_TREE schema=1 status=passed source_archive_sha256={result['source_archive_sha256']}")
            return 0
        count = compare_archives(
            source_archive=args.source_archive,
            source_slug=args.source_slug,
            target_archive=args.target_archive,
            target_slug=args.target_slug,
            expected_source_sha=args.expected_source_sha,
        )
        print(f"RELEASE_REUSE_EQUIVALENCE schema=1 status=passed normalized_members={count}")
        return 0
    except (
        ReuseError,
        artifact_validator.ArtifactError,
        OSError,
        tarfile.TarError,
        ValueError,
    ) as exc:
        print(
            f"RELEASE_REUSE schema=1 status=failed reason={diagnostic_reason(exc)}",
            file=sys.stderr,
        )
        return 1


def source_release_ref_from_slug(slug: str) -> str:
    match = re.fullmatch(r"(gha-runtime-[1-9][0-9]{0,31}-[1-9][0-9]{0,31})-[0-9]{8}T[0-9]{6}Z", slug)
    if match is None:
        raise _fail("source-release-slug")
    return match.group(1)


if __name__ == "__main__":
    raise SystemExit(main())
