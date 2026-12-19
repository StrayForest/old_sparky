#!/usr/bin/env python3
"""Prune only known, reproducible operator and task artifacts on the origin host."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from typing import Iterable


MAIN_CHECKOUT = Path("/root/old_sparky")
HOME = Path("/root")
GIT_DIR = MAIN_CHECKOUT / ".git"
NPM_ROOT = HOME / ".npm"
CACHE_ROOT = HOME / ".cache"
VSCODE_SERVERS = HOME / ".vscode-server" / "cli" / "servers"
TMP_ROOT = Path("/tmp")
LOCK_PATH = Path("/run/oldsparky-operator-storage-retention.lock")
EXPECTED_OWNER_UID = 0
NATIVE_WEBKIT_OWNER_UID = 65534
TRACKED_ENV_TEMPLATE = Path("platform/.env.platform.example")
TRACKED_ENV_TEMPLATE_MODE = b"100644"
TRACKED_ENV_TEMPLATE_MAX_BYTES = 64 * 1024

CODEX_ARTIFACT_RE = re.compile(r"^codex-performance-(\d{8})$")
VSCODE_SERVER_RE = re.compile(r"^(?:Stable|Insiders)-[0-9a-f]{40}$")
TMP_BUILD_RE = re.compile(r"^oldsparky-web-hermetic\.[A-Za-z0-9_-]+$")
NATIVE_WEBKIT_TMP_RE = re.compile(r"^oldsparky-native-webkit\.[A-Za-z0-9]{8}$")
NATIVE_WEBKIT_PAYLOADS = (
    Path("browsers"),
    Path("npm-cache"),
    Path("web/node_modules"),
    Path("bin-node"),
)
NATIVE_WEBKIT_MIN_AGE = timedelta(hours=24)
UPLOAD_ORPHAN_RE = re.compile(r"^old-sparky-platform-artifact-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})$")
UPLOAD_OWNER_MARKER = ".old-sparky-platform-artifact-owner"
UPLOAD_ORPHAN_MIN_AGE = timedelta(hours=24)
UPLOAD_ARCHIVE_MAX_BYTES = 2 * 1024 * 1024 * 1024
UPLOAD_SIDECAR_MAX_BYTES = 256
UPLOAD_PROVENANCE_MAX_BYTES = 16 * 1024
UPLOAD_MARKER_MAX_BYTES = 256
TMP_WORKTREE_NAMES = {
    "oldsparky-c-candidate",
    "oldsparky-p-candidate",
    "oldsparky-p-candidate-c6",
    "oldsparky-p-candidate-c9",
}
PROTECTED_TMP_WORKTREES = {Path("/tmp/oldsparky-p-candidate-c29")}
WORKTREE_DEPS = (
    Path("platform/.venv_platform"),
    Path("platform/.cache/platform-ci-venv"),
    Path("platform/apps/platform_web/node_modules"),
    Path("platform/apps/platform_web/.next"),
    Path("platform/apps/platform_web/test-results"),
    Path("platform/apps/platform_web/playwright-report"),
    Path("platform/.ruff_cache"),
)
WORKTREE_SCAN_ROOTS = (
    (Path("/root"), "old_sparky-"),
    (Path("/root/oldsparky-worktrees"), None),
    (Path("/root/.codex/worktrees"), None),
    (Path("/dev/shm"), "oldsparky-"),
    (Path("/tmp"), "linked-worktrees"),
)
CACHE_CHILDREN = (
    "ms-playwright",
    "pip",
    "pip-audit",
    "gh",
    "mesa_shader_cache",
    "gstreamer-1.0",
    "python-entrypoints",
    "Microsoft",
)
BUSY_PROCESS_NAMES = {
    "node",
    "npm",
    "npx",
    "chromium",
    "chrome",
    "chrome-headless-shell",
    "firefox",
    "webkit",
    "codex",
}
CACHE_BUSY_PROCESS_NAMES = {
    "ms-playwright": BUSY_PROCESS_NAMES | {"python", "python3", "python3.12"},
    "pip": {"python", "python3", "python3.12", "pip"},
    "pip-audit": {"python", "python3", "python3.12", "pip-audit"},
    "gh": {"gh"},
}


class RetentionError(RuntimeError):
    """A host path changed or failed a closed cleanup check."""


@dataclass(frozen=True)
class Candidate:
    category: str
    path: Path
    identity: tuple[int, int, int, int]
    allocated_bytes: int
    worktree_branch: str | None = None
    worktree_commit: str | None = None
    integration_target_commit: str | None = None
    worktree_generated_fingerprints: tuple[tuple[Path, str], ...] = ()
    native_webkit_payload_fingerprints: tuple[tuple[Path, str], ...] = ()
    native_webkit_payload_stable_fingerprints: tuple[tuple[Path, str], ...] = ()
    native_webkit_web_identity: tuple[int, int, int, int] | None = None


def _run_git(
    *args: str, cwd: Path | None = None, input_bytes: bytes | None = None
) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd or MAIN_CHECKOUT), *args],
            check=True,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RetentionError("git metadata check failed") from exc
    return result.stdout


def _path_reference_matches(target: Path, link: str) -> bool:
    link = link.removesuffix(" (deleted)")
    root = str(target)
    return link == root or link.startswith(root + os.sep)


def _is_root_process(process: Path) -> bool:
    """Use only the effective UID from proc status; never read command lines."""
    try:
        for line in (process / "status").read_text(encoding="ascii").splitlines():
            if line.startswith("Uid:"):
                return int(line.split()[2]) == 0
    except (OSError, ValueError, IndexError):
        return False
    return False


def process_references(target: Path, process_names: set[str] | None = None) -> bool:
    """Check process cwd, executable, root, descriptors and maps without argv/env."""
    selected_names = process_names or set()
    try:
        pids = os.listdir("/proc")
    except OSError as exc:
        raise RetentionError("process inventory unavailable") from exc
    for pid in pids:
        if not pid.isdecimal():
            continue
        process = Path("/proc") / pid
        try:
            comm = (process / "comm").read_text(encoding="ascii").strip()
            if (
                int(pid) != os.getpid()
                and comm in selected_names
                and _is_root_process(process)
            ):
                return True
        except OSError:
            continue
        for name in ("cwd", "exe", "root"):
            try:
                if _path_reference_matches(target, os.readlink(process / name)):
                    return True
            except OSError:
                pass
        try:
            descriptors = os.listdir(process / "fd")
        except OSError:
            descriptors = ()
        for descriptor in descriptors:
            try:
                if _path_reference_matches(
                    target, os.readlink(process / "fd" / descriptor)
                ):
                    return True
            except OSError:
                continue
        try:
            with (process / "maps").open(encoding="utf-8", errors="replace") as stream:
                if any(str(target) in line for line in stream):
                    return True
        except OSError:
            pass
    return False


def _tree_allocated_bytes(path: Path, *, owner_uid: int | None = None) -> int:
    """Validate a single-device tree without following links and count allocated bytes."""
    owner_uid = EXPECTED_OWNER_UID if owner_uid is None else owner_uid
    try:
        root_info = path.lstat()
    except OSError as exc:
        raise RetentionError("candidate unavailable") from exc
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != owner_uid:
        raise RetentionError("candidate root metadata is unsafe")
    device = root_info.st_dev
    mount_points = _mount_points()
    total = root_info.st_blocks * 512
    if _absolute_path(path) in mount_points:
        raise RetentionError("candidate tree contains a mount point")
    stack = [path]
    while stack:
        current = stack.pop()
        if _absolute_path(current) in mount_points:
            raise RetentionError("candidate tree contains a mount point")
        try:
            entries = list(os.scandir(current))
        except OSError as exc:
            raise RetentionError("candidate tree is unreadable") from exc
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise RetentionError("candidate tree changed during scan") from exc
            if info.st_uid != owner_uid or info.st_dev != device:
                raise RetentionError("candidate tree ownership or device is unsafe")
            if _absolute_path(Path(entry.path)) in mount_points:
                raise RetentionError("candidate tree contains a mount point")
            if stat.S_ISDIR(info.st_mode):
                stack.append(Path(entry.path))
                total += info.st_blocks * 512
            elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                total += info.st_blocks * 512
            else:
                raise RetentionError("candidate tree contains a special file")
    return total


def _absolute_path(path: Path) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def _mount_points() -> set[str]:
    """Return visible mount points, including same-filesystem bind mounts."""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines()
    except OSError as exc:
        raise RetentionError("mount inventory unavailable") from exc
    result: set[str] = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 6:
            raise RetentionError("mount inventory malformed")
        mountpoint = re.sub(
            r"\\([0-7]{3})",
            lambda match: chr(int(match.group(1), 8)),
            fields[4],
        )
        if not mountpoint.startswith("/"):
            raise RetentionError("mount inventory malformed")
        result.add(os.path.normpath(mountpoint))
    return result


def _identity(path: Path) -> tuple[int, int, int, int]:
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _read_stable_regular(path: Path, expected: os.stat_result, maximum: int) -> bytes:
    """Read one expected regular file without following links or unbounded reads."""
    if expected.st_size < 0 or expected.st_size > maximum:
        raise ValueError("retention file exceeds its limit")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)
        ):
            raise ValueError("retention file changed before read")
        chunks: list[bytes] = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        after = os.fstat(descriptor)
        current = path.lstat()
        after_identity = (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
        )
        before_identity = (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns
        )
        current_identity = (
            current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns
        )
        if (
            len(data) > maximum
            or after_identity != before_identity
            or current_identity != before_identity
        ):
            raise ValueError("retention file changed during read")
        return data
    finally:
        os.close(descriptor)


def _hash_stable_regular(path: Path, expected: os.stat_result, maximum: int) -> str:
    """Hash a large archive incrementally while binding its descriptor identity."""
    if expected.st_size < 0 or expected.st_size > maximum:
        raise ValueError("retention archive exceeds its limit")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        expected_identity = (
            expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns
        )
        if (
            not stat.S_ISREG(before.st_mode)
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != expected_identity
        ):
            raise ValueError("retention archive changed before read")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > maximum:
                raise ValueError("retention archive exceeds its limit")
            digest.update(chunk)
        after = os.fstat(descriptor)
        current = path.lstat()
        after_identity = (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
        )
        current_identity = (
            current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns
        )
        if total != expected.st_size or after_identity != expected_identity or current_identity != expected_identity:
            raise ValueError("retention archive changed during read")
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _candidate(category: str, path: Path) -> Candidate | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != EXPECTED_OWNER_UID:
        return None
    allocated = _tree_allocated_bytes(path)
    return Candidate(category, path, _identity(path), allocated)


def _native_webkit_stat_signature(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_blocks,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _native_webkit_fd_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _native_webkit_object_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid)


def _native_webkit_open_root(
    path: Path,
) -> tuple[int, int, os.stat_result]:
    """Open /tmp and its exact child without following either final component."""
    if path.parent != TMP_ROOT or NATIVE_WEBKIT_TMP_RE.fullmatch(path.name) is None:
        raise RetentionError("native WebKit environment name is unsafe")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        tmp_fd = os.open(TMP_ROOT, directory_flags)
    except OSError as exc:
        raise RetentionError("native WebKit temporary root is unavailable") from exc
    root_fd = -1
    try:
        tmp_info = os.fstat(tmp_fd)
        if (
            not stat.S_ISDIR(tmp_info.st_mode)
            or tmp_info.st_uid != EXPECTED_OWNER_UID
            or stat.S_IMODE(tmp_info.st_mode) != 0o1777
        ):
            raise RetentionError("native WebKit temporary root metadata is unsafe")
        root_stat = os.stat(path.name, dir_fd=tmp_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(root_stat.st_mode)
            or root_stat.st_uid != NATIVE_WEBKIT_OWNER_UID
            or stat.S_IMODE(root_stat.st_mode) != 0o700
            or _absolute_path(path) in _mount_points()
        ):
            raise RetentionError("native WebKit environment identity is unsafe")
        root_fd = os.open(path.name, directory_flags, dir_fd=tmp_fd)
        root_info = os.fstat(root_fd)
        current = os.stat(path.name, dir_fd=tmp_fd, follow_symlinks=False)
        if (
            _native_webkit_stat_signature(root_info)
            != _native_webkit_stat_signature(root_stat)
            or _native_webkit_stat_signature(current)
            != _native_webkit_stat_signature(root_info)
        ):
            raise RetentionError("native WebKit environment changed while opening")
        return tmp_fd, root_fd, root_info
    except (OSError, RetentionError) as exc:
        if root_fd >= 0:
            os.close(root_fd)
        os.close(tmp_fd)
        if isinstance(exc, RetentionError):
            raise
        raise RetentionError("native WebKit environment changed while opening") from exc


def _native_webkit_open_directory(
    parent_fd: int, name: str, *, device: int, absolute_path: Path
) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    descriptor = -1
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            not stat.S_ISDIR(before.st_mode)
            or before.st_uid != NATIVE_WEBKIT_OWNER_UID
            or before.st_dev != device
            or _absolute_path(absolute_path) in _mount_points()
        ):
            raise RetentionError("native WebKit layout is unsafe")
        descriptor = os.open(name, flags, dir_fd=parent_fd)
        opened = os.fstat(descriptor)
        after = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            _native_webkit_stat_signature(before)
            != _native_webkit_stat_signature(opened)
            or _native_webkit_stat_signature(opened)
            != _native_webkit_stat_signature(after)
        ):
            raise RetentionError("native WebKit layout changed while opening")
        return descriptor, opened
    except (OSError, RetentionError) as exc:
        if descriptor >= 0:
            os.close(descriptor)
        if isinstance(exc, RetentionError):
            raise
        raise RetentionError("native WebKit layout is unavailable") from exc


def _native_webkit_link_stays_inside(relative: Path, target: str) -> bool:
    if not target or os.path.isabs(target):
        return False
    resolved = os.path.normpath(os.path.join(relative.parent.as_posix(), target))
    return resolved != ".." and not resolved.startswith(".." + os.sep)


def _native_webkit_tree_inventory(
    parent_fd: int,
    name: str,
    absolute_path: Path,
    *,
    strict_payload: bool,
    expected_device: int,
) -> tuple[int, str, str, int, tuple[int, ...]]:
    """Inventory through anchored directory descriptors, never following links."""
    try:
        root_info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as exc:
        raise RetentionError("native WebKit payload is unavailable") from exc
    device = expected_device
    mount_points = _mount_points()
    if _absolute_path(absolute_path) in mount_points:
        raise RetentionError("native WebKit payload contains a mount point")
    if strict_payload:
        allowed_owners = {NATIVE_WEBKIT_OWNER_UID}
        if root_info.st_uid != NATIVE_WEBKIT_OWNER_UID:
            raise RetentionError("native WebKit payload ownership is unsafe")
    else:
        allowed_owners = {0, NATIVE_WEBKIT_OWNER_UID}
    if root_info.st_uid not in allowed_owners or root_info.st_dev != device:
        raise RetentionError("native WebKit payload metadata is unsafe")

    def validate(relative: Path, info: os.stat_result) -> None:
        if (
            info.st_dev != device
            or info.st_uid not in allowed_owners
            or _absolute_path(absolute_path / relative) in mount_points
        ):
            raise RetentionError("native WebKit payload metadata is unsafe")
        if strict_payload:
            safe_type = stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            if not safe_type or (relative.parts and (relative.name.startswith(".env") or relative.name == ".git")):
                raise RetentionError("native WebKit payload contains protected or special data")
            if not stat.S_ISDIR(info.st_mode) and info.st_nlink != 1:
                raise RetentionError("native WebKit payload contains a hard link")

    def verify_regular(directory_fd: int, child: str, expected: os.stat_result) -> None:
        descriptor = os.open(
            child, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=directory_fd
        )
        try:
            opened = os.fstat(descriptor)
            current = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
            expected_signature = _native_webkit_stat_signature(expected)
            if (
                _native_webkit_stat_signature(opened) != expected_signature
                or _native_webkit_stat_signature(current) != expected_signature
            ):
                raise RetentionError("native WebKit file changed during inventory")
        finally:
            os.close(descriptor)

    validate(Path("."), root_info)
    records: list[tuple[Path, os.stat_result, str | None]] = []
    if stat.S_ISDIR(root_info.st_mode):
        expected_dirs = {Path("."): root_info}
        visited_dirs: set[Path] = set()
        try:
            for directory, dirnames, filenames, directory_fd in os.fwalk(
                name, dir_fd=parent_fd, follow_symlinks=False
            ):
                relative_dir = Path(directory).relative_to(Path(name)) or Path(".")
                before = os.fstat(directory_fd)
                expected = expected_dirs.get(relative_dir)
                if expected is None or _native_webkit_stat_signature(before) != _native_webkit_stat_signature(expected):
                    raise RetentionError("native WebKit directory changed while walking")
                visited_dirs.add(relative_dir)
                validate(relative_dir, before)
                records.append((relative_dir, before, None))
                for child in sorted((*dirnames, *filenames)):
                    relative = relative_dir / child
                    info = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
                    validate(relative, info)
                    link_target: str | None = None
                    if stat.S_ISDIR(info.st_mode):
                        expected_dirs[relative] = info
                    elif stat.S_ISREG(info.st_mode):
                        if strict_payload:
                            verify_regular(directory_fd, child, info)
                    elif stat.S_ISLNK(info.st_mode) and strict_payload:
                        link_target = os.readlink(child, dir_fd=directory_fd)
                        current = os.stat(child, dir_fd=directory_fd, follow_symlinks=False)
                        if (
                            _native_webkit_stat_signature(current) != _native_webkit_stat_signature(info)
                            or not _native_webkit_link_stays_inside(relative, link_target)
                        ):
                            raise RetentionError("native WebKit payload has an unsafe symlink")
                    records.append((relative, info, link_target))
                after = os.fstat(directory_fd)
                if _native_webkit_stat_signature(after) != _native_webkit_stat_signature(before):
                    raise RetentionError("native WebKit directory changed during inventory")
                if relative_dir == Path("."):
                    bound = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if _native_webkit_stat_signature(bound) != _native_webkit_stat_signature(after):
                        raise RetentionError("native WebKit payload binding changed")
        except (OSError, ValueError) as exc:
            raise RetentionError("native WebKit payload changed during inventory") from exc
        if visited_dirs != set(expected_dirs):
            raise RetentionError("native WebKit directory layout changed during inventory")
    elif stat.S_ISREG(root_info.st_mode):
        verify_regular(parent_fd, name, root_info)
        records.append((Path("."), root_info, None))
    else:
        raise RetentionError("native WebKit payload type is unsafe")

    digest = hashlib.sha256()
    stable_digest = hashlib.sha256()
    total = 0
    newest_activity_ns = 0
    for relative, info, link_target in sorted(records, key=lambda item: item[0].as_posix()):
        fields = (
            relative.as_posix(), info.st_dev, info.st_ino, info.st_mode,
            info.st_uid, info.st_gid, info.st_nlink, info.st_size, info.st_blocks,
            info.st_mtime_ns, info.st_ctime_ns,
        )
        digest.update(repr(fields).encode("utf-8", errors="surrogateescape"))
        stable_fields = fields[:-1] if relative == Path(".") else fields
        stable_digest.update(
            repr(stable_fields).encode("utf-8", errors="surrogateescape")
        )
        if link_target is not None:
            digest.update(os.fsencode(link_target))
            stable_digest.update(os.fsencode(link_target))
        total += info.st_blocks * 512
        newest_activity_ns = max(newest_activity_ns, info.st_mtime_ns, info.st_ctime_ns)
    return (
        total,
        digest.hexdigest(),
        stable_digest.hexdigest(),
        newest_activity_ns,
        _native_webkit_stat_signature(root_info),
    )


def _native_webkit_layout(
    path: Path, root_fd: int, root_info: os.stat_result
) -> tuple[
    int,
    tuple[tuple[Path, str], ...],
    tuple[tuple[Path, str], ...],
    tuple[int, int, int, int],
]:
    web_fd, web_info = _native_webkit_open_directory(
        root_fd,
        "web",
        device=root_info.st_dev,
        absolute_path=path / "web",
    )
    fingerprints: list[tuple[Path, str]] = []
    stable_fingerprints: list[tuple[Path, str]] = []
    allocated_bytes = 0
    mount_points = _mount_points()
    try:
        for relative in NATIVE_WEBKIT_PAYLOADS:
            if relative == Path("web/node_modules"):
                parent_fd = web_fd
                name = "node_modules"
                absolute_path = path / relative
            else:
                parent_fd = root_fd
                name = relative.name
                absolute_path = path / relative
            try:
                info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError as exc:
                raise RetentionError("native WebKit layout is incomplete") from exc
            if relative == Path("bin-node"):
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != NATIVE_WEBKIT_OWNER_UID
                    or info.st_dev != root_info.st_dev
                    or info.st_nlink != 1
                    or info.st_size <= 0
                    or not info.st_mode & 0o111
                    or _absolute_path(absolute_path) in mount_points
                ):
                    raise RetentionError("native WebKit Node executable is unsafe")
            elif not stat.S_ISDIR(info.st_mode):
                raise RetentionError("native WebKit payload layout is unsafe")
            size, fingerprint, stable_fingerprint, _, _ = _native_webkit_tree_inventory(
                parent_fd,
                name,
                absolute_path,
                strict_payload=True,
                expected_device=root_info.st_dev,
            )
            allocated_bytes += size
            fingerprints.append((relative, fingerprint))
            stable_fingerprints.append((relative, stable_fingerprint))
        return (
            allocated_bytes,
            tuple(fingerprints),
            tuple(stable_fingerprints),
            _native_webkit_object_identity(web_info),
        )
    finally:
        os.close(web_fd)


def _native_webkit_candidate(path: Path, *, cutoff_ns: int) -> Candidate | None:
    tmp_fd, root_fd, root_info = _native_webkit_open_root(path)
    try:
        allocated_bytes, fingerprints, stable_fingerprints, web_identity = _native_webkit_layout(
            path, root_fd, root_info
        )
        _, _, _, newest_activity_ns, _ = _native_webkit_tree_inventory(
            tmp_fd,
            path.name,
            path,
            strict_payload=False,
            expected_device=root_info.st_dev,
        )
        if newest_activity_ns >= cutoff_ns:
            return None
        return Candidate(
            "native_webkit",
            path,
            _native_webkit_fd_identity(root_info),
            allocated_bytes,
            native_webkit_payload_fingerprints=fingerprints,
            native_webkit_payload_stable_fingerprints=stable_fingerprints,
            native_webkit_web_identity=web_identity,
        )
    finally:
        os.close(root_fd)
        os.close(tmp_fd)


def _native_webkit_root_binding(
    tmp_fd: int,
    root_fd: int,
    candidate: Candidate,
    *,
    exact: bool,
) -> os.stat_result:
    descriptor_info = os.fstat(root_fd)
    try:
        named_info = os.stat(
            candidate.path.name, dir_fd=tmp_fd, follow_symlinks=False
        )
    except OSError as exc:
        raise RetentionError("native WebKit environment binding changed") from exc
    if (
        not stat.S_ISDIR(descriptor_info.st_mode)
        or descriptor_info.st_uid != NATIVE_WEBKIT_OWNER_UID
        or stat.S_IMODE(descriptor_info.st_mode) != 0o700
        or _native_webkit_object_identity(named_info)
        != _native_webkit_object_identity(descriptor_info)
        or (
            exact
            and _native_webkit_fd_identity(descriptor_info) != candidate.identity
        )
    ):
        raise RetentionError("native WebKit environment identity changed")
    return descriptor_info


def _revalidate_native_webkit(candidate: Candidate) -> None:
    if process_references(candidate.path):
        raise RetentionError("native WebKit environment became busy")
    tmp_fd, root_fd, root_info = _native_webkit_open_root(candidate.path)
    try:
        if _native_webkit_fd_identity(root_info) != candidate.identity:
            raise RetentionError("native WebKit environment identity changed")
        allocated_bytes, fingerprints, stable_fingerprints, web_identity = _native_webkit_layout(
            candidate.path, root_fd, root_info
        )
        if (
            fingerprints != candidate.native_webkit_payload_fingerprints
            or stable_fingerprints
            != candidate.native_webkit_payload_stable_fingerprints
            or web_identity != candidate.native_webkit_web_identity
            or allocated_bytes != candidate.allocated_bytes
        ):
            raise RetentionError("native WebKit generated payload changed")
        cutoff_ns = int(
            (datetime.now(timezone.utc) - NATIVE_WEBKIT_MIN_AGE).timestamp()
            * 1_000_000_000
        )
        _, _, _, newest_activity_ns, _ = _native_webkit_tree_inventory(
            tmp_fd,
            candidate.path.name,
            candidate.path,
            strict_payload=False,
            expected_device=root_info.st_dev,
        )
        if newest_activity_ns >= cutoff_ns:
            raise RetentionError("native WebKit environment became recent")
    finally:
        os.close(root_fd)
        os.close(tmp_fd)
    if process_references(candidate.path):
        raise RetentionError("native WebKit environment became busy")


def _remove_native_webkit(candidate: Candidate) -> int:
    _revalidate_native_webkit(candidate)
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RetentionError("safe native WebKit directory removal is unavailable")
    tmp_fd, root_fd, root_info = _native_webkit_open_root(candidate.path)
    quarantine_name = (
        f".oldsparky-native-webkit-retention-{os.getpid()}-{candidate.identity[1]}"
    )
    quarantine_fd = -1
    quarantine_created = False
    try:
        _native_webkit_root_binding(tmp_fd, root_fd, candidate, exact=True)
        os.mkdir(quarantine_name, 0o700, dir_fd=tmp_fd)
        quarantine_created = True
        quarantine_fd = os.open(
            quarantine_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
            dir_fd=tmp_fd,
        )
        quarantine_info = os.fstat(quarantine_fd)
        if (
            quarantine_info.st_uid != EXPECTED_OWNER_UID
            or stat.S_IMODE(quarantine_info.st_mode) != 0o700
            or quarantine_info.st_dev != root_info.st_dev
        ):
            raise RetentionError("native WebKit quarantine metadata is unsafe")

        expected_stable = dict(candidate.native_webkit_payload_stable_fingerprints)
        for index, (relative, expected_fingerprint) in enumerate(candidate.native_webkit_payload_fingerprints):
            root_info = _native_webkit_root_binding(
                tmp_fd, root_fd, candidate, exact=False
            )
            parent_fd = root_fd
            opened_parent = False
            name = relative.name
            if relative == Path("web/node_modules"):
                parent_fd, web_info = _native_webkit_open_directory(
                    root_fd,
                    "web",
                    device=root_info.st_dev,
                    absolute_path=candidate.path / "web",
                )
                opened_parent = True
                name = "node_modules"
                if _native_webkit_object_identity(web_info) != candidate.native_webkit_web_identity:
                    os.close(parent_fd)
                    raise RetentionError("native WebKit web directory changed")
            try:
                absolute_path = candidate.path / relative
                _, fingerprint, _, _, identity = _native_webkit_tree_inventory(
                    parent_fd,
                    name,
                    absolute_path,
                    strict_payload=True,
                    expected_device=root_info.st_dev,
                )
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if (
                    fingerprint != expected_fingerprint
                    or _native_webkit_stat_signature(current) != identity
                ):
                    raise RetentionError("native WebKit generated payload changed")
                os.rename(name, str(index), src_dir_fd=parent_fd, dst_dir_fd=quarantine_fd)
                quarantine_path = TMP_ROOT / quarantine_name / str(index)
                _, _, moved_stable, _, _ = _native_webkit_tree_inventory(
                    quarantine_fd,
                    str(index),
                    quarantine_path,
                    strict_payload=True,
                    expected_device=root_info.st_dev,
                )
                if moved_stable != expected_stable[relative]:
                    raise RetentionError("native WebKit payload changed during quarantine")
                moved_info = os.stat(str(index), dir_fd=quarantine_fd, follow_symlinks=False)
                if stat.S_ISDIR(moved_info.st_mode):
                    shutil.rmtree(str(index), dir_fd=quarantine_fd)
                elif stat.S_ISREG(moved_info.st_mode):
                    os.unlink(str(index), dir_fd=quarantine_fd)
                else:
                    raise RetentionError("native WebKit payload changed type")
                try:
                    os.stat(str(index), dir_fd=quarantine_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise RetentionError("native WebKit payload removal was incomplete")
            finally:
                if opened_parent:
                    os.close(parent_fd)
        os.rmdir(quarantine_name, dir_fd=tmp_fd)
        quarantine_created = False
        return candidate.allocated_bytes
    except OSError as exc:
        raise RetentionError("native WebKit payload removal failed") from exc
    finally:
        if quarantine_fd >= 0:
            os.close(quarantine_fd)
        if quarantine_created:
            try:
                os.rmdir(quarantine_name, dir_fd=tmp_fd)
            except OSError:
                pass
        os.close(root_fd)
        os.close(tmp_fd)


def _upload_orphan_valid(path: Path, now: datetime) -> bool:
    """Accept only the closed release-upload layout emitted by the dispatcher."""
    match = UPLOAD_ORPHAN_RE.fullmatch(path.name)
    if match is None or path.parent != TMP_ROOT:
        return False
    run_id, attempt = match.groups()
    root = os.lstat("/")
    parent = os.lstat(TMP_ROOT)
    info = path.lstat()
    cutoff = now.timestamp() - UPLOAD_ORPHAN_MIN_AGE.total_seconds()
    if (not stat.S_ISDIR(root.st_mode) or root.st_uid != EXPECTED_OWNER_UID or root.st_gid != 0
            or not stat.S_ISDIR(parent.st_mode) or parent.st_uid != EXPECTED_OWNER_UID or parent.st_gid != 0
            or stat.S_IMODE(parent.st_mode) != 0o1777
            or not stat.S_ISDIR(info.st_mode) or info.st_uid != EXPECTED_OWNER_UID or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700 or info.st_nlink < 2
            or info.st_dev != parent.st_dev or info.st_mtime > cutoff or info.st_ctime > cutoff
            or str(path) in _mount_points()):
        return False
    slug_prefix = f"gha-{run_id}-{attempt}-"
    names = {child.name for child in path.iterdir()}
    if len(names) != 4 or UPLOAD_OWNER_MARKER not in names or "RELEASE.provenance.json" not in names:
        return False
    archives = [name for name in names if name.startswith(slug_prefix) and name.endswith(".tar.gz")]
    if len(archives) != 1:
        return False
    archive_name = archives[0]
    if not re.fullmatch(re.escape(slug_prefix) + r"[0-9a-f]{12}\.tar\.gz", archive_name):
        return False
    if names != {UPLOAD_OWNER_MARKER, "RELEASE.provenance.json", archive_name, archive_name + ".sha256"}:
        return False
    expected_marker = f"platform_prepare_artifact_dir schema=1 dev={info.st_dev} ino={info.st_ino}\n".encode("ascii")
    marker = path / UPLOAD_OWNER_MARKER
    try:
        marker_info = marker.lstat()
        if (not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != EXPECTED_OWNER_UID or marker_info.st_gid != 0
                or marker_info.st_nlink != 1 or stat.S_IMODE(marker_info.st_mode) != 0o600
                or marker_info.st_size > UPLOAD_MARKER_MAX_BYTES or marker_info.st_mtime > cutoff
                or marker_info.st_ctime > cutoff
                or _read_stable_regular(marker, marker_info, UPLOAD_MARKER_MAX_BYTES) != expected_marker):
            return False
        child_infos: dict[str, os.stat_result] = {}
        for name in names - {UPLOAD_OWNER_MARKER}:
            child = path / name
            child_info = child.lstat()
            maximum = (
                UPLOAD_ARCHIVE_MAX_BYTES if name == archive_name
                else UPLOAD_SIDECAR_MAX_BYTES if name == archive_name + ".sha256"
                else UPLOAD_PROVENANCE_MAX_BYTES
            )
            if (not stat.S_ISREG(child_info.st_mode) or child_info.st_uid != EXPECTED_OWNER_UID
                    or child_info.st_gid != 0 or stat.S_IMODE(child_info.st_mode) != 0o644
                    or child_info.st_nlink != 1 or child_info.st_dev != info.st_dev
                    or child_info.st_size > maximum or child_info.st_mtime > cutoff
                    or child_info.st_ctime > cutoff):
                return False
            child_infos[name] = child_info
        if child_infos[archive_name].st_size <= 0:
            return False
        sha = _hash_stable_regular(
            path / archive_name, child_infos[archive_name], UPLOAD_ARCHIVE_MAX_BYTES
        )
        checksum = _read_stable_regular(
            path / (archive_name + ".sha256"),
            child_infos[archive_name + ".sha256"],
            UPLOAD_SIDECAR_MAX_BYTES,
        )
        if checksum != f"{sha}  {archive_name}\n".encode("ascii"):
            return False
        raw_provenance = _read_stable_regular(
            path / "RELEASE.provenance.json",
            child_infos["RELEASE.provenance.json"],
            UPLOAD_PROVENANCE_MAX_BYTES,
        )
        provenance = json.loads(raw_provenance.decode("ascii"))
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return False
    return (type(provenance) is dict
            and set(provenance) == {"schema", "artifact_file", "artifact_sha256", "source_git_commit"}
            and type(provenance["schema"]) is int and provenance["schema"] == 1
            and provenance["artifact_file"] == archive_name
            and provenance["artifact_sha256"] == sha
            and isinstance(provenance["source_git_commit"], str)
            and re.fullmatch(r"[0-9a-f]{40}", provenance["source_git_commit"]) is not None
            and archive_name.endswith("-" + provenance["source_git_commit"][:12] + ".tar.gz"))


def _managed_worktree(path: Path) -> bool:
    if path == MAIN_CHECKOUT:
        return False
    if path.parent == Path("/root") and path.name.startswith("old_sparky-"):
        return True
    if path.parent in {
        Path("/root/oldsparky-worktrees"),
        Path("/root/.codex/worktrees"),
    }:
        return True
    if path.parent == Path("/dev/shm"):
        return path.name.startswith("oldsparky-")
    if path.parent == TMP_ROOT:
        return (
            path.name in TMP_WORKTREE_NAMES
            and not _is_protected_tmp_worktree(path)
        )
    return False


def _protected_worktree_identity() -> tuple[int, int] | None:
    for protected in PROTECTED_TMP_WORKTREES:
        try:
            info = protected.stat()
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            return info.st_dev, info.st_ino
    return None


def _is_protected_tmp_worktree(path: Path) -> bool:
    protected_identity = _protected_worktree_identity()
    for protected in PROTECTED_TMP_WORKTREES:
        if path == protected:
            return True
        try:
            if path.resolve(strict=True) == protected.resolve(strict=True):
                return True
        except OSError:
            pass
    if protected_identity is not None:
        try:
            info = path.stat()
        except OSError:
            return False
        return (info.st_dev, info.st_ino) == protected_identity
    return False


def _same_common_directory(path: Path) -> bool:
    try:
        expected = Path(
            os.fsdecode(
                _run_git("rev-parse", "--path-format=absolute", "--git-common-dir")
            ).strip()
        )
        actual = Path(
            os.fsdecode(
                _run_git(
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                    cwd=path,
                )
            ).strip()
        )
        return expected.resolve(strict=True) == actual.resolve(strict=True)
    except (OSError, RetentionError):
        return False


def _worktree_records() -> list[tuple[Path, str | None, bool]]:
    output = _run_git("worktree", "list", "--porcelain")
    records: list[tuple[Path, str | None, bool]] = []
    for block in output.decode("utf-8", errors="strict").strip().split("\n\n"):
        if not block:
            continue
        path: Path | None = None
        branch: str | None = None
        locked = False
        for line in block.splitlines():
            if line.startswith("worktree "):
                path = Path(line[9:])
            elif line.startswith("branch refs/heads/"):
                branch = line.removeprefix("branch refs/heads/")
            elif line == "locked" or line.startswith("locked "):
                locked = True
        if path is not None:
            records.append((path, branch, locked))
    return records


def _worktree_status(path: Path) -> tuple[bool, tuple[Path, ...]]:
    output = _run_git(
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--ignored=matching",
        cwd=path,
    )
    records = [record for record in output.split(b"\0") if record]
    allowed = tuple(WORKTREE_DEPS)
    removable: set[Path] = set()
    for record in records:
        if len(record) < 4 or record[2:3] != b" ":
            return False, ()
        status = record[:2].decode("ascii", errors="replace")
        try:
            relative = Path(os.fsdecode(record[3:]).rstrip("/"))
        except (TypeError, ValueError):
            return False, ()
        if status not in {"??", "!!"}:
            return False, ()
        if relative.is_absolute() or ".." in relative.parts:
            return False, ()
        if relative == Path("platform/.cache"):
            cache_dir = path / relative
            try:
                children = {entry.name for entry in cache_dir.iterdir()}
            except OSError:
                return False, ()
            if children != {"platform-ci-venv"}:
                return False, ()
            removable.add(Path("platform/.cache/platform-ci-venv"))
            continue
        matched = next(
            (
                dependency
                for dependency in allowed
                if relative == dependency or dependency in relative.parents
            ),
            None,
        )
        if matched is None:
            matched = _generated_worktree_root(relative, path)
        if matched is None:
            return False, ()
        removable.add(matched)
    return True, tuple(sorted(removable, key=str))


def _generated_worktree_root(relative: Path, worktree: Path) -> Path | None:
    """Return the exact generated root for an ignored path, if allowlisted."""
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return None
    if relative.parts[0] != "platform":
        return None
    for dependency in WORKTREE_DEPS:
        if relative == dependency or dependency in relative.parents:
            return dependency
    for generated_dir in ("__pycache__", ".ruff_cache"):
        if generated_dir in relative.parts:
            index = relative.parts.index(generated_dir)
            return Path(*relative.parts[: index + 1])
    if relative.name.endswith(".tsbuildinfo"):
        try:
            if stat.S_ISREG((worktree / relative).lstat().st_mode):
                return relative
        except OSError:
            pass
    return None


def _is_disposable_generated_path(relative: Path) -> bool:
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return False
    for dependency in WORKTREE_DEPS:
        if relative == dependency or dependency in relative.parents:
            return True
    return (
        relative.parts[0] == "platform"
        and (
            "__pycache__" in relative.parts
            or ".ruff_cache" in relative.parts
            or relative.name.endswith(".tsbuildinfo")
        )
    )


def _tree_fingerprint(path: Path) -> str:
    """Bind ignored generated state to a no-follow metadata inventory."""
    try:
        root_info = path.lstat()
    except OSError as exc:
        raise RetentionError("generated path unavailable") from exc
    if root_info.st_uid != EXPECTED_OWNER_UID:
        raise RetentionError("generated path metadata is unsafe")
    device = root_info.st_dev
    mount_points = _mount_points()
    if _absolute_path(path) in mount_points:
        raise RetentionError("generated path contains a mount point")
    digest = hashlib.sha256()
    if stat.S_ISREG(root_info.st_mode):
        digest.update(
            repr(
                (
                    ".",
                    root_info.st_dev,
                    root_info.st_ino,
                    root_info.st_mode,
                    root_info.st_uid,
                    root_info.st_gid,
                    root_info.st_nlink,
                    root_info.st_size,
                    root_info.st_mtime_ns,
                    root_info.st_ctime_ns,
                )
            ).encode("ascii")
        )
        return digest.hexdigest()
    if not stat.S_ISDIR(root_info.st_mode):
        raise RetentionError("generated path metadata is unsafe")
    stack = [path]
    while stack:
        current = stack.pop()
        if _absolute_path(current) in mount_points:
            raise RetentionError("generated path contains a mount point")
        try:
            with os.scandir(current) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            raise RetentionError("generated path changed during inventory") from exc
        for entry in entries:
            child = Path(entry.path)
            relative = child.relative_to(path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise RetentionError("generated path changed during inventory") from exc
            if info.st_uid != EXPECTED_OWNER_UID or info.st_dev != device:
                raise RetentionError("generated path ownership or device is unsafe")
            if _absolute_path(child) in mount_points:
                raise RetentionError("generated path contains a mount point")
            if (len(relative.parts) > 1 and entry.name == ".git") or entry.name.startswith(
                ".env"
            ):
                raise RetentionError("generated path contains protected residual data")
            fields = (
                relative.as_posix(),
                info.st_dev,
                info.st_ino,
                info.st_mode,
                info.st_uid,
                info.st_gid,
                info.st_nlink,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
            digest.update(repr(fields).encode("utf-8", errors="surrogateescape"))
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)
            elif stat.S_ISLNK(info.st_mode):
                digest.update(os.fsencode(os.readlink(child)))
            elif not stat.S_ISREG(info.st_mode):
                raise RetentionError("generated path contains a special file")
    return digest.hexdigest()


def _tracked_env_template_blob(path: Path, expected_head: str) -> str:
    """Require the one reviewed env template to match tree, index and bytes."""
    def stat_record(info: os.stat_result) -> tuple[int, ...]:
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_uid,
            info.st_gid,
            info.st_nlink,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected_head) is None:
        raise RetentionError("tracked env template commit identity is invalid")
    if (
        _commit(expected_head, cwd=path) != expected_head
        or _commit("HEAD", cwd=path) != expected_head
    ):
        raise RetentionError("tracked env template commit identity changed")
    try:
        root_info = path.lstat()
    except OSError as exc:
        raise RetentionError("tracked env template root is unavailable") from exc
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != EXPECTED_OWNER_UID:
        raise RetentionError("tracked env template root metadata is unsafe")
    platform_dir = path / "platform"
    try:
        platform_info = platform_dir.lstat()
    except OSError as exc:
        raise RetentionError("tracked env template parent is unavailable") from exc
    if (
        not stat.S_ISDIR(platform_info.st_mode)
        or platform_info.st_uid != EXPECTED_OWNER_UID
        or platform_info.st_dev != root_info.st_dev
    ):
        raise RetentionError("tracked env template parent metadata is unsafe")

    relative = os.fsencode(TRACKED_ENV_TEMPLATE.as_posix())
    tree_records = _run_git(
        "--literal-pathspecs",
        "ls-tree",
        "-z",
        "--full-tree",
        expected_head,
        "--",
        TRACKED_ENV_TEMPLATE.as_posix(),
        cwd=path,
    ).split(b"\0")
    index_records = _run_git(
        "--literal-pathspecs",
        "ls-files",
        "--stage",
        "-z",
        "--",
        TRACKED_ENV_TEMPLATE.as_posix(),
        cwd=path,
    ).split(b"\0")
    tree_entries = [record for record in tree_records if record]
    index_entries = [record for record in index_records if record]
    if len(tree_entries) != 1 or len(index_entries) != 1:
        raise RetentionError("tracked env template is absent or ambiguous")

    try:
        tree_metadata, tree_path = tree_entries[0].split(b"\t", 1)
        tree_mode, tree_kind, tree_oid = tree_metadata.split(b" ")
        index_metadata, index_path = index_entries[0].split(b"\t", 1)
        index_mode, index_oid, index_stage = index_metadata.split(b" ")
    except ValueError as exc:
        raise RetentionError("tracked env template Git metadata is malformed") from exc
    if (
        tree_path != relative
        or index_path != relative
        or tree_mode != TRACKED_ENV_TEMPLATE_MODE
        or index_mode != TRACKED_ENV_TEMPLATE_MODE
        or tree_kind != b"blob"
        or index_stage != b"0"
        or tree_oid != index_oid
        or re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree_oid) is None
    ):
        raise RetentionError("tracked env template differs from its clean tree entry")

    template = path / TRACKED_ENV_TEMPLATE
    try:
        path_info = template.lstat()
        if (
            not stat.S_ISREG(path_info.st_mode)
            or path_info.st_uid != EXPECTED_OWNER_UID
            or stat.S_IMODE(path_info.st_mode) != 0o644
            or path_info.st_nlink != 1
            or path_info.st_dev != root_info.st_dev
            or path_info.st_size > TRACKED_ENV_TEMPLATE_MAX_BYTES
        ):
            raise RetentionError("tracked env template metadata is unsafe")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        descriptor = os.open(template, flags)
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(opened.st_mode)
                or (opened.st_dev, opened.st_ino)
                != (path_info.st_dev, path_info.st_ino)
                or opened.st_uid != EXPECTED_OWNER_UID
                or stat.S_IMODE(opened.st_mode) != 0o644
                or opened.st_nlink != 1
                or opened.st_dev != root_info.st_dev
                or opened.st_size > TRACKED_ENV_TEMPLATE_MAX_BYTES
            ):
                raise RetentionError("tracked env template changed during validation")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                content = stream.read(TRACKED_ENV_TEMPLATE_MAX_BYTES + 1)
            after = os.fstat(descriptor)
            if (
                len(content) != opened.st_size
                or len(content) > TRACKED_ENV_TEMPLATE_MAX_BYTES
                or (
                    after.st_dev,
                    after.st_ino,
                    after.st_mode,
                    after.st_uid,
                    after.st_nlink,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_ctime_ns,
                )
                != (
                    opened.st_dev,
                    opened.st_ino,
                    opened.st_mode,
                    opened.st_uid,
                    opened.st_nlink,
                    opened.st_size,
                    opened.st_mtime_ns,
                    opened.st_ctime_ns,
                )
            ):
                raise RetentionError("tracked env template changed during validation")
        finally:
            os.close(descriptor)
        current_root = path.lstat()
        current_platform = platform_dir.lstat()
        current = template.lstat()
        if (
            stat_record(current_root) != stat_record(root_info)
            or stat_record(current_platform) != stat_record(platform_info)
            or stat_record(current) != stat_record(opened)
            or current.st_dev != root_info.st_dev
            or current_platform.st_dev != root_info.st_dev
        ):
            raise RetentionError("tracked env template path changed during validation")
    except OSError as exc:
        raise RetentionError("tracked env template is unavailable") from exc

    hashed = _run_git(
        "hash-object", "--no-filters", "--stdin", cwd=path, input_bytes=content
    )
    object_id = hashed.strip()
    if object_id != tree_oid:
        raise RetentionError("tracked env template bytes differ from the bound commit")
    return object_id.decode("ascii")


def _validate_worktree_contents(
    path: Path, *, expected_head: str | None = None
) -> None:
    """Reject secret, nested-repository, external-link and cross-device content."""
    root = path.resolve(strict=True)
    device = path.lstat().st_dev
    mount_points = _mount_points()
    if _absolute_path(path) in mount_points:
        raise RetentionError("worktree contains a mount point")
    stack = [path]
    while stack:
        current = stack.pop()
        if _absolute_path(current) in mount_points:
            raise RetentionError("worktree contains a mount point")
        with os.scandir(current) as iterator:
            entries = list(iterator)
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            child = Path(entry.path)
            relative = child.relative_to(path)
            if info.st_dev != device:
                raise RetentionError("worktree crosses filesystem boundary")
            if _absolute_path(child) in mount_points:
                raise RetentionError("worktree contains a mount point")
            if len(relative.parts) > 1 and entry.name == ".git":
                raise RetentionError("worktree contains protected residual data")
            if entry.name.startswith(".env") and relative != TRACKED_ENV_TEMPLATE:
                raise RetentionError("worktree contains protected residual data")
            if entry.name == ".env.platform.example" and (
                relative != TRACKED_ENV_TEMPLATE or expected_head is None
            ):
                raise RetentionError("worktree contains protected residual data")
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)
            elif stat.S_ISLNK(info.st_mode):
                if not _is_disposable_generated_path(relative):
                    try:
                        resolved = child.resolve(strict=True)
                        resolved.relative_to(root)
                    except (OSError, ValueError) as exc:
                        raise RetentionError("worktree contains an external symlink") from exc
            elif not stat.S_ISREG(info.st_mode):
                raise RetentionError("worktree contains a special file")
    if expected_head is not None:
        _tracked_env_template_blob(path, expected_head)


def _commit(revision: str, *, cwd: Path | None = None) -> str:
    try:
        value = _run_git(
            "rev-parse", "--verify", f"{revision}^{{commit}}", cwd=cwd or MAIN_CHECKOUT
        )
    except RetentionError:
        raise
    commit = value.decode("ascii", errors="strict").strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise RetentionError("git commit identity unavailable")
    return commit


def _is_ancestor(ancestor: str, descendant: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(MAIN_CHECKOUT), "merge-base", "--is-ancestor", ancestor, descendant],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode not in {0, 1}:
        raise RetentionError("git ancestry check failed")
    return result.returncode == 0


def _revalidate_worktree_binding(candidate: Candidate) -> None:
    branch = candidate.worktree_branch
    branch_commit = candidate.worktree_commit
    target_commit = candidate.integration_target_commit
    if (
        branch is None
        or branch_commit is None
        or target_commit is None
        or not _managed_worktree(candidate.path)
        or (candidate.path, branch, False) not in _worktree_records()
        or not _same_common_directory(candidate.path)
        or _commit(f"refs/heads/{branch}") != branch_commit
        or _commit("HEAD", cwd=candidate.path) != branch_commit
        or _commit("refs/remotes/origin/dev") != target_commit
            or not _is_ancestor(branch_commit, target_commit)
    ):
        raise RetentionError("worktree integration identity changed")


def _revalidate_generated_state(
    candidate: Candidate,
    dependencies: tuple[Path, ...],
    *,
    exact: bool = True,
) -> None:
    expected = dict(candidate.worktree_generated_fingerprints)
    if (exact and set(expected) != set(dependencies)) or not set(dependencies).issubset(
        expected
    ):
        raise RetentionError("worktree generated state changed")
    for dependency in dependencies:
        if _tree_fingerprint(candidate.path / dependency) != expected[dependency]:
            raise RetentionError("worktree generated state changed")


def _worktree_candidate(
    path: Path,
    branch: str,
    branch_commit: str,
    target_commit: str,
    dependencies: tuple[Path, ...],
) -> Candidate:
    _validate_worktree_contents(path, expected_head=branch_commit)
    allocated = _tree_allocated_bytes(path)
    return Candidate(
        "linked_worktrees",
        path,
        _identity(path),
        allocated,
        branch,
        branch_commit,
        target_commit,
        tuple(
            (dependency, _tree_fingerprint(path / dependency))
            for dependency in dependencies
        ),
    )


def build_plan(
    now: datetime | None = None,
) -> tuple[list[Candidate], dict[str, int], dict[str, int]]:
    now = now or datetime.now(timezone.utc)
    candidates: list[Candidate] = []
    skipped = {
        "busy": 0,
        "unsafe": 0,
        "dirty_or_unknown_worktrees": 0,
        "locked_worktrees": 0,
        "detached_worktrees": 0,
        "unintegrated_worktrees": 0,
    }
    worktree_counts = {"registered_extra": 0, "unregistered_directories": 0}

    if GIT_DIR.is_dir() and not GIT_DIR.is_symlink():
        cutoff = now.date() - timedelta(days=14)
        for path in GIT_DIR.iterdir():
            match = CODEX_ARTIFACT_RE.fullmatch(path.name)
            if match is None or not path.is_dir() or path.is_symlink():
                continue
            try:
                artifact_date = datetime.strptime(match.group(1), "%Y%m%d").date()
            except ValueError:
                skipped["unsafe"] += 1
                continue
            if artifact_date >= cutoff:
                continue
            try:
                candidate = _candidate("codex_artifacts", path)
            except RetentionError:
                skipped["unsafe"] += 1
                continue
            if candidate is None:
                skipped["unsafe"] += 1
                continue
            if process_references(path):
                skipped["busy"] += 1
            else:
                candidates.append(candidate)

    for path, category in (
        (NPM_ROOT / "_cacache", "npm_cache"),
        (NPM_ROOT / "_npx", "npm_cache"),
        *((CACHE_ROOT / name, "user_cache") for name in CACHE_CHILDREN),
    ):
        try:
            candidate = _candidate(category, path)
        except RetentionError:
            skipped["unsafe"] += 1
            continue
        if candidate is None:
            continue
        process_names = BUSY_PROCESS_NAMES if category == "npm_cache" else None
        if category == "user_cache":
            process_names = CACHE_BUSY_PROCESS_NAMES.get(path.name)
        if process_references(path, process_names):
            skipped["busy"] += 1
        else:
            candidates.append(candidate)

    try:
        vscode_paths = VSCODE_SERVERS.iterdir() if VSCODE_SERVERS.is_dir() else ()
        vscode_entries = tuple(vscode_paths)
    except OSError:
        vscode_entries = ()
        skipped["unsafe"] += 1
    for path in vscode_entries:
        if not VSCODE_SERVER_RE.fullmatch(path.name):
            continue
        try:
            candidate = _candidate("vscode_servers", path)
        except RetentionError:
            skipped["unsafe"] += 1
            continue
        if candidate is None:
            skipped["unsafe"] += 1
            continue
        if process_references(path):
            skipped["busy"] += 1
        else:
            candidates.append(candidate)

    tmp_cutoff = now.timestamp() - 24 * 60 * 60
    if TMP_ROOT.is_dir():
        for path in TMP_ROOT.iterdir():
            if UPLOAD_ORPHAN_RE.fullmatch(path.name):
                try:
                    if _upload_orphan_valid(path, now) and not process_references(path):
                        candidate = _candidate("failed_upload_artifact", path)
                        if candidate is not None:
                            candidates.append(candidate)
                        else:
                            skipped["unsafe"] += 1
                    else:
                        skipped["unsafe"] += 1
                except (OSError, ValueError, json.JSONDecodeError, RetentionError):
                    skipped["unsafe"] += 1
                continue
            if NATIVE_WEBKIT_TMP_RE.fullmatch(path.name) and not path.is_symlink() and path.is_dir():
                try:
                    candidate = _native_webkit_candidate(
                        path, cutoff_ns=int(tmp_cutoff * 1_000_000_000)
                    )
                except (OSError, RetentionError):
                    skipped["unsafe"] += 1
                    continue
                if candidate is None:
                    continue
                if process_references(path):
                    skipped["busy"] += 1
                else:
                    candidates.append(candidate)
                continue
            if not TMP_BUILD_RE.fullmatch(path.name) or path.is_symlink() or not path.is_dir():
                continue
            try:
                if path.stat().st_mtime > tmp_cutoff:
                    continue
                candidate = _candidate("task_temp", path)
            except (OSError, RetentionError):
                skipped["unsafe"] += 1
                continue
            if candidate is None:
                skipped["unsafe"] += 1
            elif process_references(path):
                skipped["busy"] += 1
            else:
                candidates.append(candidate)

    main_real = MAIN_CHECKOUT.resolve(strict=True)
    try:
        integration_target = _commit("refs/remotes/origin/dev")
    except RetentionError:
        integration_target = None
    registered: set[Path] = {main_real}
    for path, branch, locked in _worktree_records():
        try:
            resolved = path.resolve(strict=True)
            if resolved == main_real or not _managed_worktree(path):
                continue
            registered.add(resolved)
            worktree_counts["registered_extra"] += 1
            info = path.lstat()
            if locked:
                skipped["locked_worktrees"] += 1
                continue
            if branch is None:
                skipped["detached_worktrees"] += 1
                continue
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != EXPECTED_OWNER_UID or resolved != path:
                skipped["dirty_or_unknown_worktrees"] += 1
                continue
            if not _same_common_directory(path):
                skipped["dirty_or_unknown_worktrees"] += 1
                continue
            clean, dependencies = _worktree_status(path)
            if not clean:
                skipped["dirty_or_unknown_worktrees"] += 1
                continue
            if integration_target is None:
                skipped["unintegrated_worktrees"] += 1
                continue
            branch_commit = _commit(f"refs/heads/{branch}")
            if branch_commit != _commit("HEAD", cwd=path) or not _is_ancestor(
                branch_commit, integration_target
            ):
                skipped["unintegrated_worktrees"] += 1
                continue
            if process_references(path):
                skipped["busy"] += 1
                continue
            candidate = _worktree_candidate(
                path, branch, branch_commit, integration_target, dependencies
            )
        except (OSError, RetentionError):
            skipped["unsafe"] += 1
            continue
        candidates.append(candidate)

    for parent, pattern in WORKTREE_SCAN_ROOTS:
        if not parent.is_dir() or parent.is_symlink():
            continue
        for child in parent.iterdir():
            if (
                not child.is_dir()
                or child.is_symlink()
                or (
                    pattern == "linked-worktrees"
                    and not _managed_worktree(child)
                )
                or (
                    pattern not in {None, "linked-worktrees"}
                    and not child.name.startswith(pattern)
                )
            ):
                continue
            try:
                resolved = child.resolve(strict=True)
            except OSError:
                continue
            if resolved not in registered:
                worktree_counts["unregistered_directories"] += 1

    return candidates, skipped, worktree_counts


def _revalidate(candidate: Candidate) -> None:
    if candidate.category == "native_webkit":
        _revalidate_native_webkit(candidate)
        return
    try:
        if candidate.path.is_symlink() or _identity(candidate.path) != candidate.identity:
            raise RetentionError("candidate identity changed")
        if _tree_allocated_bytes(candidate.path) < 0:
            raise RetentionError("candidate tree validation failed")
    except OSError as exc:
        raise RetentionError("candidate changed before deletion") from exc
    process_names: set[str] | None = None
    if candidate.category == "npm_cache":
        process_names = BUSY_PROCESS_NAMES
    elif candidate.category == "user_cache":
        process_names = CACHE_BUSY_PROCESS_NAMES.get(candidate.path.name)
    if process_references(candidate.path, process_names):
        raise RetentionError("candidate became busy")
    if candidate.category == "failed_upload_artifact" and not _upload_orphan_valid(
        candidate.path, datetime.now(timezone.utc)
    ):
        raise RetentionError("upload artifact changed before removal")


def _remove_candidate(candidate: Candidate) -> int:
    if candidate.category == "native_webkit":
        return _remove_native_webkit(candidate)
    _revalidate(candidate)
    if candidate.category == "linked_worktrees":
        _revalidate_worktree_binding(candidate)
        clean, deps = _worktree_status(candidate.path)
        if not clean:
            raise RetentionError("worktree changed before removal")
        _validate_worktree_contents(
            candidate.path, expected_head=candidate.worktree_commit
        )
        _revalidate_generated_state(candidate, deps)
        expected_fingerprints = dict(candidate.worktree_generated_fingerprints)
        for dependency in deps:
            path = candidate.path / dependency
            if path.exists() or path.is_symlink():
                info = path.lstat()
                if info.st_uid != EXPECTED_OWNER_UID:
                    raise RetentionError("worktree dependency metadata is unsafe")
                _revalidate_generated_state(candidate, (dependency,), exact=False)
                if stat.S_ISDIR(info.st_mode):
                    dependency_candidate = _candidate("worktree_dependency", path)
                    if dependency_candidate is None:
                        raise RetentionError("worktree dependency metadata is unsafe")
                    _revalidate(dependency_candidate)
                    if _tree_fingerprint(path) != expected_fingerprints[dependency]:
                        raise RetentionError("worktree generated state changed")
                    shutil.rmtree(path)
                elif stat.S_ISREG(info.st_mode):
                    if _tree_fingerprint(path) != expected_fingerprints[dependency]:
                        raise RetentionError("worktree generated state changed")
                    path.unlink()
                else:
                    raise RetentionError("worktree dependency metadata is unsafe")
        _revalidate_worktree_binding(candidate)
        _run_git("worktree", "remove", str(candidate.path), cwd=MAIN_CHECKOUT)
        return candidate.allocated_bytes
    shutil.rmtree(candidate.path)
    return candidate.allocated_bytes


def run(apply: bool) -> dict[str, object]:
    if os.geteuid() != 0:
        raise RetentionError("root_required")
    try:
        descriptor = os.open(
            LOCK_PATH,
            os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise RetentionError("lock_unavailable") from exc
    lock_info = os.fstat(descriptor)
    if (
        not stat.S_ISREG(lock_info.st_mode)
        or lock_info.st_uid != EXPECTED_OWNER_UID
        or lock_info.st_nlink != 1
        or stat.S_IMODE(lock_info.st_mode) != 0o600
    ):
        os.close(descriptor)
        raise RetentionError("lock_metadata_unsafe")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(descriptor)
        raise RetentionError("lock_busy") from exc
    try:
        candidates, skipped, worktree_counts = build_plan()
        counts: dict[str, int] = {}
        reclaimable = 0
        for candidate in candidates:
            counts[candidate.category] = counts.get(candidate.category, 0) + 1
            reclaimable += candidate.allocated_bytes
        report: dict[str, object] = {
            "mode": "apply" if apply else "preview",
            "status": "passed",
            "candidate_counts": counts,
            "skipped": skipped,
            "worktrees": {
                **worktree_counts,
                "eligible": counts.get("linked_worktrees", 0),
                "removed": 0,
            },
            "reclaimable_bytes": reclaimable,
            "removed_counts": {},
            "removed_bytes": 0,
        }
        if any(skipped.values()) or worktree_counts["unregistered_directories"]:
            report["status"] = "completed_with_skips"
        if not apply:
            return report
        removed_counts: dict[str, int] = {}
        removed_bytes = 0
        for candidate in candidates:
            removed_bytes += _remove_candidate(candidate)
            removed_counts[candidate.category] = removed_counts.get(candidate.category, 0) + 1
        report["removed_counts"] = removed_counts
        report["removed_bytes"] = removed_bytes
        report["reclaimable_bytes"] = removed_bytes
        report["worktrees"]["removed"] = removed_counts.get("linked_worktrees", 0)
        return report
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete reviewed allowlisted candidates")
    args = parser.parse_args(argv)
    try:
        report = run(args.apply)
    except RetentionError as exc:
        print(json.dumps({"status": "failed", "reason": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
