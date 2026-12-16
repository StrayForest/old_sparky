#!/usr/bin/env python3
"""Bind reviewed local Git publication to a clean SHA and read-only host probe.

This trusted helper never imports or executes files from the candidate commit.
GitHub Security/build and production runtime workflows remain the test authority.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import time
from typing import Any, Sequence


REPOSITORY = "StrayForest/old_sparky"
INSTALL_NAME = "oldsparky-release-prepush"
EVIDENCE_NAME = "oldsparky-release-prepush-evidence"
TICKET_DIR = "publish-tickets"
GUARD_NAME = "platform_release_test_pre_push_guard.py"
HOOK_NAME = "platform_release_test_pre_push_hook.py"
PREMERGE_NAME = "platform_release_premerge.py"
PROBE_NAME = "platform_release_premerge_compatibility.py"
TRUSTED_FILES = (
    "platform_host_tools_candidate.py",
    "platform_host_tools_bundle.py",
    "platform_ci_classifier.py",
    "platform_workflow_provenance.py",
)
INSTALL_FILES = frozenset(
    {
        GUARD_NAME,
        HOOK_NAME,
        PREMERGE_NAME,
        PROBE_NAME,
        "pre-push",
        *(f"trusted/platform/tools/{name}" for name in TRUSTED_FILES),
    }
)
TICKET_TTL_SECONDS = 300
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
TICKET_RE = re.compile(r"[0-9a-f]{32}\Z")
BRANCH_RE = re.compile(r"refs/heads/[A-Za-z0-9._/-]+\Z")
CANONICAL_REMOTES = frozenset(
    {
        "https://github.com/StrayForest/old_sparky",
        "https://github.com/StrayForest/old_sparky.git",
        "git@github.com:StrayForest/old_sparky",
        "git@github.com:StrayForest/old_sparky.git",
        "ssh://git@github.com/StrayForest/old_sparky",
        "ssh://git@github.com/StrayForest/old_sparky.git",
    }
)
RELEASE_PREFIXES = (".github/workflows/", "platform/")
RELEASE_FILES = frozenset({"AGENTS.md"})


class GuardError(RuntimeError):
    """The trusted source or publication binding is not exact."""


def _environment() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": "/root",
        "LANG": "C",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }


def _git(repo: Path, *args: str, allow_failure: bool = False) -> bytes:
    result = subprocess.run(
        [
            "/usr/bin/git", "-C", str(repo),
            "-c", "core.fsmonitor=false",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.attributesFile=/dev/null",
            "--no-replace-objects", *args,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    if result.returncode != 0 and not allow_failure:
        raise GuardError("Git source metadata is unavailable")
    return result.stdout if result.returncode == 0 else b""


def _text(repo: Path, *args: str) -> str:
    try:
        return _git(repo, *args).decode("utf-8", "strict").strip()
    except UnicodeError as exc:
        raise GuardError("Git source metadata is malformed") from exc


def _validate_git_configuration(repo: Path) -> None:
    git_dir = Path(_text(repo, "rev-parse", "--absolute-git-dir"))
    common_dir = Path(_text(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    config_paths = {
        git_dir / "config",
        common_dir / "config",
        git_dir / "config.worktree",
        common_dir / "config.worktree",
    }
    forbidden_exact = {
        "core.fsmonitor",
        "core.hookspath",
        "core.sshcommand",
        "credential.helper",
    }
    for path in config_paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_size > 1_000_000
        ):
            raise GuardError("local Git configuration metadata is unsafe")
        result = subprocess.run(
            [
                "/usr/bin/git", "config", "--file", str(path),
                "--no-includes", "--null", "--name-only", "--list",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            close_fds=True,
            env=_environment(),
        )
        if result.returncode != 0 or len(result.stdout) > 65536:
            raise GuardError("local Git configuration cannot be parsed safely")
        try:
            keys = [item.decode("ascii", "strict").lower() for item in result.stdout.split(b"\0") if item]
        except UnicodeError as exc:
            raise GuardError("local Git configuration keys are malformed") from exc
        if any(
            key.startswith(("filter.", "include.", "includeif."))
            or key in forbidden_exact
            or (key.startswith("diff.") and key.endswith((".textconv", ".command")))
            for key in keys
        ):
            raise GuardError("local Git configuration contains an executable extension")

    hook_path = subprocess.run(
        [
            "/usr/bin/git", "-C", str(repo),
            "-c", "core.fsmonitor=false",
            "-c", "core.attributesFile=/dev/null",
            "--no-replace-objects",
            "config", "--null", "--get-all", "core.hooksPath",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    if hook_path.returncode not in {0, 1} or len(hook_path.stdout) > 65536:
        raise GuardError("effective Git hook configuration cannot be checked")
    if hook_path.stdout:
        raise GuardError("custom Git hook path is not supported")


def _common_dir(repo: Path) -> Path:
    common = Path(_text(repo, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    try:
        info = common.lstat()
    except OSError as exc:
        raise GuardError("shared Git metadata is unavailable") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) & 0o022
    ):
        raise GuardError("shared Git metadata is not root-owned and protected")
    return common


def _repo_identity(repo: Path) -> tuple[Path, Path, str]:
    resolved = repo.resolve(strict=True)
    top = Path(_text(resolved, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if top != resolved:
        raise GuardError("repository root does not match the worktree")
    remote = _text(resolved, "remote", "get-url", "origin")
    push_urls = _text(resolved, "remote", "get-url", "--push", "--all", "origin").splitlines()
    if remote not in CANONICAL_REMOTES or push_urls != [remote]:
        raise GuardError("origin is not the canonical repository")
    common = _common_dir(resolved)
    return resolved, common, remote


def _assert_installed_guard(common_dir: Path) -> str:
    install_dir = common_dir / INSTALL_NAME
    expected = install_dir / GUARD_NAME
    current = Path(__file__).resolve(strict=True)
    if current != expected:
        raise GuardError("publication CLI is not the installed trusted helper")
    try:
        install_info = install_dir.lstat()
        hooks_dir = common_dir / "hooks"
        hooks_info = hooks_dir.lstat()
        manifest_path = install_dir / "manifest.json"
        manifest_info = manifest_path.lstat()
        manifest_raw = manifest_path.read_bytes()
        manifest = json.loads(manifest_raw.decode("ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("installed publication helper manifest is unavailable") from exc
    if (
        stat.S_ISLNK(install_info.st_mode)
        or not stat.S_ISDIR(install_info.st_mode)
        or install_info.st_uid != 0
        or install_info.st_gid != 0
        or stat.S_IMODE(install_info.st_mode) != 0o700
        or stat.S_ISLNK(hooks_info.st_mode)
        or not stat.S_ISDIR(hooks_info.st_mode)
        or hooks_info.st_uid != 0
        or hooks_info.st_gid != 0
        or stat.S_IMODE(hooks_info.st_mode) & 0o022
        or stat.S_ISLNK(manifest_info.st_mode)
        or not stat.S_ISREG(manifest_info.st_mode)
        or manifest_info.st_uid != 0
        or manifest_info.st_gid != 0
        or manifest_info.st_nlink != 1
        or stat.S_IMODE(manifest_info.st_mode) != 0o600
        or len(manifest_raw) > 16384
        or not isinstance(manifest, dict)
        or set(manifest) != {"schema", "source_sha", "files"}
        or manifest_raw != _canonical_json(manifest)
        or manifest.get("schema") != 1
        or not isinstance(manifest.get("source_sha"), str)
        or SHA_RE.fullmatch(manifest["source_sha"]) is None
        or not isinstance(manifest.get("files"), dict)
    ):
        raise GuardError("installed publication helper metadata is unsafe")
    records = manifest["files"]
    if set(records) != INSTALL_FILES:
        raise GuardError("installed publication payload inventory is open")
    expected_dirs = {"trusted", "trusted/platform", "trusted/platform/tools"}
    actual_files: set[str] = set()
    actual_dirs: set[str] = set()
    for path in install_dir.rglob("*"):
        relative = path.relative_to(install_dir).as_posix()
        path_info = path.lstat()
        if stat.S_ISLNK(path_info.st_mode):
            raise GuardError("installed publication payload contains a symlink")
        if stat.S_ISDIR(path_info.st_mode):
            actual_dirs.add(relative)
        elif stat.S_ISREG(path_info.st_mode):
            actual_files.add(relative)
        else:
            raise GuardError("installed publication payload contains a special file")
    expected_files = (INSTALL_FILES - {"pre-push"}) | {"manifest.json"}
    if actual_dirs != expected_dirs or actual_files != expected_files:
        raise GuardError("installed publication payload inventory is not exact")

    expected_paths = {
        name: (common_dir / "hooks" / "pre-push" if name == "pre-push" else install_dir / name)
        for name in INSTALL_FILES
    }
    for name, path in expected_paths.items():
        try:
            info = path.lstat()
            raw = path.read_bytes()
        except OSError as exc:
            raise GuardError("installed publication payload file is unavailable") from exc
        mode = 0o755 if name == "pre-push" else 0o444
        record = records.get(name)
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != mode
            or not isinstance(record, dict)
            or set(record) != {"sha256", "mode"}
            or type(record.get("mode")) is not int
            or record.get("mode") != mode
            or record.get("sha256") != hashlib.sha256(raw).hexdigest()
            or len(raw) > 8 * 1024 * 1024
        ):
            raise GuardError("installed publication payload does not match its pin")
    return manifest["source_sha"]


def _worktree(repo: Path, candidate_sha: str, local_ref: str) -> str:
    if SHA_RE.fullmatch(candidate_sha) is None:
        raise GuardError("candidate SHA is malformed")
    _validate_git_configuration(repo)
    head = _text(repo, "rev-parse", "HEAD")
    if head != candidate_sha:
        raise GuardError("candidate SHA is not the exact worktree HEAD")
    branch = _text(repo, "symbolic-ref", "-q", "HEAD")
    if not branch.startswith("refs/heads/") or local_ref not in {"HEAD", candidate_sha, branch}:
        raise GuardError("local ref does not identify the reviewed worktree")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise GuardError("reviewed worktree is not clean")
    return branch


def _is_release_sensitive(paths: Sequence[str]) -> bool:
    return any(path in RELEASE_FILES or path.startswith(RELEASE_PREFIXES) for path in paths)


def _paths(repo: Path, base_sha: str, candidate_sha: str) -> tuple[str, ...]:
    if SHA_RE.fullmatch(base_sha) is None or SHA_RE.fullmatch(candidate_sha) is None:
        raise GuardError("base or candidate SHA is malformed")
    result = _git(
        repo,
        "diff", "--name-only", "--no-ext-diff", "--no-textconv", "--no-renames", "-z",
        base_sha, candidate_sha,
    )
    try:
        return tuple(item.decode("utf-8", "strict") for item in result.split(b"\0") if item)
    except UnicodeError as exc:
        raise GuardError("changed paths are not UTF-8") from exc


def _validate_remote_ref(repo: Path, remote_ref: str) -> None:
    if BRANCH_RE.fullmatch(remote_ref) is None:
        raise GuardError("remote branch is malformed")
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(repo), "check-ref-format", remote_ref],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    if result.returncode != 0:
        raise GuardError("remote branch is malformed")


def _ticket_directory(common_dir: Path, *, create: bool) -> Path:
    evidence = common_dir / EVIDENCE_NAME
    directory = evidence / TICKET_DIR
    if create:
        try:
            evidence.mkdir(mode=0o700)
        except FileExistsError:
            pass
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
    for path in (evidence, directory):
        try:
            info = path.lstat()
        except OSError as exc:
            raise GuardError("reviewed publication ticket directory is unavailable") from exc
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise GuardError("reviewed publication ticket directory is unsafe")
    return directory


def _canonical_json(payload: object) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _read_ticket(path: Path, ticket_id: str) -> dict[str, Any]:
    if TICKET_RE.fullmatch(ticket_id) is None or path.name != f"{ticket_id}.json":
        raise GuardError("reviewed publication ticket identity is malformed")
    try:
        info = path.lstat()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            actual = os.fstat(stream.fileno())
            raw = stream.read(4097)
    except OSError as exc:
        raise GuardError("reviewed publication ticket is unavailable") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or (info.st_dev, info.st_ino) != (actual.st_dev, actual.st_ino)
        or len(raw) > 4096
    ):
        raise GuardError("reviewed publication ticket metadata is unsafe")
    try:
        value = json.loads(raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("reviewed publication ticket is malformed") from exc
    if not isinstance(value, dict) or _canonical_json(value) != raw:
        raise GuardError("reviewed publication ticket is not canonical")
    required = {
        "schema", "repository", "repo_root", "branch", "candidate_sha",
        "expected_base_sha", "remote_ref", "created_epoch",
    }
    if (
        set(value) != required
        or value.get("schema") != 1
        or value.get("repository") != REPOSITORY
        or not isinstance(value.get("repo_root"), str)
        or not isinstance(value.get("branch"), str)
        or not isinstance(value.get("candidate_sha"), str)
        or SHA_RE.fullmatch(value["candidate_sha"]) is None
        or not isinstance(value.get("expected_base_sha"), str)
        or SHA_RE.fullmatch(value["expected_base_sha"]) is None
        or not isinstance(value.get("remote_ref"), str)
        or BRANCH_RE.fullmatch(value["remote_ref"]) is None
        or type(value.get("created_epoch")) is not int
        or time.time() - value["created_epoch"] < 0
        or time.time() - value["created_epoch"] > TICKET_TTL_SECONDS
    ):
        raise GuardError("reviewed publication ticket binding is invalid or expired")
    return value


def _write_ticket(directory: Path, payload: dict[str, Any]) -> tuple[str, Path, tuple[int, int]]:
    ticket_id = secrets.token_hex(16)
    path = directory / f"{ticket_id}.json"
    try:
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical_json(payload))
            stream.flush()
            os.fsync(stream.fileno())
        info = path.lstat()
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise GuardError("reviewed publication ticket could not be created") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
        raise GuardError("new reviewed publication ticket metadata is unsafe")
    return ticket_id, path, (info.st_dev, info.st_ino)


def _cleanup_stale_tickets(directory: Path) -> None:
    now = int(time.time())
    for path in directory.iterdir():
        if TICKET_RE.fullmatch(path.stem) is None or path.suffix != ".json":
            raise GuardError("publication ticket directory contains an unknown entry")
        try:
            info = path.lstat()
            raw = path.read_bytes()
            value = json.loads(raw.decode("ascii"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise GuardError("stale publication ticket cannot be verified") from exc
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or not isinstance(value, dict)
            or _canonical_json(value) != raw
            or set(value) != {
                "schema", "repository", "repo_root", "branch", "candidate_sha",
                "expected_base_sha", "remote_ref", "created_epoch",
            }
            or value.get("schema") != 1
            or type(value.get("created_epoch")) is not int
        ):
            raise GuardError("publication ticket metadata is unsafe")
        age = now - value["created_epoch"]
        if age < 0:
            raise GuardError("publication ticket timestamp is in the future")
        if age > TICKET_TTL_SECONDS:
            path.unlink()
        else:
            raise GuardError("another reviewed publication is still active")


def _remove_ticket(path: Path, identity: tuple[int, int]) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or (info.st_dev, info.st_ino) != identity
    ):
        raise GuardError("reviewed publication ticket changed before cleanup")
    path.unlink()


def execute_check(
    repo_root: Path,
    *,
    base_sha: str,
    candidate_sha: str,
    local_ref: str,
    remote_ref: str,
    ticket_id: str,
) -> dict[str, Any]:
    repo, common_dir, _remote = _repo_identity(repo_root)
    _validate_remote_ref(repo, remote_ref)
    paths = _paths(repo, base_sha, candidate_sha)
    if not _is_release_sensitive(paths):
        return {"status": "not_required", "candidate_sha": candidate_sha}
    branch = _worktree(repo, candidate_sha, local_ref)
    ticket_path = _ticket_directory(common_dir, create=False) / f"{ticket_id}.json"
    ticket = _read_ticket(ticket_path, ticket_id)
    if (
        ticket["repo_root"] != str(repo)
        or ticket["branch"] != branch
        or ticket["candidate_sha"] != candidate_sha
        or ticket["expected_base_sha"] != base_sha
        or ticket["remote_ref"] != remote_ref
        or local_ref not in {"HEAD", candidate_sha, branch}
    ):
        raise GuardError("reviewed publication ticket does not match this push")
    if remote_ref == "refs/heads/dev":
        if _text(repo, "merge-base", "--is-ancestor", base_sha, candidate_sha) != "":
            raise GuardError("dev update is not a fast-forward from the exact remote base")
    else:
        origin_dev = _text(repo, "rev-parse", "refs/remotes/origin/dev")
        if origin_dev != base_sha:
            raise GuardError("topic publication base differs from current origin/dev")
        ancestor = subprocess.run(
            ["/usr/bin/git", "-C", str(repo), "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.attributesFile=/dev/null", "--no-replace-objects", "merge-base", "--is-ancestor", base_sha, candidate_sha],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            close_fds=True,
            env=_environment(),
        )
        if ancestor.returncode != 0:
            raise GuardError("topic release source does not include exact current dev base")
    return {
        "schema": 1,
        "status": "ready",
        "repository": REPOSITORY,
        "candidate_sha": candidate_sha,
        "expected_base_sha": base_sha,
        "remote_ref": remote_ref,
        "hosted_security_required": True,
        "local_candidate_execution": False,
        "github_write_performed": False,
    }


def publish(
    repo_root: Path,
    *,
    candidate_sha: str,
    expected_base_sha: str,
    remote_ref: str,
) -> int:
    if os.geteuid() != 0:
        raise GuardError("reviewed release publication requires root")
    repo, common_dir, remote = _repo_identity(repo_root)
    installed_source_sha = _assert_installed_guard(common_dir)
    if installed_source_sha != candidate_sha:
        raise GuardError("installed publication helper is not pinned to the exact candidate SHA")
    if remote not in CANONICAL_REMOTES:
        raise GuardError("origin is not the canonical repository")
    if BRANCH_RE.fullmatch(remote_ref) is None:
        raise GuardError("remote branch is malformed")
    _validate_remote_ref(repo, remote_ref)
    if SHA_RE.fullmatch(expected_base_sha) is None:
        raise GuardError("expected base SHA is malformed")
    local_ref = "HEAD"
    branch = _worktree(repo, candidate_sha, local_ref)
    paths = _paths(repo, expected_base_sha, candidate_sha)
    if not _is_release_sensitive(paths):
        raise GuardError("reviewed publication CLI is only for release-sensitive changes")
    if remote_ref != "refs/heads/dev" and _text(repo, "rev-parse", "refs/remotes/origin/dev") != expected_base_sha:
        raise GuardError("expected base is not the current local origin/dev")
    directory = _ticket_directory(common_dir, create=True)
    _cleanup_stale_tickets(directory)
    payload = {
        "schema": 1,
        "repository": REPOSITORY,
        "repo_root": str(repo),
        "branch": branch,
        "candidate_sha": candidate_sha,
        "expected_base_sha": expected_base_sha,
        "remote_ref": remote_ref,
        "created_epoch": int(time.time()),
    }
    ticket_id, ticket_path, identity = _write_ticket(directory, payload)
    environment = _environment()
    ssh_auth = os.environ.get("SSH_AUTH_SOCK")
    if ssh_auth:
        try:
            auth_info = Path(ssh_auth).lstat()
        except OSError:
            auth_info = None
        if auth_info is not None and stat.S_ISSOCK(auth_info.st_mode) and auth_info.st_uid == 0:
            environment["SSH_AUTH_SOCK"] = ssh_auth
    environment["PLATFORM_RELEASE_PREPUSH_TICKET"] = ticket_id
    try:
        result = subprocess.run(
            [
                "/usr/bin/git", "-C", str(repo),
                "-c", f"core.hooksPath={common_dir / 'hooks'}",
                "-c", "credential.helper=!/usr/bin/gh auth git-credential",
                "push", "origin", f"{candidate_sha}:{remote_ref}",
            ],
            check=False,
            close_fds=True,
            env=environment,
        )
        return result.returncode
    finally:
        _remove_ticket(ticket_path, identity)


def _parse_sha(value: str, label: str) -> str:
    if SHA_RE.fullmatch(value) is None:
        raise GuardError(f"{label} is malformed")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--expected-base-sha")
    parser.add_argument("--remote-ref")
    parser.add_argument("--publish", action="store_true", help="push one reviewed SHA without force")
    parser.add_argument("--check", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--local-ref", help=argparse.SUPPRESS)
    parser.add_argument("--ticket-id", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.publish:
            if args.check or args.local_ref or args.ticket_id or not args.expected_base_sha or not args.remote_ref:
                raise GuardError("publication arguments are incomplete")
            return publish(
                Path(args.repo_root),
                candidate_sha=_parse_sha(args.candidate_sha, "candidate SHA"),
                expected_base_sha=_parse_sha(args.expected_base_sha, "expected base SHA"),
                remote_ref=args.remote_ref,
            )
        if not args.check or args.publish or not all((args.expected_base_sha, args.remote_ref, args.local_ref)):
            raise GuardError("pre-push check arguments are incomplete")
        result = execute_check(
            Path(args.repo_root),
            base_sha=_parse_sha(args.expected_base_sha, "expected base SHA"),
            candidate_sha=_parse_sha(args.candidate_sha, "candidate SHA"),
            local_ref=args.local_ref,
            remote_ref=args.remote_ref,
            ticket_id=args.ticket_id or "",
        )
    except GuardError as exc:
        print(f"RELEASE_PRE_PUSH status=blocked reason={str(exc).replace(' ', '_')}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
