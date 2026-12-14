#!/usr/bin/env python3
"""Install and verify the immutable secret-bearing live-QA runtime.

This tool is the only release-side writer for ``/root/.oldsparky/liveqa``.
The release tree is an input only: no helper from the candidate checkout is
executed while credentials are present.  A release first publishes an
immutable, digest-manifested payload and then atomically replaces the fixed
root dispatcher/helper.  The dispatcher verifies this manifest against the
active release before it starts the browser contour.

The runtime is intentionally an artifact member (``liveqa-runtime``).  The
production host never runs npm, downloads browsers, or resolves dependencies.
An artifact without that member is a bootstrap failure, including the first
deployment; there is no host-image or source-checkout fallback.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextvars import ContextVar
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from uuid import uuid4


APP_DIR = Path("/opt/oldsparky/platform")
RELEASE_LOCK_PATH = Path("/run/lock/oldsparky-platform-release.lock")
TRUSTED_ROOT = Path("/root/.oldsparky/liveqa")
PAYLOAD_ROOT = TRUSTED_ROOT / "releases"
ACTIVE_MANIFEST = TRUSTED_ROOT / "active-manifest.json"
ACTIVE_POINTER = TRUSTED_ROOT / "active"
CSP_LIVE_QA_BUNDLE_PATH = TRUSTED_ROOT / "csp-live-qa.json"
HELPER_PATH = TRUSTED_ROOT / "platform_live_user_qa_trusted.sh"
LAUNCH_HELPER_PATH = TRUSTED_ROOT / "platform_live_launch_trusted.sh"
DISPATCHER_PATH = TRUSTED_ROOT / "platform_live_user_qa_dispatch.py"
REMOTE_DISPATCHER_PATH = TRUSTED_ROOT / "platform_workflow_remote_dispatch.py"
RELEASE_VALIDATOR_PATH = TRUSTED_ROOT / "platform_validate_release_artifact.py"
REMOTE_INPUT_GUARD_PATH = TRUSTED_ROOT / "platform_workflow_input_guard.py"
RELEASE_LOCK_EXEC_PATH = TRUSTED_ROOT / "platform_release_lock_exec.sh"
RELEASE_LOCK_HELPER_PATH = TRUSTED_ROOT / "platform_release_lock.sh"
MAILBOX_HELPER_PATH = TRUSTED_ROOT / "platform_live_qa_mailbox_helper.py"
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SLUG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,179}$")
PAYLOAD_PATTERN = re.compile(r"^[0-9a-f]{40}$")
STAGE_PATTERN = re.compile(r"^\.[0-9a-f]{40}\.install-[0-9a-f]{32}$")
ENTRYPOINT_TEMP_PATTERN = re.compile(
    r"^\.(?:platform_live_(?:user_qa_trusted\.sh|user_qa_dispatch\.py|qa_mailbox_helper\.py)|platform_validate_release_artifact\.py)\.[0-9a-f]{32}\.tmp$"
)
MANIFEST_TEMP_PATTERN = re.compile(r"^\.active-manifest\.json\.[0-9a-f]{32}\.tmp$")
POINTER_TEMP_PATTERN = re.compile(r"^\.active\.[0-9a-f]{32}\.tmp$")
MAX_RELEASE_JSON_BYTES = 64 * 1024
MAX_RUNTIME_MANIFEST_BYTES = 256 * 1024
MAX_ACTIVE_MANIFEST_BYTES = 256 * 1024
MAX_ARCHIVE_PATH_BYTES = 4096
MAX_ARCHIVE_COMPONENT_BYTES = 255
MAX_FILE_BYTES = 768 * 1024 * 1024
MAX_RUNTIME_BYTES = 2 * 1024 * 1024 * 1024
MAX_FILES = 200_000
MAX_ADDITIONAL_PAYLOADS = 0
HOST_MINIMUM_FREE_BYTES = 5 * 1024**3
HOST_MINIMUM_FREE_PERCENT = 10
HOST_FREE_SPACE_LEAD_BYTES = 128 * 1024**2
INSTALL_DIAGNOSTIC_STAGES = frozenset(
    {
        "trusted_layout",
        "prewrite_cleanup",
        "source_validation",
        "payload_stage_build",
        "payload_publish",
        "retention",
        "staging_cleanup",
        "final_payload_validation",
    }
)
PREFLIGHT_DIAGNOSTIC_STAGES = frozenset(
    {
        "runtime_preflight_lock",
        "runtime_preflight_bootstrap_identity",
        "runtime_preflight_candidate_metadata",
        "runtime_preflight_artifact",
        "runtime_preflight_runtime_inventory",
        "runtime_preflight_runtime_manifest",
        "runtime_preflight_runtime_filemap",
        "runtime_preflight_runtime_members",
        "runtime_preflight_active_runtime_inventory",
        "runtime_preflight_active_runtime_manifest",
        "runtime_preflight_active_runtime_filemap",
        "runtime_preflight_active_runtime_members",
        "runtime_preflight_active_manifest",
        "runtime_preflight_active_payload",
        "runtime_preflight_provider_binding",
        "runtime_preflight_provider_protection",
        "runtime_preflight_provider_tree",
        "runtime_preflight_tool_inventory",
        "runtime_preflight_source_trees",
        "runtime_preflight_source_apparmor",
        "runtime_preflight_capacity",
        "runtime_preflight_artifact_reserve",
    }
)
_PREFLIGHT_DIAGNOSTIC_STAGE: ContextVar[str | None] = ContextVar(
    "liveqa_preflight_diagnostic_stage", default=None,
)
_PREFLIGHT_RELEASE_IDENTITY: ContextVar[tuple[str, str] | None] = ContextVar(
    "liveqa_preflight_release_identity", default=None,
)
_PREFLIGHT_EXPECTED_SOURCE_SHA: ContextVar[str | None] = ContextVar(
    "liveqa_preflight_expected_source_sha", default=None,
)
_PREFLIGHT_DIAGNOSTIC_ACTIVE: ContextVar[bool] = ContextVar(
    "liveqa_preflight_diagnostic_active", default=False,
)
_PREFLIGHT_METADATA_MISMATCH: ContextVar[bool] = ContextVar(
    "liveqa_preflight_metadata_mismatch", default=False,
)
CHROMIUM_SANDBOX_RELATIVE = PurePosixPath(
    "runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox"
)
# The immutable release member is rooted at ``liveqa-runtime``.  Once copied
# into the active payload it is rooted at ``runtime`` instead.  Keep these
# coordinates distinct: using the payload path while validating the artifact
# source makes the legitimate 04755 sandbox look like an unexpected set-id
# file and causes its tree digest to drift.
RUNTIME_SANDBOX_RELATIVE = PurePosixPath(
    "browsers/chromium-1228/chrome-linux64/chrome_sandbox"
)
CHROMIUM_SANDBOX_SIZE = 15232
CHROMIUM_SANDBOX_SHA256 = (
    "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
)
RUNTIME_MANIFEST_RELATIVE = PurePosixPath("runtime-manifest.json")
LEGACY_RUNTIME_REPORTER_SOURCE_SHA = "6343099bb7686671bdef49d0c4ecd10f21ef19d2"
LEGACY_MACHINE_LOCK_SOURCE_SHA = "9ceaf09ab7ba4bf5c5e636865106910eaa034c8d"
# One-time repair target for the attested 19603 live-QA engine artifact.  This
# command intentionally cannot be used to publish an arbitrary provider SHA.
PROVIDER_RECOVERY_SOURCE_SHA = "19603dfff122386726313c86b0350812ebbe8cca"
# This is the SHA-256 of the v1 runtime manifest inside the independently
# attested artifact run 37614074702/attempt 1.  Its file map and tree digest
# bind every runtime byte accepted by the recovery command to that artifact.
PROVIDER_RECOVERY_RUNTIME_MANIFEST_SHA256 = (
    "a545fcaf4855b0d3199c21c367aa38fdb8b6d4284a640ecce95bf7b8df6efdc8"
)
RUNTIME_BROWSER_ROOTS = frozenset(
    {
        "chromium-1228",
        "chromium_headless_shell-1228",
        "webkit-2311",
        "ffmpeg-1011",
    }
)
RUNTIME_REQUIRED_FILES = (
    "node/bin/node",
    "web/package-lock.json",
    "web/playwright.live.config.ts",
    "web/tests/smoke/live-user-journey.spec.ts",
    "web/tests/support/live-qa-origin.ts",
    "web/tests/support/live-qa-sandbox.ts",
    "web/tests/support/live-count-reporter.cjs",
    "web/node_modules/@playwright/test/package.json",
    "web/node_modules/playwright/package.json",
    "web/node_modules/playwright-core/package.json",
    "browsers/chromium-1228/chrome-linux64/chrome_sandbox",
)
LIVE_IMAGE_INVENTORY_IMPORT = b"../support/live-image-inventory"
LIVE_USER_BROWSER_GATE_IMPORT = b"../support/live-user-browser-gate"
OBJECTIVE_SCREENSHOT_DIAGNOSTIC_IMPORT = b"../support/objective-screenshot-diagnostic"

# All executable/source files used by the trusted wrapper.  The API source
# and platform package trees are copied into the payload so DB fixture tools
# do not import a candidate release through current/tools or a checkout.
TOOL_FILES = (
    "platform_live_user_qa_trusted.sh",
    "platform_live_launch_trusted.sh",
    "platform_live_launch_supervisor.sh",
    "platform_live_user_qa.sh",
    "platform_live_browser_qa.sh",
    # Executed directly by the immutable live-launch supervisor.
    "platform_provision_live_csp_qa.sh",
    "platform_install_live_qa_user.sh",
    "platform_live_qa_guard.py",
    "platform_live_qa_machine_lock.py",
    "platform_live_user_qa_dispatch.py",
    "platform_workflow_remote_dispatch.py",
    "platform_workflow_input_guard.py",
    # The remote dispatcher loads this exact pinned parser from its trusted
    # live-QA directory to validate the active RELEASE.json receipt.
    "platform_validate_release_artifact.py",
    "platform_release_lock_exec.sh",
    "platform_release_lock.sh",
    "platform_live_qa_runtime_install.py",
    "platform_safe_env_exec.py",
    "platform_live_qa_mailbox_helper.py",
    "platform_provision_live_csp_qa.py",
    "platform_recover_live_user_qa.py",
    "platform_cleanup_live_user_qa.py",
    # Retained-load cleanup runs only through the active, digest-bound live-QA
    # payload.  safe_env_exec independently allowlists these fixed entrypoints
    # and rejects current-release or checkout paths.
    "platform_cleanup_retained_orphan.py",
    "platform_recover_retained_report.py",
    "platform_cleanup_retained_matrix.py",
)
SOURCE_TREES = (
    "apps/platform_api",
    "python_packages",
)
# Source trees are projected without interpreter-generated bytecode caches.
# Runtime artifact trees remain exact inputs and never use this policy.
SOURCE_TREE_CACHE_POLICY = "paired-python-bytecode-v1"
SOURCE_TREE_PYC_PATTERN = re.compile(
    r"^(?P<source>.+)\.cpython-[0-9]{2,3}t?(?:\.opt-[12])?\.pyc$"
)
SOURCE_FILES = (
    "deploy/apparmor/oldsparky-liveqa-chromium",
)
SECRET_NAME_PATTERN = re.compile(
    r"(?:^|/)(?:\.env(?:\.|$)|.*\.(?:pem|key|p12|pfx|sqlite|db))$",
    re.IGNORECASE,
)


class InstallerError(RuntimeError):
    """A trusted live-QA install cannot be proven safe."""


def _set_preflight_diagnostic_stage(stage: str) -> None:
    if not _PREFLIGHT_DIAGNOSTIC_ACTIVE.get():
        return
    if _PREFLIGHT_METADATA_MISMATCH.get():
        return
    if stage not in PREFLIGHT_DIAGNOSTIC_STAGES:
        _PREFLIGHT_DIAGNOSTIC_STAGE.set(None)
        return
    _PREFLIGHT_DIAGNOSTIC_STAGE.set(stage)


def _source_tree_cache_relative(relative: str) -> str | None:
    """Return the paired source path for one generated CPython cache member."""
    path = PurePosixPath(relative)
    parts = path.parts
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in parts)
        or len(parts) < 2
        or parts[-2] != "__pycache__"
        or parts.count("__pycache__") != 1
    ):
        return None
    match = SOURCE_TREE_PYC_PATTERN.fullmatch(parts[-1])
    if match is None:
        return None
    module_name = match.group("source")
    source_name = "__init__.py" if module_name == "__init__" else f"{module_name}.py"
    return PurePosixPath(*parts[:-2], source_name).as_posix()


def _install_stage_start(stage: str) -> int:
    if stage not in INSTALL_DIAGNOSTIC_STAGES:
        raise InstallerError("trusted live-QA diagnostic stage is invalid")
    started_ns = time.monotonic_ns()
    print(f"LIVE_QA_INSTALL_STAGE stage={stage} status=started", file=sys.stderr, flush=True)
    return started_ns


def _install_stage_finish(stage: str, started_ns: int, status: str) -> None:
    elapsed_ms = max(0, (time.monotonic_ns() - started_ns) // 1_000_000)
    print(
        f"LIVE_QA_INSTALL_STAGE stage={stage} status={status} elapsed_ms={elapsed_ms}",
        file=sys.stderr,
        flush=True,
    )


def _run_install_stage(stage: str, operation: Callable[[], object]) -> object:
    started_ns = _install_stage_start(stage)
    try:
        result = operation()
    except BaseException:
        _install_stage_finish(stage, started_ns, "failed")
        raise
    _install_stage_finish(stage, started_ns, "passed")
    return result


def _release_lock_supervisor_pid() -> int | None:
    """Return a live pathname-form flock owner in this process' ancestry."""

    try:
        lock_root_path = RELEASE_LOCK_PATH.parent
        lock_root = RELEASE_LOCK_PATH.parent.lstat()
        lock_file = RELEASE_LOCK_PATH.lstat()
        if (
            not stat.S_ISDIR(lock_root.st_mode)
            or lock_root.st_uid != 0
            or lock_root_path.resolve(strict=True) != lock_root_path
            or (
                stat.S_IMODE(lock_root.st_mode) & 0o022
                and not stat.S_IMODE(lock_root.st_mode) & stat.S_ISVTX
            )
            or stat.S_ISLNK(lock_file.st_mode)
            or not stat.S_ISREG(lock_file.st_mode)
            or lock_file.st_uid != 0
            or lock_file.st_gid != 0
            or lock_file.st_nlink != 1
            or stat.S_IMODE(lock_file.st_mode) != 0o600
        ):
            return None
        device = f"{os.major(lock_file.st_dev):x}:{os.minor(lock_file.st_dev):x}"
        inode = str(lock_file.st_ino)
    except OSError:
        return None

    process_pid = os.getpid()
    try:
        locks = Path("/proc/locks").read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        return None
    while process_pid > 1:
        try:
            executable = Path(f"/proc/{process_pid}/exe").resolve()
            stat_text = Path(f"/proc/{process_pid}/stat").read_text(encoding="ascii")
            after_command = stat_text.rsplit(")", 1)[1].split()
            parent_pid = int(after_command[1])
        except (OSError, UnicodeError, ValueError, IndexError):
            return None
        if executable == Path("/usr/bin/flock"):
            for line in locks:
                fields = line.split()
                if len(fields) < 6 or fields[1:5] != ["FLOCK", "ADVISORY", "WRITE", str(process_pid)]:
                    continue
                lock_device = fields[5].split(":")
                if len(lock_device) != 3:
                    continue
                normalized_device = (
                    f"{int(lock_device[0], 16):x}:{int(lock_device[1], 16):x}"
                )
                if normalized_device == device and lock_device[2].lstrip("0") == inode.lstrip("0"):
                    return process_pid
        if parent_pid == process_pid:
            break
        process_pid = parent_pid
    return None


def _require_release_lock() -> None:
    if _release_lock_supervisor_pid() is None:
        raise InstallerError("canonical release lock is required")


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InstallerError("live-QA runtime manifest contains duplicate keys")
        result[key] = value
    return result


def _metadata(path: Path) -> os.stat_result:
    try:
        return path.lstat()
    except OSError as exc:
        raise InstallerError("live-QA install path is unavailable") from exc


def _regular(
    path: Path,
    *,
    mode: int | None = None,
    maximum: int = MAX_FILE_BYTES,
    allow_sandbox: bool = False,
) -> os.stat_result:
    metadata = _metadata(path)
    _validate_regular_metadata(
        path,
        metadata,
        mode=mode,
        maximum=maximum,
        allow_sandbox=allow_sandbox,
    )
    return metadata


def _validate_regular_metadata(
    path: Path,
    metadata: os.stat_result,
    *,
    mode: int | None = None,
    maximum: int = MAX_FILE_BYTES,
    allow_sandbox: bool = False,
) -> None:
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) & 0o022
        or (
            allow_sandbox
            and path.name == "chrome_sandbox"
            and stat.S_IMODE(metadata.st_mode) != 0o4755
        )
        or (
            metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            and not (
                allow_sandbox
                and path.name == "chrome_sandbox"
                and stat.S_IMODE(metadata.st_mode) == 0o4755
            )
        )
        or (mode is not None and stat.S_IMODE(metadata.st_mode) != mode)
        or metadata.st_size > maximum
    ):
        raise InstallerError("trusted live-QA file metadata is unsafe")


