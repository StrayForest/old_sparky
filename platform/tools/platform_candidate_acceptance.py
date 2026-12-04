#!/usr/bin/env python3
"""Run full browser acceptance against the exact immutable release artifact.

This runner intentionally receives no production credentials.  It creates a
short-lived test database runtime, exposes it only on a private canonical TLS
origin, and emits a closed receipt after fixture cleanup has been proven.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit
import http.client

if __package__ == "tools":
    from tools.platform_validate_release_artifact import (
        LIVE_QA_SANDBOX_SHA256,
        LIVE_QA_SANDBOX_SIZE,
    )
else:
    from platform_validate_release_artifact import (
        LIVE_QA_SANDBOX_SHA256,
        LIVE_QA_SANDBOX_SIZE,
    )


SHA_RE = re.compile(r"^[a-f0-9]{40}$")
HEX_RE = re.compile(r"^[a-f0-9]{64}$")
SLUG_RE = re.compile(r"^gha-[1-9][0-9]{0,31}-[1-9][0-9]{0,31}-[a-f0-9]{12}$")
ORIGIN = "https://candidate.local.test:8443"
_PUBLIC_JOURNEYS = (
    "candidate:artifact-identity",
    "candidate:anonymous-public-routes",
    "candidate:public-content-rendering",
)
_PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
REQUIRED_JOURNEYS = [
    f"{journey}@{project}"
    for project in _PROJECTS
    for journey in _PUBLIC_JOURNEYS
    ] + ["candidate:user-workflow@desktop-chromium"]
MAX_ARCHIVE_BYTES = 2_000_000_000
CHROMIUM_SANDBOX_INSTALL_ROOT = Path("/usr/local/lib")
CHROMIUM_SANDBOX_DIRECTORY_MODE = 0o711
CHROMIUM_SANDBOX_FILE_MODE = 0o4755
CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT = r'''
import hashlib, json, os, re, stat, sys
from pathlib import Path

BASE = Path("/usr/local/lib")
RELATIVE = Path("liveqa-runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox")
EXPECTED_SIZE = 15232
EXPECTED_SHA256 = "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
RUN_ID = re.compile(r"^[1-9][0-9]{0,31}-[1-9][0-9]{0,8}$")
RUNTIME_TOKEN = re.compile(r"^[a-f0-9]{32}$")
if not hasattr(os, "O_DIRECTORY") or not hasattr(os, "O_NOFOLLOW"):
    raise SystemExit(1)
O_DIRECTORY = os.O_DIRECTORY
O_NOFOLLOW = os.O_NOFOLLOW

def fail():
    raise SystemExit(1)

def open_directory(path, require_root=False):
    raw = str(path)
    normalized = os.path.normpath(raw)
    if not os.path.isabs(raw) or raw != normalized:
        fail()
    descriptor = os.open("/", os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        for component in Path(raw).parts[1:]:
            if component in {"", ".", ".."}:
                fail()
            child = os.open(component, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=descriptor)
            item = os.fstat(child)
            if not stat.S_ISDIR(item.st_mode) or (require_root and (item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022)):
                os.close(child)
                fail()
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise

def check_root_parent(path):
    descriptor = open_directory(path, require_root=True)
    try:
        item = os.fstat(descriptor)
        if not stat.S_ISDIR(item.st_mode) or item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022:
            fail()
    finally:
        os.close(descriptor)

def role_ok(value):
    return isinstance(value, str) and value in {"target", "baseline"}

def runtime_name(run_id, role, token):
    return "oldsparky-candidate-chromium-sandbox-" + run_id + "-" + role + "-" + token

def ownership_marker(run_id, role, token):
    return ("platform-candidate-chromium-sandbox-v1\n" + run_id + "\n" + role + "\n" + token + "\n").encode("ascii")

def same_identity(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)

def rollback_install(base_fd, directory_name, directory_identity, marker_identity, helper_identity):
    if directory_identity is None:
        return
    try:
        current = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
        if not stat.S_ISDIR(current.st_mode) or not same_identity(current, directory_identity):
            return
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        try:
            opened = os.fstat(directory_fd)
            if not same_identity(opened, directory_identity):
                return
            for name, identity in (("chrome_sandbox", helper_identity), (".owner", marker_identity)):
                if identity is None:
                    continue
                try:
                    item = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_nlink != 1 or not same_identity(item, identity):
                    return
                os.unlink(name, dir_fd=directory_fd)
            if os.listdir(directory_fd):
                return
        finally:
            os.close(directory_fd)
        os.rmdir(directory_name, dir_fd=base_fd)
        os.fsync(base_fd)
    except OSError:
        return

def source_bytes(candidate_root, runner_uid):
    if not isinstance(candidate_root, str) or not os.path.isabs(candidate_root):
        fail()
    if os.path.normpath(candidate_root) != candidate_root:
        fail()
    directory_fd = open_directory(candidate_root)
    root_info = os.fstat(directory_fd)
    if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != runner_uid:
        os.close(directory_fd)
        fail()
    try:
        for component in RELATIVE.parts[:-1]:
            child = os.open(component, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=directory_fd)
            os.close(directory_fd)
            directory_fd = child
        fd = os.open(RELATIVE.parts[-1], os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != runner_uid or before.st_nlink != 1 or before.st_size != EXPECTED_SIZE:
            fail()
        chunks = []
        remaining = EXPECTED_SIZE + 1
        while remaining:
            chunk = os.read(fd, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        after = os.fstat(fd)
        data = b"".join(chunks)
        if (before.st_dev, before.st_ino, before.st_size) != (after.st_dev, after.st_ino, after.st_size):
            fail()
        if len(data) != EXPECTED_SIZE or hashlib.sha256(data).hexdigest() != EXPECTED_SHA256:
            fail()
        return data
    finally:
        os.close(fd)

def install(value):
    if (
        set(value) != {"action", "candidate_root", "run_id", "role", "runner_uid", "runtime_token"}
        or not isinstance(value["run_id"], str) or RUN_ID.fullmatch(value["run_id"]) is None
        or not role_ok(value["role"]) or not isinstance(value["runtime_token"], str)
        or RUNTIME_TOKEN.fullmatch(value["runtime_token"]) is None
    ):
        fail()
    if type(value["runner_uid"]) is not int or value["runner_uid"] <= 0:
        fail()
    check_root_parent(BASE)
    data = source_bytes(value["candidate_root"], value["runner_uid"])
    base_fd = open_directory(BASE, require_root=True)
    directory_name = runtime_name(value["run_id"], value["role"], value["runtime_token"])
    directory_fd = None
    marker_fd = None
    helper_fd = None
    directory_identity = None
    marker_identity = None
    helper_identity = None
    try:
        os.mkdir(directory_name, 0o700, dir_fd=base_fd)
        directory_identity = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        if not same_identity(os.fstat(directory_fd), directory_identity):
            fail()
        os.fchown(directory_fd, 0, 0)
        marker_fd = os.open(".owner", os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o600, dir_fd=directory_fd)
        marker_identity = os.fstat(marker_fd)
        marker = ownership_marker(value["run_id"], value["role"], value["runtime_token"])
        marker_view = memoryview(marker)
        while marker_view:
            written = os.write(marker_fd, marker_view)
            if written <= 0:
                fail()
            marker_view = marker_view[written:]
        os.fsync(marker_fd)
        os.close(marker_fd)
        marker_fd = None
        helper_fd = os.open("chrome_sandbox", os.O_RDWR | os.O_CREAT | os.O_EXCL | O_NOFOLLOW, 0o700, dir_fd=directory_fd)
        helper_identity = os.fstat(helper_fd)
        os.fchown(helper_fd, 0, 0)
        view = memoryview(data)
        while view:
            written = os.write(helper_fd, view)
            if written <= 0:
                fail()
            view = view[written:]
        os.fsync(helper_fd)
        before_mode = os.fstat(helper_fd)
        os.lseek(helper_fd, 0, os.SEEK_SET)
        copied = bytearray()
        while True:
            chunk = os.read(helper_fd, 4096)
            if not chunk:
                break
            copied.extend(chunk)
        if (
            not stat.S_ISREG(before_mode.st_mode) or before_mode.st_uid != 0 or before_mode.st_gid != 0
            or before_mode.st_nlink != 1 or stat.S_IMODE(before_mode.st_mode) != 0o700
            or before_mode.st_size != EXPECTED_SIZE or hashlib.sha256(copied).hexdigest() != EXPECTED_SHA256
        ):
            fail()
        os.fchmod(helper_fd, 0o4755)
        os.fsync(helper_fd)
        after_mode = os.fstat(helper_fd)
        if (
            not stat.S_ISREG(after_mode.st_mode) or after_mode.st_uid != 0 or after_mode.st_gid != 0
            or after_mode.st_nlink != 1 or stat.S_IMODE(after_mode.st_mode) != 0o4755
            or after_mode.st_size != EXPECTED_SIZE
        ):
            fail()
        os.fchmod(directory_fd, 0o711)
        os.fsync(directory_fd)
        os.fsync(base_fd)
    except BaseException:
        rollback_install(base_fd, directory_name, directory_identity, marker_identity, helper_identity)
        raise
    finally:
        if helper_fd is not None:
            os.close(helper_fd)
        if marker_fd is not None:
            os.close(marker_fd)
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(base_fd)

def cleanup(value):
    if (
        set(value) != {"action", "run_id", "role", "runtime_token"}
        or not isinstance(value["run_id"], str) or RUN_ID.fullmatch(value["run_id"]) is None
        or not role_ok(value["role"]) or not isinstance(value["runtime_token"], str)
        or RUNTIME_TOKEN.fullmatch(value["runtime_token"]) is None
    ):
        fail()
    check_root_parent(BASE)
    base_fd = open_directory(BASE, require_root=True)
    directory_name = runtime_name(value["run_id"], value["role"], value["runtime_token"])
    try:
        directory_info = os.stat(directory_name, dir_fd=base_fd, follow_symlinks=False)
    except FileNotFoundError:
        os.close(base_fd)
        return
    try:
        if (
            not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != 0 or directory_info.st_gid != 0
            or stat.S_IMODE(directory_info.st_mode) not in {0o700, 0o711}
        ):
            fail()
        directory_fd = os.open(directory_name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=base_fd)
        try:
            entries = os.listdir(directory_fd)
            if ".owner" not in entries or len(entries) not in {1, 2} or set(entries) - {"chrome_sandbox", ".owner"}:
                fail()
            marker_info = os.stat(".owner", dir_fd=directory_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != 0 or marker_info.st_gid != 0
                or marker_info.st_nlink != 1 or stat.S_IMODE(marker_info.st_mode) != 0o600
            ):
                fail()
            marker_fd = os.open(".owner", os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
            try:
                marker_opened = os.fstat(marker_fd)
                marker_bytes = os.read(marker_fd, 256)
                if not same_identity(marker_info, marker_opened) or marker_bytes != ownership_marker(
                    value["run_id"], value["role"], value["runtime_token"]
                ):
                    fail()
            finally:
                os.close(marker_fd)
            if "chrome_sandbox" in entries:
                item = os.stat("chrome_sandbox", dir_fd=directory_fd, follow_symlinks=False)
                mode = stat.S_IMODE(item.st_mode)
                if (
                    not stat.S_ISREG(item.st_mode) or item.st_uid != 0 or item.st_gid != 0
                    or item.st_nlink != 1 or mode not in {0o700, 0o4755}
                    or item.st_size > EXPECTED_SIZE or (mode == 0o4755 and item.st_size != EXPECTED_SIZE)
                ):
                    fail()
                helper_fd = os.open("chrome_sandbox", os.O_RDONLY | O_NOFOLLOW, dir_fd=directory_fd)
                try:
                    helper_opened = os.fstat(helper_fd)
                    if not same_identity(item, helper_opened):
                        fail()
                    if mode == 0o4755:
                        digest = hashlib.sha256()
                        for chunk in iter(lambda: os.read(helper_fd, 4096), b""):
                            digest.update(chunk)
                        if digest.hexdigest() != EXPECTED_SHA256:
                            fail()
                finally:
                    os.close(helper_fd)
                os.unlink("chrome_sandbox", dir_fd=directory_fd)
            os.unlink(".owner", dir_fd=directory_fd)
        finally:
            os.close(directory_fd)
        os.rmdir(directory_name, dir_fd=base_fd)
        os.fsync(base_fd)
    finally:
        os.close(base_fd)

value = json.load(sys.stdin)
if not isinstance(value, dict):
    fail()
action = value.get("action")
if action == "install":
    install(value)
elif action == "cleanup":
    cleanup(value)
else:
    fail()
'''
CANDIDATE_ERROR_REASONS = frozenset({
    "candidate_error",
    "postgres_service_id",
    "postgres_service_inspect",
    "postgres_service_state",
    "postgres_service_endpoint",
})


class CandidateError(RuntimeError):
    def __init__(self, message: str, *, reason_code: str = "candidate_error") -> None:
        super().__init__(message)
        self.reason_code = reason_code if reason_code in CANDIDATE_ERROR_REASONS else "candidate_error"


def _validate_baseline_runtime_proof_policy(
    workflow_mode: str,
    proof_digest: str,
    proof_required: str | None,
) -> None:
    if proof_required not in (None, "true", "false"):
        raise CandidateError("baseline runtime proof requirement is malformed")
    if proof_digest and not HEX_RE.fullmatch(proof_digest.removeprefix("sha256:")):
        raise CandidateError("baseline_runtime_proof_digest is malformed")
    if workflow_mode == "baseline-reconcile" and proof_required != "false" and not proof_digest:
        raise CandidateError("candidate release lacks required baseline runtime proof")


def _validate_candidate_acceptance_ci_identity(args: argparse.Namespace) -> None:
    expected_job = {
        "target": "target-candidate-acceptance",
        "baseline": "baseline-candidate-acceptance",
    }.get(args.role)
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("GITHUB_REPOSITORY") != "StrayForest/old_sparky"
        or os.environ.get("GITHUB_WORKFLOW") != "Platform production deploy"
        or os.environ.get("GITHUB_JOB") != expected_job
        or not re.fullmatch(r"[1-9][0-9]{0,31}", args.github_run_id)
        or not re.fullmatch(r"[1-9][0-9]{0,8}", args.github_run_attempt)
        or os.environ.get("GITHUB_RUN_ID") != args.github_run_id
        or os.environ.get("GITHUB_RUN_ATTEMPT") != args.github_run_attempt
    ):
        raise CandidateError("candidate acceptance requires its exact GitHub Actions job identity")


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int) -> None:
    result = subprocess.run(argv, cwd=cwd, env=env, timeout=timeout, check=False)
    if result.returncode:
        raise CandidateError(f"candidate command failed: {Path(argv[0]).name} ({result.returncode})")


def _sudo_python(script: str, data: bytes = b"") -> None:
    result = subprocess.run(
        ["sudo", "-n", "/usr/bin/python3", "-I", "-c", script],
        input=data,
        env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"},
        timeout=30,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        raise CandidateError("candidate runner host setup failed")


def _candidate_chromium_sandbox_directory(run_id: str, role: str, runtime_token: str) -> Path:
    if (not re.fullmatch(r"[1-9][0-9]{0,31}-[1-9][0-9]{0,8}", run_id)
            or role not in {"target", "baseline"}
            or not re.fullmatch(r"[a-f0-9]{32}", runtime_token)):
        raise CandidateError("candidate Chromium sandbox identity is invalid")
    return CHROMIUM_SANDBOX_INSTALL_ROOT / (
        f"oldsparky-candidate-chromium-sandbox-{run_id}-{role}-{runtime_token}"
    )


def _candidate_chromium_sandbox_mount_options(path: Path) -> set[str]:
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError) as exc:
        raise CandidateError("candidate Chromium sandbox mount state is unavailable") from exc
    target = path.absolute()
    matches: list[tuple[int, set[str]]] = []
    for line in lines:
        fields = line.split()
        try:
            separator = fields.index("-")
            mountpoint = (fields[4].replace("\\040", " ").replace("\\011", "\t")
                          .replace("\\012", "\n").replace("\\134", "\\"))
            mount_path = Path(mountpoint)
            if target == mount_path or mount_path in target.parents:
                options = set(fields[5].split(",")) | set(fields[separator + 3].split(","))
                matches.append((len(mount_path.parts), options))
        except (IndexError, ValueError):
            continue
    if not matches:
        raise CandidateError("candidate Chromium sandbox mount is unavailable")
    return max(matches, key=lambda match: match[0])[1]


def _validate_candidate_chromium_sandbox(
    path: Path, *, runner_temp: Path, run_id: str, role: str, runtime_token: str
) -> None:
    if os.geteuid() == 0:
        raise CandidateError("candidate Chromium browser must run as a non-root user")
    expected_directory = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    if path != expected_directory / "chrome_sandbox":
        raise CandidateError("candidate Chromium sandbox identity differs")
    resolved = path.resolve(strict=True)
    if resolved != path or runner_temp == path or runner_temp in path.parents:
        raise CandidateError("candidate Chromium sandbox helper is not in an immutable system path")
    current = Path("/")
    for part in path.parts[1:-1]:
        current = current / part
        try:
            item = os.lstat(current)
        except OSError as exc:
            raise CandidateError("candidate Chromium sandbox path is unavailable") from exc
        if (not stat.S_ISDIR(item.st_mode) or stat.S_ISLNK(item.st_mode)
                or item.st_uid != 0 or stat.S_IMODE(item.st_mode) & 0o022
                or not os.access(current, os.X_OK)):
            raise CandidateError("candidate Chromium sandbox path contains a symlink")
    try:
        item = os.stat(path, follow_symlinks=False)
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            data = stream.read(LIVE_QA_SANDBOX_SIZE + 1)
            after = os.fstat(stream.fileno())
        status = Path("/proc/self/status").read_text(encoding="ascii")
    except (OSError, UnicodeError) as exc:
        raise CandidateError("candidate Chromium sandbox helper cannot be verified") from exc
    no_new_privs = [line.split(":", 1)[1].strip() for line in status.splitlines() if line.startswith("NoNewPrivs:")]
    if (
        not stat.S_ISREG(item.st_mode)
        or item.st_uid != 0
        or item.st_gid != 0
        or item.st_nlink != 1
        or stat.S_IMODE(item.st_mode) != CHROMIUM_SANDBOX_FILE_MODE
        or item.st_size != LIVE_QA_SANDBOX_SIZE
        or (item.st_dev, item.st_ino) != (before.st_dev, before.st_ino)
        or (before.st_dev, before.st_ino, before.st_size) != (after.st_dev, after.st_ino, after.st_size)
        or len(data) != LIVE_QA_SANDBOX_SIZE
        or hashlib.sha256(data).hexdigest() != LIVE_QA_SANDBOX_SHA256
        or no_new_privs != ["0"]
    ):
        raise CandidateError("candidate Chromium sandbox helper or privilege state is invalid")
    directory_info = os.stat(expected_directory, follow_symlinks=False)
    if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != 0 or directory_info.st_gid != 0
            or stat.S_IMODE(directory_info.st_mode) != CHROMIUM_SANDBOX_DIRECTORY_MODE
            or not os.access(expected_directory, os.X_OK)):
        raise CandidateError("candidate Chromium sandbox runtime directory is invalid")
    if not os.access(path, os.X_OK):
        raise CandidateError("candidate Chromium sandbox helper is not executable")
    mount_options = _candidate_chromium_sandbox_mount_options(path)
    if "nosuid" in mount_options or "noexec" in mount_options:
        raise CandidateError("candidate Chromium sandbox helper mount forbids set-id execution")


def _install_candidate_chromium_sandbox(
    candidate: Path, *, run_id: str, role: str, runtime_token: str, runner_temp: Path
) -> Path:
    destination = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    if runner_temp == destination or runner_temp in destination.parents:
        raise CandidateError("candidate Chromium sandbox destination is inside runner temporary storage")
    payload = {
        "action": "install",
        "candidate_root": str(candidate.resolve(strict=True)),
        "run_id": run_id,
        "role": role,
        "runner_uid": os.geteuid(),
        "runtime_token": runtime_token,
    }
    try:
        _sudo_python(CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT, json.dumps(payload, sort_keys=True).encode("ascii"))
    except Exception:
        try:
            _cleanup_candidate_chromium_sandbox(run_id=run_id, role=role, runtime_token=runtime_token)
        except Exception:
            # Cleanup refuses paths without the exact root-owned marker. This
            # covers an interrupted install only when that marker was sealed.
            pass
        raise
    try:
        _validate_candidate_chromium_sandbox(
            destination / "chrome_sandbox", runner_temp=runner_temp,
            run_id=run_id, role=role, runtime_token=runtime_token,
        )
    except Exception:
        try:
            _cleanup_candidate_chromium_sandbox(run_id=run_id, role=role, runtime_token=runtime_token)
        except Exception as cleanup_error:
            raise CandidateError("candidate Chromium sandbox validation and cleanup failed") from cleanup_error
        raise
    return destination / "chrome_sandbox"


def _cleanup_candidate_chromium_sandbox(*, run_id: str, role: str, runtime_token: str) -> None:
    destination = _candidate_chromium_sandbox_directory(run_id, role, runtime_token)
    payload = {"action": "cleanup", "run_id": run_id, "role": role, "runtime_token": runtime_token}
    _sudo_python(CHROMIUM_SANDBOX_PRIVILEGED_SCRIPT, json.dumps(payload, sort_keys=True).encode("ascii"))
    try:
        os.lstat(destination)
    except FileNotFoundError:
        return
    raise CandidateError("candidate Chromium sandbox cleanup left its runtime directory")


def _process_group_exists(process_group_id: int) -> bool:
    try:
        os.killpg(process_group_id, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_browser_process_group(process: subprocess.Popen[bytes]) -> bool:
    process_group_id = process.pid
    if _process_group_exists(process_group_id):
        try:
            os.killpg(process_group_id, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                return False
        deadline = time.monotonic() + 5
        while _process_group_exists(process_group_id) and time.monotonic() < deadline:
            time.sleep(0.05)
        if _process_group_exists(process_group_id):
            try:
                os.killpg(process_group_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 5
            while _process_group_exists(process_group_id) and time.monotonic() < deadline:
                time.sleep(0.05)
    return not _process_group_exists(process_group_id)


def _run_browser_tests(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int, state: dict[str, bool]
) -> None:
    state["process_group_empty"] = True
    process = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, stdin=subprocess.DEVNULL)
    state["process_group_empty"] = False
    timed_out = False
    return_code: int | None = None
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        state["process_group_empty"] = _terminate_browser_process_group(process)
    if not state["process_group_empty"]:
        raise CandidateError("candidate browser processes did not exit")
    if timed_out:
        raise CandidateError("candidate command timed out: playwright")
    if return_code:
        raise CandidateError(f"candidate command failed: {Path(argv[0]).name} ({return_code})")


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(descriptor, encoded)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class CandidateGateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], candidate_root: Path, api_port: int, web_port: int):
        self.candidate_root = candidate_root
        self.api_port = api_port
        self.web_port = web_port
        super().__init__(address, CandidateHandler)


class CandidateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: CandidateGateway

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _handle(self) -> None:
        if self.headers.get("Host") != "candidate.local.test:8443":
            self.send_error(421)
            return
        parsed = urlsplit(self.path)
        if parsed.path == "/_candidate/identity":
            release_path = self.server.candidate_root / "RELEASE.json"
            release_info = json.loads(release_path.read_text(encoding="ascii"))
            body = json.dumps({
                "schema_version": 1,
                "source_sha": release_info["source_git_commit"],
                "release_slug": release_info["release_slug"],
                "release_json_sha256": _sha(release_path),
                "artifact_digest": os.environ["PLATFORM_CANDIDATE_ARCHIVE_SHA256"],
            }, sort_keys=True, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        upstream_port = self.server.api_port if parsed.path.startswith("/api/") else self.server.web_port
        connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=30)
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in {"host", "connection", "content-length", "transfer-encoding"}}
        headers.update({"Host": "candidate.local.test:8443", "X-Forwarded-Host": "candidate.local.test:8443",
                        "X-Forwarded-Proto": "https", "X-Forwarded-For": "127.0.0.1"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 5_000_000:
                self.send_error(413)
                return
            body = self.rfile.read(size) if size else None
            connection.request(self.command, self.path, body=body, headers=headers)
            response = connection.getresponse()
            payload = response.read(16_000_001)
            if len(payload) > 16_000_000:
                self.send_error(502)
                return
            self.send_response(response.status, response.reason)
            for key, value in response.getheaders():
                if key.lower() not in {"connection", "transfer-encoding", "content-length", "server", "date"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
        except (OSError, http.client.HTTPException):
            if not self.wfile.closed:
                self.send_error(502)
        finally:
            connection.close()

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_PUT = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle


def _wait_http(url: str, *, timeout: float, env: dict[str, str]) -> None:
    import urllib.error
    import urllib.request
    deadline = time.monotonic() + timeout
    context = ssl.create_default_context()
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=3, context=context) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(1)
    raise CandidateError(f"candidate readiness timed out: {urlsplit(url).path}")


def _host_alias() -> bytes:
    hosts = Path("/etc/hosts")
    original = hosts.read_bytes()
    text = original.decode("ascii")
    if any("candidate.local.test" in line.split("#", 1)[0] for line in text.splitlines()):
        raise CandidateError("candidate hostname already exists in /etc/hosts")
    _sudo_python(
        "import os, pathlib, tempfile; p=pathlib.Path('/etc/hosts'); old=p.read_bytes(); "
        "incoming=__import__('sys').stdin.buffer.read(); "
        "assert incoming == old; t=p.with_name('.hosts-candidate-'+str(os.getpid())); "
        "t.write_bytes(old + b'\\n127.0.0.1 candidate.local.test\\n'); os.chmod(t, 0o644); "
        "os.chown(t, 0, 0); os.replace(t, p)", original
    )
    return original


def _tls_certificate(directory: Path) -> Path:
    key = directory / "candidate.key"
    certificate = directory / "candidate.crt"
    _run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=candidate.local.test",
        "-addext", "subjectAltName=DNS:candidate.local.test",
        "-addext", "basicConstraints=critical,CA:TRUE",
    ], cwd=directory, env=os.environ.copy(), timeout=30)
    os.chmod(key, 0o600)
    trusted = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
    subprocess.run(["sudo", "-n", "install", "-o", "root", "-g", "root", "-m", "0644", str(certificate), str(trusted)],
                   check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["sudo", "-n", "update-ca-certificates"], check=True, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return certificate


def _install_candidate_ca_in_chromium_nss(certificate: Path, *, home: Path) -> Path:
    database = home / ".local" / "share" / "pki" / "nssdb"
    try:
        database.mkdir(parents=True, mode=0o700)
        os.chmod(database, 0o700)
        database_arg = f"sql:{database}"
        command_options = {
            "cwd": home,
            "env": {"PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C", "LC_ALL": "C"},
            "timeout": 30,
            "check": True,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        subprocess.run(
            ["certutil", "-N", "-d", database_arg, "--empty-password"],
            **command_options,
        )
        subprocess.run(
            ["certutil", "-A", "-d", database_arg, "-n", "OldSparky candidate local",
             "-t", "P,,", "-i", str(certificate)],
            **command_options,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError("candidate browser certificate trust setup failed") from exc
    return database


def _candidate_playwright_browsers_path(runner_temp: Path) -> str:
    configured = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if not configured:
        raise CandidateError("candidate browser cache path is unavailable")
    path = Path(configured)
    if not path.is_absolute():
        raise CandidateError("candidate browser cache path is invalid")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CandidateError("candidate browser cache directory is unavailable") from exc
    if (path != resolved or not resolved.is_dir() or runner_temp not in resolved.parents):
        raise CandidateError("candidate browser cache directory is outside runner temporary storage")
    return str(resolved)


def _candidate_browser_env(
    child_env: dict[str, str], report_path: Path, *, runner_temp: Path,
    chromium_sandbox_path: Path,
) -> dict[str, str]:
    if not chromium_sandbox_path.is_absolute() or chromium_sandbox_path.name != "chrome_sandbox":
        raise CandidateError("candidate Chromium sandbox helper path is invalid")
    browser_env = dict(child_env)
    browser_env["PLAYWRIGHT_BROWSERS_PATH"] = _candidate_playwright_browsers_path(runner_temp)
    browser_env["CHROME_DEVEL_SANDBOX"] = str(chromium_sandbox_path)
    browser_env["NODE_USE_SYSTEM_CA"] = "1"
    browser_env["PLATFORM_CANDIDATE_REPORT"] = str(report_path)
    return browser_env


def _validate_report(path: Path, *, source_sha: str, release_slug: str, run_id: str,
                     fixture_receipt: Path, session_file: Path) -> tuple[dict[str, Any], str]:
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        fixture = json.loads(fixture_receipt.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise CandidateError("candidate report or cleanup receipt is unavailable") from exc
    expected = {"schema_version", "status", "source_sha", "release_slug", "run_id",
                "test_counts", "test_identity_sha256", "journeys", "cleanup_receipt_sha256",
                "public_fixture_manifest_sha256", "public_source_id"}
    if set(report) != expected or report.get("schema_version") != 1 or report.get("status") != "passed":
        raise CandidateError("candidate journey report schema or status failed")
    if report.get("source_sha") != source_sha or report.get("release_slug") != release_slug or report.get("run_id") != run_id:
        raise CandidateError("candidate journey report source identity differs")
    counts = report.get("test_counts")
    if (not isinstance(counts, dict) or set(counts) != {"total", "passed", "failed", "skipped", "flaky"}
            or counts != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
            or report.get("journeys") != REQUIRED_JOURNEYS
            or not HEX_RE.fullmatch(str(report.get("test_identity_sha256")))
            or not HEX_RE.fullmatch(str(report.get("public_fixture_manifest_sha256")))):
        raise CandidateError("candidate journey coverage is incomplete")
    if report.get("public_source_id") != "https://old-sparky.com/api/v1/content/patch-index":
        raise CandidateError("candidate public content source identity is invalid")
    if report.get("cleanup_receipt_sha256") != _sha(fixture_receipt):
        raise CandidateError("candidate cleanup receipt digest differs")
    if session_file.exists() or session_file.is_symlink():
        raise CandidateError("candidate fixture session material remains after cleanup")
    if (not isinstance(fixture, dict) or fixture.get("schema_version") != 1
            or fixture.get("source_sha") != source_sha or fixture.get("cleanup", {}).get("status") != "passed"
            or fixture.get("cleanup", {}).get("exact_created_rows_absent") is not True
            or fixture.get("cleanup", {}).get("session_file_absent") is not True):
        raise CandidateError("candidate fixture cleanup proof failed")
    return report, _sha(path)


def _acceptance_staging_paths(root: Path, release_slug: str) -> tuple[Path, Path]:
    archive_copy = root / f"{release_slug}.tar.gz"
    checksum = archive_copy.with_name(f"{archive_copy.name}.sha256")
    return archive_copy, checksum


def _candidate_test_database_url(test_password: str) -> str:
    return (
        "postgresql+asyncpg://platform_candidate:"
        f"{test_password}@127.0.0.1:5432/platformdb_test"
    )


def _candidate_postgres_server_address(service_id: str) -> str:
    if re.fullmatch(r"[a-f0-9]{64}", service_id) is None:
        raise CandidateError("candidate PostgreSQL service identity is malformed", reason_code="postgres_service_id")
    inspect_format = (
        '{{.Id}}{{"\\n"}}'
        '{{.State.Running}}{{range .NetworkSettings.Networks}}{{"\\n"}}'
        "{{.IPAddress}}{{end}}"
    )
    try:
        result = subprocess.run(
            ["docker", "inspect", "--format", inspect_format, service_id],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            reason_code="postgres_service_inspect",
        ) from exc
    if result.returncode != 0:
        raise CandidateError(
            "candidate PostgreSQL service identity is unavailable",
            reason_code="postgres_service_inspect",
        )
    rows = result.stdout.splitlines()
    if len(rows) < 2 or rows[0] != service_id or rows[1] != "true":
        raise CandidateError("candidate PostgreSQL service identity is invalid", reason_code="postgres_service_state")
    addresses = {row.strip() for row in rows[2:] if row.strip()}
    if len(addresses) != 1:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is ambiguous",
            reason_code="postgres_service_endpoint",
        )
    try:
        address = ipaddress.ip_address(next(iter(addresses)))
    except ValueError as exc:
        raise CandidateError(
            "candidate PostgreSQL service endpoint is invalid",
            reason_code="postgres_service_endpoint",
        ) from exc
    rfc1918 = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    if not isinstance(address, ipaddress.IPv4Address) or not any(address in network for network in rfc1918):
        raise CandidateError(
            "candidate PostgreSQL service endpoint is outside its private network",
            reason_code="postgres_service_endpoint",
        )
    return address.compressed


def _safe_candidate_error_line(error: Exception) -> str:
    if isinstance(error, CandidateError) and error.reason_code != "candidate_error":
        return f"candidate-acceptance: failed reason={error.reason_code}"
    return f"candidate-acceptance: failed ({type(error).__name__})"


def _validate_staged_release_artifact(
    *,
    root: Path,
    archive_copy: Path,
    checksum: Path,
    app: Path,
    validator: Path,
    release_slug: str,
    expected_source_sha: str,
    owner: int,
    group: int,
) -> None:
    try:
        subprocess.run(
            [
                "sudo", "-n", "chown", "root:root", str(root), str(archive_copy),
                str(checksum), str(app),
            ],
            check=True,
            timeout=30,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                "sudo", "-n",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
            ],
            check=True,
            timeout=120,
        )
        subprocess.run(
            [
                "sudo", "-n",
                "/usr/bin/python3",
                "-I",
                str(validator),
                "--artifact", str(archive_copy), "--checksum", str(checksum),
                "--release-slug", release_slug, "--expected-source-commit", expected_source_sha,
                "--extract-to", str(app),
            ],
            check=True,
            timeout=180,
        )
    finally:
        try:
            subprocess.run(
                ["sudo", "-n", "chown", f"{owner}:{group}", str(root)],
                check=True,
                timeout=30,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            subprocess.run(
                ["sudo", "-n", "chown", "-R", f"{owner}:{group}", str(app)],
                check=True,
                timeout=120,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )


def run_acceptance(args: argparse.Namespace) -> None:
    _validate_candidate_acceptance_ci_identity(args)
    archive = args.release_archive.resolve(strict=True)
    if archive.stat().st_size > MAX_ARCHIVE_BYTES or _sha(archive) != args.archive_sha256:
        raise CandidateError("candidate archive digest or size is invalid")
    if not SHA_RE.fullmatch(args.expected_source_sha) or not SLUG_RE.fullmatch(args.release_slug):
        raise CandidateError("candidate release identity is malformed")
    postgres_service_id = os.environ.get("PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID", "")
    postgres_server_address = _candidate_postgres_server_address(postgres_service_id)
    runner_temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    root = Path(tempfile.mkdtemp(prefix=".candidate-acceptance-work-", dir=runner_temp))
    os.chmod(root, 0o700)
    owner = os.geteuid()
    validator = Path(__file__).resolve().with_name("platform_validate_release_artifact.py")
    archive_copy, checksum = _acceptance_staging_paths(root, args.release_slug)
    checksum.write_text(f"{args.archive_sha256}  {archive_copy.name}\n", encoding="ascii")
    shutil.copyfile(archive, archive_copy)
    app = root / "app"
    app.mkdir(mode=0o700)
    try:
        _validate_staged_release_artifact(
            root=root,
            archive_copy=archive_copy,
            checksum=checksum,
            app=app,
            validator=validator,
            release_slug=args.release_slug,
            expected_source_sha=args.expected_source_sha,
            owner=owner,
            group=os.getegid(),
        )
    except Exception:
        shutil.rmtree(root)
        raise
    for path in (archive_copy, checksum):
        path.unlink()
    candidate = app / args.release_slug
    release_file = candidate / "RELEASE.json"
    metadata = json.loads(release_file.read_text(encoding="ascii"))
    if metadata.get("source_git_commit") != args.expected_source_sha or metadata.get("release_slug") != args.release_slug:
        raise CandidateError("candidate extracted manifest identity differs")
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise CandidateError("candidate archive is oversized")

    venv = root / "venv"
    _run([sys.executable, "-m", "venv", str(venv)], cwd=candidate, env=os.environ.copy(), timeout=60)
    _run([str(venv / "bin" / "pip"), "install", "--no-index", "--find-links", str(candidate / "wheelhouse"),
          "--requirement", str(candidate / "requirements-platform.freeze.txt")], cwd=candidate,
         env=os.environ.copy(), timeout=600)

    test_password = "candidate-ci-only-password"
    db_url = _candidate_test_database_url(test_password)
    redis_url = "redis://127.0.0.1:6379/15"
    run_id = f"{args.github_run_id}-{args.github_run_attempt}"
    chromium_sandbox_runtime_token = secrets.token_hex(16)
    fixture_dir = root / "public-fixture"
    manifest_path = fixture_dir / "manifest.json"
    report_path = root / "journeys.json"
    receipt_path = root / "fixture-cleanup.json"
    session_path = root / "session-state.json"
    child_env = {
        "PATH": f"{venv / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(root), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(candidate),
        "PLATFORM_ROOT_DIR": str(candidate), "PLATFORM_APP_DIR": str(root),
        "PLATFORM_SHARED_DIR": str(root), "PLATFORM_PYTHON_BIN": str(venv / "bin" / "python"),
        "PLATFORM_NODE_BIN": shutil.which("node") or "/usr/bin/node",
        "PLATFORM_ENVIRONMENT": "test", "PLATFORM_LOG_LEVEL": "WARNING",
        "PLATFORM_DATABASE_URL": db_url, "PLATFORM_DB_SCHEMA": "platform",
        "PLATFORM_REDIS_URL": redis_url,
        "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/14",
        "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/13",
        "PLATFORM_WEB_ORIGIN": ORIGIN, "PLATFORM_COOKIE_SECURE": "true",
        "PLATFORM_SECRET_KEY": secrets.token_urlsafe(48),
        "PLATFORM_SESSION_COOKIE_NAME": "__Host-platform_candidate_session",
        "PLATFORM_TURNSTILE_MODE": "off", "PLATFORM_CSRF_ENABLED": "true",
        "PLATFORM_AUTH_RATE_LIMIT_ENABLED": "false", "PLATFORM_PUBLIC_REGISTRATION_ENABLED": "false",
        "PLATFORM_API_HOST": "127.0.0.1", "PLATFORM_API_PORT": "8010",
        "PLATFORM_API_WORKERS": "1", "PLATFORM_API_FORWARDED_ALLOW_IPS": "127.0.0.1",
        "PLATFORM_WEB_BIND_HOST": "127.0.0.1", "PLATFORM_WEB_PORT": "3000",
        "PLATFORM_WEB_WORKERS": "1", "PLATFORM_API_INTERNAL_ORIGIN": "http://127.0.0.1:8010",
        "PLATFORM_WEB_SERVER_AUTH_TRANSPORT": "node", "PLATFORM_WEB_NEXT_COMPRESSION": "false",
        "PLATFORM_CANDIDATE_SOURCE_SHA": args.expected_source_sha,
        "PLATFORM_CANDIDATE_RUN_ID": run_id, "PLATFORM_CANDIDATE_ROOT": str(candidate),
        "PLATFORM_CANDIDATE_ORIGIN": ORIGIN,
        "PLATFORM_CANDIDATE_FIXTURE_RECEIPT": str(receipt_path),
        "PLATFORM_CANDIDATE_SESSION_FILE": str(session_path),
        "PLATFORM_CANDIDATE_REPORT": str(report_path),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR": str(fixture_dir),
        "PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST": str(manifest_path),
        "PLATFORM_CANDIDATE_ARCHIVE_SHA256": args.archive_sha256,
    }
    fixture_env = dict(child_env)
    fixture_env["PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR"] = postgres_server_address
    processes: list[subprocess.Popen[bytes]] = []
    gateway: CandidateGateway | None = None
    fixture_setup_started = False
    fixture_cleanup_complete = False
    gateway_thread: threading.Thread | None = None
    hosts_original: bytes | None = None
    trusted_ca = Path("/usr/local/share/ca-certificates/oldsparky-candidate-local.crt")
    # The harness and Playwright contract come from the authenticated P
    # checkout that launched this job. The served API/web runtime remains the
    # exact archive selected above (E for --role baseline).
    fixture = Path(__file__).resolve().with_name("platform_candidate_qa_fixtures.py")
    chromium_sandbox_installed = False
    chromium_sandbox_path: Path | None = None
    browser_process_state = {"process_group_empty": True}
    try:
        # Chromium keeps its normal namespace sandbox. Its pinned set-id helper
        # lives outside runner-writable storage and is removed after the browser
        # process group exits.
        chromium_sandbox_path = _install_candidate_chromium_sandbox(
            candidate, run_id=run_id, role=args.role,
            runtime_token=chromium_sandbox_runtime_token, runner_temp=runner_temp,
        )
        chromium_sandbox_installed = True
        browser_env = _candidate_browser_env(
            child_env, report_path, runner_temp=runner_temp,
            chromium_sandbox_path=chromium_sandbox_path,
        )
        # Establish browser trust before migrations or candidate services start.
        # The certificate trust DB is scoped to this run's private HOME.
        hosts_original = _host_alias()
        cert = _tls_certificate(root)
        _install_candidate_ca_in_chromium_nss(cert, home=root)
        _run([str(venv / "bin" / "python"), "-m", "alembic", "upgrade", "head"], cwd=candidate,
             env=child_env, timeout=600)
        api = subprocess.Popen([str(candidate / "tools" / "platform_run_api.sh")], cwd=candidate,
                               env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(api)
        web = subprocess.Popen([str(candidate / "tools" / "platform_run_web.sh")], cwd=candidate,
                               env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
        processes.append(web)
        _wait_http("http://127.0.0.1:8010/api/v1/health/ready", timeout=90, env=child_env)
        _wait_http("http://127.0.0.1:3000/", timeout=90, env=child_env)
        gateway = CandidateGateway(("127.0.0.1", 8443), candidate, 8010, 3000)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, root / "candidate.key")
        def require_candidate_sni(_socket: ssl.SSLSocket, server_name: str | None, _context: ssl.SSLContext) -> None:
            if server_name != "candidate.local.test":
                raise ssl.SSLError("candidate TLS SNI identity mismatch")
        tls.set_servername_callback(require_candidate_sni)
        gateway.socket = tls.wrap_socket(gateway.socket, server_side=True)
        gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        gateway_thread.start()
        _wait_http(f"{ORIGIN}/_candidate/identity", timeout=15, env=child_env)

        _run([sys.executable, str(fixture), "fetch-public", "--output-dir", str(fixture_dir),
              "--manifest", str(manifest_path), "--expected-source-sha", args.expected_source_sha,
              "--run-id", run_id], cwd=candidate, env=fixture_env, timeout=120)
        fixture_setup_started = True
        _run([str(venv / "bin" / "python"), str(fixture), "prepare", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=120)
        web_dir = Path(__file__).resolve().parents[1] / "apps" / "platform_web"
        _run_browser_tests(
            [str(web_dir / "node_modules" / ".bin" / "playwright"), "test", "--config",
             "tests/candidate-release/playwright.config.ts"],
            cwd=web_dir, env=browser_env, timeout=2400, state=browser_process_state,
        )
        _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
              "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180)
        fixture_cleanup_complete = True
        _run([str(venv / "bin" / "python"), str(fixture), "finalize-report", "--receipt", str(receipt_path),
              "--report", str(report_path), "--expected-source-sha", args.expected_source_sha,
              "--expected-marker", run_id, "--session-file", str(session_path)], cwd=candidate,
             env=fixture_env, timeout=60)
        report, report_digest = _validate_report(report_path, source_sha=args.expected_source_sha,
                                                 release_slug=args.release_slug, run_id=run_id,
                                                 fixture_receipt=receipt_path, session_file=session_path)
        public_manifest_digest = _sha(manifest_path)
        receipt = {
            "schema_version": 1,
            "kind": "platform-candidate-acceptance",
            "status": "passed",
            "source_sha": args.expected_source_sha,
            "release_slug": args.release_slug,
            "artifact_sha256": args.archive_sha256,
            "outer_artifact_id": args.outer_artifact_id,
            "outer_artifact_digest": args.outer_artifact_digest,
            "workflow_run_id": args.github_run_id,
            "workflow_run_attempt": args.github_run_attempt,
            "classifier_run_id": args.classifier_run_id,
            "classifier_run_attempt": args.classifier_run_attempt,
            "security_provenance_digest": args.security_provenance_digest or None,
            "baseline_runtime_proof_digest": args.baseline_runtime_proof_digest or None,
            "public_source_id": report["public_source_id"],
            "public_fixture_manifest_sha256": public_manifest_digest,
            "journey_report_sha256": report_digest,
            "cleanup_receipt_sha256": _sha(receipt_path),
            "journeys": REQUIRED_JOURNEYS,
            "test_counts": report["test_counts"],
            "checks": {
                "artifact_identity": "passed", "isolated_database_migration": "passed",
                "candidate_api_and_web": "passed", "canonical_tls_and_sni": "passed",
                "candidate_static_assets": "passed", "public_patch_source": "passed",
                "public_icon_reachability": "passed", "authenticated_user_journeys": "passed",
                "fixture_cleanup": "passed",
            },
        }
        _write_private_json(args.receipt_output, receipt)
    finally:
        cleanup_errors: list[str] = []
        if fixture_setup_started and not fixture_cleanup_complete and receipt_path.exists():
            try:
                _run([str(venv / "bin" / "python"), str(fixture), "cleanup", "--marker", run_id,
                      "--receipt", str(receipt_path)], cwd=candidate, env=fixture_env, timeout=180)
            except Exception:
                cleanup_errors.append("fixture cleanup could not prove absence")
        if gateway:
            try:
                gateway.shutdown()
            except Exception:
                cleanup_errors.append("candidate gateway shutdown failed")
            try:
                gateway.server_close()
            except Exception:
                cleanup_errors.append("candidate gateway socket close failed")
        for process in reversed(processes):
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=10)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        cleanup_errors.append("candidate service process did not exit")
                except Exception:
                    cleanup_errors.append("candidate service process cleanup failed")
        for secret in (session_path,):
            try:
                secret.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                cleanup_errors.append("candidate session secret cleanup failed")
        if hosts_original is not None:
            try:
                _sudo_python(
                    "import os, pathlib; p=pathlib.Path('/etc/hosts'); incoming=__import__('sys').stdin.buffer.read(); "
                    "t=p.with_name('.hosts-candidate-restore-'+str(os.getpid())); t.write_bytes(incoming); "
                    "os.chmod(t, 0o644); os.chown(t, 0, 0); os.replace(t, p)", hosts_original
                )
            except Exception:
                cleanup_errors.append("candidate hosts alias restoration failed")
        try:
            subprocess.run(["sudo", "-n", "rm", "-f", "--", str(trusted_ca)], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["sudo", "-n", "update-ca-certificates"], check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
            cleanup_errors.append("candidate CA cleanup failed")
        if not browser_process_state["process_group_empty"]:
            cleanup_errors.append("candidate browser processes did not exit; sandbox helper retained")
        elif chromium_sandbox_installed:
            try:
                _cleanup_candidate_chromium_sandbox(
                    run_id=run_id, role=args.role, runtime_token=chromium_sandbox_runtime_token
                )
            except Exception:
                cleanup_errors.append("candidate Chromium sandbox helper cleanup failed")
        if browser_process_state["process_group_empty"]:
            shutil.rmtree(root, ignore_errors=True)
        else:
            cleanup_errors.append("candidate acceptance workspace retained for live browser processes")
        if cleanup_errors:
            raise CandidateError("candidate acceptance cleanup failed: " + "; ".join(cleanup_errors))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--release-slug", required=True)
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--workflow-mode", choices=("deploy", "recovery-deploy", "baseline-reconcile"), required=True)
    parser.add_argument("--outer-artifact-id", required=True)
    parser.add_argument("--outer-artifact-digest", required=True)
    parser.add_argument("--github-run-id", required=True)
    parser.add_argument("--github-run-attempt", required=True)
    parser.add_argument("--classifier-run-id", required=True)
    parser.add_argument("--classifier-run-attempt", required=True)
    parser.add_argument("--security-provenance-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-digest", required=True)
    parser.add_argument("--baseline-runtime-proof-required", choices=("true", "false"), default=None)
    parser.add_argument("--role", choices=("target", "baseline"), default="target")
    parser.add_argument("--receipt-output", type=Path, required=True)
    args = parser.parse_args()
    try:
        for field in ("archive_sha256", "outer_artifact_digest"):
            if not HEX_RE.fullmatch(getattr(args, field).removeprefix("sha256:")):
                raise CandidateError(f"{field} is malformed")
        if args.security_provenance_digest and not HEX_RE.fullmatch(args.security_provenance_digest.removeprefix("sha256:")):
            raise CandidateError("security_provenance_digest is malformed")
        _validate_baseline_runtime_proof_policy(
            args.workflow_mode,
            args.baseline_runtime_proof_digest,
            args.baseline_runtime_proof_required,
        )
        if args.workflow_mode in {"deploy", "recovery-deploy"} and not args.security_provenance_digest:
            raise CandidateError("candidate release lacks exact security provenance")
        if not args.receipt_output.is_absolute() or args.receipt_output.exists() or args.receipt_output.is_symlink():
            raise CandidateError("candidate receipt output must be absolute and fresh")
        run_acceptance(args)
        return 0
    except (CandidateError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        print(_safe_candidate_error_line(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
