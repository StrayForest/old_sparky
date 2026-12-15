#!/usr/bin/env python3
"""Safely remove one completed, published agent worktree and keep its branch."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import subprocess
import sys
from urllib.parse import urlsplit

from tools import platform_operator_storage_retention as retention


CODEX_WORKTREE_ROOT = Path("/root/.codex/worktrees")


class CloseoutRefused(RuntimeError):
    """The requested worktree is not safe to close."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str
    head: str
    generated: tuple[Path, ...]
    identity: tuple[int, int, int, int]


def _origin_matches_repository(checkout: Path) -> bool:
    """Require the single configured fetch remote to be this GitHub project."""
    try:
        output = retention._run_git(
            "remote", "get-url", "--all", "origin", cwd=checkout
        ).decode("utf-8", errors="strict")
    except (OSError, UnicodeError, retention.RetentionError):
        return False
    urls = output.splitlines()
    return len(urls) == 1 and _is_canonical_repository_url(urls[0])


def _is_canonical_repository_url(url: str) -> bool:
    if url.startswith("git@github.com:"):
        host = "github.com"
        path = url.removeprefix("git@github.com:")
        username = "git"
        query = fragment = ""
    else:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return False
        host = parsed.hostname or ""
        path = parsed.path.lstrip("/")
        username = parsed.username or ""
        query = parsed.query
        fragment = parsed.fragment
        if port is not None:
            return False
        if parsed.scheme not in {"https", "ssh"}:
            return False
        if parsed.scheme == "https" and (
            parsed.username is not None or parsed.password is not None
        ):
            return False
        if parsed.scheme == "ssh" and (
            username != "git" or parsed.password is not None
        ):
            return False
    return (
        host.lower() == "github.com"
        and path.removesuffix(".git") == "StrayForest/old_sparky"
        and not query
        and not fragment
    )


def _managed_task_worktree(path: Path) -> bool:
    """Accept operator-managed roots plus the standard Codex repo subfolder."""
    if retention._managed_worktree(path):
        return True
    task_root = path.parent
    worktree_root = path.parent.parent
    if path.name != "old_sparky" or worktree_root != CODEX_WORKTREE_ROOT:
        return False
    try:
        root_info = worktree_root.lstat()
        task_info = task_root.lstat()
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or not stat.S_ISDIR(task_info.st_mode)
            or root_info.st_uid != retention.EXPECTED_OWNER_UID
            or task_info.st_uid != retention.EXPECTED_OWNER_UID
            or root_info.st_dev != task_info.st_dev
            or os.path.ismount(worktree_root)
            or os.path.ismount(task_root)
            or str(worktree_root) in retention._mount_points()
            or str(task_root) in retention._mount_points()
        ):
            return False
    except (OSError, retention.RetentionError):
        return False
    return True


def _published_head(checkout: Path, branch: str) -> str:
    ref = f"refs/heads/{branch}"
    if not _origin_matches_repository(checkout):
        raise CloseoutRefused("origin is not the canonical repository remote")
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "ls-remote",
                "--exit-code",
                "origin",
                ref,
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CloseoutRefused("published branch could not be verified") from exc
    rows = result.stdout.splitlines()
    if len(rows) != 1:
        raise CloseoutRefused("published branch identity is ambiguous")
    fields = rows[0].split()
    if len(fields) != 2 or fields[1] != ref or len(fields[0]) not in {40, 64}:
        raise CloseoutRefused("published branch identity is malformed")
    if any(character not in "0123456789abcdef" for character in fields[0]):
        raise CloseoutRefused("published branch identity is malformed")
    return fields[0]


