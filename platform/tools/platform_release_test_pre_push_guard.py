#!/usr/bin/env python3
"""Run and bind the local release test set before a reviewed dev push."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence


SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TEST_ID_RE = re.compile(r"^tests\.test_platform_[a-z0-9_]+\.[A-Za-z_][A-Za-z0-9_]*\.test[A-Za-z0-9_]+$")
REDIS_PORT = 6379
RECOVERY_BOUNDARY_TEST_BATCH_SIZE = 24
DIAGNOSTIC_CONTOURS = frozenset(
    {"docs", "python-quality", "release-runtime", "verification-contract"}
)
DIAGNOSTIC_MAX_MODULES = 8
DIAGNOSTIC_CAPTURE_MAX_BYTES = 131072
DIAGNOSTIC_SUMMARY_MAX_LINES = 32
SANDBOX_GIT_HISTORY_COMMITS = (
    "f426674892f69c34bfe4670b3c3d473af754cd9c",
)
RELEASE_PRE_PUSH_MODULES = frozenset(
    {
        "test_platform_backup_probe_workflow_contract",
        "test_platform_backup_success_guard",
        "test_platform_candidate_acceptance_receipt",
        "test_platform_candidate_deploy_lifecycle",
        "test_platform_candidate_nginx_rendered_integration",
        "test_platform_candidate_release_gate_transaction",
        "test_platform_candidate_rollback_lifecycle",
        "test_platform_candidate_workflow_contract",
        "test_platform_ci_classifier",
        "test_platform_host_tools_bundle",
        "test_platform_install_nginx",
        "test_platform_nginx_public_gate",
        "test_platform_recovery_bootstrap",
        "test_platform_release_audit_hardening",
        "test_platform_release_build_contract",
        "test_platform_release_build_diagnostics",
        "test_platform_release_recovery_boundaries",
        "test_platform_release_retention",
        "test_platform_release_systemd_state",
        "test_platform_release_venv_rollback",
        "test_platform_remote_workflow_guards",
        "test_platform_source_binding_dispatch",
        "test_platform_validate_release_artifact",
        "test_platform_verification_contract",
        "test_platform_workflow_provenance",
    }
)
SANDBOX_DEVICE_NODES = (
    ("null", (1, 3)),
    ("zero", (1, 5)),
    ("random", (1, 8)),
    ("urandom", (1, 9)),
)
SANDBOX_DEV_TMPFS_OPTIONS = ("mode=0755", "nosuid", "dev")
SANDBOX_RUN_LOCK_MODE = 0o1777
JAIL_INIT_MARKER = Path("/run/platform-release-sandbox-init.json")
GIT_METADATA_DIRNAME = "oldsparky-release-prepush"
EVIDENCE_DIRNAME = "oldsparky-release-prepush-evidence"
SCHEMA_VERSION = 1
JAIL_REPO = Path("/root/old_sparky")
JAIL_POLICY = {
    "schema": 1,
    "root_directory": str(JAIL_REPO),
    "rootfs_relative_directory": "release-sandbox/rootfs",
    "candidate_read_only": True,
    "trusted_venv_read_only": True,
    "network": "private-loopback-only",
    "pid_namespace": True,
    "procfs_mounted_after_chroot": True,
    "pid1_chrooted_before_candidate_code": True,
    "pid1_root_checked_before_candidate_code": True,
    "pid1_readonly_proof_file": str(JAIL_INIT_MARKER),
    "pid1_reaps_orphaned_test_children": True,
    "cross_uid_scratch_cleanup": "trusted-pid1-after-child-reap",
    "suite_task_scratch_cleanup": "trusted-pid1-after-child-reap",
    "trusted_task_scratch": "/opt/trusted/platform/tools/platform_task_scratch.py",
    "mount_namespace": True,
    "device_nodes": [name for name, _ in SANDBOX_DEVICE_NODES],
    "temporary_directory": "task-owned-disk-backed-rootfs",
    "redis_port": REDIS_PORT,
    "git_history": (
        "candidate, exact candidate-pinned host-tools commit, and one fixed "
        "ancestor commit for the C19 web-lock fixture"
    ),
    "release_modules": sorted(RELEASE_PRE_PUSH_MODULES),
    "device_links": {"/dev/fd": "/proc/self/fd"},
    "fixed_command_links": {"/etc/alternatives/awk": "/usr/bin/gawk"},
    "fixed_config_files": {
        "/etc/nginx/nginx.conf": "a869a02aa9f15f51bffb43ab7837a61825b99bc8ab89c0c9e7ae57b45d1988a3",
        "/etc/ssl/openssl.cnf": hashlib.sha256(b"").hexdigest(),
    },
    "verification_lock": "private-run-tmpfs",
    "host_paths_hidden": ["/root", "/opt/oldsparky", "/etc/oldsparky", "/var/lib/oldsparky", "/run"],
    "capabilities": ["chown", "dac_override", "dac_read_search", "fowner", "fsetid", "kill", "setgid", "setuid"],
}


class GuardError(RuntimeError):
    """Raised when exact-source release pre-push evidence is unavailable."""


def _git(repo_root: Path, *args: str, check: bool = True) -> bytes:
    safe_args = [
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "--no-replace-objects",
        *args,
    ]
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(repo_root), *safe_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/root",
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )
    if check and (result.returncode != 0 or result.stderr):
        raise GuardError("git source identity check failed")
    if not check and result.returncode != 0:
        return b""
    return result.stdout


def _sha(value: str) -> bool:
    return isinstance(value, str) and SHA_RE.fullmatch(value) is not None


def _sha256(value: object) -> bool:
    return isinstance(value, str) and SHA256_RE.fullmatch(value) is not None


def _json_bytes(payload: object) -> bytes:
    return (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _digest_lines(values: Sequence[str]) -> str:
    return hashlib.sha256(("\n".join(values) + "\n").encode("utf-8")).hexdigest()


def release_test_plan(platform_root: Path) -> dict[str, Any]:
    """Apply the trusted module inventory to the candidate catalog in the jail."""

    if str(platform_root) not in sys.path:
        sys.path.insert(0, str(platform_root))
    try:
        from tools.platform_test_catalog import (
            BACKEND_CONTOURS,
            TEST_ENVIRONMENT_REQUIREMENTS,
            TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS,
            VERIFICATION_CONTOUR,
            discover_test_cases,
        )
        import tools.platform_test_catalog as candidate_catalog
    except Exception as exc:
        raise GuardError("canonical release test ownership catalog is unavailable") from exc

    discovered_cases = discover_test_cases()
    all_cases = tuple(
        sorted(
            (case for case in discovered_cases if case.module in RELEASE_PRE_PUSH_MODULES),
            key=lambda case: case.test_id,
        )
    )
    present_modules = {case.module for case in all_cases}
    if present_modules != set(RELEASE_PRE_PUSH_MODULES):
        missing_modules = sorted(set(RELEASE_PRE_PUSH_MODULES) - present_modules)
        raise GuardError("release test modules are missing from the candidate catalog: " + ",".join(missing_modules))
    candidate_modules = getattr(candidate_catalog, "RELEASE_PRE_PUSH_MODULES", None)
    if candidate_modules is not None:
        if not isinstance(candidate_modules, (set, frozenset)) or set(candidate_modules) != set(
            RELEASE_PRE_PUSH_MODULES
        ):
            raise GuardError("candidate release module inventory differs from the trusted inventory")
    hosted_ids_by_requirement = set(TEST_ENVIRONMENT_REQUIREMENTS) | set(
        TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS
    )
    local_cases = tuple(case for case in all_cases if case.test_id not in hosted_ids_by_requirement)
    hosted_cases = tuple(case for case in all_cases if case.test_id in hosted_ids_by_requirement)
    if set(case.test_id for case in local_cases) & set(case.test_id for case in hosted_cases):
        raise GuardError("release test ownership partition overlaps")
    if {case.test_id for case in local_cases + hosted_cases} != {
        case.test_id for case in all_cases
    }:
        raise GuardError("release test ownership partition is incomplete")
    if {case.test_id for case in hosted_cases} != (
        {case.test_id for case in all_cases}
        & (set(TEST_ENVIRONMENT_REQUIREMENTS) | set(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS))
    ):
        raise GuardError("hosted-only release tests differ from catalog requirements")

    accepted_contours = set(BACKEND_CONTOURS) | {VERIFICATION_CONTOUR}
    if any(case.contour not in accepted_contours for case in all_cases):
        raise GuardError("release tests have an unhandled verification owner")

    local_ids = sorted(case.test_id for case in local_cases)
    hosted_ids = sorted(case.test_id for case in hosted_cases)
    local_by_contour: dict[str, list[str]] = {}
    for case in local_cases:
        local_by_contour.setdefault(case.contour, []).append(case.test_id)
    suite_material = {
        "schema": SCHEMA_VERSION,
        "modules": sorted(RELEASE_PRE_PUSH_MODULES),
        "local_ids": local_ids,
        "hosted_ids": hosted_ids,
        "local_by_contour": {
            contour: sorted(ids) for contour, ids in sorted(local_by_contour.items())
        },
    }
    suite_digest = hashlib.sha256(_json_bytes(suite_material)).hexdigest()
    catalog_source = _git(platform_root.parent, "show", "HEAD:platform/tools/platform_test_catalog.py")
    catalog_digest = hashlib.sha256(catalog_source).hexdigest()
    return {
        **suite_material,
        "local_by_contour": {
            contour: sorted(ids) for contour, ids in sorted(local_by_contour.items())
        },
        "local_count": len(local_ids),
        "hosted_required_count": len(hosted_ids),
        "local_test_id_digest": _digest_lines(local_ids),
        "hosted_test_id_digest": _digest_lines(hosted_ids),
        "catalog_sha256": catalog_digest,
        "suite_digest": suite_digest,
        "hosted_requirement": "exact-SHA Platform security and build before site deployment or PR merge",
    }


def _validate_diagnostic_selection(
    plan: dict[str, Any],
    selection: object,
) -> dict[str, list[str]]:
    if not isinstance(selection, dict) or set(selection) != {"modules", "contours"}:
        raise GuardError("release diagnostic selection schema is malformed")
    modules = selection["modules"]
    contours = selection["contours"]
    if (
        not isinstance(modules, list)
        or not isinstance(contours, list)
        or len(modules) > DIAGNOSTIC_MAX_MODULES
        or len(contours) > len(DIAGNOSTIC_CONTOURS)
        or any(not isinstance(item, str) for item in modules + contours)
        or len(set(modules)) != len(modules)
        or len(set(contours)) != len(contours)
        or not modules and not contours
    ):
        raise GuardError("release diagnostic selection is out of bounds")
    known_modules = set(plan["modules"])
    if not set(modules) <= known_modules or not set(contours) <= DIAGNOSTIC_CONTOURS:
        raise GuardError("release diagnostic selection names an unknown owner")
    local_ids = set(plan["local_ids"])
    hosted_ids = set(plan["hosted_ids"])
    for module in modules:
        module_ids = {
            test_id for test_id in local_ids | hosted_ids if _test_module(test_id) == module
        }
        if not module_ids or module_ids <= hosted_ids:
            raise GuardError("release diagnostic module has no local tests")
    return {"modules": sorted(modules), "contours": sorted(contours)}


def _decode_diagnostic_selection(raw: str | None) -> dict[str, list[str]]:
    if raw is None or len(raw) > 2048:
        raise GuardError("release diagnostic selection is missing or oversized")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GuardError("release diagnostic selection is malformed") from exc
    if not isinstance(value, dict) or set(value) != {"modules", "contours"}:
        raise GuardError("release diagnostic selection schema is malformed")
    modules = value["modules"]
    contours = value["contours"]
    if (
        not isinstance(modules, list)
        or not isinstance(contours, list)
        or len(modules) > DIAGNOSTIC_MAX_MODULES
        or len(contours) > len(DIAGNOSTIC_CONTOURS)
        or any(not isinstance(item, str) for item in modules + contours)
        or len(set(modules)) != len(modules)
        or len(set(contours)) != len(contours)
        or not modules and not contours
        or set(contours) - DIAGNOSTIC_CONTOURS
        or any(not re.fullmatch(r"test_platform_[a-z0-9_]+", item) for item in modules)
    ):
        raise GuardError("release diagnostic selection is out of bounds")
    canonical = {"modules": sorted(modules), "contours": sorted(contours)}
    if _json_bytes(canonical).decode("ascii").rstrip("\n") != raw:
        raise GuardError("release diagnostic selection is not canonical")
    return canonical


def _resolve_common_dir(repo_root: Path) -> Path:
    raw = _git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir").decode(
        "utf-8", "strict"
    ).strip()
    path = Path(raw)
    info = path.lstat()
    if path.is_symlink() or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        raise GuardError("shared Git metadata directory is not trusted")
    return path


def _validate_git_configuration(repo_root: Path) -> None:
    git_dir = Path(
        _git(repo_root, "rev-parse", "--absolute-git-dir").decode("utf-8", "strict").strip()
    )
    common_dir = _resolve_common_dir(repo_root)
    config_paths = {git_dir / "config", common_dir / "config", git_dir / "config.worktree", common_dir / "config.worktree"}
    for path in sorted(config_paths):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_size > 1_000_000
        ):
            raise GuardError("Git configuration metadata is unsafe")
        result = subprocess.run(
            [
                "/usr/bin/git",
                "config",
                "--file",
                str(path),
                "--no-includes",
                "--null",
                "--name-only",
                "--list",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            close_fds=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": "/root",
                "LANG": "C",
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
        if result.returncode != 0:
            raise GuardError("Git configuration cannot be parsed safely")
        try:
            keys = [item.decode("ascii", "strict").lower() for item in result.stdout.split(b"\0") if item]
        except UnicodeError as exc:
            raise GuardError("Git configuration key is malformed") from exc
        executable_keys = [
            key
            for key in keys
            if key.startswith(("filter.", "include.", "includeif."))
            or key in {"core.fsmonitor", "core.hookspath", "core.sshcommand", "credential.helper"}
            or (key.startswith("diff.") and key.endswith((".textconv", ".command")))
        ]
        if executable_keys:
            raise GuardError("Git configuration contains an executable extension")


def _verify_source(
    repo_root: Path,
    *,
    base_sha: str,
    candidate_sha: str,
    local_ref: str,
    remote_ref: str,
) -> tuple[Path, tuple[str, ...]]:
    if not _sha(base_sha) or not _sha(candidate_sha):
        raise GuardError("base or candidate SHA is malformed")
    if not remote_ref.startswith("refs/heads/") or remote_ref == "refs/heads/":
        raise GuardError("release pre-push guard accepts branch updates only")
    for sha in (base_sha, candidate_sha):
        _git(repo_root, "cat-file", "-e", f"{sha}^{{commit}}")
    raw_paths = _git(
        repo_root,
        "diff",
        "--name-only",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "-z",
        base_sha,
        candidate_sha,
    )
    try:
        paths = tuple(item.decode("utf-8", "strict") for item in raw_paths.split(b"\0") if item)
    except UnicodeError as exc:
        raise GuardError("candidate paths are not UTF-8") from exc
    return _resolve_common_dir(repo_root), paths


def _verify_candidate_worktree(
    repo_root: Path,
    *,
    candidate_sha: str,
    local_ref: str,
    base_sha: str,
) -> tuple[Path, str]:
    top = Path(
        _git(repo_root, "rev-parse", "--show-toplevel").decode("utf-8", "strict").strip()
    ).resolve()
    if top != repo_root.resolve():
        raise GuardError("repository root does not match the current worktree")
    head = _git(repo_root, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    if head != candidate_sha:
        raise GuardError("candidate SHA is not the exact worktree HEAD")
    branch = _git(repo_root, "symbolic-ref", "-q", "HEAD", check=False).decode(
        "utf-8", "strict"
    ).strip()
    if not branch.startswith("refs/heads/"):
        raise GuardError("candidate worktree is detached")
    if local_ref not in {"HEAD", candidate_sha, branch}:
        raise GuardError("pushed local ref does not identify this worktree branch")
    status = _git(
        repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all"
    )
    if status:
        raise GuardError("worktree or index is dirty")
    ancestor = subprocess.run(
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
            "merge-base",
            "--is-ancestor",
            base_sha,
            candidate_sha,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/root",
            "LC_ALL": "C",
            "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )
    if ancestor.returncode != 0:
        raise GuardError("remote base is not an ancestor of the candidate")
    return _resolve_common_dir(repo_root), branch


def _is_release_sensitive(paths: Sequence[str]) -> bool:
    for path in paths:
        if path.startswith(
            (
                "platform/",
                ".github/",
                ".agents/skills/platform-",
            )
        ):
            return True
        if path == "AGENTS.md":
            return True
    return False


def _prepare_receipt_dir(common_dir: Path) -> Path:
    root = _prepare_evidence_data_dir(common_dir)
    receipts = root / "receipts"
    try:
        receipts.mkdir(mode=0o700)
    except FileExistsError:
        pass
    receipt_info = receipts.lstat()
    if (
        stat.S_ISLNK(receipt_info.st_mode)
        or not stat.S_ISDIR(receipt_info.st_mode)
        or receipt_info.st_uid != 0
        or stat.S_IMODE(receipt_info.st_mode) != 0o700
    ):
        raise GuardError("release pre-push receipt directory metadata is unsafe")
    return receipts


def _prepare_evidence_data_dir(common_dir: Path) -> Path:
    root = common_dir / EVIDENCE_DIRNAME
    try:
        root.mkdir(mode=0o700)
    except OSError as exc:
        if not isinstance(exc, FileExistsError):
            raise GuardError("release pre-push evidence directory is unavailable") from exc
    try:
        info = root.lstat()
    except OSError as exc:
        raise GuardError("release pre-push evidence directory is unavailable") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise GuardError("release pre-push evidence directory metadata is unsafe")
    return root


def _prepare_registration_dir(common_dir: Path) -> Path:
    root = _prepare_evidence_data_dir(common_dir)
    registrations = root / "trusted-worktrees"
    try:
        registrations.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = registrations.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise GuardError("release pre-push registration directory metadata is unsafe")
    return registrations


def _registration_path(registrations: Path, candidate_sha: str) -> Path:
    return registrations / f"{candidate_sha}.json"


def _read_closed_json(path: Path, *, limit: int = 16384) -> dict[str, Any]:
    try:
        before = path.lstat()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            after = os.fstat(stream.fileno())
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise GuardError("release pre-push proof file is unavailable") from exc
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_uid != 0
        or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != 0o600
        or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
        or len(raw) > limit
    ):
        raise GuardError("release pre-push proof file metadata is unsafe")
    try:
        payload = json.loads(raw.decode("ascii"))
    except (UnicodeError, ValueError) as exc:
        raise GuardError("release pre-push proof file is malformed") from exc
    if not isinstance(payload, dict) or _json_bytes(payload) != raw:
        raise GuardError("release pre-push proof file is not canonical JSON")
    return payload


def _verify_pid1_jail_helper_context() -> None:
    """Authorize the fixed jail helper only for the verified, read-only PID 1."""

    if (
        os.getpid() != 1
        or os.geteuid() != 0
        or os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1"
    ):
        raise GuardError("trusted jail helper requested outside PID 1")
    mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
    if not _mountinfo_has_private_propagation(mountinfo):
        raise GuardError("trusted jail helper mount namespace is not private")
    run_is_tmpfs = False
    marker_is_readonly = False
    for line in mountinfo.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if len(fields) < 6 or len(fields) <= separator + 3:
            continue
        mountpoint = fields[4].replace("\\040", " ")
        options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
        if mountpoint == "/run" and fields[separator + 1] == "tmpfs":
            run_is_tmpfs = True
        if mountpoint == str(JAIL_INIT_MARKER):
            marker_is_readonly = "ro" in options
    if not run_is_tmpfs or not marker_is_readonly:
        raise GuardError("trusted jail helper proof mount is not private and read-only")
    try:
        before = JAIL_INIT_MARKER.lstat()
        descriptor = os.open(
            JAIL_INIT_MARKER, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        )
        with os.fdopen(descriptor, "rb") as stream:
            opened = os.fstat(stream.fileno())
            raw = stream.read(1025)
    except OSError as exc:
        raise GuardError("trusted jail helper proof is unavailable") from exc
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_uid != 0
        or before.st_gid != 0
        or before.st_nlink != 1
        or stat.S_IMODE(before.st_mode) != 0o444
        or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
        or len(raw) > 1024
    ):
        raise GuardError("trusted jail helper proof metadata is unsafe")
    try:
        payload = json.loads(raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("trusted jail helper proof is malformed") from exc
    current_pidns = os.stat("/proc/self/ns/pid").st_ino
    current_mountns = os.stat("/proc/self/ns/mnt").st_ino
    root_info = os.stat("/")
    if (
        not isinstance(payload, dict)
        or set(payload)
        != {"schema", "pid_namespace_inode", "mount_namespace_inode", "rootfs_device", "rootfs_inode"}
        or payload.get("schema") != 1
        or any(type(payload.get(key)) is not int for key in (
            "pid_namespace_inode", "mount_namespace_inode", "rootfs_device", "rootfs_inode"
        ))
        or _json_bytes(payload) != raw
        or payload.get("pid_namespace_inode") != current_pidns
        or payload.get("mount_namespace_inode") != current_mountns
        or (root_info.st_dev, root_info.st_ino)
        != (payload.get("rootfs_device"), payload.get("rootfs_inode"))
    ):
        raise GuardError("trusted jail helper proof does not match PID 1")


def _trusted_task_scratch(*, jail_pid1: bool = False) -> Path:
    if jail_pid1:
        _verify_pid1_jail_helper_context()
        path = Path("/opt/trusted/platform/tools/platform_task_scratch.py")
    else:
        path = Path(__file__).resolve().parent / "trusted" / "platform" / "tools" / "platform_task_scratch.py"
    try:
        info = path.lstat()
    except OSError as exc:
        raise GuardError(f"trusted task scratch helper is unavailable:errno_{exc.errno}") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != 0o444
    ):
        raise GuardError("trusted task scratch helper metadata is unsafe")
    return path


def _trusted_task_scratch_cleanup(*, jail_pid1: bool = False):
    """Load cleanup from the manifest-verified helper, never candidate tools."""

    path = _trusted_task_scratch(jail_pid1=jail_pid1)
    module_name = "_oldsparky_trusted_platform_task_scratch"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise GuardError("trusted task scratch helper cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        if previous is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = previous
        raise GuardError("trusted task scratch helper could not be initialized") from exc
    cleanup = getattr(module, "cleanup_task_root", None)
    if not callable(cleanup):
        raise GuardError("trusted task scratch cleanup function is unavailable")
    return cleanup


def _create_pid1_cross_uid_scratch() -> tuple[Path, tuple[int, int, int, int]]:
    root = Path("/tmp")
    root_info = root.lstat()
    if (
        stat.S_ISLNK(root_info.st_mode)
        or not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != 0
        or root_info.st_gid != 0
        or stat.S_IMODE(root_info.st_mode) != 0o1777
        or os.path.ismount(root)
    ):
        raise GuardError("cross-UID scratch parent is not the private jail directory")
    scratch = Path(tempfile.mkdtemp(prefix="oldsparky-release-prepush-", dir=root))
    info = scratch.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise GuardError("cross-UID test scratch metadata is unsafe")
    return scratch, (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))


def _create_pid1_task_scratch() -> tuple[Path, tuple[int, int, int, int]]:
    scratch = Path(tempfile.mkdtemp(prefix="oldsparky-task-", dir="/tmp"))
    info = scratch.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise GuardError("suite task scratch metadata is unsafe")
    return scratch, (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode))


def _cleanup_pid1_cross_uid_scratch(
    scratch: Path, identity: tuple[int, int, int, int]
) -> None:
    if os.getpid() != 1 or os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1":
        raise GuardError("cross-UID scratch cleanup is outside trusted jail PID 1")
    if (
        len(identity) != 4
        or identity[3] != 0o700
        or scratch.parent != Path("/tmp")
        or not scratch.name.startswith("oldsparky-release-prepush-")
    ):
        raise GuardError("cross-UID scratch path is outside the private jail")
    try:
        info = scratch.lstat()
    except OSError as exc:
        raise GuardError("cross-UID scratch is unavailable to jail PID 1") from exc
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or (info.st_dev, info.st_ino, info.st_uid)
        != (identity[0], identity[1], identity[2])
        or info.st_uid != 0
        or info.st_gid != 0
        or stat.S_IMODE(info.st_mode) not in {0o700, 0o711}
    ):
        raise GuardError("cross-UID scratch identity changed before jail cleanup")
    scratch.chmod(0o700)
    _trusted_task_scratch_cleanup(jail_pid1=True)(scratch, identity)


def _cleanup_pid1_task_scratch(scratch: Path, identity: tuple[int, int, int, int]) -> None:
    if os.getpid() != 1 or os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1":
        raise GuardError("suite task scratch cleanup is outside trusted jail PID 1")
    if len(identity) != 4 or identity[3] != 0o700 or scratch.parent != Path("/tmp") or not scratch.name.startswith("oldsparky-task-"):
        raise GuardError("suite task scratch identity is invalid")
    info = scratch.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino, info.st_uid) != identity[:3] or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) not in {0o700, 0o711}:
        raise GuardError("suite task scratch identity changed")
    scratch.chmod(0o700)
    _trusted_task_scratch_cleanup(jail_pid1=True)(scratch, identity)


def _validated_actionlint() -> Path:
    value = os.environ.get("ACTIONLINT_BIN") or "/root/.cache/oldsparky/actionlint-1.7.12/actionlint"
    path = Path(value)
    try:
        info = path.lstat()
    except OSError as exc:
        raise GuardError("pinned actionlint is unavailable") from exc
    if (
        not path.is_absolute()
        or stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) & 0o022
        or not os.access(path, os.X_OK)
        or info.st_size > 16 * 1024 * 1024
    ):
        raise GuardError("pinned actionlint metadata is unsafe")
    return path


def _run_host_command(command: Sequence[str], *, reason: str) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        list(command),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={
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
        },
    )
    if result.returncode != 0:
        raise GuardError(reason)
    return result


def _sandbox_mount(command: Sequence[str], *, reason: str) -> None:
    _run_host_command(command, reason=reason)


def _ensure_real_directory(path: Path, *, mode: int = 0o755) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise GuardError(f"release sandbox directory is unavailable: {path.name}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise GuardError("release sandbox directory is not a real directory")
    if info.st_uid != 0 or info.st_gid != 0:
        raise GuardError("release sandbox directory is not root-owned")
    path.chmod(mode)


def _create_private_run_lock_anchor(path: Path) -> None:
    try:
        path.mkdir(mode=SANDBOX_RUN_LOCK_MODE)
    except OSError as exc:
        raise GuardError("private verification lock anchor is unavailable") from exc
    _ensure_real_directory(path, mode=SANDBOX_RUN_LOCK_MODE)


def _write_sandbox_file(path: Path, body: bytes, *, mode: int = 0o444) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(mode)


def _create_sandbox_checkout(
    repo_root: Path,
    *,
    candidate_sha: str,
    local_branch: str,
    task_root: Path,
) -> Path:
    branch_name = local_branch.removeprefix("refs/heads/")
    branch_check = subprocess.run(
        ["/usr/bin/git", "-C", str(repo_root), "check-ref-format", "--branch", branch_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    if not branch_name or branch_check.returncode != 0:
        raise GuardError("candidate local branch cannot be represented in the release sandbox")
    checkout = task_root / "candidate-source"
    pinned_source_sha = _candidate_host_tools_source_sha(repo_root, candidate_sha)
    for history_sha in SANDBOX_GIT_HISTORY_COMMITS:
        if not _sha(history_sha):
            raise GuardError("sandbox historical fixture commit pin is malformed")
        merge_base = _git(
            repo_root, "merge-base", history_sha, candidate_sha, check=False
        ).decode("ascii", "strict").strip()
        if merge_base != history_sha:
            raise GuardError("sandbox historical fixture commit is not an exact candidate ancestor")
    clone = subprocess.run(
        [
            "/usr/bin/git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.attributesFile=/dev/null",
            "clone",
            "--depth=1",
            "--no-tags",
            "--no-local",
            "--template=/dev/null",
            "--single-branch",
            "--branch",
            branch_name,
            str(repo_root),
            str(checkout),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={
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
        },
    )
    if clone.returncode != 0:
        raise GuardError("exact candidate source could not be staged for sandbox execution")
    _run_host_command(
        ["/usr/bin/git", "-C", str(checkout), "remote", "remove", "origin"],
        reason="sandbox checkout could not drop its source remote",
    )
    fetch = subprocess.run(
        [
            "/usr/bin/git", "-C", str(checkout), "fetch", "--depth=1",
            "--no-tags", "--no-recurse-submodules", str(repo_root), pinned_source_sha,
            *SANDBOX_GIT_HISTORY_COMMITS,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={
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
        },
    )
    if fetch.returncode != 0:
        raise GuardError("exact candidate-pinned host-tools source could not be staged")
    fetch_head = checkout / ".git" / "FETCH_HEAD"
    try:
        fetch_info = fetch_head.lstat()
    except OSError as exc:
        raise GuardError("sandbox Git fetch metadata is unavailable") from exc
    if (
        stat.S_ISLNK(fetch_info.st_mode)
        or not stat.S_ISREG(fetch_info.st_mode)
        or fetch_info.st_size > 4096
    ):
        raise GuardError("sandbox Git fetch metadata is unsafe")
    fetch_head.unlink()
    _ensure_real_directory(checkout)
    _ensure_real_directory(checkout / ".git")
    _ensure_real_directory(checkout / "platform")
    _ensure_real_directory(checkout / "platform" / "tools")
    head = _git(checkout, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    if head != candidate_sha:
        raise GuardError("sandbox checkout does not match the reviewed candidate SHA")
    if _git(checkout, "ls-tree", "HEAD", "--", "platform/.venv_platform"):
        raise GuardError("candidate source occupies the trusted venv mount point")
    venv_mount = checkout / "platform" / ".venv_platform"
    if venv_mount.exists() or venv_mount.is_symlink():
        raise GuardError("sandbox venv mount point is already occupied")
    venv_mount.mkdir(mode=0o755)
    info_dir = checkout / ".git" / "info"
    info_dir.mkdir(mode=0o755, exist_ok=True)
    _ensure_real_directory(info_dir)
    exclude = info_dir / "exclude"
    if exclude.exists() or exclude.is_symlink():
        info = exclude.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise GuardError("sandbox Git exclude file is unsafe")
        existing = exclude.read_text(encoding="utf-8")
    else:
        existing = ""
    if ".venv_platform" not in existing.splitlines():
        descriptor = os.open(
            exclude,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write("\n.venv_platform\n")
            stream.flush()
            os.fsync(stream.fileno())
    status = _git(checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if status:
        raise GuardError("sandbox candidate source is not clean after checkout")
    return checkout


def _candidate_host_tools_source_sha(repo_root: Path, candidate_sha: str) -> str:
    """Read the candidate's closed pin as data and require its commit ancestor."""

    pin_path = "platform/contracts/host_tools_pin.json"
    size_raw = _git(repo_root, "cat-file", "-s", f"{candidate_sha}:{pin_path}")
    try:
        pin_size = int(size_raw.decode("ascii", "strict").strip())
    except (UnicodeError, ValueError) as exc:
        raise GuardError("candidate host-tools pin size is malformed") from exc
    if not 1 <= pin_size <= 16_384:
        raise GuardError("candidate host-tools pin size is out of bounds")
    raw = _git(repo_root, "show", f"{candidate_sha}:{pin_path}")
    if len(raw) != pin_size:
        raise GuardError("candidate host-tools pin changed while it was read")
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate key")
            value[key] = item
        return value

    try:
        value = json.loads(raw.decode("ascii", "strict"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError) as exc:
        raise GuardError("candidate host-tools pin is malformed") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "repository", "host_tools_sha", "closure"}
        or type(value.get("schema")) is not int
        or value.get("schema") != 1
        or value.get("repository") != "StrayForest/old_sparky"
        or not _sha(value.get("host_tools_sha"))
        or not isinstance(value.get("closure"), list)
        or not 1 <= len(value["closure"]) <= 64
    ):
        raise GuardError("candidate host-tools pin identity is invalid")
    pin_sha = value["host_tools_sha"]
    merge_base = _git(
        repo_root, "merge-base", pin_sha, candidate_sha, check=False
    ).decode("ascii", "strict").strip()
    if merge_base != pin_sha:
        raise GuardError("candidate host-tools pin is not an exact source ancestor")
    return pin_sha


