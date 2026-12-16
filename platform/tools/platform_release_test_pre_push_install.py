#!/usr/bin/env python3
"""Install the reviewed release pre-push guard into this repository's Git common dir."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
from typing import Sequence


REPOSITORY = "StrayForest/old_sparky"
INSTALL_NAME = "oldsparky-release-prepush"
SCHEMA_VERSION = 1
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
LEGACY_TEST_GUARD_SHA = "ab6cad54b5e537dcc2908c3934ed2dae562212b0"
LEGACY_RECEIPT_RE = re.compile(r"[0-9a-f]{40}-[0-9a-f]{40}-[0-9a-f]{64}\.json\Z")
PYTHON_FILES = (
    "platform_release_test_pre_push_guard.py",
    "platform_release_test_pre_push_hook.py",
    "platform_release_premerge.py",
    "platform_release_premerge_compatibility.py",
)
TRUSTED_DEPENDENCIES = (
    "platform_host_tools_candidate.py",
    "platform_host_tools_bundle.py",
    "platform_ci_classifier.py",
    "platform_workflow_provenance.py",
)
LEGACY_TRUSTED_DEPENDENCIES = ("platform_task_scratch.py", *TRUSTED_DEPENDENCIES)


class InstallError(RuntimeError):
    """The trusted common-dir installation cannot be made safely."""


def _environment() -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin",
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
            "/usr/bin/git",
            "-C",
            str(repo),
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
    if result.returncode != 0 and not allow_failure:
        raise InstallError("Git source identity is unavailable")
    return result.stdout if result.returncode == 0 else b""


def _validate_local_git_configuration(repo: Path) -> None:
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir").decode("utf-8", "strict").strip())
    common_dir = Path(_git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode("utf-8", "strict").strip())
    for path in {git_dir / "config", common_dir / "config", git_dir / "config.worktree", common_dir / "config.worktree"}:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > 1_000_000:
            raise InstallError("Git configuration metadata is unsafe")
        result = subprocess.run(
            ["/usr/bin/git", "config", "--file", str(path), "--no-includes", "--null", "--name-only", "--list"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
            close_fds=True,
            env=_environment(),
        )
        if result.returncode != 0 or len(result.stdout) > 65536:
            raise InstallError("Git configuration cannot be parsed safely")
        try:
            keys = [item.decode("ascii", "strict").lower() for item in result.stdout.split(b"\0") if item]
        except UnicodeError as exc:
            raise InstallError("Git configuration key is malformed") from exc
        if any(
            key.startswith(("filter.", "include.", "includeif."))
            or key in {"core.fsmonitor", "core.sshcommand", "credential.helper"}
            or (key.startswith("diff.") and key.endswith((".textconv", ".command")))
            for key in keys
        ):
            raise InstallError("Git configuration contains an executable extension")


def _effective_hooks_path(repo: Path) -> bool:
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(repo), "config", "--null", "--get-all", "core.hooksPath"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    if result.returncode not in {0, 1} or len(result.stdout) > 65536:
        raise InstallError("Git hook configuration cannot be checked safely")
    return bool(result.stdout)


def _json_bytes(payload: object) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _safe_dir(path: Path, *, mode: int) -> None:
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != mode
    ):
        raise InstallError("Git common directory metadata is unsafe")


def _source_blob(repo: Path, candidate_sha: str, relative: str) -> bytes:
    tree_row = _git(repo, "ls-tree", candidate_sha, "--", relative).decode("utf-8", "strict")
    fields = tree_row.rstrip("\n").split("\t", 1)
    if len(fields) != 2 or fields[1] != relative:
        raise InstallError("trusted payload is missing from the reviewed source")
    metadata = fields[0].split()
    if len(metadata) != 3 or metadata[0] != "100644" or metadata[1] != "blob":
        raise InstallError("trusted payload is not a regular reviewed source file")
    return _git(repo, "show", f"{candidate_sha}:{relative}")


def _hook_bytes(common_dir: Path) -> bytes:
    installed = common_dir / INSTALL_NAME / "platform_release_test_pre_push_hook.py"
    return (
        "#!/bin/sh\n"
        f"exec /usr/bin/python3.12 -I -B {shlex.quote(str(installed))} \"$@\"\n"
    ).encode("utf-8")


def _payload_paths() -> dict[str, str]:
    result = {name: f"platform/tools/{name}" for name in PYTHON_FILES}
    for name in TRUSTED_DEPENDENCIES:
        result[f"trusted/platform/tools/{name}"] = f"platform/tools/{name}"
    return result


def _legacy_payload_paths() -> dict[str, str]:
    result = {name: f"platform/tools/{name}" for name in PYTHON_FILES}
    for name in LEGACY_TRUSTED_DEPENDENCIES:
        result[f"trusted/platform/tools/{name}"] = f"platform/tools/{name}"
    return result


def _manifest_payload_paths(manifest: dict[str, object]) -> dict[str, str]:
    if manifest.get("source_sha") == LEGACY_TEST_GUARD_SHA:
        return _legacy_payload_paths()
    return _payload_paths()


def _cleanup_stage(
    stage: Path,
    *,
    created_by_invocation: bool,
    identity: tuple[int, int, int] | None = None,
) -> None:
    if not created_by_invocation:
        return
    try:
        root_info = stage.lstat()
    except FileNotFoundError:
        return
    if (
        stat.S_ISLNK(root_info.st_mode)
        or not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != os.geteuid()
        or stat.S_IMODE(root_info.st_mode) != 0o700
        or identity is None
        or (root_info.st_dev, root_info.st_ino, root_info.st_uid) != identity
    ):
        raise InstallError("release pre-push stage metadata is unsafe")
    descendants = list(stage.rglob("*"))
    for path in descendants:
        info = path.lstat()
        if info.st_uid != os.geteuid():
            raise InstallError("release pre-push stage contains an unowned entry")
        if stat.S_ISLNK(info.st_mode) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise InstallError("release pre-push stage contains a special entry")
    for path in descendants:
        if path.is_dir():
            path.chmod(0o700)
    for path in sorted(descendants, key=lambda item: len(item.parts), reverse=True):
        if path.is_file():
            path.unlink()
        elif path.is_dir():
            path.rmdir()
    stage.chmod(0o700)
    stage.rmdir()


def _verify_closed_inventory(install_dir: Path, expected_names: set[str]) -> None:
    actual_names: set[str] = set()
    actual_directories: set[str] = set()
    for path in install_dir.rglob("*"):
        relative = path.relative_to(install_dir).as_posix()
        entry_info = path.lstat()
        if stat.S_ISLNK(entry_info.st_mode):
            raise InstallError("existing release pre-push directory contains a symlink")
        if stat.S_ISDIR(entry_info.st_mode):
            actual_directories.add(relative)
        elif stat.S_ISREG(entry_info.st_mode):
            actual_names.add(relative)
        else:
            raise InstallError("existing release pre-push directory contains a special file")
    if (
        actual_names != expected_names
        or actual_directories != {"trusted", "trusted/platform", "trusted/platform/tools"}
    ):
        raise InstallError("existing release pre-push directory has unexpected files")


def _verify_existing(
    install_dir: Path,
    hook_path: Path,
    *,
    candidate_sha: str | None,
    common_dir: Path,
) -> bool:
    try:
        info = install_dir.lstat()
    except FileNotFoundError:
        return False
    _safe_dir(install_dir, mode=0o700)
    try:
        manifest_path = install_dir / "manifest.json"
        manifest_info = manifest_path.lstat()
        if (
            stat.S_ISLNK(manifest_info.st_mode)
            or not stat.S_ISREG(manifest_info.st_mode)
            or manifest_info.st_uid != 0
            or manifest_info.st_gid != 0
            or manifest_info.st_nlink != 1
            or stat.S_IMODE(manifest_info.st_mode) != 0o600
            or manifest_info.st_size > 16384
        ):
            raise InstallError("existing release pre-push manifest metadata is unsafe")
        manifest_raw = manifest_path.read_bytes()
        manifest = json.loads(manifest_raw.decode("ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallError("existing release pre-push installation is not verifiable") from exc
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema", "source_sha", "files"}
        or manifest_raw != _json_bytes(manifest)
        or manifest.get("schema") != SCHEMA_VERSION
        or not isinstance(manifest.get("source_sha"), str)
        or SHA_RE.fullmatch(manifest["source_sha"]) is None
        or (candidate_sha is not None and manifest.get("source_sha") != candidate_sha)
        or not isinstance(manifest.get("files"), dict)
    ):
        raise InstallError("existing release pre-push installation is pinned differently")
    expected_names = set(_manifest_payload_paths(manifest)) | {"pre-push"}
    if set(manifest["files"]) != expected_names:
        raise InstallError("existing release pre-push inventory is not closed")
    for relative in ("trusted", "trusted/platform", "trusted/platform/tools"):
        directory = install_dir / relative
        info = directory.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o555
        ):
            raise InstallError("existing trusted dependency directory is unsafe")
    for key in expected_names:
        path = hook_path if key == "pre-push" else install_dir / key
        record = manifest["files"].get(key)
        if not isinstance(record, dict) or set(record) != {"sha256", "mode"}:
            raise InstallError("existing release pre-push file record is malformed")
        if key == "pre-push" and not (path.exists() or path.is_symlink()):
            body = _hook_bytes(common_dir)
            if (
                type(record.get("mode")) is not int
                or record.get("mode") != 0o755
                or record.get("sha256") != hashlib.sha256(body).hexdigest()
            ):
                raise InstallError("existing release pre-push launcher is not pinned")
            continue
        try:
            file_info = path.lstat()
            body = path.read_bytes()
        except OSError as exc:
            raise InstallError("existing release pre-push file is missing") from exc
        expected_mode = 0o755 if key == "pre-push" else 0o444
        if (
            stat.S_ISLNK(file_info.st_mode)
            or not stat.S_ISREG(file_info.st_mode)
            or file_info.st_uid != 0
            or file_info.st_gid != 0
            or file_info.st_nlink != 1
            or stat.S_IMODE(file_info.st_mode) != expected_mode
            or type(record.get("mode")) is not int
            or record.get("mode") != expected_mode
            or record.get("sha256") != hashlib.sha256(body).hexdigest()
        ):
            raise InstallError("existing release pre-push file differs from its manifest")
    _verify_closed_inventory(
        install_dir,
        set(_manifest_payload_paths(manifest)) | {"manifest.json"},
    )
    return True


def _remove_verified_tree(path: Path) -> None:
    root_info = path.lstat()
    if (
        stat.S_ISLNK(root_info.st_mode)
        or not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != 0
        or root_info.st_gid != 0
    ):
        raise InstallError("verified installation backup metadata is unsafe")
    descendants = list(path.rglob("*"))
    for item in descendants:
        info = item.lstat()
        if info.st_uid != 0 or info.st_gid != 0 or stat.S_ISLNK(info.st_mode):
            raise InstallError("verified installation backup contains an unsafe entry")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InstallError("verified installation backup contains an unsafe file")
    for item in descendants:
        if item.is_dir():
            item.chmod(0o700)
    for item in sorted(descendants, key=lambda value: len(value.parts), reverse=True):
        if item.is_file():
            item.unlink()
        elif item.is_dir():
            item.rmdir()
    path.chmod(0o700)
    path.rmdir()


def _cleanup_legacy_test_evidence(common_dir: Path) -> None:
    evidence = common_dir / "oldsparky-release-prepush-evidence"
    try:
        evidence_info = evidence.lstat()
    except FileNotFoundError:
        return
    if (
        stat.S_ISLNK(evidence_info.st_mode)
        or not stat.S_ISDIR(evidence_info.st_mode)
        or evidence_info.st_uid != 0
        or evidence_info.st_gid != 0
        or stat.S_IMODE(evidence_info.st_mode) != 0o700
    ):
        raise InstallError("legacy release-test evidence directory metadata is unsafe")
    legacy_directories = {"receipts", "trusted-worktrees"}
    allowed_directories = legacy_directories | {"publish-tickets"}
    actual = {entry.name for entry in evidence.iterdir()}
    if not actual <= allowed_directories:
        raise InstallError("legacy release-test evidence inventory is not exact")
    ticket_directory = evidence / "publish-tickets"
    if "publish-tickets" in actual:
        _safe_dir(ticket_directory, mode=0o700)
        if any(ticket_directory.iterdir()):
            raise InstallError("publication ticket is active; installation is refused")
    pending_files: list[Path] = []
    for name in sorted(actual & legacy_directories):
        directory = evidence / name
        info = directory.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise InstallError("legacy release-test evidence subdirectory is unsafe")
        for item in directory.iterdir():
            file_info = item.lstat()
            valid_name = (
                SHA_RE.fullmatch(item.stem) is not None and item.suffix == ".json"
                if name == "trusted-worktrees"
                else LEGACY_RECEIPT_RE.fullmatch(item.name) is not None
            )
            if (
                not valid_name
                or stat.S_ISLNK(file_info.st_mode)
                or not stat.S_ISREG(file_info.st_mode)
                or file_info.st_uid != 0
                or file_info.st_gid != 0
                or file_info.st_nlink != 1
                or stat.S_IMODE(file_info.st_mode) != 0o600
                or file_info.st_size > 256 * 1024
            ):
                raise InstallError("legacy release-test evidence entry is unsafe")
            pending_files.append(item)
    for item in pending_files:
        item.unlink()
    for name in sorted(actual & legacy_directories):
        directory = evidence / name
        directory.rmdir()
    if "publish-tickets" not in actual:
        evidence.rmdir()


def _publish_hook(hook_path: Path, hook_body: bytes) -> None:
    if hook_path.exists() or hook_path.is_symlink():
        try:
            info = hook_path.lstat()
            body = hook_path.read_bytes()
        except OSError as exc:
            raise InstallError("pre-push hook is unavailable") from exc
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o755
            or body != hook_body
        ):
            raise InstallError("pre-push hook already exists with different contents")
        return
    temp_hook = hook_path.parent / f".pre-push.{os.getpid()}"
    descriptor = os.open(
        temp_hook,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o700,
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(hook_body)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temp_hook, 0o755)
    try:
        os.link(temp_hook, hook_path, follow_symlinks=False)
    except FileExistsError:
        temp_hook.unlink()
        return _publish_hook(hook_path, hook_body)
    temp_hook.unlink()


def install(
    repo_root: Path,
    candidate_sha: str,
    *,
    replace_installed: bool = False,
) -> dict[str, object]:
    if os.geteuid() != 0:
        raise InstallError("release pre-push installation requires root")
    if SHA_RE.fullmatch(candidate_sha) is None:
        raise InstallError("candidate SHA is malformed")
    repo = repo_root.resolve(strict=True)
    top = Path(_git(repo, "rev-parse", "--show-toplevel").decode("utf-8", "strict").strip())
    if top.resolve() != repo:
        raise InstallError("install source is not a worktree root")
    head = _git(repo, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    if head != candidate_sha:
        raise InstallError("install source is not the exact candidate HEAD")
    branch = _git(repo, "symbolic-ref", "-q", "HEAD", allow_failure=True).decode("utf-8", "strict").strip()
    if not branch.startswith("refs/heads/"):
        raise InstallError("install source is detached")
    _validate_local_git_configuration(repo)
    if _effective_hooks_path(repo):
        raise InstallError("core.hooksPath is already configured")
    if _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"):
        raise InstallError("install source worktree is dirty")
    remote = _git(repo, "remote", "get-url", "origin").decode("utf-8", "strict").strip()
    if remote not in {
        "https://github.com/StrayForest/old_sparky",
        "https://github.com/StrayForest/old_sparky.git",
        "git@github.com:StrayForest/old_sparky",
        "git@github.com:StrayForest/old_sparky.git",
        "ssh://git@github.com/StrayForest/old_sparky",
        "ssh://git@github.com/StrayForest/old_sparky.git",
    }:
        raise InstallError("origin is not the canonical repository")
    common_dir = Path(
        _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").decode(
            "utf-8", "strict"
        ).strip()
    )
    _safe_dir(common_dir, mode=0o755)
    hook_dir = common_dir / "hooks"
    _safe_dir(hook_dir, mode=0o755)
    hook_path = hook_dir / "pre-push"
    install_dir = common_dir / INSTALL_NAME
    previous_dir = common_dir / f".{INSTALL_NAME}.previous"
    cleanup_legacy_evidence = False
    if previous_dir.exists() or previous_dir.is_symlink():
        if install_dir.exists() or install_dir.is_symlink():
            if not _verify_existing(
                install_dir, hook_path, candidate_sha=None, common_dir=common_dir
            ):
                raise InstallError("active release pre-push installation is not verifiable")
            if not _verify_existing(
                previous_dir, hook_path, candidate_sha=None, common_dir=common_dir
            ):
                raise InstallError("previous release pre-push installation is not verifiable")
            _remove_verified_tree(previous_dir)
        else:
            if not _verify_existing(
                previous_dir, hook_path, candidate_sha=None, common_dir=common_dir
            ):
                raise InstallError("interrupted release pre-push upgrade cannot be recovered")
            os.rename(previous_dir, install_dir)
    has_install = _verify_existing(
        install_dir, hook_path, candidate_sha=None, common_dir=common_dir
    )
    if has_install:
        current_manifest = json.loads((install_dir / "manifest.json").read_text(encoding="ascii"))
        if current_manifest["source_sha"] == candidate_sha:
            _publish_hook(hook_path, _hook_bytes(common_dir))
            _cleanup_legacy_test_evidence(common_dir)
            return {"status": "already_installed", "source_sha": candidate_sha}
        if not replace_installed:
            raise InstallError("another verified release guard is installed; use --replace-installed")
        if current_manifest["source_sha"] == LEGACY_TEST_GUARD_SHA:
            cleanup_legacy_evidence = True
    elif hook_path.exists() or hook_path.is_symlink():
        raise InstallError("pre-push hook already exists; refusing to replace it")

    blobs = {
        key: _source_blob(repo, candidate_sha, source)
        for key, source in _payload_paths().items()
    }
    hook_body = _hook_bytes(common_dir)
    files = {
        key: {
            "sha256": hashlib.sha256(body).hexdigest(),
            "mode": 0o444,
        }
        for key, body in blobs.items()
    }
    files["pre-push"] = {
        "sha256": hashlib.sha256(hook_body).hexdigest(),
        "mode": 0o755,
    }
    manifest = {"schema": SCHEMA_VERSION, "source_sha": candidate_sha, "files": files}
    stage = common_dir / f".{INSTALL_NAME}.stage.{os.getpid()}"
    stage_created = False
    stage_identity: tuple[int, int, int] | None = None
    try:
        stage.mkdir(mode=0o700)
        stage_created = True
        stage_info = stage.lstat()
        if (
            stat.S_ISLNK(stage_info.st_mode)
            or not stat.S_ISDIR(stage_info.st_mode)
            or stage_info.st_uid != 0
            or stage_info.st_gid != 0
            or stat.S_IMODE(stage_info.st_mode) != 0o700
        ):
            raise InstallError("new release pre-push stage metadata is unsafe")
        stage_identity = (stage_info.st_dev, stage_info.st_ino, stage_info.st_uid)
        for relative, body in blobs.items():
            target = stage / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            target.chmod(0o444)
        for relative in (
            "trusted/platform/tools",
            "trusted/platform",
            "trusted",
        ):
            (stage / relative).chmod(0o555)
        manifest_path = stage / "manifest.json"
        descriptor = os.open(
            manifest_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(_json_bytes(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        parent_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        replacing = has_install
        if replacing:
            if previous_dir.exists() or previous_dir.is_symlink():
                raise InstallError("release pre-push upgrade backup path is occupied")
            os.rename(install_dir, previous_dir)
        try:
            os.rename(stage, install_dir)
        except OSError:
            if replacing:
                os.rename(previous_dir, install_dir)
            raise

        try:
            if not _verify_existing(
                install_dir, hook_path, candidate_sha=candidate_sha, common_dir=common_dir
            ):
                raise InstallError("new release pre-push installation did not verify")
            _publish_hook(hook_path, hook_body)
            if cleanup_legacy_evidence:
                _cleanup_legacy_test_evidence(common_dir)
        except Exception:
            if replacing:
                failed_dir = common_dir / f".{INSTALL_NAME}.failed.{os.getpid()}"
                os.rename(install_dir, failed_dir)
                os.rename(previous_dir, install_dir)
                _remove_verified_tree(failed_dir)
            else:
                os.rename(install_dir, stage)
            raise
        hooks_fd = os.open(hook_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(hooks_fd)
        finally:
            os.close(hooks_fd)
        if replacing:
            _remove_verified_tree(previous_dir)
        return {"status": "replaced" if replacing else "installed", "source_sha": candidate_sha}
    except FileExistsError as exc:
        raise InstallError("release pre-push installation path is already occupied") from exc
    except OSError as exc:
        raise InstallError("release pre-push installation failed safely") from exc
    finally:
        _cleanup_stage(
            stage,
            created_by_invocation=stage_created,
            identity=stage_identity,
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--replace-installed", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = install(
            Path(args.repo_root),
            args.candidate_sha,
            replace_installed=args.replace_installed,
        )
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return 0
    except InstallError as exc:
        print(f"RELEASE_PRE_PUSH_INSTALL status=blocked reason={str(exc).replace(' ', '_')}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
