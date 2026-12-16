#!/usr/bin/env python3
"""Trusted Git pre-push entrypoint for exact reviewed release worktrees."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Sequence


SHA_RE = re.compile(r"^[0-9a-f]{40}$")
COMMON_DIRNAME = "oldsparky-release-prepush"
GUARD_NAME = "platform_release_test_pre_push_guard.py"
HOOK_NAME = "platform_release_test_pre_push_hook.py"
PROBE_NAME = "platform_release_premerge_compatibility.py"
PREMERGE_NAME = "platform_release_premerge.py"
MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = 1
TRUSTED_DEPENDENCIES = (
    "trusted/platform/tools/platform_host_tools_candidate.py",
    "trusted/platform/tools/platform_host_tools_bundle.py",
    "trusted/platform/tools/platform_ci_classifier.py",
    "trusted/platform/tools/platform_workflow_provenance.py",
)
CANONICAL_REMOTE_URLS = frozenset(
    {
        "https://github.com/StrayForest/old_sparky",
        "https://github.com/StrayForest/old_sparky.git",
        "git@github.com:StrayForest/old_sparky",
        "git@github.com:StrayForest/old_sparky.git",
        "ssh://git@github.com/StrayForest/old_sparky",
        "ssh://git@github.com/StrayForest/old_sparky.git",
    }
)


class HookError(RuntimeError):
    """Raised when the installed release push guard is not exact and trusted."""


def _environment() -> dict[str, str]:
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
    }


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            str(repo_root),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            "--no-replace-objects",
            *args,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    if result.returncode != 0:
        raise HookError("Git source metadata is unavailable")
    try:
        return result.stdout.decode("utf-8", "strict").strip()
    except UnicodeError as exc:
        raise HookError("Git source metadata is malformed") from exc


def _common_dir(repo_root: Path) -> Path:
    common = Path(
        _git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    info = common.lstat()
    if (
        common.is_symlink()
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) & 0o022
    ):
        raise HookError("shared Git metadata is not root-owned and protected")
    return common


def _read_manifest(path: Path) -> dict[str, object]:
    try:
        info = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            after = os.fstat(stream.fileno())
            raw = stream.read(16385)
    except OSError as exc:
        raise HookError("installed release pre-push manifest is unavailable") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino)
        or len(raw) > 16384
    ):
        raise HookError("installed release pre-push manifest metadata is unsafe")
    try:
        payload = json.loads(raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HookError("installed release pre-push manifest is malformed") from exc
    if not isinstance(payload, dict) or json.dumps(
        payload, sort_keys=True, separators=(",", ":")
    ).encode("ascii") + b"\n" != raw:
        raise HookError("installed release pre-push manifest is not canonical")
    return payload


def _verify_install(common_dir: Path) -> Path:
    install_dir = common_dir / COMMON_DIRNAME
    info = install_dir.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise HookError("installed release pre-push directory metadata is unsafe")
    for relative, expected_mode in (
        ("trusted", 0o555),
        ("trusted/platform", 0o555),
        ("trusted/platform/tools", 0o555),
    ):
        directory = install_dir / relative
        try:
            directory_info = directory.lstat()
        except OSError as exc:
            raise HookError("installed trusted dependency directory is unavailable") from exc
        if (
            stat.S_ISLNK(directory_info.st_mode)
            or not stat.S_ISDIR(directory_info.st_mode)
            or directory_info.st_uid != 0
            or directory_info.st_gid != 0
            or stat.S_IMODE(directory_info.st_mode) != expected_mode
        ):
            raise HookError("installed trusted dependency directory metadata is unsafe")
    hook_dir = common_dir / "hooks"
    try:
        hook_dir_info = hook_dir.lstat()
    except OSError as exc:
        raise HookError("Git hook directory is unavailable") from exc
    if (
        stat.S_ISLNK(hook_dir_info.st_mode)
        or not stat.S_ISDIR(hook_dir_info.st_mode)
        or hook_dir_info.st_uid != 0
        or hook_dir_info.st_gid != 0
        or stat.S_IMODE(hook_dir_info.st_mode) & 0o022
    ):
        raise HookError("Git hook directory metadata is unsafe")
    manifest = _read_manifest(install_dir / MANIFEST_NAME)
    if (
        set(manifest) != {"schema", "source_sha", "files"}
        or manifest.get("schema") != SCHEMA_VERSION
        or not isinstance(manifest.get("source_sha"), str)
        or not SHA_RE.fullmatch(manifest["source_sha"])
        or not isinstance(manifest.get("files"), dict)
    ):
        raise HookError("installed release pre-push manifest schema is unsupported")
    hook_path = common_dir / "hooks" / "pre-push"
    expected_files = {
        GUARD_NAME: install_dir / GUARD_NAME,
        HOOK_NAME: install_dir / HOOK_NAME,
        PROBE_NAME: install_dir / PROBE_NAME,
        PREMERGE_NAME: install_dir / PREMERGE_NAME,
        "pre-push": hook_path,
    }
    expected_files.update(
        {
            relative: install_dir / relative
            for relative in TRUSTED_DEPENDENCIES
        }
    )
    file_records = manifest["files"]
    if set(file_records) != set(expected_files):
        raise HookError("installed release pre-push file inventory is open")
    for name, path in expected_files.items():
        record = file_records.get(name)
        if not isinstance(record, dict) or set(record) != {"sha256", "mode"}:
            raise HookError("installed release pre-push file record is malformed")
        try:
            info = path.lstat()
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as stream:
                after = os.fstat(stream.fileno())
                raw = stream.read(8 * 1024 * 1024 + 1)
        except OSError as exc:
            raise HookError("installed release pre-push file is unavailable") from exc
        expected_mode = 0o755 if name == "pre-push" else 0o444
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != expected_mode
            or (info.st_dev, info.st_ino) != (after.st_dev, after.st_ino)
            or len(raw) > 8 * 1024 * 1024
            or type(record.get("mode")) is not int
            or record.get("mode") != expected_mode
            or record.get("sha256") != hashlib.sha256(raw).hexdigest()
        ):
            raise HookError("installed release pre-push file does not match its pin")
    return install_dir


def _canonical_remote(remote_name: str, remote_url: str) -> bool:
    del remote_name
    return remote_url in CANONICAL_REMOTE_URLS


def _base_for_update(repo_root: Path, remote_ref: str, remote_sha: str) -> str:
    if remote_ref == "refs/heads/dev":
        return remote_sha
    return _git(repo_root, "rev-parse", "refs/remotes/origin/dev")


def _push_helper(
    install_dir: Path,
    repo_root: Path,
    *,
    base_sha: str,
    candidate_sha: str,
    local_ref: str,
    remote_ref: str,
    ticket_id: str,
) -> tuple[int, bytes, bytes]:
    command = [
        "/usr/bin/python3.12",
        "-I",
        "-B",
        str(install_dir / GUARD_NAME),
        "--repo-root",
        str(repo_root),
        "--expected-base-sha",
        base_sha,
        "--candidate-sha",
        candidate_sha,
        "--check",
        "--local-ref",
        local_ref,
        "--remote-ref",
        remote_ref,
        "--ticket-id",
        ticket_id,
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    return result.returncode, result.stdout, result.stderr


def _probe(
    install_dir: Path,
    *,
    base_sha: str,
    candidate_sha: str,
) -> tuple[int, bytes, bytes]:
    command = [
        "/usr/bin/python3.12",
        "-I",
        "-B",
        str(install_dir / PROBE_NAME),
        "--expected-base-sha",
        base_sha,
        "--candidate-sha",
        candidate_sha,
    ]
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env=_environment(),
    )
    return result.returncode, result.stdout, result.stderr


def _validate_probe_output(raw: bytes, *, base_sha: str, candidate_sha: str) -> dict[str, object]:
    if not raw or len(raw) > 65536 or not raw.endswith(b"\n"):
        raise HookError("compatibility probe output is not bounded canonical JSON")
    try:
        result = json.loads(raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise HookError("compatibility probe output is malformed") from exc
    expected_keys = {
        "schema", "status", "mode", "repository", "ref", "expected_base_sha",
        "observed_dev_sha", "candidate_sha", "dev_ref_response_limit_bytes",
        "dev_ref_shape", "authenticated_get_only", "installed_host_tools",
        "mutations_authorized",
    }
    if (
        not isinstance(result, dict)
        or json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n" != raw
        or set(result) != expected_keys
        or type(result.get("schema")) is not int
        or result.get("schema") != 1
        or result.get("status") != "ready"
        or result.get("mode") != "push"
        or result.get("repository") != "StrayForest/old_sparky"
        or result.get("ref") != "refs/heads/dev"
        or result.get("expected_base_sha") != base_sha
        or result.get("observed_dev_sha") != base_sha
        or result.get("candidate_sha") != candidate_sha
        or type(result.get("dev_ref_response_limit_bytes")) is not int
        or result.get("dev_ref_response_limit_bytes") != 65536
        or result.get("dev_ref_shape") != "compact_git_ref_commit"
        or result.get("authenticated_get_only") is not True
        or not isinstance(result.get("installed_host_tools"), dict)
        or result.get("mutations_authorized") is not False
    ):
        raise HookError("compatibility probe did not attest the exact read-only source binding")
    return result


def _update_rows(lines: Sequence[str]) -> tuple[tuple[str, str, str, str], ...]:
    rows: list[tuple[str, str, str, str]] = []
    for line in lines:
        if not line:
            continue
        fields = line.split()
        if len(fields) != 4:
            raise HookError("pre-push update tuple is malformed")
        local_ref, local_sha, remote_ref, remote_sha = fields
        if not SHA_RE.fullmatch(local_sha) or not SHA_RE.fullmatch(remote_sha):
            raise HookError("pre-push update SHA is malformed")
        rows.append((local_ref, local_sha, remote_ref, remote_sha))
    return tuple(rows)


def main(argv: Sequence[str] | None = None, *, stdin_lines: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("RELEASE_PRE_PUSH_HOOK status=blocked reason=remote_arguments_invalid", file=sys.stderr)
        return 1
    # This hook belongs to the canonical deployment repository. Other remotes
    # (including personal forks) do not publish production source.
    if not _canonical_remote(args[0], args[1]):
        return 0
    cwd = Path.cwd()
    try:
        repo_root = Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve()
        common_dir = _common_dir(repo_root)
        install_dir = _verify_install(common_dir)
        rows = _update_rows(list(sys.stdin if stdin_lines is None else stdin_lines))
        for local_ref, local_sha, remote_ref, remote_sha in rows:
            if not remote_ref.startswith("refs/heads/"):
                continue
            if set(local_sha) == {"0"}:
                if remote_ref == "refs/heads/dev":
                    raise HookError("dev ref deletion is not supported by this release guard")
                continue
            if set(remote_sha) == {"0"}:
                if remote_ref == "refs/heads/dev":
                    raise HookError("dev ref creation is not supported by this release guard")
                base_sha = _git(repo_root, "rev-parse", "refs/remotes/origin/dev")
            else:
                base_sha = _base_for_update(repo_root, remote_ref, remote_sha)
            if not SHA_RE.fullmatch(base_sha):
                raise HookError("remote dev base SHA is malformed")
            status, stdout, stderr = _push_helper(
                install_dir,
                repo_root,
                base_sha=base_sha,
                candidate_sha=local_sha,
                local_ref=local_ref,
                remote_ref=remote_ref,
                ticket_id=os.environ.get("PLATFORM_RELEASE_PREPUSH_TICKET", ""),
            )
            if stdout:
                sys.stdout.buffer.write(stdout)
                sys.stdout.buffer.flush()
            if stderr:
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
            if status != 0:
                return status
            try:
                result = json.loads(stdout.decode("ascii"))
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise HookError("release pre-push result is not canonical JSON") from exc
            if not isinstance(result, dict) or result.get("candidate_sha") != local_sha:
                raise HookError("release pre-push result is not bound to the pushed SHA")
            if result.get("status") == "not_required":
                continue
            if (
                result.get("status") != "ready"
                or result.get("expected_base_sha") != base_sha
                or result.get("remote_ref") != remote_ref
                or result.get("local_candidate_execution") is not False
                or result.get("github_write_performed") is not False
                or result.get("hosted_security_required") is not True
            ):
                raise HookError("release pre-push source binding was not ready")
            status, stdout, stderr = _probe(
                install_dir,
                base_sha=base_sha,
                candidate_sha=local_sha,
            )
            if stderr:
                sys.stderr.buffer.write(stderr)
                sys.stderr.buffer.flush()
            if status != 0:
                return status
            _validate_probe_output(
                stdout,
                base_sha=base_sha,
                candidate_sha=local_sha,
            )
            sys.stdout.buffer.write(stdout)
            sys.stdout.buffer.flush()
        return 0
    except HookError as exc:
        print(
            f"RELEASE_PRE_PUSH_HOOK status=blocked reason={str(exc).replace(' ', '_')}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            f"RELEASE_PRE_PUSH_HOOK status=blocked reason=unexpected_{type(exc).__name__}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
