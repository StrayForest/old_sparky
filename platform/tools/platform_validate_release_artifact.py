#!/usr/bin/env python3
"""Verify and safely extract an immutable platform release artifact."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tarfile
from typing import BinaryIO


SHA_PATTERN = re.compile(r"^[0-9a-f]{64}$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40,64}$")
RELEASE_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$")
CANONICAL_DISPATCH_SLUG_PATTERN = re.compile(
    r"^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[0-9a-f]{12}$"
)
TIMESTAMP_PATTERN = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
WEB_BUILD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
PINNED_NODE_VERSION = "26.3.1"
PINNED_NPM_VERSION = "11.16.0"
LIVE_QA_RUNTIME_ROOT = "liveqa-runtime"
LIVE_QA_RUNTIME_MANIFEST = "liveqa-runtime/runtime-manifest.json"
LIVE_QA_SANDBOX_RELATIVE = (
    "liveqa-runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox"
)
LIVE_QA_SANDBOX_SIZE = 15232
LIVE_QA_SANDBOX_SHA256 = (
    "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
)
LIVE_QA_BROWSER_ROOTS = frozenset(
    {
        "chromium-1228",
        "chromium_headless_shell-1228",
        "webkit-2311",
        "ffmpeg-1011",
    }
)
MAX_RELEASE_JSON_BYTES = 64 * 1024
# Keep this standalone validator bound local: it runs with ``python -I`` while
# validating an artifact and must not import the live-QA runtime bootstrap just
# to share one size constant.
MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES = 256 * 1024
MAX_LIVE_QA_LAUNCH_SPEC_BYTES = 512 * 1024
MAX_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_EXPANDED_BYTES = 4 * 1024 * 1024 * 1024
MAX_MEMBERS = 200_000
MAX_PATH_BYTES = 4096
MAX_COMPONENT_BYTES = 255
REQUIRED_RUNTIME_DIAGNOSTIC_HELPERS = (
    "tools/platform_nginx_error_summary.py",
    "tools/platform_web_runtime_diagnostics_summary.py",
    "tools/platform_storage_evidence_summary.py",
    "tools/platform_media_migration_diagnostics_summary.py",
)
REQUIRED_CANDIDATE_MIGRATION_HELPERS = (
    "tools/platform_tournament_list_read_model_recovery.py",
    "tools/platform_release_migration_guard.py",
)
REQUIRED_DEPLOY_INSTALL_FILES = (
    "deploy/journald/60-deadlock-platform-retention.conf",
    "deploy/rsyslog/05-deadlock-platform.conf",
    "deploy/logrotate/nginx",
    "deploy/logrotate/rsyslog",
    "deploy/logrotate/btmp",
    "deploy/logrotate/ufw",
)

RELEASE_KEYS = {
    "artifact_format_version",
    "release_slug",
    "built_at_utc",
    "release_ref",
    "source_git_commit",
    "python_requirements_file",
    "python_lock_file",
    "python_freeze_file",
    "python_wheelhouse_dir",
    "python_wheelhouse_manifest_file",
    "web_package_lock_file",
    "web_build_id",
    "node_version",
    "npm_version",
}
RELEASE_OPTIONAL_KEYS = {"python_venv_install_evidence"}
LEGACY_RUNTIME_LAYOUT = {
    "app_dir": "/opt/oldsparky/platform",
    "current_symlink": "/opt/oldsparky/platform/current",
    "previous_symlink": "/opt/oldsparky/platform/previous",
    "shared_dir": "/opt/oldsparky/platform/shared",
    "shared_env_file": "/opt/oldsparky/platform/shared/.env.platform",
    "shared_venv_dir": "/opt/oldsparky/platform/shared/venv",
}


class ArtifactError(RuntimeError):
    """A safe release artifact validation refusal."""


def _open_regular_root_file(path: Path, *, label: str) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
        metadata = os.fstat(descriptor)
        current = path.lstat()
    except OSError as exc:
        try:
            os.close(descriptor)
        except UnboundLocalError:
            pass
        raise ArtifactError(f"{label} is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) & 0o022
        or (metadata.st_dev, metadata.st_ino) != (current.st_dev, current.st_ino)
    ):
        os.close(descriptor)
        raise ArtifactError(f"{label} metadata is unsafe")
    return descriptor, metadata


def _safe_root_directory(path: Path, *, label: str, writable: bool) -> Path:
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ArtifactError(f"{label} is unavailable") from exc
    mode = stat.S_IMODE(metadata.st_mode)
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or mode & 0o022
        or (writable and mode & 0o700 != 0o700)
    ):
        raise ArtifactError(f"{label} metadata is unsafe")
    return resolved


def _checksum_contract(artifact: Path, checksum: Path) -> str:
    expected_checksum = artifact.with_name(f"{artifact.name}.sha256")
    try:
        if checksum.resolve(strict=True) != expected_checksum.resolve(strict=True):
            raise ArtifactError("release checksum is not adjacent to the artifact")
        if artifact.parent.resolve(strict=True) != checksum.parent.resolve(strict=True):
            raise ArtifactError("release checksum is not adjacent to the artifact")
    except OSError as exc:
        raise ArtifactError("release artifact parent is unavailable") from exc
    _safe_root_directory(
        artifact.parent, label="release artifact parent", writable=False
    )

    artifact_fd, artifact_metadata = _open_regular_root_file(
        artifact, label="release artifact"
    )
    checksum_fd, checksum_metadata = _open_regular_root_file(
        checksum, label="release checksum"
    )
    try:
        if artifact_metadata.st_size > MAX_ARCHIVE_BYTES:
            raise ArtifactError("release artifact exceeds its size bound")
        if checksum_metadata.st_size > 256:
            raise ArtifactError("release checksum file is too large")
        with os.fdopen(checksum_fd, "rb", closefd=False) as checksum_file:
            raw = checksum_file.read(257)
        try:
            checksum_text = raw.decode("ascii")
        except UnicodeError as exc:
            raise ArtifactError("release checksum file is invalid") from exc
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)\n?", checksum_text)
        if match is None or match.group(2) != artifact.name:
            raise ArtifactError(
                "release checksum must contain one adjacent sha256sum record"
            )
        expected = match.group(1)
        digest = hashlib.sha256()
        while chunk := os.read(artifact_fd, 1024 * 1024):
            digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ArtifactError("release artifact checksum mismatch")
        return expected
    finally:
        os.close(artifact_fd)
        os.close(checksum_fd)


def _safe_member_path(name: str, *, release_slug: str) -> PurePosixPath:
    try:
        raw = name.encode("utf-8")
    except UnicodeError as exc:
        raise ArtifactError("release archive contains an invalid path") from exc
    components = name.split("/")
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or len(raw) > MAX_PATH_BYTES
        or any(
            part in {"", ".", ".."}
            or len(part.encode("utf-8")) > MAX_COMPONENT_BYTES
            or any(ord(character) < 32 or ord(character) == 127 for character in part)
            for part in components
        )
        or components[0] != release_slug
    ):
        raise ArtifactError("release archive contains a non-canonical path")
    path = PurePosixPath(*components)
    if str(path) != name:
        raise ArtifactError("release archive contains a non-canonical path")
    return path


def _contained_link_target(
    member: tarfile.TarInfo, *, release_slug: str
) -> PurePosixPath:
    linkname = member.linkname
    try:
        raw = linkname.encode("utf-8")
    except UnicodeError as exc:
        raise ArtifactError("release archive contains an invalid symlink") from exc
    components = linkname.split("/")
    if (
        not linkname
        or linkname.startswith("/")
        or "\\" in linkname
        or len(raw) > MAX_PATH_BYTES
        or any(
            part in {"", "."}
            or len(part.encode("utf-8")) > MAX_COMPONENT_BYTES
            or any(ord(character) < 32 or ord(character) == 127 for character in part)
            for part in components
        )
    ):
        raise ArtifactError("release archive contains a non-canonical symlink")

    resolved = list(PurePosixPath(member.name).parent.parts)
    for component in components:
        if component == "..":
            if len(resolved) <= 1:
                raise ArtifactError("release archive symlink escapes its top level")
            resolved.pop()
        else:
            resolved.append(component)
    if not resolved or resolved[0] != release_slug:
        raise ArtifactError("release archive symlink escapes its top level")
    return PurePosixPath(*resolved)


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ArtifactError("RELEASE.json contains duplicate keys")
        result[key] = value
    return result


def _parse_release_json(
    raw: bytes,
    *,
    release_slug: str,
    allow_legacy_runtime_layout: bool = False,
) -> dict[str, object]:
    try:
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except ArtifactError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("RELEASE.json is invalid") from exc
    if not isinstance(parsed, dict):
        raise ArtifactError("RELEASE.json schema is invalid")
    keys = set(parsed)
    accepted = {frozenset(RELEASE_KEYS), frozenset(RELEASE_KEYS | RELEASE_OPTIONAL_KEYS)}
    if allow_legacy_runtime_layout:
        accepted.add(frozenset(RELEASE_KEYS | {"runtime_layout"}))
        accepted.add(frozenset(RELEASE_KEYS | RELEASE_OPTIONAL_KEYS | {"runtime_layout"}))
    if frozenset(keys) not in accepted:
        raise ArtifactError("RELEASE.json schema is invalid")
    if "runtime_layout" in parsed and (
        not allow_legacy_runtime_layout or parsed.get("runtime_layout") != LEGACY_RUNTIME_LAYOUT
    ):
        raise ArtifactError("RELEASE.json schema is invalid")
    if (
        type(parsed["artifact_format_version"]) is not int
        or parsed["artifact_format_version"] != 1
    ):
        raise ArtifactError("RELEASE.json artifact format is unsupported")

    release_ref = parsed["release_ref"]
    built_at = parsed["built_at_utc"]
    if (
        not isinstance(release_ref, str)
        or RELEASE_REF_PATTERN.fullmatch(release_ref) is None
    ):
        raise ArtifactError("RELEASE.json release_ref is invalid")
    if not isinstance(built_at, str) or TIMESTAMP_PATTERN.fullmatch(built_at) is None:
        raise ArtifactError("RELEASE.json built_at_utc is invalid")
    try:
        datetime.strptime(built_at, "%Y%m%dT%H%M%SZ")  # noqa: DTZ007
    except ValueError as exc:
        raise ArtifactError("RELEASE.json built_at_utc is invalid") from exc
    commit = parsed["source_git_commit"]
    if not isinstance(commit, str) or COMMIT_PATTERN.fullmatch(commit) is None:
        raise ArtifactError("RELEASE.json source_git_commit is invalid")
    if parsed["release_slug"] != release_slug:
        raise ArtifactError("RELEASE.json release identity does not match the archive")
    if release_slug == release_ref:
        if (
            CANONICAL_DISPATCH_SLUG_PATTERN.fullmatch(release_slug) is None
            or not release_slug.endswith(f"-{commit[:12]}")
        ):
            raise ArtifactError("RELEASE.json dispatch slug is not source-bound")
    elif release_slug != f"{release_ref}-{built_at}":
        raise ArtifactError("RELEASE.json release identity does not match the archive")
    expected_paths = {
        "python_requirements_file": "requirements-platform.txt",
        "python_lock_file": "requirements-platform.lock.txt",
        "python_freeze_file": "requirements-platform.freeze.txt",
        "python_wheelhouse_dir": "wheelhouse",
        "python_wheelhouse_manifest_file": "wheelhouse/WHEELHOUSE.sha256",
        "web_package_lock_file": "apps/platform_web/package-lock.json",
    }
    if any(parsed[key] != value for key, value in expected_paths.items()):
        raise ArtifactError("RELEASE.json artifact paths are invalid")
    build_id = parsed["web_build_id"]
    if (
        not isinstance(build_id, str)
        or WEB_BUILD_ID_PATTERN.fullmatch(build_id) is None
    ):
        raise ArtifactError("RELEASE.json web_build_id is invalid")
    if parsed["node_version"] != PINNED_NODE_VERSION:
        raise ArtifactError("RELEASE.json Node runtime version is invalid")
    if parsed["npm_version"] != PINNED_NPM_VERSION:
        raise ArtifactError("RELEASE.json npm runtime version is invalid")
    if "python_venv_install_evidence" in parsed:
        evidence = parsed["python_venv_install_evidence"]
        evidence_keys = {
            "schema", "builder_allocated_bytes", "wheelhouse_expanded_bytes",
            "host_overhead_bytes", "inputs_sha256",
        }
        if (
            not isinstance(evidence, dict)
            or set(evidence) != evidence_keys
            or type(evidence.get("schema")) is not int
            or evidence["schema"] != 1
            or type(evidence.get("builder_allocated_bytes")) is not int
            or not 1 <= evidence["builder_allocated_bytes"] <= 1024 * 1024 * 1024
            or type(evidence.get("wheelhouse_expanded_bytes")) is not int
            or not 1 <= evidence["wheelhouse_expanded_bytes"] <= MAX_EXPANDED_BYTES
            or type(evidence.get("host_overhead_bytes")) is not int
            or evidence["host_overhead_bytes"] != 128 * 1024 * 1024
            or not isinstance(evidence.get("inputs_sha256"), str)
            or SHA_PATTERN.fullmatch(evidence["inputs_sha256"]) is None
        ):
            raise ArtifactError("RELEASE.json fresh-venv evidence is invalid")
    return parsed


def _validate_venv_install_evidence(
    archive: tarfile.TarFile,
    by_name: dict[str, tarfile.TarInfo],
    *,
    release_slug: str,
    payload: dict[str, object],
) -> None:
    evidence = payload.get("python_venv_install_evidence")
    if evidence is None:
        return
    digest = hashlib.sha256(b"oldsparky-python-venv-inputs-v1\0")
    input_names = (
        "requirements-platform.txt",
        "requirements-platform.lock.txt",
        "requirements-platform.freeze.txt",
        "wheelhouse/WHEELHOUSE.sha256",
    )
    for relative in input_names:
        member = by_name.get(f"{release_slug}/{relative}")
        if member is None or not member.isfile() or member.size > 64 * 1024 * 1024:
            raise ArtifactError("fresh-venv evidence input is unavailable")
        source = archive.extractfile(member)
        if source is None:
            raise ArtifactError("fresh-venv evidence input is unavailable")
        raw = source.read(member.size + 1)
        source.close()
        if len(raw) != member.size:
            raise ArtifactError("fresh-venv evidence input is invalid")
        name = relative.encode("ascii")
        digest.update(len(name).to_bytes(2, "big"))
        digest.update(name)
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    if evidence["inputs_sha256"] != digest.hexdigest():
        raise ArtifactError("fresh-venv evidence is not bound to dependency inputs")

def _validate_member_mode(
    member: tarfile.TarInfo,
    *,
    sandbox_name: str,
) -> None:
    mode = member.mode
    if mode < 0 or mode > 0o7777:
        raise ArtifactError("release archive contains unsafe permissions")
    if mode & 0o7000 and member.name != sandbox_name:
        raise ArtifactError("release archive contains unsafe permissions")
    if member.name == sandbox_name and mode != 0o4755:
        raise ArtifactError("live-QA Chromium sandbox mode is invalid")
    if member.name == f"{sandbox_name.split('/', 1)[0]}/{LIVE_QA_RUNTIME_ROOT}" and mode != 0o555:
        raise ArtifactError("liveqa-runtime root mode is invalid")
    if not member.issym() and mode & 0o022:
        raise ArtifactError("release archive contains unsafe permissions")
    if member.isdir() and mode & 0o500 != 0o500:
        raise ArtifactError("release archive contains an inaccessible directory")
    if member.isfile() and mode & 0o400 == 0:
        raise ArtifactError("release archive contains an unreadable file")
    if member.issym() and mode != 0o777:
        raise ArtifactError("release archive contains an unsafe symlink mode")


def _validate_structure(
    members: list[tarfile.TarInfo],
    *,
    release_slug: str,
) -> tuple[dict[str, tarfile.TarInfo], dict[str, PurePosixPath]]:
    by_name: dict[str, tarfile.TarInfo] = {}
    symlink_targets: dict[str, PurePosixPath] = {}
    expanded_bytes = 0
    for member in members:
        path = _safe_member_path(member.name, release_slug=release_slug)
        if member.name in by_name:
            raise ArtifactError("release archive contains duplicate paths")
        if not (member.isdir() or member.isfile() or member.issym()):
            raise ArtifactError("release archive contains a forbidden member type")
        if member.uid != 0 or member.gid != 0:
            raise ArtifactError("release archive contains unsafe ownership")
        if getattr(member, "sparse", None):
            raise ArtifactError("release archive contains a sparse member")
        _validate_member_mode(
            member,
            sandbox_name=f"{release_slug}/{LIVE_QA_SANDBOX_RELATIVE}",
        )
        if member.isfile():
            if member.size < 0 or member.size > MAX_MEMBER_BYTES:
                raise ArtifactError("release archive member exceeds its size bound")
            expanded_bytes += member.size
            if expanded_bytes > MAX_EXPANDED_BYTES:
                raise ArtifactError("release archive exceeds its expanded size bound")
        elif member.size != 0:
            raise ArtifactError("release archive contains invalid non-file data")
        if member.issym():
            symlink_targets[member.name] = _contained_link_target(
                member, release_slug=release_slug
            )
        by_name[member.name] = member

        if len(path.parts) > 1:
            parent = str(path.parent)
            parent_member = by_name.get(parent)
            if parent_member is not None and not parent_member.isdir():
                raise ArtifactError("release archive path traverses a non-directory")

    root = by_name.get(release_slug)
    if root is None or not root.isdir():
        raise ArtifactError("release archive is missing its top-level directory")
    for name, member in by_name.items():
        path = PurePosixPath(name)
        if name != release_slug:
            parent = by_name.get(str(path.parent))
            if parent is None or not parent.isdir():
                raise ArtifactError("release archive omits a parent directory")
        for depth in range(1, len(path.parts)):
            ancestor = by_name.get(str(PurePosixPath(*path.parts[:depth])))
            if ancestor is not None and ancestor.issym():
                raise ArtifactError("release archive path traverses a symlink")
        if member.issym() and str(symlink_targets[name]) == name:
            raise ArtifactError("release archive contains a self-referential symlink")
    for name, target in symlink_targets.items():
        visited = {name}
        current = str(target)
        while True:
            target_member = by_name.get(current)
            if target_member is None:
                raise ArtifactError("release archive contains a dangling symlink")
            if not target_member.issym():
                break
            if current in visited:
                raise ArtifactError("release archive contains a symlink cycle")
            visited.add(current)
            current = str(symlink_targets[current])
    return by_name, symlink_targets


def _runtime_path_order_key(relative: str) -> tuple[str, ...]:
    """Order manifest paths by POSIX components, independent of host OS.

    Keep this tiny contract local because the validator runs standalone with
    ``python -I``.
    """

    return PurePosixPath(relative).parts


def _engine_link_target(relative: str, target: str) -> str:
    """Validate and resolve one declared browser alias without filesystem access."""

    try:
        relative_bytes = relative.encode("utf-8")
        target_bytes = target.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ArtifactError("source-only liveqa-runtime engine link is invalid") from exc
    parts = relative.split("/")
    raw_target = target.split("/")
    if (
        len(relative_bytes) > MAX_PATH_BYTES
        or len(target_bytes) > MAX_PATH_BYTES
        or len(parts) < 3
        or parts[0] != "browsers"
        or parts[1] not in LIVE_QA_BROWSER_ROOTS
        or any(part in {"", ".", ".."} for part in parts)
        or not target
        or target.startswith("/")
        or "\\" in target
        or any(ord(character) < 32 or ord(character) == 127 for character in target)
        or any(part in {"", "."} for part in raw_target)
    ):
        raise ArtifactError("source-only liveqa-runtime engine link is invalid")
    resolved = list(parts[:-1])
    for component in raw_target:
        if component == "..":
            if len(resolved) <= 2:
                raise ArtifactError("source-only liveqa-runtime engine link escapes browser root")
            resolved.pop()
        else:
            resolved.append(component)
    if resolved[:2] != parts[:2] or len(resolved) < 3:
        raise ArtifactError("source-only liveqa-runtime engine link escapes browser root")
    return "/".join(resolved)


def _valid_engine_file_path(path: object) -> bool:
    if not isinstance(path, str):
        return False
    try:
        if len(path.encode("utf-8")) > MAX_PATH_BYTES:
            return False
    except UnicodeEncodeError:
        return False
    parts = path.split("/")
    if (
        path.startswith("/")
        or "\\" in path
        or any(part in {"", ".", ".."} for part in parts)
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
        or "node_modules" in parts[3:]
    ):
        return False
    return (
        path == "node/bin/node"
        or any(
            len(parts) >= 3 and parts[0] == "browsers" and parts[1] == browser_root
            for browser_root in LIVE_QA_BROWSER_ROOTS
        )
        or any(
            path == package_root or path.startswith(package_root + "/")
            for package_root in (
                "web/node_modules/@playwright/test",
                "web/node_modules/playwright",
                "web/node_modules/playwright-core",
            )
        )
    )


def _validate_engine_links(
    engine_files: dict[str, object], engine_links: dict[str, object]
) -> None:
    targets: dict[str, str] = {}
    for relative, target in engine_links.items():
        if (
            not isinstance(relative, str)
            or not isinstance(target, str)
            or relative in engine_files
        ):
            raise ArtifactError("source-only liveqa-runtime engine links are invalid")
        targets[relative] = _engine_link_target(relative, target)
    paths = set(engine_files) | set(engine_links)
    if any(
        "/".join(parts[:index]) in paths
        for path in paths
        for parts in (path.split("/"),)
        for index in range(1, len(parts))
    ):
        raise ArtifactError("source-only liveqa-runtime engine paths conflict")
    for alias in targets:
        seen = {alias}
        terminal = targets[alias]
        while terminal in targets:
            if terminal in seen:
                raise ArtifactError("source-only liveqa-runtime engine link cycle")
            seen.add(terminal)
            terminal = targets[terminal]
        if terminal not in engine_files:
            raise ArtifactError("source-only liveqa-runtime engine link is dangling")


def _engine_reference_digest(
    engine_files: dict[str, str],
    engine_links: dict[str, str],
    *,
    node_version: str,
    package_lock_sha256: str,
) -> str:
    digest = hashlib.sha256(
        b"oldsparky-liveqa-engine-v2\0"
        + node_version.encode("ascii")
        + b"\0"
        + package_lock_sha256.encode("ascii")
        + b"\0"
    )
    for relative in sorted(
        engine_files.keys() | engine_links.keys(),
        key=_runtime_path_order_key,
    ):
        digest.update(relative.encode("utf-8") + b"\0")
        if relative in engine_links:
            digest.update(b"l\0" + engine_links[relative].encode("utf-8") + b"\0")
        else:
            digest.update(b"f\0" + bytes.fromhex(engine_files[relative]))
    return digest.hexdigest()


def _runtime_digest(
    archive: tarfile.TarFile,
    by_name: dict[str, tarfile.TarInfo],
    *,
    release_slug: str,
) -> tuple[str, dict[str, str]]:
    """Digest runtime members without extracting untrusted archive data."""

    prefix = f"{release_slug}/{LIVE_QA_RUNTIME_ROOT}/"
    digest = hashlib.sha256()
    files: dict[str, str] = {}
    runtime_names = (name for name in by_name if name.startswith(prefix))
    for name in sorted(
        runtime_names,
        key=lambda candidate: _runtime_path_order_key(candidate[len(prefix) :]),
    ):
        relative = name[len(prefix) :]
        if relative == "runtime-manifest.json":
            continue
        member = by_name[name]
        digest.update(relative.encode("utf-8") + b"\0")
        if member.isdir():
            digest.update(b"d\0")
            continue
        if not member.isfile():
            raise ArtifactError("live-QA runtime must not contain symlinks")
        source = archive.extractfile(member)
        if source is None:
            raise ArtifactError("live-QA runtime member is unavailable")
        content = source.read(member.size + 1)
        source.close()
        if len(content) != member.size:
            raise ArtifactError("live-QA runtime member is truncated")
        file_digest = hashlib.sha256(content).hexdigest()
        files[relative] = file_digest
        digest.update(b"f\0" + bytes.fromhex(file_digest))
        if relative == LIVE_QA_SANDBOX_RELATIVE.removeprefix(f"{LIVE_QA_RUNTIME_ROOT}/"):
            if member.size != LIVE_QA_SANDBOX_SIZE or file_digest != LIVE_QA_SANDBOX_SHA256:
                raise ArtifactError("live-QA Chromium sandbox checksum is invalid")
    return digest.hexdigest(), files


def _validate_liveqa_runtime(
    archive: tarfile.TarFile,
    by_name: dict[str, tarfile.TarInfo],
    *,
    release_slug: str,
) -> None:
    prefix = f"{release_slug}/{LIVE_QA_RUNTIME_ROOT}"
    root = by_name.get(prefix)
    if root is None or not root.isdir():
        raise ArtifactError("release archive is missing liveqa-runtime")
    required = (
        "runtime-manifest.json",
        "web/package-lock.json",
        "web/playwright.live.config.ts",
        "web/tests/smoke/live-launch.spec.ts",
        "web/tests/smoke/live-user-journey.spec.ts",
        "web/tests/support/live-qa-origin.ts",
        "web/tests/support/live-qa-sandbox.ts",
        "web/tests/support/live-count-reporter.cjs",
    )
    for relative in required:
        member = by_name.get(f"{prefix}/{relative}")
        if member is None or not member.isfile():
            raise ArtifactError(f"liveqa-runtime is missing required file: {relative}")
    launch_spec_name = f"{prefix}/web/tests/smoke/live-launch.spec.ts"
    launch_spec_member = by_name[launch_spec_name]
    if launch_spec_member.size > MAX_LIVE_QA_LAUNCH_SPEC_BYTES:
        raise ArtifactError("liveqa-runtime launch spec is too large")
    launch_spec_file = archive.extractfile(launch_spec_member)
    if launch_spec_file is None:
        raise ArtifactError("liveqa-runtime launch spec is unavailable")
    with launch_spec_file:
        launch_spec = launch_spec_file.read(MAX_LIVE_QA_LAUNCH_SPEC_BYTES + 1)
    if len(launch_spec) != launch_spec_member.size:
        raise ArtifactError("liveqa-runtime launch spec is truncated")
    requires_patch_acceptance = b"../support/patch-acceptance" in launch_spec
    requires_live_image_inventory = b"../support/live-image-inventory" in launch_spec
    requires_objective_screenshot_diagnostic = (
        b"../support/objective-screenshot-diagnostic" in launch_spec
    )
    user_journey_name = f"{prefix}/web/tests/smoke/live-user-journey.spec.ts"
    user_journey_member = by_name[user_journey_name]
    if user_journey_member.size > MAX_LIVE_QA_LAUNCH_SPEC_BYTES:
        raise ArtifactError("liveqa-runtime user journey spec is too large")
    user_journey_file = archive.extractfile(user_journey_member)
    if user_journey_file is None:
        raise ArtifactError("liveqa-runtime user journey spec is unavailable")
    with user_journey_file:
        user_journey = user_journey_file.read(MAX_LIVE_QA_LAUNCH_SPEC_BYTES + 1)
    if len(user_journey) != user_journey_member.size:
        raise ArtifactError("liveqa-runtime user journey spec is truncated")
    requires_live_user_browser_gate = (
        b"../support/live-user-browser-gate" in user_journey
    )
    if requires_patch_acceptance:
        helper_member = by_name.get(
            f"{prefix}/web/tests/support/patch-acceptance.ts"
        )
        if helper_member is None or not helper_member.isfile():
            raise ArtifactError(
                "liveqa-runtime is missing required file: "
                "web/tests/support/patch-acceptance.ts"
            )
    if requires_live_image_inventory:
        helper_member = by_name.get(
            f"{prefix}/web/tests/support/live-image-inventory.ts"
        )
        if helper_member is None or not helper_member.isfile():
            raise ArtifactError(
                "liveqa-runtime is missing required file: "
                "web/tests/support/live-image-inventory.ts"
            )
    if requires_objective_screenshot_diagnostic:
        helper_member = by_name.get(
            f"{prefix}/web/tests/support/objective-screenshot-diagnostic.ts"
        )
        if helper_member is None or not helper_member.isfile():
            raise ArtifactError(
                "liveqa-runtime is missing required file: "
                "web/tests/support/objective-screenshot-diagnostic.ts"
            )
    if requires_live_user_browser_gate:
        helper_member = by_name.get(
            f"{prefix}/web/tests/support/live-user-browser-gate.ts"
        )
        if helper_member is None or not helper_member.isfile():
            raise ArtifactError(
                "liveqa-runtime is missing required file: "
                "web/tests/support/live-user-browser-gate.ts"
            )
    runtime_prefix = f"{prefix}/"
    allowed_top = {"node", "web", "browsers", "runtime-manifest.json"}
    allowed_web_files = {
        "web/package-lock.json",
        "web/playwright.live.config.ts",
        "web/tests/smoke/live-launch.spec.ts",
        "web/tests/smoke/live-user-journey.spec.ts",
        "web/tests/support/live-qa-origin.ts",
        "web/tests/support/live-qa-sandbox.ts",
        "web/tests/support/live-count-reporter.cjs",
        "web/tests/support/patch-acceptance.ts",
        "web/tests/support/live-engine-preflight.cjs",
    }
    if requires_live_user_browser_gate:
        allowed_web_files.add("web/tests/support/live-user-browser-gate.ts")
    if requires_live_image_inventory:
        allowed_web_files.add("web/tests/support/live-image-inventory.ts")
    if requires_objective_screenshot_diagnostic:
        allowed_web_files.add("web/tests/support/objective-screenshot-diagnostic.ts")
    allowed_package_roots = {
        "web/node_modules/@playwright/test",
        "web/node_modules/playwright",
        "web/node_modules/playwright-core",
    }
    for name in by_name:
        if not name.startswith(runtime_prefix):
            continue
        relative = name[len(runtime_prefix) :]
        if not relative:
            continue
        if relative.split("/", 1)[0] not in allowed_top:
            raise ArtifactError("liveqa-runtime contains an unreviewed top-level member")
        if relative.startswith("node/") and relative not in {
            "node/bin",
            "node/bin/node",
        }:
            raise ArtifactError("liveqa-runtime contains an unreviewed Node member")
        if relative == "node" or relative == "browsers" or relative.startswith("browsers/"):
            browser_parts = relative.split("/")
            if relative not in {"node", "browsers"} and browser_parts[0] == "browsers":
                if len(browser_parts) < 2 or browser_parts[1] not in LIVE_QA_BROWSER_ROOTS:
                    raise ArtifactError("liveqa-runtime contains an unreviewed browser")
        if relative.startswith("web/"):
            package_relative = relative.removeprefix("web/node_modules/")
            if relative in allowed_web_files or relative in {
                "web/tests",
                "web/tests/smoke",
                "web/tests/support",
            }:
                pass
            elif relative in {"web/node_modules", "web/node_modules/@playwright"}:
                pass
            elif any(
                package_relative == package_root.removeprefix("web/node_modules/")
                or package_relative.startswith(
                    package_root.removeprefix("web/node_modules/") + "/"
                )
                for package_root in allowed_package_roots
            ):
                if "/node_modules/" in package_relative:
                    raise ArtifactError("liveqa-runtime contains nested node_modules")
            else:
                raise ArtifactError("liveqa-runtime contains an unreviewed web member")
        if name.endswith("chrome_sandbox") and name != f"{release_slug}/{LIVE_QA_SANDBOX_RELATIVE}":
            raise ArtifactError("liveqa-runtime contains an unexpected sandbox helper")
    package_root = f"{prefix}/web/node_modules/"
    for name, member in by_name.items():
        if not name.startswith(package_root):
            continue
        relative = name[len(package_root) :]
        if not relative:
            continue
        first = relative.split("/", 1)[0]
        if first not in {"@playwright", "playwright", "playwright-core"}:
            raise ArtifactError("liveqa-runtime contains an unreviewed node package")
        if first == "@playwright" and relative not in {
            "@playwright",
            "@playwright/test",
        } and not relative.startswith("@playwright/test/"):
            raise ArtifactError("liveqa-runtime contains an unreviewed scoped package")
        if member.issym() or member.islnk():
            raise ArtifactError("liveqa-runtime package contains a symlink")

    manifest_member = by_name[f"{prefix}/runtime-manifest.json"]
    manifest_file = archive.extractfile(manifest_member)
    if manifest_file is None:
        raise ArtifactError("liveqa-runtime manifest is unavailable")
    raw = manifest_file.read(MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES + 1)
    manifest_file.close()
    if len(raw) > MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES:
        raise ArtifactError("liveqa-runtime manifest is too large")
    try:
        manifest = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ArtifactError("liveqa-runtime manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise ArtifactError("liveqa-runtime manifest schema is invalid")
    version = manifest.get("version")
    if type(version) is not int or version not in {1, 2, 3}:
        raise ArtifactError("liveqa-runtime manifest schema is invalid")
    if version == 3:
        helper = by_name.get(
            f"{prefix}/web/tests/support/live-engine-preflight.cjs"
        )
        if helper is None or not helper.isfile():
            raise ArtifactError(
                "liveqa-runtime is missing required file: "
                "web/tests/support/live-engine-preflight.cjs"
            )
    lock_member = archive.extractfile(by_name[f"{prefix}/web/package-lock.json"])
    if lock_member is None:
        raise ArtifactError("liveqa-runtime package lock is unavailable")
    lock_digest = hashlib.sha256(lock_member.read()).hexdigest()
    lock_member.close()
    if manifest.get("package_lock_sha256") != lock_digest:
        raise ArtifactError("liveqa-runtime package lock digest is invalid")
    tree_digest, files = _runtime_digest(archive, by_name, release_slug=release_slug)
    if version in {2, 3}:
        expected_keys = {
            "version", "node_version", "package_lock_sha256", "engine_tree_sha256",
            "engine_files", "suite_tree_sha256", "suite_files",
        }
        if version == 3:
            expected_keys.add("engine_links")
        engine_files = manifest.get("engine_files")
        engine_links = manifest.get("engine_links", {})
        suite_digest = hashlib.sha256(b"oldsparky-liveqa-suite-v1\0")
        for relative, file_digest in sorted(files.items()):
            suite_digest.update(relative.encode("utf-8") + b"\0f\0")
            suite_digest.update(bytes.fromhex(file_digest))
        if (
            set(manifest) != expected_keys
            or manifest.get("node_version") != PINNED_NODE_VERSION
            or manifest.get("suite_files") != files
            or not isinstance(engine_files, dict)
            or not isinstance(engine_links, dict)
            or not isinstance(manifest.get("engine_tree_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", manifest["engine_tree_sha256"]) is None
            or not isinstance(manifest.get("suite_tree_sha256"), str)
            or manifest["suite_tree_sha256"] != suite_digest.hexdigest()
            or any(
                not _valid_engine_file_path(path)
                or not isinstance(file_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", file_digest) is None
                for path, file_digest in engine_files.items()
            )
            or any(
                not isinstance(path, str)
                or not isinstance(target, str)
                or not _valid_engine_file_path(path)
                for path, target in engine_links.items()
            )
            or "node/bin/node" not in engine_files
            or any(
                not any(
                    path.startswith(f"browsers/{browser_root}/")
                    for path in engine_files.keys() | engine_links.keys()
                )
                for browser_root in LIVE_QA_BROWSER_ROOTS
            )
            or not {
                "web/node_modules/@playwright/test/package.json",
                "web/node_modules/playwright/package.json",
                "web/node_modules/playwright-core/package.json",
            }.issubset(engine_files)
            or engine_files.get("browsers/chromium-1228/chrome-linux64/chrome_sandbox")
            != LIVE_QA_SANDBOX_SHA256
            or any(path.startswith(("node/", "browsers/", "web/node_modules/")) for path in files)
        ):
            raise ArtifactError("source-only liveqa-runtime manifest is invalid")
        if version == 2:
            engine_digest = hashlib.sha256(
                b"oldsparky-liveqa-engine-v1\0"
                + PINNED_NODE_VERSION.encode("ascii")
                + b"\0"
                + lock_digest.encode("ascii")
                + b"\0"
            )
            for relative, file_digest in sorted(engine_files.items()):
                engine_digest.update(relative.encode("utf-8") + b"\0f\0")
                engine_digest.update(bytes.fromhex(file_digest))
            if manifest.get("engine_tree_sha256") != engine_digest.hexdigest():
                raise ArtifactError("source-only liveqa-runtime engine reference digest is invalid")
        else:
            _validate_engine_links(engine_files, engine_links)
            engine_digest = _engine_reference_digest(
                engine_files,
                engine_links,
                node_version=PINNED_NODE_VERSION,
                package_lock_sha256=lock_digest,
            )
            if manifest.get("engine_tree_sha256") != engine_digest:
                raise ArtifactError("source-only liveqa-runtime engine reference digest is invalid")
    elif (
        set(manifest) != {"version", "node_version", "package_lock_sha256", "tree_sha256", "files"}
        or version != 1
        or manifest.get("node_version") != PINNED_NODE_VERSION
        or not isinstance(manifest.get("tree_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", manifest["tree_sha256"]) is None
        or not isinstance(manifest.get("files"), dict)
        or manifest["tree_sha256"] != tree_digest
        or manifest["files"] != files
    ):
        raise ArtifactError("liveqa-runtime content digest does not match its manifest")
    else:
        for relative in (
            "node/bin/node",
            "web/node_modules/@playwright/test/package.json",
            "web/node_modules/playwright/package.json",
            "web/node_modules/playwright-core/package.json",
            "browsers/chromium-1228/chrome-linux64/chrome_sandbox",
        ):
            if relative not in files:
                raise ArtifactError(f"liveqa-runtime is missing required file: {relative}")
        for browser_root in LIVE_QA_BROWSER_ROOTS:
            if f"{prefix}/browsers/{browser_root}" not in by_name:
                raise ArtifactError(f"liveqa-runtime is missing required browser: {browser_root}")


def _required_members(
    by_name: dict[str, tarfile.TarInfo], *, release_slug: str
) -> None:
    required_files = (
        "RELEASE.json",
        ".env.platform.example",
        "requirements-platform.txt",
        "requirements-platform.lock.txt",
        "requirements-platform.freeze.txt",
        "wheelhouse/WHEELHOUSE.sha256",
        "apps/platform_web/package-lock.json",
        "apps/platform_web/.next/standalone/server.js",
        *REQUIRED_RUNTIME_DIAGNOSTIC_HELPERS,
        *REQUIRED_CANDIDATE_MIGRATION_HELPERS,
        *REQUIRED_DEPLOY_INSTALL_FILES,
    )
    required_directories = (
        "wheelhouse",
        "apps/platform_web/.next/standalone/.next/static",
        LIVE_QA_RUNTIME_ROOT,
    )
    for relative in required_files:
        member = by_name.get(f"{release_slug}/{relative}")
        if member is None or not member.isfile():
            raise ArtifactError(f"release archive is missing required file: {relative}")
        if relative in REQUIRED_RUNTIME_DIAGNOSTIC_HELPERS and member.size <= 0:
            raise ArtifactError(
                f"release archive is missing required helper content: {relative}"
            )
        if relative in REQUIRED_CANDIDATE_MIGRATION_HELPERS:
            if member.size <= 0:
                raise ArtifactError(
                    f"release archive is missing required helper content: {relative}"
                )
            if member.mode != 0o644:
                raise ArtifactError(
                    f"candidate migration helper mode is invalid: {relative}"
                )
        if relative in REQUIRED_DEPLOY_INSTALL_FILES:
            if member.size <= 0:
                raise ArtifactError(
                    f"release archive is missing required deploy content: {relative}"
                )
            if member.mode != 0o644:
                raise ArtifactError(
                    f"release deploy source mode is invalid: {relative}"
                )
    for relative in required_directories:
        member = by_name.get(f"{release_slug}/{relative}")
        if member is None or not member.isdir():
            raise ArtifactError(
                f"release archive is missing required directory: {relative}"
            )
    runtime_cache = (
        f"{release_slug}/apps/platform_web/.next/standalone/.next/cache"
    )
    if any(
        name == runtime_cache or name.startswith(f"{runtime_cache}/")
        for name in by_name
    ):
        raise ArtifactError("release archive contains a standalone runtime cache")
    wheel_prefix = f"{release_slug}/wheelhouse/"
    if not any(
        name.startswith(wheel_prefix) and name.endswith(".whl") for name in by_name
    ):
        raise ArtifactError("release archive wheelhouse contains no wheels")
    rollback_prefix = f"{release_slug}/.rollback"
    if any(
        name == rollback_prefix or name.startswith(f"{rollback_prefix}/")
        for name in by_name
    ):
        raise ArtifactError("release archive contains reserved rollback state")


def _copy_regular_member(
    archive: tarfile.TarFile,
    member: tarfile.TarInfo,
    destination: Path,
) -> None:
    source: BinaryIO | None = archive.extractfile(member)
    if source is None:
        raise ArtifactError("release archive member data is unavailable")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        descriptor = os.open(destination, flags, 0o600)
    except OSError as exc:
        raise ArtifactError("release archive destination is unsafe") from exc
    remaining = member.size
    try:
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise ArtifactError("release archive member is truncated")
            view = memoryview(chunk)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise ArtifactError("release archive member could not be written")
                view = view[written:]
            remaining -= len(chunk)
        if source.read(1):
            raise ArtifactError("release archive member exceeds its declared size")
        os.fchmod(descriptor, member.mode)
        os.fsync(descriptor)
    except OSError as exc:
        raise ArtifactError("release archive member could not be extracted") from exc
    finally:
        os.close(descriptor)
        source.close()


def _is_bootstrap_excluded_member(name: str, *, release_slug: str) -> bool:
    """Return whether a validated member belongs to one of the two bulk trees."""

    parts = PurePosixPath(name).parts
    if not parts or parts[0] != release_slug:
        return False
    relative = parts[1:]
    return relative[:1] == ("wheelhouse",) or relative[:4] == (
        "apps",
        "platform_web",
        ".next",
        "standalone",
    )


def _extract_validated_archive(
    archive: tarfile.TarFile,
    members: list[tarfile.TarInfo],
    *,
    release_slug: str,
    extract_to: Path,
    bootstrap_only: bool = False,
) -> None:
    destination_root = _safe_root_directory(
        extract_to, label="release extraction directory", writable=True
    )
    release_root = destination_root / release_slug
    if os.path.lexists(release_root):
        raise ArtifactError("release extraction target already exists")

    selected_members = (
        [
            member
            for member in members
            if not _is_bootstrap_excluded_member(
                member.name, release_slug=release_slug
            )
        ]
        if bootstrap_only
        else members
    )
    directories = sorted(
        (member for member in selected_members if member.isdir()),
        key=lambda member: len(PurePosixPath(member.name).parts),
    )
    regular_files = sorted(
        member.name for member in selected_members if member.isfile()
    )
    symlinks = sorted(member.name for member in selected_members if member.issym())
    by_name = {member.name: member for member in selected_members}
    try:
        for member in directories:
            (destination_root / member.name).mkdir(mode=0o700)
        for name in regular_files:
            member = by_name[name]
            _copy_regular_member(archive, member, destination_root / name)
        # Symlinks are deliberately created after all directories and regular
        # files, so no extracted write can ever traverse an archive symlink.
        for name in symlinks:
            member = by_name[name]
            os.symlink(member.linkname, destination_root / name)
        for member in reversed(directories):
            os.chmod(destination_root / member.name, member.mode)  # nosec B103
    except (ArtifactError, OSError) as exc:
        if (
            release_root.exists()
            and release_root.is_dir()
            and not release_root.is_symlink()
        ):
            shutil.rmtree(release_root)
        if isinstance(exc, ArtifactError):
            raise
        raise ArtifactError("release archive extraction failed") from exc


def validate_archive(
    artifact: Path,
    *,
    release_slug: str,
    extract_to: Path | None = None,
    extract_bootstrap_to: Path | None = None,
    expected_source_commit: str | None = None,
) -> dict[str, object]:
    if SLUG_PATTERN.fullmatch(release_slug) is None:
        raise ArtifactError("release slug is invalid")
    if extract_to is not None and extract_bootstrap_to is not None:
        raise ArtifactError("release extraction modes are mutually exclusive")
    try:
        with tarfile.open(artifact, mode="r:gz") as archive:
            members: list[tarfile.TarInfo] = []
            for member in archive:
                members.append(member)
                if len(members) > MAX_MEMBERS:
                    raise ArtifactError(
                        "release archive exceeds its member-count bound"
                    )
            by_name, _ = _validate_structure(members, release_slug=release_slug)
            _required_members(by_name, release_slug=release_slug)
            _validate_liveqa_runtime(
                archive,
                by_name,
                release_slug=release_slug,
            )

            release_member = by_name[f"{release_slug}/RELEASE.json"]
            if release_member.size > MAX_RELEASE_JSON_BYTES:
                raise ArtifactError("RELEASE.json is too large")
            extracted = archive.extractfile(release_member)
            if extracted is None:
                raise ArtifactError("RELEASE.json is unavailable")
            raw = extracted.read(MAX_RELEASE_JSON_BYTES + 1)
            extracted.close()
            if len(raw) > MAX_RELEASE_JSON_BYTES:
                raise ArtifactError("RELEASE.json is too large")
            release_payload = _parse_release_json(raw, release_slug=release_slug)
            _validate_venv_install_evidence(
                archive, by_name, release_slug=release_slug, payload=release_payload
            )
            if expected_source_commit is not None:
                if COMMIT_PATTERN.fullmatch(expected_source_commit) is None:
                    raise ArtifactError("expected source commit is invalid")
                if release_payload.get("source_git_commit") != expected_source_commit:
                    raise ArtifactError("release source commit does not match expected commit")
            if extract_to is not None:
                _extract_validated_archive(
                    archive,
                    members,
                    release_slug=release_slug,
                    extract_to=extract_to,
                )
            elif extract_bootstrap_to is not None:
                _extract_validated_archive(
                    archive,
                    members,
                    release_slug=release_slug,
                    extract_to=extract_bootstrap_to,
                    bootstrap_only=True,
                )
            return release_payload
    except ArtifactError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise ArtifactError("release archive is invalid") from exc


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validate and optionally extract an immutable platform release archive."
    )
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--checksum", type=Path, required=True)
    parser.add_argument("--release-slug", required=True)
    parser.add_argument("--expected-source-commit")
    extraction = parser.add_mutually_exclusive_group()
    extraction.add_argument("--extract-to", type=Path)
    extraction.add_argument("--extract-bootstrap-to", type=Path)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ArtifactError("release artifact validation requires root")
        _checksum_contract(args.artifact, args.checksum)
        validate_archive(
            args.artifact,
            release_slug=args.release_slug,
            extract_to=args.extract_to,
            extract_bootstrap_to=args.extract_bootstrap_to,
            expected_source_commit=args.expected_source_commit,
        )
        action = (
            "bootstrap-extracted"
            if args.extract_bootstrap_to is not None
            else "extracted"
            if args.extract_to is not None
            else "validated"
        )
        print(
            f"Release artifact checksum, layout, and metadata are valid; {action} safely."
        )
        return 0
    except ArtifactError as exc:
        print(f"Release artifact refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