def _populate_sandbox_rootfs(
    jail: Path,
    *,
    candidate_checkout: Path,
    actionlint: Path,
    trusted_guard: Path,
    venv_path: Path,
    original_pidns: str,
    original_mountns: str,
) -> None:
    directory_modes = {
        "usr": 0o755,
        "root": 0o755,
        "etc": 0o755,
        "etc/alternatives": 0o755,
        "etc/nginx": 0o755,
        "etc/nginx/snippets": 0o755,
        "etc/pam.d": 0o755,
        "etc/ssl": 0o755,
        "etc/ssl/certs": 0o755,
        "etc/security": 0o755,
        "tmp": 0o1777,
        "run": 0o755,
        "dev": 0o755,
        "proc": 0o755,
        "var": 0o755,
        "opt": 0o755,
        "opt/trusted": 0o755,
        "opt/trusted/platform": 0o755,
        "opt/trusted/platform/tools": 0o755,
        "root/.cache": 0o755,
        "root/.cache/oldsparky": 0o755,
        "root/.cache/oldsparky/actionlint-1.7.12": 0o755,
        "root/.codex": 0o755,
        "root/.codex/task-scratch": 0o755,
    }
    for relative, mode in directory_modes.items():
        target = jail / relative
        target.mkdir(parents=True, mode=mode, exist_ok=True)
        _ensure_real_directory(target, mode=mode)
    for name in ("bin", "sbin", "lib", "lib64"):
        target = jail / name
        if target.exists() or target.is_symlink():
            raise GuardError("release sandbox base path is occupied")
        target.symlink_to(f"usr/{name}")
    pam = (
        b"auth sufficient pam_rootok.so\n"
        b"session required pam_limits.so\n"
        b"session required pam_unix.so\n"
    )
    for name in ("runuser", "runuser-l"):
        _write_sandbox_file(jail / "etc" / "pam.d" / name, pam)
    awk_alternative = jail / "etc" / "alternatives" / "awk"
    if awk_alternative.exists() or awk_alternative.is_symlink():
        raise GuardError("release sandbox awk alternative path is occupied")
    awk_alternative.symlink_to("/usr/bin/gawk")
    fixed_files = {
        "etc/passwd": b"root:x:0:0:root:/root:/bin/sh\nnobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n",
        "etc/group": b"root:x:0:\nnogroup:x:65534:\nnobody:x:65534:\n",
        "etc/shadow": b"root:!:19000:0:99999:7:::\nnobody:!:19000:0:99999:7:::\n",
        "etc/gshadow": b"root:!*::\nnogroup:!*::\nnobody:!*::\n",
        "etc/nsswitch.conf": b"passwd: files\ngroup: files\nshadow: files\ngshadow: files\nhosts: files\nnetworks: files\nprotocols: files\nservices: files\n",
        "etc/hosts": b"127.0.0.1 localhost\n::1 localhost\n",
        "etc/resolv.conf": b"# network is isolated; external names are intentionally unavailable\n",
        "etc/login.defs": b"UID_MIN 1000\nGID_MIN 1000\n",
        "etc/security/limits.conf": b"",
        "etc/machine-id": b"00000000000000000000000000000000\n",
        "etc/nginx/nginx.conf": (
            b"pid /run/nginx.pid;\n"
            b"error_log stderr notice;\n"
            b"events {}\n"
            b"http {\n"
            b"  access_log off;\n"
            b"  server { listen 127.0.0.1:18080; }\n"
            b"}\n"
        ),
        "etc/ssl/openssl.cnf": b"",
    }
    for relative, body in fixed_files.items():
        _write_sandbox_file(jail / relative, body, mode=0o444)
    try:
        rootfs_info = jail.lstat()
        namespace_marker = {
            "schema": 1,
            "original_pid_namespace_inode": int(original_pidns),
            "original_mount_namespace_inode": int(original_mountns),
            "rootfs_device": rootfs_info.st_dev,
            "rootfs_inode": rootfs_info.st_ino,
        }
    except ValueError as exc:
        raise GuardError("release sandbox original namespace identity is malformed") from exc
    _write_sandbox_file(
        jail / "etc" / "platform-release-sandbox-namespaces.json",
        _json_bytes(namespace_marker),
        mode=0o444,
    )
    os_release = jail / "etc" / "os-release"
    os_release.symlink_to("../usr/lib/os-release")
    _write_sandbox_file(jail / "opt" / "actionlint", actionlint.read_bytes(), mode=0o555)
    (jail / "root/.cache/oldsparky/actionlint-1.7.12/actionlint").symlink_to(
        "/opt/actionlint"
    )
    guard_target = jail / "opt/platform_release_test_pre_push_guard.py"
    _write_sandbox_file(guard_target, trusted_guard.read_bytes())
    _write_sandbox_file(
        jail / "opt/trusted/platform/tools/platform_task_scratch.py",
        _trusted_task_scratch().read_bytes(),
        mode=0o444,
    )

    repo_target = jail / "root/old_sparky"
    repo_target.mkdir(mode=0o755)
    _ensure_real_directory(repo_target)
    _ensure_real_directory(jail / "usr")
    _ensure_real_directory(jail / "etc")
    _ensure_real_directory(jail / "opt")
    _ensure_real_directory(jail / "dev")
    _ensure_real_directory(jail / "proc")
    _ensure_real_directory(jail / "tmp", mode=0o1777)
    _ensure_real_directory(jail / "run")
    _ensure_real_directory(jail / "var")

    _sandbox_mount(["/usr/bin/mount", "--bind", "/usr", str(jail / "usr")], reason="sandbox runtime mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(jail / "usr")], reason="sandbox runtime read-only mount failed")
    _sandbox_mount(["/usr/bin/mount", "-t", "tmpfs", "-o", "mode=0755,nosuid,nodev", "tmpfs", str(jail / "run")], reason="sandbox runtime directory mount failed")
    _sandbox_mount(
        [
            "/usr/bin/mount",
            "-t",
            "tmpfs",
            "-o",
            ",".join(SANDBOX_DEV_TMPFS_OPTIONS),
            "tmpfs",
            str(jail / "dev"),
        ],
        reason="sandbox device mount failed",
    )
    for name, device in SANDBOX_DEVICE_NODES:
        path = jail / "dev" / name
        os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(*device))
    (jail / "dev/fd").symlink_to("/proc/self/fd")
    (jail / "dev/ptmx").symlink_to("pts/ptmx")
    (jail / "dev/pts").mkdir(mode=0o755)
    _sandbox_mount(["/usr/bin/mount", "-t", "devpts", "-o", "nosuid,noexec,newinstance,ptmxmode=0666,mode=0620", "devpts", str(jail / "dev/pts")], reason="sandbox pseudo-terminal mount failed")
    (jail / "dev/shm").mkdir(mode=0o1777)
    _sandbox_mount(["/usr/bin/mount", "-t", "tmpfs", "-o", "mode=1777,nosuid,nodev", "tmpfs", str(jail / "dev/shm")], reason="sandbox shared-memory mount failed")
    _sandbox_mount(["/usr/bin/mount", "-t", "tmpfs", "-o", "mode=0755,nosuid,nodev", "tmpfs", str(jail / "var")], reason="sandbox variable-state mount failed")
    (jail / "var/tmp").mkdir(mode=0o1777)
    for relative in ("var/log", "var/lib", "var/cache"):
        (jail / relative).mkdir(mode=0o755)
    for relative in ("var/log/nginx", "var/lib/nginx", "var/lib/nginx/body"):
        path = jail / relative
        path.mkdir(mode=0o755, parents=True, exist_ok=True)
        _ensure_real_directory(path, mode=0o755)
    _sandbox_mount(["/usr/bin/mount", "-t", "tmpfs", "-o", "mode=1777,nosuid,nodev", "tmpfs", str(jail / "var/tmp")], reason="sandbox variable temporary mount failed")
    _create_private_run_lock_anchor(jail / "run/lock")
    (jail / "run/user").mkdir(mode=0o755)
    (jail / "var/lock").symlink_to("/run/lock")

    repo_target = jail / "root/old_sparky"
    _sandbox_mount(["/usr/bin/mount", "--bind", str(candidate_checkout), str(repo_target)], reason="candidate source mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(repo_target)], reason="candidate source read-only mount failed")
    venv_target = repo_target / "platform/.venv_platform"
    _sandbox_mount(["/usr/bin/mount", "--bind", str(venv_path), str(venv_target)], reason="trusted test environment mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(venv_target)], reason="trusted test environment read-only mount failed")
    _sandbox_mount(["/usr/bin/mount", "--bind", str(jail / "etc"), str(jail / "etc")], reason="sandbox system configuration mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(jail / "etc")], reason="sandbox system configuration read-only mount failed")
    _sandbox_mount(["/usr/bin/mount", "--bind", str(jail / "opt"), str(jail / "opt")], reason="sandbox tool mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(jail / "opt")], reason="sandbox tool read-only mount failed")
    _sandbox_mount(["/usr/bin/mount", "--bind", str(jail / "root/.cache"), str(jail / "root/.cache")], reason="sandbox cache mount failed")
    _sandbox_mount(["/usr/bin/mount", "-o", "remount,bind,ro", str(jail / "root/.cache")], reason="sandbox cache read-only mount failed")


def _remove_sandbox_tree(root: Path, identity: tuple[int, int, int, int]) -> None:
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or (info.st_dev, info.st_ino, info.st_uid, stat.S_IMODE(info.st_mode)) != identity
    ):
        raise GuardError("release sandbox cleanup identity changed")
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        entry = path.lstat()
        if entry.st_uid != 0 or entry.st_gid != 0:
            raise GuardError("release sandbox cleanup found an entry from another UID")
        if stat.S_ISDIR(entry.st_mode) and not stat.S_ISLNK(entry.st_mode):
            path.chmod(0o700)
            path.rmdir()
        else:
            path.unlink()
    root.chmod(0o700)
    root.rmdir()


def _reap_jail_processes() -> None:
    if os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1":
        raise GuardError("release process cleanup is outside the jail")
    own_pid = os.getpid()
    protected = {own_pid}
    current_pid = own_pid
    while current_pid > 1:
        status_path = Path("/proc") / str(current_pid) / "status"
        try:
            lines = status_path.read_text(encoding="ascii").splitlines()
        except OSError as exc:
            raise GuardError("release sandbox process ancestry is unavailable") from exc
        parent_line = next((line for line in lines if line.startswith("PPid:")), None)
        if parent_line is None:
            raise GuardError("release sandbox process ancestry is malformed")
        try:
            parent_pid = int(parent_line.split()[1])
        except (ValueError, IndexError) as exc:
            raise GuardError("release sandbox process ancestry is malformed") from exc
        if parent_pid <= 0 or parent_pid in protected:
            break
        protected.add(parent_pid)
        current_pid = parent_pid
    def signal_untrusted_children(signum: int) -> None:
        try:
            pids = sorted(
                (int(value) for value in os.listdir("/proc") if value.isdecimal()),
                reverse=True,
            )
        except OSError as exc:
            raise GuardError("release sandbox process inventory is unavailable") from exc
        for pid in pids:
            if pid in protected:
                continue
            try:
                os.kill(pid, signum)
            except ProcessLookupError:
                continue
            except PermissionError as exc:
                raise GuardError("release sandbox child could not be stopped") from exc

    signal_untrusted_children(signal.SIGTERM)
    time.sleep(0.1)
    for _ in range(10):
        signal_untrusted_children(signal.SIGKILL)
        while True:
            try:
                child_pid, _ = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                child_pid = 0
                break
            if child_pid == 0:
                break
        try:
            remaining = [
                value
                for value in os.listdir("/proc")
                if value.isdecimal() and int(value) not in protected
            ]
        except OSError as exc:
            raise GuardError("release sandbox process inventory is unavailable") from exc
        if not remaining:
            return
        time.sleep(0.1)
    raise GuardError("release sandbox left a child process running")


def _mountinfo_has_private_propagation(mountinfo: str) -> bool:
    for line in mountinfo.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            return False
        if len(fields) < 7 or separator < 6:
            return False
        optional = fields[6:separator]
        if any(
            field == "unbindable"
            or field.startswith(("shared:", "master:", "propagate_from:"))
            for field in optional
        ):
            return False
    return True


def _assert_outer_namespace_contract(
    *,
    current_netns: str,
    current_pidns: str,
    current_mountns: str,
    original_netns: str,
    original_pidns: str,
    original_mountns: str,
    kernel_pid1_netns: str,
    kernel_pid1_pidns: str,
    kernel_pid1_mountns: str,
    mountinfo: str,
) -> None:
    if (
        not all(
            value.isdecimal()
            for value in (
                current_netns,
                current_pidns,
                current_mountns,
                original_netns,
                original_pidns,
                original_mountns,
                kernel_pid1_netns,
                kernel_pid1_pidns,
                kernel_pid1_mountns,
            )
        )
        or original_netns != kernel_pid1_netns
        or original_pidns != kernel_pid1_pidns
        or original_mountns != kernel_pid1_mountns
        or current_netns == original_netns
        or current_pidns != original_pidns
        or current_mountns == original_mountns
        or not _mountinfo_has_private_propagation(mountinfo)
    ):
        raise GuardError("release outer namespace isolation is not verified")


def _assert_inner_namespace_contract(
    *,
    current_pidns: str,
    current_mountns: str,
    outer_pidns: str,
    outer_mountns: str,
    original_pidns: str,
    original_mountns: str,
    kernel_parent_pidns: str,
    kernel_parent_mountns: str,
    mountinfo: str,
) -> None:
    if (
        not all(
            value.isdecimal()
            for value in (
                current_pidns,
                current_mountns,
                outer_pidns,
                outer_mountns,
                original_pidns,
                original_mountns,
                kernel_parent_pidns,
                kernel_parent_mountns,
            )
        )
        or outer_pidns != original_pidns
        or outer_mountns == original_mountns
        or current_pidns == outer_pidns
        or current_mountns == outer_mountns
        or current_pidns == original_pidns
        or current_mountns == original_mountns
        or original_pidns != kernel_parent_pidns
        or original_mountns != kernel_parent_mountns
        or not _mountinfo_has_private_propagation(mountinfo)
    ):
        raise GuardError("release inner namespace isolation is not verified")


def _jail_execution_argv(
    operation: str,
    expected_suite_digest: str | None,
    diagnostic_selection_json: str | None = None,
) -> list[str]:
    cap_args = [
        "/usr/bin/setpriv",
        "--bounding-set=-all,+chown,+dac_override,+dac_read_search,+fowner,+fsetid,+kill,+setgid,+setuid",
        "--no-new-privs",
    ]
    base = [
        "/usr/bin/python3.12",
        "-I",
        "-B",
        "/opt/platform_release_test_pre_push_guard.py",
        "--repo-root",
        str(JAIL_REPO),
    ]
    if operation in {"plan", "preflight"}:
        jail_mode = "--_jail-plan" if operation == "plan" else "--_jail-preflight"
        return [*cap_args, *base, jail_mode]
    if operation in {"suite", "diagnostic"}:
        if not expected_suite_digest:
            raise GuardError("release suite digest is missing")
        suite_args = [
            "--_jail-suite",
            "--expected-suite-digest",
            expected_suite_digest,
        ]
        if operation == "diagnostic":
            selection = _decode_diagnostic_selection(diagnostic_selection_json)
            suite_args.extend(
                ("--diagnostic-selection-json", _json_bytes(selection).decode("ascii").rstrip("\n"))
            )
        return [
            *cap_args,
            str(JAIL_REPO / "platform/.venv_platform/bin/python"),
            *base[1:],
            *suite_args,
        ]
    raise GuardError("release sandbox operation is invalid")


def _write_pid1_proof_marker(root_info: os.stat_result) -> None:
    """Bind the verified PID 1 namespace/root to a read-only jail mount."""

    if os.getpid() != 1 or os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1":
        raise GuardError("release sandbox init marker is outside verified PID 1")
    mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
    if not _mountinfo_has_private_propagation(mountinfo):
        raise GuardError("release sandbox init marker mount namespace is not private")
    run_is_private_tmpfs = False
    for line in mountinfo.splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if len(fields) > separator + 1 and len(fields) >= 5:
            mountpoint = fields[4].replace("\\040", " ")
            if mountpoint == "/run" and fields[separator + 1] == "tmpfs":
                run_is_private_tmpfs = True
                break
    if not run_is_private_tmpfs:
        raise GuardError("release sandbox init marker is outside private runtime storage")
    run_mount = Path("/run")
    run_info = run_mount.lstat()
    if (
        stat.S_ISLNK(run_info.st_mode)
        or not stat.S_ISDIR(run_info.st_mode)
        or run_info.st_uid != 0
        or run_info.st_gid != 0
    ):
        raise GuardError("release sandbox init marker parent is unsafe")
    marker = Path(str(JAIL_INIT_MARKER))
    if marker.exists() or marker.is_symlink():
        raise GuardError("release sandbox init marker already exists")
    payload = {
        "schema": 1,
        "pid_namespace_inode": os.stat("/proc/self/ns/pid").st_ino,
        "mount_namespace_inode": os.stat("/proc/self/ns/mnt").st_ino,
        "rootfs_device": root_info.st_dev,
        "rootfs_inode": root_info.st_ino,
    }
    raw = _json_bytes(payload)
    descriptor = os.open(
        marker,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o444,
    )
    try:
        os.fchmod(descriptor, 0o444)
        os.fchown(descriptor, 0, 0)
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o444
        ):
            raise GuardError("release sandbox init marker metadata is unsafe")
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)
    run_fd = os.open(run_mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(run_fd)
    finally:
        os.close(run_fd)
    for argv, message in (
        (["/usr/bin/mount", "--bind", str(marker), str(marker)], "bind"),
        (["/usr/bin/mount", "-o", "remount,bind,ro", str(marker)], "make read-only"),
    ):
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            close_fds=True,
            env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
        )
        if result.returncode != 0:
            raise GuardError(f"release sandbox init marker could not {message}")
    mounted_readonly = False
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if len(fields) <= separator + 3 or len(fields) < 6:
            continue
        mountpoint = fields[4].replace("\\040", " ")
        if mountpoint == str(marker):
            options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
            mounted_readonly = "ro" in options
            break
    if not mounted_readonly:
        raise GuardError("release sandbox init marker mount is not read-only")


def _run_as_jail_init(
    argv: Sequence[str],
    child_env: dict[str, str],
    *,
    task_tmp_dir: Path | None = None,
    task_identity: tuple[int, int, int, int] | None = None,
    cross_uid_tmp_dir: Path | None = None,
    cross_uid_identity: tuple[int, int, int, int] | None = None,
) -> int:
    """Keep a trusted PID 1 in the jail to reap orphaned fixture children."""

    if (
        os.getpid() != 1
        or os.geteuid() != 0
        or os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1"
    ):
        raise GuardError("release sandbox init is outside the verified jail")
    pending_signal: int | None = None

    def forward_signal(signum: int, _frame: object) -> None:
        nonlocal pending_signal
        pending_signal = signum

    previous_handlers = {
        signum: signal.signal(signum, forward_signal)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }
    try:
        primary_pid = os.fork()
    except OSError as exc:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        if cross_uid_tmp_dir is not None:
            if cross_uid_identity is None:
                raise GuardError("cross-UID scratch identity is missing from jail PID 1") from exc
            _cleanup_pid1_cross_uid_scratch(cross_uid_tmp_dir, cross_uid_identity)
        if task_tmp_dir is not None:
            if task_identity is None:
                raise GuardError("suite task scratch identity is missing from jail PID 1") from exc
            _cleanup_pid1_task_scratch(task_tmp_dir, task_identity)
        raise GuardError("release sandbox init could not start its test process") from exc
    if primary_pid == 0:
        try:
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            os.setsid()
            os.execve(argv[0], list(argv), child_env)
        except BaseException:
            os._exit(127)
    primary_status: int | None = None
    cleanup_started: float | None = None
    kill_sent = False
    try:
        while True:
            while True:
                try:
                    child_pid, wait_status = os.waitpid(-1, os.WNOHANG)
                except ChildProcessError:
                    child_pid = 0
                    if primary_status is None:
                        raise GuardError("release sandbox init lost its test process")
                    break
                if child_pid == 0:
                    break
                if child_pid == primary_pid:
                    primary_status = wait_status

            if primary_status is None:
                if pending_signal is not None:
                    # The signal handler may run before the child creates its session.
                    signum = pending_signal
                    pending_signal = None
                    try:
                        os.killpg(primary_pid, signum)
                    except ProcessLookupError:
                        try:
                            os.kill(primary_pid, signum)
                        except ProcessLookupError:
                            pass
                time.sleep(0.02)
                continue

            remaining_pids = sorted(
                (int(value) for value in os.listdir("/proc") if value.isdecimal()),
                reverse=True,
            )
            remaining_pids = [pid for pid in remaining_pids if pid != 1]
            if not remaining_pids:
                if cross_uid_tmp_dir is not None:
                    if cross_uid_identity is None:
                        raise GuardError("cross-UID scratch identity is missing from jail PID 1")
                    _cleanup_pid1_cross_uid_scratch(
                        cross_uid_tmp_dir, cross_uid_identity
                    )
                if task_tmp_dir is not None:
                    if task_identity is None:
                        raise GuardError("suite task scratch identity is missing from jail PID 1")
                    _cleanup_pid1_task_scratch(task_tmp_dir, task_identity)
                status_code = os.waitstatus_to_exitcode(primary_status)
                return status_code if status_code >= 0 else 128 - status_code

            now = time.monotonic()
            if cleanup_started is None:
                cleanup_started = now
                cleanup_signal = signal.SIGTERM
            elif not kill_sent and now - cleanup_started >= 0.5:
                cleanup_signal = signal.SIGKILL
                kill_sent = True
            elif kill_sent and now - cleanup_started >= 3.0:
                raise GuardError("release sandbox init could not reap remaining children")
            else:
                cleanup_signal = None

            if cleanup_signal is not None:
                for pid in remaining_pids:
                    try:
                        os.kill(pid, cleanup_signal)
                    except ProcessLookupError:
                        continue
                    except PermissionError as exc:
                        raise GuardError("release sandbox init could not stop a child") from exc
            time.sleep(0.02)
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def _provision_jail_verification_lock(repo_root: Path) -> Path:
    _verify_jail_contract()
    if repo_root != JAIL_REPO:
        raise GuardError("private verification lock source root is not exact")
    run_mount = Path("/run")
    lock_parent = Path("/run/lock")
    run_info = run_mount.lstat()
    lock_info = lock_parent.lstat()
    if (
        stat.S_ISLNK(run_info.st_mode)
        or not stat.S_ISDIR(run_info.st_mode)
        or stat.S_ISLNK(lock_info.st_mode)
        or not stat.S_ISDIR(lock_info.st_mode)
        or lock_info.st_uid != 0
        or stat.S_IMODE(lock_info.st_mode) != SANDBOX_RUN_LOCK_MODE
    ):
        raise GuardError("private verification lock anchor is unsafe")
    if __package__:
        from .platform_verification_lock import (
            LOCK_PATH,
            provision_verification_lock,
        )
    else:
        tools_path = repo_root / "platform" / "tools"
        tools_info = tools_path.lstat()
        if stat.S_ISLNK(tools_info.st_mode) or not stat.S_ISDIR(tools_info.st_mode):
            raise GuardError("private verification lock module path is unsafe")
        sys.path.insert(0, str(tools_path))
        from platform_verification_lock import LOCK_PATH, provision_verification_lock

    expected_path = Path("/run/lock/oldsparky-platform-verification/oldsparky-platformdb-test.lock")
    if LOCK_PATH != expected_path:
        raise GuardError("private verification lock path is not fixed")
    return provision_verification_lock()


def _namespace_contract_self_test() -> None:
    private_mountinfo = "36 25 0:1 / / rw,relatime - ext4 /dev/root rw\n"
    _assert_outer_namespace_contract(
        current_netns="20",
        current_pidns="10",
        current_mountns="30",
        original_netns="10",
        original_pidns="10",
        original_mountns="10",
        kernel_pid1_netns="10",
        kernel_pid1_pidns="10",
        kernel_pid1_mountns="10",
        mountinfo=private_mountinfo,
    )
    refusals = (
        lambda: _assert_outer_namespace_contract(
            current_netns="10",
            current_pidns="10",
            current_mountns="10",
            original_netns="10",
            original_pidns="10",
            original_mountns="10",
            kernel_pid1_netns="10",
            kernel_pid1_pidns="10",
            kernel_pid1_mountns="10",
            mountinfo=private_mountinfo,
        ),
        lambda: _assert_outer_namespace_contract(
            current_netns="20",
            current_pidns="10",
            current_mountns="30",
            original_netns="10",
            original_pidns="10",
            original_mountns="10",
            kernel_pid1_netns="10",
            kernel_pid1_pidns="10",
            kernel_pid1_mountns="10",
            mountinfo="36 25 0:1 / / rw,relatime shared:1 - ext4 /dev/root rw\n",
        ),
        lambda: _assert_inner_namespace_contract(
            current_pidns="11",
            current_mountns="10",
            outer_pidns="10",
            outer_mountns="30",
            original_pidns="10",
            original_mountns="10",
            kernel_parent_pidns="10",
            kernel_parent_mountns="10",
            mountinfo=private_mountinfo,
        ),
    )
    for refuse in refusals:
        try:
            refuse()
        except GuardError:
            continue
        raise GuardError("namespace preflight accepted a mocked unsafe binding")


def _enter_jail(
    operation: str,
    expected_suite_digest: str | None,
    jail_root: Path,
    diagnostic_selection_json: str | None = None,
) -> int:
    if os.getpid() != 1:
        raise GuardError("release sandbox jail entry is not PID 1")
    outer_pidns = os.environ.get("PLATFORM_RELEASE_PREPUSH_OUTER_PIDNS")
    outer_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_OUTER_MOUNTNS")
    original_pidns = os.environ.get("PLATFORM_RELEASE_PREPUSH_ORIGINAL_PIDNS")
    original_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_ORIGINAL_MOUNTNS")
    if not outer_pidns:
        raise GuardError("release sandbox parent PID namespace identity is missing")
    if not outer_mountns:
        raise GuardError("release sandbox parent mount namespace identity is missing")
    if not original_pidns or not original_mountns:
        raise GuardError("release sandbox original namespace identity is missing")
    task_root_value = os.environ.get("TASK_OUTPUT_DIR")
    if not task_root_value:
        raise GuardError("release sandbox task scratch identity is missing")
    task_root = Path(task_root_value).absolute()
    expected_rootfs = task_root / "release-sandbox" / "rootfs"
    if jail_root.absolute() != expected_rootfs:
        raise GuardError("release sandbox rootfs path is not the task-owned jail")
    task_root_info = task_root.lstat()
    sandbox_info = (task_root / "release-sandbox").lstat()
    current_pidns = str(os.stat("/proc/self/ns/pid").st_ino)
    current_mountns = str(os.stat("/proc/self/ns/mnt").st_ino)
    kernel_parent_pidns = str(os.stat("/proc/1/ns/pid").st_ino)
    kernel_parent_mountns = str(os.stat("/proc/1/ns/mnt").st_ino)
    jail_info = jail_root.lstat()
    if (
        stat.S_ISLNK(jail_info.st_mode)
        or not stat.S_ISDIR(jail_info.st_mode)
        or jail_info.st_uid != 0
        or jail_info.st_gid != 0
        or stat.S_IMODE(jail_info.st_mode) != 0o755
        or stat.S_ISLNK(task_root_info.st_mode)
        or not stat.S_ISDIR(task_root_info.st_mode)
        or task_root_info.st_uid != 0
        or task_root_info.st_gid != 0
        or stat.S_IMODE(task_root_info.st_mode) != 0o700
        or stat.S_ISLNK(sandbox_info.st_mode)
        or not stat.S_ISDIR(sandbox_info.st_mode)
        or sandbox_info.st_uid != 0
        or sandbox_info.st_gid != 0
        or stat.S_IMODE(sandbox_info.st_mode) != 0o700
        or outer_pidns != original_pidns
        or outer_mountns == original_mountns
    ):
        raise GuardError("nested release sandbox namespace isolation is not verified")
    _assert_inner_namespace_contract(
        current_pidns=current_pidns,
        current_mountns=current_mountns,
        outer_pidns=outer_pidns,
        outer_mountns=outer_mountns,
        original_pidns=original_pidns,
        original_mountns=original_mountns,
        kernel_parent_pidns=kernel_parent_pidns,
        kernel_parent_mountns=kernel_parent_mountns,
        mountinfo=Path("/proc/self/mountinfo").read_text(encoding="ascii"),
    )
    os.chroot(jail_root)
    os.chdir("/")
    mounted = subprocess.run(
        ["/usr/bin/mount", "-n", "-t", "proc", "-o", "nosuid,nodev,noexec", "proc", "/proc"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    if mounted.returncode != 0:
        raise GuardError("nested release sandbox PID view could not be mounted")
    try:
        root_info = os.stat("/")
        init_root_info = os.stat("/proc/1/root")
    except OSError as exc:
        raise GuardError("nested release sandbox init root is unavailable") from exc
    if (root_info.st_dev, root_info.st_ino) != (init_root_info.st_dev, init_root_info.st_ino):
        raise GuardError("nested release sandbox init is outside the jail")
    _write_pid1_proof_marker(root_info)

    argv = _jail_execution_argv(
        operation, expected_suite_digest, diagnostic_selection_json
    )
    child_env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "ACTIONLINT_BIN": "/opt/actionlint",
        "PLATFORM_RELEASE_PREPUSH_JAIL": "1",
        "PLATFORM_RELEASE_PREPUSH_OUTER_PIDNS": outer_pidns,
        "PLATFORM_RELEASE_PREPUSH_OUTER_MOUNTNS": outer_mountns,
        "PLATFORM_RELEASE_PREPUSH_ORIGINAL_PIDNS": original_pidns,
        "PLATFORM_RELEASE_PREPUSH_ORIGINAL_MOUNTNS": original_mountns,
        "TASK_OUTPUT_DIR": task_root_value,
    }
    task_tmp_dir: Path | None = None
    task_identity: tuple[int, int, int, int] | None = None
    cross_uid_tmp_dir: Path | None = None
    cross_uid_identity: tuple[int, int, int, int] | None = None
    if operation in {"suite", "diagnostic"}:
        task_tmp_dir, task_identity = _create_pid1_task_scratch()
        cross_uid_tmp_dir, cross_uid_identity = _create_pid1_cross_uid_scratch()
        child_env.update({
            "TASK_OUTPUT_DIR": str(task_tmp_dir),
            "OLDSPARKY_TASK_SCRATCH": str(task_tmp_dir),
            "TMPDIR": str(task_tmp_dir),
            "TMP": str(task_tmp_dir),
            "TEMP": str(task_tmp_dir),
            "XDG_CACHE_HOME": str(task_tmp_dir / "xdg-cache"),
            "npm_config_cache": str(task_tmp_dir / "npm-cache"),
            "PIP_CACHE_DIR": str(task_tmp_dir / "pip-cache"),
            "PYTHONPYCACHEPREFIX": str(task_tmp_dir / "python-bytecode"),
            "PLATFORM_RELEASE_TASK_IDENTITY": _json_bytes(list(task_identity)).decode("ascii").rstrip("\n"),
            "PLATFORM_RELEASE_CROSS_UID_TMP": str(cross_uid_tmp_dir),
            "PLATFORM_RELEASE_CROSS_UID_IDENTITY": _json_bytes(
            list(cross_uid_identity)
            ).decode("ascii").rstrip("\n"),
        })
    return _run_as_jail_init(
        argv,
        child_env,
        task_tmp_dir=task_tmp_dir,
        task_identity=task_identity,
        cross_uid_tmp_dir=cross_uid_tmp_dir,
        cross_uid_identity=cross_uid_identity,
    )


def _sandbox_plan(
    repo_root: Path,
    *,
    candidate_sha: str,
    local_branch: str,
) -> dict[str, Any]:
    payload = _run_sandbox_operation(
        repo_root,
        candidate_sha=candidate_sha,
        local_branch=local_branch,
        operation="plan",
    )
    return _validate_sandbox_plan(payload.stdout)


def _validate_sandbox_plan(payload: object) -> dict[str, Any]:
    required = {
        "schema",
        "modules",
        "local_ids",
        "hosted_ids",
        "local_by_contour",
        "local_count",
        "hosted_required_count",
        "local_test_id_digest",
        "hosted_test_id_digest",
        "catalog_sha256",
        "suite_digest",
        "hosted_requirement",
    }
    if not isinstance(payload, dict):
        root_type = type(payload).__name__
        raise GuardError(f"sandbox release test plan schema is malformed: root_type={root_type}")
    actual = set(payload)
    if actual != required:
        missing = ",".join(sorted(required - actual)) or "none"
        unexpected = ",".join(sorted(key for key in actual - required if isinstance(key, str))) or "none"
        raise GuardError(
            "sandbox release test plan schema keys differ:"
            f"missing={missing}:unexpected={unexpected}"
        )
    modules = payload["modules"]
    local_ids = payload["local_ids"]
    hosted_ids = payload["hosted_ids"]
    local_by_contour = payload["local_by_contour"]
    def valid_id_list(value: object) -> bool:
        return isinstance(value, list) and all(
            isinstance(item, str)
            and len(item) <= 512
            and TEST_ID_RE.fullmatch(item) is not None
            for item in value
        )
    checks = {
        "schema_version": payload.get("schema") == SCHEMA_VERSION,
        "module_list": isinstance(modules, list)
        and all(isinstance(item, str) for item in modules),
        "local_ids": valid_id_list(local_ids),
        "hosted_ids": valid_id_list(hosted_ids),
        "contour_ids": isinstance(local_by_contour, dict)
        and all(
            isinstance(key, str) and valid_id_list(value)
            for key, value in local_by_contour.items()
        ),
        "id_limit": isinstance(local_ids, list)
        and isinstance(hosted_ids, list)
        and len(local_ids) + len(hosted_ids) <= 10000,
        "module_order": isinstance(modules, list)
        and all(isinstance(item, str) for item in modules)
        and modules == sorted(set(modules)),
        "local_count": type(payload.get("local_count")) is int
        and isinstance(local_ids, list)
        and payload["local_count"] == len(local_ids),
        "hosted_count": type(payload.get("hosted_required_count")) is int
        and isinstance(hosted_ids, list)
        and payload["hosted_required_count"] == len(hosted_ids),
        "digests": all(
            _sha256(payload.get(field))
            for field in (
                "local_test_id_digest",
                "hosted_test_id_digest",
                "catalog_sha256",
                "suite_digest",
            )
        ),
        "hosted_requirement": payload.get("hosted_requirement")
        == "exact-SHA Platform security and build before site deployment or PR merge",
        "payload_size": len(_json_bytes(payload)) <= 1_000_000,
    }
    failed_checks = ",".join(key for key, passed in checks.items() if not passed)
    if failed_checks:
        raise GuardError(f"sandbox release test plan fields are malformed:{failed_checks}")
    if local_ids != sorted(set(local_ids)) or hosted_ids != sorted(set(hosted_ids)) or set(local_ids) & set(hosted_ids):
        raise GuardError("sandbox release test plan ownership is not closed")
    if set(local_ids + hosted_ids) != (
        {item for values in payload["local_by_contour"].values() for item in values}
        | set(hosted_ids)
    ) or sum(len(values) for values in payload["local_by_contour"].values()) != len(local_ids):
        raise GuardError("sandbox release test plan contours are incomplete")
    return payload


def register_reviewed_candidate(repo_root: Path, candidate_sha: str) -> dict[str, Any]:
    """Register one exact reviewed local worktree commit for guarded pushes."""

    if os.geteuid() != 0:
        raise GuardError("trusted release worktree registration requires root ownership")
    if not _sha(candidate_sha):
        raise GuardError("candidate SHA is malformed")
    repo_root = repo_root.resolve()
    _validate_git_configuration(repo_root)
    top = Path(
        _git(repo_root, "rev-parse", "--show-toplevel").decode("utf-8", "strict").strip()
    ).resolve()
    if top != repo_root:
        raise GuardError("registration path is not a worktree root")
    head = _git(repo_root, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    branch = _git(repo_root, "symbolic-ref", "-q", "HEAD", check=False).decode(
        "utf-8", "strict"
    ).strip()
    status = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if head != candidate_sha or not branch.startswith("refs/heads/") or status:
        raise GuardError("reviewed candidate is not a clean exact branch HEAD")
    plan = _sandbox_plan(
        repo_root,
        candidate_sha=candidate_sha,
        local_branch=branch.removeprefix("refs/heads/"),
    )
    common_dir = _resolve_common_dir(repo_root)
    registrations = _prepare_registration_dir(common_dir)
    payload = {
        "schema": SCHEMA_VERSION,
        "status": "reviewed_local_worktree",
        "candidate_sha": candidate_sha,
        "worktree_path": str(repo_root),
        "local_branch": branch,
        "suite_digest": plan["suite_digest"],
    }
    path = _registration_path(registrations, candidate_sha)
    encoded = _json_bytes(payload)
    try:
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except FileExistsError:
        if _read_closed_json(path) != payload:
            raise GuardError("candidate SHA already has a different worktree registration")
    else:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(registrations, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return payload


def _verify_registered_worktree(
    common_dir: Path,
    *,
    repo_root: Path,
    branch: str,
    candidate_sha: str,
    suite_digest: str,
) -> None:
    registrations = _prepare_registration_dir(common_dir)
    payload = _read_closed_json(_registration_path(registrations, candidate_sha))
    expected = {
        "schema": SCHEMA_VERSION,
        "status": "reviewed_local_worktree",
        "candidate_sha": candidate_sha,
        "worktree_path": str(repo_root.resolve()),
        "local_branch": branch,
        "suite_digest": suite_digest,
    }
    if payload != expected:
        raise GuardError("candidate does not match an exact reviewed worktree registration")


def _receipt_path(receipts: Path, base_sha: str, candidate_sha: str, suite_digest: str) -> Path:
    return receipts / f"{base_sha}-{candidate_sha}-{suite_digest}.json"


def _read_receipt(path: Path, expected: dict[str, Any]) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != 0
        or info.st_nlink != 1
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_size > 65536
    ):
        raise GuardError("cached release pre-push receipt metadata is unsafe")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise GuardError("cached release pre-push receipt exceeds its bound")
        payload = json.loads(raw.decode("ascii"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("cached release pre-push receipt is malformed") from exc
    return (
        isinstance(payload, dict)
        and payload.get("schema") == SCHEMA_VERSION
        and payload.get("status") == "local_passed"
        and payload.get("base_sha") == expected["base_sha"]
        and payload.get("candidate_sha") == expected["candidate_sha"]
        and payload.get("suite_digest") == expected["suite_digest"]
        and payload.get("changed_paths_digest") == expected["changed_paths_digest"]
        and payload.get("local_test_id_digest") == expected["local_test_id_digest"]
        and payload.get("hosted_test_id_digest") == expected["hosted_test_id_digest"]
        and payload.get("hosted_required_count") == expected["hosted_required_count"]
    )


def _write_receipt(path: Path, payload: dict[str, Any]) -> None:
    encoded = _json_bytes(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        if _read_receipt(path, payload):
            return
        raise GuardError("conflicting release pre-push receipt already exists")
    except OSError as exc:
        raise GuardError("cannot create release pre-push receipt") from exc
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise GuardError("new release pre-push receipt metadata is unsafe")
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def _connect_redis(port: int, deadline: float) -> bool:
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25) as client:
                client.sendall(b"*1\r\n$4\r\nPING\r\n")
                return client.recv(64) == b"+PONG\r\n"
        except OSError:
            time.sleep(0.05)
    return False


def _gate_env(
    platform_root: Path,
    env_file: Path,
    *,
    cross_uid_tmp_dir: Path,
) -> dict[str, str]:
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PLATFORM_SHARED_DIR": str(platform_root),
        "PLATFORM_ENV_FILE": str(env_file),
        "PLATFORM_ENVIRONMENT": "test",
        "PLATFORM_DB_SCHEMA": "platform",
        "PLATFORM_DATABASE_URL": "postgresql://test:test@127.0.0.1:1/platformdb_test",
        "PLATFORM_REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/15",
        # Ruff otherwise defaults to a project-local .ruff_cache, but the
        # candidate checkout is read-only inside the release jail.
        "RUFF_CACHE_DIR": str(cross_uid_tmp_dir / "ruff-cache"),
        # A few root-owned contracts deliberately drop to a service identity.
        # Their temporary fixture parents must remain traversable by that UID.
        "TMPDIR": str(cross_uid_tmp_dir),
        "TMP": str(cross_uid_tmp_dir),
        "TEMP": str(cross_uid_tmp_dir),
    }
    for key in (
        "TASK_OUTPUT_DIR",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "PIP_CACHE_DIR",
        "NPM_CONFIG_CACHE",
        "PLAYWRIGHT_BROWSERS_PATH",
    ):
        value = os.environ.get(key)
        if value:
            env[key] = value
    actionlint = os.environ.get("ACTIONLINT_BIN") or "/root/.cache/oldsparky/actionlint-1.7.12/actionlint"
    if actionlint:
        actionlint_path = Path(actionlint)
        try:
            info = actionlint_path.lstat()
        except OSError as exc:
            raise GuardError("pinned actionlint is unavailable") from exc
        if (
            not actionlint_path.is_absolute()
            or stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) & 0o022
            or not os.access(actionlint_path, os.X_OK)
        ):
            raise GuardError("pinned actionlint metadata is unsafe")
        env["ACTIONLINT_BIN"] = str(actionlint_path)
    return env


def _run_gate(
    repo_root: Path,
    *,
    python: Path,
    env_file: Path,
    contour: str,
    cross_uid_tmp_dir: Path,
    test_ids: Sequence[str] | None = None,
    diagnostic: bool = False,
) -> int:
    platform_root = repo_root / "platform"
    if contour in {"docs", "python-quality", "release-runtime", "verification-contract"}:
        gate = [str(python), "tools/platform_verify.py", contour]
    else:
        if not test_ids:
            raise GuardError("release test contour is empty")
        gate = [
            "tools/platform_run_tests.sh",
            "--contour",
            contour,
            "--focused",
            *test_ids,
        ]
    quiet = [
        str(platform_root / "tools" / "platform_run_quiet.sh"),
        f"Release pre-push {contour}",
        "--",
        *gate,
    ]
    try:
        if diagnostic:
            process = subprocess.Popen(
                quiet,
                cwd=platform_root,
                env=_gate_env(platform_root, env_file, cross_uid_tmp_dir=cross_uid_tmp_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
            captured = bytearray()
            assert process.stdout is not None
            while True:
                chunk = process.stdout.read(8192)
                if not chunk:
                    break
                captured.extend(chunk)
                if len(captured) > DIAGNOSTIC_CAPTURE_MAX_BYTES:
                    del captured[: len(captured) - DIAGNOSTIC_CAPTURE_MAX_BYTES]
            result_code = process.wait()
            summary_lines = _diagnostic_failure_lines(bytes(captured))
            print(
                _json_bytes(
                    {
                        "status": "diagnostic_gate_passed" if result_code == 0 else "diagnostic_gate_failed",
                        "contour": contour,
                        "failure_lines": summary_lines,
                        "captured_bytes_limit": DIAGNOSTIC_CAPTURE_MAX_BYTES,
                    }
                ).decode("ascii"),
                end="",
                flush=True,
            )
            return result_code
        result = subprocess.run(
            quiet,
            cwd=platform_root,
            env=_gate_env(platform_root, env_file, cross_uid_tmp_dir=cross_uid_tmp_dir),
            check=False,
            close_fds=True,
        )
    except OSError as exc:
        raise GuardError("canonical release test runner could not start") from exc
    return result.returncode


def _diagnostic_failure_lines(raw: bytes) -> list[str]:
    try:
        lines = raw.decode("utf-8", "replace").splitlines()
    except Exception:
        return ["diagnostic output could not be decoded"]
    selected: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if (
            re.search(r"\(tests\.test_platform_[^)]+\)\s+\.\.\.\s+(?:FAIL|ERROR)$", stripped)
            or re.match(r"(?:FAIL|ERROR):\s+[^\s]+\s+\(tests\.test_platform_", stripped)
            or re.match(r"(?:AssertionError|[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)):\s*", stripped)
            or re.match(r"(?:error|warning):\s+\S", stripped, re.IGNORECASE)
            or re.match(r"[^:\s][^:]*:\d+:\d+:\s+[A-Z][A-Z0-9]+\s+\S", stripped)
            or re.match(r"Found\s+\d+\s+errors?\b", stripped)
        ):
            selected.append(stripped[:360])
            if len(selected) >= DIAGNOSTIC_SUMMARY_MAX_LINES:
                break
    return selected


def _stop_owned_process(process: subprocess.Popen[bytes]) -> None:
    """Stop only the exact disposable child process created by this run."""
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _test_module(test_id: str) -> str:
    parts = test_id.split(".")
    if len(parts) < 4 or parts[0] != "tests" or not parts[1].startswith("test_platform_"):
        raise GuardError("catalog release test identifier is malformed")
    return parts[1]


def _module_test_batches(module: str, test_ids: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    batch_size = (
        RECOVERY_BOUNDARY_TEST_BATCH_SIZE
        if module == "test_platform_release_recovery_boundaries"
        else max(len(test_ids), 1)
    )
    return tuple(
        tuple(test_ids[offset : offset + batch_size])
        for offset in range(0, len(test_ids), batch_size)
    )


def _run_suite_in_network_namespace(
    repo_root: Path,
    plan: dict[str, Any],
    *,
    local_branch: str,
) -> None:
    result = _run_sandbox_operation(
        repo_root,
        candidate_sha=plan["candidate_sha"],
        local_branch=local_branch,
        operation="suite",
        expected_suite_digest=plan["suite_digest"],
    )
    if result.returncode != 0:
        raise GuardError("isolated release test suite failed")


def _run_sandbox_operation(
    repo_root: Path,
    *,
    candidate_sha: str,
    local_branch: str,
    operation: str,
    expected_suite_digest: str | None = None,
    diagnostic_selection_json: str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    if os.geteuid() != 0:
        raise GuardError("release test sandbox requires the reviewed root launcher")
    if operation not in {"plan", "suite", "diagnostic", "preflight"} or not _sha(candidate_sha):
        raise GuardError("release sandbox request is malformed")
    if operation == "diagnostic":
        _decode_diagnostic_selection(diagnostic_selection_json)
    elif diagnostic_selection_json is not None:
        raise GuardError("release diagnostic selection was supplied to a non-diagnostic operation")
    task_runner = _trusted_task_scratch()
    unshare = shutil.which("unshare", path="/usr/bin:/bin")
    if unshare is None:
        raise GuardError("mount, PID and network namespace support is unavailable")
    actionlint = _validated_actionlint()
    trusted_guard = Path(__file__).resolve()
    parent_netns = str(os.stat("/proc/self/ns/net").st_ino)
    parent_pidns = str(os.stat("/proc/self/ns/pid").st_ino)
    parent_mountns = str(os.stat("/proc/self/ns/mnt").st_ino)
    command = [
        unshare,
        "--mount",
        "--propagation",
        "private",
        "--net",
        "--fork",
        sys.executable,
        str(task_runner),
        "--isolate-caches",
        "--",
        sys.executable,
        str(trusted_guard),
        "--repo-root",
        str(repo_root),
        "--candidate-sha",
        candidate_sha,
        "--local-branch",
        local_branch,
        "--_sandbox-container",
        "--sandbox-operation",
        operation,
    ]
    if expected_suite_digest:
        command.extend(("--expected-suite-digest", expected_suite_digest))
    if diagnostic_selection_json is not None:
        command.extend(("--diagnostic-selection-json", diagnostic_selection_json))
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "ACTIONLINT_BIN": str(actionlint),
        "PLATFORM_RELEASE_PREPUSH_PARENT_NETNS": parent_netns,
        "PLATFORM_RELEASE_PREPUSH_PARENT_PIDNS": parent_pidns,
        "PLATFORM_RELEASE_PREPUSH_PARENT_MOUNTNS": parent_mountns,
        "PLATFORM_RELEASE_PREPUSH_HOST_PID1_MOUNTNS": str(os.stat("/proc/1/ns/mnt").st_ino),
    }
    try:
        result = subprocess.run(
            command,
            cwd="/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if operation in {"plan", "preflight"} else None,
            stderr=subprocess.PIPE if operation in {"plan", "preflight"} else None,
            check=False,
            close_fds=True,
        )
    except OSError as exc:
        raise GuardError("release sandbox launcher could not start") from exc
    if operation in {"plan", "preflight"} and result.returncode == 0:
        try:
            raw = result.stdout
            if len(raw) > 1_000_000 or not raw.endswith(b"\n"):
                raise ValueError("sandbox plan output is out of bounds")
            payload = json.loads(raw.decode("ascii"))
        except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise GuardError("sandbox release test plan output is malformed") from exc
        result.stdout = payload  # type: ignore[assignment]
    if result.returncode != 0:
        if operation in {"plan", "preflight"}:
            stderr_lines = result.stderr.decode("ascii", "ignore").splitlines()
            for line in stderr_lines:
                match = re.fullmatch(r"RELEASE_PRE_PUSH status=blocked reason=([^\s]+)", line)
                if match:
                    reason = re.sub(r"[^a-z0-9_]+", "_", match.group(1).lower()).strip("_")
                    raise GuardError(f"isolated release sandbox blocked: {reason}")
            diagnostics = " ".join(stderr_lines).lower()
            if "operation not permitted" in diagnostics:
                raise GuardError("isolated release namespace setup was denied by the host")
            if "unrecognized option" in diagnostics or "invalid option" in diagnostics:
                raise GuardError("isolated release namespace launcher rejected its options")
            if "task scratch cleanup refused" in diagnostics:
                raise GuardError("isolated release task scratch could not be retired")
            if "traceback" in diagnostics:
                for line in reversed(stderr_lines):
                    match = re.fullmatch(r"([A-Z][A-Za-z0-9_]*(?:Error|Exception))(?::.*)?", line.strip())
                    if match:
                        error_type = re.sub(r"[^a-z0-9_]+", "_", match.group(1).lower()).strip("_")
                        raise GuardError(f"isolated release launcher exception: {error_type}")
                raise GuardError("isolated release launcher raised an internal exception")
            category = "empty_stderr" if not result.stderr else "unclassified_stderr"
            raise GuardError(
                f"isolated release sandbox failed with exit {result.returncode}: {category}"
            )
        raise GuardError("isolated release sandbox could not complete its operation")
    return result


def _sandbox_container(
    repo_root: Path,
    *,
    candidate_sha: str,
    local_branch: str,
    operation: str,
    expected_suite_digest: str | None,
    diagnostic_selection_json: str | None,
) -> int:
    task_root_value = os.environ.get("TASK_OUTPUT_DIR")
    if not task_root_value:
        raise GuardError("trusted task scratch did not provide its output directory")
    task_root = Path(task_root_value)
    info = task_root.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise GuardError("trusted task scratch metadata is unsafe")
    current_netns = str(os.stat("/proc/self/ns/net").st_ino)
    current_pidns = str(os.stat("/proc/self/ns/pid").st_ino)
    current_mountns = str(os.stat("/proc/self/ns/mnt").st_ino)
    kernel_pid1_netns = str(os.stat("/proc/1/ns/net").st_ino)
    kernel_pid1_pidns = str(os.stat("/proc/1/ns/pid").st_ino)
    kernel_pid1_mountns = str(os.stat("/proc/1/ns/mnt").st_ino)
    parent_netns = os.environ.get("PLATFORM_RELEASE_PREPUSH_PARENT_NETNS")
    parent_pidns = os.environ.get("PLATFORM_RELEASE_PREPUSH_PARENT_PIDNS")
    parent_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_PARENT_MOUNTNS")
    host_pid1_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_HOST_PID1_MOUNTNS")
    if not all((parent_netns, parent_pidns, parent_mountns, host_pid1_mountns)):
        raise GuardError("release tests did not enter private mount and network namespaces")
    if operation == "diagnostic":
        _decode_diagnostic_selection(diagnostic_selection_json)
    elif diagnostic_selection_json is not None:
        raise GuardError("release diagnostic selection was supplied to a non-diagnostic operation")
    if host_pid1_mountns != kernel_pid1_mountns:
        raise GuardError("release sandbox host mount namespace binding changed")
    _assert_outer_namespace_contract(
        current_netns=current_netns,
        current_pidns=current_pidns,
        current_mountns=current_mountns,
        original_netns=parent_netns,
        original_pidns=parent_pidns,
        original_mountns=parent_mountns,
        kernel_pid1_netns=kernel_pid1_netns,
        kernel_pid1_pidns=kernel_pid1_pidns,
        kernel_pid1_mountns=kernel_pid1_mountns,
        mountinfo=Path("/proc/self/mountinfo").read_text(encoding="ascii"),
    )
    ip = shutil.which("ip", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if ip is None:
        raise GuardError("private loopback setup tool is unavailable")
    link_setup = subprocess.run(
        [ip, "link", "set", "lo", "up"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    if link_setup.returncode != 0:
        raise GuardError("private loopback setup failed")
    venv_path = _resolve_common_dir(repo_root).parent / "platform" / ".venv_platform"
    venv_info = venv_path.lstat()
    if stat.S_ISLNK(venv_info.st_mode) or not stat.S_ISDIR(venv_info.st_mode) or venv_info.st_uid != 0:
        raise GuardError("trusted release test environment is unavailable")
    actionlint = _validated_actionlint()
    trusted_guard = Path(__file__).resolve()
    sandbox = task_root / "release-sandbox"
    sandbox.mkdir(mode=0o700)
    sandbox_info = sandbox.lstat()
    identity = (
        sandbox_info.st_dev,
        sandbox_info.st_ino,
        sandbox_info.st_uid,
        stat.S_IMODE(sandbox_info.st_mode),
    )
    jail = sandbox / "rootfs"
    mount_attempted = False
    try:
        jail.mkdir(mode=0o755)
        checkout = _create_sandbox_checkout(
            repo_root,
            candidate_sha=candidate_sha,
            local_branch=local_branch,
            task_root=sandbox,
        )
        mount_attempted = True
        _populate_sandbox_rootfs(
            jail,
            candidate_checkout=checkout,
            actionlint=actionlint,
            trusted_guard=trusted_guard,
            venv_path=venv_path,
            original_pidns=parent_pidns or "",
            original_mountns=parent_mountns or "",
        )
        jail_env = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME": "/root",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "ACTIONLINT_BIN": "/opt/actionlint",
            "PLATFORM_RELEASE_PREPUSH_JAIL": "1",
            "PLATFORM_RELEASE_PREPUSH_OUTER_PIDNS": current_pidns,
            "PLATFORM_RELEASE_PREPUSH_OUTER_MOUNTNS": current_mountns,
            "PLATFORM_RELEASE_PREPUSH_ORIGINAL_PIDNS": parent_pidns or "",
            "PLATFORM_RELEASE_PREPUSH_ORIGINAL_MOUNTNS": parent_mountns or "",
            "TASK_OUTPUT_DIR": str(task_root),
        }
        if operation == "plan":
            jail_args = ["--_jail-plan"]
        elif operation == "preflight":
            jail_args = ["--_jail-preflight"]
        else:
            jail_args = ["--_jail-suite", "--expected-suite-digest", expected_suite_digest or ""]
        if operation == "diagnostic":
            jail_args.extend(("--diagnostic-selection-json", diagnostic_selection_json or ""))
        command = [
            "/usr/bin/unshare",
            "--mount",
            "--propagation",
            "private",
            "--pid",
            "--fork",
            "/usr/bin/python3.12",
            "-I",
            "-B",
            str(trusted_guard),
            "--repo-root",
            str(JAIL_REPO),
            "--jail-root",
            str(jail),
            "--_jail-enter",
            "--sandbox-operation",
            operation,
            *jail_args,
        ]
        launched = subprocess.run(
            command,
            cwd="/",
            env=jail_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if operation in {"plan", "preflight"} else None,
            stderr=subprocess.PIPE if operation in {"plan", "preflight"} else None,
            check=False,
            close_fds=True,
        )
        if launched.returncode != 0:
            if launched.stderr:
                sys.stderr.buffer.write(launched.stderr[-8192:])
                sys.stderr.buffer.flush()
            return launched.returncode
        if operation in {"plan", "preflight"}:
            sys.stdout.buffer.write(launched.stdout)
            sys.stdout.buffer.flush()
        return 0
    finally:
        if mount_attempted:
            mount_targets: set[str] = set()
            for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
                fields = line.split()
                if len(fields) >= 5:
                    target = fields[4].replace("\\040", " ")
                    if target == str(jail) or target.startswith(f"{jail}/"):
                        mount_targets.add(target)
            for target in sorted(mount_targets, key=lambda value: (value.count("/"), len(value)), reverse=True):
                unmounted = subprocess.run(
                    ["/usr/bin/umount", "-n", target],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    close_fds=True,
                )
                if unmounted.returncode != 0:
                    raise GuardError(f"release sandbox mount could not be retired: {Path(target).name}")
            for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
                fields = line.split()
                if len(fields) >= 5:
                    target = fields[4].replace("\\040", " ")
                    if target == str(jail) or target.startswith(f"{jail}/"):
                        raise GuardError("release sandbox mount cleanup left a mounted path")
        _remove_sandbox_tree(sandbox, identity)


def _verify_jail_contract() -> None:
    if os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1" or os.geteuid() != 0:
        raise GuardError("release tests are outside the isolated privileged runner")
    outer_pidns = os.environ.get("PLATFORM_RELEASE_PREPUSH_OUTER_PIDNS")
    outer_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_OUTER_MOUNTNS")
    original_pidns = os.environ.get("PLATFORM_RELEASE_PREPUSH_ORIGINAL_PIDNS")
    original_mountns = os.environ.get("PLATFORM_RELEASE_PREPUSH_ORIGINAL_MOUNTNS")
    current_pidns = str(os.stat("/proc/self/ns/pid").st_ino)
    current_mountns = str(os.stat("/proc/self/ns/mnt").st_ino)
    if not outer_pidns or not outer_pidns.isdecimal() or outer_pidns == current_pidns:
        raise GuardError("release sandbox PID namespace is not nested")
    if not outer_mountns or not outer_mountns.isdecimal() or outer_mountns == current_mountns:
        raise GuardError("release sandbox mount namespace is not nested")
    if (
        not original_pidns
        or not original_pidns.isdecimal()
        or original_pidns == current_pidns
        or not original_mountns
        or not original_mountns.isdecimal()
        or original_mountns == current_mountns
        or outer_pidns != original_pidns
        or outer_mountns == original_mountns
    ):
        raise GuardError("release sandbox original namespace identity is invalid")
    if not _mountinfo_has_private_propagation(Path("/proc/self/mountinfo").read_text(encoding="ascii")):
        raise GuardError("release sandbox mount propagation is not private")
    status: dict[str, str] = {}
    for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
        key, separator, value = line.partition(":")
        if separator and key in {"CapEff", "CapBnd", "NoNewPrivs"}:
            status[key] = value.strip()
    allowed_caps = {0, 1, 2, 3, 4, 5, 6, 7}
    allowed_mask = sum(1 << capability for capability in allowed_caps)
    try:
        effective = int(status["CapEff"], 16)
        bounding = int(status["CapBnd"], 16)
    except (KeyError, ValueError) as exc:
        raise GuardError("release sandbox capability state is unavailable") from exc
    if effective & ~allowed_mask or bounding & ~allowed_mask or status.get("NoNewPrivs") != "1":
        raise GuardError("release sandbox retained an unsafe capability")

    root_info = os.stat("/")
    marker_path = Path("/etc/platform-release-sandbox-namespaces.json")
    try:
        marker_before = marker_path.lstat()
        marker_raw = marker_path.read_bytes()
        marker_after = marker_path.lstat()
    except OSError as exc:
        raise GuardError("release sandbox original namespace marker is unavailable") from exc
    if (
        stat.S_ISLNK(marker_before.st_mode)
        or not stat.S_ISREG(marker_before.st_mode)
        or marker_before.st_uid != 0
        or marker_before.st_gid != 0
        or stat.S_IMODE(marker_before.st_mode) != 0o444
        or marker_before.st_nlink != 1
        or marker_before.st_size > 1024
        or (marker_before.st_dev, marker_before.st_ino)
        != (marker_after.st_dev, marker_after.st_ino)
    ):
        raise GuardError("release sandbox original namespace marker metadata is unsafe")
    try:
        marker_payload = json.loads(marker_raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("release sandbox original namespace marker is malformed") from exc
    if (
        not isinstance(marker_payload, dict)
        or set(marker_payload)
        != {
            "schema",
            "original_pid_namespace_inode",
            "original_mount_namespace_inode",
            "rootfs_device",
            "rootfs_inode",
        }
        or marker_payload.get("schema") != 1
        or type(marker_payload.get("original_pid_namespace_inode")) is not int
        or type(marker_payload.get("original_mount_namespace_inode")) is not int
        or type(marker_payload.get("rootfs_device")) is not int
        or type(marker_payload.get("rootfs_inode")) is not int
        or _json_bytes(marker_payload) != marker_raw
        or marker_payload.get("original_pid_namespace_inode")
        != int(original_pidns)
        or marker_payload.get("original_mount_namespace_inode") != int(original_mountns)
    ):
        raise GuardError("release sandbox original namespace marker does not match the launcher")
    init_mount_readonly = False
    run_mount_is_tmpfs = False
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        fields = line.split()
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if len(fields) < 6 or len(fields) <= separator + 3:
            continue
        mountpoint = fields[4].replace("\\040", " ")
        mount_options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
        filesystem = fields[separator + 1]
        if mountpoint == "/run" and filesystem == "tmpfs":
            run_mount_is_tmpfs = True
        if mountpoint == str(JAIL_INIT_MARKER):
            init_mount_readonly = "ro" in mount_options
    if not run_mount_is_tmpfs or not init_mount_readonly:
        raise GuardError("release sandbox init proof mount is not private and read-only")
    init_marker_path = Path(str(JAIL_INIT_MARKER))
    try:
        init_before = init_marker_path.lstat()
        init_raw = init_marker_path.read_bytes()
        init_after = init_marker_path.lstat()
    except OSError as exc:
        raise GuardError("release sandbox init proof marker is unavailable") from exc
    if (
        stat.S_ISLNK(init_before.st_mode)
        or not stat.S_ISREG(init_before.st_mode)
        or init_before.st_uid != 0
        or init_before.st_gid != 0
        or stat.S_IMODE(init_before.st_mode) != 0o444
        or init_before.st_nlink != 1
        or init_before.st_size > 1024
        or (init_before.st_dev, init_before.st_ino)
        != (init_after.st_dev, init_after.st_ino)
    ):
        raise GuardError("release sandbox init proof marker metadata is unsafe")
    try:
        init_payload = json.loads(init_raw.decode("ascii"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("release sandbox init proof marker is malformed") from exc
    if (
        not isinstance(init_payload, dict)
        or set(init_payload)
        != {"schema", "pid_namespace_inode", "mount_namespace_inode", "rootfs_device", "rootfs_inode"}
        or init_payload.get("schema") != 1
        or any(type(init_payload.get(key)) is not int for key in (
            "pid_namespace_inode", "mount_namespace_inode", "rootfs_device", "rootfs_inode"
        ))
        or _json_bytes(init_payload) != init_raw
        or init_payload.get("pid_namespace_inode") != int(current_pidns)
        or init_payload.get("mount_namespace_inode") != int(current_mountns)
        or (root_info.st_dev, root_info.st_ino)
        != (init_payload.get("rootfs_device"), init_payload.get("rootfs_inode"))
    ):
        raise GuardError("release sandbox init proof marker does not match the verified jail")
    if (root_info.st_dev, root_info.st_ino) != (
        marker_payload["rootfs_device"],
        marker_payload["rootfs_inode"],
    ):
        raise GuardError("release sandbox root does not match the outer-created rootfs")

    mounts: dict[str, tuple[set[str], str]] = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        fields = line.split()
        if "-" not in fields:
            continue
        separator = fields.index("-")
        if separator + 3 >= len(fields) or len(fields) < 6:
            continue
        point = fields[4].replace("\\040", " ")
        options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
        mounts[point] = (options, fields[separator + 1])
    for path in ("/usr", "/etc", "/opt", str(JAIL_REPO), str(JAIL_REPO / "platform/.venv_platform"), "/root/.cache"):
        if "ro" not in mounts.get(path, (set(), ""))[0]:
            raise GuardError("release sandbox exposed a writable trusted or candidate mount")
    for path in ("/run", "/var", "/dev"):
        if mounts.get(path, (set(), ""))[1] != "tmpfs":
            raise GuardError("release sandbox private runtime mount is missing")
    if "/tmp" in mounts:
        raise GuardError("release sandbox temporary directory is unexpectedly mounted")
    try:
        tmp_info = os.lstat("/tmp")
    except OSError as exc:
        raise GuardError("release sandbox temporary directory is unavailable") from exc
    if (
        stat.S_ISLNK(tmp_info.st_mode)
        or not stat.S_ISDIR(tmp_info.st_mode)
        or tmp_info.st_uid != 0
        or tmp_info.st_gid != 0
        or stat.S_IMODE(tmp_info.st_mode) != 0o1777
        or tmp_info.st_dev != root_info.st_dev
        or JAIL_POLICY["temporary_directory"] != "task-owned-disk-backed-rootfs"
    ):
        raise GuardError("release sandbox temporary directory is not task-owned disk storage")
    for path, target in {
        **JAIL_POLICY["device_links"],
        **JAIL_POLICY["fixed_command_links"],
    }.items():
        link = Path(path)
        if not link.is_symlink() or os.readlink(link) != target:
            raise GuardError("release sandbox fixed command link is invalid")
    for path, expected_digest in JAIL_POLICY["fixed_config_files"].items():
        config = Path(path)
        try:
            config_info = config.lstat()
            config_digest = hashlib.sha256(config.read_bytes()).hexdigest()
        except OSError as exc:
            raise GuardError("release sandbox fixed config file is unavailable") from exc
        if (
            stat.S_ISLNK(config_info.st_mode)
            or not stat.S_ISREG(config_info.st_mode)
            or config_info.st_uid != 0
            or config_info.st_gid != 0
            or stat.S_IMODE(config_info.st_mode) != 0o444
            or config_digest != expected_digest
        ):
            raise GuardError("release sandbox fixed config file is invalid")
    if mounts.get("/dev/shm", (set(), ""))[1] != "tmpfs" or mounts.get("/dev/pts", (set(), ""))[1] != "devpts":
        raise GuardError("release sandbox device submount is missing")
    if mounts.get("/proc", (set(), ""))[1] != "proc":
        raise GuardError("release sandbox PID view is unavailable")
    if not {"nosuid", "nodev", "noexec"}.issubset(mounts.get("/proc", (set(), ""))[0]):
        raise GuardError("release sandbox proc mount has unsafe options")
    for hidden in (
        "/root/.ssh",
        "/root/.aws",
        "/root/.config/gh",
        "/root/.local",
        "/opt/oldsparky",
        "/etc/oldsparky",
        "/var/lib/oldsparky",
        "/run/systemd/private",
        "/run/redis/redis-server.sock",
    ):
        if Path(hidden).exists() or Path(hidden).is_symlink():
            raise GuardError("release sandbox exposed a host credential or production path")
    device_names = {path.name for path in Path("/dev").iterdir()}
    if device_names != {"null", "zero", "random", "urandom", "fd", "pts", "ptmx", "shm"}:
        raise GuardError("release sandbox device inventory is open")
    actionlint = subprocess.run(
        ["/opt/actionlint", "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    version = (actionlint.stdout + actionlint.stderr).decode("ascii", "replace")
    if actionlint.returncode != 0 or "1.7.12" not in version:
        raise GuardError("release sandbox actionlint pin does not match")
    python = subprocess.run(
        [
            str(JAIL_REPO / "platform/.venv_platform/bin/python"),
            "-I",
            "-B",
            "-c",
            "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}:{sys.prefix}')",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/root", "LANG": "C", "LC_ALL": "C"},
    )
    if (
        python.returncode != 0
        or python.stdout.decode("ascii", "replace").strip()
        != f"3.12:{JAIL_REPO / 'platform/.venv_platform'}"
    ):
        raise GuardError("release sandbox Python environment is not the approved pinned venv")
    result = subprocess.run(
        ["/usr/sbin/runuser", "-u", "nobody", "--", "/usr/bin/id", "-u"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        close_fds=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LANG": "C", "LC_ALL": "C"},
    )
    if result.returncode != 0 or result.stdout != b"65534\n":
        raise GuardError("release sandbox cannot safely run the non-root fixture identity")


def _execute_suite(
    repo_root: Path,
    plan: dict[str, Any],
    *,
    diagnostic_selection: dict[str, list[str]] | None = None,
) -> None:
    if os.environ.get("PLATFORM_RELEASE_PREPUSH_JAIL") != "1":
        raise GuardError("release test suite did not enter its isolated filesystem jail")
    if os.geteuid() != 0:
        raise GuardError("privileged release tests require the isolated root fixture runner")
    task_root_value = os.environ.get("TASK_OUTPUT_DIR")
    if not task_root_value:
        raise GuardError("task scratch did not provide its output directory")
    task_root = Path(task_root_value)
    task_info = task_root.lstat()
    if (
        stat.S_ISLNK(task_info.st_mode)
        or not stat.S_ISDIR(task_info.st_mode)
        or task_info.st_uid != 0
        or stat.S_IMODE(task_info.st_mode) != 0o700
    ):
        raise GuardError("task scratch metadata is unsafe")

    env_file = task_root / "platform.env"
    descriptor = os.open(
        env_file,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    with os.fdopen(descriptor, "w", encoding="ascii") as stream:
        stream.write(
            "PLATFORM_ENVIRONMENT=test\n"
            "PLATFORM_DB_SCHEMA=platform\n"
            "PLATFORM_DATABASE_URL=postgresql://test:test@127.0.0.1:1/platformdb_test\n"
            f"PLATFORM_REDIS_URL=redis://127.0.0.1:{REDIS_PORT}/15\n"
        )
        stream.flush()
        os.fsync(stream.fileno())

    redis_server = shutil.which("redis-server", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if redis_server is None:
        raise GuardError("disposable Redis executable is unavailable")
    redis_log = (task_root / "redis.log").open("wb")
    redis_process: subprocess.Popen[bytes] | None = None
    cross_uid_tmp_dir: Path | None = None
    cross_uid_identity: tuple[int, int, int, int] | None = None
    venv_link = repo_root / "platform" / ".venv_platform"
    gate_durations: dict[str, float] = {}
    failed_gates: list[str] = []
    try:
        cross_uid_tmp_value = os.environ.get("PLATFORM_RELEASE_CROSS_UID_TMP")
        cross_uid_info_value = os.environ.get("PLATFORM_RELEASE_CROSS_UID_IDENTITY")
        if not cross_uid_tmp_value or not cross_uid_info_value:
            raise GuardError("cross-UID scratch is not bound by trusted jail PID 1")
        cross_uid_tmp_dir = Path(cross_uid_tmp_value)
        try:
            identity_values = json.loads(cross_uid_info_value)
        except (json.JSONDecodeError, TypeError) as exc:
            raise GuardError("cross-UID scratch identity is malformed") from exc
        if (
            not isinstance(identity_values, list)
            or len(identity_values) != 4
            or any(type(value) is not int for value in identity_values)
        ):
            raise GuardError("cross-UID scratch identity is malformed")
        cross_uid_identity = tuple(identity_values)
        cross_uid_info = cross_uid_tmp_dir.lstat()
        if (
            cross_uid_tmp_dir.parent != Path("/tmp")
            or not cross_uid_tmp_dir.name.startswith("oldsparky-release-prepush-")
            or stat.S_ISLNK(cross_uid_info.st_mode)
            or not stat.S_ISDIR(cross_uid_info.st_mode)
            or (cross_uid_info.st_dev, cross_uid_info.st_ino, cross_uid_info.st_uid)
            != cross_uid_identity[:3]
            or cross_uid_info.st_uid != 0
            or cross_uid_info.st_gid != 0
            or stat.S_IMODE(cross_uid_info.st_mode) != 0o700
            or cross_uid_identity[3] != 0o700
        ):
            raise GuardError("cross-UID test scratch identity changed")
        cross_uid_tmp_dir.chmod(0o711)
        redis_process = subprocess.Popen(
            [
                redis_server,
                "--bind",
                "127.0.0.1",
                "--port",
                str(REDIS_PORT),
                "--save",
                "",
                "--appendonly",
                "no",
                "--protected-mode",
                "yes",
                "--dir",
                str(task_root),
            ],
            stdin=subprocess.DEVNULL,
            stdout=redis_log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": str(task_root), "LC_ALL": "C"},
        )
        if not _connect_redis(REDIS_PORT, time.monotonic() + 8.0):
            raise GuardError("disposable Redis DB 15 did not become ready")

        venv_info = venv_link.lstat()
        if stat.S_ISLNK(venv_info.st_mode) or not stat.S_ISDIR(venv_info.st_mode):
            raise GuardError("trusted read-only test environment mount is unavailable")
        python = venv_link / "bin" / "python"
        python_info = python.stat()
        if not stat.S_ISREG(python_info.st_mode) or not os.access(python, os.X_OK):
            raise GuardError("canonical test interpreter is unavailable")

        selected_modules = set(diagnostic_selection["modules"]) if diagnostic_selection else set()
        selected_contours = set(diagnostic_selection["contours"]) if diagnostic_selection else set()
        selected_module_contours = {
            contour
            for contour, ids in plan["local_by_contour"].items()
            if any(_test_module(test_id) in selected_modules for test_id in ids)
        }
        selected_contours.update(selected_module_contours & DIAGNOSTIC_CONTOURS)

        if diagnostic_selection is None or "python-quality" in selected_contours:
            gate_started = time.monotonic()
            result = _run_gate(
                repo_root,
                python=python,
                env_file=env_file,
                contour="python-quality",
                cross_uid_tmp_dir=cross_uid_tmp_dir,
                diagnostic=diagnostic_selection is not None,
            )
            gate_durations["python-quality"] = round(time.monotonic() - gate_started, 3)
            print(
                _json_bytes(
                    {
                        "status": "gate_passed" if result == 0 else "gate_failed",
                        "contour": "python-quality",
                        "selected_test_count": None,
                        "duration_seconds": gate_durations["python-quality"],
                        **(
                            {"diagnostic_only": True}
                            if diagnostic_selection is not None
                            else {}
                        ),
                    }
                ).decode("ascii"),
                end="",
                flush=True,
            )
            if result != 0:
                failed_gates.append("python-quality")

        for contour, all_test_ids in sorted(plan["local_by_contour"].items()):
            if diagnostic_selection is None:
                test_ids = all_test_ids
            elif contour in DIAGNOSTIC_CONTOURS:
                if contour not in selected_contours:
                    continue
                test_ids = all_test_ids
            else:
                test_ids = [
                    test_id for test_id in all_test_ids
                    if _test_module(test_id) in selected_modules
                ]
                if not test_ids:
                    continue
            if contour == "verification-contract" and diagnostic_selection is None:
                # The full owner gate below runs this contour's complete catalog
                # together with its workflow, actionlint and fixture contracts.
                continue
            gate_started = time.monotonic()
            grouped_ids: dict[str, list[str]] = {}
            for test_id in test_ids:
                grouped_ids.setdefault(_test_module(test_id), []).append(test_id)
            failed_modules: list[str] = []
            module_batch_count = 0
            for module, module_ids in sorted(grouped_ids.items()):
                module_failed = False
                for batch in _module_test_batches(module, sorted(module_ids)):
                    module_batch_count += 1
                    result = _run_gate(
                        repo_root,
                        python=python,
                        env_file=env_file,
                        contour=contour,
                        cross_uid_tmp_dir=cross_uid_tmp_dir,
                        test_ids=batch,
                        diagnostic=diagnostic_selection is not None,
                    )
                    if result != 0:
                        module_failed = True
                if module_failed:
                    failed_modules.append(module)
            gate_durations[contour] = round(time.monotonic() - gate_started, 3)
            print(
                _json_bytes(
                    {
                        "status": "gate_failed" if failed_modules else "gate_passed",
                        "contour": contour,
                        "selected_test_count": len(test_ids),
                        "module_batch_count": module_batch_count,
                        "duration_seconds": gate_durations[contour],
                        **(
                            {"diagnostic_only": True}
                            if diagnostic_selection is not None
                            else {}
                        ),
                        **({"failed_modules": failed_modules} if failed_modules else {}),
                    }
                ).decode("ascii"),
                end="",
                flush=True,
            )
            if failed_modules:
                failed_gates.append(contour)
        for contour in (
            "release-runtime",
            "verification-contract",
            "docs",
        ):
            if diagnostic_selection is not None and contour not in selected_contours:
                continue
            gate_started = time.monotonic()
            result = _run_gate(
                repo_root,
                python=python,
                env_file=env_file,
                contour=contour,
                cross_uid_tmp_dir=cross_uid_tmp_dir,
                diagnostic=diagnostic_selection is not None,
            )
            gate_durations[contour] = round(time.monotonic() - gate_started, 3)
            print(
                _json_bytes(
                    {
                        "status": "gate_passed" if result == 0 else "gate_failed",
                        "contour": contour,
                        "selected_test_count": None,
                        "duration_seconds": gate_durations[contour],
                        **(
                            {"diagnostic_only": True}
                            if diagnostic_selection is not None
                            else {}
                        ),
                    }
                ).decode("ascii"),
                end="",
                flush=True,
            )
            if result != 0:
                failed_gates.append(contour)
        if failed_gates:
            raise GuardError(
                "release test gates failed after all local batches: "
                + ",".join(failed_gates)
            )
    finally:
        if redis_process is not None:
            _stop_owned_process(redis_process)
        redis_log.close()
        try:
            env_file.unlink(missing_ok=True)
            (task_root / "redis.log").unlink(missing_ok=True)
        except OSError as exc:
            raise GuardError("isolated release test task output could not be cleaned") from exc
        _reap_jail_processes()
        if cross_uid_tmp_dir is not None and cross_uid_identity is not None:
            if cross_uid_tmp_dir.exists():
                try:
                    info = cross_uid_tmp_dir.lstat()
                    if (info.st_dev, info.st_ino, info.st_uid) == cross_uid_identity[:3]:
                        cross_uid_tmp_dir.chmod(0o700)
                except OSError as exc:
                    raise GuardError("cross-UID test scratch mode could not be restored") from exc


def _build_receipt(
    *,
    base_sha: str,
    candidate_sha: str,
    paths: Sequence[str],
    plan: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "status": "local_passed",
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "changed_paths_digest": _digest_lines(sorted(paths)),
        "suite_digest": plan["suite_digest"],
        "local_count": plan["local_count"],
        "local_test_id_digest": plan["local_test_id_digest"],
        "hosted_required_count": plan["hosted_required_count"],
        "hosted_test_id_digest": plan["hosted_test_id_digest"],
        "hosted_status": "required_exact_sha_security",
        "completed_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def execute(
    repo_root: Path,
    *,
    base_sha: str,
    candidate_sha: str,
    local_ref: str,
    remote_ref: str,
    plan_only: bool = False,
) -> int:
    _validate_git_configuration(repo_root)
    common_dir, paths = _verify_source(
        repo_root,
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        local_ref=local_ref,
        remote_ref=remote_ref,
    )
    if not _is_release_sensitive(paths):
        print(_json_bytes({"status": "not_required", "candidate_sha": candidate_sha}).decode("ascii"), end="")
        return 0
    if os.geteuid() != 0:
        raise GuardError("release pre-push gate requires the reviewed root-owned test runner")
    common_dir, branch = _verify_candidate_worktree(
        repo_root,
        candidate_sha=candidate_sha,
        local_ref=local_ref,
        base_sha=base_sha,
    )
    plan = _sandbox_plan(repo_root, candidate_sha=candidate_sha, local_branch=branch)
    _verify_registered_worktree(
        common_dir,
        repo_root=repo_root,
        branch=branch,
        candidate_sha=candidate_sha,
        suite_digest=plan["suite_digest"],
    )
    public = {
        "schema": SCHEMA_VERSION,
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "changed_paths_digest": _digest_lines(sorted(paths)),
        "release_test_modules": sorted(plan["modules"]),
        "local_test_count": plan["local_count"],
        "local_test_id_digest": plan["local_test_id_digest"],
        "local_tests_by_contour": {
            contour: len(test_ids) for contour, test_ids in plan["local_by_contour"].items()
        },
        "hosted_required_count": plan["hosted_required_count"],
        "hosted_required_test_ids": plan["hosted_ids"],
        "hosted_required_test_id_digest": plan["hosted_test_id_digest"],
        "hosted_status": "HOSTED REQUIRED",
        "hosted_requirement": plan["hosted_requirement"],
    }
    if plan_only:
        print(_json_bytes({"status": "plan", **public}).decode("ascii"), end="")
        return 0

    print(
        _json_bytes({"status": "local_tests_pending", **public}).decode("ascii"),
        file=sys.stderr,
        end="",
        flush=True,
    )

    receipts = _prepare_receipt_dir(common_dir)
    receipt_payload = _build_receipt(
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        paths=paths,
        plan=plan,
    )
    receipt = _receipt_path(receipts, base_sha, candidate_sha, plan["suite_digest"])
    expected = {
        **receipt_payload,
        "suite_digest": plan["suite_digest"],
        "changed_paths_digest": _digest_lines(sorted(paths)),
    }
    if _read_receipt(receipt, expected):
        print(_json_bytes({"status": "cached_local_pass", **public}).decode("ascii"), end="")
        return 0

    _run_suite_in_network_namespace(
        repo_root,
        {**plan, **expected, "local_ref": local_ref, "remote_ref": remote_ref},
        local_branch=branch.removeprefix("refs/heads/"),
    )
    receipt_payload["completed_at_utc"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    current_head = _git(repo_root, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    current_status = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if current_head != candidate_sha or current_status:
        raise GuardError("candidate source changed during release tests")
    _write_receipt(receipt, receipt_payload)
    print(_json_bytes({"status": "local_passed", **public}).decode("ascii"), end="")
    return 0


def diagnose(
    repo_root: Path,
    *,
    base_sha: str,
    candidate_sha: str,
    local_ref: str,
    remote_ref: str,
    modules: Sequence[str],
    contours: Sequence[str],
) -> int:
    """Run selected complete owners in the release jail without writing evidence."""

    _validate_git_configuration(repo_root)
    common_dir, paths = _verify_source(
        repo_root,
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        local_ref=local_ref,
        remote_ref=remote_ref,
    )
    if not _is_release_sensitive(paths):
        raise GuardError("diagnostic candidate does not change release-sensitive source")
    if os.geteuid() != 0:
        raise GuardError("release diagnostics require the reviewed root launcher")
    common_dir, branch = _verify_candidate_worktree(
        repo_root,
        candidate_sha=candidate_sha,
        local_ref=local_ref,
        base_sha=base_sha,
    )
    plan = _sandbox_plan(repo_root, candidate_sha=candidate_sha, local_branch=branch)
    _verify_registered_worktree(
        common_dir,
        repo_root=repo_root,
        branch=branch,
        candidate_sha=candidate_sha,
        suite_digest=plan["suite_digest"],
    )
    selection = _validate_diagnostic_selection(
        plan,
        {"modules": list(modules), "contours": list(contours)},
    )
    selection_json = _json_bytes(selection).decode("ascii").rstrip("\n")
    _run_sandbox_operation(
        repo_root,
        candidate_sha=candidate_sha,
        local_branch=branch.removeprefix("refs/heads/"),
        operation="diagnostic",
        expected_suite_digest=plan["suite_digest"],
        diagnostic_selection_json=selection_json,
    )
    current_head = _git(repo_root, "rev-parse", "HEAD").decode("ascii", "strict").strip()
    current_status = _git(repo_root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if current_head != candidate_sha or current_status:
        raise GuardError("candidate source changed during release diagnostics")
    print(
        _json_bytes(
            {
                "status": "diagnostic_only_passed",
                "candidate_sha": candidate_sha,
                "selected_modules": selection["modules"],
                "selected_contours": selection["contours"],
                "receipt_written": False,
            }
        ).decode("ascii"),
        end="",
    )
    return 0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--base-sha")
    parser.add_argument("--candidate-sha")
    parser.add_argument("--local-ref")
    parser.add_argument("--remote-ref")
    parser.add_argument("--local-branch")
    parser.add_argument("--sandbox-operation", help=argparse.SUPPRESS)
    parser.add_argument("--jail-root", help=argparse.SUPPRESS)
    parser.add_argument("--expected-suite-digest")
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--diagnostic-module", action="append", default=[])
    parser.add_argument(
        "--diagnostic-contour",
        action="append",
        choices=sorted(DIAGNOSTIC_CONTOURS),
        default=[],
    )
    parser.add_argument("--diagnostic-selection-json", help=argparse.SUPPRESS)
    parser.add_argument("--register-reviewed", action="store_true")
    parser.add_argument("--_sandbox-preflight", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_sandbox-container", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_jail-enter", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_jail-preflight", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_jail-plan", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--_jail-suite", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args._sandbox_container:
            if (
                not args.candidate_sha
                or not args.local_branch
                or args.sandbox_operation not in {"plan", "suite", "diagnostic", "preflight"}
            ):
                raise GuardError("release sandbox container arguments are incomplete")
            return _sandbox_container(
                Path(args.repo_root),
                candidate_sha=args.candidate_sha,
                local_branch=args.local_branch,
                operation=args.sandbox_operation,
                expected_suite_digest=args.expected_suite_digest,
                diagnostic_selection_json=args.diagnostic_selection_json,
            )
        if args._sandbox_preflight:
            if not args.candidate_sha or not args.local_branch:
                raise GuardError("release sandbox preflight source identity is incomplete")
            payload = _run_sandbox_operation(
                Path(args.repo_root),
                candidate_sha=args.candidate_sha,
                local_branch=args.local_branch,
                operation="preflight",
            )
            print(_json_bytes(payload.stdout).decode("ascii"), end="")
            return 0
        if args._jail_enter:
            if not args.sandbox_operation or not args.jail_root:
                raise GuardError("release sandbox jail operation is missing")
            return _enter_jail(
                args.sandbox_operation,
                args.expected_suite_digest,
                Path(args.jail_root),
                args.diagnostic_selection_json,
            )
        if args._jail_plan:
            _verify_jail_contract()
            try:
                plan = release_test_plan(Path(args.repo_root) / "platform")
            finally:
                _reap_jail_processes()
            print(_json_bytes(plan).decode("ascii"), end="")
            return 0
        if args._jail_preflight:
            _verify_jail_contract()
            _namespace_contract_self_test()
            print(_json_bytes({"status": "sandbox_preflight_passed"}).decode("ascii"), end="")
            return 0
        if args._jail_suite:
            if (
                not args.expected_suite_digest
            ):
                raise GuardError("internal release suite did not enter the filesystem jail")
            _verify_jail_contract()
            _provision_jail_verification_lock(Path(args.repo_root))
            try:
                plan = release_test_plan(Path(args.repo_root) / "platform")
                if plan["suite_digest"] != args.expected_suite_digest:
                    raise GuardError("release test plan changed between sandbox stages")
                diagnostic_selection = None
                if args.diagnostic_selection_json is not None:
                    diagnostic_selection = _validate_diagnostic_selection(
                        plan,
                        _decode_diagnostic_selection(args.diagnostic_selection_json),
                    )
                _execute_suite(
                    Path(args.repo_root), plan,
                    diagnostic_selection=diagnostic_selection,
                )
            finally:
                _reap_jail_processes()
            return 0
        if args.register_reviewed:
            if args.diagnose or args.diagnostic_module or args.diagnostic_contour:
                raise GuardError("diagnostic selection cannot be combined with registration")
            if not args.candidate_sha:
                raise GuardError("reviewed candidate SHA is required for registration")
            payload = register_reviewed_candidate(Path(args.repo_root), args.candidate_sha)
            print(_json_bytes({"status": "registered", **payload}).decode("ascii"), end="")
            return 0
        if not args.diagnose and (args.diagnostic_module or args.diagnostic_contour):
            raise GuardError("diagnostic owners require --diagnose")
        if args.diagnose:
            if args.plan:
                raise GuardError("diagnostics cannot be combined with plan-only mode")
            if not all((args.base_sha, args.candidate_sha, args.local_ref, args.remote_ref)):
                raise GuardError("release diagnostic source arguments are incomplete")
            if not args.diagnostic_module and not args.diagnostic_contour:
                raise GuardError("release diagnostics require at least one complete owner")
            if len(args.diagnostic_module) > DIAGNOSTIC_MAX_MODULES:
                raise GuardError("release diagnostic module selection is out of bounds")
            return diagnose(
                Path(args.repo_root),
                base_sha=args.base_sha,
                candidate_sha=args.candidate_sha,
                local_ref=args.local_ref,
                remote_ref=args.remote_ref,
                modules=args.diagnostic_module,
                contours=args.diagnostic_contour,
            )
        if not all((args.base_sha, args.candidate_sha, args.local_ref, args.remote_ref)):
            raise GuardError("pre-push source arguments are incomplete")
        return execute(
            Path(args.repo_root),
            base_sha=args.base_sha,
            candidate_sha=args.candidate_sha,
            local_ref=args.local_ref,
            remote_ref=args.remote_ref,
            plan_only=args.plan,
        )
    except GuardError as exc:
        print(f"RELEASE_PRE_PUSH status=blocked reason={str(exc).replace(' ', '_')}", file=sys.stderr)
        return 1
    except OSError as exc:
        error_name = errno.errorcode.get(exc.errno, "unknown").lower()
        filename = getattr(exc, "filename", None)
        filename_token = (
            Path(os.fsdecode(filename)).name
            if isinstance(filename, (str, bytes, os.PathLike))
            else "none"
        )
        filename_token = re.sub(r"[^a-zA-Z0-9_.-]+", "_", filename_token)
        traceback_cursor = exc.__traceback__
        traceback_tokens: list[str] = []
        while traceback_cursor is not None:
            frame_name = traceback_cursor.tb_frame.f_code.co_name
            traceback_tokens.append(f"{frame_name}_{traceback_cursor.tb_lineno}")
            traceback_cursor = traceback_cursor.tb_next
        origin_token = "__".join(traceback_tokens[-5:]) or "unknown"
        origin_token = re.sub(r"[^a-zA-Z0-9_.-]+", "_", origin_token)[:160]
        print(
            "RELEASE_PRE_PUSH status=blocked "
            f"reason=unexpected_oserror_{error_name}_{filename_token}_{origin_token}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"RELEASE_PRE_PUSH status=blocked reason=unexpected_{type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
