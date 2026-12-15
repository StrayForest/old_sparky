#!/usr/bin/env python3
"""Run one command with private task scratch and remove it when the command ends."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import ctypes
import errno
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from typing import Iterable


TMP_ROOT = Path("/tmp")
AT_FDCWD = -100
RENAME_NOREPLACE = 1
EXIT_CLEANUP_REFUSED = 125


class ScratchRefused(RuntimeError):
    """The task scratch is no longer safe to remove."""


class TaskInterrupted(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum


@dataclass(frozen=True)
class EntryIdentity:
    relative: str
    device: int
    inode: int
    owner: int
    mode: int
    links: int
    size: int
    mtime_ns: int
    ctime_ns: int
    link_target: str | None = None


def _validate_tmp_root() -> None:
    try:
        info = TMP_ROOT.lstat()
    except OSError as exc:
        raise ScratchRefused("temporary root is unavailable") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or not info.st_mode & stat.S_ISVTX
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) != stat.S_IWGRP | stat.S_IWOTH
    ):
        raise ScratchRefused("temporary root metadata is unsafe")


def _identity(path: Path) -> tuple[int, int, int, int]:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ScratchRefused("task scratch root is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ScratchRefused("task scratch root is not a real directory")
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ScratchRefused("task scratch root ownership or mode changed")
    return (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))


def _scan_tree(root: Path) -> tuple[EntryIdentity, ...]:
    root_identity = _identity(root)
    root_device = root_identity[0]
    mountpoints = _mountpoints()
    if str(root.absolute()) in mountpoints or os.path.ismount(root):
        raise ScratchRefused("task scratch root is mounted")
    entries: list[EntryIdentity] = []

    def visit(directory: Path, relative: str) -> None:
        try:
            with os.scandir(directory) as scan:
                children = sorted(scan, key=lambda item: item.name)
        except OSError as exc:
            raise ScratchRefused("task scratch inventory is incomplete") from exc
        for child in children:
            path = Path(child.path)
            child_relative = f"{relative}/{child.name}" if relative else child.name
            try:
                info = child.stat(follow_symlinks=False)
            except OSError as exc:
                raise ScratchRefused("task scratch changed during inventory") from exc
            if info.st_dev != root_device or info.st_uid != os.geteuid():
                raise ScratchRefused("task scratch contains a shared or linked path")
            if child.name.startswith(".env"):
                raise ScratchRefused("task scratch contains a retained environment file")
            if child.name == ".git":
                raise ScratchRefused("task scratch contains Git metadata")
            if stat.S_ISLNK(info.st_mode):
                kind = "symlink"
                link_target = os.readlink(path)
            elif os.path.abspath(path) in mountpoints or os.path.ismount(path):
                raise ScratchRefused("task scratch contains a mounted path")
            elif stat.S_ISDIR(info.st_mode):
                kind = "directory"
                visit(path, child_relative)
            elif stat.S_ISREG(info.st_mode):
                kind = "file"
                if info.st_nlink != 1:
                    raise ScratchRefused("task scratch contains a shared file")
            else:
                raise ScratchRefused("task scratch contains a special file")
            if not stat.S_ISLNK(info.st_mode) and info.st_nlink != 1 and not stat.S_ISDIR(info.st_mode):
                raise ScratchRefused("task scratch contains a shared file")
            entries.append(
                EntryIdentity(
                    relative=f"{kind}:{child_relative}",
                    device=info.st_dev,
                    inode=info.st_ino,
                    owner=info.st_uid,
                    mode=stat.S_IMODE(info.st_mode),
                    links=info.st_nlink,
                    size=info.st_size,
                    mtime_ns=info.st_mtime_ns,
                    ctime_ns=info.st_ctime_ns,
                    link_target=link_target if stat.S_ISLNK(info.st_mode) else None,
                )
            )

    visit(root, "")
    return tuple(entries)


def _mountpoints() -> set[str]:
    try:
        content = Path("/proc/self/mountinfo").read_text(encoding="ascii")
    except OSError as exc:
        raise ScratchRefused("mount inventory is unavailable") from exc

    return _parse_mountpoints(content)


def _parse_mountpoints(content: str) -> set[str]:
    def unescape(value: str) -> str:
        for encoded, decoded in (("\\040", " "), ("\\011", "\t"), ("\\012", "\n"), ("\\134", "\\")):
            value = value.replace(encoded, decoded)
        return value

    try:
        return {os.path.abspath(unescape(line.split()[4])) for line in content.splitlines()}
    except (IndexError, ValueError) as exc:
        raise ScratchRefused("mount inventory is malformed") from exc


def _process_references(root: Path, *, proc_root: Path = Path("/proc")) -> bool:
    target = str(root)
    try:
        pids = os.listdir(proc_root)
    except OSError as exc:
        raise ScratchRefused("process inventory is unavailable") from exc

    def matches(value: str) -> bool:
        value = value.removesuffix(" (deleted)")
        return value == target or value.startswith(target + os.sep)

    for pid in pids:
        if not pid.isdecimal() or int(pid) == os.getpid():
            continue
        process = proc_root / pid
        try:
            status = (process / "status").read_text(encoding="ascii")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ScratchRefused("process owner inventory is incomplete") from exc
        process_uids: tuple[int, ...] | None = None
        for line in status.splitlines():
            if line.startswith("Uid:"):
                try:
                    process_uids = tuple(int(value) for value in line.split()[1:])
                except (ValueError, IndexError) as exc:
                    raise ScratchRefused("process owner inventory is malformed") from exc
                break
        if process_uids is None or len(process_uids) != 4:
            raise ScratchRefused("process owner inventory is incomplete")
        # A private 0700 root is accessible to its owner. For an unprivileged
        # caller, check every Linux credential slot so real/effective/saved/fs
        # UID changes do not hide an owner process. Root can inspect every UID.
        if os.geteuid() != 0 and os.geteuid() not in process_uids:
            continue
        for name in ("cwd", "exe", "root"):
            try:
                if matches(os.readlink(process / name)):
                    return True
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ScratchRefused("process reference inventory is incomplete") from exc
        try:
            descriptors = list((process / "fd").iterdir())
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ScratchRefused("process descriptor inventory is incomplete") from exc
        for descriptor in descriptors:
            try:
                if matches(os.readlink(descriptor)):
                    return True
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ScratchRefused("process descriptor inventory is incomplete") from exc
        try:
            maps = (process / "maps").read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ScratchRefused("process mapping inventory is incomplete") from exc
        if any(matches(part) for line in maps.splitlines() if (part := line.split(" ")[-1]).startswith("/")):
            return True
    return False


def _snapshot(root: Path) -> tuple[EntryIdentity, ...]:
    _identity(root)
    return _scan_tree(root)


def _rename_noreplace(source: Path, destination: Path) -> None:
    try:
        function = ctypes.CDLL(None, use_errno=True).renameat2
    except (AttributeError, OSError) as exc:
        raise ScratchRefused("atomic cleanup quarantine is unavailable") from exc
    function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    function.restype = ctypes.c_int
    result = function(
        AT_FDCWD,
        os.fsencode(source),
        AT_FDCWD,
        os.fsencode(destination),
        RENAME_NOREPLACE,
    )
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise ScratchRefused("cleanup quarantine already exists")
        raise ScratchRefused("task scratch could not be quarantined")


def cleanup_task_root(root: Path, expected_identity: tuple[int, int, int, int]) -> None:
    """Remove one unchanged, idle root created by this module."""
    root = root.absolute()
    if _identity(root) != expected_identity:
        raise ScratchRefused("task scratch root identity changed")
    if _process_references(root):
        raise ScratchRefused("task scratch still has active consumers")
    before = _snapshot(root)
    quarantine = root.with_name(f"{root.name}.cleanup")
    _rename_noreplace(root, quarantine)
    try:
        if _identity(quarantine) != expected_identity:
            raise ScratchRefused("task scratch identity changed during quarantine")
        if _process_references(quarantine):
            raise ScratchRefused("task scratch gained an active consumer")
        if _snapshot(quarantine) != before:
            raise ScratchRefused("task scratch changed during quarantine")
        shutil.rmtree(quarantine)
    except BaseException:
        if not root.exists() and quarantine.exists():
            try:
                _rename_noreplace(quarantine, root)
            except ScratchRefused:
                pass
        raise


def _new_task_root() -> tuple[Path, tuple[int, int, int, int]]:
    _validate_tmp_root()
    path = Path(tempfile.mkdtemp(prefix="oldsparky-task-", dir=TMP_ROOT))
    identity = _identity(path)
    return path, identity


def _command_environment(root: Path, *, isolate_caches: bool, isolate_playwright: bool) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "TASK_OUTPUT_DIR": str(root),
            "OLDSPARKY_TASK_SCRATCH": str(root),
            "TMPDIR": str(root),
            "TMP": str(root),
            "TEMP": str(root),
        }
    )
    if isolate_caches:
        environment.update(
            {
                "XDG_CACHE_HOME": str(root / "xdg-cache"),
                "npm_config_cache": str(root / "npm-cache"),
                "PIP_CACHE_DIR": str(root / "pip-cache"),
                "PYTHONPYCACHEPREFIX": str(root / "python-bytecode"),
            }
        )
    if isolate_playwright:
        environment["PLAYWRIGHT_BROWSERS_PATH"] = str(root / "playwright-browsers")
    return environment


def run_command(
    command: list[str], *, isolate_caches: bool = False, isolate_playwright: bool = False
) -> int:
    if not command:
        raise ScratchRefused("a command is required after --")
    root, identity = _new_task_root()
    process: subprocess.Popen[bytes] | None = None
    received_signal: int | None = None
    previous_handlers: dict[int, object] = {}

    def stop_child(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        raise TaskInterrupted(signum)

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            previous_handlers[signum] = signal.signal(signum, stop_child)
        process = subprocess.Popen(
            command,
            env=_command_environment(
                root,
                isolate_caches=isolate_caches,
                isolate_playwright=isolate_playwright,
            ),
            start_new_session=True,
        )
        if received_signal is not None:
            stop_child(received_signal, None)
        status = process.wait()
    except TaskInterrupted as exc:
        status = 128 + exc.signum
    except OSError as exc:
        print(f"task scratch command could not start: {exc.strerror}", file=sys.stderr)
        status = EXIT_CLEANUP_REFUSED
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        try:
            cleanup_task_root(root, identity)
        except ScratchRefused as exc:
            print(f"task scratch cleanup refused: {exc}; retained at {root}", file=sys.stderr)
            if "status" not in locals() or status == 0:
                status = EXIT_CLEANUP_REFUSED

    if received_signal is not None:
        return 128 + received_signal
    if process is not None and status < 0:
        return 128 + -status
    return status


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--isolate-caches",
        action="store_true",
        help="put XDG, npm, pip and Python bytecode caches in task scratch",
    )
    parser.add_argument(
        "--isolate-playwright-browsers",
        action="store_true",
        help="install Playwright browser binaries in task scratch (may require downloads)",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="child command after --")
    args = parser.parse_args(argv)
    command = list(args.command)
    if command and command[0] == "--":
        command.pop(0)
    try:
        return run_command(
            command,
            isolate_caches=args.isolate_caches,
            isolate_playwright=args.isolate_playwright_browsers,
        )
    except ScratchRefused as exc:
        print(f"task scratch setup refused: {exc}", file=sys.stderr)
        return EXIT_CLEANUP_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
