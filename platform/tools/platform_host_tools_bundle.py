#!/usr/bin/env python3
"""Build and verify the immutable production host-tools handoff.

This module is intentionally stdlib-only.  CI uses it on a secret-free
runner to create a deterministic archive for an operator/host-image
provisioning step.  The production workflow may verify the archive as data,
but it never executes an installer from it or copies it to the host.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
import zipfile


SCHEMA = 1
TOOLSET_VERSION = "production-host-tools-v5"
MAX_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024
MAX_SOURCE_CONTRACT_BYTES = 64 * 1024
LEGACY_MAX_FILE_COUNT = 32
MAX_FILE_COUNT = 43
MEMBER_ROOT = "platform-host-tools"
SOURCE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_FILE_RE = re.compile(r"^platform_[A-Za-z0-9_.-]+\.(?:py|sh)$")

# This is the complete release-independent closure used by the fixed
# dispatcher and production deployment control after one generation is
# provisioned.  Runtime/application files, run wrappers, and the candidate
# deploy closure remain outside this host trust bundle.
PREPARE_ARTIFACT_FILES = (
    "platform_workflow_remote_dispatch.py",
    "platform_workflow_input_guard.py",
    "platform_prepare_artifact_dir.py",
)
PRODUCTION_DEPLOY_CONTROL_FILES = (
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
)
RETAINED_LOAD_ARTIFACT_FILES = (
    "platform_retained_load_export_executor.py",
)
CPU_DIAGNOSTIC_CONTROL_FILES = ("platform_cpu_diagnostic_plan.py",)
# The candidate-release control plane is release-independent. These members
# are copied into the immutable C generation and never loaded from the target
# E/P application artifact. Keep the literal closure closed and review every
# caller/import whenever one member is added.
CANDIDATE_RELEASE_CONTROL_FILES = (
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
# The installed legacy generation remains a fixed 14-file, three-component
# contract. The diagnostic and candidate-release layouts each extend that
# exact contract with their own fixed ordered members.
LEGACY_HOST_TOOL_FILES = (
    PREPARE_ARTIFACT_FILES
    + PRODUCTION_DEPLOY_CONTROL_FILES
    + RETAINED_LOAD_ARTIFACT_FILES
)
CPU_DIAGNOSTIC_HOST_TOOL_FILES = (
    LEGACY_HOST_TOOL_FILES + CPU_DIAGNOSTIC_CONTROL_FILES
)
CANONICAL_HOST_TOOL_FILES = CPU_DIAGNOSTIC_HOST_TOOL_FILES
HOST_TOOL_FILES = (
    PREPARE_ARTIFACT_FILES
    + PRODUCTION_DEPLOY_CONTROL_FILES
    + RETAINED_LOAD_ARTIFACT_FILES
    + CPU_DIAGNOSTIC_CONTROL_FILES
    + CANDIDATE_RELEASE_CONTROL_FILES
)
COMPONENT_FILES = {
    "prepare_artifact": PREPARE_ARTIFACT_FILES,
    "production_deploy_control": PRODUCTION_DEPLOY_CONTROL_FILES,
    "retained_load_artifact_cleanup": RETAINED_LOAD_ARTIFACT_FILES,
    "cpu_diagnostic_control": CPU_DIAGNOSTIC_CONTROL_FILES,
    "candidate_release_control": CANDIDATE_RELEASE_CONTROL_FILES,
}
CAPABILITIES = (
    "artifact_prepare",
    "input_guard",
    "production_dispatcher",
    "production_supervisor",
    "production_deploy_control",
    "release_baseline",
    "retained_load_export_cleanup",
    "retained_load_source_binding",
    "python_isolated",
    "python_bytecode_disabled",
    "cpu_diagnostic_plan_control",
    "candidate_acceptance_receipt",
    "candidate_public_gate",
    "trusted_release_control",
)
LEGACY_COMPONENT_FILES = {
    "prepare_artifact": PREPARE_ARTIFACT_FILES,
    "production_deploy_control": PRODUCTION_DEPLOY_CONTROL_FILES,
    "retained_load_artifact_cleanup": RETAINED_LOAD_ARTIFACT_FILES,
}
LEGACY_CAPABILITIES = (
    "artifact_prepare",
    "input_guard",
    "production_dispatcher",
    "production_supervisor",
    "production_deploy_control",
    "release_baseline",
    "retained_load_export_cleanup",
    "retained_load_source_binding",
    "python_isolated",
    "python_bytecode_disabled",
)
CPU_DIAGNOSTIC_COMPONENT_FILES = {
    "prepare_artifact": PREPARE_ARTIFACT_FILES,
    "production_deploy_control": PRODUCTION_DEPLOY_CONTROL_FILES,
    "retained_load_artifact_cleanup": RETAINED_LOAD_ARTIFACT_FILES,
    "cpu_diagnostic_control": CPU_DIAGNOSTIC_CONTROL_FILES,
}
CPU_DIAGNOSTIC_CAPABILITIES = tuple(
    value for value in CAPABILITIES if value not in {
        "candidate_acceptance_receipt", "candidate_public_gate", "trusted_release_control",
    }
)
CANONICAL_COMPONENT_FILES = {
    "prepare_artifact": PREPARE_ARTIFACT_FILES,
    "production_deploy_control": PRODUCTION_DEPLOY_CONTROL_FILES,
    "retained_load_artifact_cleanup": RETAINED_LOAD_ARTIFACT_FILES,
    "cpu_diagnostic_control": CPU_DIAGNOSTIC_CONTROL_FILES,
    "candidate_release_control": CANDIDATE_RELEASE_CONTROL_FILES,
}
CANONICAL_CAPABILITIES = CAPABILITIES
SUPPORTED_HOST_TOOL_FILES = frozenset(HOST_TOOL_FILES)
SUPPORTED_LAYOUTS = (
    {
        "files": LEGACY_HOST_TOOL_FILES,
        "components": LEGACY_COMPONENT_FILES,
        "capabilities": LEGACY_CAPABILITIES,
        "toolset_version": "production-host-tools-v3",
    },
    {
        "files": CPU_DIAGNOSTIC_HOST_TOOL_FILES,
        "components": CPU_DIAGNOSTIC_COMPONENT_FILES,
        "capabilities": CPU_DIAGNOSTIC_CAPABILITIES,
        "toolset_version": "production-host-tools-v4",
    },
    {
        "files": HOST_TOOL_FILES,
        "components": CANONICAL_COMPONENT_FILES,
        "capabilities": CANONICAL_CAPABILITIES,
        "toolset_version": "production-host-tools-v5",
    },
)
EXECUTABLE_MODE = 0o555
DATA_MODE = 0o444


class HostToolsBundleError(ValueError):
    """Bounded validation failure for the offline host-tools contract."""


def _source_path(source_root: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or SAFE_FILE_RE.fullmatch(name) is None
        or name not in SUPPORTED_HOST_TOOL_FILES
    ):
        raise HostToolsBundleError("host-tools file allowlist is invalid")
    path = source_root / "platform" / "tools" / name
    if path.parent != source_root / "platform" / "tools":
        raise HostToolsBundleError("host-tools source path escaped its directory")
    return path


def _regular_file(path: Path, max_size: int) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HostToolsBundleError("host-tools source file is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_size > max_size
    ):
        raise HostToolsBundleError("host-tools source file metadata is unsafe")
    return metadata


def _regular_source(path: Path) -> os.stat_result:
    return _regular_file(path, MAX_FILE_BYTES)


def _regular_directory(path: Path) -> os.stat_result:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise HostToolsBundleError("host-tools source directory is unavailable") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise HostToolsBundleError("host-tools source directory is unsafe")
    return metadata


def _read_source(path: Path) -> bytes:
    """Read one source member while rejecting replacement races."""

    before = _regular_source(path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise HostToolsBundleError("host-tools source file cannot be opened") from exc
    try:
        opened = os.fstat(descriptor)
        if (
            opened.st_dev != before.st_dev
            or opened.st_ino != before.st_ino
            or opened.st_nlink != 1
            or not stat.S_ISREG(opened.st_mode)
            or opened.st_size > MAX_FILE_BYTES
        ):
            raise HostToolsBundleError("host-tools source file changed")
        data = bytearray()
        while len(data) <= MAX_FILE_BYTES:
            chunk = os.read(descriptor, MAX_FILE_BYTES + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        after = os.fstat(descriptor)
        if (
            after.st_dev != opened.st_dev
            or after.st_ino != opened.st_ino
            or after.st_nlink != 1
            or not stat.S_ISREG(after.st_mode)
            or after.st_size != opened.st_size
            or len(data) != after.st_size
            or len(data) > MAX_FILE_BYTES
        ):
            raise HostToolsBundleError("host-tools source file changed")
        return bytes(data)
    except OSError as exc:
        raise HostToolsBundleError("host-tools source file cannot be read") from exc
    finally:
        os.close(descriptor)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json(payload: object) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("ascii")


def _capabilities_text(source_sha: str, layout: dict[str, object] | None = None) -> bytes:
    selected = _layout_for_files(HOST_TOOL_FILES) if layout is None else layout
    capabilities = selected["capabilities"]
    components = selected["components"]
    assert isinstance(capabilities, tuple) and isinstance(components, dict)
    lines = [
        f"schema={SCHEMA}",
        f"toolset_version={selected['toolset_version']}",
        f"source_sha={source_sha}",
        *(f"capability={capability}" for capability in capabilities),
        *(f"component={component}" for component in components),
        *(
            f"component_file={component}:{name}"
            for component, names in components.items()
            for name in names
        ),
    ]
    return ("\n".join(lines) + "\n").encode("ascii")


def _zip_info(name: str, mode: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(f"{MEMBER_ROOT}/{name}")
    info.date_time = (1980, 1, 1, 0, 0, 0)
    info.compress_type = zipfile.ZIP_STORED
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | (mode & 0o7777)) << 16
    info.flag_bits = 0
    return info


def _manifest(
    source_sha: str,
    records: list[dict[str, object]],
    layout: dict[str, object] | None = None,
) -> dict[str, object]:
    selected = _layout_for_files(HOST_TOOL_FILES) if layout is None else layout
    capabilities = selected["capabilities"]
    components = selected["components"]
    assert isinstance(capabilities, tuple) and isinstance(components, dict)
    return {
        "schema": SCHEMA,
        "toolset_version": selected["toolset_version"],
        "source_sha": source_sha,
        "generation": source_sha,
        "capabilities": list(capabilities),
        "components": {
            component: list(names) for component, names in components.items()
        },
        "limits": {
            "max_bundle_bytes": MAX_BUNDLE_BYTES,
            "max_file_bytes": MAX_FILE_BYTES,
            "max_file_count": (
                MAX_FILE_COUNT
                if selected["toolset_version"] == "production-host-tools-v5"
                else LEGACY_MAX_FILE_COUNT
            ),
        },
        "files": records,
    }


def _layout_for_files(names: tuple[str, ...]) -> dict[str, object]:
    for layout in SUPPORTED_LAYOUTS:
        if names == layout["files"]:
            return layout
    raise HostToolsBundleError("host-tools closure layout is unsupported")


def _literal_assignment(module: ast.Module, name: str) -> ast.expr:
    matches: list[ast.expr] = []
    for statement in module.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name
            for target in statement.targets
        ):
            matches.append(statement.value)
        elif isinstance(statement, ast.AnnAssign) and (
            isinstance(statement.target, ast.Name) and statement.target.id == name
        ):
            if statement.value is None:
                raise HostToolsBundleError("host-tools source contract is not literal")
            matches.append(statement.value)
    if len(matches) != 1:
        raise HostToolsBundleError("host-tools source contract is ambiguous")
    return matches[0]


def _literal_string_tuple(value: ast.expr) -> tuple[str, ...]:
    if not isinstance(value, (ast.Tuple, ast.List)):
        raise HostToolsBundleError("host-tools source tuple is invalid")
    items: list[str] = []
    for item in value.elts:
        if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
            raise HostToolsBundleError("host-tools source tuple is not literal")
        items.append(item.value)
    if len(items) != len(set(items)):
        raise HostToolsBundleError("host-tools source tuple contains duplicates")
    return tuple(items)


def _closure_group_order(value: ast.expr) -> tuple[str, ...]:
    if isinstance(value, ast.Name):
        return (value.id,)
    if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Add):
        return _closure_group_order(value.left) + _closure_group_order(value.right)
    raise HostToolsBundleError("host-tools closure declaration is invalid")


def _source_layout(source_root: Path) -> dict[str, object]:
    """Read a fixed supported source declaration without importing candidate code."""

    _regular_directory(source_root)
    _regular_directory(source_root / "platform")
    _regular_directory(source_root / "platform" / "tools")
    helper_path = source_root / "platform" / "tools" / "platform_host_tools_bundle.py"
    raw = _read_source(helper_path)
    if len(raw) > MAX_SOURCE_CONTRACT_BYTES:
        raise HostToolsBundleError("host-tools source contract exceeds its bound")
    try:
        module = ast.parse(raw.decode("utf-8"), filename="platform_host_tools_bundle.py")
    except (UnicodeError, SyntaxError, ValueError, RecursionError) as exc:
        raise HostToolsBundleError("host-tools source contract cannot be parsed") from exc
    group_order = _closure_group_order(_literal_assignment(module, "HOST_TOOL_FILES"))
    expected_orders = (
        ("PREPARE_ARTIFACT_FILES", "PRODUCTION_DEPLOY_CONTROL_FILES", "RETAINED_LOAD_ARTIFACT_FILES"),
        (
            "PREPARE_ARTIFACT_FILES", "PRODUCTION_DEPLOY_CONTROL_FILES",
            "RETAINED_LOAD_ARTIFACT_FILES", "CPU_DIAGNOSTIC_CONTROL_FILES",
        ),
        (
            "PREPARE_ARTIFACT_FILES", "PRODUCTION_DEPLOY_CONTROL_FILES",
            "RETAINED_LOAD_ARTIFACT_FILES", "CPU_DIAGNOSTIC_CONTROL_FILES",
            "CANDIDATE_RELEASE_CONTROL_FILES",
        ),
    )
    if group_order not in expected_orders:
        raise HostToolsBundleError("host-tools closure declaration is unsupported")
    names: list[str] = []
    groups_by_name: dict[str, tuple[str, ...]] = {}
    for group in group_order:
        values = _literal_string_tuple(_literal_assignment(module, group))
        groups_by_name[group] = values
        names.extend(values)
    layout = _layout_for_files(tuple(names))

    raw_components = _literal_assignment(module, "COMPONENT_FILES")
    if not isinstance(raw_components, ast.Dict) or len(raw_components.keys) > 8:
        raise HostToolsBundleError("host-tools component declaration is invalid")
    components: dict[str, tuple[str, ...]] = {}
    for key, value in zip(raw_components.keys, raw_components.values):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            raise HostToolsBundleError("host-tools component name is not literal")
        if key.value in components:
            raise HostToolsBundleError("host-tools component name is duplicated")
        if not isinstance(value, ast.Name) or value.id not in groups_by_name:
            raise HostToolsBundleError("host-tools component group is not fixed")
        components[key.value] = groups_by_name[value.id]
    if components != layout["components"]:
        raise HostToolsBundleError("host-tools component contract does not match closure")

    capabilities = _literal_string_tuple(_literal_assignment(module, "CAPABILITIES"))
    if capabilities != layout["capabilities"]:
        raise HostToolsBundleError("host-tools capability contract does not match closure")
    version_expr = _literal_assignment(module, "TOOLSET_VERSION")
    if not isinstance(version_expr, ast.Constant) or version_expr.value != layout["toolset_version"]:
        raise HostToolsBundleError("host-tools version contract does not match closure")
    return layout


def build_bundle(source_root: Path, source_sha: str, output: Path) -> dict[str, object]:
    """Create a deterministic ZIP and return its verified manifest summary."""

    if SOURCE_SHA_RE.fullmatch(source_sha) is None:
        raise HostToolsBundleError("source SHA is invalid")
    _regular_directory(source_root)
    _regular_directory(source_root / "platform")
    _regular_directory(source_root / "platform" / "tools")
    layout = _source_layout(source_root)
    names = layout["files"]
    assert isinstance(names, tuple)
    if len(names) > MAX_FILE_COUNT:
        raise HostToolsBundleError("host-tools closure exceeds its file bound")

    contents: dict[str, bytes] = {}
    records: list[dict[str, object]] = []
    for name in names:
        path = _source_path(source_root, name)
        data = _read_source(path)
        mode = EXECUTABLE_MODE
        contents[name] = data
        records.append(
            {"path": name, "sha256": _sha256_bytes(data), "mode": mode}
        )

    capabilities = _capabilities_text(source_sha, layout)
    contents["capabilities.txt"] = capabilities
    records.append(
        {
            "path": "capabilities.txt",
            "sha256": _sha256_bytes(capabilities),
            "mode": DATA_MODE,
        }
    )
    records.sort(key=lambda record: str(record["path"]))
    manifest = _manifest(source_sha, records, layout)
    manifest_bytes = _canonical_json(manifest)

    output.parent.mkdir(parents=True, exist_ok=True)
    _regular_directory(output.parent)
    temporary = output.with_name(f".{output.name}.tmp")
    temporary_created = False
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        temporary_created = True
        with os.fdopen(descriptor, "w+b") as stream:
            with zipfile.ZipFile(
                stream,
                mode="w",
                compression=zipfile.ZIP_STORED,
                allowZip64=False,
            ) as archive:
                archive.writestr(_zip_info("capabilities.txt", DATA_MODE), capabilities)
                for name in names:
                    archive.writestr(_zip_info(name, EXECUTABLE_MODE), contents[name])
                archive.writestr(_zip_info("manifest.json", DATA_MODE), manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        temporary_metadata = _regular_file(temporary, MAX_BUNDLE_BYTES)
        if temporary_metadata.st_mode & 0o077 or temporary_metadata.st_size > MAX_BUNDLE_BYTES:
            raise HostToolsBundleError("host-tools bundle exceeds its bound")
        os.replace(temporary, output)
        output_directory_fd = os.open(
            output.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(output_directory_fd)
        finally:
            os.close(output_directory_fd)
    except (HostToolsBundleError, OSError, ValueError, zipfile.BadZipFile) as exc:
        if temporary_created:
            try:
                temporary.unlink()
            except OSError:
                pass
        if isinstance(exc, HostToolsBundleError):
            raise
        raise HostToolsBundleError("host-tools bundle could not be written") from exc
    return verify_bundle(output, expected_source_sha=source_sha)


def _safe_member(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if (
        not name.startswith(f"{MEMBER_ROOT}/")
        or name.count("/") != 1
        or name.endswith("/")
        or "\\" in name
        or any(part in {"", ".", ".."} for part in name.split("/"))
        or info.is_dir()
        or info.compress_type != zipfile.ZIP_STORED
    ):
        raise HostToolsBundleError("host-tools archive member path is unsafe")
    mode = (info.external_attr >> 16) & 0o177777
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise HostToolsBundleError("host-tools archive member type is unsafe")
    return name.split("/", 1)[1]


def _layout_from_manifest(payload: object) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise HostToolsBundleError("host-tools manifest is not an object")
    records = payload.get("files")
    if not isinstance(records, list):
        raise HostToolsBundleError("host-tools manifest file records are invalid")
    paths: list[str] = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            raise HostToolsBundleError("host-tools manifest file record is invalid")
        if record["path"] != "capabilities.txt":
            paths.append(record["path"])
    for layout in SUPPORTED_LAYOUTS:
        expected_paths = sorted(layout["files"])
        if (
            paths == expected_paths
            and payload.get("toolset_version") == layout["toolset_version"]
            and payload.get("capabilities") == list(layout["capabilities"])
            and payload.get("components") == {
                component: list(names)
                for component, names in layout["components"].items()
            }
        ):
            return layout
    raise HostToolsBundleError("host-tools manifest layout is unsupported")


def _validate_manifest(
    payload: object,
    expected_source_sha: str | None,
    layout: dict[str, object] | None = None,
) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise HostToolsBundleError("host-tools manifest is not an object")
    if set(payload) != {
        "schema",
        "toolset_version",
        "source_sha",
        "generation",
        "capabilities",
        "components",
        "limits",
        "files",
    }:
        raise HostToolsBundleError("host-tools manifest schema is not closed")
    source_sha = payload.get("source_sha")
    if not isinstance(source_sha, str) or SOURCE_SHA_RE.fullmatch(source_sha) is None:
        raise HostToolsBundleError("host-tools source SHA is invalid")
    if expected_source_sha is not None and source_sha != expected_source_sha:
        raise HostToolsBundleError("host-tools source SHA does not match target")
    selected = _layout_from_manifest(payload) if layout is None else layout
    if (
        type(payload.get("schema")) is not int
        or payload.get("schema") != SCHEMA
        or type(payload.get("toolset_version")) is not str
        or payload.get("toolset_version") != selected["toolset_version"]
    ):
        raise HostToolsBundleError("host-tools manifest version is invalid")
    if payload.get("generation") != source_sha:
        raise HostToolsBundleError("host-tools generation is not source-bound")
    capabilities = payload.get("capabilities")
    if capabilities != list(selected["capabilities"]):
        raise HostToolsBundleError("host-tools capabilities are invalid")
    components = payload.get("components")
    if components != {
        component: list(names) for component, names in selected["components"].items()
    }:
        raise HostToolsBundleError("host-tools component closure is invalid")
    limits = payload.get("limits")
    expected_limits = {
        "max_bundle_bytes": MAX_BUNDLE_BYTES,
        "max_file_bytes": MAX_FILE_BYTES,
        "max_file_count": (
            MAX_FILE_COUNT
            if selected["toolset_version"] == "production-host-tools-v5"
            else LEGACY_MAX_FILE_COUNT
        ),
    }
    if (
        not isinstance(limits, dict)
        or set(limits) != set(expected_limits)
        or any(
            type(limits[key]) is not int or limits[key] != expected_limits[key]
            for key in expected_limits
        )
    ):
        raise HostToolsBundleError("host-tools limits are invalid")
    records = payload.get("files")
    names = selected["files"]
    assert isinstance(names, tuple)
    if not isinstance(records, list) or len(records) != len(names) + 1:
        raise HostToolsBundleError("host-tools manifest file count is invalid")
    expected_paths = set(names) | {"capabilities.txt"}
    actual_paths: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "mode"}:
            raise HostToolsBundleError("host-tools file record is invalid")
        path = record.get("path")
        digest = record.get("sha256")
        mode = record.get("mode")
        if (
            not isinstance(path, str)
            or path not in expected_paths
            or path in actual_paths
            or not isinstance(digest, str)
            or SHA256_RE.fullmatch(digest) is None
            or type(mode) is not int
            or mode != (DATA_MODE if path == "capabilities.txt" else EXECUTABLE_MODE)
        ):
            raise HostToolsBundleError("host-tools file record is invalid")
        actual_paths.add(path)
    if actual_paths != expected_paths or [
        record["path"] for record in records
    ] != sorted(actual_paths):
        raise HostToolsBundleError("host-tools manifest ordering is invalid")
    return payload


def verify_bundle(
    bundle: Path,
    expected_source_sha: str | None = None,
    *,
    source_root: Path | None = None,
) -> dict[str, object]:
    """Verify a bundle without extracting or executing any member.

    When ``source_root`` is supplied, independently bind every executable
    member to the exact checked-out source bytes. Production consumers use
    this after validating the source checkout's pin and GitHub artifact
    metadata; the bundle's own manifest is never the source of trust.
    """

    try:
        metadata = bundle.lstat()
    except OSError as exc:
        raise HostToolsBundleError("host-tools bundle is unavailable") from exc
    if (
        not stat.S_ISREG(metadata.st_mode)
        or stat.S_ISLNK(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_size > MAX_BUNDLE_BYTES
    ):
        raise HostToolsBundleError("host-tools bundle metadata is unsafe")

    try:
        with zipfile.ZipFile(bundle, mode="r", allowZip64=False) as archive:
            infos = archive.infolist()
            if len(infos) > max(len(layout["files"]) for layout in SUPPORTED_LAYOUTS) + 2 or len(infos) > MAX_FILE_COUNT + 2:
                raise HostToolsBundleError("host-tools archive member count is invalid")
            members: dict[str, bytes] = {}
            modes: dict[str, int] = {}
            total_uncompressed = 0
            for info in infos:
                name = _safe_member(info)
                if name in members:
                    raise HostToolsBundleError("host-tools archive contains duplicate members")
                if info.file_size < 0 or info.file_size > MAX_FILE_BYTES:
                    raise HostToolsBundleError("host-tools archive member exceeds its bound")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_FILE_BYTES * MAX_FILE_COUNT:
                    raise HostToolsBundleError("host-tools archive exceeds its bound")
                data = archive.read(info)
                if len(data) > MAX_FILE_BYTES:
                    raise HostToolsBundleError("host-tools archive member exceeds its bound")
                members[name] = data
                modes[name] = (info.external_attr >> 16) & 0o7777
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        if isinstance(exc, HostToolsBundleError):
            raise
        raise HostToolsBundleError("host-tools archive is invalid") from exc

    if modes.get("manifest.json") != DATA_MODE or modes.get("capabilities.txt") != DATA_MODE:
        raise HostToolsBundleError("host-tools data mode is invalid")

    try:
        manifest = json.loads(
            members["manifest.json"].decode("ascii"),
            object_pairs_hook=_strict_object,
        )
    except (UnicodeError, json.JSONDecodeError, HostToolsBundleError) as exc:
        raise HostToolsBundleError("host-tools manifest encoding is invalid") from exc
    layout = _layout_from_manifest(manifest)
    expected_members = set(layout["files"]) | {"capabilities.txt", "manifest.json"}
    if set(members) != expected_members:
        raise HostToolsBundleError("host-tools archive member allowlist is invalid")
    if any(modes[name] != EXECUTABLE_MODE for name in layout["files"]):
        raise HostToolsBundleError("host-tools executable mode is invalid")
    _validate_manifest(manifest, expected_source_sha, layout)
    records = {str(record["path"]): record for record in manifest["files"]}
    if members["capabilities.txt"] != _capabilities_text(str(manifest["source_sha"]), layout):
        raise HostToolsBundleError("host-tools capabilities payload is invalid")
    for name, record in records.items():
        if _sha256_bytes(members[name]) != record["sha256"]:
            raise HostToolsBundleError("host-tools member digest is invalid")
    if source_root is not None:
        _regular_directory(source_root)
        _regular_directory(source_root / "platform")
        _regular_directory(source_root / "platform" / "tools")
        for name in layout["files"]:
            source_bytes = _read_source(_source_path(source_root, name))
            if members[name] != source_bytes:
                raise HostToolsBundleError(
                    "host-tools member differs from exact source"
                )

    return {
        "manifest": manifest,
        "manifest_sha256": _sha256_bytes(members["manifest.json"]),
        "capabilities_sha256": _sha256_bytes(members["capabilities.txt"]),
        "bundle_sha256": _sha256_bytes(bundle.read_bytes()),
        "members": members,
    }


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise HostToolsBundleError("host-tools manifest has duplicate keys")
        result[key] = value
    return result


def _read_bounded_json(path: Path, *, description: str) -> object:
    """Read one untrusted JSON response through a bounded, no-follow fd."""

    if not isinstance(path, Path):
        raise HostToolsBundleError(f"{description} path is invalid")
    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise HostToolsBundleError(f"{description} is unsafe")
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = None
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise HostToolsBundleError(f"{description} is oversized")
    except HostToolsBundleError:
        raise
    except (OSError, ValueError) as exc:
        raise HostToolsBundleError(f"{description} is unavailable") from exc
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_strict_object,
        )
    except HostToolsBundleError:
        raise
    except (UnicodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise HostToolsBundleError(f"{description} is invalid") from exc


def _read_installed_member(
    path: Path,
    *,
    expected_mode: int,
    expected_uid: int,
    expected_gid: int,
) -> bytes:
    """Read one installed member while enforcing the bundle's normalized metadata."""

    try:
        before = path.lstat()
    except OSError as exc:
        raise HostToolsBundleError("installed host-tools member is unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or before.st_nlink != 1
        or before.st_uid != expected_uid
        or before.st_gid != expected_gid
        or stat.S_IMODE(before.st_mode) != expected_mode
        or before.st_size > MAX_FILE_BYTES
    ):
        raise HostToolsBundleError("installed host-tools member metadata is invalid")

    descriptor = -1
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (
            (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
            or not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_uid != expected_uid
            or opened.st_gid != expected_gid
            or stat.S_IMODE(opened.st_mode) != expected_mode
            or opened.st_size != before.st_size
            or opened.st_mtime_ns != before.st_mtime_ns
            or opened.st_ctime_ns != before.st_ctime_ns
        ):
            raise HostToolsBundleError("installed host-tools member changed")
        chunks = bytearray()
        while len(chunks) <= MAX_FILE_BYTES:
            chunk = os.read(descriptor, MAX_FILE_BYTES + 1 - len(chunks))
            if not chunk:
                break
            chunks.extend(chunk)
        after = os.fstat(descriptor)
        if (
            (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
            or after.st_size != opened.st_size
            or after.st_mtime_ns != opened.st_mtime_ns
            or after.st_ctime_ns != opened.st_ctime_ns
            or after.st_nlink != 1
            or stat.S_IMODE(after.st_mode) != expected_mode
            or len(chunks) != after.st_size
            or len(chunks) > MAX_FILE_BYTES
        ):
            raise HostToolsBundleError("installed host-tools member changed")
        return bytes(chunks)
    except HostToolsBundleError:
        raise
    except OSError as exc:
        raise HostToolsBundleError("installed host-tools member cannot be read") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def verify_installed_generation(
    generation: Path,
    *,
    expected_source_sha: str,
    expected_toolset_version: str,
    expected_uid: int = 0,
    expected_gid: int = 0,
) -> dict[str, object]:
    """Verify an installed generation against its own closed bundle manifest.

    Installed POSIX modes are compared with the bundle's normalized manifest
    modes, not with repository checkout modes. No member is executed.
    """

    if SOURCE_SHA_RE.fullmatch(expected_source_sha) is None:
        raise HostToolsBundleError("expected host-tools source SHA is invalid")
    if expected_toolset_version not in {layout["toolset_version"] for layout in SUPPORTED_LAYOUTS}:
        raise HostToolsBundleError("expected host-tools toolset version is unsupported")
    if type(expected_uid) is not int or expected_uid < 0 or type(expected_gid) is not int or expected_gid < 0:
        raise HostToolsBundleError("expected host-tools owner is invalid")
    try:
        directory = generation.lstat()
    except OSError as exc:
        raise HostToolsBundleError("installed host-tools generation is unavailable") from exc
    if (
        not stat.S_ISDIR(directory.st_mode)
        or stat.S_ISLNK(directory.st_mode)
        or directory.st_uid != expected_uid
        or directory.st_gid != expected_gid
        or directory.st_nlink != 2
        or stat.S_IMODE(directory.st_mode) != 0o555
    ):
        raise HostToolsBundleError("installed host-tools generation metadata is invalid")

    manifest_path = generation / "manifest.json"
    raw_manifest = _read_installed_member(
        manifest_path,
        expected_mode=DATA_MODE,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    try:
        manifest = json.loads(raw_manifest.decode("ascii"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, HostToolsBundleError, RecursionError) as exc:
        raise HostToolsBundleError("installed host-tools manifest is invalid") from exc
    layout = _layout_from_manifest(manifest)
    checked_manifest = _validate_manifest(manifest, expected_source_sha, layout)
    if checked_manifest["toolset_version"] != expected_toolset_version:
        raise HostToolsBundleError("installed host-tools toolset version differs")

    records = {str(record["path"]): record for record in checked_manifest["files"]}
    expected_names = set(layout["files"]) | {"capabilities.txt", "manifest.json"}
    try:
        actual_names = {entry.name for entry in generation.iterdir()}
    except OSError as exc:
        raise HostToolsBundleError("installed host-tools inventory is unavailable") from exc
    if actual_names != expected_names or set(records) != set(layout["files"]) | {"capabilities.txt"}:
        raise HostToolsBundleError("installed host-tools inventory is not closed")

    capabilities = _read_installed_member(
        generation / "capabilities.txt",
        expected_mode=DATA_MODE,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    if capabilities != _capabilities_text(expected_source_sha, layout):
        raise HostToolsBundleError("installed host-tools capabilities differ")

    for name, record in records.items():
        expected_mode = int(record["mode"])
        data = _read_installed_member(
            generation / name,
            expected_mode=expected_mode,
            expected_uid=expected_uid,
            expected_gid=expected_gid,
        )
        if _sha256_bytes(data) != record["sha256"]:
            raise HostToolsBundleError("installed host-tools member digest differs")

    try:
        final_directory = generation.lstat()
        final_names = {entry.name for entry in generation.iterdir()}
    except OSError as exc:
        raise HostToolsBundleError("installed host-tools generation changed") from exc
    if (
        (final_directory.st_dev, final_directory.st_ino) != (directory.st_dev, directory.st_ino)
        or final_directory.st_uid != expected_uid
        or final_directory.st_gid != expected_gid
        or final_directory.st_nlink != 2
        or stat.S_IMODE(final_directory.st_mode) != 0o555
        or final_directory.st_mtime_ns != directory.st_mtime_ns
        or final_directory.st_ctime_ns != directory.st_ctime_ns
        or final_names != expected_names
    ):
        raise HostToolsBundleError("installed host-tools generation changed")

    return {
        "source_sha": checked_manifest["source_sha"],
        "generation": checked_manifest["generation"],
        "toolset_version": checked_manifest["toolset_version"],
        "manifest_sha256": _sha256_bytes(raw_manifest),
        "capabilities_sha256": _sha256_bytes(capabilities),
        "files_verified": len(records) - 1,
        "normalized_modes_verified": True,
    }


def write_contract_files(summary: dict[str, object], output_dir: Path) -> None:
    """Write bounded scalar/checksum files for shell-only remote preflight."""

    manifest = summary["manifest"]
    if not isinstance(manifest, dict):
        raise HostToolsBundleError("host-tools manifest summary is invalid")
    output_dir.mkdir(parents=True, exist_ok=True)
    records = manifest["files"]
    if not isinstance(records, list):
        raise HostToolsBundleError("host-tools file summary is invalid")
    output_dir_metadata = _regular_directory(output_dir)
    if output_dir_metadata.st_mode & 0o077:
        os.chmod(output_dir, 0o700)
    values = {
        "manifest.sha256": f"{summary['manifest_sha256']}\n",
        "capabilities.sha256": f"{summary['capabilities_sha256']}\n",
        "files.sha256": "".join(
            f"{record['sha256']}  {record['path']}\n" for record in records
        ),
        "files.modes": "".join(
            # This sidecar is consumed by the shell preflight together with
            # `stat -c %a`, whose output is the conventional octal text form
            # (444/555).  Keep the JSON manifest's numeric Unix-mode values
            # unchanged; only this line-oriented text contract is formatted
            # for its shell consumer.
            f"{record['mode']:o}  {record['path']}\n" for record in records
        ),
        "source_sha": f"{manifest['source_sha']}\n",
        "toolset_version": f"{manifest['toolset_version']}\n",
    }
    for name, value in values.items():
        destination = output_dir / name
        temporary = output_dir / f".{name}.tmp"
        temporary_created = False
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            temporary_created = True
            with os.fdopen(descriptor, "w", encoding="ascii") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
        except (OSError, ValueError) as exc:
            if temporary_created:
                try:
                    temporary.unlink()
                except OSError:
                    pass
            raise HostToolsBundleError("host-tools contract could not be written") from exc
    directory_fd = os.open(
        output_dir,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def verify_artifact_metadata(
    metadata_path: Path,
    *,
    artifact_id: str,
    artifact_name: str,
    run_id: str,
    run_attempt: str,
    source_sha: str,
    expected_branch: str,
    artifact_digest: str,
    archive_path: Path,
) -> None:
    """Validate the exact GitHub artifact envelope without executing data."""

    if not all(
        isinstance(value, str) and value
        for value in (
            artifact_id,
            artifact_name,
            run_id,
            run_attempt,
            source_sha,
            expected_branch,
            artifact_digest,
        )
    ):
        raise HostToolsBundleError("host-tools artifact metadata arguments are invalid")
    if not isinstance(archive_path, Path):
        raise HostToolsBundleError("host-tools artifact archive argument is invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,31}", artifact_id):
        raise HostToolsBundleError("host-tools artifact id is invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,31}", run_id) or not re.fullmatch(
        r"[1-9][0-9]{0,31}", run_attempt
    ):
        raise HostToolsBundleError("host-tools workflow identity is invalid")
    if SOURCE_SHA_RE.fullmatch(source_sha) is None:
        raise HostToolsBundleError("host-tools source SHA is invalid")
    if expected_branch != "dev" or re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest) is None:
        raise HostToolsBundleError("host-tools artifact binding arguments are invalid")
    payload = _read_bounded_json(metadata_path, description="host-tools artifact metadata")
    if not isinstance(payload, dict):
        raise HostToolsBundleError("host-tools artifact metadata is invalid")
    if (
        type(payload.get("id")) is not int
        or payload.get("id") != int(artifact_id)
        or type(payload.get("name")) is not str
        or payload.get("name") != artifact_name
        or type(payload.get("expired")) is not bool
        or payload.get("expired") is not False
        or type(payload.get("digest")) is not str
        or payload.get("digest") != artifact_digest
        or type(payload.get("size_in_bytes")) is not int
        or payload.get("size_in_bytes") <= 0
        or payload.get("size_in_bytes") > MAX_ARTIFACT_ARCHIVE_BYTES
    ):
        raise HostToolsBundleError("host-tools artifact identity is invalid")
    try:
        archive_stat = archive_path.lstat()
    except OSError as exc:
        raise HostToolsBundleError("host-tools artifact archive is unavailable") from exc
    if (
        not stat.S_ISREG(archive_stat.st_mode)
        or stat.S_ISLNK(archive_stat.st_mode)
        or archive_stat.st_nlink != 1
        or archive_stat.st_size != payload["size_in_bytes"]
    ):
        raise HostToolsBundleError("host-tools artifact archive size is invalid")
    descriptor = -1
    try:
        descriptor = os.open(
            archive_path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or (opened.st_dev, opened.st_ino, opened.st_size)
            != (archive_stat.st_dev, archive_stat.st_ino, archive_stat.st_size)
        ):
            raise HostToolsBundleError("host-tools artifact archive changed before read")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(descriptor, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_ARTIFACT_ARCHIVE_BYTES:
                raise HostToolsBundleError("host-tools artifact archive exceeds its bound")
            digest.update(chunk)
        after = os.fstat(descriptor)
        if (
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            or total != payload["size_in_bytes"]
        ):
            raise HostToolsBundleError("host-tools artifact archive changed during read")
    except HostToolsBundleError:
        raise
    except OSError as exc:
        raise HostToolsBundleError("host-tools artifact archive cannot be read") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if f"sha256:{digest.hexdigest()}" != artifact_digest:
        raise HostToolsBundleError("host-tools artifact archive digest is invalid")
    workflow_run = payload.get("workflow_run")
    if not isinstance(workflow_run, dict):
        raise HostToolsBundleError("host-tools artifact workflow binding is invalid")
    if (
        type(workflow_run.get("id")) is not int
        or workflow_run.get("id") != int(run_id)
        or type(workflow_run.get("head_sha")) is not str
        or workflow_run.get("head_sha") != source_sha
        or type(workflow_run.get("head_branch")) is not str
        or workflow_run.get("head_branch") != expected_branch
    ):
        raise HostToolsBundleError("host-tools artifact workflow binding is invalid")
    # The artifact API's nested workflow_run object omits run_attempt.  When
    # GitHub supplies it, keep the field fail-closed rather than trusting a
    # coerced bool/string value; the authoritative attempt is validated from
    # the dedicated workflow-run-attempt endpoint below.
    artifact_attempt = workflow_run.get("run_attempt")
    if artifact_attempt is not None and (
        type(artifact_attempt) is not int
        or artifact_attempt != int(run_attempt)
    ):
        raise HostToolsBundleError("host-tools artifact workflow binding is invalid")


def extract_artifact_archive(
    archive_path: Path, destination: Path, *, expected_digest: str
) -> None:
    """Safely extract the fixed host-tools upload-artifact envelope."""

    allowed_files = {
        "platform-host-tools-bundle.zip",
        "contract/source_sha",
        "contract/toolset_version",
        "contract/manifest.sha256",
        "contract/capabilities.sha256",
        "contract/files.sha256",
        "contract/files.modes",
    }
    if re.fullmatch(r"sha256:[0-9a-f]{64}", expected_digest) is None:
        raise HostToolsBundleError("host-tools artifact digest argument is invalid")
    try:
        before = archive_path.lstat()
    except OSError as exc:
        raise HostToolsBundleError("host-tools artifact archive is unavailable") from exc
    if (
        not stat.S_ISREG(before.st_mode)
        or stat.S_ISLNK(before.st_mode)
        or before.st_nlink != 1
        or before.st_size > MAX_ARTIFACT_ARCHIVE_BYTES
    ):
        raise HostToolsBundleError("host-tools artifact archive metadata is unsafe")
    descriptor = -1
    try:
        descriptor = os.open(
            archive_path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        if (opened.st_dev, opened.st_ino, opened.st_size) != (
            before.st_dev, before.st_ino, before.st_size,
        ):
            raise HostToolsBundleError("host-tools artifact archive changed before read")
        data = bytearray()
        while len(data) <= MAX_ARTIFACT_ARCHIVE_BYTES:
            chunk = os.read(descriptor, MAX_ARTIFACT_ARCHIVE_BYTES + 1 - len(data))
            if not chunk:
                break
            data.extend(chunk)
        if (
            len(data) != opened.st_size
            or len(data) > MAX_ARTIFACT_ARCHIVE_BYTES
            or f"sha256:{hashlib.sha256(data).hexdigest()}" != expected_digest
        ):
            raise HostToolsBundleError("host-tools artifact archive digest is invalid")
        with zipfile.ZipFile(io.BytesIO(data), "r", allowZip64=False) as archive:
            infos = archive.infolist()
            if len(infos) > 8:
                raise HostToolsBundleError("host-tools artifact archive inventory is too large")
            contents: dict[str, bytes] = {}
            directory_entries = []
            for info in infos:
                kind = stat.S_IFMT(info.external_attr >> 16)
                mode = (info.external_attr >> 16) & 0o777
                if info.is_dir():
                    if (
                        info.filename != "contract/"
                        or kind not in {0, stat.S_IFDIR}
                        or mode not in {0, 0o755}
                    ):
                        raise HostToolsBundleError("host-tools artifact archive directory is unsafe")
                    directory_entries.append(info)
                    continue
                name = info.filename
                if (
                    name not in allowed_files
                    or name in contents
                    or kind not in {0, stat.S_IFREG}
                    or mode not in {0, 0o600, 0o644}
                    or info.file_size < 0
                    or info.file_size > MAX_BUNDLE_BYTES
                    or info.compress_size > MAX_ARTIFACT_ARCHIVE_BYTES
                    or info.flag_bits & 0x1
                ):
                    raise HostToolsBundleError("host-tools artifact archive member is unsafe")
                member_data = archive.read(info)
                if len(member_data) != info.file_size:
                    raise HostToolsBundleError("host-tools artifact archive member changed")
                contents[name] = member_data
        after = os.fstat(descriptor)
        if (
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            != (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
            or set(contents) != allowed_files
            or len(directory_entries) > 1
            or any(item.filename != "contract/" for item in directory_entries)
        ):
            raise HostToolsBundleError("host-tools artifact archive inventory is invalid")
    except HostToolsBundleError:
        raise
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile) as exc:
        raise HostToolsBundleError("host-tools artifact archive is invalid") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    if destination.exists() or destination.is_symlink():
        raise HostToolsBundleError("host-tools artifact destination already exists")
    try:
        destination.mkdir(mode=0o700)
        (destination / "contract").mkdir(mode=0o700)
        for name, data in contents.items():
            output = destination / name
            fd = os.open(
                output,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
    except OSError as exc:
        raise HostToolsBundleError("host-tools artifact extraction failed") from exc


def verify_workflow_attempt(
    metadata_path: Path,
    *,
    run_id: str,
    run_attempt: str,
    source_sha: str,
    repository: str,
    expected_branch: str,
    expected_event: str,
    expected_workflow_path: str | None = None,
) -> None:
    """Validate the authoritative GitHub workflow-run-attempt response."""

    values = (run_id, run_attempt, source_sha, repository, expected_branch, expected_event)
    if not all(isinstance(value, str) and value for value in values):
        raise HostToolsBundleError("host-tools workflow attempt arguments are invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,31}", run_id) or not re.fullmatch(
        r"[1-9][0-9]{0,31}", run_attempt
    ):
        raise HostToolsBundleError("host-tools workflow identity is invalid")
    if SOURCE_SHA_RE.fullmatch(source_sha) is None:
        raise HostToolsBundleError("host-tools source SHA is invalid")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repository):
        raise HostToolsBundleError("host-tools repository identity is invalid")
    if expected_branch != "dev" or expected_event not in {
        "push",
        "workflow_dispatch",
        "workflow_run",
    }:
        raise HostToolsBundleError("host-tools workflow route is invalid")
    if expected_workflow_path is not None and (
        not isinstance(expected_workflow_path, str)
        or not expected_workflow_path.startswith(".github/workflows/")
        or "/../" in expected_workflow_path
    ):
        raise HostToolsBundleError("host-tools workflow path is invalid")
    payload = _read_bounded_json(
        metadata_path,
        description="host-tools workflow attempt metadata",
    )
    if not isinstance(payload, dict):
        raise HostToolsBundleError("host-tools workflow attempt metadata is invalid")
    repository_payload = payload.get("repository")
    if not isinstance(repository_payload, dict):
        raise HostToolsBundleError("host-tools workflow attempt provenance is invalid")
    owner = repository.split("/", 1)[0]
    name = repository.split("/", 1)[1]
    owner_payload = repository_payload.get("owner")
    if (
        type(payload.get("id")) is not int
        or payload.get("id") != int(run_id)
        or type(payload.get("run_attempt")) is not int
        or payload.get("run_attempt") != int(run_attempt)
        or payload.get("head_sha") != source_sha
        or type(payload.get("head_sha")) is not str
        or payload.get("head_branch") != expected_branch
        or type(payload.get("head_branch")) is not str
        or payload.get("event") != expected_event
        or type(payload.get("event")) is not str
        or (
            expected_workflow_path is not None
            and payload.get("path") != expected_workflow_path
        )
        or repository_payload.get("full_name") != repository
        or repository_payload.get("name") != name
        or not isinstance(owner_payload, dict)
        or owner_payload.get("login") != owner
    ):
        raise HostToolsBundleError("host-tools workflow attempt provenance is invalid")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    build = subparsers.add_parser("build")
    build.add_argument("--source-root", required=True)
    build.add_argument("--source-sha", required=True)
    build.add_argument("--output", required=True)
    verify = subparsers.add_parser("verify")
    verify.add_argument("--bundle", required=True)
    verify.add_argument("--expected-source-sha", required=True)
    verify.add_argument("--source-root")
    verify.add_argument("--contract-dir")
    metadata = subparsers.add_parser("verify-artifact-metadata")
    metadata.add_argument("--metadata", required=True)
    metadata.add_argument("--artifact-id", required=True)
    metadata.add_argument("--artifact-name", required=True)
    metadata.add_argument("--run-id", required=True)
    metadata.add_argument("--run-attempt", required=True)
    metadata.add_argument("--source-sha", required=True)
    metadata.add_argument("--expected-branch", required=True)
    metadata.add_argument("--artifact-digest", required=True)
    metadata.add_argument("--archive", required=True)
    extract = subparsers.add_parser("extract-artifact-archive")
    extract.add_argument("--archive", required=True)
    extract.add_argument("--expected-digest", required=True)
    extract.add_argument("--destination", required=True)
    attempt = subparsers.add_parser("verify-workflow-attempt")
    attempt.add_argument("--metadata", required=True)
    attempt.add_argument("--run-id", required=True)
    attempt.add_argument("--run-attempt", required=True)
    attempt.add_argument("--source-sha", required=True)
    attempt.add_argument("--repository", required=True)
    attempt.add_argument("--expected-branch", required=True)
    attempt.add_argument("--expected-event", required=True)
    attempt.add_argument("--expected-workflow-path")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "build":
            summary = build_bundle(
                Path(arguments.source_root), arguments.source_sha, Path(arguments.output)
            )
            print(
                "HOST_TOOLS_BUNDLE schema=1 "
                f"source_sha={summary['manifest']['source_sha']} "
                f"bundle_sha256={summary['bundle_sha256']}"
            )
            return 0
        if arguments.command == "verify":
            summary = verify_bundle(
                Path(arguments.bundle),
                expected_source_sha=arguments.expected_source_sha,
                source_root=(Path(arguments.source_root) if arguments.source_root else None),
            )
            if arguments.contract_dir:
                write_contract_files(summary, Path(arguments.contract_dir))
            print(
                "HOST_TOOLS_BUNDLE schema=1 status=verified "
                f"source_sha={summary['manifest']['source_sha']} "
                f"manifest_sha256={summary['manifest_sha256']}"
            )
            return 0
        if arguments.command == "verify-artifact-metadata":
            verify_artifact_metadata(
                Path(arguments.metadata),
                artifact_id=arguments.artifact_id,
                artifact_name=arguments.artifact_name,
                run_id=arguments.run_id,
                run_attempt=arguments.run_attempt,
                source_sha=arguments.source_sha,
                expected_branch=arguments.expected_branch,
                artifact_digest=arguments.artifact_digest,
                archive_path=Path(arguments.archive),
            )
            print("HOST_TOOLS_BUNDLE schema=1 artifact_metadata=verified")
        elif arguments.command == "extract-artifact-archive":
            extract_artifact_archive(
                Path(arguments.archive),
                Path(arguments.destination),
                expected_digest=arguments.expected_digest,
            )
            print("HOST_TOOLS_BUNDLE schema=1 artifact_archive=extracted")
        else:
            verify_workflow_attempt(
                Path(arguments.metadata),
                run_id=arguments.run_id,
                run_attempt=arguments.run_attempt,
                source_sha=arguments.source_sha,
                repository=arguments.repository,
                expected_branch=arguments.expected_branch,
                expected_event=arguments.expected_event,
                expected_workflow_path=arguments.expected_workflow_path,
            )
            print("HOST_TOOLS_BUNDLE schema=1 workflow_attempt=verified")
        return 0
    except (HostToolsBundleError, OSError, ValueError):
        print("host-tools bundle is invalid", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
