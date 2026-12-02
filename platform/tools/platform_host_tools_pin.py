#!/usr/bin/env python3
"""Resolve and validate the repository-owned production host-tools pin.

The pin is application source metadata, not a deployment secret.  It is
validated on a secret-free runner before the immutable host-tools helper is
checked out.  The closure baseline in the same bounded JSON contract makes a
host-control edit fail until the pin is intentionally updated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Mapping


SCHEMA = 1
EXPECTED_REPOSITORY = "StrayForest/old_sparky"
PIN_RELATIVE_PATH = Path("platform/contracts/host_tools_pin.json")
MAX_PIN_BYTES = 16 * 1024
MAX_CLOSURE_FILES = 43
MAX_FILE_BYTES = 512 * 1024
MAX_SOURCE_CONTRACT_BYTES = 64 * 1024
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PATH_RE = re.compile(r"^platform/tools/platform_[A-Za-z0-9_.-]+\.(?:py|sh)$")
C_WEB_PACKAGE_LOCK_BASE_SHA256 = (
    "1cc9b72de6e8bc978aae575c5c8f171da2613422fc048e31a8aff6ef1cc5c835"
)
C_WEB_PACKAGE_LOCK_TARGET_SHA256 = (
    "21a28e76f4d9b1916532853568613393769f8ee65c0ae1a9f5e392e596a54f1f"
)
C_WEB_PACKAGE_JSON_SHA256 = (
    "706893652085c101d89720cf68aee9b1b2d42462607a61948b8a624edf4577f5"
)
C_WEB_PACKAGE_JSON_PATH = "platform/apps/platform_web/package.json"
LEGACY_HOST_TOOL_NAMES = (
    "platform_workflow_remote_dispatch.py",
    "platform_workflow_input_guard.py",
    "platform_prepare_artifact_dir.py",
    "platform_production_deploy_supervisor.sh",
    "platform_release_lock.sh",
    "platform_release_preflight.sh",
    "platform_validate_release_artifact.py",
    "platform_safe_env_exec.py",
    "platform_render_service_envs.py",
    "platform_validate_edge_policy.py",
    "platform_configure_shared_env.py",
    "platform_update_cloudflare_ips.py",
    "platform_storage_evidence_summary.py",
    "platform_retained_load_export_executor.py",
)
CPU_DIAGNOSTIC_HOST_TOOL_NAMES = LEGACY_HOST_TOOL_NAMES + (
    "platform_cpu_diagnostic_plan.py",
)
TRUSTED_CANDIDATE_RELEASE_CONTROL_NAMES = (
    "platform_release_deploy.sh",
    "platform_release_rollback.sh",
    "platform_release_install.sh",
    "platform_release_transaction.py",
    "platform_release_systemd_state.py",
    "platform_release_restore_runtime.sh",
    "platform_release_timing.py",
    "platform_release_venv_capacity.py",
    "platform_validate_wheelhouse.py",
    "platform_verify_venv_reuse.py",
    "platform_install_nginx.py",
    "platform_deploy_smoke.py",
    "platform_deploy_smoke_impl.py",
    "platform_install_systemd_units.sh",
    "platform_prepare_service_user.sh",
    "platform_install_logging.sh",
    "platform_live_qa_runtime_install.py",
    "platform_nginx_public_gate.py",
    "platform_candidate_host_smoke.py",
    "platform_api_worker_service_recovery.py",
    "platform_candidate_acceptance_receipt.py",
    "platform_release_active_artifact_proof.py",
    "platform_release_recovery_shim.sh",
    "platform_release_lock_exec.sh",
    "platform_run_alembic.sh",
    "platform_release_capture_probe.py",
    "platform_runtime_common.sh",
    "platform_release_migration_guard.py",
)
CANDIDATE_RELEASE_HOST_TOOL_NAMES = (
    CPU_DIAGNOSTIC_HOST_TOOL_NAMES + TRUSTED_CANDIDATE_RELEASE_CONTROL_NAMES
)
SUPPORTED_HOST_TOOL_LAYOUTS = (
    LEGACY_HOST_TOOL_NAMES,
    CPU_DIAGNOSTIC_HOST_TOOL_NAMES,
    CANDIDATE_RELEASE_HOST_TOOL_NAMES,
)


class HostToolsPinError(ValueError):
    """Bounded validation failure for the host-tools pin contract."""

    def __init__(self, message: str, *, diagnostic_code: str | None = None) -> None:
        super().__init__(message)
        self.diagnostic_code = diagnostic_code


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HostToolsPinError("host-tools pin contains duplicate keys")
        result[key] = value
    return result


def _read_pin_layout(
    source_root: Path,
    *,
    pin_relative_path: Path,
    parent_paths: tuple[Path, ...],
    root_label: str,
) -> dict[str, object]:
    if not isinstance(source_root, Path) or not source_root.is_absolute():
        raise HostToolsPinError("host-tools pin source root is invalid")
    if source_root.is_symlink() or not source_root.is_dir():
        raise HostToolsPinError(f"host-tools pin {root_label} root is unsafe")
    for relative in parent_paths:
        directory = source_root / relative
        try:
            metadata = directory.lstat()
        except OSError as exc:
            raise HostToolsPinError("host-tools pin parent is unavailable") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise HostToolsPinError("host-tools pin parent is unsafe")
    path = source_root / pin_relative_path
    if path.parent != source_root / pin_relative_path.parent:
        raise HostToolsPinError("host-tools pin path escaped its source root")
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HostToolsPinError("host-tools pin is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_size > MAX_PIN_BYTES
    ):
        raise HostToolsPinError("host-tools pin metadata is unsafe")
    try:
        raw = path.read_bytes()
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_object
        )
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HostToolsPinError("host-tools pin is invalid") from exc
    if not isinstance(payload, dict):
        raise HostToolsPinError("host-tools pin is not an object")
    return payload


def _read_pin(source_root: Path) -> dict[str, object]:
    """Read a source-checkout pin without changing its established layout."""
    return _read_pin_layout(
        source_root,
        pin_relative_path=PIN_RELATIVE_PATH,
        parent_paths=(Path("platform"), Path("platform/contracts")),
        root_label="source",
    )


def _read_release_pin(release_root: Path) -> dict[str, object]:
    """Read the same pin contract from the flattened immutable release layout."""
    return _read_pin_layout(
        release_root,
        pin_relative_path=Path("contracts/host_tools_pin.json"),
        parent_paths=(Path("contracts"),),
        root_label="release",
    )


def _git(source_root: Path, *arguments: str, check: bool = True) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(source_root), *arguments],
            check=check,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostToolsPinError("host-tools source git metadata is unavailable") from exc
    if not check:
        return str(completed.returncode)
    return completed.stdout.strip()


def _git_bytes(source_root: Path, *arguments: str, max_bytes: int) -> bytes:
    try:
        completed = subprocess.run(
            ["git", "-C", str(source_root), *arguments],
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HostToolsPinError("host-tools source Git object is unavailable") from exc
    if len(completed.stdout) > max_bytes:
        raise HostToolsPinError("host-tools source Git object exceeds its bound")
    return completed.stdout


def _git_blob(source_root: Path, commit: str, path: str) -> tuple[int, bytes]:
    """Read one bounded regular file and its mode from an immutable Git tree."""
    if not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts:
        raise HostToolsPinError("host-tools source path is invalid")
    entry = _git_bytes(source_root, "ls-tree", "-z", commit, "--", path, max_bytes=4096)
    try:
        header, listed_path = entry.rstrip(b"\0").split(b"\t", 1)
        mode_raw, kind, _object_sha = header.split(b" ", 2)
        decoded_path = listed_path.decode("utf-8", errors="strict")
        mode = int(mode_raw, 8)
    except (ValueError, UnicodeError) as exc:
        raise HostToolsPinError("host-tools source tree entry is invalid") from exc
    if kind != b"blob" or decoded_path != path or mode not in {0o100644, 0o100755}:
        raise HostToolsPinError("host-tools source tree entry is not a regular file")
    contents = _git_bytes(source_root, "show", f"{commit}:{path}", max_bytes=MAX_FILE_BYTES)
    return mode & 0o777, contents


def _validate_c_web_lock_companion(
    source_root: Path,
    before_sha: str,
    target_sha: str,
    *,
    lock_path: str,
) -> None:
    """Bind the one reviewed C web-lock refresh to immutable Git blobs."""

    try:
        before_mode, before_lock = _git_blob(source_root, before_sha, lock_path)
        target_mode, target_lock = _git_blob(source_root, target_sha, lock_path)
    except HostToolsPinError as exc:
        raise HostToolsPinError("C web package lock source blob is unavailable") from exc
    if before_mode != 0o644 or target_mode != 0o644:
        raise HostToolsPinError("C web package lock source mode is invalid")
    if hashlib.sha256(before_lock).hexdigest() != C_WEB_PACKAGE_LOCK_BASE_SHA256:
        raise HostToolsPinError("C web package lock baseline digest is not approved")
    if hashlib.sha256(target_lock).hexdigest() != C_WEB_PACKAGE_LOCK_TARGET_SHA256:
        raise HostToolsPinError("C web package lock target digest is not approved")

    try:
        before_package_mode, before_package = _git_blob(
            source_root, before_sha, C_WEB_PACKAGE_JSON_PATH
        )
        target_package_mode, target_package = _git_blob(
            source_root, target_sha, C_WEB_PACKAGE_JSON_PATH
        )
    except HostToolsPinError as exc:
        raise HostToolsPinError("C web package manifest source blob is unavailable") from exc
    if before_package_mode != 0o644 or target_package_mode != 0o644:
        raise HostToolsPinError("C web package manifest source mode is invalid")
    if (
        hashlib.sha256(before_package).hexdigest() != C_WEB_PACKAGE_JSON_SHA256
        or hashlib.sha256(target_package).hexdigest() != C_WEB_PACKAGE_JSON_SHA256
    ):
        raise HostToolsPinError("C web package manifest digest is not approved")


def _validate_git_closure(
    source_root: Path,
    commit: str,
    records: object,
    expected_paths: tuple[str, ...],
    *,
    exact_records: bool = True,
) -> None:
    if (
        not isinstance(records, list)
        or len(records) != len(expected_paths)
        or not expected_paths
        or len(expected_paths) > MAX_CLOSURE_FILES
        or len(set(expected_paths)) != len(expected_paths)
    ):
        raise HostToolsPinError("host-tools Git closure is invalid")
    total_bytes = 0
    for record, expected_path in zip(records, expected_paths):
        if not isinstance(record, Mapping):
            raise HostToolsPinError("host-tools Git closure record is invalid")
        if exact_records:
            if set(record) != {"mode", "path", "sha256"}:
                raise HostToolsPinError("host-tools Git closure record is invalid")
        elif set(record) != {"path"}:
            raise HostToolsPinError("candidate C source path record is invalid")
        path = record.get("path")
        if path != expected_path or PATH_RE.fullmatch(str(path)) is None:
            raise HostToolsPinError("host-tools Git closure order or path is invalid")
        mode, contents = _git_blob(source_root, commit, expected_path)
        total_bytes += len(contents)
        if len(contents) > MAX_FILE_BYTES or mode not in {0o644, 0o755}:
            raise HostToolsPinError("host-tools Git closure member exceeds its bound")
        if exact_records and (
            type(record.get("mode")) is not int
            or record["mode"] != mode
            or not isinstance(record.get("sha256"), str)
            or SHA256_RE.fullmatch(str(record["sha256"])) is None
            or record["sha256"] != hashlib.sha256(contents).hexdigest()
        ):
            raise HostToolsPinError("host-tools Git closure differs from its immutable source")
    if total_bytes > 4 * 1024 * 1024:
        raise HostToolsPinError("host-tools Git closure exceeds its total size bound")


def _repository_from_remote(remote: str) -> str:
    value = remote.strip()
    if value.endswith(".git"):
        value = value[:-4]
    if value.startswith("https://github.com/"):
        return value.removeprefix("https://github.com/")
    if value.startswith("git@github.com:"):
        return value.removeprefix("git@github.com:")
    raise HostToolsPinError("host-tools source repository is not GitHub")


def _validate_commit(source_root: Path, host_tools_sha: str, target_sha: str) -> None:
    if SHA_RE.fullmatch(target_sha) is None:
        raise HostToolsPinError("target SHA is not a full lowercase commit")
    if SHA_RE.fullmatch(host_tools_sha) is None:
        raise HostToolsPinError("host-tools SHA is not a full lowercase commit")
    if _git(source_root, "rev-parse", "--verify", "HEAD^{commit}") != target_sha:
        raise HostToolsPinError("target source checkout is not the requested commit")
    pinned_commit_ref = f"{host_tools_sha}^{{commit}}"
    if _git(source_root, "rev-parse", "--verify", pinned_commit_ref, check=False) != "0":
        shallow_state = _git(
            source_root, "rev-parse", "--is-shallow-repository"
        )
        if shallow_state == "true":
            raise HostToolsPinError(
                "host-tools commit is unavailable in shallow history",
                diagnostic_code="shallow_history",
            )
        raise HostToolsPinError(
            "pinned host-tools commit is unavailable",
            diagnostic_code="missing_pinned_commit",
        )
    if _git(source_root, "rev-parse", "--verify", pinned_commit_ref) != host_tools_sha:
        raise HostToolsPinError("host-tools SHA is not a reachable commit")
    if _git(source_root, "cat-file", "-t", host_tools_sha) != "commit":
        raise HostToolsPinError("host-tools SHA is not a commit object")
    if (
        _git(
            source_root,
            "merge-base",
            "--is-ancestor",
            host_tools_sha,
            target_sha,
            check=False,
        )
        != "0"
    ):
        raise HostToolsPinError("host-tools SHA is not an ancestor of the target")


def _bundle_file_names(source_root: Path, *, release_layout: bool = False) -> tuple[str, ...]:
    if not isinstance(source_root, Path) or not source_root.is_absolute():
        raise HostToolsPinError("host-tools source root is invalid")
    if source_root.is_symlink() or not source_root.is_dir():
        raise HostToolsPinError("host-tools source root is unsafe")
    platform_dir = source_root if release_layout else source_root / "platform"
    if platform_dir.is_symlink() or not platform_dir.is_dir():
        raise HostToolsPinError("host-tools platform directory is unsafe")
    tools_dir = platform_dir / "tools"
    if tools_dir.is_symlink() or not tools_dir.is_dir():
        raise HostToolsPinError("host-tools tools directory is unsafe")
    declaration_path = tools_dir / "platform_host_tools_bundle.py"
    try:
        before = declaration_path.lstat()
    except OSError as exc:
        raise HostToolsPinError("host-tools bundle helper is unavailable") from exc
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > MAX_SOURCE_CONTRACT_BYTES
    ):
        raise HostToolsPinError("host-tools bundle declaration metadata is unsafe")
    descriptor = -1
    try:
        descriptor = os.open(
            declaration_path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (
            opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
            or not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_size != before.st_size
            or opened.st_mtime_ns != before.st_mtime_ns
            or opened.st_ctime_ns != before.st_ctime_ns
            or opened.st_size > MAX_SOURCE_CONTRACT_BYTES
        ):
            raise HostToolsPinError("host-tools bundle declaration changed")
        raw = bytearray()
        while len(raw) <= MAX_SOURCE_CONTRACT_BYTES:
            chunk = os.read(descriptor, MAX_SOURCE_CONTRACT_BYTES + 1 - len(raw))
            if not chunk:
                break
            raw.extend(chunk)
        after = os.fstat(descriptor)
        if (
            after.st_dev != opened.st_dev
            or after.st_ino != opened.st_ino
            or not stat.S_ISREG(after.st_mode)
            or after.st_nlink != 1
            or after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
            or after.st_ctime_ns != opened.st_ctime_ns
            or len(raw) != after.st_size
            or len(raw) > MAX_SOURCE_CONTRACT_BYTES
        ):
            raise HostToolsPinError("host-tools bundle declaration changed")
        source = bytes(raw).decode("utf-8")
    except HostToolsPinError:
        raise
    except (OSError, UnicodeError) as exc:
        raise HostToolsPinError("host-tools bundle helper is unavailable") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    return _bundle_file_names_from_source(source)


def _bundle_file_names_from_source(source: str) -> tuple[str, ...]:
    """Parse only the bounded literal bundle closure from immutable source bytes."""
    if not isinstance(source, str) or len(source.encode("utf-8")) > MAX_SOURCE_CONTRACT_BYTES:
        raise HostToolsPinError("host-tools bundle declaration exceeds its bound")
    # Importing target source would make a source-only pin gate depend on
    # arbitrary module code, so parse only its literal HOST_TOOL_FILES tuple.
    declarations = list(
        re.finditer(
            r"(?ms)^HOST_TOOL_FILES\s*=\s*(?:\((?P<parenthesized>.*?)\)|(?P<bare>[^\n]+))\s*$",
            source,
        )
    )
    if len(declarations) != 1:
        raise HostToolsPinError("host-tools closure declaration is missing")
    expression = declarations[0].group("parenthesized")
    if expression is None:
        expression = declarations[0].group("bare") or ""
    declared_groups = tuple(re.findall(r"[A-Z_]+", expression))
    residual_expression = re.sub(r"[A-Z_]+", "", expression)
    allowed_declarations = {
        (
            "PREPARE_ARTIFACT_FILES",
            "PRODUCTION_DEPLOY_CONTROL_FILES",
            "RETAINED_LOAD_ARTIFACT_FILES",
        ),
        (
            "PREPARE_ARTIFACT_FILES",
            "PRODUCTION_DEPLOY_CONTROL_FILES",
            "RETAINED_LOAD_ARTIFACT_FILES",
            "CPU_DIAGNOSTIC_CONTROL_FILES",
        ),
        (
            "PREPARE_ARTIFACT_FILES",
            "PRODUCTION_DEPLOY_CONTROL_FILES",
            "RETAINED_LOAD_ARTIFACT_FILES",
            "CPU_DIAGNOSTIC_CONTROL_FILES",
            "CANDIDATE_RELEASE_CONTROL_FILES",
        ),
    }
    if (
        declared_groups not in allowed_declarations
        or residual_expression.strip(" +\t\r\n")
    ):
        raise HostToolsPinError("host-tools closure declaration is missing")
    group_pattern = re.compile(r"(?m)^([A-Z_]+)\s*=\s*\((.*?)\)", re.DOTALL)
    allowed_groups = {
        "PREPARE_ARTIFACT_FILES",
        "PRODUCTION_DEPLOY_CONTROL_FILES",
        "RETAINED_LOAD_ARTIFACT_FILES",
        "CPU_DIAGNOSTIC_CONTROL_FILES",
        "CANDIDATE_RELEASE_CONTROL_FILES",
    }
    groups_by_name: dict[str, str] = {}
    for match in group_pattern.finditer(source):
        name = match.group(1)
        if name in allowed_groups:
            if name in groups_by_name:
                raise HostToolsPinError("host-tools closure declaration is invalid")
            groups_by_name[name] = match.group(2)
    legacy_group_names = {
        "PREPARE_ARTIFACT_FILES",
        "PRODUCTION_DEPLOY_CONTROL_FILES",
        "RETAINED_LOAD_ARTIFACT_FILES",
    }
    extended_group_names = legacy_group_names | {"CPU_DIAGNOSTIC_CONTROL_FILES"}
    candidate_group_names = extended_group_names | {"CANDIDATE_RELEASE_CONTROL_FILES"}
    if (
        frozenset(declared_groups) not in {frozenset(legacy_group_names), frozenset(extended_group_names), frozenset(candidate_group_names)}
        or frozenset(groups_by_name) not in {frozenset(legacy_group_names), frozenset(extended_group_names), frozenset(candidate_group_names)}
        or not set(declared_groups) <= set(groups_by_name)
    ):
        raise HostToolsPinError("host-tools closure declaration is invalid")
    names: list[str] = []
    parsed_groups: dict[str, tuple[str, ...]] = {}
    for name, group in groups_by_name.items():
        strings = re.findall(r'"([^\"]+)"', group)
        residual = re.sub(r'"[^\"]+"', "", group)
        if residual.strip(" ,\t\r\n"):
            raise HostToolsPinError("host-tools closure declaration is invalid")
        parsed_groups[name] = tuple(strings)
    if (
        "CPU_DIAGNOSTIC_CONTROL_FILES" in parsed_groups
        and parsed_groups["CPU_DIAGNOSTIC_CONTROL_FILES"]
        != ("platform_cpu_diagnostic_plan.py",)
    ):
        raise HostToolsPinError("host-tools closure declaration is invalid")
    for name in declared_groups:
        names.extend(parsed_groups[name])
    if not names or len(names) > MAX_CLOSURE_FILES or len(set(names)) != len(names):
        raise HostToolsPinError("host-tools closure declaration is invalid")
    result = tuple(names)
    if result not in SUPPORTED_HOST_TOOL_LAYOUTS:
        raise HostToolsPinError("host-tools closure does not match a supported layout")
    return result


def _validate_closure(
    source_root: Path,
    closure: object,
    *,
    release_layout: bool = False,
) -> None:
    if not isinstance(closure, list) or not 1 <= len(closure) <= MAX_CLOSURE_FILES:
        raise HostToolsPinError("host-tools closure baseline is invalid")
    records: list[Mapping[str, object]] = []
    for record in closure:
        if not isinstance(record, Mapping) or set(record) != {"mode", "path", "sha256"}:
            raise HostToolsPinError("host-tools closure record is invalid")
        path = record.get("path")
        digest = record.get("sha256")
        mode = record.get("mode")
        if (
            not isinstance(path, str)
            or PATH_RE.fullmatch(path) is None
            or path in {str(item["path"]) for item in records}
            or not isinstance(digest, str)
            or SHA256_RE.fullmatch(digest) is None
            or type(mode) is not int
            or mode not in {0o644, 0o755}
        ):
            raise HostToolsPinError("host-tools closure record is invalid")
        records.append(record)
    expected_paths = tuple(str(record["path"]) for record in records)
    _bundle_file_names(source_root, release_layout=release_layout)
    supported_paths = {
        tuple(f"platform/tools/{name}" for name in layout)
        for layout in SUPPORTED_HOST_TOOL_LAYOUTS
    }
    if expected_paths not in supported_paths:
        raise HostToolsPinError("host-tools closure baseline does not match helper")
    platform_dir = source_root if release_layout else source_root / "platform"
    tools_dir = platform_dir / "tools"
    for record in records:
        path = tools_dir / Path(str(record["path"])).name
        if (
            path.parent != tools_dir
            or platform_dir.is_symlink()
            or tools_dir.is_symlink()
        ):
            raise HostToolsPinError("host-tools closure path escaped its source root")
        try:
            metadata = path.lstat()
            data = path.read_bytes()
        except OSError as exc:
            raise HostToolsPinError("host-tools closure member is unavailable") from exc
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size > MAX_FILE_BYTES
            or stat.S_IMODE(metadata.st_mode) != int(record["mode"])
            or hashlib.sha256(data).hexdigest() != record["sha256"]
        ):
            raise HostToolsPinError("host-tools closure changed without a pin bump")


def resolve_pin(
    source_root: Path,
    *,
    target_sha: str,
    expected_repository: str = EXPECTED_REPOSITORY,
) -> str:
    """Validate the pin and return the immutable host-tools commit."""

    if expected_repository != EXPECTED_REPOSITORY:
        raise HostToolsPinError("host-tools repository policy is invalid")
    payload = _read_pin(source_root)
    if set(payload) != {"schema", "repository", "host_tools_sha", "closure"}:
        raise HostToolsPinError("host-tools pin schema is not closed")
    if type(payload.get("schema")) is not int or payload.get("schema") != SCHEMA:
        raise HostToolsPinError("host-tools pin schema version is invalid")
    if payload.get("repository") != expected_repository:
        raise HostToolsPinError("host-tools pin repository is invalid")
    host_tools_sha = payload.get("host_tools_sha")
    if not isinstance(host_tools_sha, str):
        raise HostToolsPinError("host-tools pin SHA is invalid")
    _validate_commit(source_root, host_tools_sha, target_sha)
    _validate_closure(source_root, payload.get("closure"))
    remote_repository = _repository_from_remote(
        _git(source_root, "remote", "get-url", "origin")
    )
    if remote_repository != expected_repository:
        raise HostToolsPinError("host-tools source repository does not match policy")
    return host_tools_sha


def validate_c_bootstrap(
    source_root: Path,
    *,
    target_sha: str,
    before_sha: str,
    expected_repository: str = EXPECTED_REPOSITORY,
    event_name: str,
    ref: str,
    route_class: str,
    route_reason: str,
    deployable: str,
    runtime_sensitive: str,
    fallback: str,
    expected_gates: str,
) -> None:
    """Validate the non-activating C source route without resolving a host pin.

    This is intentionally narrower than ``resolve_pin``. It proves the active
    installed generation remains pinned to immutable C2, and independently
    validates the exact candidate C bundle closure. The classifier's exact
    evidence-only publisher companion may accompany a host-tools source member,
    but it is not part of the installed closure and cannot qualify by itself.
    It emits no SHA and never supplies deployment authority.
    """
    if expected_repository != EXPECTED_REPOSITORY:
        raise HostToolsPinError("host-tools repository policy is invalid")
    if event_name != "push" or ref != "refs/heads/dev":
        raise HostToolsPinError("C bootstrap event is not an allowed dev push")
    if (
        route_class != "full"
        or route_reason
        != "trusted candidate-packaging change requires full verification and is non-deployable"
        or deployable != "false"
        or runtime_sensitive != "false"
        or fallback != "false"
    ):
        raise HostToolsPinError("C bootstrap classifier route is not exact")
    try:
        gates = json.loads(expected_gates)
    except (TypeError, json.JSONDecodeError) as exc:
        raise HostToolsPinError("C bootstrap full-gate declaration is invalid") from exc
    try:
        if __package__:
            from .platform_ci_classifier import (
                FULL_GATE_IDS,
                HOST_TOOLS_C_LOCK_COMPANION_PATH,
                _is_host_tools_c_bootstrap_only,
            )
        else:  # pragma: no cover - exercised by the runner-side CLI
            from platform_ci_classifier import (
                FULL_GATE_IDS,
                HOST_TOOLS_C_LOCK_COMPANION_PATH,
                _is_host_tools_c_bootstrap_only,
            )
    except ImportError as exc:  # pragma: no cover - a broken verifier package
        raise HostToolsPinError("C bootstrap classifier contract is unavailable") from exc
    if gates != list(FULL_GATE_IDS):
        raise HostToolsPinError("C bootstrap must retain every full verification gate")
    if (
        not isinstance(source_root, Path)
        or not source_root.is_absolute()
        or source_root.is_symlink()
        or not source_root.is_dir()
    ):
        raise HostToolsPinError("C bootstrap source root is unsafe")
    if SHA_RE.fullmatch(target_sha) is None or SHA_RE.fullmatch(before_sha) is None:
        raise HostToolsPinError("C bootstrap source range is invalid")
    if target_sha == before_sha:
        raise HostToolsPinError("C bootstrap source range is empty")
    if _git(source_root, "rev-parse", "--verify", "HEAD^{commit}") != target_sha:
        raise HostToolsPinError("C bootstrap checkout is not the requested target")
    if _git(source_root, "status", "--porcelain", "--untracked-files=all"):
        raise HostToolsPinError("C bootstrap checkout is not clean")
    if _git(
        source_root, "merge-base", "--is-ancestor", before_sha, target_sha, check=False
    ) != "0":
        raise HostToolsPinError("C bootstrap before SHA is not an ancestor")
    changed_raw = _git_bytes(
        source_root,
        "diff", "--name-only", "--no-renames", "-z", before_sha, target_sha,
        "--", max_bytes=256 * 1024,
    )
    try:
        changed_paths = [
            item.decode("utf-8", errors="strict")
            for item in changed_raw.rstrip(b"\0").split(b"\0")
            if item
        ]
    except UnicodeError as exc:
        raise HostToolsPinError("C bootstrap changed-file list is invalid") from exc
    if not changed_paths or len(changed_paths) != len(set(changed_paths)):
        raise HostToolsPinError("C bootstrap changed-file list is invalid")
    if not _is_host_tools_c_bootstrap_only(changed_paths):
        raise HostToolsPinError("C bootstrap changed paths escape the closed family")
    remote_repository = _repository_from_remote(
        _git(source_root, "remote", "get-url", "origin")
    )
    if remote_repository != expected_repository:
        raise HostToolsPinError("host-tools source repository does not match policy")
    if HOST_TOOLS_C_LOCK_COMPANION_PATH in changed_paths:
        _validate_c_web_lock_companion(
            source_root,
            before_sha,
            target_sha,
            lock_path=HOST_TOOLS_C_LOCK_COMPANION_PATH,
        )

    target_pin_bytes = _git_bytes(
        source_root, "show", f"{target_sha}:{PIN_RELATIVE_PATH.as_posix()}",
        max_bytes=MAX_PIN_BYTES,
    )
    before_pin_bytes = _git_bytes(
        source_root, "show", f"{before_sha}:{PIN_RELATIVE_PATH.as_posix()}",
        max_bytes=MAX_PIN_BYTES,
    )
    if target_pin_bytes != before_pin_bytes:
        raise HostToolsPinError("C bootstrap changed the active host-tools pin")
    current_pin_path = source_root / PIN_RELATIVE_PATH
    if current_pin_path.read_bytes() != target_pin_bytes:
        raise HostToolsPinError("C bootstrap checkout pin differs from its Git blob")
    payload = _read_pin(source_root)
    if set(payload) != {"schema", "repository", "host_tools_sha", "closure"}:
        raise HostToolsPinError("active host-tools pin schema is not closed")
    if type(payload.get("schema")) is not int or payload.get("schema") != SCHEMA:
        raise HostToolsPinError("active host-tools pin schema version is invalid")
    if payload.get("repository") != expected_repository:
        raise HostToolsPinError("active host-tools pin repository is invalid")
    pinned_sha = payload.get("host_tools_sha")
    if not isinstance(pinned_sha, str) or SHA_RE.fullmatch(pinned_sha) is None:
        raise HostToolsPinError("active host-tools pin SHA is invalid")
    _validate_commit(source_root, pinned_sha, target_sha)
    if _git(
        source_root, "merge-base", "--is-ancestor", pinned_sha, before_sha, check=False
    ) != "0":
        raise HostToolsPinError("active host-tools generation is newer than the base")
    pinned_bundle = _git_bytes(
        source_root,
        "show", f"{pinned_sha}:platform/tools/platform_host_tools_bundle.py",
        max_bytes=MAX_SOURCE_CONTRACT_BYTES,
    )
    try:
        pinned_names = _bundle_file_names_from_source(
            pinned_bundle.decode("utf-8", errors="strict")
        )
    except UnicodeError as exc:
        raise HostToolsPinError("active host-tools bundle declaration is invalid") from exc
    _validate_git_closure(
        source_root,
        pinned_sha,
        payload.get("closure"),
        tuple(f"platform/tools/{name}" for name in pinned_names),
    )

    candidate_bundle = _git_bytes(
        source_root,
        "show", f"{target_sha}:platform/tools/platform_host_tools_bundle.py",
        max_bytes=MAX_SOURCE_CONTRACT_BYTES,
    )
    try:
        candidate_names = _bundle_file_names_from_source(
            candidate_bundle.decode("utf-8", errors="strict")
        )
    except UnicodeError as exc:
        raise HostToolsPinError("candidate C bundle declaration is invalid") from exc
    if candidate_names != CANDIDATE_RELEASE_HOST_TOOL_NAMES:
        raise HostToolsPinError("candidate C bundle closure is not the exact v5 layout")
    candidate_records = [
        {"path": f"platform/tools/{name}"} for name in candidate_names
    ]
    _validate_git_closure(
        source_root,
        target_sha,
        candidate_records,
        tuple(f"platform/tools/{name}" for name in candidate_names),
        exact_records=False,
    )


def validate_release_pin(
    release_root: Path,
    *,
    expected_host_tools_sha: str,
    expected_repository: str = EXPECTED_REPOSITORY,
) -> dict[str, object]:
    """Validate a deployed release's flattened copy of the repository pin.

    The immutable release has ``contracts/`` and ``tools/`` at its root, while
    the source-checkout resolver deliberately requires ``platform/contracts/``
    and ``platform/tools/``. This validates the same closed pin and exact
    closure bytes without invoking Git or changing ``resolve_pin`` semantics.
    The caller must bind ``release_root`` to its separately verified release
    manifest/source SHA.
    """
    if expected_repository != EXPECTED_REPOSITORY:
        raise HostToolsPinError("host-tools repository policy is invalid")
    if not isinstance(expected_host_tools_sha, str) or SHA_RE.fullmatch(expected_host_tools_sha) is None:
        raise HostToolsPinError("expected host-tools SHA is invalid")
    payload = _read_release_pin(release_root)
    if set(payload) != {"schema", "repository", "host_tools_sha", "closure"}:
        raise HostToolsPinError("host-tools pin schema is not closed")
    if type(payload.get("schema")) is not int or payload.get("schema") != SCHEMA:
        raise HostToolsPinError("host-tools pin schema version is invalid")
    if payload.get("repository") != expected_repository:
        raise HostToolsPinError("host-tools pin repository is invalid")
    host_tools_sha = payload.get("host_tools_sha")
    if host_tools_sha != expected_host_tools_sha:
        raise HostToolsPinError("host-tools pin identity differs")
    _validate_closure(release_root, payload.get("closure"), release_layout=True)
    return payload


def _remove_private_output_if_owned(
    parent_descriptor: int, name: str, identity: tuple[int, int] | None
) -> None:
    if identity is None:
        return
    try:
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            (current.st_dev, current.st_ino) == identity
            and stat.S_ISREG(current.st_mode)
            and current.st_nlink == 1
            and current.st_uid == os.geteuid()
        ):
            os.unlink(name, dir_fd=parent_descriptor)
    except OSError:
        # Cleanup is best effort and never follows or removes a replacement.
        return


def _write_private_pin_output(output_path: Path, host_tools_sha: str) -> None:
    """Create a canonical pin line at a new private path without clobbering it."""
    if (
        not isinstance(output_path, Path)
        or not output_path.is_absolute()
        or output_path.name in {"", ".", ".."}
        or any(part in {".", ".."} for part in output_path.parts[1:])
        or SHA_RE.fullmatch(host_tools_sha) is None
    ):
        raise HostToolsPinError("host-tools pin private output is invalid")

    parent_descriptor = -1
    descriptor = -1
    created_identity: tuple[int, int] | None = None
    name = output_path.name
    try:
        parent_before = output_path.parent.lstat()
        if (
            stat.S_ISLNK(parent_before.st_mode)
            or not stat.S_ISDIR(parent_before.st_mode)
            or parent_before.st_uid != os.geteuid()
            or parent_before.st_mode & 0o022
        ):
            raise HostToolsPinError("host-tools pin private output parent is unsafe")
        parent_descriptor = os.open(
            output_path.parent,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        parent_opened = os.fstat(parent_descriptor)
        if (
            (parent_before.st_dev, parent_before.st_ino)
            != (parent_opened.st_dev, parent_opened.st_ino)
            or not stat.S_ISDIR(parent_opened.st_mode)
            or parent_opened.st_uid != os.geteuid()
            or parent_opened.st_mode & 0o022
        ):
            raise HostToolsPinError("host-tools pin private output parent changed")

        descriptor = os.open(
            name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent_descriptor,
        )
        created = os.fstat(descriptor)
        created_identity = (created.st_dev, created.st_ino)
        os.fchmod(descriptor, 0o600)
        payload = (host_tools_sha + "\n").encode("ascii")
        written = 0
        while written < len(payload):
            count = os.write(descriptor, payload[written:])
            if count <= 0:
                raise OSError("private output write made no progress")
            written += count
        os.fsync(descriptor)
        finished = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            (finished.st_dev, finished.st_ino) != created_identity
            or (named.st_dev, named.st_ino) != created_identity
            or not stat.S_ISREG(finished.st_mode)
            or not stat.S_ISREG(named.st_mode)
            or finished.st_uid != os.geteuid()
            or named.st_uid != os.geteuid()
            or stat.S_IMODE(finished.st_mode) != 0o600
            or stat.S_IMODE(named.st_mode) != 0o600
            or finished.st_nlink != 1
            or named.st_nlink != 1
            or finished.st_size != len(payload)
            or named.st_size != len(payload)
        ):
            raise HostToolsPinError("host-tools pin private output metadata is unsafe")
        closing_descriptor = descriptor
        descriptor = -1
        os.close(closing_descriptor)
    except HostToolsPinError:
        _remove_private_output_if_owned(parent_descriptor, name, created_identity)
        raise
    except OSError as exc:
        _remove_private_output_if_owned(parent_descriptor, name, created_identity)
        raise HostToolsPinError("host-tools pin private output is unavailable") from exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if parent_descriptor >= 0:
            try:
                os.close(parent_descriptor)
            except OSError:
                pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    resolve = subparsers.add_parser("resolve")
    resolve.add_argument("--source-root", required=True)
    resolve.add_argument("--target-sha", required=True)
    resolve.add_argument("--expected-repository", required=True)
    resolve.add_argument("--private-output")
    bootstrap = subparsers.add_parser("validate-c-bootstrap")
    bootstrap.add_argument("--source-root", required=True)
    bootstrap.add_argument("--target-sha", required=True)
    bootstrap.add_argument("--before-sha", required=True)
    bootstrap.add_argument("--expected-repository", required=True)
    bootstrap.add_argument("--event-name", required=True)
    bootstrap.add_argument("--ref", required=True)
    bootstrap.add_argument("--route-class", required=True)
    bootstrap.add_argument("--route-reason", required=True)
    bootstrap.add_argument("--deployable", required=True)
    bootstrap.add_argument("--runtime-sensitive", required=True)
    bootstrap.add_argument("--fallback", required=True)
    bootstrap.add_argument("--expected-gates", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "resolve":
            host_tools_sha = resolve_pin(
                Path(arguments.source_root),
                target_sha=arguments.target_sha,
                expected_repository=arguments.expected_repository,
            )
            if arguments.private_output is None:
                print(host_tools_sha)
            else:
                _write_private_pin_output(
                    Path(arguments.private_output), host_tools_sha
                )
            return 0
        if arguments.command == "validate-c-bootstrap":
            validate_c_bootstrap(
                Path(arguments.source_root),
                target_sha=arguments.target_sha,
                before_sha=arguments.before_sha,
                expected_repository=arguments.expected_repository,
                event_name=arguments.event_name,
                ref=arguments.ref,
                route_class=arguments.route_class,
                route_reason=arguments.route_reason,
                deployable=arguments.deployable,
                runtime_sensitive=arguments.runtime_sensitive,
                fallback=arguments.fallback,
                expected_gates=arguments.expected_gates,
            )
            return 0
    except HostToolsPinError as exc:
        if exc.diagnostic_code in {"shallow_history", "missing_pinned_commit"}:
            print(f"host-tools pin is invalid: {exc.diagnostic_code}", file=sys.stderr)
        else:
            print("host-tools pin is invalid", file=sys.stderr)
        return 2
    except (OSError, ValueError):
        print("host-tools pin is invalid", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
