"""No-follow filesystem inventory for the explicit private clone closeout."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import stat

from tools import platform_operator_storage_retention as retention
from tools import platform_task_scratch as scratch
from tools.platform_task_worktree_closeout import CloseoutRefused


@dataclass(frozen=True)
class Inventory:
    root: tuple[int, ...]
    entries: dict[Path, tuple[int, ...]]

    def digest(self) -> str:
        digest = hashlib.sha256(repr(self.root).encode())
        for path, identity in sorted(self.entries.items()):
            digest.update(repr((str(path), identity)).encode("utf-8", "surrogateescape"))
        return digest.hexdigest()


def _signature(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
        info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


def _directory(path: Path | str, parent: int | None = None) -> int:
    return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def inventory(path: Path, device: int) -> Inventory:
    """Include every descendant, including Git metadata and ignored outputs."""
    mounts = scratch._mountpoints()
    if not mounts or str(path) in mounts or os.path.ismount(path):
        raise CloseoutRefused("mount inventory is unavailable or checkout is mounted")
    entries: dict[Path, tuple[int, ...]] = {}

    def visit(fd: int, relative: Path) -> None:
        before = os.fstat(fd)
        if before.st_dev != device or before.st_uid != os.geteuid():
            raise CloseoutRefused("checkout directory has an unexpected device or owner")
        for name in os.listdir(fd):
            child = relative / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (
                info.st_dev != device or info.st_uid != os.geteuid()
                or str(path / child) in mounts
                or (name.startswith(".env") and child != retention.TRACKED_ENV_TEMPLATE)
                or (name == ".git" and relative.parts)
            ):
                raise CloseoutRefused("protected, mounted or foreign checkout content")
            entries[child] = _signature(info)
            if stat.S_ISDIR(info.st_mode):
                nested = _directory(name, fd)
                try:
                    if _signature(os.fstat(nested)) != entries[child]:
                        raise CloseoutRefused("directory changed during inventory")
                    visit(nested, child)
                finally:
                    os.close(nested)
            elif info.st_nlink != 1:
                raise CloseoutRefused("checkout contains a hard link")
            elif stat.S_ISLNK(info.st_mode):
                # Venv interpreters and package-manager shims are leaf links.
                generated = retention._generated_worktree_root(child, path)
                if generated is None or generated == child:
                    raise CloseoutRefused("checkout contains an unsafe symlink")
            elif not stat.S_ISREG(info.st_mode):
                raise CloseoutRefused("checkout contains a special file")
        if _signature(os.fstat(fd)) != _signature(before):
            raise CloseoutRefused("directory changed during inventory")

    root = _directory(path)
    try:
        identity = _signature(os.fstat(root))
        visit(root, Path("."))
        if _signature(path.lstat()) != identity:
            raise CloseoutRefused("checkout changed during inventory")
        return Inventory(identity, entries)
    finally:
        os.close(root)


def remove_inventory(path: Path, bound: Inventory) -> None:
    """Unlink only inventory members relative to verified directory handles."""
    children: dict[Path, list[Path]] = {}
    for member in bound.entries:
        children.setdefault(member.parent, []).append(member)

    def remove(parent: int, name: str, relative: Path, identity: tuple[int, ...]) -> None:
        fd = _directory(name, parent)
        try:
            expected = children.get(relative, [])
            if (
                _signature(os.fstat(fd)) != identity
                or {item.name for item in expected} != set(os.listdir(fd))
            ):
                raise CloseoutRefused("quarantined directory changed before removal")
            for item in expected:
                entry = bound.entries[item]
                current = os.stat(item.name, dir_fd=fd, follow_symlinks=False)
                if _signature(current) != entry:
                    raise CloseoutRefused("quarantined member changed before removal")
                if stat.S_ISDIR(current.st_mode):
                    remove(fd, item.name, item, entry)
                else:
                    os.unlink(item.name, dir_fd=fd)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(current, os.fstat(fd)):
                raise CloseoutRefused("quarantined directory was replaced")
            os.rmdir(name, dir_fd=parent)
        finally:
            os.close(fd)

    parent = _directory(path.parent)
    try:
        remove(parent, path.name, Path("."), bound.root)
    finally:
        os.close(parent)