def inspect_worktree(
    *, checkout: Path, path: Path, branch: str, expected_head: str
) -> Worktree:
    """Bind one exact registered worktree to its live published branch."""
    if len(expected_head) not in {40, 64} or any(
        character not in "0123456789abcdef" for character in expected_head
    ):
        raise CloseoutRefused("expected commit identity is malformed")
    checkout = checkout.resolve(strict=True)
    if not path.is_absolute():
        raise CloseoutRefused("worktree path must be absolute")
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise CloseoutRefused("worktree path is unavailable") from exc
    if (
        resolved != path
        or resolved == checkout
        or not _managed_task_worktree(path)
    ):
        raise CloseoutRefused("worktree path is outside the managed task roots")

    try:
        if not retention._same_common_directory(path):
            raise CloseoutRefused("worktree does not share the selected checkout")
        records = [record for record in retention._worktree_records() if record[0] == path]
        if len(records) != 1:
            raise CloseoutRefused("worktree is not uniquely registered")
        _, attached_branch, locked = records[0]
        if locked:
            raise CloseoutRefused("worktree is locked; its owner must close it")
        if attached_branch != branch:
            raise CloseoutRefused("attached branch does not match the requested branch")
        root_info = path.lstat()
        if not retention.stat.S_ISDIR(root_info.st_mode):
            raise CloseoutRefused("worktree root is not a directory")
        if root_info.st_uid != retention.EXPECTED_OWNER_UID:
            raise CloseoutRefused("worktree owner does not match the task owner")
        if not _managed_task_worktree(path):
            raise CloseoutRefused("worktree path is outside the managed task roots")
        retention._run_git("check-ref-format", f"refs/heads/{branch}", cwd=checkout)
        head = retention._commit("HEAD", cwd=path)
        local_head = retention._commit(f"refs/heads/{branch}", cwd=checkout)
        if head != expected_head or local_head != expected_head:
            raise CloseoutRefused("worktree, local branch and expected commit differ")
        if _published_head(checkout, branch) != expected_head:
            raise CloseoutRefused("published branch does not point at the expected commit")
        clean, generated = retention._worktree_status(path)
        if not clean:
            raise CloseoutRefused("worktree has dirty, untracked or unknown ignored data")
        retention._tree_allocated_bytes(
            path, owner_uid=retention.EXPECTED_OWNER_UID
        )
        retention._validate_worktree_contents(path, expected_head=head)
        if retention.process_references(path):
            raise CloseoutRefused("worktree still has active process references")
    except retention.RetentionError as exc:
        raise CloseoutRefused("worktree safety checks could not be completed") from exc
    except OSError as exc:
        raise CloseoutRefused("worktree path changed during safety checks") from exc

    return Worktree(
        path=path,
        branch=branch,
        head=head,
        generated=generated,
        identity=retention._identity(path),
    )


def closeout(
    *, checkout: Path, path: Path, branch: str, expected_head: str, apply: bool
) -> str:
    """Preview or close one exact worktree without deleting its branch."""
    first = inspect_worktree(
        checkout=checkout, path=path, branch=branch, expected_head=expected_head
    )
    if not apply:
        return f"preview: worktree is eligible; branch {branch} remains at {first.head}"

    # Rebind after the operator's preview. Any lock, content, process, or
    # publication change between preview and apply stops the closeout.
    bound = inspect_worktree(
        checkout=checkout, path=path, branch=branch, expected_head=expected_head
    )
    fingerprints = {
        relative: retention._tree_fingerprint(path / relative)
        for relative in bound.generated
    }

    final = inspect_worktree(
        checkout=checkout, path=path, branch=branch, expected_head=expected_head
    )
    if dict(fingerprints) != {
        relative: retention._tree_fingerprint(path / relative)
        for relative in final.generated
    }:
        raise CloseoutRefused("generated output changed during closeout")
    if retention._identity(path) != final.identity:
        raise CloseoutRefused("worktree identity changed before removal")
    try:
        retention._run_git("worktree", "remove", str(path), cwd=checkout)
    except retention.RetentionError as exc:
        raise CloseoutRefused("native worktree removal refused the path") from exc
    if path.exists() or path.is_symlink():
        raise CloseoutRefused("worktree path remains after removal")
    if retention._commit(f"refs/heads/{branch}", cwd=checkout) != final.head:
        raise CloseoutRefused("local branch changed during closeout")
    return f"closed: worktree removed; branch {branch} remains at {final.head}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--path", type=Path, required=True, help="exact absolute worktree path"
    )
    parser.add_argument(
        "--branch", required=True, help="exact attached local branch name"
    )
    parser.add_argument(
        "--head", required=True, help="expected 40- or 64-digit commit SHA"
    )
    parser.add_argument(
        "--apply", action="store_true", help="remove the exact eligible worktree"
    )
    args = parser.parse_args(argv)
    if len(args.head) not in {40, 64} or any(
        character not in "0123456789abcdef" for character in args.head
    ):
        parser.error("--head must be a lowercase Git commit SHA")
    if os.geteuid() != 0:
        print(
            "refused: root is required for complete shared-host process checks",
            file=sys.stderr,
        )
        return 2
    try:
        print(
            closeout(
                checkout=retention.MAIN_CHECKOUT,
                path=args.path,
                branch=args.branch,
                expected_head=args.head,
                apply=args.apply,
            )
        )
    except CloseoutRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
