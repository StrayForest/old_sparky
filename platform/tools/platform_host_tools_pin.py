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
    # The closure declaration is deliberately simple and bounded.  Importing
    # target source here would make a source-only pin gate depend on arbitrary
    # module imports, so parse only its literal HOST_TOOL_FILES tuple.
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
    names = _bundle_file_names(source_root, release_layout=release_layout)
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