def _file_fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _read_bounded_regular(
    path: Path,
    *,
    metadata: os.stat_result,
    maximum: int,
    mode: int | None = None,
) -> bytes:
    """Read a root-owned regular file through an identity-bound descriptor."""

    _validate_regular_metadata(path, metadata, mode=mode, maximum=maximum)
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError as exc:
        raise InstallerError("trusted live-QA file is unavailable or unsafe") from exc
    try:
        try:
            opened = os.fstat(descriptor)
            _validate_regular_metadata(path, opened, mode=mode, maximum=maximum)
            if _file_fingerprint(opened) != _file_fingerprint(metadata):
                raise InstallerError("trusted live-QA file changed while opening")
            chunks: list[bytes] = []
            remaining = maximum + 1
            while remaining:
                chunk = os.read(descriptor, min(64 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            after = os.fstat(descriptor)
            _validate_regular_metadata(path, after, mode=mode, maximum=maximum)
        except OSError as exc:
            raise InstallerError("trusted live-QA file is unavailable or unsafe") from exc
    finally:
        os.close(descriptor)
    raw = b"".join(chunks)
    if len(raw) > maximum:
        raise InstallerError("trusted live-QA file exceeds its size bound")
    if _file_fingerprint(after) != _file_fingerprint(opened):
        raise InstallerError("trusted live-QA file changed while reading")
    return raw


def _sandbox_digest(path: Path) -> str:
    metadata = _regular(path, allow_sandbox=True, maximum=MAX_FILE_BYTES)
    if (
        stat.S_IMODE(metadata.st_mode) != 0o4755
        or metadata.st_size != CHROMIUM_SANDBOX_SIZE
    ):
        raise InstallerError("Chromium sandbox metadata is unsafe")
    descriptor, opened = _open_source(path, allow_sandbox=True)
    digest = hashlib.sha256()
    try:
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
        if os.fstat(descriptor).st_size != opened.st_size:
            raise InstallerError("Chromium sandbox changed while hashing")
    finally:
        os.close(descriptor)
    value = digest.hexdigest()
    if value != CHROMIUM_SANDBOX_SHA256:
        raise InstallerError("Chromium sandbox checksum is invalid")
    return value


def _directory(path: Path, *, mode: int | None = None) -> os.stat_result:
    metadata = _metadata(path)
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink < 2
        or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
        or stat.S_IMODE(metadata.st_mode) & 0o022
        or (mode is not None and stat.S_IMODE(metadata.st_mode) != mode)
    ):
        raise InstallerError("trusted live-QA directory metadata is unsafe")
    return metadata


def _ensure_payload_root() -> os.stat_result:
    """Create or repair only the exact private-umask payload-root mode.

    The recovery entrypoint runs with umask 077, so ``mkdir(..., 0o755)`` can
    leave a newly-created root at 0700.  Accept only that safe legacy state
    (or the intended 0755 state) and set the exact intended mode through a
    no-follow directory descriptor.  The parent remains root-private.
    """
    created = False
    try:
        try:
            os.mkdir(PAYLOAD_ROOT, 0o755)
            created = True
        except FileExistsError:
            pass

        descriptor = os.open(
            PAYLOAD_ROOT,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            named = _metadata(PAYLOAD_ROOT)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or stat.S_ISLNK(named.st_mode)
                or not stat.S_ISDIR(named.st_mode)
                or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                or opened.st_uid != 0
                or opened.st_gid != 0
                or opened.st_nlink < 2
                or opened.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            ):
                raise InstallerError("trusted live-QA payload root metadata is unsafe")
            current_mode = stat.S_IMODE(opened.st_mode)
            if created:
                if current_mode & ~0o755:
                    raise InstallerError("trusted live-QA payload root mode is unsupported")
            elif current_mode not in {0o700, 0o755}:
                raise InstallerError("trusted live-QA payload root mode is unsupported")
            changed = created or current_mode != 0o755
            if created:
                os.fchown(descriptor, 0, 0)
            if current_mode != 0o755:
                os.fchmod(descriptor, 0o755)
            if changed:
                os.fsync(descriptor)
            final = os.fstat(descriptor)
            final_name = _metadata(PAYLOAD_ROOT)
            if (
                not stat.S_ISDIR(final.st_mode)
                or stat.S_ISLNK(final_name.st_mode)
                or not stat.S_ISDIR(final_name.st_mode)
                or (final.st_dev, final.st_ino)
                != (final_name.st_dev, final_name.st_ino)
                or final.st_uid != 0
                or final.st_gid != 0
                or final.st_nlink < 2
                or stat.S_IMODE(final.st_mode) != 0o755
                or final.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            ):
                raise InstallerError("trusted live-QA payload root changed while opening")
        finally:
            os.close(descriptor)
        if changed:
            _fsync_directory(TRUSTED_ROOT)
    except OSError as exc:
        raise InstallerError("trusted live-QA payload root is unavailable") from exc
    return _directory(PAYLOAD_ROOT, mode=0o755)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _trusted_chain(path: Path) -> None:
    if not path.is_absolute():
        raise InstallerError("trusted live-QA path must be absolute")
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        _directory(current)


def _safe_release(app_dir: Path, release: Path) -> tuple[Path, str, str]:
    _set_preflight_diagnostic_stage("runtime_preflight_bootstrap_identity")
    if not app_dir.is_absolute() or Path(os.path.abspath(app_dir)) != app_dir:
        raise InstallerError("application path is not canonical")
    _directory(app_dir)
    releases = app_dir / "releases"
    _directory(releases)
    try:
        resolved = release.resolve(strict=True)
    except OSError as exc:
        raise InstallerError("release is unavailable") from exc
    if release != resolved or resolved.parent != releases:
        raise InstallerError("release is outside the production releases directory")
    if SLUG_PATTERN.fullmatch(resolved.name) is None:
        raise InstallerError("release slug is invalid")
    _directory(resolved)
    return resolved, _release_source_sha(resolved), resolved.name


def _release_source_sha(resolved: Path) -> str:
    _set_preflight_diagnostic_stage("runtime_preflight_candidate_metadata")
    release_json = resolved / "RELEASE.json"
    release_json_metadata = _regular(
        release_json,
        maximum=MAX_RELEASE_JSON_BYTES,
    )
    try:
        payload = json.loads(
            _read_bounded_regular(
                release_json,
                metadata=release_json_metadata,
                maximum=MAX_RELEASE_JSON_BYTES,
            ).decode("ascii")
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallerError("release metadata is invalid") from exc
    source_sha = payload.get("source_git_commit") if isinstance(payload, dict) else None
    if not isinstance(source_sha, str) or SHA_PATTERN.fullmatch(source_sha) is None:
        raise InstallerError("release source SHA is invalid")
    if payload.get("release_slug") != resolved.name:
        raise InstallerError("release slug does not match release metadata")
    return source_sha


def _safe_bootstrap_release(release: Path, expected_slug: str) -> tuple[Path, str, str]:
    """Accept only the host validator's private, authenticated bootstrap tree."""

    _set_preflight_diagnostic_stage("runtime_preflight_bootstrap_identity")
    if (
        not release.is_absolute()
        or Path(os.path.abspath(release)) != release
        or release.resolve(strict=True) != release
        or SLUG_PATTERN.fullmatch(expected_slug) is None
        or release.name != expected_slug
        or release.parent.parent != Path("/tmp")
        or re.fullmatch(r"old-sparky-release-bootstrap\.[A-Za-z0-9]{6}", release.parent.name) is None
    ):
        raise InstallerError("bootstrap release path is invalid")
    temporary = Path("/tmp").lstat()
    if (
        not stat.S_ISDIR(temporary.st_mode)
        or temporary.st_uid != 0
        or temporary.st_gid != 0
        or stat.S_IMODE(temporary.st_mode) != 0o1777
    ):
        raise InstallerError("bootstrap temporary root is unsafe")
    _directory(release.parent, mode=0o700)
    _directory(release)
    return release, _release_source_sha(release), release.name


def _active_release(app_dir: Path) -> tuple[Path, str, str]:
    pointer = app_dir / "current"
    metadata = _metadata(pointer)
    if (
        not stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
    ):
        raise InstallerError("active production release pointer is unsafe")
    return _safe_release(app_dir, pointer.resolve(strict=True))


def _open_source(path: Path, *, allow_sandbox: bool = False) -> tuple[int, os.stat_result]:
    metadata = _regular(path, allow_sandbox=allow_sandbox)
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
    except OSError as exc:
        raise InstallerError("trusted live-QA source is unavailable") from exc
    if (
        opened.st_dev,
        opened.st_ino,
        opened.st_size,
        opened.st_mtime_ns,
    ) != (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns):
        os.close(descriptor)
        raise InstallerError("trusted live-QA source changed while opening")
    return descriptor, opened


def _digest_regular(path: Path, *, allow_sandbox: bool = False) -> str:
    descriptor, metadata = _open_source(path, allow_sandbox=allow_sandbox)
    digest = hashlib.sha256()
    total = 0
    try:
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise InstallerError("trusted live-QA file exceeds its bound")
            digest.update(chunk)
        if os.fstat(descriptor).st_size != metadata.st_size:
            raise InstallerError("trusted live-QA file changed while hashing")
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _copy_regular(
    source: Path,
    destination: Path,
    *,
    executable: bool | None = None,
    allow_sandbox: bool = False,
) -> str:
    descriptor, source_metadata = _open_source(source, allow_sandbox=allow_sandbox)
    try:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        output = os.open(
            destination,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        digest = hashlib.sha256()
        total = 0
        try:
            while True:
                chunk = os.read(descriptor, 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise InstallerError("trusted live-QA file exceeds its bound")
                digest.update(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(output, view)
                    if written <= 0:
                        raise InstallerError("trusted live-QA file could not be copied")
                    view = view[written:]
            if os.fstat(descriptor).st_size != source_metadata.st_size:
                raise InstallerError("trusted live-QA source changed while copying")
            os.fchmod(output, 0o555 if executable else 0o444)
            os.fchown(output, 0, 0)
            os.fsync(output)
        finally:
            os.close(output)
    except OSError as exc:
        raise InstallerError("trusted live-QA file could not be copied") from exc
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _validate_source_tree(source: Path, relative: str) -> None:
    root = source / relative
    _directory(root)
    count = 0
    total = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(source).as_posix()
        if SECRET_NAME_PATTERN.search(rel):
            raise InstallerError("trusted live-QA source contains a secret-shaped file")
        metadata = _metadata(path)
        if stat.S_ISLNK(metadata.st_mode):
            raise InstallerError("trusted live-QA source tree contains a symlink")
        if stat.S_ISDIR(metadata.st_mode):
            if metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_nlink < 2 or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise InstallerError("trusted live-QA source directory metadata is unsafe")
            continue
        relative_name = PurePosixPath(rel).as_posix()
        allow_sandbox = (
            root.name in {"liveqa-runtime", "runtime"}
            and relative_name == root.name + "/" + RUNTIME_SANDBOX_RELATIVE.as_posix()
        )
        if path.name == "chrome_sandbox" and not allow_sandbox:
            raise InstallerError("trusted live-QA source contains an unexpected sandbox helper")
        _regular(path, allow_sandbox=allow_sandbox)
        count += 1
        total += metadata.st_size
        if count > MAX_FILES or total > MAX_RUNTIME_BYTES:
            raise InstallerError("trusted live-QA source tree exceeds its bound")


def _copy_tree(
    source: Path,
    destination: Path,
    *,
    allow_sandbox: bool = False,
    exclude_source_tree_caches: bool = False,
) -> dict[str, str]:
    source_parts = PurePosixPath(source.as_posix()).parts
    eligible_source_tree = any(
        source_parts[-len(PurePosixPath(relative).parts) :]
        == PurePosixPath(relative).parts
        for relative in SOURCE_TREES
    )
    if exclude_source_tree_caches and (allow_sandbox or not eligible_source_tree):
        raise InstallerError("source cache projection cannot filter runtime artifact bytes")
    _validate_source_tree(source.parent, source.name)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    digests: dict[str, str] = {}
    source_sandbox_relative = (
        RUNTIME_SANDBOX_RELATIVE if allow_sandbox else CHROMIUM_SANDBOX_RELATIVE
    )
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        relative_name = PurePosixPath(relative.as_posix()).as_posix()
        metadata = _metadata(path)
        if (
            exclude_source_tree_caches
            and "__pycache__" in PurePosixPath(relative_name).parts
        ):
            paired_source = _source_tree_cache_relative(relative_name)
            if paired_source is not None:
                if not stat.S_ISREG(metadata.st_mode):
                    raise InstallerError("trusted source bytecode cache member is not a regular file")
                _regular(source / paired_source)
                continue
            if (
                stat.S_ISDIR(metadata.st_mode)
                and PurePosixPath(relative_name).name == "__pycache__"
                and PurePosixPath(relative_name).parts.count("__pycache__") == 1
            ):
                # Do not materialize empty/cache-only directories in the payload.
                continue
            raise InstallerError("trusted source bytecode cache contains an unexpected member")
        target = destination / relative
        if stat.S_ISDIR(metadata.st_mode):
            target.mkdir(mode=0o700)
            continue
        is_sandbox = (
            allow_sandbox
            and PurePosixPath(relative_name)
            == source_sandbox_relative
        )
        digest = _copy_regular(
            path,
            target,
            executable=bool(metadata.st_mode & 0o111),
            allow_sandbox=is_sandbox,
        )
        digests[PurePosixPath(relative.as_posix()).as_posix()] = digest
    return digests


def _runtime_path_order_key(relative: str) -> tuple[str, ...]:
    """Order manifest paths by POSIX components, independent of host OS.

    Keep this tiny contract local because the installer is copied into the
    trusted runtime and must not rely on ambient imports.
    """

    return PurePosixPath(relative).parts


def _file_map_digest(files: dict[str, str], *, domain: bytes) -> str:
    digest = hashlib.sha256(domain)
    for relative, file_digest in sorted(files.items()):
        digest.update(relative.encode("utf-8") + b"\0f\0")
        digest.update(bytes.fromhex(file_digest))
    return digest.hexdigest()


def _engine_digest(
    files: dict[str, str], *, node_version: str, package_lock_sha256: str
) -> str:
    return _file_map_digest(
        files,
        domain=(
            b"oldsparky-liveqa-engine-v1\0"
            + node_version.encode("ascii")
            + b"\0"
            + package_lock_sha256.encode("ascii")
            + b"\0"
        ),
    )


def _engine_map_digest(
    files: dict[str, str],
    links: dict[str, str],
    *,
    node_version: str,
    package_lock_sha256: str,
) -> str:
    digest = hashlib.sha256(
        b"oldsparky-liveqa-engine-v2\0"
        + node_version.encode("ascii")
        + b"\0"
        + package_lock_sha256.encode("ascii")
        + b"\0"
    )
    for relative in sorted(files.keys() | links.keys(), key=_runtime_path_order_key):
        digest.update(relative.encode("utf-8") + b"\0")
        if relative in links:
            digest.update(b"l\0" + links[relative].encode("utf-8") + b"\0")
        else:
            digest.update(b"f\0" + bytes.fromhex(files[relative]))
    return digest.hexdigest()


def _engine_link_terminal(relative: str, target: str) -> str:
    """Resolve one relative alias target without consulting the filesystem."""

    parts = relative.split("/")
    if (
        len(parts) < 3
        or parts[0] != "browsers"
        or parts[1] not in RUNTIME_BROWSER_ROOTS
        or any(part in {"", ".", ".."} for part in parts)
        or any(any(ord(character) < 0x20 or ord(character) == 0x7F for character in part) for part in parts)
        or not isinstance(target, str)
        or not target
        or target.startswith("/")
        or "\\" in target
        or "\x00" in target
    ):
        raise InstallerError("live-QA browser link map is invalid")
    target_parts = target.split("/")
    if any(part in {"", "."} for part in target_parts):
        raise InstallerError("live-QA browser link target is not canonical")
    result = parts[:-1]
    root_prefix = parts[:2]
    for part in target_parts:
        if part == "..":
            if len(result) <= len(root_prefix):
                raise InstallerError("live-QA browser link target escapes its root")
            result.pop()
        else:
            if any(ord(character) < 0x20 or ord(character) == 0x7F for character in part):
                raise InstallerError("live-QA browser link target is invalid")
            result.append(part)
    if result[:2] != root_prefix or len(result) <= 2:
        raise InstallerError("live-QA browser link target leaves its root")
    return "/".join(result)


def _validate_engine_links(
    files: dict[str, str],
    links: dict[str, str],
) -> None:
    if (
        not isinstance(files, dict)
        or not isinstance(links, dict)
        or any(
            not isinstance(relative, str)
            or not relative
            or relative.startswith("/")
            or "\\" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in relative)
            or not (
                relative == "node/bin/node"
                or (
                    relative.startswith("browsers/")
                    and len(relative.split("/")) >= 3
                    and relative.split("/", 2)[1] in RUNTIME_BROWSER_ROOTS
                )
                or any(
                    relative.startswith(f"web/node_modules/{package}/")
                    for package in ("@playwright/test", "playwright", "playwright-core")
                )
            )
            or not isinstance(file_digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", file_digest) is None
            for relative, file_digest in files.items()
        )
        or len(links) > MAX_FILES
        or any(not isinstance(alias, str) or not isinstance(target, str) for alias, target in links.items())
        or set(files) & set(links)
    ):
        raise InstallerError("live-QA browser link map is invalid")
    paths = set(files) | set(links)
    for relative in paths:
        parts = relative.split("/")
        for index in range(1, len(parts)):
            parent = "/".join(parts[:index])
            if parent in links or parent in files:
                raise InstallerError("live-QA browser link map has an invalid path topology")
    terminals = {
        alias: _engine_link_terminal(alias, target)
        for alias, target in links.items()
    }
    for alias in links:
        current = alias
        visited: set[str] = set()
        while current in terminals:
            if current in visited:
                raise InstallerError("live-QA browser link map contains a cycle")
            visited.add(current)
            current = terminals[current]
        if current not in files:
            raise InstallerError("live-QA browser link target is not a regular engine file")


def _runtime_file_map(
    root: Path,
    *,
    prefixes: tuple[str, ...],
    excluded_prefixes: tuple[str, ...] = (),
    links: dict[str, str] | None = None,
) -> dict[str, str]:
    declared_links = links or {}
    files: dict[str, str] = {}
    seen_links: set[str] = set()
    for path in sorted(
        root.rglob("*"),
        key=lambda candidate: _runtime_path_order_key(candidate.relative_to(root).as_posix()),
    ):
        relative = path.relative_to(root).as_posix()
        if (
            not any(relative.startswith(prefix) for prefix in prefixes)
            or any(relative.startswith(prefix) for prefix in excluded_prefixes)
        ):
            continue
        metadata = _metadata(path)
        if stat.S_ISLNK(metadata.st_mode):
            if (
                relative not in declared_links
                or os.readlink(path) != declared_links[relative]
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or metadata.st_nlink != 1
                or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            ):
                raise InstallerError("runtime file map contains an undeclared browser link")
            seen_links.add(relative)
            continue
        if stat.S_ISDIR(metadata.st_mode):
            continue
        metadata = _regular(
            path,
            allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix(),
        )
        if (
            stat.S_IMODE(metadata.st_mode)
            not in ({0o4755} if relative == RUNTIME_SANDBOX_RELATIVE.as_posix() else {0o444, 0o555})
        ):
            raise InstallerError("runtime file map contains an unsafe mode")
        files[relative] = (
            _sandbox_digest(path)
            if relative == RUNTIME_SANDBOX_RELATIVE.as_posix()
            else _digest_regular(path)
        )
    if seen_links != set(declared_links):
        raise InstallerError("runtime file map does not match its browser link manifest")
    if declared_links:
        _validate_engine_links(files, declared_links)
    return files


def _tree_digest(
    root: Path,
    *,
    maximum: int = MAX_RUNTIME_BYTES,
    ignored: frozenset[str] = frozenset(),
    sandbox_relative: PurePosixPath = CHROMIUM_SANDBOX_RELATIVE,
    allowed_links: dict[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    _directory(root)
    digest = hashlib.sha256()
    files: dict[str, str] = {}
    count = 0
    total = 0
    declared_links = allowed_links or {}
    seen_links: dict[str, str] = {}
    for path in sorted(
        root.rglob("*"),
        key=lambda candidate: _runtime_path_order_key(
            candidate.relative_to(root).as_posix()
        ),
    ):
        relative = path.relative_to(root).as_posix()
        if relative in ignored:
            continue
        metadata = _metadata(path)
        if stat.S_ISLNK(metadata.st_mode):
            target = os.readlink(path)
            if (
                relative not in declared_links
                or target != declared_links[relative]
                or not relative.startswith("provider-runtime/browsers/")
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or metadata.st_nlink != 1
                or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            ):
                raise InstallerError("trusted live-QA payload contains an undeclared symlink")
            digest.update(relative.encode("utf-8") + b"\0l\0" + target.encode("utf-8") + b"\0")
            seen_links[relative] = target
            count += 1
            if count > MAX_FILES:
                raise InstallerError("trusted live-QA payload exceeds its bound")
            continue
        digest.update(relative.encode("utf-8") + b"\0")
        if stat.S_ISDIR(metadata.st_mode):
            if metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_nlink < 2 or stat.S_IMODE(metadata.st_mode) & 0o022:
                raise InstallerError("trusted live-QA payload directory metadata is unsafe")
            digest.update(b"d\0")
            continue
        relative_name = PurePosixPath(relative).as_posix()
        is_sandbox = PurePosixPath(relative_name) in {
            sandbox_relative,
            PurePosixPath("provider-runtime") / RUNTIME_SANDBOX_RELATIVE,
        }
        _regular(path, allow_sandbox=is_sandbox)
        if path.name == "chrome_sandbox" and not is_sandbox:
            raise InstallerError("trusted live-QA payload contains an unexpected sandbox helper")
        count += 1
        total += metadata.st_size
        if count > MAX_FILES or total > maximum:
            raise InstallerError("trusted live-QA payload exceeds its bound")
        file_digest = (
            _sandbox_digest(path)
            if is_sandbox
            else _digest_regular(path, allow_sandbox=False)
        )
        files[relative] = file_digest
        digest.update(b"f\0" + bytes.fromhex(file_digest))
    if set(seen_links) != set(declared_links):
        raise InstallerError("trusted live-QA payload link map does not match tree")
    if declared_links:
        engine_files = {
            relative.removeprefix("provider-runtime/"): file_digest
            for relative, file_digest in files.items()
            if relative.startswith("provider-runtime/")
            and relative != "provider-runtime/web/package-lock.json"
        }
        engine_links = {
            relative.removeprefix("provider-runtime/"): target
            for relative, target in seen_links.items()
        }
        _validate_engine_links(engine_files, engine_links)
    return digest.hexdigest(), files


def _validate_runtime_source(
    root: Path,
    *,
    allow_legacy_reporter_omission: bool = False,
    allow_attested_provider_recovery: bool = False,
    source_sha: str | None = None,
    diagnostic_scope: str = "candidate",
) -> dict[str, object]:
    """Recheck the artifact member before any secret-bearing promotion."""

    stage_prefix = (
        "runtime_preflight_active_runtime"
        if diagnostic_scope == "active"
        else "runtime_preflight_runtime"
    )
    _set_preflight_diagnostic_stage(f"{stage_prefix}_inventory")
    _directory(root, mode=0o555)
    _validate_source_tree(root.parent, root.name)
    legacy_reporter_runtime = (
        allow_legacy_reporter_omission
        and source_sha == LEGACY_RUNTIME_REPORTER_SOURCE_SHA
    )
    attested_provider_recovery = False
    if (
        allow_attested_provider_recovery
        and source_sha == PROVIDER_RECOVERY_SOURCE_SHA
    ):
        manifest_metadata = _regular(
            root / RUNTIME_MANIFEST_RELATIVE,
            mode=0o444,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        attested_provider_recovery = (
            manifest_metadata.st_nlink == 1
            and _digest_regular(root / RUNTIME_MANIFEST_RELATIVE)
            == PROVIDER_RECOVERY_RUNTIME_MANIFEST_SHA256
        )
    required = [
        "web/package-lock.json",
        "web/playwright.live.config.ts",
        "web/tests/smoke/live-user-journey.spec.ts",
        "web/tests/support/live-qa-origin.ts",
        "web/tests/support/live-qa-sandbox.ts",
    ]
    if not attested_provider_recovery:
        required.append("web/tests/smoke/live-launch.spec.ts")
    launch_spec_path = root / "web/tests/smoke/live-launch.spec.ts"
    if not attested_provider_recovery:
        _regular(launch_spec_path)
    needs_patch_acceptance = (
        not attested_provider_recovery
        and launch_spec_path.is_file()
        and b"../support/patch-acceptance" in launch_spec_path.read_bytes()
    )
    needs_live_image_inventory = (
        not attested_provider_recovery
        and launch_spec_path.is_file()
        and LIVE_IMAGE_INVENTORY_IMPORT in launch_spec_path.read_bytes()
    )
    needs_objective_screenshot_diagnostic = (
        not attested_provider_recovery
        and launch_spec_path.is_file()
        and OBJECTIVE_SCREENSHOT_DIAGNOSTIC_IMPORT in launch_spec_path.read_bytes()
    )
    user_journey_path = root / "web/tests/smoke/live-user-journey.spec.ts"
    needs_live_user_browser_gate = False
    if not attested_provider_recovery:
        user_journey_metadata = _regular(user_journey_path, mode=0o444)
        needs_live_user_browser_gate = LIVE_USER_BROWSER_GATE_IMPORT in _read_bounded_regular(
            user_journey_path,
            metadata=user_journey_metadata,
            maximum=MAX_FILE_BYTES,
            mode=0o444,
        )
    if not legacy_reporter_runtime and not attested_provider_recovery:
        required.append("web/tests/support/live-count-reporter.cjs")
    if needs_patch_acceptance:
        required.append("web/tests/support/patch-acceptance.ts")
    if needs_live_image_inventory:
        required.append("web/tests/support/live-image-inventory.ts")
    if needs_objective_screenshot_diagnostic:
        required.append("web/tests/support/objective-screenshot-diagnostic.ts")
    if needs_live_user_browser_gate:
        required.append("web/tests/support/live-user-browser-gate.ts")
    for relative in required:
        path = root / relative
        _regular(path, allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix())
    allowed_top = {"node", "web", "browsers", RUNTIME_MANIFEST_RELATIVE.name}
    allowed_web_files = {
        "web/package-lock.json",
        "web/playwright.live.config.ts",
        "web/tests/smoke/live-user-journey.spec.ts",
        "web/tests/support/live-qa-origin.ts",
        "web/tests/support/live-qa-sandbox.ts",
    }
    if not attested_provider_recovery:
        allowed_web_files.add("web/tests/smoke/live-launch.spec.ts")
    if not legacy_reporter_runtime and not attested_provider_recovery:
        allowed_web_files.add("web/tests/support/live-count-reporter.cjs")
    if needs_patch_acceptance:
        allowed_web_files.add("web/tests/support/patch-acceptance.ts")
    if needs_live_image_inventory:
        allowed_web_files.add("web/tests/support/live-image-inventory.ts")
    if needs_objective_screenshot_diagnostic:
        allowed_web_files.add("web/tests/support/objective-screenshot-diagnostic.ts")
    if needs_live_user_browser_gate:
        allowed_web_files.add("web/tests/support/live-user-browser-gate.ts")
    if not attested_provider_recovery:
        allowed_web_files.add("web/tests/support/live-engine-preflight.cjs")
    allowed_package_roots = (
        "web/node_modules/@playwright/test",
        "web/node_modules/playwright",
        "web/node_modules/playwright-core",
    )
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        top = relative.split("/", 1)[0]
        if top not in allowed_top:
            raise InstallerError("live-QA runtime contains an unreviewed top-level member")
        if relative.startswith("node/") and relative not in {"node/bin", "node/bin/node"}:
            raise InstallerError("live-QA runtime contains an unreviewed Node member")
        if relative.startswith("browsers/"):
            parts = relative.split("/")
            if len(parts) < 2 or parts[1] not in RUNTIME_BROWSER_ROOTS:
                raise InstallerError("live-QA runtime contains an unreviewed browser")
        if relative.startswith("web/"):
            package_relative = relative.removeprefix("web/node_modules/")
            if relative in allowed_web_files or relative in {
                "web/tests",
                "web/tests/smoke",
                "web/tests/support",
                "web/node_modules",
                "web/node_modules/@playwright",
            }:
                continue
            if not any(
                package_relative == package_root.removeprefix("web/node_modules/")
                or package_relative.startswith(
                    package_root.removeprefix("web/node_modules/") + "/"
                )
                for package_root in allowed_package_roots
            ) or "/node_modules/" in package_relative:
                raise InstallerError("live-QA runtime contains an unreviewed web member")
    manifest_path = root / RUNTIME_MANIFEST_RELATIVE
    _set_preflight_diagnostic_stage(f"{stage_prefix}_manifest")
    manifest_metadata = _regular(
        manifest_path,
        mode=0o444,
        maximum=MAX_RUNTIME_MANIFEST_BYTES,
    )
    try:
        manifest = json.loads(
            _read_bounded_regular(
                manifest_path,
                metadata=manifest_metadata,
                maximum=MAX_RUNTIME_MANIFEST_BYTES,
                mode=0o444,
            ).decode("ascii"),
            object_pairs_hook=_strict_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallerError("live-QA runtime manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise InstallerError("live-QA runtime manifest schema is invalid")
    if legacy_reporter_runtime and manifest.get("version") != 2:
        raise InstallerError("legacy reporter omission requires a source-only runtime")
    lock_digest = _digest_regular(root / "web/package-lock.json")
    runtime_version = manifest.get("version")
    if type(runtime_version) is int and runtime_version in {2, 3}:
        _set_preflight_diagnostic_stage(f"{stage_prefix}_filemap")
        source_only_v3 = runtime_version == 3
        expected_keys = {
            "version",
            "node_version",
            "package_lock_sha256",
            "engine_tree_sha256",
            "engine_files",
            "suite_tree_sha256",
            "suite_files",
        }
        if source_only_v3:
            expected_keys.add("engine_links")
        if (
            set(manifest) != expected_keys
            or manifest.get("node_version") != "26.3.1"
            or manifest.get("package_lock_sha256") != lock_digest
            or not isinstance(manifest.get("engine_tree_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["engine_tree_sha256"])
            or not isinstance(manifest.get("suite_tree_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["suite_tree_sha256"])
            or not isinstance(manifest.get("engine_files"), dict)
            or not isinstance(manifest.get("suite_files"), dict)
            or (source_only_v3 and not isinstance(manifest.get("engine_links"), dict))
        ):
            raise InstallerError("live-QA runtime reference manifest schema is invalid")
        allowed_v2_top = {"web", RUNTIME_MANIFEST_RELATIVE.name}
        for path in root.rglob("*"):
            relative = path.relative_to(root).as_posix()
            if relative.split("/", 1)[0] not in allowed_v2_top:
                raise InstallerError("source-only live-QA runtime contains engine bytes")
        expected_suite_files = _runtime_file_map(
            root,
            prefixes=("web/",),
            excluded_prefixes=("web/node_modules/",),
        )
        suite_files = manifest["suite_files"]
        engine_files = manifest["engine_files"]
        engine_links = manifest.get("engine_links", {})
        if source_only_v3:
            try:
                _validate_engine_links(engine_files, engine_links)
            except InstallerError as exc:
                raise InstallerError("live-QA runtime browser link manifest is invalid") from exc
        if (
            suite_files != expected_suite_files
            or manifest["suite_tree_sha256"]
            != _file_map_digest(suite_files, domain=b"oldsparky-liveqa-suite-v1\0")
            or not engine_files
            or any(
                not isinstance(relative, str)
                or relative.startswith("/")
                or "\\" in relative
                or any(part in {"", ".", ".."} for part in relative.split("/"))
                or not (
                    relative == "node/bin/node"
                    or relative.startswith("browsers/")
                    or relative.startswith("web/node_modules/")
                )
                or (
                    relative.startswith("browsers/")
                    and relative.split("/", 2)[1] not in RUNTIME_BROWSER_ROOTS
                )
                or (
                    relative.startswith("web/node_modules/")
                    and not any(
                        relative.startswith(f"{package_root}/")
                        for package_root in (
                            "web/node_modules/@playwright/test",
                            "web/node_modules/playwright",
                            "web/node_modules/playwright-core",
                        )
                    )
                )
                or (
                    relative.startswith("web/node_modules/")
                    and "/node_modules/" in relative.removeprefix("web/node_modules/")
                )
                or not isinstance(file_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", file_digest) is None
                for relative, file_digest in engine_files.items()
            )
            or any(
                not any(
                    key.startswith(f"browsers/{browser_root}/")
                    for key in engine_files.keys() | engine_links.keys()
                )
                for browser_root in RUNTIME_BROWSER_ROOTS
            )
            or "node/bin/node" not in engine_files
            or engine_files.get(RUNTIME_SANDBOX_RELATIVE.as_posix())
            != CHROMIUM_SANDBOX_SHA256
            or manifest["engine_tree_sha256"]
            != (
                _engine_map_digest(
                    engine_files,
                    engine_links,
                    node_version="26.3.1",
                    package_lock_sha256=lock_digest,
                )
                if source_only_v3
                else _engine_digest(
                    engine_files,
                    node_version="26.3.1",
                    package_lock_sha256=lock_digest,
                )
            )
        ):
            raise InstallerError("live-QA runtime reference digest is invalid")
        required_suite = {
            "web/package-lock.json",
            "web/playwright.live.config.ts",
            "web/tests/smoke/live-launch.spec.ts",
            "web/tests/smoke/live-user-journey.spec.ts",
            "web/tests/support/live-qa-origin.ts",
            "web/tests/support/live-qa-sandbox.ts",
        }
        if b"../support/patch-acceptance" in (
            root / "web/tests/smoke/live-launch.spec.ts"
        ).read_bytes():
            required_suite.add("web/tests/support/patch-acceptance.ts")
        if LIVE_IMAGE_INVENTORY_IMPORT in (
            root / "web/tests/smoke/live-launch.spec.ts"
        ).read_bytes():
            required_suite.add("web/tests/support/live-image-inventory.ts")
        if OBJECTIVE_SCREENSHOT_DIAGNOSTIC_IMPORT in (
            root / "web/tests/smoke/live-launch.spec.ts"
        ).read_bytes():
            required_suite.add("web/tests/support/objective-screenshot-diagnostic.ts")
        if LIVE_USER_BROWSER_GATE_IMPORT in (
            root / "web/tests/smoke/live-user-journey.spec.ts"
        ).read_bytes():
            required_suite.add("web/tests/support/live-user-browser-gate.ts")
        if not legacy_reporter_runtime:
            required_suite.add("web/tests/support/live-count-reporter.cjs")
        if source_only_v3:
            required_suite.add("web/tests/support/live-engine-preflight.cjs")
        _set_preflight_diagnostic_stage(f"{stage_prefix}_members")
        if not required_suite.issubset(suite_files):
            raise InstallerError("source-only live-QA suite is incomplete")
        if not {
            "web/node_modules/@playwright/test/package.json",
            "web/node_modules/playwright/package.json",
            "web/node_modules/playwright-core/package.json",
        }.issubset(engine_files):
            raise InstallerError("source-only live-QA dependency set is incomplete")
        return manifest
    required_runtime_files = set(RUNTIME_REQUIRED_FILES)
    _set_preflight_diagnostic_stage(f"{stage_prefix}_members")
    if attested_provider_recovery:
        required_runtime_files.discard("web/tests/support/live-count-reporter.cjs")
    else:
        launch_spec_path = root / "web/tests/smoke/live-launch.spec.ts"
        _regular(launch_spec_path)
        user_journey_path = root / "web/tests/smoke/live-user-journey.spec.ts"
        _regular(user_journey_path)
        if b"../support/patch-acceptance" in launch_spec_path.read_bytes():
            required_runtime_files.add("web/tests/support/patch-acceptance.ts")
        if LIVE_IMAGE_INVENTORY_IMPORT in launch_spec_path.read_bytes():
            required_runtime_files.add("web/tests/support/live-image-inventory.ts")
        if OBJECTIVE_SCREENSHOT_DIAGNOSTIC_IMPORT in launch_spec_path.read_bytes():
            required_runtime_files.add("web/tests/support/objective-screenshot-diagnostic.ts")
        if LIVE_USER_BROWSER_GATE_IMPORT in user_journey_path.read_bytes():
            required_runtime_files.add("web/tests/support/live-user-browser-gate.ts")
    for relative in required_runtime_files:
        _regular(root / relative, allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix())
    for browser_root in RUNTIME_BROWSER_ROOTS:
        _directory(root / "browsers" / browser_root)
    if (
        set(manifest) != {"version", "node_version", "package_lock_sha256", "tree_sha256", "files"}
        or manifest.get("version") != 1
        or manifest.get("node_version") != "26.3.1"
        or not isinstance(manifest.get("package_lock_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", manifest["package_lock_sha256"])
        or not isinstance(manifest.get("tree_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", manifest["tree_sha256"])
        or not isinstance(manifest.get("files"), dict)
    ):
        raise InstallerError("live-QA runtime manifest schema is invalid")
    tree_digest, files = _tree_digest(
        root,
        ignored=frozenset({RUNTIME_MANIFEST_RELATIVE.as_posix()}),
        sandbox_relative=RUNTIME_SANDBOX_RELATIVE,
    )
    if (
        manifest["package_lock_sha256"] != lock_digest
        or manifest["tree_sha256"] != tree_digest
        or manifest["files"] != files
    ):
        raise InstallerError("live-QA runtime manifest digest is invalid")
    return manifest


def _validate_engine_root(
    root: Path,
    *,
    expected_files: dict[str, str],
    engine_sha256: str,
    node_version: str,
    package_lock_sha256: str,
    expected_links: dict[str, str] | None = None,
    require_engine_preflight: bool = False,
) -> None:
    _set_preflight_diagnostic_stage("runtime_preflight_provider_tree")
    _directory(root, mode=0o555)
    allowed_top = {"node", "browsers", "web"}
    # Legacy full-runtime providers include the immutable source suite and
    # runtime manifest. The new typed provider is an engine-only projection.
    if expected_links is None:
        allowed_top.add("runtime-manifest.json")
    for path in root.iterdir():
        if path.name not in allowed_top:
            raise InstallerError("runtime provider contains an unreviewed top-level member")
    for browser_root in RUNTIME_BROWSER_ROOTS:
        _directory(root / "browsers" / browser_root, mode=0o555)
    _directory(root / "node", mode=0o555)
    _directory(root / "node" / "bin", mode=0o555)
    _directory(root / "web", mode=0o555)
    _directory(root / "web" / "node_modules", mode=0o555)
    allowed_web_files = {"web/package-lock.json"}
    allowed_web_directories = {
        "web",
        "web/node_modules",
        "web/node_modules/@playwright",
        "web/node_modules/@playwright/test",
        "web/node_modules/playwright",
        "web/node_modules/playwright-core",
    }
    if expected_links is None:
        allowed_web_files.update(
            {
                "web/playwright.live.config.ts",
                "web/tests/smoke/live-launch.spec.ts",
                "web/tests/smoke/live-user-journey.spec.ts",
                "web/tests/support/live-qa-origin.ts",
                "web/tests/support/live-qa-sandbox.ts",
                "web/tests/support/live-count-reporter.cjs",
                "web/tests/support/patch-acceptance.ts",
                "web/tests/support/live-engine-preflight.cjs",
            }
        )
        launch_spec = root / "web/tests/smoke/live-launch.spec.ts"
        try:
            launch_metadata = launch_spec.lstat()
        except FileNotFoundError:
            launch_metadata = None
        if launch_metadata is not None:
            launch_metadata = _regular(launch_spec, mode=0o444)
            if LIVE_IMAGE_INVENTORY_IMPORT in _read_bounded_regular(
                launch_spec,
                metadata=launch_metadata,
                maximum=MAX_FILE_BYTES,
                mode=0o444,
            ):
                allowed_web_files.add("web/tests/support/live-image-inventory.ts")
            if OBJECTIVE_SCREENSHOT_DIAGNOSTIC_IMPORT in _read_bounded_regular(
                launch_spec,
                metadata=launch_metadata,
                maximum=MAX_FILE_BYTES,
                mode=0o444,
            ):
                allowed_web_files.add("web/tests/support/objective-screenshot-diagnostic.ts")
        user_journey_path = root / "web/tests/smoke/live-user-journey.spec.ts"
        try:
            user_journey_metadata = user_journey_path.lstat()
        except FileNotFoundError:
            user_journey_metadata = None
        if user_journey_metadata is not None:
            user_journey_metadata = _regular(user_journey_path, mode=0o444)
            if LIVE_USER_BROWSER_GATE_IMPORT in _read_bounded_regular(
                user_journey_path,
                metadata=user_journey_metadata,
                maximum=MAX_FILE_BYTES,
                mode=0o444,
            ):
                allowed_web_files.add("web/tests/support/live-user-browser-gate.ts")
        allowed_web_directories.update(
            {"web/tests", "web/tests/smoke", "web/tests/support"}
        )
    allowed_package_prefixes = (
        "web/node_modules/@playwright/test/",
        "web/node_modules/playwright/",
        "web/node_modules/playwright-core/",
    )
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        top = relative.split("/", 1)[0]
        metadata = _metadata(path)
        if stat.S_ISLNK(metadata.st_mode):
            if (
                expected_links is None
                or relative not in expected_links
                or os.readlink(path) != expected_links[relative]
            ):
                raise InstallerError("runtime provider contains an undeclared symlink")
            continue
        if stat.S_ISDIR(metadata.st_mode):
            if top == "web" and relative not in allowed_web_directories and not any(
                relative.startswith(prefix) for prefix in allowed_package_prefixes
            ):
                raise InstallerError("runtime provider dependency tree contains an unreviewed directory")
            if top in {"node", "browsers", "web"}:
                _directory(path, mode=0o555)
            continue
        if top == "web" and not (
            relative in allowed_web_files
            or any(relative.startswith(prefix) for prefix in allowed_package_prefixes)
        ):
            raise InstallerError("runtime provider dependency tree contains an unreviewed file")
        if top == "web" and any(relative.startswith(prefix) for prefix in allowed_package_prefixes):
            if relative.count("/node_modules/") > 1:
                raise InstallerError("runtime provider contains nested node_modules")
    if require_engine_preflight:
        _regular(root / "web/tests/support/live-engine-preflight.cjs")
    actual_files = _runtime_file_map(
        root,
        prefixes=("node/", "browsers/", "web/node_modules/"),
        links=expected_links,
    )
    if (
        actual_files != expected_files
        or "node/bin/node" not in actual_files
        or not {
            "web/node_modules/@playwright/test/package.json",
            "web/node_modules/playwright/package.json",
            "web/node_modules/playwright-core/package.json",
        }.issubset(actual_files)
        or actual_files.get(RUNTIME_SANDBOX_RELATIVE.as_posix())
        != CHROMIUM_SANDBOX_SHA256
        or (
            _engine_map_digest(
                actual_files,
                expected_links,
                node_version=node_version,
                package_lock_sha256=package_lock_sha256,
            )
            if expected_links is not None
            else _engine_digest(
                actual_files,
                node_version=node_version,
                package_lock_sha256=package_lock_sha256,
            )
        )
        != engine_sha256
    ):
        raise InstallerError("runtime provider engine digest is invalid")
    lock_digest = _digest_regular(root / "web/package-lock.json")
    if lock_digest != package_lock_sha256:
        raise InstallerError("runtime provider package lock identity is invalid")


def _runtime_provider_payload(
    app_dir: Path,
    *,
    expected_manifest: dict[str, object],
) -> dict[str, object]:
    _set_preflight_diagnostic_stage("runtime_preflight_active_manifest")
    manifest = _read_manifest()
    source_sha = str(manifest["source_sha"])
    active_root = PAYLOAD_ROOT / source_sha
    _set_preflight_diagnostic_stage("runtime_preflight_active_payload")
    _validate_payload(
        manifest,
        app_dir=app_dir,
        allow_post_userqa_mailbox_helper_omission=True,
        allow_legacy_release_validator_omission=True,
        allow_legacy_runtime_reporter_omission=True,
        allow_legacy_machine_lock_omission=(
            source_sha == LEGACY_MACHINE_LOCK_SOURCE_SHA
            and source_sha in _protected_shas(app_dir)
        ),
    )
    provider_file = active_root / "runtime-provider.json"
    if os.path.lexists(provider_file):
        _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
        metadata = _regular(provider_file, mode=0o444, maximum=MAX_RUNTIME_MANIFEST_BYTES)
        try:
            provider = json.loads(
                _read_bounded_regular(
                    provider_file,
                    metadata=metadata,
                    maximum=MAX_RUNTIME_MANIFEST_BYTES,
                    mode=0o444,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InstallerError("active runtime provider manifest is invalid") from exc
        expected_keys = {
            "version",
            "source_sha",
            "provider_sha",
            "engine_tree_sha256",
            "node_version",
            "package_lock_sha256",
            "engine_files",
        }
        if (
            not isinstance(provider, dict)
            or set(provider) != expected_keys
            or provider.get("version") != 1
            or provider.get("source_sha") != source_sha
            or not isinstance(provider.get("provider_sha"), str)
            or SHA_PATTERN.fullmatch(provider["provider_sha"]) is None
            or provider.get("engine_tree_sha256") != expected_manifest.get("engine_tree_sha256")
            or provider.get("node_version") != expected_manifest.get("node_version")
            or provider.get("package_lock_sha256") != expected_manifest.get("package_lock_sha256")
            or provider.get("engine_files") != expected_manifest.get("engine_files")
        ):
            raise InstallerError("active runtime provider does not match candidate engine")
        provider_sha = str(provider["provider_sha"])
    else:
        provider_sha = source_sha
        active_files = manifest.get("files")
        if not isinstance(active_files, dict):
            raise InstallerError("active runtime payload file map is invalid")
        engine_files = {
            relative.removeprefix("runtime/"): digest
            for relative, digest in active_files.items()
            if relative.startswith(("runtime/node/", "runtime/browsers/", "runtime/web/node_modules/"))
        }
        if (
            engine_files != expected_manifest.get("engine_files")
            or active_files.get("runtime/web/package-lock.json")
            != expected_manifest.get("package_lock_sha256")
        ):
            raise InstallerError("protected legacy runtime differs from candidate engine")
        provider = {
            "version": 1,
            "source_sha": source_sha,
            "provider_sha": provider_sha,
            "engine_tree_sha256": expected_manifest.get("engine_tree_sha256"),
            "node_version": expected_manifest.get("node_version"),
            "package_lock_sha256": expected_manifest.get("package_lock_sha256"),
            "engine_files": expected_manifest.get("engine_files"),
        }
    _set_preflight_diagnostic_stage("runtime_preflight_provider_protection")
    protected = _protected_shas(app_dir)
    if provider_sha not in protected:
        raise InstallerError("runtime provider is outside the protected release closure")
    return provider


def _runtime_provider_plan(
    app_dir: Path,
    *,
    candidate_source_sha: str,
    expected_manifest: dict[str, object],
) -> tuple[dict[str, object], Path | None]:
    """Reuse a matching typed provider or plan a candidate-owned alias repair."""

    engine_files = expected_manifest.get("engine_files")
    engine_links = expected_manifest.get("engine_links")
    engine_sha = expected_manifest.get("engine_tree_sha256")
    node_version = expected_manifest.get("node_version")
    lock_sha = expected_manifest.get("package_lock_sha256")
    if (
        expected_manifest.get("version") != 3
        or not isinstance(candidate_source_sha, str)
        or SHA_PATTERN.fullmatch(candidate_source_sha) is None
        or not isinstance(engine_files, dict)
        or not isinstance(engine_links, dict)
        or not isinstance(engine_sha, str)
        or not isinstance(node_version, str)
        or not isinstance(lock_sha, str)
    ):
        raise InstallerError("source-only runtime cannot plan its browser provider")
    _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
    _validate_engine_links(engine_files, engine_links)

    _set_preflight_diagnostic_stage("runtime_preflight_active_manifest")
    active_manifest = _read_manifest()
    active_source_sha = str(active_manifest["source_sha"])
    active_root = PAYLOAD_ROOT / active_source_sha
    _set_preflight_diagnostic_stage("runtime_preflight_active_payload")
    _validate_payload(
        active_manifest,
        app_dir=app_dir,
        allow_post_userqa_mailbox_helper_omission=True,
        allow_legacy_release_validator_omission=True,
        allow_legacy_runtime_reporter_omission=True,
        allow_legacy_machine_lock_omission=(
            active_source_sha == LEGACY_MACHINE_LOCK_SOURCE_SHA
            and active_source_sha in _protected_shas(app_dir)
        ),
    )
    active_runtime_manifest = _validate_runtime_source(
        active_root / "runtime",
        allow_legacy_reporter_omission=(
            active_source_sha == LEGACY_RUNTIME_REPORTER_SOURCE_SHA
        ),
        source_sha=active_source_sha,
        diagnostic_scope="active",
    )
    # A rollback can target an already-published, immutable generation whose
    # lock predates the active candidate. Validate its own provider binding
    # and reuse that exact payload identity. Rebuilding an old source against
    # the candidate's provider would create a different tree and could exceed
    # the recovery disk floor after the candidate-owned engine was published.
    target_root = PAYLOAD_ROOT / candidate_source_sha
    if candidate_source_sha != active_source_sha and os.path.lexists(target_root):
        _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
        _directory(target_root, mode=0o555)
        target_provider_path = target_root / "runtime-provider.json"
        target_metadata = _regular(
            target_provider_path, mode=0o444, maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        try:
            target_provider = json.loads(
                _read_bounded_regular(
                    target_provider_path,
                    metadata=target_metadata,
                    maximum=MAX_RUNTIME_MANIFEST_BYTES,
                    mode=0o444,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InstallerError("existing typed runtime provider is invalid") from exc
        target_provider_sha = (
            target_provider.get("provider_sha")
            if isinstance(target_provider, dict) else None
        )
        if (
            not isinstance(target_provider, dict)
            or set(target_provider) != {
                "version", "source_sha", "provider_sha", "engine_tree_sha256",
                "node_version", "package_lock_sha256", "engine_files", "engine_links",
            }
            or target_provider.get("version") != 2
            or target_provider.get("source_sha") != candidate_source_sha
            or not isinstance(target_provider_sha, str)
            or SHA_PATTERN.fullmatch(target_provider_sha) is None
            or target_provider.get("engine_tree_sha256") != engine_sha
            or target_provider.get("node_version") != node_version
            or target_provider.get("package_lock_sha256") != lock_sha
            or target_provider.get("engine_files") != engine_files
            or target_provider.get("engine_links") != engine_links
        ):
            raise InstallerError("existing typed runtime provider differs from target source")
        _set_preflight_diagnostic_stage("runtime_preflight_provider_protection")
        if target_provider_sha not in _protected_shas(app_dir):
            raise InstallerError("existing typed runtime provider is outside protected release closure")
        _validate_engine_root(
            PAYLOAD_ROOT / target_provider_sha / "provider-runtime",
            expected_files=engine_files,
            expected_links=engine_links,
            engine_sha256=engine_sha,
            node_version=node_version,
            package_lock_sha256=lock_sha,
        )
        return target_provider, None
    provider_file = active_root / "runtime-provider.json"
    provider: dict[str, object] | None = None
    if os.path.lexists(provider_file):
        _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
        metadata = _regular(
            provider_file,
            mode=0o444,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        try:
            parsed = json.loads(
                _read_bounded_regular(
                    provider_file,
                    metadata=metadata,
                    maximum=MAX_RUNTIME_MANIFEST_BYTES,
                    mode=0o444,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InstallerError("active runtime provider manifest is invalid") from exc
        if not isinstance(parsed, dict):
            raise InstallerError("active runtime provider manifest is invalid")
        provider = parsed

    if provider is not None and provider.get("version") == 2:
        expected_provider_keys = {
            "version",
            "source_sha",
            "provider_sha",
            "engine_tree_sha256",
            "node_version",
            "package_lock_sha256",
            "engine_files",
            "engine_links",
        }
        provider_sha = provider.get("provider_sha")
        if (
            set(provider) != expected_provider_keys
            or provider.get("source_sha") != active_source_sha
            or not isinstance(provider_sha, str)
            or SHA_PATTERN.fullmatch(provider_sha) is None
            or provider.get("engine_tree_sha256") != active_runtime_manifest.get("engine_tree_sha256")
            or provider.get("node_version") != active_runtime_manifest.get("node_version")
            or provider.get("package_lock_sha256") != active_runtime_manifest.get("package_lock_sha256")
            or provider.get("engine_files") != active_runtime_manifest.get("engine_files")
            or provider.get("engine_links") != active_runtime_manifest.get("engine_links")
        ):
            raise InstallerError("active typed runtime provider identity is invalid")
        if (
            provider.get("node_version") != node_version
            or provider.get("engine_files") != engine_files
            or provider.get("engine_links") != engine_links
        ):
            raise InstallerError("active typed runtime provider differs from candidate engine")
        _set_preflight_diagnostic_stage("runtime_preflight_provider_protection")
        protected = _protected_shas(app_dir)
        if provider_sha not in protected:
            raise InstallerError("typed runtime provider is outside the protected release closure")
        provider_root = PAYLOAD_ROOT / provider_sha / "provider-runtime"
        _validate_engine_root(
            provider_root,
            expected_files=engine_files,
            expected_links=engine_links,
            engine_sha256=str(provider["engine_tree_sha256"]),
            node_version=node_version,
            package_lock_sha256=str(provider["package_lock_sha256"]),
        )
        if provider["package_lock_sha256"] != lock_sha:
            # An application-only lock change can leave every pinned browser
            # engine byte unchanged. Rebind those verified bytes to the new
            # lock in a candidate-owned provider; never alias an old provider
            # under a different manifest identity.
            return (
                {
                    "version": 2,
                    "source_sha": candidate_source_sha,
                    "provider_sha": candidate_source_sha,
                    "engine_tree_sha256": engine_sha,
                    "node_version": node_version,
                    "package_lock_sha256": lock_sha,
                    "engine_files": engine_files,
                    "engine_links": engine_links,
                },
                provider_root,
            )
        if provider["engine_tree_sha256"] != engine_sha:
            raise InstallerError("active typed runtime provider differs from candidate engine")
        return (
            {
                **provider,
                "source_sha": candidate_source_sha,
                "provider_sha": provider_sha,
            },
            None,
        )

    if provider is not None:
        if (
            set(provider)
            != {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
            }
            or provider.get("version") != 1
            or provider.get("source_sha") != active_source_sha
            or not isinstance(provider.get("provider_sha"), str)
            or SHA_PATTERN.fullmatch(provider["provider_sha"]) is None
            or provider.get("engine_tree_sha256") != active_runtime_manifest.get("engine_tree_sha256")
            or provider.get("node_version") != active_runtime_manifest.get("node_version")
            or provider.get("package_lock_sha256") != active_runtime_manifest.get("package_lock_sha256")
            or provider.get("engine_files") != active_runtime_manifest.get("engine_files")
        ):
            raise InstallerError("active legacy runtime provider identity is invalid")
        old_files = provider.get("engine_files")
        old_engine_sha = provider.get("engine_tree_sha256")
        old_provider_sha = str(provider["provider_sha"])
        old_root = PAYLOAD_ROOT / old_provider_sha / "runtime"
        if old_provider_sha not in _protected_shas(app_dir):
            raise InstallerError("legacy runtime provider is outside the protected release closure")
    elif active_runtime_manifest.get("version") == 1:
        old_files = {
            relative: digest
            for relative, digest in active_runtime_manifest.get("files", {}).items()
            if relative == "node/bin/node"
            or relative.startswith(("browsers/", "web/node_modules/"))
        }
        old_engine_sha = _engine_digest(
            old_files,
            node_version=str(active_runtime_manifest["node_version"]),
            package_lock_sha256=str(active_runtime_manifest["package_lock_sha256"]),
        )
        old_provider_sha = active_source_sha
        old_root = active_root / "runtime"
    else:
        raise InstallerError("active release has no compatible browser provider")

    if not isinstance(old_files, dict) or not isinstance(old_engine_sha, str):
        raise InstallerError("active legacy runtime engine map is invalid")
    if provider is not None:
        _set_preflight_diagnostic_stage("runtime_preflight_provider_tree")
        _validate_engine_root(
            old_root,
            expected_files=old_files,
            engine_sha256=old_engine_sha,
            node_version=str(active_runtime_manifest["node_version"]),
            package_lock_sha256=str(active_runtime_manifest["package_lock_sha256"]),
        )
    _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
    expected_old_files = dict(old_files)
    for alias in engine_links:
        if alias not in expected_old_files:
            raise InstallerError("legacy flattened provider is missing a browser alias")
        del expected_old_files[alias]
    if expected_old_files != engine_files:
        raise InstallerError("legacy flattened provider differs from candidate engine files")
    for alias in engine_links:
        terminal = _engine_link_terminal(alias, engine_links[alias])
        visited = {alias}
        while terminal in engine_links:
            if terminal in visited:
                raise InstallerError("candidate browser alias map contains a cycle")
            visited.add(terminal)
            terminal = _engine_link_terminal(terminal, engine_links[terminal])
        if old_files.get(alias) != old_files.get(terminal):
            raise InstallerError("legacy flattened browser alias bytes do not match target")

    return (
        {
            "version": 2,
            "source_sha": candidate_source_sha,
            "provider_sha": candidate_source_sha,
            "engine_tree_sha256": engine_sha,
            "node_version": node_version,
            "package_lock_sha256": lock_sha,
            "engine_files": engine_files,
            "engine_links": engine_links,
        },
        old_root,
    )


def _provider_disk_floor(total_bytes: int) -> int:
    """Keep 5 GiB or 10% free, whichever is larger, plus the install lead."""

    if type(total_bytes) is not int or total_bytes <= 0:
        raise InstallerError("typed runtime provider filesystem is invalid")
    percentage_floor = (total_bytes * HOST_MINIMUM_FREE_PERCENT + 99) // 100
    return max(HOST_MINIMUM_FREE_BYTES, percentage_floor) + HOST_FREE_SPACE_LEAD_BYTES


def _require_host_capacity(*, projected_bytes: int, additional_bytes: int) -> None:
    """Keep the host floor plus bounded future stage allocations available."""
    _set_preflight_diagnostic_stage("runtime_preflight_capacity")
    _directory(PAYLOAD_ROOT)
    filesystem = os.statvfs(PAYLOAD_ROOT)
    block = filesystem.f_frsize
    if block <= 0:
        raise InstallerError("typed runtime provider filesystem block size is invalid")
    if (
        type(projected_bytes) is not int
        or projected_bytes < 0
        or type(additional_bytes) is not int
        or additional_bytes < 0
    ):
        raise InstallerError("typed runtime provider capacity reserve is invalid")
    total = filesystem.f_blocks * block
    available = filesystem.f_bavail * block
    floor = _provider_disk_floor(total)
    if available < floor + projected_bytes + additional_bytes + HOST_FREE_SPACE_LEAD_BYTES:
        raise InstallerError("typed runtime provider capacity is insufficient")


def _require_provider_copy_capacity(
    source_root: Path,
    runtime_source: Path,
    runtime_manifest: dict[str, object],
    *,
    additional_bytes: int = 0,
) -> None:
    """Reserve the host floor and copy allocation for a candidate-owned engine."""

    _set_preflight_diagnostic_stage("runtime_preflight_capacity")
    _directory(PAYLOAD_ROOT)
    filesystem = os.statvfs(PAYLOAD_ROOT)
    block = filesystem.f_frsize
    if block <= 0:
        raise InstallerError("typed runtime provider filesystem block size is invalid")
    engine_files = runtime_manifest["engine_files"]
    engine_links = runtime_manifest["engine_links"]
    if not isinstance(engine_files, dict) or not isinstance(engine_links, dict):
        raise InstallerError("typed runtime provider map is invalid")
    def allocated(size: int) -> int:
        return ((size + block - 1) // block) * block

    projected = 0
    for relative in engine_files:
        projected += allocated(
            _regular(
                source_root / relative,
                allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix(),
            ).st_size
        )
    projected += allocated(_regular(runtime_source / "web/package-lock.json").st_size)
    # Include all directory entries and filesystem bookkeeping conservatively.
    projected += (len(engine_files) + len(engine_links) + 64) * block
    _require_host_capacity(
        projected_bytes=projected,
        additional_bytes=additional_bytes,
    )


def _require_provider_write_floor(destination: Path, next_file_bytes: int = 0) -> None:
    """Fail a concurrent disk drift before each copy and before publication."""

    filesystem = os.statvfs(destination)
    block = filesystem.f_frsize
    if block <= 0 or next_file_bytes < 0:
        raise InstallerError("typed runtime provider filesystem is invalid")
    total = filesystem.f_blocks * block
    available = filesystem.f_bavail * block
    floor = _provider_disk_floor(total)
    next_allocation = ((next_file_bytes + block - 1) // block) * block
    if available < floor + next_allocation + 16 * 1024**2:
        raise InstallerError("typed runtime provider write would breach host floor")


def _bootstrap_venv_policy(release: Path) -> str:
    """Read the exact source-bound install policy before admitting disk use."""

    _set_preflight_diagnostic_stage("runtime_preflight_artifact")
    _directory(release)
    deploy = release / "deploy"
    _directory(deploy)
    policy_path = deploy / "python-venv-policy.json"
    policy_metadata = _regular(policy_path, mode=0o644, maximum=1024)
    raw = _read_bounded_regular(
        policy_path,
        metadata=policy_metadata,
        maximum=1024,
        mode=0o644,
    )
    try:
        policy = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise InstallerError("bootstrap venv policy is invalid") from exc
    if (
        not isinstance(policy, dict)
        or set(policy) != {"schema", "transition"}
        or type(policy.get("schema")) is not int
        or policy["schema"] != 1
        or not isinstance(policy.get("transition"), str)
        or policy.get("transition") not in {
            "require_proven_reuse",
            "require_fresh_venv",
        }
    ):
        raise InstallerError("bootstrap venv policy is invalid")
    return policy["transition"]


def _artifact_stage_reserve(
    artifact: Path,
    release: Path,
    *,
    include_fresh_venv: bool = True,
) -> int:
    """Bound archive expansion and, only for fresh policy, venv peak bytes."""

    _set_preflight_diagnostic_stage("runtime_preflight_artifact_reserve")
    if type(include_fresh_venv) is not bool:
        raise InstallerError("bootstrap venv reserve policy is invalid")
    if (
        not artifact.is_absolute()
        or Path(os.path.abspath(artifact)) != artifact
        or artifact.name != release.name + ".tar.gz"
    ):
        raise InstallerError("bootstrap artifact path is invalid")
    _regular(artifact, maximum=256 * 1024**2)
    release_json = release / "RELEASE.json"
    release_metadata = _regular(release_json, maximum=MAX_RELEASE_JSON_BYTES)
    fresh_venv_reserve = 0
    if include_fresh_venv:
        try:
            metadata = json.loads(
                _read_bounded_regular(
                    release_json,
                    metadata=release_metadata,
                    maximum=MAX_RELEASE_JSON_BYTES,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
            evidence = metadata["python_venv_install_evidence"]
            if (
                not isinstance(evidence, dict)
                or evidence.get("schema") != 1
                or any(
                    type(evidence.get(key)) is not int
                    or not 0 < evidence[key] <= 1024**3
                    for key in (
                        "builder_allocated_bytes",
                        "wheelhouse_expanded_bytes",
                        "host_overhead_bytes",
                    )
                )
            ):
                raise InstallerError("bootstrap venv reserve is invalid")
            fresh_venv_reserve = sum(
                evidence[key]
                for key in (
                    "builder_allocated_bytes",
                    "wheelhouse_expanded_bytes",
                    "host_overhead_bytes",
                )
            )
        except (KeyError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
            raise InstallerError("bootstrap venv reserve is invalid") from exc
    block = os.statvfs(PAYLOAD_ROOT).f_frsize
    if block <= 0:
        raise InstallerError("bootstrap filesystem block size is invalid")
    expanded = 0
    count = 0
    root_seen = False
    try:
        with tarfile.open(artifact, "r:gz") as archive:
            for member in archive:
                count += 1
                name = member.name
                try:
                    name_bytes = name.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise InstallerError("bootstrap artifact inventory is invalid") from exc
                parts = name.split("/")
                if (
                    count > 100_000
                    or not name
                    or name.startswith("/")
                    or "\\" in name
                    or len(name_bytes) > MAX_ARCHIVE_PATH_BYTES
                    or parts[0] != release.name
                    or any(
                        part in {"", ".", ".."}
                        or len(part.encode("utf-8")) > MAX_ARCHIVE_COMPONENT_BYTES
                        or any(ord(character) < 32 or ord(character) == 127 for character in part)
                        for part in parts
                    )
                    or str(PurePosixPath(*parts)) != name
                ):
                    raise InstallerError("bootstrap artifact inventory is invalid")
                if name == release.name:
                    if root_seen or not member.isdir():
                        raise InstallerError("bootstrap artifact inventory is invalid")
                    root_seen = True
                elif not name.startswith(release.name + "/"):
                    raise InstallerError("bootstrap artifact inventory is invalid")
                if member.isfile():
                    expanded += ((member.size + block - 1) // block) * block
                elif member.isdir() or member.issym():
                    expanded += block
                else:
                    raise InstallerError("bootstrap artifact member type is invalid")
                if expanded > 4 * 1024**3:
                    raise InstallerError("bootstrap artifact expansion exceeds its bound")
        if not root_seen:
            raise InstallerError("bootstrap artifact inventory is invalid")
    except (OSError, tarfile.TarError) as exc:
        raise InstallerError("bootstrap artifact could not be inspected") from exc
    return expanded + fresh_venv_reserve


def _candidate_source_plan(
    app_dir: Path,
    source_platform: Path,
    source_sha: str,
    *,
    allow_legacy_reporter_omission: bool = False,
) -> tuple[dict[str, object], dict[str, object] | None, Path | None]:
    """Validate the same source/provider boundary before and after promotion."""

    runtime_source = source_platform / "liveqa-runtime"
    runtime_manifest = _validate_runtime_source(
        runtime_source,
        allow_legacy_reporter_omission=allow_legacy_reporter_omission,
        source_sha=source_sha,
    )
    runtime_provider: dict[str, object] | None = None
    runtime_provider_source: Path | None = None
    if runtime_manifest.get("version") == 2:
        runtime_provider = _runtime_provider_payload(
            app_dir, expected_manifest=runtime_manifest,
        )
    elif runtime_manifest.get("version") == 3:
        runtime_provider, runtime_provider_source = _runtime_provider_plan(
            app_dir,
            candidate_source_sha=source_sha,
            expected_manifest=runtime_manifest,
        )
        if runtime_provider_source is not None:
            _require_provider_copy_capacity(
                runtime_provider_source, runtime_source, runtime_manifest,
            )
    _set_preflight_diagnostic_stage("runtime_preflight_tool_inventory")
    for relative in TOOL_FILES:
        _regular(source_platform / "tools" / relative)
    _set_preflight_diagnostic_stage("runtime_preflight_source_trees")
    for relative in SOURCE_TREES:
        _validate_source_tree(source_platform, relative)
    _set_preflight_diagnostic_stage("runtime_preflight_source_apparmor")
    for relative in SOURCE_FILES:
        _regular(source_platform / relative)
    return runtime_manifest, runtime_provider, runtime_provider_source


def _copy_typed_engine_provider(
    source_root: Path,
    suite_root: Path,
    destination: Path,
    *,
    engine_files: dict[str, str],
    engine_links: dict[str, str],
    package_lock_sha256: str,
) -> dict[str, str]:
    """Copy exact regular engine files and recreate only declared archive aliases."""

    _validate_engine_links(engine_files, engine_links)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    for relative, expected_digest in sorted(engine_files.items()):
        source = source_root / relative
        target = destination / relative
        _require_provider_write_floor(destination, _regular(
            source,
            allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix(),
        ).st_size)
        digest = _copy_regular(
            source,
            target,
            executable=bool(_metadata(source).st_mode & 0o111),
            allow_sandbox=relative == RUNTIME_SANDBOX_RELATIVE.as_posix(),
        )
        if digest != expected_digest:
            raise InstallerError("legacy provider changed while rebuilding browser aliases")
    for relative, target_text in sorted(engine_links.items()):
        target = destination / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.path.lexists(target):
            raise InstallerError("typed provider alias would overwrite an engine file")
        target.symlink_to(target_text)
        os.chown(target, 0, 0, follow_symlinks=False)
    lock_source = suite_root / "web/package-lock.json"
    lock_target = destination / "web/package-lock.json"
    _require_provider_write_floor(destination, _regular(lock_source).st_size)
    if _copy_regular(lock_source, lock_target, executable=False) != package_lock_sha256:
        raise InstallerError("candidate package lock changed while building typed provider")
    _normalize_tree(
        destination,
        sandbox_relative=RUNTIME_SANDBOX_RELATIVE,
        allowed_links={relative: target for relative, target in engine_links.items()},
    )
    actual_files = _runtime_file_map(
        destination,
        prefixes=("node/", "browsers/", "web/node_modules/"),
        links=engine_links,
    )
    if actual_files != engine_files:
        raise InstallerError("rebuilt typed provider differs from candidate engine map")
    _require_provider_write_floor(destination)
    provider_files = {
        f"provider-runtime/{relative}": digest
        for relative, digest in engine_files.items()
    }
    provider_files["provider-runtime/web/package-lock.json"] = package_lock_sha256
    return provider_files


def _normalize_tree(
    root: Path,
    *,
    sandbox_relative: PurePosixPath = CHROMIUM_SANDBOX_RELATIVE,
    allowed_links: dict[str, str] | None = None,
) -> None:
    declared_links = allowed_links or {}
    seen_links: set[str] = set()
    for path in sorted(root.rglob("*"), reverse=True):
        metadata = _metadata(path)
        if stat.S_ISLNK(metadata.st_mode):
            relative = path.relative_to(root).as_posix()
            if (
                relative not in declared_links
                or os.readlink(path) != declared_links[relative]
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or metadata.st_nlink != 1
                or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            ):
                raise InstallerError("trusted live-QA tree contains an undeclared symlink")
            os.chown(path, 0, 0, follow_symlinks=False)
            seen_links.add(relative)
        elif stat.S_ISDIR(metadata.st_mode):
            os.chown(path, 0, 0, follow_symlinks=False)
            os.chmod(path, 0o555, follow_symlinks=False)
        elif stat.S_ISREG(metadata.st_mode):
            os.chown(path, 0, 0, follow_symlinks=False)
            # Chromium's SUID sandbox is the only executable allowed to retain
            # set-id authority.  Its digest is checked by the runtime manifest.
            if (
                PurePosixPath(path.relative_to(root).as_posix())
                in {
                    sandbox_relative,
                    PurePosixPath("provider-runtime") / RUNTIME_SANDBOX_RELATIVE,
                }
            ):
                os.chmod(path, 0o4755, follow_symlinks=False)
            else:
                os.chmod(path, 0o555 if metadata.st_mode & 0o111 else 0o444, follow_symlinks=False)
        else:
            raise InstallerError("trusted live-QA tree contains a special file")
    if seen_links != set(declared_links):
        raise InstallerError("trusted live-QA tree aliases do not match manifest")
    os.chown(root, 0, 0)
    os.chmod(root, 0o555)


def _write_manifest(path: Path, payload: dict[str, object], *, mode: int = 0o444) -> None:
    raw = (json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(raw) > MAX_ACTIVE_MANIFEST_BYTES:
        raise InstallerError("trusted live-QA manifest exceeds its bound")
    temporary = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise InstallerError("trusted live-QA manifest could not be written")
            view = view[written:]
        os.fchmod(descriptor, mode)
        os.fchown(descriptor, 0, 0)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _read_manifest() -> dict[str, object]:
    _trusted_chain(TRUSTED_ROOT)
    metadata = _regular(
        ACTIVE_MANIFEST,
        mode=0o444,
        maximum=MAX_ACTIVE_MANIFEST_BYTES,
    )
    try:
        payload = json.loads(
            _read_bounded_regular(
                ACTIVE_MANIFEST,
                metadata=metadata,
                maximum=MAX_ACTIVE_MANIFEST_BYTES,
                mode=0o444,
            ).decode("ascii"),
            object_pairs_hook=_strict_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallerError("trusted live-QA manifest is invalid") from exc
    expected = {"version", "source_sha", "release_slug", "payload", "payload_tree_sha256", "files"}
    if (
        not isinstance(payload, dict)
        or set(payload) != expected
        or payload.get("version") != 1
        or not isinstance(payload.get("source_sha"), str)
        or SHA_PATTERN.fullmatch(payload["source_sha"]) is None
        or not isinstance(payload.get("release_slug"), str)
        or SLUG_PATTERN.fullmatch(payload["release_slug"]) is None
        or payload.get("payload") != str(PAYLOAD_ROOT / payload["source_sha"])
        or not isinstance(payload.get("payload_tree_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", payload["payload_tree_sha256"])
        or not isinstance(payload.get("files"), dict)
    ):
        raise InstallerError("trusted live-QA manifest schema is invalid")
    files = payload["files"]
    if any(
        not isinstance(relative, str)
        or not relative
        or relative.startswith("/")
        or "\\" in relative
        or any(component in {"", ".", ".."} for component in relative.split("/"))
        or not isinstance(file_digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", file_digest)
        for relative, file_digest in files.items()
    ):
        raise InstallerError("trusted live-QA manifest file map is invalid")
    _validate_active_pointer(str(payload["source_sha"]))
    return payload


def _write_active_pointer(target: Path) -> None:
    if target.parent != PAYLOAD_ROOT or PAYLOAD_PATTERN.fullmatch(target.name) is None:
        raise InstallerError("trusted live-QA active generation is invalid")
    _directory(target, mode=0o555)
    temporary = TRUSTED_ROOT / f".active.{uuid4().hex}.tmp"
    try:
        # The pointer lives beside ``releases``.  Store the exact relative
        # generation path so both readlink consumers and resolved-path
        # validators agree on the active payload identity.
        pointer_target = f"{PAYLOAD_ROOT.name}/{target.name}"
        os.symlink(pointer_target, temporary)
        metadata = temporary.lstat()
        if metadata.st_uid != 0 or metadata.st_gid != 0 or metadata.st_nlink != 1:
            raise InstallerError("trusted live-QA active pointer metadata is unsafe")
        os.replace(temporary, ACTIVE_POINTER)
        _fsync_directory(TRUSTED_ROOT)
    finally:
        if os.path.lexists(temporary):
            os.unlink(temporary)


def _validate_active_pointer(source_sha: str) -> None:
    try:
        metadata = ACTIVE_POINTER.lstat()
        pointer_target = os.readlink(ACTIVE_POINTER)
        resolved = ACTIVE_POINTER.resolve(strict=True)
    except OSError as exc:
        raise InstallerError("trusted live-QA active generation pointer is unavailable") from exc
    if (
        not stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or pointer_target != f"{PAYLOAD_ROOT.name}/{source_sha}"
        or resolved != PAYLOAD_ROOT / source_sha
    ):
        raise InstallerError("trusted live-QA active generation pointer is invalid")


def _payload_link_map(root: Path) -> dict[str, str]:
    """Read only the self-owned typed provider aliases allowed in a payload."""

    provider_path = root / "runtime-provider.json"
    if not os.path.lexists(provider_path):
        return {}
    metadata = _regular(
        provider_path,
        mode=0o444,
        maximum=MAX_RUNTIME_MANIFEST_BYTES,
    )
    try:
        provider = json.loads(
            _read_bounded_regular(
                provider_path,
                metadata=metadata,
                maximum=MAX_RUNTIME_MANIFEST_BYTES,
                mode=0o444,
            ).decode("ascii"),
            object_pairs_hook=_strict_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise InstallerError("trusted runtime provider manifest is invalid") from exc
    if not isinstance(provider, dict) or provider.get("version") != 2:
        return {}
    if (
        type(provider.get("version")) is not int
        or provider.get("source_sha") != root.name
        or not isinstance(provider.get("provider_sha"), str)
        or SHA_PATTERN.fullmatch(provider["provider_sha"]) is None
    ):
        raise InstallerError("typed runtime provider identity is invalid")
    if provider["provider_sha"] != root.name:
        return {}
    if not isinstance(provider.get("engine_files"), dict) or not isinstance(
        provider.get("engine_links"), dict
    ):
        raise InstallerError("self-owned typed runtime provider identity is invalid")
    links = provider["engine_links"]
    _validate_engine_links(provider["engine_files"], links)
    return {f"provider-runtime/{relative}": target for relative, target in links.items()}


def _validate_payload(
    payload: dict[str, object],
    *,
    app_dir: Path = APP_DIR,
    validate_provider: bool = True,
    allow_post_userqa_mailbox_helper_omission: bool = False,
    allow_legacy_release_validator_omission: bool = False,
    allow_legacy_runtime_reporter_omission: bool = False,
    allow_legacy_machine_lock_omission: bool = False,
) -> None:
    _set_preflight_diagnostic_stage("runtime_preflight_active_payload")
    source_sha = str(payload["source_sha"])
    root = Path(str(payload["payload"]))
    if root != PAYLOAD_ROOT / source_sha:
        raise InstallerError("trusted live-QA payload path is invalid")
    _directory(root, mode=0o555)
    allowed_links = _payload_link_map(root)
    _set_preflight_diagnostic_stage("runtime_preflight_active_payload")
    tree_digest, files = _tree_digest(root, allowed_links=allowed_links)
    if tree_digest != payload["payload_tree_sha256"] or files != payload["files"]:
        raise InstallerError("trusted live-QA payload digest does not match manifest")
    manifest_files = payload["files"]
    if not isinstance(manifest_files, dict):
        raise InstallerError("trusted live-QA manifest file map is invalid")
    release_validator_relative = "platform/tools/platform_validate_release_artifact.py"
    release_validator_in_manifest = release_validator_relative in manifest_files
    release_validator_in_trusted_root = os.path.lexists(RELEASE_VALIDATOR_PATH)
    if allow_legacy_release_validator_omission and (
        release_validator_in_manifest != release_validator_in_trusted_root
    ):
        raise InstallerError("trusted live-QA legacy validator state is inconsistent")
    legacy_validator_omission = (
        allow_legacy_release_validator_omission
        and not release_validator_in_manifest
        and not release_validator_in_trusted_root
    )
    required_files = {
        "platform/tools/platform_live_user_qa_trusted.sh",
        "platform/tools/platform_live_launch_trusted.sh",
        "platform/tools/platform_live_launch_supervisor.sh",
        "platform/tools/platform_live_user_qa_dispatch.py",
        "platform/tools/platform_workflow_remote_dispatch.py",
        "platform/tools/platform_workflow_input_guard.py",
        release_validator_relative,
        "platform/tools/platform_release_lock_exec.sh",
        "platform/tools/platform_release_lock.sh",
        "platform/tools/platform_live_browser_qa.sh",
        "platform/tools/platform_provision_live_csp_qa.sh",
        "platform/tools/platform_provision_live_csp_qa.py",
        "platform/tools/platform_install_live_qa_user.sh",
        "platform/tools/platform_live_qa_guard.py",
        "platform/tools/platform_live_qa_machine_lock.py",
        "platform/tools/platform_safe_env_exec.py",
        "platform/tools/platform_live_qa_mailbox_helper.py",
        "platform/deploy/apparmor/oldsparky-liveqa-chromium",
        "platform/tools/platform_cleanup_retained_orphan.py",
        "platform/tools/platform_recover_retained_report.py",
        "platform/tools/platform_cleanup_retained_matrix.py",
    }
    if legacy_validator_omission:
        required_files.remove(release_validator_relative)
    legacy_machine_lock_omission = (
        allow_legacy_machine_lock_omission
        and source_sha == LEGACY_MACHINE_LOCK_SOURCE_SHA
        and source_sha in _protected_shas(app_dir)
    )
    if legacy_machine_lock_omission:
        required_files.remove("platform/tools/platform_live_qa_machine_lock.py")
    if not required_files.issubset(manifest_files):
        raise InstallerError("trusted live-QA manifest is missing a required entrypoint")
    provider_path = root / "runtime-provider.json"
    if "runtime-provider.json" in manifest_files:
        _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
        provider_metadata = _regular(
            provider_path,
            mode=0o444,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        try:
            provider = json.loads(
                _read_bounded_regular(
                    provider_path,
                    metadata=provider_metadata,
                    maximum=MAX_RUNTIME_MANIFEST_BYTES,
                    mode=0o444,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InstallerError("trusted runtime provider manifest is invalid") from exc
        runtime_root = root / "runtime"
        legacy_runtime_reporter_omission = (
            allow_legacy_runtime_reporter_omission
            and source_sha == LEGACY_RUNTIME_REPORTER_SOURCE_SHA
        )
        runtime_manifest = _validate_runtime_source(
            runtime_root,
            allow_legacy_reporter_omission=legacy_runtime_reporter_omission,
            source_sha=source_sha,
            diagnostic_scope="active",
        )
        if not isinstance(provider, dict):
            raise InstallerError("trusted runtime provider identity does not match suite")
        _set_preflight_diagnostic_stage("runtime_preflight_provider_binding")
        provider_version = provider.get("version")
        provider_keys = (
            {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
                "engine_links",
            }
            if runtime_manifest.get("version") == 3
            else {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
            }
        )
        expected_provider_version = 2 if runtime_manifest.get("version") == 3 else 1
        provider_matches = (
            set(provider) == provider_keys
            and type(provider_version) is int
            and provider_version == expected_provider_version
            and provider.get("source_sha") == source_sha
            and isinstance(provider.get("provider_sha"), str)
            and SHA_PATTERN.fullmatch(provider["provider_sha"]) is not None
            and provider.get("engine_tree_sha256") == runtime_manifest.get("engine_tree_sha256")
            and provider.get("node_version") == runtime_manifest.get("node_version")
            and provider.get("package_lock_sha256") == runtime_manifest.get("package_lock_sha256")
            and provider.get("engine_files") == runtime_manifest.get("engine_files")
            and (
                provider.get("engine_links") == runtime_manifest.get("engine_links")
                if expected_provider_version == 2
                else True
            )
        )
        if not provider_matches:
            raise InstallerError("trusted runtime provider identity does not match suite")
        provider_sha = str(provider["provider_sha"])
        _set_preflight_diagnostic_stage("runtime_preflight_provider_protection")
        if provider_sha not in _protected_shas(app_dir):
            raise InstallerError("trusted runtime provider is outside protected release closure")
        if validate_provider:
            _set_preflight_diagnostic_stage("runtime_preflight_provider_tree")
            _validate_engine_root(
                PAYLOAD_ROOT
                / provider_sha
                / ("provider-runtime" if expected_provider_version == 2 else "runtime"),
                expected_files=runtime_manifest["engine_files"],
                engine_sha256=str(runtime_manifest["engine_tree_sha256"]),
                node_version=str(runtime_manifest["node_version"]),
                package_lock_sha256=str(runtime_manifest["package_lock_sha256"]),
                expected_links=(
                    runtime_manifest["engine_links"]
                    if expected_provider_version == 2
                    else None
                ),
            )
    required_entrypoints = (
        (HELPER_PATH, 0o755, "platform/tools/platform_live_user_qa_trusted.sh"),
        (LAUNCH_HELPER_PATH, 0o755, "platform/tools/platform_live_launch_trusted.sh"),
        (DISPATCHER_PATH, 0o500, "platform/tools/platform_live_user_qa_dispatch.py"),
        (REMOTE_DISPATCHER_PATH, 0o555, "platform/tools/platform_workflow_remote_dispatch.py"),
        (
            root / "platform/tools/platform_validate_release_artifact.py",
            0o555,
            "platform/tools/platform_validate_release_artifact.py",
        ),
        (
            RELEASE_VALIDATOR_PATH,
            0o555,
            "platform/tools/platform_validate_release_artifact.py",
        ),
        (REMOTE_INPUT_GUARD_PATH, 0o555, "platform/tools/platform_workflow_input_guard.py"),
        (RELEASE_LOCK_EXEC_PATH, 0o555, "platform/tools/platform_release_lock_exec.sh"),
        (RELEASE_LOCK_HELPER_PATH, 0o444, "platform/tools/platform_release_lock.sh"),
        (MAILBOX_HELPER_PATH, 0o500, "platform/tools/platform_live_qa_mailbox_helper.py"),
    )
    for path, mode, relative in required_entrypoints:
        if legacy_validator_omission and relative == release_validator_relative:
            continue
        if (
            allow_post_userqa_mailbox_helper_omission
            and path == MAILBOX_HELPER_PATH
            and _directory(TRUSTED_ROOT, mode=0o700)
            and _path_is_truly_absent(path)
            and _path_is_truly_absent(CSP_LIVE_QA_BUNDLE_PATH)
        ):
            # Successful post-UserQA cleanup removes the trusted-root copy,
            # while this immutable payload remains its source of truth.
            # The next candidate install recreates the fixed entrypoint from
            # its source-bound payload. Present-but-invalid files and an
            # extant bundle never use this omission.
            continue
        metadata = _regular(path, mode=mode)
        if metadata.st_nlink != 1:
            raise InstallerError("trusted live-QA entrypoint is hard-linked")
        if _digest_regular(path) != manifest_files.get(relative):
            raise InstallerError("trusted live-QA entrypoint is not bound to payload")


def _path_is_truly_absent(path: Path) -> bool:
    """Return true only for ENOENT; dangling links and access errors fail closed."""

    try:
        path.lstat()
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return True
        raise
    return False


def _cleanup_temporary_files() -> int:
    """Remove only installer-owned atomic-rename leftovers."""

    if not os.path.lexists(TRUSTED_ROOT):
        return 0
    _directory(TRUSTED_ROOT, mode=0o700)
    removed = 0
    for entry in TRUSTED_ROOT.iterdir():
        if not (
            ENTRYPOINT_TEMP_PATTERN.fullmatch(entry.name)
            or MANIFEST_TEMP_PATTERN.fullmatch(entry.name)
            or POINTER_TEMP_PATTERN.fullmatch(entry.name)
        ):
            continue
        if POINTER_TEMP_PATTERN.fullmatch(entry.name):
            metadata = _metadata(entry)
            if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0:
                raise InstallerError("interrupted trusted live-QA pointer is unsafe")
        else:
            _regular(entry, maximum=MAX_ACTIVE_MANIFEST_BYTES)
        os.unlink(entry)
        removed += 1
    if removed:
        _fsync_directory(TRUSTED_ROOT)
    return removed


def _cleanup_staging(*, apply: bool) -> int:
    if not PAYLOAD_ROOT.exists():
        return 0
    _directory(PAYLOAD_ROOT)
    stages = [entry for entry in PAYLOAD_ROOT.iterdir() if STAGE_PATTERN.fullmatch(entry.name)]
    if len(stages) > 8:
        raise InstallerError("too many interrupted trusted live-QA installs")
    if not apply:
        return len(stages)
    for stage in stages:
        _directory(stage)
        source_match = re.fullmatch(r"\.([0-9a-f]{40})\.install-[0-9a-f]{32}", stage.name)
        if source_match is None:
            raise InstallerError("interrupted trusted live-QA stage name is invalid")
        allowed_links: dict[str, str] = {}
        provider_file = stage / "runtime-provider.json"
        if os.path.lexists(provider_file):
            metadata = _regular(
                provider_file,
                mode=0o444,
                maximum=MAX_RUNTIME_MANIFEST_BYTES,
            )
            try:
                provider = json.loads(
                    _read_bounded_regular(
                        provider_file,
                        metadata=metadata,
                        maximum=MAX_RUNTIME_MANIFEST_BYTES,
                        mode=0o444,
                    ).decode("ascii"),
                    object_pairs_hook=_strict_object,
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise InstallerError("interrupted stage provider manifest is invalid") from exc
            if not isinstance(provider, dict):
                raise InstallerError("interrupted stage provider manifest is invalid")
            if provider.get("version") == 2:
                if (
                    type(provider.get("version")) is not int
                    or provider.get("source_sha") != source_match.group(1)
                    or not isinstance(provider.get("provider_sha"), str)
                    or SHA_PATTERN.fullmatch(provider["provider_sha"]) is None
                    or not isinstance(provider.get("engine_files"), dict)
                    or not isinstance(provider.get("engine_links"), dict)
                ):
                    raise InstallerError("interrupted typed stage identity is invalid")
                _validate_engine_links(provider["engine_files"], provider["engine_links"])
                if provider["provider_sha"] == source_match.group(1):
                    allowed_links = {
                        f"provider-runtime/{relative}": target
                        for relative, target in provider["engine_links"].items()
                    }
        for path in stage.rglob("*"):
            metadata = _metadata(path)
            if metadata.st_uid != 0 or metadata.st_gid != 0:
                raise InstallerError("interrupted trusted live-QA install is unsafe")
            if stat.S_ISLNK(metadata.st_mode):
                relative = path.relative_to(stage).as_posix()
                if (
                    relative not in allowed_links
                    or os.readlink(path) != allowed_links[relative]
                    or metadata.st_nlink != 1
                    or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                ):
                    raise InstallerError("interrupted trusted live-QA install has an unsafe alias")
            elif stat.S_ISDIR(metadata.st_mode):
                if metadata.st_nlink < 2:
                    raise InstallerError("interrupted trusted live-QA directory link count is unsafe")
                os.chmod(path, 0o700)
            elif stat.S_ISREG(metadata.st_mode):
                if metadata.st_nlink != 1:
                    raise InstallerError("interrupted trusted live-QA file link count is unsafe")
                os.chmod(path, 0o600)
            else:
                raise InstallerError("interrupted trusted live-QA install contains a special file")
        shutil.rmtree(stage)
    _fsync_directory(PAYLOAD_ROOT)
    return len(stages)


def _protected_shas(app_dir: Path) -> set[str]:
    values: set[str] = set()
    for pointer_name in ("current", "previous"):
        pointer = app_dir / pointer_name
        if not os.path.lexists(pointer):
            continue
        _metadata(pointer)
        try:
            _release, source_sha, _slug = _safe_release(app_dir, pointer.resolve(strict=True))
        except (OSError, InstallerError):
            raise InstallerError("release pointer cannot protect live-QA payload")
        values.add(source_sha)
    if os.path.lexists(ACTIVE_POINTER):
        metadata = _metadata(ACTIVE_POINTER)
        if not stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0:
            raise InstallerError("active live-QA generation pointer is unsafe")
        try:
            pointer_target = os.readlink(ACTIVE_POINTER)
            target = ACTIVE_POINTER.resolve(strict=True)
        except OSError as exc:
            raise InstallerError("active live-QA generation pointer is unavailable") from exc
        if (
            target.parent != PAYLOAD_ROOT
            or PAYLOAD_PATTERN.fullmatch(target.name) is None
            or pointer_target != f"{PAYLOAD_ROOT.name}/{target.name}"
        ):
            raise InstallerError("active live-QA generation pointer is invalid")
        values.add(target.name)
    pending = list(values)
    visited: set[str] = set()
    while pending:
        owner_sha = pending.pop()
        if owner_sha in visited:
            continue
        visited.add(owner_sha)
        owner_root = PAYLOAD_ROOT / owner_sha
        if not os.path.lexists(owner_root):
            continue
        _directory(owner_root, mode=0o555)
        reference_path = owner_root / "runtime-provider.json"
        if not os.path.lexists(reference_path):
            continue
        metadata = _regular(
            reference_path,
            mode=0o444,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        try:
            provider = json.loads(
                _read_bounded_regular(
                    reference_path,
                    metadata=metadata,
                    maximum=MAX_RUNTIME_MANIFEST_BYTES,
                    mode=0o444,
                ).decode("ascii"),
                object_pairs_hook=_strict_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InstallerError("protected runtime provider manifest is invalid") from exc
        if not isinstance(provider, dict):
            raise InstallerError("protected runtime provider identity is invalid")
        provider_version = provider.get("version")
        provider_keys = (
            {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
                "engine_links",
            }
            if provider_version == 2 and type(provider_version) is int
            else {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
            }
        )
        if (
            set(provider) != provider_keys
            or type(provider_version) is not int
            or provider_version not in {1, 2}
            or provider.get("source_sha") != owner_sha
            or not isinstance(provider.get("provider_sha"), str)
            or SHA_PATTERN.fullmatch(provider["provider_sha"]) is None
            or not isinstance(provider.get("engine_tree_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", provider["engine_tree_sha256"]) is None
            or provider.get("node_version") != "26.3.1"
            or not isinstance(provider.get("package_lock_sha256"), str)
            or re.fullmatch(r"[0-9a-f]{64}", provider["package_lock_sha256"]) is None
            or not isinstance(provider.get("engine_files"), dict)
            or (
                provider_version == 2
                and not isinstance(provider.get("engine_links"), dict)
            )
        ):
            raise InstallerError("protected runtime provider identity is invalid")
        if provider_version == 2:
            _validate_engine_links(provider["engine_files"], provider["engine_links"])
        provider_sha = str(provider["provider_sha"])
        if provider_sha not in values:
            values.add(provider_sha)
            pending.append(provider_sha)
    return values


def _provider_recovery_snapshot(
    app_dir: Path,
    *,
    source_sha: str,
    runtime_manifest: dict[str, object],
) -> tuple[object, ...]:
    """Bind three logical protected references and their distinct owners."""

    _directory(PAYLOAD_ROOT, mode=0o755)
    pointers: list[tuple[object, ...]] = []
    owners: set[str] = set()
    logical_roles = 0
    for pointer_name in ("current", "previous"):
        pointer = app_dir / pointer_name
        try:
            metadata = pointer.lstat()
        except FileNotFoundError:
            pointers.append((pointer_name, "missing"))
            continue
        if (
            not stat.S_ISLNK(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_nlink != 1
        ):
            raise InstallerError("provider recovery release pointer is not a symlink")
        target = pointer.resolve(strict=True)
        _release, owner_sha, _slug = _safe_release(app_dir, target)
        release_metadata = _directory(target)
        release_file = target / "RELEASE.json"
        release_file_metadata = _regular(
            release_file,
            maximum=MAX_RELEASE_JSON_BYTES,
        )
        pointers.append(
            (
                pointer_name,
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_uid,
                metadata.st_gid,
                stat.S_IMODE(metadata.st_mode),
                os.readlink(pointer),
                owner_sha,
                release_metadata.st_dev,
                release_metadata.st_ino,
                release_file_metadata.st_dev,
                release_file_metadata.st_ino,
                release_file_metadata.st_uid,
                release_file_metadata.st_gid,
                stat.S_IMODE(release_file_metadata.st_mode),
                release_file_metadata.st_nlink,
                release_file_metadata.st_size,
                _digest_regular(release_file),
            )
        )
        owners.add(owner_sha)
        logical_roles += 1

    active_pointer = ACTIVE_POINTER
    try:
        active_metadata = active_pointer.lstat()
    except FileNotFoundError:
        pointers.append(("active", "missing"))
    else:
        if (
            not stat.S_ISLNK(active_metadata.st_mode)
            or active_metadata.st_uid != 0
            or active_metadata.st_gid != 0
            or active_metadata.st_nlink != 1
        ):
            raise InstallerError("provider recovery active pointer is unsafe")
        active_link = os.readlink(active_pointer)
        active_target = active_pointer.resolve(strict=True)
        if (
            active_target.parent != PAYLOAD_ROOT
            or PAYLOAD_PATTERN.fullmatch(active_target.name) is None
            or active_link != f"{PAYLOAD_ROOT.name}/{active_target.name}"
        ):
            raise InstallerError("provider recovery active pointer is invalid")
        active_target_metadata = _directory(active_target, mode=0o555)
        if active_target_metadata.st_nlink < 2:
            raise InstallerError("provider recovery active directory link count is unsafe")
        pointers.append(
            (
                "active",
                active_metadata.st_dev,
                active_metadata.st_ino,
                active_metadata.st_uid,
                active_metadata.st_gid,
                stat.S_IMODE(active_metadata.st_mode),
                active_link,
                active_target.name,
                active_target_metadata.st_dev,
                active_target_metadata.st_ino,
                active_target_metadata.st_uid,
                active_target_metadata.st_gid,
                stat.S_IMODE(active_target_metadata.st_mode),
                "nlink>=2",
            )
        )
        owners.add(active_target.name)
        logical_roles += 1

    if logical_roles != 3:
        raise InstallerError("provider recovery requires all three logical references")
    provider_snapshots: list[tuple[object, ...]] = []
    expected_engine_fields = (
        runtime_manifest.get("engine_tree_sha256"),
        runtime_manifest.get("node_version"),
        runtime_manifest.get("package_lock_sha256"),
        runtime_manifest.get("engine_files"),
    )
    for owner_sha in sorted(owners):
        owner_root = PAYLOAD_ROOT / owner_sha
        owner_root_metadata = _directory(owner_root, mode=0o555)
        if owner_root_metadata.st_nlink < 2:
            raise InstallerError("protected provider directory link count is unsafe")
        provider_path = owner_root / "runtime-provider.json"
        metadata = _regular(
            provider_path,
            mode=0o444,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
        )
        raw = _read_bounded_regular(
            provider_path,
            metadata=metadata,
            maximum=MAX_RUNTIME_MANIFEST_BYTES,
            mode=0o444,
        )
        try:
            record = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object)
        except (UnicodeError, json.JSONDecodeError, InstallerError) as exc:
            raise InstallerError("protected provider recovery reference is invalid") from exc
        if (
            not isinstance(record, dict)
            or set(record)
            != {
                "version",
                "source_sha",
                "provider_sha",
                "engine_tree_sha256",
                "node_version",
                "package_lock_sha256",
                "engine_files",
            }
            or record.get("version") != 1
            or record.get("source_sha") != owner_sha
            or record.get("provider_sha") != source_sha
            or (
                record.get("engine_tree_sha256"),
                record.get("node_version"),
                record.get("package_lock_sha256"),
                record.get("engine_files"),
            )
            != expected_engine_fields
        ):
            raise InstallerError("protected provider recovery reference does not match artifact")
        provider_snapshots.append(
            (
                owner_sha,
                owner_root_metadata.st_dev,
                owner_root_metadata.st_ino,
                owner_root_metadata.st_uid,
                owner_root_metadata.st_gid,
                stat.S_IMODE(owner_root_metadata.st_mode),
                "nlink>=2",
                metadata.st_dev,
                metadata.st_ino,
                metadata.st_uid,
                metadata.st_gid,
                stat.S_IMODE(metadata.st_mode),
                metadata.st_nlink,
                metadata.st_size,
                hashlib.sha256(raw).hexdigest(),
            )
        )
    # The existing active-generation contract requires a valid manifest whose
    # source SHA agrees with the active pointer. A missing or malformed file
    # cannot be treated as a stable recovery reference snapshot.
    active_manifest = _read_manifest()
    active_manifest_metadata = _regular(
        ACTIVE_MANIFEST,
        mode=0o444,
        maximum=MAX_ACTIVE_MANIFEST_BYTES,
    )
    active_manifest_raw = _read_bounded_regular(
        ACTIVE_MANIFEST,
        metadata=active_manifest_metadata,
        maximum=MAX_ACTIVE_MANIFEST_BYTES,
        mode=0o444,
    )
    try:
        captured_active_manifest = json.loads(
            active_manifest_raw.decode("ascii"),
            object_pairs_hook=_strict_object,
        )
    except (UnicodeError, json.JSONDecodeError, InstallerError) as exc:
        raise InstallerError("provider recovery active manifest is invalid") from exc
    active_link = os.readlink(ACTIVE_POINTER)
    if (
        captured_active_manifest != active_manifest
        or not isinstance(active_manifest.get("source_sha"), str)
        or active_link != f"{PAYLOAD_ROOT.name}/{active_manifest['source_sha']}"
    ):
        raise InstallerError("provider recovery active manifest does not match its pointer")
    active_manifest_after_metadata = _regular(
        ACTIVE_MANIFEST,
        mode=0o444,
        maximum=MAX_ACTIVE_MANIFEST_BYTES,
    )
    active_manifest_after_raw = _read_bounded_regular(
        ACTIVE_MANIFEST,
        metadata=active_manifest_after_metadata,
        maximum=MAX_ACTIVE_MANIFEST_BYTES,
        mode=0o444,
    )
    if (
        _file_fingerprint(active_manifest_after_metadata)
        != _file_fingerprint(active_manifest_metadata)
        or active_manifest_after_raw != active_manifest_raw
    ):
        raise InstallerError("provider recovery active manifest changed during snapshot")
    active_manifest_snapshot: tuple[object, ...] = (
        active_manifest_metadata.st_dev,
        active_manifest_metadata.st_ino,
        active_manifest_metadata.st_uid,
        active_manifest_metadata.st_gid,
        active_manifest_metadata.st_nlink,
        active_manifest_metadata.st_size,
        hashlib.sha256(active_manifest_raw).hexdigest(),
        active_manifest["source_sha"],
        active_manifest["release_slug"],
        active_manifest["payload"],
        active_manifest["payload_tree_sha256"],
    )
    return tuple(pointers), tuple(provider_snapshots), active_manifest_snapshot


def _provider_recovery_failure(exc: BaseException) -> None:
    """Emit a closed diagnostic without exception text, paths, or locals."""

    module_path = Path(__file__).resolve()
    source_frame = None
    traceback = exc.__traceback__
    while traceback is not None:
        try:
            frame_path = Path(traceback.tb_frame.f_code.co_filename).resolve()
        except (OSError, RuntimeError):
            frame_path = None
        if frame_path == module_path:
            source_frame = traceback
        traceback = traceback.tb_next
    function = source_frame.tb_frame.f_code.co_name if source_frame is not None else "unknown"
    line = source_frame.tb_lineno if source_frame is not None else 0
    print(
        "LIVE_QA_RUNTIME_PROVIDER_RECOVERY status=failed "
        f"phase=provider_recovery error={type(exc).__name__} "
        f"function={function} line={line}",
        file=sys.stderr,
    )


def recover_provider(app_dir: Path, runtime_source: Path) -> dict[str, object]:
    """Restore only the missing engine provider referenced by three protected consumers."""

    if app_dir != APP_DIR:
        raise InstallerError("provider recovery is restricted to the production application directory")
    _require_release_lock()
    source_sha = PROVIDER_RECOVERY_SOURCE_SHA
    if not runtime_source.is_absolute() or Path(os.path.abspath(runtime_source)) != runtime_source:
        raise InstallerError("provider recovery source path is not canonical")
    runtime_manifest_path = runtime_source / RUNTIME_MANIFEST_RELATIVE
    runtime_manifest_metadata = _regular(
        runtime_manifest_path,
        mode=0o444,
        maximum=MAX_RUNTIME_MANIFEST_BYTES,
    )
    runtime_manifest_raw = _read_bounded_regular(
        runtime_manifest_path,
        metadata=runtime_manifest_metadata,
        maximum=MAX_RUNTIME_MANIFEST_BYTES,
        mode=0o444,
    )
    if hashlib.sha256(runtime_manifest_raw).hexdigest() != PROVIDER_RECOVERY_RUNTIME_MANIFEST_SHA256:
        raise InstallerError("provider recovery manifest is not bound to the attested artifact")
    if runtime_manifest_metadata.st_nlink != 1:
        raise InstallerError("provider recovery manifest link count is unsafe")
    runtime_manifest = _validate_runtime_source(
        runtime_source,
        allow_attested_provider_recovery=True,
        source_sha=source_sha,
    )
    if _digest_regular(runtime_manifest_path) != PROVIDER_RECOVERY_RUNTIME_MANIFEST_SHA256:
        raise InstallerError("provider recovery manifest changed during source validation")
    if runtime_manifest.get("version") != 1:
        raise InstallerError("provider recovery requires a full version-1 runtime artifact")
    source_files = runtime_manifest.get("files")
    if not isinstance(source_files, dict):
        raise InstallerError("provider recovery artifact file map is invalid")
    engine_files = {
        relative: digest
        for relative, digest in source_files.items()
        if relative == "node/bin/node"
        or relative.startswith(("browsers/", "web/node_modules/"))
    }
    if not engine_files:
        raise InstallerError("provider recovery artifact engine map is invalid")
    lock_sha = str(runtime_manifest["package_lock_sha256"])
    engine_sha = _engine_digest(
        engine_files,
        node_version=str(runtime_manifest["node_version"]),
        package_lock_sha256=lock_sha,
    )
    before = _provider_recovery_snapshot(
        app_dir,
        source_sha=source_sha,
        runtime_manifest={
            "engine_tree_sha256": engine_sha,
            "node_version": runtime_manifest["node_version"],
            "package_lock_sha256": lock_sha,
            "engine_files": engine_files,
        },
    )
    target = PAYLOAD_ROOT / source_sha
    if os.path.lexists(target):
        _directory(target, mode=0o555)
        if {entry.name for entry in target.iterdir()} != {"runtime"}:
            raise InstallerError("existing provider recovery target has unexpected members")
        _validate_engine_root(
            target / "runtime",
            expected_files=engine_files,
            engine_sha256=engine_sha,
            node_version=str(runtime_manifest["node_version"]),
            package_lock_sha256=lock_sha,
        )
        if before != _provider_recovery_snapshot(
            app_dir,
            source_sha=source_sha,
            runtime_manifest={
                "engine_tree_sha256": engine_sha,
                "node_version": runtime_manifest["node_version"],
                "package_lock_sha256": lock_sha,
                "engine_files": engine_files,
            },
        ):
            raise InstallerError("provider recovery references changed during verification")
        return {"status": "already-valid", "source_sha": source_sha, "engine_tree_sha256": engine_sha}

    _directory(PAYLOAD_ROOT, mode=0o755)
    stage = PAYLOAD_ROOT / f".{source_sha}.install-{uuid4().hex}"
    stage.mkdir(mode=0o700)
    try:
        staged_source = stage / "liveqa-runtime"
        _copy_tree(runtime_source, staged_source, allow_sandbox=True)
        _normalize_tree(staged_source, sandbox_relative=RUNTIME_SANDBOX_RELATIVE)
        staged_manifest = _validate_runtime_source(
            staged_source,
            allow_attested_provider_recovery=True,
            source_sha=source_sha,
        )
        if (
            staged_manifest != runtime_manifest
            or _digest_regular(staged_source / RUNTIME_MANIFEST_RELATIVE)
            != PROVIDER_RECOVERY_RUNTIME_MANIFEST_SHA256
        ):
            raise InstallerError("provider recovery staged source differs from attested artifact")
        os.rename(staged_source, stage / "runtime")
        _normalize_tree(stage)
        for directory in [stage, *sorted((path for path in stage.rglob("*") if path.is_dir()), reverse=True)]:
            _fsync_directory(directory)
        _validate_engine_root(
            stage / "runtime",
            expected_files=engine_files,
            engine_sha256=engine_sha,
            node_version=str(runtime_manifest["node_version"]),
            package_lock_sha256=lock_sha,
        )
        if before != _provider_recovery_snapshot(
            app_dir,
            source_sha=source_sha,
            runtime_manifest={
                "engine_tree_sha256": engine_sha,
                "node_version": runtime_manifest["node_version"],
                "package_lock_sha256": lock_sha,
                "engine_files": engine_files,
            },
        ):
            raise InstallerError("provider recovery references changed before publish")
        if os.path.lexists(target):
            raise InstallerError("provider recovery target appeared before publish")
        os.rename(stage, target)
        _fsync_directory(PAYLOAD_ROOT)
        _validate_engine_root(
            target / "runtime",
            expected_files=engine_files,
            engine_sha256=engine_sha,
            node_version=str(runtime_manifest["node_version"]),
            package_lock_sha256=lock_sha,
        )
        if before != _provider_recovery_snapshot(
            app_dir,
            source_sha=source_sha,
            runtime_manifest={
                "engine_tree_sha256": engine_sha,
                "node_version": runtime_manifest["node_version"],
                "package_lock_sha256": lock_sha,
                "engine_files": engine_files,
            },
        ):
            raise InstallerError("provider recovery references changed after publish")
        return {"status": "published", "source_sha": source_sha, "engine_tree_sha256": engine_sha}
    except BaseException:
        # Once renamed, the target is now referenced and must be retained for
        # inspection. Only the still-private transaction stage is removable.
        if stage.exists() and not stage.is_symlink():
            for path in [stage, *stage.rglob("*")]:
                if path.is_dir() and not path.is_symlink():
                    os.chmod(path, 0o700)
                elif not path.is_symlink():
                    os.chmod(path, 0o600)
            shutil.rmtree(stage)
        raise


def _retention(app_dir: Path, *, apply: bool) -> int:
    if not PAYLOAD_ROOT.exists():
        return 0
    _directory(PAYLOAD_ROOT)
    protected = _protected_shas(app_dir)
    entries: list[Path] = []
    for entry in PAYLOAD_ROOT.iterdir():
        if STAGE_PATTERN.fullmatch(entry.name):
            continue
        if PAYLOAD_PATTERN.fullmatch(entry.name) is None:
            raise InstallerError("unexpected trusted live-QA payload entry")
        _directory(entry, mode=0o555)
        entries.append(entry)
    unprotected = sorted(
        (entry for entry in entries if entry.name not in protected),
        key=lambda item: (item.stat().st_mtime_ns, item.name),
        reverse=True,
    )
    candidates = unprotected[MAX_ADDITIONAL_PAYLOADS:]
    if not apply:
        return len(candidates)
    for entry in candidates:
        _directory(entry, mode=0o555)
        allowed_links = _payload_link_map(entry)
        for path in [entry, *entry.rglob("*")]:
            metadata = _metadata(path)
            if metadata.st_uid != 0 or metadata.st_gid != 0:
                raise InstallerError("trusted live-QA retention target is unsafe")
            if stat.S_ISLNK(metadata.st_mode):
                relative = path.relative_to(entry).as_posix()
                if (
                    relative not in allowed_links
                    or os.readlink(path) != allowed_links[relative]
                    or metadata.st_nlink != 1
                    or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                ):
                    raise InstallerError("trusted live-QA retention target has an unsafe alias")
            elif stat.S_ISDIR(metadata.st_mode):
                if metadata.st_nlink < 2:
                    raise InstallerError("trusted live-QA retention directory link count is unsafe")
                os.chmod(path, 0o700)
            elif stat.S_ISREG(metadata.st_mode):
                if metadata.st_nlink != 1:
                    raise InstallerError("trusted live-QA retention file link count is unsafe")
                os.chmod(path, 0o600)
            else:
                raise InstallerError("trusted live-QA retention target contains a special file")
        shutil.rmtree(entry)
    _fsync_directory(PAYLOAD_ROOT)
    return len(candidates)


def _rollback_transaction_record(
    app_dir: Path,
    transaction_state: Path,
) -> tuple[dict[str, object], Path]:
    """Read the canonical, identity-validated release transaction receipt."""
    if transaction_state != app_dir / "shared" / ".release-operation.json":
        raise InstallerError("rollback runtime transaction path is invalid")
    _regular(transaction_state, mode=0o600, maximum=MAX_ACTIVE_MANIFEST_BYTES)
    trusted_helper = Path(__file__).resolve()
    trusted_helper_metadata = _regular(trusted_helper, maximum=MAX_FILE_BYTES)
    trusted_helper_mode = stat.S_IMODE(trusted_helper_metadata.st_mode)
    if trusted_helper_mode not in {0o444, 0o755}:
        raise InstallerError("rollback runtime helper mode is invalid")
    trusted_helper_dir = trusted_helper.parent
    installer_release = trusted_helper_dir.parent
    transaction_tool = trusted_helper_dir / "platform_release_transaction.py"
    transaction_metadata = _regular(transaction_tool, maximum=MAX_FILE_BYTES)
    if stat.S_IMODE(transaction_metadata.st_mode) != trusted_helper_mode:
        raise InstallerError("rollback runtime transaction helper mode is invalid")
    try:
        status = subprocess.run(
            [
                sys.executable,
                "-I",
                str(transaction_tool),
                "status",
                "--state",
                str(transaction_state),
                "--json",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
            text=True,
            encoding="ascii",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallerError("rollback runtime transaction cannot be validated") from exc
    if status.returncode != 0 or len(status.stdout) > MAX_ACTIVE_MANIFEST_BYTES:
        raise InstallerError("rollback runtime transaction cannot be validated")
    try:
        record = json.loads(status.stdout, object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError, InstallerError) as exc:
        raise InstallerError("rollback runtime transaction is invalid") from exc
    if not isinstance(record, dict):
        raise InstallerError("rollback runtime transaction is invalid")
    if record.get("app_dir") != str(app_dir):
        raise InstallerError("rollback runtime transaction does not authorize reconcile")
    return record, installer_release


def _rollback_reconcile_is_authorized(
    app_dir: Path,
    transaction_state: Path,
    target_release: Path,
    transaction_source_release: Path | None = None,
) -> bool:
    """Authorize a transaction-bound restore, returning legacy-suite status."""

    record, installer_release = _rollback_transaction_record(
        app_dir, transaction_state,
    )
    operation = record.get("operation")
    phase = record.get("phase")
    current_before_raw = record.get("current_before")
    previous_before_raw = record.get("previous_before")
    candidate_raw = record.get("candidate_release")
    if not isinstance(current_before_raw, str):
        raise InstallerError("rollback runtime transaction does not authorize reconcile")
    current_before = Path(current_before_raw)
    previous_before = Path(previous_before_raw) if isinstance(previous_before_raw, str) else None
    source_release = installer_release if transaction_source_release is None else transaction_source_release
    if (
        not source_release.is_absolute()
        or source_release.resolve(strict=True) != source_release
    ):
        raise InstallerError("rollback runtime transaction release binding is invalid")
    if (
        not current_before.is_absolute()
        or current_before.resolve(strict=True) != current_before
        or not isinstance(candidate_raw, str)
    ):
        raise InstallerError("rollback runtime transaction release binding is invalid")
    candidate = Path(candidate_raw)
    if operation == "rollback":
        authorized = (
            phase in {
                "rollback-runtime-pending",
                "rollback-cache-purged",
            }
            and previous_before is not None
            and candidate == current_before
            and source_release == current_before
            and target_release.resolve(strict=True) == previous_before
            and current_before.resolve(strict=True) == current_before
            and (app_dir / "current").resolve(strict=True) == previous_before
            and (app_dir / "previous").resolve(strict=True) == current_before
        )
    elif operation == "install":
        legacy_install_recovery_phase = phase in {
            "migration-pending",
            "migration-failed",
            "migration-applied",
            "recovery-restored",
        }
        authorized = (
            legacy_install_recovery_phase
            and candidate.is_absolute()
            and candidate.resolve(strict=True) == candidate
            and source_release == candidate
            and target_release.resolve(strict=True) == current_before
            and (app_dir / "current").resolve(strict=True) == current_before
            and (
                previous_before is not None
                and previous_before.is_absolute()
                and previous_before.resolve(strict=True) == previous_before
                and (app_dir / "previous").resolve(strict=True) == previous_before
            )
        )
    else:
        authorized = False
    if not authorized:
        raise InstallerError("rollback runtime transaction release binding is invalid")
    _installer, _installer_sha, _installer_slug = _safe_release(
        app_dir, source_release,
    )
    installer_metadata = _regular(
        source_release / "tools" / "platform_live_qa_runtime_install.py",
        maximum=MAX_FILE_BYTES,
    )
    if installer_metadata.st_nlink != 1:
        raise InstallerError("rollback runtime installer is hard-linked")
    _target, target_sha, _target_slug = _safe_release(app_dir, target_release)
    if target_sha == LEGACY_RUNTIME_REPORTER_SOURCE_SHA:
        return True
    if operation == "install" and phase == "recovery-restored":
        return False
    if operation == "rollback":
        _installer, installer_sha, _installer_slug = _safe_release(
            app_dir, source_release,
        )
        current_runtime = _validate_runtime_source(
            source_release / "liveqa-runtime", source_sha=installer_sha,
        )
        target_runtime = _validate_runtime_source(
            target_release / "liveqa-runtime", source_sha=target_sha,
        )
        if (
            current_runtime.get("version") == 3
            and target_runtime.get("version") == 3
            and current_runtime.get("node_version") == target_runtime.get("node_version")
            and current_runtime.get("engine_files") == target_runtime.get("engine_files")
            and current_runtime.get("engine_links") == target_runtime.get("engine_links")
            and current_runtime.get("package_lock_sha256")
            != target_runtime.get("package_lock_sha256")
        ):
            return False
    raise InstallerError("rollback runtime target is not the legacy source")


def rollback_check(
    app_dir: Path,
    transaction_state: Path,
    target_release: Path,
    *,
    transaction_source_release: Path | None = None,
) -> bool:
    """Prove that the current installer can safely reactivate a typed target.

    Return False for rollback targets that must keep using their own installer.
    Invalid receipts, releases, suites, providers, or copy capacity raise.
    """

    record, installer_release = _rollback_transaction_record(
        app_dir, transaction_state,
    )
    if (
        record.get("operation") != "rollback"
        or record.get("phase") not in {
            "rollback-runtime-pending",
            "rollback-cache-purged",
        }
    ):
        raise InstallerError("typed rollback check requires a retained rollback phase")
    try:
        legacy = _rollback_reconcile_is_authorized(
            app_dir,
            transaction_state,
            target_release,
            transaction_source_release,
        )
    except InstallerError as exc:
        if str(exc) == "rollback runtime target is not the legacy source":
            return False
        raise
    if legacy:
        return False
    _target, target_sha, _target_slug = _safe_release(app_dir, target_release)
    target_runtime = _validate_runtime_source(
        target_release / "liveqa-runtime",
        source_sha=target_sha,
    )
    if target_runtime.get("version") != 3:
        return False
    provider, provider_source = _runtime_provider_plan(
        app_dir,
        candidate_source_sha=target_sha,
        expected_manifest=target_runtime,
    )
    if provider is None:
        raise InstallerError("typed rollback target has no provider identity")
    if provider_source is not None:
        _require_provider_copy_capacity(
            provider_source,
            target_release / "liveqa-runtime",
            target_runtime,
        )
    return True


def recovery_check(
    app_dir: Path,
    transaction_state: Path,
    target_release: Path,
    *,
    transaction_source_release: Path | None = None,
) -> bool:
    """Prove current-candidate recovery for a retained failed install."""

    record, _installer_release = _rollback_transaction_record(
        app_dir, transaction_state,
    )
    if (
        record.get("operation") != "install"
        or record.get("phase") != "recovery-restored"
    ):
        raise InstallerError("install recovery check requires a retained restored phase")
    legacy = _rollback_reconcile_is_authorized(
        app_dir, transaction_state, target_release, transaction_source_release,
    )
    if legacy:
        return False
    _target, target_sha, _target_slug = _safe_release(app_dir, target_release)
    target_runtime = _validate_runtime_source(
        target_release / "liveqa-runtime",
        source_sha=target_sha,
    )
    if target_runtime.get("version") != 3:
        return False
    provider, provider_source = _runtime_provider_plan(
        app_dir,
        candidate_source_sha=target_sha,
        expected_manifest=target_runtime,
    )
    if provider is None:
        raise InstallerError("install recovery target has no provider identity")
    if provider_source is not None:
        _require_provider_copy_capacity(
            provider_source,
            target_release / "liveqa-runtime",
            target_runtime,
        )
    return True


def install(
    app_dir: Path,
    release: Path,
    *,
    allow_legacy_reporter_omission: bool = False,
) -> dict[str, object]:
    _require_release_lock()
    resolved_release, source_sha, release_slug = _safe_release(app_dir, release)
    source_platform = resolved_release
    runtime_source = source_platform / "liveqa-runtime"
    stage = PAYLOAD_ROOT / f".{source_sha}.install-{uuid4().hex}"
    temporary_paths: list[Path] = []
    runtime_manifest: dict[str, object] = {}
    runtime_provider: dict[str, object] | None = None
    runtime_provider_source: Path | None = None

    def prepare_trusted_layout() -> None:
        _trusted_chain(Path("/root"))
        trusted_parent = TRUSTED_ROOT.parent
        if os.path.lexists(trusted_parent):
            _directory(trusted_parent, mode=0o700)
        else:
            os.mkdir(trusted_parent, 0o700)
            os.chown(trusted_parent, 0, 0)
        if os.path.lexists(TRUSTED_ROOT):
            _directory(TRUSTED_ROOT, mode=0o700)
        else:
            os.mkdir(TRUSTED_ROOT, 0o700)
            os.chown(TRUSTED_ROOT, 0, 0)
        _ensure_payload_root()

    def clear_interrupted_state() -> None:
        _cleanup_temporary_files()
        _cleanup_staging(apply=True)

    def validate_sources() -> None:
        nonlocal runtime_manifest, runtime_provider, runtime_provider_source
        runtime_manifest, runtime_provider, runtime_provider_source = _candidate_source_plan(
            app_dir,
            source_platform,
            source_sha,
            allow_legacy_reporter_omission=allow_legacy_reporter_omission,
        )

    _run_install_stage("trusted_layout", prepare_trusted_layout)
    _run_install_stage("prewrite_cleanup", clear_interrupted_state)
    _run_install_stage("source_validation", validate_sources)

    active_stage = "payload_stage_build"
    stage_started_ns = _install_stage_start(active_stage)
    try:
        stage.mkdir(mode=0o700)
        platform = stage / "platform"
        (platform / "tools").mkdir(mode=0o700, parents=True)
        files: dict[str, str] = {}
        for relative in TOOL_FILES:
            source = source_platform / "tools" / relative
            target = platform / "tools" / relative
            digest = _copy_regular(
                source,
                target,
                executable=(
                    relative.endswith(".sh")
                    or relative == "platform_validate_release_artifact.py"
                ),
            )
            files[f"platform/tools/{relative}"] = digest
        for relative in SOURCE_TREES:
            files.update(
                {
                    f"platform/{relative}/{name}": digest
                    for name, digest in _copy_tree(
                        source_platform / relative,
                        platform / relative,
                        exclude_source_tree_caches=True,
                    ).items()
                }
            )
        for relative in SOURCE_FILES:
            source = source_platform / relative
            target_file = platform / relative
            digest = _copy_regular(source, target_file, executable=False)
            files[f"platform/{relative}"] = digest
        runtime_digests = _copy_tree(
            runtime_source,
            stage / "runtime",
            allow_sandbox=runtime_manifest.get("version") == 1,
        )
        files.update({f"runtime/{name}": digest for name, digest in runtime_digests.items()})
        if runtime_provider is not None:
            provider_record = {
                **runtime_provider,
                "source_sha": source_sha,
            }
            provider_raw = (
                json.dumps(
                    provider_record,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                + "\n"
            ).encode("ascii")
            provider_path = stage / "runtime-provider.json"
            provider_path.write_bytes(provider_raw)
            os.chown(provider_path, 0, 0)
            os.chmod(provider_path, 0o444)
            descriptor = os.open(provider_path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            files["runtime-provider.json"] = hashlib.sha256(provider_raw).hexdigest()
            if runtime_provider_source is not None:
                files.update(
                    _copy_typed_engine_provider(
                        runtime_provider_source,
                        stage / "runtime",
                        stage / "provider-runtime",
                        engine_files=runtime_manifest["engine_files"],
                        engine_links=runtime_manifest["engine_links"],
                        package_lock_sha256=str(runtime_manifest["package_lock_sha256"]),
                    )
                )
        (stage / "source-sha").write_text(source_sha + "\n", encoding="ascii")
        os.chmod(stage / "source-sha", 0o444)
        files["source-sha"] = hashlib.sha256((source_sha + "\n").encode("ascii")).hexdigest()
        target = PAYLOAD_ROOT / source_sha
        reuse_existing_owned_provider = (
            runtime_provider is not None
            and runtime_provider_source is None
            and runtime_provider.get("provider_sha") == source_sha
            and os.path.lexists(target)
        )
        stage_links = (
            {
                f"provider-runtime/{relative}": target
                for relative, target in runtime_provider.get("engine_links", {}).items()
            }
            if runtime_provider is not None
            and runtime_provider.get("provider_sha") == source_sha
            and isinstance(runtime_provider.get("engine_links"), dict)
            and not reuse_existing_owned_provider
            else {}
        )
        _normalize_tree(stage, allowed_links=stage_links)
        for directory in [stage, *sorted((path for path in stage.rglob("*") if path.is_dir()), reverse=True)]:
            _fsync_directory(directory)
        tree_digest, actual_files = _tree_digest(stage, allowed_links=stage_links)
        if actual_files != files:
            raise InstallerError("trusted live-QA staged digest bookkeeping drifted")
        if reuse_existing_owned_provider:
            # Rebuild the small source/suite projection, then prove that the
            # previously published payload has exactly those files plus its
            # already-validated self-owned engine. No second engine copy is
            # needed during transaction rollback to this old generation.
            _directory(target, mode=0o555)
            existing_links = _payload_link_map(target)
            expected_links = {
                f"provider-runtime/{relative}": link_target
                for relative, link_target in runtime_manifest["engine_links"].items()
            }
            if existing_links != expected_links:
                raise InstallerError("existing typed provider aliases differ from target source")
            existing_digest, existing_files = _tree_digest(
                target, allowed_links=existing_links,
            )
            provider_files = {
                f"provider-runtime/{relative}": digest
                for relative, digest in runtime_manifest["engine_files"].items()
            }
            provider_files["provider-runtime/web/package-lock.json"] = str(
                runtime_manifest["package_lock_sha256"]
            )
            if existing_files != {**actual_files, **provider_files}:
                raise InstallerError("existing typed provider payload differs from target source")
            tree_digest, actual_files = existing_digest, existing_files
        _install_stage_finish(active_stage, stage_started_ns, "passed")
        active_stage = "payload_publish"
        stage_started_ns = _install_stage_start(active_stage)
        if os.path.lexists(target):
            _directory(target, mode=0o555)
            existing_links = _payload_link_map(target)
            existing_digest, existing_files = _tree_digest(
                target,
                allowed_links=existing_links,
            )
            if existing_digest != tree_digest or existing_files != actual_files:
                raise InstallerError("existing trusted live-QA payload is stale or wrong")
            for path in [stage, *stage.rglob("*")]:
                if path.is_dir() and not path.is_symlink():
                    os.chmod(path, 0o700)
                elif not path.is_symlink():
                    os.chmod(path, 0o600)
            shutil.rmtree(stage)
        else:
            os.rename(stage, target)
            _fsync_directory(PAYLOAD_ROOT)
        manifest = {
            "version": 1,
            "source_sha": source_sha,
            "release_slug": release_slug,
            "payload": str(target),
            "payload_tree_sha256": tree_digest,
            "files": actual_files,
        }
        # Entrypoints are replaced only after the complete payload is durable.
        for source_name, destination, mode in (
            ("platform_live_user_qa_trusted.sh", HELPER_PATH, 0o755),
            ("platform_live_launch_trusted.sh", LAUNCH_HELPER_PATH, 0o755),
            ("platform_live_user_qa_dispatch.py", DISPATCHER_PATH, 0o500),
            ("platform_workflow_remote_dispatch.py", REMOTE_DISPATCHER_PATH, 0o555),
            ("platform_validate_release_artifact.py", RELEASE_VALIDATOR_PATH, 0o555),
            ("platform_workflow_input_guard.py", REMOTE_INPUT_GUARD_PATH, 0o555),
            ("platform_release_lock_exec.sh", RELEASE_LOCK_EXEC_PATH, 0o555),
            ("platform_release_lock.sh", RELEASE_LOCK_HELPER_PATH, 0o444),
            ("platform_live_qa_mailbox_helper.py", MAILBOX_HELPER_PATH, 0o500),
        ):
            source = target / "platform/tools" / source_name
            temporary = TRUSTED_ROOT / f".{destination.name}.{uuid4().hex}.tmp"
            temporary_paths.append(temporary)
            _copy_regular(
                source,
                temporary,
                executable=(
                    source_name.endswith(".sh")
                    or source_name == "platform_validate_release_artifact.py"
                ),
            )
            os.replace(temporary, destination)
            temporary_paths.remove(temporary)
            os.chmod(destination, mode)
            _fsync_directory(TRUSTED_ROOT)
        validator_relative = "platform/tools/platform_validate_release_artifact.py"
        validator_metadata = _regular(RELEASE_VALIDATOR_PATH, mode=0o555)
        if (
            validator_metadata.st_nlink != 1
            or _digest_regular(RELEASE_VALIDATOR_PATH) != actual_files.get(validator_relative)
        ):
            raise InstallerError("trusted live-QA validator is not bound to payload")
        _write_manifest(ACTIVE_MANIFEST, manifest)
        # The generation directory is complete and its helper/dispatcher are
        # already durable before the single active-generation pointer switch.
        # A crash before this rename leaves the old pointer with the new
        # manifest/entrypoints, which every verifier rejects closed; a crash
        # after it leaves the new generation fully addressable.
        _write_active_pointer(target)
        _install_stage_finish(active_stage, stage_started_ns, "passed")
        active_stage = "retention"
        stage_started_ns = _install_stage_start(active_stage)
        _retention(app_dir, apply=True)
        _install_stage_finish(active_stage, stage_started_ns, "passed")
        active_stage = "staging_cleanup"
        stage_started_ns = _install_stage_start(active_stage)
        _cleanup_staging(apply=True)
        _install_stage_finish(active_stage, stage_started_ns, "passed")
        active_stage = "final_payload_validation"
        stage_started_ns = _install_stage_start(active_stage)
        _validate_payload(
            manifest,
            app_dir=app_dir,
            validate_provider=False,
            allow_legacy_runtime_reporter_omission=allow_legacy_reporter_omission,
        )
        _install_stage_finish(active_stage, stage_started_ns, "passed")
        return manifest
    except BaseException:
        _install_stage_finish(active_stage, stage_started_ns, "failed")
        for temporary in temporary_paths:
            try:
                if os.path.lexists(temporary):
                    _regular(temporary, maximum=MAX_ACTIVE_MANIFEST_BYTES)
                    os.unlink(temporary)
            except (OSError, InstallerError):
                # A replacement or unexpected object is never followed or
                # removed during failure cleanup; the next reconcile fails
                # closed rather than guessing ownership.
                pass
        if temporary_paths:
            try:
                _fsync_directory(TRUSTED_ROOT)
            except OSError:
                pass
        if stage.exists() and not stage.is_symlink():
            for path in [stage, *stage.rglob("*")]:
                try:
                    if path.is_dir() and not path.is_symlink():
                        os.chmod(path, 0o700)
                    elif not path.is_symlink():
                        os.chmod(path, 0o600)
                except OSError:
                    pass
            shutil.rmtree(stage, ignore_errors=True)
        raise


def verify(app_dir: Path, target_sha: str) -> dict[str, object]:
    _require_release_lock()
    if SHA_PATTERN.fullmatch(target_sha) is None:
        raise InstallerError("live-QA target SHA is invalid")
    release, source_sha, release_slug = _active_release(app_dir)
    del release
    if source_sha != target_sha:
        raise InstallerError("active release does not match live-QA target SHA")
    manifest = _read_manifest()
    if manifest.get("source_sha") != target_sha:
        raise InstallerError("trusted live-QA manifest is stale")
    if manifest.get("release_slug") != release_slug:
        raise InstallerError("trusted live-QA manifest release is stale")
    _validate_payload(manifest, app_dir=app_dir)
    helper_metadata = _regular(HELPER_PATH, mode=0o755)
    dispatcher_metadata = _regular(DISPATCHER_PATH, mode=0o500)
    mailbox_metadata = _regular(MAILBOX_HELPER_PATH, mode=0o500)
    if (
        helper_metadata.st_nlink != 1
        or dispatcher_metadata.st_nlink != 1
        or mailbox_metadata.st_nlink != 1
    ):
        raise InstallerError("trusted live-QA entrypoint link count is unsafe")
    return manifest


def reconcile(
    app_dir: Path,
    *,
    rollback_transaction: Path | None = None,
    transaction_source_release: Path | None = None,
) -> dict[str, object]:
    """Rebuild the active generation from the immutable production release."""

    _require_release_lock()
    release, source_sha, _release_slug = _active_release(app_dir)
    legacy_rollback = False
    if rollback_transaction is not None:
        legacy_rollback = _rollback_reconcile_is_authorized(
            app_dir,
            rollback_transaction,
            release,
            transaction_source_release,
        )
    elif transaction_source_release is not None:
        raise InstallerError("transaction source release requires a rollback transaction")
    if legacy_rollback and source_sha != LEGACY_RUNTIME_REPORTER_SOURCE_SHA:
        raise InstallerError("rollback runtime target is not the legacy source")
    return install(
        app_dir,
        release,
        allow_legacy_reporter_omission=legacy_rollback,
    )


def preflight(
    app_dir: Path,
    release: Path,
    *,
    bootstrap_slug: str | None = None,
    artifact: Path | None = None,
) -> dict[str, object]:
    """Check the immutable candidate and protected provider before promotion."""

    _set_preflight_diagnostic_stage("runtime_preflight_lock")
    _require_release_lock()
    if bootstrap_slug is None:
        resolved, source_sha, _release_slug = _safe_release(app_dir, release)
    else:
        resolved, source_sha, _release_slug = _safe_bootstrap_release(
            release, bootstrap_slug,
        )
    expected_source_sha = _PREFLIGHT_EXPECTED_SOURCE_SHA.get()
    if expected_source_sha is not None and expected_source_sha != source_sha:
        _set_preflight_diagnostic_stage("runtime_preflight_candidate_metadata")
        _PREFLIGHT_METADATA_MISMATCH.set(True)
    elif expected_source_sha is not None:
        _PREFLIGHT_RELEASE_IDENTITY.set((_release_slug, source_sha))
    else:
        _PREFLIGHT_RELEASE_IDENTITY.set(None)
    _set_preflight_diagnostic_stage("runtime_preflight_artifact")
    if (bootstrap_slug is None) != (artifact is None):
        raise InstallerError("bootstrap preflight artifact binding is incomplete")
    manifest, provider, provider_source = _candidate_source_plan(
        app_dir, resolved, source_sha,
    )
    if artifact is not None:
        venv_policy = _bootstrap_venv_policy(resolved)
        artifact_reserve = _artifact_stage_reserve(
            artifact,
            resolved,
            include_fresh_venv=venv_policy == "require_fresh_venv",
        )
        if provider_source is not None:
            _require_provider_copy_capacity(
                provider_source,
                resolved / "liveqa-runtime",
                manifest,
                additional_bytes=artifact_reserve,
            )
        else:
            # The target artifact still needs staging and, for an explicit
            # fresh-venv policy, the measured venv/wheel reserve even when its
            # browser provider can be reused. Admission must happen before the
            # caller quiesces services or closes the public gate.
            _require_host_capacity(
                projected_bytes=0,
                additional_bytes=artifact_reserve,
            )
    return {
        "source_sha": source_sha,
        "runtime_version": manifest["version"],
        "provider_copy_required": provider_source is not None,
        "provider_source_sha": provider["provider_sha"] if provider is not None else None,
    }


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="Install trusted live-QA runtime")
    subparsers = command.add_subparsers(dest="command", required=True)
    install_parser = subparsers.add_parser("install")
    install_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    install_parser.add_argument("--release", type=Path, required=True)
    preflight_parser = subparsers.add_parser("preflight")
    preflight_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    preflight_parser.add_argument("--release", type=Path, required=True)
    preflight_parser.add_argument("--bootstrap-slug")
    preflight_parser.add_argument("--artifact", type=Path)
    preflight_parser.add_argument("--diagnostic-source-sha")
    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    verify_parser.add_argument("--target-sha", required=True)
    reconcile_parser = subparsers.add_parser("reconcile")
    reconcile_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    reconcile_parser.add_argument("--rollback-transaction", type=Path)
    reconcile_parser.add_argument("--transaction-source-release", type=Path)
    rollback_check_parser = subparsers.add_parser("rollback-check")
    rollback_check_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    rollback_check_parser.add_argument("--target-release", type=Path, required=True)
    rollback_check_parser.add_argument("--rollback-transaction", type=Path, required=True)
    rollback_check_parser.add_argument("--transaction-source-release", type=Path)
    recovery_check_parser = subparsers.add_parser("recovery-check")
    recovery_check_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    recovery_check_parser.add_argument("--target-release", type=Path, required=True)
    recovery_check_parser.add_argument("--transaction", type=Path, required=True)
    recovery_check_parser.add_argument("--transaction-source-release", type=Path)
    retention_parser = subparsers.add_parser("retention")
    retention_parser.add_argument("--app-dir", type=Path, default=APP_DIR)
    retention_parser.add_argument("--apply", action="store_true")
    provider_parser = subparsers.add_parser("provider-recover")
    provider_parser.add_argument("--runtime-source", type=Path, required=True)
    return command


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    if args.command == "provider-recover":
        try:
            _require_release_lock()
            result = recover_provider(APP_DIR, args.runtime_source)
            print(
                "LIVE_QA_RUNTIME_PROVIDER_RECOVERY "
                f"status={result['status']} source_sha={result['source_sha']}"
            )
            return 0
        except (InstallerError, OSError, ValueError) as exc:
            _provider_recovery_failure(exc)
            return 1
    stage_token = _PREFLIGHT_DIAGNOSTIC_STAGE.set(None)
    identity_token = _PREFLIGHT_RELEASE_IDENTITY.set(None)
    expected_source_token = _PREFLIGHT_EXPECTED_SOURCE_SHA.set(None)
    active_token = _PREFLIGHT_DIAGNOSTIC_ACTIVE.set(args.command == "preflight")
    mismatch_token = _PREFLIGHT_METADATA_MISMATCH.set(False)
    if args.command == "preflight":
        _set_preflight_diagnostic_stage("runtime_preflight_lock")
        if (
            isinstance(args.bootstrap_slug, str)
            and SLUG_PATTERN.fullmatch(args.bootstrap_slug) is not None
            and isinstance(args.diagnostic_source_sha, str)
            and SHA_PATTERN.fullmatch(args.diagnostic_source_sha) is not None
        ):
            _PREFLIGHT_EXPECTED_SOURCE_SHA.set(args.diagnostic_source_sha)
            _PREFLIGHT_RELEASE_IDENTITY.set(
                (args.bootstrap_slug, args.diagnostic_source_sha)
            )
    try:
        _require_release_lock()
        if args.command == "install":
            manifest = install(args.app_dir, args.release)
            print(f"LIVE_QA_RUNTIME_INSTALL status=passed source_sha={manifest['source_sha']}")
        elif args.command == "preflight":
            result = preflight(
                args.app_dir, args.release, bootstrap_slug=args.bootstrap_slug,
                artifact=args.artifact,
            )
            print(
                "LIVE_QA_RUNTIME_PREFLIGHT status=passed "
                f"source_sha={result['source_sha']} "
                f"provider_copy_required={str(result['provider_copy_required']).lower()}"
            )
        elif args.command == "verify":
            manifest = verify(args.app_dir, args.target_sha)
            print(f"LIVE_QA_RUNTIME_VERIFY status=passed source_sha={manifest['source_sha']}")
        elif args.command == "reconcile":
            manifest = reconcile(
                args.app_dir,
                rollback_transaction=args.rollback_transaction,
                transaction_source_release=args.transaction_source_release,
            )
            print(f"LIVE_QA_RUNTIME_RECONCILE status=passed source_sha={manifest['source_sha']}")
        elif args.command == "rollback-check":
            applicable = rollback_check(
                args.app_dir,
                args.rollback_transaction,
                args.target_release,
                transaction_source_release=args.transaction_source_release,
            )
            if not applicable:
                print("LIVE_QA_RUNTIME_ROLLBACK_CHECK status=not_applicable")
                return 2
            print("LIVE_QA_RUNTIME_ROLLBACK_CHECK status=passed")
        elif args.command == "recovery-check":
            applicable = recovery_check(
                args.app_dir,
                args.transaction,
                args.target_release,
                transaction_source_release=args.transaction_source_release,
            )
            if not applicable:
                print("LIVE_QA_RUNTIME_RECOVERY_CHECK status=not_applicable")
                return 2
            print("LIVE_QA_RUNTIME_RECOVERY_CHECK status=passed")
        else:
            removed = _retention(args.app_dir, apply=args.apply)
            print(f"LIVE_QA_RUNTIME_RETENTION status={'applied' if args.apply else 'preview'} removed={removed}")
        return 0
    except (InstallerError, OSError, ValueError) as exc:
        if args.command == "preflight":
            stage = _PREFLIGHT_DIAGNOSTIC_STAGE.get()
            identity = _PREFLIGHT_RELEASE_IDENTITY.get()
            if (
                stage in PREFLIGHT_DIAGNOSTIC_STAGES
                and identity is not None
                and SLUG_PATTERN.fullmatch(identity[0]) is not None
                and SHA_PATTERN.fullmatch(identity[1]) is not None
            ):
                print(
                    "LIVE_QA_RUNTIME_PREFLIGHT schema=1 status=failed "
                    f"stage={stage} release_slug={identity[0]} source_sha={identity[1]}"
                )
            else:
                print("LIVE_QA_RUNTIME_PREFLIGHT status=failed")
        print(f"LIVE_QA_RUNTIME status=failed reason={type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        _PREFLIGHT_DIAGNOSTIC_STAGE.reset(stage_token)
        _PREFLIGHT_RELEASE_IDENTITY.reset(identity_token)
        _PREFLIGHT_EXPECTED_SOURCE_SHA.reset(expected_source_token)
        _PREFLIGHT_DIAGNOSTIC_ACTIVE.reset(active_token)
        _PREFLIGHT_METADATA_MISMATCH.reset(mismatch_token)


if __name__ == "__main__":
    raise SystemExit(main())
