#!/usr/bin/env python3
"""Filesystem, provenance, locking, and privilege boundaries for live QA."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import grp
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import secrets
import selectors
import signal
import shutil
import stat

# Every subprocess call below uses a fixed executable, component argv, and no shell.
import subprocess  # nosec B404
import sys
# Trusted QA tools are loaded from an immutable payload.  Prevent dynamic
# sibling imports below from creating bytecode inside that payload, even when
# a caller forgets Python's -B flag.
sys.dont_write_bytecode = True
import tarfile
import tempfile
import time
from typing import Callable, Iterable, Iterator, Mapping, NamedTuple
import urllib.error
import urllib.request
import zipfile
from uuid import UUID, uuid4


APP_DIR = Path("/opt/oldsparky/platform")
TRUSTED_REPO_ROOT = Path("/root/old_sparky")
TRUSTED_PLATFORM_ROOT = TRUSTED_REPO_ROOT / "platform"
TRUSTED_TOOLS_ROOT = TRUSTED_PLATFORM_ROOT / "tools"
TRUSTED_SECRET_ROOT = Path("/root/.oldsparky/liveqa")
TRUSTED_PAYLOAD_ROOT = TRUSTED_SECRET_ROOT / "releases"
TRUSTED_ACTIVE_MANIFEST = TRUSTED_SECRET_ROOT / "active-manifest.json"
TRUSTED_ACTIVE_POINTER = TRUSTED_SECRET_ROOT / "active"
TRUSTED_FAILURE_DIAGNOSTICS_ROOT = TRUSTED_SECRET_ROOT / "diagnostics"
LIVE_USER_CLEANUP_ABSENCE_RECEIPT = (
    TRUSTED_SECRET_ROOT / "live-user-cleanup-absence.json"
)
LIVE_USER_CLEANUP_ABSENCE_FILE = "cleanup-absence.json"
LIVE_QA_USER = "oldsparky-liveqa"
RUNNER_CACHE_ROOT = Path("/var/lib/oldsparky-liveqa")
BUILD_NODE_ROOT = Path("/var/lib/oldsparky-build")
RUN_GATE_ROOT = Path("/run/oldsparky-liveqa")
LIVE_QA_SYSTEMD_UNIT = "oldsparky-liveqa-browser.service"
LIVE_QA_RUNTIME_PROBE_TIMEOUT_SECONDS = 45.0
LIVE_QA_CHILD_CAPTURE_TIMEOUT_SECONDS = 300.0
PUBLIC_BROWSER_QA_TIMEOUT_SECONDS = 1500.0
LIVE_USER_BROWSER_TIMEOUT_SECONDS = 1500.0
LIVE_QA_CHILD_CAPTURE_BYTES = 64 * 1024
LIVE_QA_CHILD_MARKER_RE = re.compile(
    r"LIVE_QA_CHILD_DIAGNOSTIC schema=(1|2) kind=(none|playwright_cli_usage|"
    r"node_module_missing|browser_executable_missing|browser_launch_error|"
    r"child_timeout|cleanup_failure|failure_report_unavailable|failure_report_published|unclassified) stdout_bytes=([0-9]{1,16}) "
    r"stderr_bytes=([0-9]{1,16}) truncated=(true|false) child_exit=([0-9]{1,3})"
    r"(?: failure_reason=(identity_summary_unavailable|private_store_unavailable|private_store_available) "
    r"failure_summary=([A-Za-z0-9_-]{1,16384}|none))?\n"
)
LIVE_QA_CGROUP = Path("/sys/fs/cgroup/system.slice") / LIVE_QA_SYSTEMD_UNIT
APPARMOR_RESTRICT_USERNS = Path(
    "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
)
UNPRIVILEGED_USERNS_CLONE = Path("/proc/sys/kernel/unprivileged_userns_clone")
APPARMOR_PROFILES = Path("/sys/kernel/security/apparmor/profiles")
LIVE_QA_APPARMOR_PROFILES = (
    "oldsparky-liveqa-chromium (unconfined)",
    "oldsparky-liveqa-chromium-headless (unconfined)",
)
NODE_VERSION = "26.3.1"
NODE_ARCHIVE_NAME = f"node-v{NODE_VERSION}-linux-x64.tar.xz"
NODE_ARCHIVE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/{NODE_ARCHIVE_NAME}"
NODE_ARCHIVE_SHA256 = "55647180e4ae58ffeaa3294e89aa4abda7c371dfbd64b44cbdb022980177aae0"
NODE_ARCHIVE_SIZE = 33_252_032
PLAYWRIGHT_ARCHIVES = (
    (
        "chromium-1228",
        "https://storage.googleapis.com/chrome-for-testing-public/149.0.7827.55/linux64/chrome-linux64.zip",
        "13113b963ac22fffdad898a677591028e4397c46c1daa9e61811258eed6e35b5",
        185_646_494,
    ),
    (
        "chromium_headless_shell-1228",
        "https://storage.googleapis.com/chrome-for-testing-public/149.0.7827.55/linux64/chrome-headless-shell-linux64.zip",
        "410c9407d5de3fea80d9398666be06f2aa09154a3fa7b327dc254e336bb4c4b7",
        119_778_157,
    ),
    (
        "webkit-2311",
        "https://cdn.playwright.dev/builds/webkit/2311/webkit-ubuntu-24.04.zip",
        "b15753f528e990ca941cbd6d0c61a5dac09abcf04cbd8969ea077f1901aeac92",
        105_839_953,
    ),
    (
        "ffmpeg-1011",
        "https://cdn.playwright.dev/builds/ffmpeg/1011/ffmpeg-linux.zip",
        "ebc74fc5b94830176a3c2914ae96bd8bc7f6a91f4f33890230f84a172ee61ccc",
        2_376_500,
    ),
)
PINNED_ARCHIVE_IDS = frozenset(archive[0] for archive in PLAYWRIGHT_ARCHIVES)
PINNED_ARCHIVE_FAILURE_CLASSES = frozenset(
    {
        "download",
        "redirect",
        "size",
        "checksum",
        "extraction",
        "archive-validation",
        "io",
    }
)
CHROMIUM_SANDBOX_RELATIVE = Path("browsers/chromium-1228/chrome-linux64/chrome_sandbox")
CHROMIUM_SANDBOX_SIZE = 15232
CHROMIUM_SANDBOX_SHA256 = (
    "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
)
LEGACY_FALLBACK_RUNTIME_COMMIT = "4a04b2dffaf0d02c2d3910e7ba28dca9b89de209"
LEGACY_FALLBACK_NODE_ARCHIVE_SHA256 = (
    "55647180e4ae58ffeaa3294e89aa4abda7c371dfbd64b44cbdb022980177aae0"
)
LEGACY_FALLBACK_PACKAGE_LOCK_SHA256 = (
    "bbfe1a66cc39665cffac0b59672877716f53785b92dbb09ff921a2627300f92f"
)
LEGACY_FALLBACK_PLAYWRIGHT_BROWSERS_SHA256 = (
    "ee39bc924bc3d1bd895626c2910f1292d109bbfeeb5abd113acb45e1951cc942"
)
LEGACY_FALLBACK_CHROMIUM_SANDBOX_SIZE = 15232
LEGACY_FALLBACK_CHROMIUM_SANDBOX_SHA256 = (
    "4f21eddabe22d24f83b907f9404cb331135acf2d5064292aed106c7794578cb3"
)
LEGACY_COMPACTION_EVENT = "live_qa_fallback_runtime_compaction"
CHROMIUM_ARCHIVE_RETAINED_PATHS = frozenset(
    {PurePosixPath("chrome-linux64/chrome_sandbox")}
)
LIVE_QA_BROWSER_ROOTS = frozenset(
    {"chromium-1228", "chromium_headless_shell-1228", "webkit-2311", "ffmpeg-1011"}
)
STATE_NAME_PATTERN = re.compile(r"^live-user-qa\.[A-Za-z0-9]{6}$")
SETUP_NAME_PATTERN = re.compile(r"^\.live-user-qa\.setup-[0-9a-f]{32}$")
PUBLIC_GATE_NAME_PATTERN = re.compile(r"^public-live-qa\.[a-z0-9_]{8}$")
LIVE_BROWSER_FAILURE_REPORT_NAME_PATTERN = re.compile(
    r"^public-live-qa\.[a-z0-9_]{8}\.failure-v(?:[124])\.json$"
)
LIVE_BROWSER_FAILURE_TEMP_NAME_PATTERN = re.compile(
    r"^\.public-live-qa\.[a-z0-9_]{8}\.failure-v(?:[124])\.json\.[0-9a-f]{32}\.tmp$"
)
LIVE_USER_FAILURE_REPORT_NAME_PATTERN = re.compile(
    r"^live-user-qa\.[A-Za-z0-9]{6}\.failure-v3\.json$"
)
LIVE_USER_FAILURE_TEMP_NAME_PATTERN = re.compile(
    r"^\.live-user-qa\.[A-Za-z0-9]{6}\.failure-v3\.json\.[0-9a-f]{32}\.tmp$"
)
PUBLICATION_TEMP_PATTERN = re.compile(r"^\.(?:inventory|phase)\.json\.[a-z0-9_]{8}$")
MARKER_PATTERN = re.compile(r"^liveqa-[a-z0-9-]{6,56}$")
COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
RUNTIME_NAME_PATTERN = re.compile(r"^runtime-([0-9a-f]{40})$")
RUNTIME_TOMBSTONE_NAME_PATTERN = re.compile(
    r"^\.runtime-([0-9a-f]{40})\.pruning-([0-9a-f]{32})$"
)
DIGEST_PATTERN = re.compile(r"^[0-9a-f]{64}$")
UUID_PATTERN = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
MAX_JSON_BYTES = 64 * 1024
MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES = 256 * 1024
PROVIDER_RECOVERY_SOURCE_SHA = "19603dfff122386726313c86b0350812ebbe8cca"
MAX_ACTIVE_MANIFEST_BYTES = 256 * 1024
MAX_LIVE_QA_BUNDLE_AGE_SECONDS = 4 * 60 * 60
MAX_LIVE_QA_BUNDLE_FUTURE_SKEW_SECONDS = 60
LIVE_QA_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9]"
    r"(?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
MAX_ZIP_ENTRIES = 20_000
MAX_ZIP_MEMBER_BYTES = 768 * 1024 * 1024
MAX_ZIP_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_ZIP_SYMLINK_BYTES = 4 * 1024
MAX_RUNTIME_COMPACTION_ENTRIES = 20_000
MAX_RUNTIME_COMPACTION_INTENT_BYTES = 8 * 1024 * 1024
MAX_RUNTIME_COMPACTION_RECORD_BYTES = 16 * 1024
MAX_TAR_ENTRIES = 20_000
MAX_TAR_MEMBER_BYTES = 768 * 1024 * 1024
MAX_TAR_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
MAX_NPM_FILE_BYTES = 256 * 1024 * 1024
LOCK_ENV_NAME = "PLATFORM_LIVE_QA_LOCK_FD"
RELEASE_LOCK_PATH = Path("/run/lock/oldsparky-platform-release.lock")
STATE_PHASE_FILE = "phase.json"
STATE_PHASE_SETUP = "setup"
STATE_PHASE_ROOT = "root-prepared"
STATE_PHASE_BROWSER_READY = "browser-ready"
STATE_PHASE_BROWSER_PUBLISHED = "browser-published"
ROOT_STATE_PHASES = frozenset(
    {
        STATE_PHASE_ROOT,
        STATE_PHASE_BROWSER_READY,
        STATE_PHASE_BROWSER_PUBLISHED,
    }
)
TRUSTED_WRAPPERS = frozenset(
    {
        "platform_live_browser_qa.sh",
        "platform_live_user_qa.sh",
        "platform_manual_live_auth_qa.sh",
        "platform_provision_live_csp_qa.sh",
    }
)
TRUSTED_RECOVERY_WRAPPERS = frozenset(
    {
        "platform_live_browser_qa.sh",
        "platform_live_user_qa.sh",
    }
)
PRODUCTION_IDENTITY_NAMES = frozenset(
    {
        "oldsparky",
        "oldsparky-platform",
        "oldsparky-api",
        "oldsparky-web",
        "oldsparky-worker",
    }
)
REQUIRED_PRODUCTION_IDENTITY_NAMES = frozenset({"oldsparky-platform"})
PASSTHROUGH_ENV = frozenset(
    {
        "CI",
        "PLATFORM_APP_DIR",
        "PLATFORM_LIVE_CSP_QA_BUNDLE",
        # These values are checked against the active immutable payload
        # before a trusted wrapper is re-executed under the machine lock.
        # Keep them across that one re-exec so installed helpers do not fall
        # back to the source checkout or lose their target binding.
        "PLATFORM_LIVE_QA_INSTALL_ROOT",
        "PLATFORM_LIVE_QA_TARGET_SHA",
        "PLATFORM_LIVE_QA_RUNNER_SHA",
        "PLATFORM_LIVE_QA_MARKER_SHA256",
        "PLATFORM_LIVE_USER_QA_MARKER",
        "PLATFORM_RELEASE_LOCK_SUPERVISED",
        "PLAYWRIGHT_LIVE_BASE_URL",
    }
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
LIVE_BROWSER_COUNTS_FILE = "live-counts-v1.json"
LIVE_BROWSER_COUNTS_MAX_BYTES = 1024
LIVE_PUBLIC_FAILURE_LOGICAL_TOTAL_MAX = 4096
LIVE_BROWSER_FAILURES_FILE = "live-failures-v2.json"
LIVE_BROWSER_FAILURE_IDENTITIES_FILE = "live-failure-identities-v1.json"
LIVE_USER_FAILURES_FILE = "live-user-failures-v3.json"
LIVE_BROWSER_FAILURES_MAX_BYTES = 16 * 1024
LIVE_BROWSER_FAILURE_SUMMARY_MAX_RECORDS = 128
LIVE_BROWSER_FAILURE_SUMMARY_MAX_TOKEN_CHARS = 16 * 1024
LIVE_BROWSER_FAILURES_STORE_MAX_FILES = 10
LIVE_BROWSER_FAILURES_RETENTION_SECONDS = 7 * 24 * 60 * 60
LIVE_BROWSER_PAGE_ERROR_CLASSES = frozenset(
    {
        "Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError",
        "URIError", "EvalError", "AggregateError", "DOMException", "unknown",
    }
)
LIVE_BROWSER_PAGE_ERROR_ROUTES = frozenset(
    {"home", "patch", "tournaments", "other", "unknown"}
)
LIVE_BROWSER_IMAGE_INVENTORY_ROUTES = frozenset({"home", "patch", "tournaments"})
LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT = 512
LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_ENTRIES = 16
LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_EVENTS = 64
LIVE_BROWSER_REQUEST_FAILURE_MAX_ENTRIES = 32
LIVE_USER_BROWSER_GATE_MAX_EVENTS = 32
LIVE_USER_BROWSER_GATE_MAX_COUNT = 255
LIVE_USER_BROWSER_GATE_KINDS = frozenset(
    {"csp_violation", "csp_console", "forbidden_request", "page_error", "request_failed"}
)
LIVE_USER_BROWSER_GATE_COUNT_FIELDS = (
    "csp_violation", "csp_console", "forbidden_request", "page_error", "request_failed"
)
LIVE_USER_BROWSER_GATE_DIRECTIVES = frozenset(
    {
        "base-uri", "connect-src", "default-src", "font-src", "form-action",
        "frame-ancestors", "frame-src", "img-src", "media-src", "object-src",
        "script-src", "style-src", "upgrade-insecure-requests", "other",
    }
)
LIVE_USER_BROWSER_GATE_RESOURCE_TYPES = frozenset(
    {"document", "image", "stylesheet", "script", "font", "media", "xhr", "fetch", "other"}
)
LIVE_USER_BROWSER_GATE_METHODS = frozenset(
    {"DELETE", "GET", "HEAD", "OPTIONS", "OTHER", "PATCH", "POST", "PUT"}
)
LIVE_USER_BROWSER_GATE_ROUTES = frozenset(
    {
        "account", "api_profile", "api_session", "api_tournament", "external", "home",
        "other", "static", "tournament", "unknown",
    }
)
LIVE_USER_BROWSER_GATE_FAILURE_CLASSES = frozenset(
    {"aborted", "cancelled", "connection", "dns", "other", "timeout", "tls"}
)
LIVE_USER_BROWSER_GATE_ORIGIN_FAMILIES = frozenset({
    "app_origin", "cloudflare_analytics", "other_external",
})
RETAINED_BROWSER_GATE_ORIGIN_FAMILIES = LIVE_USER_BROWSER_GATE_ORIGIN_FAMILIES | frozenset({
    "google_ads", "google_fundingchoices", "google_csi",
})
LIVE_USER_BROWSER_GATE_CONTEXT_ROLES = frozenset({"organizer", "player", "roster"})
LIVE_USER_BROWSER_GATE_CHECKPOINTS = frozenset({
    "setup", "profile", "registration", "ready_check", "assignment",
    "bracket", "score", "logout",
})
LIVE_BROWSER_PAGE_ERROR_ASSET_BASENAME = re.compile(
    r"^(?:[a-z0-9][a-z0-9_-]{12}|turbopack-[a-z0-9_-]{13})\.js$"
)
LIVE_BROWSER_FAILURE_REPORT_EXIT = 42
LIVE_BROWSER_FAILURE_COUNTS_EXIT = 43
PATCH_OWNER_SECTION_FAILURE_IDS = frozenset({
    "patch_owner_sections_slot_1",
    "patch_owner_sections_slot_2",
    "patch_owner_sections_slot_3",
    "patch_owner_sections_slot_4",
})
LEGACY_PATCH_OWNER_SECTION_FAILURE_ID = "patch_owner_sections"
PATCH_OWNER_SECTION_READER_IDS = PATCH_OWNER_SECTION_FAILURE_IDS | frozenset({
    LEGACY_PATCH_OWNER_SECTION_FAILURE_ID,
})
LIVE_BROWSER_FAILURE_DIAGNOSTIC_NAMES = frozenset(
    {
        "route_root_overflow",
        "route_info_overflow",
        "route_tournaments_overflow",
        "route_tournaments_new_overflow",
        "route_profile_me_overflow",
        "route_profile_lisalexy_overflow",
        "chromium_sandbox",
        "csp_nonce_rotation",
        "csp_negative_probes",
        "tournament_hub",
        "tournament_catalog_containment",
        "tournament_detail_bracket",
        "admin_anonymous_protection",
        "home_steps_overflow",
        "contact_recipient_privacy",
        "objective_icons",
        LEGACY_PATCH_OWNER_SECTION_FAILURE_ID,
        *PATCH_OWNER_SECTION_FAILURE_IDS,
        "analytics_csp",
        "image_csp_hosts",
    }
)
LIVE_BROWSER_FAILURE_SOURCE_FILES = {
    "tests/smoke/live-launch.spec.ts": "runtime/web/tests/smoke/live-launch.spec.ts",
    "tests/support/live-qa-sandbox.ts": "runtime/web/tests/support/live-qa-sandbox.ts",
}
LIVE_USER_FAILURE_SOURCE_FILES = {
    "tests/smoke/live-user-journey.spec.ts":
        "runtime/web/tests/smoke/live-user-journey.spec.ts",
}
LIVE_USER_FAILURE_OPERATIONS = {
    "tournament_create": ("POST", 201),
    "tournament_status": ("PATCH", 200),
    "invite_create": ("POST", 201),
    "invite_claim": ("POST", 201),
    "tournament_join": ("POST", 201),
    "ready_check_start": ("POST", 201),
    "ready_check_vote": ("POST", 200),
    "ready_check_close": ("POST", 200),
    "captain_round_start": ("POST", 201),
    "assignment_start": ("POST", 202),
    "assignment_state": ("GET", 200),
    "assignment_publish": ("POST", 200),
    "assignment_lock": ("POST", 200),
    "bracket_read": ("GET", 200),
    "match_schedule": ("PATCH", 200),
    "tournament_read": ("GET", 200),
}
LIVE_BROWSER_COUNTS_RUN_STATUSES = frozenset(
    {"passed", "failed", "timedout", "interrupted"}
)
LIVE_BROWSER_COUNT_FIELDS = (
    "logical_total",
    "logical_pass",
    "logical_fail",
    "logical_expected_fail",
    "logical_flaky",
    "logical_skip",
    "logical_interrupted",
    "attempt_total",
    "attempt_pass",
    "attempt_fail",
    "attempt_skip",
    "attempt_interrupted",
    "attempt_timedout",
)
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_machine_lock_name = "platform_live_qa_machine_lock"
try:
    _machine_lock_module = importlib.import_module(_machine_lock_name)
except ModuleNotFoundError as exc:
    if exc.name != _machine_lock_name:
        raise
    _machine_lock_path = Path(__file__).resolve().with_name(
        "platform_live_qa_machine_lock.py"
    )
    _machine_lock_spec = importlib.util.spec_from_file_location(
        _machine_lock_name, _machine_lock_path
    )
    if _machine_lock_spec is None or _machine_lock_spec.loader is None:
        raise ImportError("live QA machine lock helper is unavailable") from exc
    _machine_lock_module = importlib.util.module_from_spec(_machine_lock_spec)
    sys.modules[_machine_lock_name] = _machine_lock_module
    _machine_lock_spec.loader.exec_module(_machine_lock_module)
GuardError = _machine_lock_module.GuardError


def pinned_archive_failure_class(error: BaseException) -> str:
    """Project a pinned archive failure onto a closed, non-sensitive enum."""

    if not isinstance(error, GuardError):
        return "archive-validation"
    message = str(error)
    if message.endswith(" download failed"):
        return "download"
    if "redirected unexpectedly" in message:
        return "redirect"
    if (
        "size" in message
        or "exceeds its bound" in message
        or "extraction limit" in message
    ):
        return "size"
    if "checksum" in message or "digest" in message:
        return "checksum"
    if "extraction failed" in message:
        return "extraction"
    return "archive-validation"


class PinnedArchiveError(GuardError):
    """A safe, bounded classification for one pinned browser archive failure."""

    def __init__(self, archive_id: str, failure_class: str) -> None:
        if archive_id not in PINNED_ARCHIVE_IDS:
            archive_id = "unknown"
        if failure_class not in PINNED_ARCHIVE_FAILURE_CLASSES:
            failure_class = "archive-validation"
        self.archive_id = archive_id
        self.failure_class = failure_class
        super().__init__("pinned browser archive validation failed")


class BrowserFailureReportUnavailable(GuardError):
    """Carry the already-validated public counts through a private-write failure."""

    def __init__(
        self,
        count_line: str,
        *,
        failure_reason: str = "identity_summary_unavailable",
        failure_summary_token: str | None = None,
    ) -> None:
        super().__init__("private browser failure report could not be published")
        self.count_line = count_line
        self.failure_reason = (
            failure_reason
            if failure_reason in {"identity_summary_unavailable", "private_store_unavailable"}
            else "identity_summary_unavailable"
        )
        self.failure_summary_token = (
            failure_summary_token
            if isinstance(failure_summary_token, str)
            and len(failure_summary_token) <= LIVE_BROWSER_FAILURE_SUMMARY_MAX_TOKEN_CHARS
            and re.fullmatch(r"[A-Za-z0-9_-]+", failure_summary_token) is not None
            else None
        )


class BrowserFailureCounts(GuardError):
    """Carry validated failed counts through the private CLI without losing the line."""

    def __init__(
        self,
        count_line: str,
        *,
        failure_reason: str = "identity_summary_unavailable",
        failure_summary_token: str | None = None,
    ) -> None:
        super().__init__("public browser QA counts indicate failure")
        self.count_line = count_line
        self.failure_reason = (
            failure_reason
            if failure_reason in {"identity_summary_unavailable", "private_store_available"}
            else "identity_summary_unavailable"
        )
        self.failure_summary_token = (
            failure_summary_token
            if isinstance(failure_summary_token, str)
            and len(failure_summary_token) <= LIVE_BROWSER_FAILURE_SUMMARY_MAX_TOKEN_CHARS
            and re.fullmatch(r"[A-Za-z0-9_-]+", failure_summary_token) is not None
            else None
        )


MACHINE_LOCK_PATH = _machine_lock_module.MACHINE_LOCK_PATH
_open_shared_machine_lock = _machine_lock_module.open_machine_lock
_open_shared_machine_lock_directory = (
    _machine_lock_module._open_machine_lock_directory
)


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise GuardError("live-QA JSON contains duplicate keys")
        result[key] = value
    return result


@contextmanager
def _release_operation_lock(app_dir: Path) -> Iterator[Path]:
    """Join the canonical install/rollback flock without Python -I imports."""

    try:
        resolved_app = app_dir.resolve(strict=True)
        app_metadata = app_dir.lstat()
        shared = resolved_app / "shared"
        shared_metadata = shared.lstat()
        resolved_shared = shared.resolve(strict=True)
    except OSError as exc:
        raise GuardError("platform release lock boundary is unavailable") from exc
    if (
        resolved_app != app_dir
        or stat.S_ISLNK(app_metadata.st_mode)
        or not stat.S_ISDIR(app_metadata.st_mode)
        or app_metadata.st_nlink < 2
        or app_metadata.st_uid != 0
        or app_metadata.st_gid != 0
        or stat.S_IMODE(app_metadata.st_mode) & 0o022
        or resolved_shared != shared
        or stat.S_ISLNK(shared_metadata.st_mode)
        or not stat.S_ISDIR(shared_metadata.st_mode)
        or shared_metadata.st_nlink < 2
        or shared_metadata.st_uid != 0
        or shared_metadata.st_gid != 0
        or stat.S_IMODE(shared_metadata.st_mode) & 0o022
    ):
        raise GuardError("platform release lock boundary metadata is unsafe")
    lock_root = Path("/run/lock")
    try:
        root_metadata = lock_root.lstat()
        root_resolved = lock_root.resolve(strict=True)
    except OSError as exc:
        raise GuardError("platform release lock root is unavailable") from exc
    root_mode = stat.S_IMODE(root_metadata.st_mode)
    if (
        root_resolved != lock_root
        or stat.S_ISLNK(root_metadata.st_mode)
        or not stat.S_ISDIR(root_metadata.st_mode)
        or root_metadata.st_uid != 0
        # A group- or world-writable non-sticky lock root permits another
        # account to replace the canonical pathname between validation and
        # open.  Keep this boundary identical to the shell and retention
        # lock implementations; sticky roots are safe for the fixed name.
        or (root_mode & 0o022 and not root_mode & 0o1000)
    ):
        raise GuardError("platform release lock root metadata is unsafe")
    try:
        descriptor = os.open(
            RELEASE_LOCK_PATH,
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except OSError as exc:
        raise GuardError("platform release lock could not be opened") from exc
    try:
        opened = os.fstat(descriptor)
        path_metadata = RELEASE_LOCK_PATH.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_uid != 0
            or opened.st_gid != 0
            or opened.st_nlink != 1
            or stat.S_IMODE(opened.st_mode) != 0o600
            or not stat.S_ISREG(path_metadata.st_mode)
            or path_metadata.st_uid != 0
            or path_metadata.st_gid != 0
            or path_metadata.st_nlink != 1
            or stat.S_IMODE(path_metadata.st_mode) != 0o600
            or (opened.st_dev, opened.st_ino)
            != (path_metadata.st_dev, path_metadata.st_ino)
        ):
            raise GuardError("platform release lock file metadata is unsafe")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise GuardError("another platform release operation holds the lock") from exc
        if os.path.lexists(shared / ".release-operation.json"):
            raise GuardError(
                "a pending platform release operation requires recovery"
            )
        yield resolved_app
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


class RuntimeCacheEntry(NamedTuple):
    path: Path
    commit: str
    modified_at_ns: int
    fingerprint: tuple[int, int, int, int, int]


class RuntimeCacheTombstone(NamedTuple):
    path: Path
    commit: str
    fingerprint: tuple[int, int, int, int, int]


class RuntimeCacheRetentionPlan(NamedTuple):
    protected: tuple[RuntimeCacheEntry, ...]
    retained: tuple[RuntimeCacheEntry, ...]
    candidates: tuple[RuntimeCacheEntry, ...]
    tombstones: tuple[RuntimeCacheTombstone, ...]


def _read_kernel_contract(path: Path, *, maximum_bytes: int) -> str:
    try:
        with path.open("rb", buffering=0) as stream:
            payload = stream.read(maximum_bytes + 1)
    except OSError as exc:
        raise GuardError(
            "live QA Chromium sandbox kernel contract is unavailable"
        ) from exc
    if len(payload) > maximum_bytes:
        raise GuardError("live QA Chromium sandbox kernel contract is invalid")
    try:
        return payload.decode("ascii")
    except UnicodeDecodeError as exc:
        raise GuardError("live QA Chromium sandbox kernel contract is invalid") from exc


def validate_chromium_apparmor_contract() -> None:
    """Require Ubuntu's global restriction plus the two narrow QA profiles."""

    if _read_kernel_contract(APPARMOR_RESTRICT_USERNS, maximum_bytes=16).strip() != "1":
        raise GuardError(
            "global AppArmor user namespace restriction must remain enabled"
        )
    if (
        _read_kernel_contract(UNPRIVILEGED_USERNS_CLONE, maximum_bytes=16).strip()
        != "1"
    ):
        raise GuardError("unprivileged user namespaces must remain kernel-enabled")
    profiles = _read_kernel_contract(APPARMOR_PROFILES, maximum_bytes=1024 * 1024)
    active = profiles.splitlines()
    if any(active.count(profile) != 1 for profile in LIVE_QA_APPARMOR_PROFILES):
        raise GuardError("narrow live QA Chromium AppArmor profiles are not active")


def _write_all(descriptor: int, payload: bytes, *, failure: str) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise GuardError(failure)
        view = view[written:]


def _fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def _validate_root_secret_parent(path: Path) -> None:
    if not path.is_absolute() or path.parent != TRUSTED_SECRET_ROOT:
        raise GuardError("private live QA path must use the canonical secret directory")
    chain = (
        Path("/"),
        Path("/root"),
        TRUSTED_SECRET_ROOT.parent,
        TRUSTED_SECRET_ROOT,
    )
    for directory in chain:
        try:
            metadata = directory.lstat()
            resolved = directory.resolve(strict=True)
        except OSError as exc:
            raise GuardError("private live QA directory chain is unavailable") from exc
        if (
            resolved != directory
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_nlink < 2
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) & 0o022
            or (
                directory
                in {Path("/root"), TRUSTED_SECRET_ROOT.parent, TRUSTED_SECRET_ROOT}
                and stat.S_IMODE(metadata.st_mode) != 0o700
            )
        ):
            raise GuardError("private live QA directory chain is unsafe")


def _read_private_json(
    path: Path, *, expected_uid: int = 0, mode: int = 0o600
) -> dict[str, object]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise GuardError("required private JSON is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != expected_uid
        or stat.S_IMODE(metadata.st_mode) != mode
        or metadata.st_size > MAX_JSON_BYTES
    ):
        raise GuardError("private JSON metadata is unsafe")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if _fingerprint(opened) != _fingerprint(metadata):
            raise GuardError("private JSON changed while opening")
        raw = b""
        while len(raw) <= MAX_JSON_BYTES:
            chunk = os.read(descriptor, min(64 * 1024, MAX_JSON_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw += chunk
        after = os.fstat(descriptor)
        if len(raw) > MAX_JSON_BYTES or _fingerprint(after) != _fingerprint(opened):
            raise GuardError("private JSON changed while reading")
    finally:
        os.close(descriptor)
    try:
        payload = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_strict_object
        )
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("private JSON is invalid") from exc
    if not isinstance(payload, dict):
        raise GuardError("private JSON schema is invalid")
    return payload


def _write_new_private_json(path: Path, payload: dict[str, object]) -> None:
    encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > MAX_JSON_BYTES:
        raise GuardError("private JSON exceeds its size limit")
    descriptor = os.open(
        path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        _write_all(
            descriptor,
            encoded,
            failure="private JSON could not be written",
        )
        os.fsync(descriptor)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise GuardError("private JSON publication metadata is unsafe")
    finally:
        os.close(descriptor)


def _phase_payload(*, marker: str, phase: str) -> dict[str, object]:
    return {"version": 1, "marker": marker, "phase": phase}


def _validate_phase(
    payload: dict[str, object],
    *,
    marker: str,
    allowed: frozenset[str],
) -> str:
    if (
        set(payload) != {"version", "marker", "phase"}
        or payload.get("version") != 1
        or payload.get("marker") != marker
        or not isinstance(payload.get("phase"), str)
        or payload["phase"] not in allowed
    ):
        raise GuardError("live QA state phase is invalid")
    return str(payload["phase"])


def _validated_publication_temps(directory: Path) -> tuple[Path, ...]:
    result: list[Path] = []
    for target in directory.iterdir():
        if not PUBLICATION_TEMP_PATTERN.fullmatch(target.name):
            continue
        metadata = target.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size > MAX_JSON_BYTES
        ):
            raise GuardError("interrupted private JSON publication is unsafe")
        result.append(target)
    return tuple(sorted(result, key=lambda path: path.name))


def _sync_directory(path: Path) -> None:
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
    )
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _bundle_marker_and_helper(bundle_path: Path) -> tuple[str, Path]:
    _validate_root_secret_parent(bundle_path)
    payload = _read_private_json(bundle_path)
    if (
        set(payload)
        != {
            "version",
            "marker",
            "created_at",
            "email",
            "password",
            "mailbox_helper",
            "roster_accounts",
        }
        or payload.get("version") != 1
    ):
        raise GuardError("bundle schema is invalid")
    marker = payload.get("marker")
    helper = payload.get("mailbox_helper")
    if not isinstance(marker, str) or not MARKER_PATTERN.fullmatch(marker):
        raise GuardError("bundle marker is invalid")
    if not isinstance(helper, str) or not Path(helper).is_absolute():
        raise GuardError("bundle helper path is invalid")
    return marker, Path(helper)


def _sha256_regular(
    path: Path,
    *,
    expected_uid: int,
    expected_mode: int | None = None,
    maximum: int = 1024 * 1024,
) -> str:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise GuardError("helper file is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != expected_uid
        or (
            expected_mode is not None
            and stat.S_IMODE(metadata.st_mode) != expected_mode
        )
        or metadata.st_size > maximum
    ):
        raise GuardError("helper file metadata is unsafe")
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    digest = hashlib.sha256()
    try:
        opened = os.fstat(descriptor)
        if _fingerprint(opened) != _fingerprint(metadata):
            raise GuardError("helper file changed while opening")
        while True:
            chunk = os.read(descriptor, 64 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        if _fingerprint(os.fstat(descriptor)) != _fingerprint(opened):
            raise GuardError("helper file changed while reading")
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _git(repo: Path, *args: str) -> bytes:
    try:
        # Executable and every option are fixed by the caller; no shell is used.
        return subprocess.run(  # nosec B603
            ["/usr/bin/git", "-C", str(repo), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C", "PATH": SAFE_PATH},
            close_fds=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("source checkout provenance could not be verified") from exc


def _assert_root_controlled_path(path: Path, *, directory: bool) -> None:
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("trusted checkout path is unavailable") from exc
    expected_kind = (
        stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
    )
    if (
        resolved != path
        or not expected_kind
        or metadata.st_uid != 0
        or (metadata.st_nlink < 2 if directory else metadata.st_nlink != 1)
        or stat.S_IMODE(metadata.st_mode) & 0o022
        or (not directory and metadata.st_mode & (stat.S_ISUID | stat.S_ISGID))
        or (not directory and metadata.st_nlink != 1)
    ):
        raise GuardError("trusted checkout path metadata is unsafe")


def _run_clean(
    argv: list[str], *, cwd: Path, env: dict[str, str], timeout: int = 900
) -> None:
    try:
        # Callers construct component-wise argv from root-controlled paths.
        result = subprocess.run(  # nosec B603
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
            close_fds=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("deterministic live QA runtime command failed") from exc
    if result.returncode != 0:
        raise GuardError("deterministic live QA runtime command failed")


def _release_pointer_commit(pointer_name: str, app_dir: Path = APP_DIR) -> str:
    if pointer_name not in {"current", "previous"}:
        raise GuardError("release pointer name is invalid")
    pointer = app_dir / pointer_name
    try:
        metadata = pointer.lstat()
        link_value = os.readlink(pointer)
    except OSError as exc:
        raise GuardError(f"{pointer_name} release link is unavailable") from exc
    if (
        not stat.S_ISLNK(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
    ):
        raise GuardError(f"{pointer_name} release link metadata is unsafe")
    target = Path(link_value)
    if not target.is_absolute():
        target = pointer.parent / target
    try:
        resolved = target.resolve(strict=True)
        releases = (app_dir / "releases").resolve(strict=True)
    except OSError as exc:
        raise GuardError(f"{pointer_name} release target is unavailable") from exc
    if resolved.parent != releases or resolved.name in {"", ".", ".."}:
        raise GuardError(
            f"{pointer_name} release target is outside the releases directory"
        )
    target_metadata = resolved.lstat()
    if (
        not stat.S_ISDIR(target_metadata.st_mode)
        or target_metadata.st_uid != 0
        or target_metadata.st_gid != 0
        or stat.S_IMODE(target_metadata.st_mode) & 0o022
    ):
        raise GuardError(f"{pointer_name} release target ownership is unsafe")
    release_json = resolved / "RELEASE.json"
    try:
        release_metadata = release_json.lstat()
    except OSError as exc:
        raise GuardError(f"{pointer_name} release metadata is unavailable") from exc
    if (
        stat.S_ISLNK(release_metadata.st_mode)
        or not stat.S_ISREG(release_metadata.st_mode)
        or release_metadata.st_nlink != 1
        or release_metadata.st_uid != 0
        or release_metadata.st_gid != 0
        or stat.S_IMODE(release_metadata.st_mode) & 0o022
        or release_metadata.st_size > MAX_JSON_BYTES
    ):
        raise GuardError(f"{pointer_name} release metadata is unsafe")
    try:
        descriptor = os.open(
            release_json,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            chunks: list[bytes] = []
            remaining = MAX_JSON_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, min(64 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (
            len(raw) > MAX_JSON_BYTES
            or _fingerprint(opened) != _fingerprint(release_metadata)
            or _fingerprint(after) != _fingerprint(opened)
        ):
            raise GuardError(f"{pointer_name} release metadata changed while reading")
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError(f"{pointer_name} release metadata is invalid") from exc
    commit = payload.get("source_git_commit") if isinstance(payload, dict) else None
    if not isinstance(commit, str) or not COMMIT_PATTERN.fullmatch(commit):
        raise GuardError(f"{pointer_name} release source commit is invalid")
    return commit


def _active_release_commit(app_dir: Path = APP_DIR) -> str:
    return _release_pointer_commit("current", app_dir)


def _provider_link_map(provider: object) -> dict[str, str]:
    """Validate the closed browser-link namespace shared by runtime v3."""

    if not isinstance(provider, dict):
        raise GuardError("active live-QA engine provider identity is invalid")
    links = provider.get("engine_links", {})
    files = provider.get("engine_files")
    if not isinstance(links, dict) or not isinstance(files, dict):
        raise GuardError("active live-QA engine provider link map is invalid")
    if len(files) > MAX_ZIP_ENTRIES or any(
            not isinstance(path, str)
            or not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path)
            or path.startswith("web/node_modules/")
            and "/node_modules/" in path.removeprefix("web/node_modules/")
            or not (
                path == "node/bin/node"
                or path.startswith("browsers/")
                and len(path.split("/")) >= 3
                and path.split("/", 2)[1] in LIVE_QA_BROWSER_ROOTS
                or any(
                    path.startswith(f"web/node_modules/{package}/")
                    for package in ("@playwright/test", "playwright", "playwright-core")
                )
            )
            or not isinstance(files[path], str)
            or not DIGEST_PATTERN.fullmatch(files[path])
            for path in files
        ):
        raise GuardError("active live-QA engine file map is invalid")
    if set(files) & set(links) or len(links) > MAX_ZIP_ENTRIES:
        raise GuardError("active live-QA engine provider link map is invalid")
    paths = set(files) | set(links)
    if any(
        "/".join(parts[:index]) in paths
        for path in paths
        for parts in (path.split("/"),)
        for index in range(1, len(parts))
    ):
        raise GuardError("active live-QA engine provider link map has a path conflict")
    terminals: dict[str, str] = {}
    for alias, target in links.items():
        if (
            not isinstance(alias, str)
            or not isinstance(target, str)
            or "\\" in alias
            or "\\" in target
            or alias.startswith("/")
            or target.startswith("/")
            or "\x00" in alias
            or "\x00" in target
        ):
            raise GuardError("active live-QA engine provider link map is invalid")
        alias_parts = alias.split("/")
        if (
            len(alias_parts) < 3
            or alias_parts[0] != "browsers"
            or alias_parts[1] not in LIVE_QA_BROWSER_ROOTS
            or any(part in {"", ".", ".."} for part in alias_parts)
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in alias)
        ):
            raise GuardError("active live-QA engine provider link map is invalid")
        target_parts = target.split("/")
        if (
            not target_parts
            or any(part in {"", "."} for part in target_parts)
            or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in target)
        ):
            raise GuardError("active live-QA engine provider link target is invalid")
        resolved = alias_parts[:-1]
        for part in target_parts:
            if part == "..":
                if len(resolved) <= 2:
                    raise GuardError("active live-QA engine provider link escapes its browser root")
                resolved.pop()
            else:
                resolved.append(part)
        terminal = "/".join(resolved)
        if resolved[:2] != alias_parts[:2] or len(resolved) < 3:
            raise GuardError("active live-QA engine provider link escapes its browser root")
        terminals[alias] = terminal
    for alias in links:
        current = alias
        visited: set[str] = set()
        while current in terminals:
            if current in visited:
                raise GuardError("active live-QA engine provider link map contains a cycle")
            visited.add(current)
            current = terminals[current]
        if current not in files:
            raise GuardError("active live-QA engine provider link target is not a regular file")
    return links


def _active_payload_provider_files(
    payload_root: Path,
    source_sha: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return only source-owned v2 provider aliases materialized in a payload."""

    provider_path = payload_root / "runtime-provider.json"
    try:
        metadata = provider_path.lstat()
    except FileNotFoundError:
        if os.path.lexists(payload_root / "provider-runtime"):
            raise GuardError("live-QA payload has an unreferenced provider tree")
        return {}, {}
    except OSError as exc:
        raise GuardError("active live-QA engine provider is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o444
        or metadata.st_size > MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES
    ):
        raise GuardError("active live-QA engine provider metadata is unsafe")
    try:
        provider = json.loads(provider_path.read_text(encoding="ascii"), object_pairs_hook=_strict_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("active live-QA engine provider is unavailable") from exc
    version = provider.get("version") if isinstance(provider, dict) else None
    if type(version) is not int or version not in {1, 2}:
        raise GuardError("active live-QA engine provider identity is invalid")
    if version == 1:
        if os.path.lexists(payload_root / "provider-runtime"):
            raise GuardError("legacy live-QA provider has an unexpected local tree")
        return {}, {}
    expected = {
        "version", "source_sha", "provider_sha", "engine_tree_sha256",
        "node_version", "package_lock_sha256", "engine_files", "engine_links",
    }
    if (
        set(provider) != expected
        or provider.get("source_sha") != source_sha
        or not isinstance(provider.get("provider_sha"), str)
        or not COMMIT_PATTERN.fullmatch(provider["provider_sha"])
    ):
        raise GuardError("active live-QA engine provider identity is invalid")
    links = _provider_link_map(provider)
    if provider.get("provider_sha") != source_sha:
        if os.path.lexists(payload_root / "provider-runtime"):
            raise GuardError("external live-QA provider has an unexpected local tree")
        return {}, {}
    engine_files = provider["engine_files"]
    if any(
        not isinstance(relative, str)
        or relative.startswith("/")
        or "\\" in relative
        or any(part in {"", ".", ".."} for part in relative.split("/"))
        or not isinstance(digest, str)
        or not DIGEST_PATTERN.fullmatch(digest)
        for relative, digest in engine_files.items()
    ):
        raise GuardError("active live-QA engine provider file map is invalid")
    if not isinstance(provider.get("package_lock_sha256"), str) or not DIGEST_PATTERN.fullmatch(
        provider["package_lock_sha256"]
    ):
        raise GuardError("active live-QA engine provider package lock identity is invalid")
    expected_files = {
        relative: digest
        for relative, digest in engine_files.items()
        if relative not in links
    }
    expected_files["web/package-lock.json"] = provider["package_lock_sha256"]
    return links, expected_files


def _validate_installed_payload_root(
    payload_root: Path,
    *,
    target_sha: str | None = None,
) -> str:
    """Validate the only payload root accepted by trusted live-QA commands."""

    try:
        root_metadata = TRUSTED_SECRET_ROOT.lstat()
        releases_metadata = TRUSTED_PAYLOAD_ROOT.lstat()
        manifest_metadata = TRUSTED_ACTIVE_MANIFEST.lstat()
        pointer_metadata = TRUSTED_ACTIVE_POINTER.lstat()
        pointer_target = TRUSTED_ACTIVE_POINTER.resolve(strict=True)
        if (
            not stat.S_ISDIR(root_metadata.st_mode)
            or root_metadata.st_nlink < 2
            or root_metadata.st_uid != 0
            or root_metadata.st_gid != 0
            or root_metadata.st_mode & 0o7000
            or stat.S_IMODE(root_metadata.st_mode) != 0o700
            or not stat.S_ISDIR(releases_metadata.st_mode)
            or releases_metadata.st_nlink < 2
            or releases_metadata.st_uid != 0
            or releases_metadata.st_gid != 0
            or releases_metadata.st_mode & 0o7000
            or stat.S_IMODE(releases_metadata.st_mode) != 0o755
            or manifest_metadata.st_size > MAX_ACTIVE_MANIFEST_BYTES
        ):
            raise GuardError("installed live-QA payload root metadata is unsafe")
        descriptor = os.open(
            TRUSTED_ACTIVE_MANIFEST,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            raw = os.read(descriptor, MAX_ACTIVE_MANIFEST_BYTES + 1)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (
            len(raw) > MAX_ACTIVE_MANIFEST_BYTES
            or _fingerprint(opened) != _fingerprint(manifest_metadata)
            or _fingerprint(after) != _fingerprint(opened)
        ):
            raise GuardError("installed live-QA payload manifest changed while reading")
        raw_text = raw.decode("ascii")
        manifest = json.loads(raw_text, object_pairs_hook=_strict_object)
    except (OSError, UnicodeError, json.JSONDecodeError, GuardError) as exc:
        raise GuardError("installed live-QA payload manifest is unavailable") from exc
    if (
        stat.S_ISLNK(manifest_metadata.st_mode)
        or not stat.S_ISREG(manifest_metadata.st_mode)
        or manifest_metadata.st_uid != 0
        or manifest_metadata.st_gid != 0
        or manifest_metadata.st_nlink != 1
        or manifest_metadata.st_mode & 0o7000
        or stat.S_IMODE(manifest_metadata.st_mode) != 0o444
        or not stat.S_ISLNK(pointer_metadata.st_mode)
        or pointer_metadata.st_uid != 0
        or pointer_metadata.st_gid != 0
        or pointer_metadata.st_nlink != 1
    ):
        raise GuardError("installed live-QA payload manifest metadata is unsafe")
    expected = {"version", "source_sha", "release_slug", "payload", "payload_tree_sha256", "files"}
    source_sha = manifest.get("source_sha") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected
        or manifest.get("version") != 1
        or not isinstance(source_sha, str)
        or COMMIT_PATTERN.fullmatch(source_sha) is None
        or target_sha is not None and source_sha != target_sha
        or manifest.get("payload") != str(TRUSTED_PAYLOAD_ROOT / source_sha)
        or pointer_target != TRUSTED_PAYLOAD_ROOT / source_sha
        or payload_root != TRUSTED_PAYLOAD_ROOT / source_sha
        or not isinstance(manifest.get("release_slug"), str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", manifest["release_slug"]) is None
        or not isinstance(manifest.get("files"), dict)
        or not isinstance(manifest.get("payload_tree_sha256"), str)
        or DIGEST_PATTERN.fullmatch(manifest["payload_tree_sha256"]) is None
    ):
        raise GuardError("installed live-QA payload identity is invalid")
    manifest_files = manifest["files"]
    if any(
        not isinstance(relative, str)
        or not relative
        or relative.startswith("/")
        or "\\" in relative
        or any(component in {"", ".", ".."} for component in relative.split("/"))
        or not isinstance(file_digest, str)
        or DIGEST_PATTERN.fullmatch(file_digest) is None
        for relative, file_digest in manifest_files.items()
    ):
        raise GuardError("installed live-QA payload file map is invalid")
    if _active_release_commit() != source_sha:
        raise GuardError("installed live-QA payload does not match active release")
    try:
        metadata = payload_root.lstat()
    except OSError as exc:
        raise GuardError("installed live-QA payload root is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink < 2
        or metadata.st_gid != 0
        or metadata.st_mode & 0o7000
        or stat.S_IMODE(metadata.st_mode) != 0o555
        or payload_root.resolve(strict=True) != payload_root
    ):
        raise GuardError("installed live-QA payload root metadata is unsafe")
    digest = hashlib.sha256()
    files: dict[str, str] = {}
    payload_links, payload_provider_files = _active_payload_provider_files(
        payload_root, source_sha
    )
    expected_links = {
        f"provider-runtime/{relative}": target
        for relative, target in payload_links.items()
    }
    seen_links: dict[str, str] = {}
    total = 0
    for path in sorted(payload_root.rglob("*")):
        relative = path.relative_to(payload_root).as_posix()
        item = path.lstat()
        if stat.S_ISLNK(item.st_mode):
            target = os.readlink(path)
            if (
                relative not in expected_links
                or target != expected_links[relative]
                or item.st_uid != 0
                or item.st_gid != 0
                or item.st_nlink != 1
                or item.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                or not relative.startswith("provider-runtime/browsers/")
            ):
                raise GuardError("installed live-QA payload contains an undeclared symlink")
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to((payload_root / "provider-runtime").resolve(strict=True))
                if not stat.S_ISREG(resolved.lstat().st_mode):
                    raise ValueError("link target is not a regular file")
            except (OSError, ValueError) as exc:
                raise GuardError("installed live-QA payload symlink target is unsafe") from exc
            seen_links[relative] = target
            digest.update(relative.encode("utf-8") + b"\0l\0" + target.encode("utf-8") + b"\0")
            continue
        digest.update(relative.encode("utf-8") + b"\0")
        if stat.S_ISDIR(item.st_mode):
            if relative.startswith("provider-runtime/") and not payload_provider_files:
                raise GuardError("installed live-QA payload has an unbound provider tree")
            if (
                item.st_uid != 0
                or item.st_gid != 0
                or item.st_nlink < 2
                or item.st_mode & 0o7000
                or stat.S_IMODE(item.st_mode) != 0o555
            ):
                raise GuardError("installed live-QA payload directory mode is unsafe")
            digest.update(b"d\0")
            continue
        sandbox = relative in {
            "runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox",
            "provider-runtime/browsers/chromium-1228/chrome-linux64/chrome_sandbox",
        }
        expected_modes = {0o4755} if sandbox else {0o444, 0o555}
        if (
            not stat.S_ISREG(item.st_mode)
            or item.st_uid != 0
            or item.st_gid != 0
            or item.st_nlink != 1
            or stat.S_IMODE(item.st_mode) not in expected_modes
            or item.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
            and not sandbox
            or path.name == "chrome_sandbox" and not sandbox
        ):
            raise GuardError("installed live-QA payload file metadata is unsafe")
        total += item.st_size
        if total > 2 * 1024 * 1024 * 1024:
            raise GuardError("installed live-QA payload is too large")
        file_digest = _sha256_regular(
            path,
            expected_uid=0,
            expected_mode=0o4755 if sandbox else stat.S_IMODE(item.st_mode),
            maximum=768 * 1024 * 1024,
        )
        if sandbox and (
            item.st_size != CHROMIUM_SANDBOX_SIZE
            or file_digest != CHROMIUM_SANDBOX_SHA256
        ):
            raise GuardError("installed Chromium sandbox checksum is invalid")
        files[relative] = file_digest
        if relative.startswith("provider-runtime/"):
            provider_relative = relative.removeprefix("provider-runtime/")
            if payload_provider_files.get(provider_relative) != file_digest:
                raise GuardError("installed live-QA payload provider file map is invalid")
        digest.update(b"f\0" + bytes.fromhex(file_digest))
    if (
        seen_links != expected_links
        or {
            path.removeprefix("provider-runtime/"): digest
            for path, digest in files.items()
            if path.startswith("provider-runtime/")
        }
        != payload_provider_files
        or digest.hexdigest() != manifest["payload_tree_sha256"]
        or files != manifest["files"]
    ):
        raise GuardError("installed live-QA payload digest does not match manifest")
    return source_sha


def _assert_release_lock_supervisor() -> None:
    """Require the actual canonical release-lock supervisor, not its env hint."""

    install_root = os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT", "")
    target_sha = os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA", "")
    if (
        not re.fullmatch(r"/root/\.oldsparky/liveqa/releases/[0-9a-f]{40}", install_root)
        or target_sha != Path(install_root).name
        or os.environ.get("PLATFORM_RELEASE_LOCK_SUPERVISED") != "1"
    ):
        raise GuardError("stale-bundle cleanup requires the canonical release lock")
    helper = Path(install_root) / "platform/tools/platform_release_lock.sh"
    _assert_root_controlled_path(helper, directory=False)
    script = 'source "$1" && platform_release_lock_supervisor_holds'
    try:
        result = subprocess.run(  # nosec B603
            ["/usr/bin/bash", "-c", script, "platform-release-lock-check", str(helper)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={
                "HOME": "/root",
                "LANG": "C.UTF-8",
                "PATH": SAFE_PATH,
                "PLATFORM_RELEASE_LOCK_SUPERVISED": "1",
            },
            close_fds=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("canonical release lock supervisor could not be checked") from exc
    if result.returncode != 0:
        raise GuardError("canonical release lock is not held by its supervisor")


def _preflight_stale_bundle_recovery(
    bundle_path: Path, *, lock_fd: int
) -> None:
    """Check stale-bundle eligibility under both locks before stale-runner cleanup."""

    _assert_release_lock_supervisor()
    assert_bundle_lock(bundle_path, lock_fd)
    install_root = Path(os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT", ""))
    target_sha = os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA", "")
    _validated_stale_bundle_roster(
        bundle_path,
        platform_root=install_root / "platform",
        target_sha=target_sha,
    )
    assert_no_recovery_state(bundle_path, include_manual=True)


def _protected_release_commits(app_dir: Path = APP_DIR) -> frozenset[str]:
    commits = frozenset(
        {
            _release_pointer_commit("current", app_dir),
            _release_pointer_commit("previous", app_dir),
        }
    )
    if any(not re.fullmatch(r"[0-9a-f]{40}", commit) for commit in commits):
        raise GuardError("protected release commits must use 40 lowercase hex characters")
    return commits


def verify_checkout_provenance(platform_root: Path, *, app_dir: Path = APP_DIR) -> str:
    try:
        resolved_platform = platform_root.resolve(strict=True)
    except OSError as exc:
        raise GuardError("source checkout is unavailable") from exc
    if (
        resolved_platform != TRUSTED_PLATFORM_ROOT
        or platform_root != TRUSTED_PLATFORM_ROOT
    ):
        raise GuardError("live QA requires the fixed root-controlled checkout")
    for trusted_directory in (
        Path("/root"),
        TRUSTED_REPO_ROOT,
        TRUSTED_PLATFORM_ROOT,
        TRUSTED_TOOLS_ROOT,
    ):
        _assert_root_controlled_path(trusted_directory, directory=True)
    repo = Path(
        _git(resolved_platform, "rev-parse", "--show-toplevel").decode().strip()
    )
    try:
        repo = repo.resolve(strict=True)
    except OSError as exc:
        raise GuardError("source checkout root is unavailable") from exc
    if repo != TRUSTED_REPO_ROOT or resolved_platform != repo / "platform":
        raise GuardError("live QA must run from the repository platform checkout")
    head = _git(repo, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
    if not COMMIT_PATTERN.fullmatch(head):
        raise GuardError("source checkout HEAD is invalid")
    status = _git(
        repo,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--",
        "platform",
    )
    if status:
        raise GuardError("platform source checkout has tracked or untracked changes")
    if head != _active_release_commit(app_dir):
        raise GuardError("source checkout HEAD does not match the active release")
    return head


def verify_helper_binding(
    *,
    platform_root: Path,
    installed_helper: Path,
) -> None:
    _verify_helper_binding_modes(
        platform_root=platform_root,
        installed_helper=installed_helper,
        source_mode=0o755,
    )


def _verify_active_immutable_helper_binding(
    *,
    platform_root: Path,
    installed_helper: Path,
) -> None:
    """Bind a helper copied from an already-validated immutable release.

    Callers must validate the exact active immutable payload before using this
    path. Release extraction stores non-executable Python source as root-owned
    mode 0444; the separately installed helper remains mode 0500.
    """

    _verify_helper_binding_modes(
        platform_root=platform_root,
        installed_helper=installed_helper,
        source_mode=0o444,
    )


def _verify_helper_binding_modes(
    *,
    platform_root: Path,
    installed_helper: Path,
    source_mode: int,
) -> None:
    _validate_root_secret_parent(installed_helper)
    source_helper = platform_root / "tools/platform_live_qa_mailbox_helper.py"
    source_digest = _sha256_regular(
        source_helper,
        expected_uid=0,
        expected_mode=source_mode,
    )
    installed_digest = _sha256_regular(
        installed_helper,
        expected_uid=0,
        expected_mode=0o500,
    )
    if source_digest != installed_digest:
        raise GuardError("installed mailbox helper does not match reviewed source")


def liveqa_identity() -> tuple[int, int]:
    try:
        account = pwd.getpwnam(LIVE_QA_USER)
        primary_group = grp.getgrnam(LIVE_QA_USER)
    except KeyError as exc:
        raise GuardError(
            "dedicated oldsparky-liveqa system account is unavailable"
        ) from exc
    production_accounts: list[pwd.struct_passwd] = []
    production_groups: list[grp.struct_group] = []
    for name in sorted(PRODUCTION_IDENTITY_NAMES):
        try:
            production_accounts.append(pwd.getpwnam(name))
        except KeyError:
            if name in REQUIRED_PRODUCTION_IDENTITY_NAMES:
                raise GuardError(
                    "production identity boundary is unavailable"
                ) from None
        try:
            production_groups.append(grp.getgrnam(name))
        except KeyError:
            if name in REQUIRED_PRODUCTION_IDENTITY_NAMES:
                raise GuardError(
                    "production identity boundary is unavailable"
                ) from None
    passwd_matches = [
        entry for entry in pwd.getpwall() if entry.pw_uid == account.pw_uid
    ]
    group_matches = [
        entry for entry in grp.getgrall() if entry.gr_gid == account.pw_gid
    ]
    forbidden_uids = {0, *(entry.pw_uid for entry in production_accounts)}
    forbidden_gids = {
        0,
        *(entry.pw_gid for entry in production_accounts),
        *(entry.gr_gid for entry in production_groups),
    }
    if (
        account.pw_uid in forbidden_uids
        or account.pw_gid in forbidden_gids
        or account.pw_gid != primary_group.gr_gid
        or [entry.pw_name for entry in passwd_matches] != [LIVE_QA_USER]
        or [entry.gr_name for entry in group_matches] != [LIVE_QA_USER]
        or account.pw_dir != "/nonexistent"
        or account.pw_shell != "/usr/sbin/nologin"
        or LIVE_QA_USER in primary_group.gr_mem
    ):
        raise GuardError("dedicated live QA account has an unsafe identity contract")
    supplementary = [
        group.gr_name
        for group in grp.getgrall()
        if group.gr_gid != account.pw_gid and LIVE_QA_USER in group.gr_mem
    ]
    if supplementary:
        raise GuardError("dedicated live QA account must not have supplementary groups")
    return account.pw_uid, account.pw_gid


def _lock_path(bundle_path: Path) -> Path:
    _validate_root_secret_parent(bundle_path)
    return MACHINE_LOCK_PATH


def _validate_trusted_wrapper(argv: list[str], *, recovery: bool) -> None:
    if not argv:
        raise GuardError("locked exec requires a reviewed wrapper")
    executable = Path(argv[0])
    allowed = TRUSTED_RECOVERY_WRAPPERS if recovery else TRUSTED_WRAPPERS
    installed_root = os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT")
    if installed_root is not None:
        if (
            not re.fullmatch(
                r"/root/\.oldsparky/liveqa/releases/[0-9a-f]{40}",
                installed_root,
            )
            or os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA")
            != Path(installed_root).name
        ):
            raise GuardError("installed live-QA wrapper root is invalid")
        target_sha = os.environ["PLATFORM_LIVE_QA_TARGET_SHA"]
        installed_payload = Path(installed_root)
        _validate_installed_payload_root(installed_payload, target_sha=target_sha)
        expected = installed_payload / "platform/tools" / executable.name
    else:
        expected = TRUSTED_TOOLS_ROOT / executable.name
    if executable != expected or executable.name not in allowed:
        raise GuardError("locked exec target is not a reviewed live QA wrapper")
    _assert_root_controlled_path(executable, directory=False)
    if executable.name == "platform_live_browser_qa.sh" and argv[1:2] == [
        "engine-preflight"
    ]:
        if argv[1:] != ["engine-preflight"] or installed_root is None:
            raise GuardError("engine preflight requires one installed wrapper argument")
    if recovery:
        if (
            executable.name == "platform_live_user_qa.sh"
            and argv == [str(executable), "recover-bundle"]
        ):
            return
        if len(argv) != 3 or argv[1] not in {"recover", "recover-setup"}:
            raise GuardError("recovery locked exec arguments are invalid")
        if executable.name == "platform_live_browser_qa.sh" and argv[1] != "recover":
            raise GuardError("public browser recovery arguments are invalid")
        if not Path(argv[2]).is_absolute():
            raise GuardError("recovery path must be absolute")


def _open_machine_lock_directory() -> int:
    return _open_shared_machine_lock_directory(MACHINE_LOCK_PATH)


def _open_machine_lock() -> int:
    return _open_shared_machine_lock(MACHINE_LOCK_PATH)


def _open_bundle_lock(bundle_path: Path) -> int:
    _lock_path(bundle_path)
    return _open_machine_lock()


def assert_bundle_lock(bundle_path: Path, descriptor: int) -> None:
    if descriptor < 3:
        raise GuardError("live QA lock descriptor is invalid")
    try:
        opened = os.fstat(descriptor)
        expected = _lock_path(bundle_path).lstat()
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise GuardError("live QA bundle lock is not held") from exc
    if (
        not stat.S_ISREG(expected.st_mode)
        or expected.st_uid != 0
        or expected.st_gid != 0
        or expected.st_nlink != 1
        or stat.S_IMODE(expected.st_mode) != 0o600
        or (opened.st_dev, opened.st_ino) != (expected.st_dev, expected.st_ino)
    ):
        raise GuardError("live QA lock does not match the bundle")


def locked_exec(bundle_path: Path, argv: list[str]) -> None:
    _validate_trusted_wrapper(argv, recovery=False)
    descriptor = _open_bundle_lock(bundle_path)
    os.set_inheritable(descriptor, True)
    child_env = {"LANG": "C.UTF-8", "PATH": SAFE_PATH, LOCK_ENV_NAME: str(descriptor)}
    for name in PASSTHROUGH_ENV:
        value = os.environ.get(name)
        if value is not None:
            child_env[name] = value
    try:
        # Root invokes only the absolute reviewed wrapper passed by that wrapper.
        os.execve(argv[0], argv, child_env)  # nosec B606
    except OSError:
        os.close(descriptor)
        raise


def _liveqa_process_ids() -> tuple[int, ...]:
    uid, _gid = liveqa_identity()
    result: list[int] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError as exc:
        raise GuardError("live QA process boundary could not be inspected") from exc
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            status_text = (entry / "status").read_text(encoding="ascii")
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError) as exc:
            raise GuardError("live QA process boundary could not be inspected") from exc
        effective_uid: int | None = None
        for line in status_text.splitlines():
            if line.startswith("Uid:"):
                fields = line.split()
                if len(fields) != 5 or not all(
                    value.isdecimal() for value in fields[1:]
                ):
                    raise GuardError("live QA process identity is invalid")
                effective_uid = int(fields[2])
                break
        if effective_uid is None:
            raise GuardError("live QA process identity is unavailable")
        if effective_uid == uid:
            result.append(int(entry.name))
    return tuple(sorted(result))


def _liveqa_cgroup_process_ids() -> tuple[int, ...]:
    try:
        metadata = LIVE_QA_CGROUP.lstat()
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise GuardError("live QA cgroup boundary could not be inspected") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink < 2
        or stat.S_IMODE(metadata.st_mode) & 0o022
    ):
        raise GuardError("live QA cgroup metadata is unsafe")
    procs = LIVE_QA_CGROUP / "cgroup.procs"
    try:
        descriptor = os.open(
            procs,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            raw = os.read(descriptor, 64 * 1024 + 1)
            opened = os.fstat(descriptor)
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        return ()
    except OSError as exc:
        raise GuardError("live QA cgroup membership could not be inspected") from exc
    if len(raw) > 64 * 1024 or not stat.S_ISREG(opened.st_mode) or opened.st_uid != 0:
        raise GuardError("live QA cgroup membership metadata is unsafe")
    try:
        values = raw.decode("ascii").splitlines()
    except UnicodeError as exc:
        raise GuardError("live QA cgroup membership is invalid") from exc
    if any(not value.isdecimal() or int(value) <= 0 for value in values):
        raise GuardError("live QA cgroup membership is invalid")
    return tuple(sorted({int(value) for value in values}))


def assert_liveqa_idle() -> None:
    if _liveqa_cgroup_process_ids() or _liveqa_process_ids():
        raise GuardError(
            "dedicated live QA cgroup or identity still has running processes"
        )


def _kill_liveqa_cgroup(*, timeout: float = 5.0) -> None:
    if not _liveqa_cgroup_process_ids():
        return
    kill_path = LIVE_QA_CGROUP / "cgroup.kill"
    try:
        descriptor = os.open(
            kill_path,
            os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            if os.write(descriptor, b"1") != 1:
                raise GuardError("stale live QA cgroup could not be killed")
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        if _liveqa_cgroup_process_ids():
            raise GuardError(
                "stale live QA cgroup kill boundary is unavailable"
            ) from None
        return
    except OSError as exc:
        raise GuardError("stale live QA cgroup could not be killed") from exc
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _liveqa_cgroup_process_ids():
            return
        time.sleep(0.05)
    if _liveqa_cgroup_process_ids():
        raise GuardError("stale live QA cgroup survived SIGKILL")


def _terminate_liveqa_processes(*, timeout: float = 10.0) -> None:
    """Boundedly stop only the dedicated QA UID during explicit recovery."""

    for signal_value, wait_seconds in (
        (signal.SIGTERM, timeout / 2),
        (signal.SIGKILL, timeout / 2),
    ):
        pids = _liveqa_process_ids()
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal_value)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise GuardError(
                    "stale live QA process could not be terminated"
                ) from exc
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if not _liveqa_process_ids():
                return
            time.sleep(0.05)
    assert_liveqa_idle()


def _reset_liveqa_systemd_unit() -> None:
    try:
        # The exact fixed unit contains only the dedicated browser cgroup.
        subprocess.run(  # nosec B603
            ["/usr/bin/systemctl", "reset-failed", LIVE_QA_SYSTEMD_UNIT],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C", "PATH": SAFE_PATH},
            close_fds=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("live QA browser unit could not be reset") from exc


def _recover_stale_liveqa() -> None:
    # cgroup.kill is an atomic SIGKILL of every descendant, including any
    # process whose parent already exited. The UID sweep then catches a stale
    # process that escaped the fixed systemd service before paths are reclaimed.
    _kill_liveqa_cgroup()
    _terminate_liveqa_processes()
    if _liveqa_cgroup_process_ids():
        raise GuardError("stale live QA cgroup remains after recovery")
    _reset_liveqa_systemd_unit()


def recovery_locked_exec(bundle_path: Path, argv: list[str]) -> None:
    """Acquire the global lock before bounded stale-runner termination."""

    _validate_trusted_wrapper(argv, recovery=True)
    stale_bundle_recovery = (
        Path(argv[0]).name == "platform_live_user_qa.sh"
        and argv == [argv[0], "recover-bundle"]
    )
    if stale_bundle_recovery:
        # Do not let the recovery executor terminate a live QA child unless
        # the caller is already inside the canonical app-release lock.
        _assert_release_lock_supervisor()
    _validate_root_secret_parent(bundle_path)
    descriptor = _open_bundle_lock(bundle_path)
    try:
        if stale_bundle_recovery:
            _preflight_stale_bundle_recovery(
                bundle_path, lock_fd=descriptor
            )
        # Lock contention proves another reviewed operation is active. Never
        # terminate the dedicated cgroup/UID until this process owns the
        # machine-wide lock protecting that operation.
        _recover_stale_liveqa()
        os.set_inheritable(descriptor, True)
        child_env = {
            "LANG": "C.UTF-8",
            "PATH": SAFE_PATH,
            LOCK_ENV_NAME: str(descriptor),
        }
        for name in PASSTHROUGH_ENV:
            value = os.environ.get(name)
            if value is not None:
                child_env[name] = value
        # Root invokes only the exact absolute recovery wrapper supplied in argv.
        os.execve(argv[0], argv, child_env)  # nosec B606
    except BaseException:
        os.close(descriptor)
        raise


def _manual_state_paths(bundle_path: Path) -> tuple[Path, ...]:
    return (
        bundle_path.with_name(f"{bundle_path.stem}.manual-auth-state.json"),
        bundle_path.with_name(f"{bundle_path.stem}.manual-auth-inventory.json"),
        bundle_path.with_name(f"{bundle_path.stem}.manual-auth-abort-inventory.json"),
    )


def _state_directories(bundle_path: Path) -> list[Path]:
    try:
        return sorted(
            (
                entry
                for entry in bundle_path.parent.iterdir()
                if entry.name.startswith("live-user-qa.")
                or entry.name.startswith(".live-user-qa.setup-")
            ),
            key=lambda path: path.name,
        )
    except OSError as exc:
        raise GuardError("live QA recovery directory could not be inspected") from exc


def _run_gate_directories() -> list[Path]:
    if not RUN_GATE_ROOT.exists():
        return []
    try:
        metadata = RUN_GATE_ROOT.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o711
            or RUN_GATE_ROOT.resolve(strict=True) != RUN_GATE_ROOT
        ):
            raise GuardError("live QA runtime gate root is unsafe")
        return sorted(
            (
                entry
                for entry in RUN_GATE_ROOT.iterdir()
                if entry.name.startswith(("live-user-qa.", "public-live-qa."))
            ),
            key=lambda path: path.name,
        )
    except OSError as exc:
        raise GuardError("live QA runtime gates could not be inspected") from exc


def assert_no_recovery_state(bundle_path: Path, *, include_manual: bool) -> None:
    if _state_directories(bundle_path) or _run_gate_directories():
        raise GuardError("retained automated live QA state requires exact recovery")
    if include_manual and any(
        path.exists() or path.is_symlink() for path in _manual_state_paths(bundle_path)
    ):
        raise GuardError("manual live QA state excludes this operation")


def _canonical_ids(value: object, *, maximum: int) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > maximum:
        raise GuardError("live QA inventory ID list is invalid")
    result: list[str] = []
    for candidate in value:
        if not isinstance(candidate, str) or not UUID_PATTERN.fullmatch(candidate):
            raise GuardError("live QA inventory contains a non-canonical UUID")
        try:
            if str(UUID(candidate)) != candidate:
                raise ValueError
        except ValueError as exc:
            raise GuardError("live QA inventory contains a non-canonical UUID") from exc
        result.append(candidate)
    if len(set(result)) != len(result):
        raise GuardError("live QA inventory contains duplicate IDs")
    return tuple(result)


def _validate_inventory(
    payload: dict[str, object], *, marker: str
) -> dict[str, tuple[str, ...]]:
    if set(payload) != {"version", "marker", "user_ids", "tournament_ids", "media_ids"}:
        raise GuardError("live QA inventory schema is invalid")
    if payload.get("version") != 1 or payload.get("marker") != marker:
        raise GuardError("live QA inventory marker is invalid")
    return {
        "user_ids": _canonical_ids(payload.get("user_ids"), maximum=32),
        "tournament_ids": _canonical_ids(payload.get("tournament_ids"), maximum=8),
        "media_ids": _canonical_ids(payload.get("media_ids"), maximum=32),
    }


def _validate_session_payload(payload: dict[str, object], *, marker: str) -> None:
    if (
        set(payload)
        != {
            "version",
            "marker",
            "cookie_name",
            "created_at",
            "expires_at",
            "roster_sessions",
            "workflow_player",
        }
        or payload.get("version") != 1
        or payload.get("marker") != marker
    ):
        raise GuardError("browser session fixture schema is invalid")


def validate_root_state(
    bundle_path: Path, state_dir: Path
) -> tuple[str, Path, Path | None]:
    marker, _helper = _bundle_marker_and_helper(bundle_path)
    if (
        not state_dir.is_absolute()
        or state_dir.parent != bundle_path.parent
        or not STATE_NAME_PATTERN.fullmatch(state_dir.name)
    ):
        raise GuardError("recovery state path is outside the exact bundle directory")
    try:
        metadata = state_dir.lstat()
    except OSError as exc:
        raise GuardError("recovery state directory is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
        or state_dir.resolve(strict=True) != state_dir
    ):
        raise GuardError("recovery state directory metadata is unsafe")
    publication_temps = _validated_publication_temps(state_dir)
    entries = {entry.name for entry in state_dir.iterdir()} - {
        path.name for path in publication_temps
    }
    if (
        not entries.issubset(
            {
                "inventory.json",
                "browser-sessions.json",
                STATE_PHASE_FILE,
                LIVE_USER_CLEANUP_ABSENCE_FILE,
            }
        )
        or "inventory.json" not in entries
        or STATE_PHASE_FILE not in entries
    ):
        raise GuardError("recovery state directory has unexpected contents")
    _validate_phase(
        _read_private_json(state_dir / STATE_PHASE_FILE),
        marker=marker,
        allowed=ROOT_STATE_PHASES,
    )
    inventory = state_dir / "inventory.json"
    inventory_payload = _read_private_json(inventory)
    _validate_inventory(inventory_payload, marker=marker)
    proof_path = state_dir / LIVE_USER_CLEANUP_ABSENCE_FILE
    if proof_path.exists() or proof_path.is_symlink():
        _validate_live_user_cleanup_absence_proof(
            proof_path,
            state_dir=state_dir,
            marker=marker,
            inventory=inventory,
        )
    sessions = state_dir / "browser-sessions.json"
    if sessions.exists() or sessions.is_symlink():
        _validate_session_payload(_read_private_json(sessions), marker=marker)
        return marker, inventory, sessions
    return marker, inventory, None


def _bundle_roster_ids(bundle_path: Path) -> tuple[str, tuple[str, ...]]:
    marker, _helper = _bundle_marker_and_helper(bundle_path)
    payload = _read_private_json(bundle_path)
    accounts = payload.get("roster_accounts")
    if not isinstance(accounts, list) or len(accounts) != 13:
        raise GuardError("bundle roster schema is invalid")
    ids: list[str] = []
    for account in accounts:
        if not isinstance(account, dict) or set(account) != {"id", "email", "password"}:
            raise GuardError("bundle roster account schema is invalid")
        account_id = account.get("id")
        if not isinstance(account_id, str) or not UUID_PATTERN.fullmatch(account_id):
            raise GuardError("bundle roster account ID is invalid")
        ids.append(account_id)
    if len(set(ids)) != 13:
        raise GuardError("bundle roster account IDs are not unique")
    return marker, tuple(ids)


def _public_failure_roster_fingerprint(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    marker: str,
) -> str:
    install_root = Path(os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT", ""))
    if (
        bundle_path != TRUSTED_SECRET_ROOT / "csp-live-qa.json"
        or platform_root != install_root / "platform"
        or install_root != TRUSTED_PAYLOAD_ROOT / target_sha
        or target_sha != install_root.name
        or os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA") != target_sha
        or os.environ.get("PLATFORM_APP_DIR") != str(APP_DIR)
        or os.environ.get("PLATFORM_LIVE_CSP_QA_BUNDLE") != str(bundle_path)
        or not re.fullmatch(r"liveqa-[a-z0-9-]{6,56}", marker)
    ):
        raise GuardError("public failure cleanup target is not the fixed active payload")
    _validate_installed_payload_root(install_root, target_sha=target_sha)
    if _active_release_commit() != target_sha:
        raise GuardError("public failure cleanup target is not the active app release")
    bundle_marker, helper = _bundle_marker_and_helper(bundle_path)
    expected_helper = TRUSTED_SECRET_ROOT / "platform_live_qa_mailbox_helper.py"
    if bundle_marker != marker or helper != expected_helper:
        raise GuardError("public failure cleanup bundle ownership does not match")
    _verify_active_immutable_helper_binding(
        platform_root=platform_root,
        installed_helper=helper,
    )
    roster_marker, roster_ids = _bundle_roster_ids(bundle_path)
    if roster_marker != marker or len(roster_ids) != 13:
        raise GuardError("public failure cleanup bundle roster is invalid")
    fingerprint_input = "\n".join((marker, str(helper), *roster_ids)).encode("ascii")
    return hashlib.sha256(fingerprint_input).hexdigest()


def _validate_confirmed_public_failure_counts(
    count_line: str,
    diagnostic_kind: str,
    diagnostic_child_exit: str,
    teardown_line: str,
    *,
    expected_source_sha: str,
    expected_app_sha: str,
    expected_marker_sha256: str,
) -> None:
    fields_pattern = " ".join(
        rf"{field}=(?P<{field}>0|[1-9][0-9]{{0,4}})"
        for field in LIVE_BROWSER_COUNT_FIELDS
    )
    match = re.fullmatch(
        rf"LIVE_BROWSER_COUNTS schema=1 run_status=(?P<run_status>passed|failed|timedout|interrupted) "
        rf"{fields_pattern} source_sha=(?P<source_sha>[0-9a-f]{{40}}) "
        rf"app_sha=(?P<app_sha>[0-9a-f]{{40}}) marker_sha256=(?P<marker_sha256>[0-9a-f]{{64}})",
        count_line,
    )
    if match is None or len(count_line.encode("ascii", errors="ignore")) > LIVE_BROWSER_COUNTS_MAX_BYTES:
        raise GuardError("public failure cleanup count record is invalid")
    if (
        match.group("source_sha") != expected_source_sha
        or match.group("app_sha") != expected_app_sha
        or match.group("marker_sha256") != expected_marker_sha256
        or match.group("run_status") not in {"passed", "failed", "timedout"}
    ):
        raise GuardError("public failure cleanup count binding is invalid")
    counts = {field: int(match.group(field)) for field in LIVE_BROWSER_COUNT_FIELDS}
    if (
        any(value > 32768 for value in counts.values())
        or counts["logical_total"] <= 0
        or counts["logical_total"] > LIVE_PUBLIC_FAILURE_LOGICAL_TOTAL_MAX
        or sum(
            counts[field]
            for field in (
                "logical_pass",
                "logical_fail",
                "logical_expected_fail",
                "logical_flaky",
                "logical_skip",
                "logical_interrupted",
            )
        )
        != counts["logical_total"]
        or sum(
            counts[field]
            for field in (
                "attempt_pass",
                "attempt_fail",
                "attempt_skip",
                "attempt_interrupted",
                "attempt_timedout",
            )
        )
        != counts["attempt_total"]
        or counts["logical_interrupted"]
        or counts["attempt_interrupted"]
        or not _failure_report_required(
            {"run_status": match.group("run_status"), **counts}
        )
        or counts["attempt_fail"] + counts["attempt_timedout"] <= 0
        or counts["logical_fail"]
        + counts["logical_expected_fail"]
        + counts["logical_flaky"]
        > counts["attempt_fail"] + counts["attempt_timedout"]
        or match.group("run_status") == "timedout" and counts["attempt_timedout"] == 0
    ):
        raise GuardError("public failure cleanup count partitions are incomplete")

    if (
        diagnostic_kind
        not in {"failure_report_published", "failure_report_unavailable"}
        or diagnostic_child_exit not in {"0", "1"}
        or match.group("run_status") == "passed" and diagnostic_child_exit != "0"
    ):
        raise GuardError("public failure cleanup child diagnostic is invalid")
    if teardown_line != "LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete":
        raise GuardError("public failure cleanup browser teardown is incomplete")


def prepare_confirmed_public_failure_cleanup_state(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    source_sha: str,
    marker: str,
    expected_roster_fingerprint: str,
    count_line: str,
    diagnostic_kind: str,
    diagnostic_child_exit: str,
    teardown_line: str,
    lock_fd: int,
) -> Path:
    """Prepare exact cleanup only for this terminal owned public browser run."""

    _assert_release_lock_supervisor()
    assert_bundle_lock(bundle_path, lock_fd)
    if (
        os.environ.get("PLATFORM_LIVE_QA_RUNNER_SHA") != source_sha
        or not SHA1_RE.fullmatch(source_sha)
        or not SHA1_RE.fullmatch(target_sha)
        or os.environ.get("PLATFORM_LIVE_QA_MARKER_SHA256")
        != hashlib.sha256(marker.encode("ascii")).hexdigest()
    ):
        raise GuardError("public failure cleanup source binding is invalid")
    marker_sha256 = hashlib.sha256(marker.encode("ascii")).hexdigest()
    _validate_confirmed_public_failure_counts(
        count_line,
        diagnostic_kind,
        diagnostic_child_exit,
        teardown_line,
        expected_source_sha=source_sha,
        expected_app_sha=target_sha,
        expected_marker_sha256=marker_sha256,
    )
    fingerprint = _public_failure_roster_fingerprint(
        bundle_path,
        platform_root=platform_root,
        target_sha=target_sha,
        marker=marker,
    )
    if not SHA256_RE.fullmatch(expected_roster_fingerprint) or not secrets.compare_digest(
        fingerprint, expected_roster_fingerprint
    ):
        raise GuardError("public failure cleanup roster changed during the run")
    assert_no_recovery_state(bundle_path, include_manual=True)
    assert_liveqa_idle()
    current_marker, roster_ids = _bundle_roster_ids(bundle_path)
    if current_marker != marker or len(roster_ids) != 13:
        raise GuardError("public failure cleanup roster is not exact")
    return _publish_root_state(
        bundle_path,
        marker=marker,
        roster_ids=roster_ids,
        public_failure_cleanup_recovery=True,
    )


def _validated_live_qa_bundle_roster(
    bundle_path: Path,
    *,
    enforce_stale_age: bool,
) -> tuple[str, Path, tuple[str, ...]]:
    """Validate retained bundle identity and credentials without exposing them."""

    marker, helper = _bundle_marker_and_helper(bundle_path)
    payload = _read_private_json(bundle_path)
    created_at = payload.get("created_at")
    if (
        not isinstance(created_at, str)
        or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created_at) is None
    ):
        raise GuardError("live QA bundle timestamp is invalid")
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise GuardError("live QA bundle timestamp is invalid") from exc
    if created.tzinfo is None:
        raise GuardError("live QA bundle timestamp is invalid")
    age_seconds = (datetime.now(timezone.utc) - created.astimezone(timezone.utc)).total_seconds()
    if age_seconds < -MAX_LIVE_QA_BUNDLE_FUTURE_SKEW_SECONDS:
        raise GuardError("live QA bundle timestamp is in the future")
    if enforce_stale_age and age_seconds <= MAX_LIVE_QA_BUNDLE_AGE_SECONDS:
        raise GuardError("live QA bundle is still within its normal freshness window")

    def validate_password(value: object) -> bool:
        return (
            isinstance(value, str)
            and 10 <= len(value) <= 128
            and all(ord(character) >= 32 and ord(character) != 127 for character in value)
        )

    top_email = payload.get("email")
    if (
        not isinstance(top_email, str)
        or not top_email.isascii()
        or len(top_email) > 254
        or LIVE_QA_EMAIL_RE.fullmatch(top_email) is None
        or top_email.rsplit("@", 1)[1].lower() != "auth.old-sparky.com"
        or marker in top_email.lower()
        or not validate_password(payload.get("password"))
    ):
        raise GuardError("live QA bundle credential schema is invalid")

    accounts = payload.get("roster_accounts")
    if not isinstance(accounts, list) or len(accounts) != 13:
        raise GuardError("live QA bundle roster schema is invalid")
    ids: list[str] = []
    emails: set[str] = set()
    for account in accounts:
        if not isinstance(account, dict) or set(account) != {"id", "email", "password"}:
            raise GuardError("live QA bundle roster account schema is invalid")
        account_id = account.get("id")
        account_email = account.get("email")
        if (
            not isinstance(account_id, str)
            or UUID_PATTERN.fullmatch(account_id) is None
            or str(UUID(account_id)) != account_id
            or not isinstance(account_email, str)
            or not account_email.isascii()
            or len(account_email) > 254
            or LIVE_QA_EMAIL_RE.fullmatch(account_email) is None
            or account_email.rsplit("@", 1)[1].lower() != "auth.old-sparky.com"
            or account_email.lower().count(marker) != 1
            or account_email in emails
            or not validate_password(account.get("password"))
        ):
            raise GuardError("live QA bundle roster account is invalid")
        ids.append(account_id)
        emails.add(account_email)
    if len(set(ids)) != 13:
        raise GuardError("live QA bundle roster IDs are not unique")
    return marker, helper, tuple(ids)


def _active_live_qa_bundle_roster(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    enforce_stale_age: bool,
) -> tuple[str, Path, tuple[str, ...]]:
    install_root = Path(os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT", ""))
    if (
        bundle_path != TRUSTED_SECRET_ROOT / "csp-live-qa.json"
        or platform_root != install_root / "platform"
        or install_root != TRUSTED_PAYLOAD_ROOT / target_sha
        or target_sha != install_root.name
        or os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA") != target_sha
        or os.environ.get("PLATFORM_APP_DIR") != str(APP_DIR)
        or os.environ.get("PLATFORM_LIVE_CSP_QA_BUNDLE") != str(bundle_path)
    ):
        raise GuardError("live QA cleanup target is not the fixed active payload")
    _validate_installed_payload_root(install_root, target_sha=target_sha)
    if _active_release_commit() != target_sha:
        raise GuardError("live QA cleanup target is not the active app release")

    marker, helper, roster_ids = _validated_live_qa_bundle_roster(
        bundle_path,
        enforce_stale_age=enforce_stale_age,
    )
    expected_helper = TRUSTED_SECRET_ROOT / "platform_live_qa_mailbox_helper.py"
    if helper != expected_helper:
        raise GuardError("live QA mailbox helper is not the active fixed helper")
    _verify_active_immutable_helper_binding(
        platform_root=platform_root,
        installed_helper=helper,
    )
    return marker, helper, roster_ids


def _retained_public_failure_roster_fingerprint(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    source_sha: str,
) -> str:
    if (
        os.environ.get("PLATFORM_LIVE_QA_RUNNER_SHA") != source_sha
        or not SHA1_RE.fullmatch(source_sha)
    ):
        raise GuardError("retained public failure source binding is invalid")
    marker, helper, roster_ids = _active_live_qa_bundle_roster(
        bundle_path,
        platform_root=platform_root,
        target_sha=target_sha,
        enforce_stale_age=False,
    )
    fingerprint_input = "\n".join(
        (source_sha, target_sha, marker, str(helper), *roster_ids)
    ).encode("ascii")
    return hashlib.sha256(fingerprint_input).hexdigest()


def prepare_confirmed_retained_public_failure_recovery_state(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    source_sha: str,
    expected_roster_fingerprint: str,
    count_line: str,
    diagnostic_kind: str,
    diagnostic_child_exit: str,
    teardown_line: str,
    lock_fd: int,
) -> Path:
    """Publish exact recovery inventory without mutating retained QA rows."""

    _assert_release_lock_supervisor()
    assert_bundle_lock(bundle_path, lock_fd)
    empty_marker_sha256 = hashlib.sha256(b"").hexdigest()
    if (
        os.environ.get("PLATFORM_LIVE_QA_RUNNER_SHA") != source_sha
        or not SHA1_RE.fullmatch(source_sha)
        or not SHA1_RE.fullmatch(target_sha)
        or os.environ.get("PLATFORM_LIVE_QA_MARKER_SHA256") != empty_marker_sha256
    ):
        raise GuardError("retained public failure source binding is invalid")
    _validate_confirmed_public_failure_counts(
        count_line,
        diagnostic_kind,
        diagnostic_child_exit,
        teardown_line,
        expected_source_sha=source_sha,
        expected_app_sha=target_sha,
        expected_marker_sha256=empty_marker_sha256,
    )
    if not SHA256_RE.fullmatch(expected_roster_fingerprint):
        raise GuardError("retained public failure roster fingerprint is invalid")
    assert_no_recovery_state(bundle_path, include_manual=True)
    assert_liveqa_idle()
    marker, helper, roster_ids = _active_live_qa_bundle_roster(
        bundle_path,
        platform_root=platform_root,
        target_sha=target_sha,
        enforce_stale_age=False,
    )
    fingerprint_input = "\n".join(
        (source_sha, target_sha, marker, str(helper), *roster_ids)
    ).encode("ascii")
    if not secrets.compare_digest(
        hashlib.sha256(fingerprint_input).hexdigest(), expected_roster_fingerprint
    ):
        raise GuardError("retained public failure roster changed during the run")
    return _publish_root_state(
        bundle_path,
        marker=marker,
        roster_ids=roster_ids,
        public_failure_cleanup_recovery=True,
    )


def _validated_stale_bundle_roster(
    bundle_path: Path, *, platform_root: Path, target_sha: str
) -> tuple[str, tuple[str, ...]]:
    """Validate the fixed expired bundle for exact roster-only cleanup."""

    marker, _helper, roster_ids = _active_live_qa_bundle_roster(
        bundle_path,
        platform_root=platform_root,
        target_sha=target_sha,
        enforce_stale_age=True,
    )
    return marker, roster_ids


def _publish_root_state(
    bundle_path: Path,
    *,
    marker: str,
    roster_ids: tuple[str, ...],
    public_failure_cleanup_recovery: bool = False,
) -> Path:
    parent = bundle_path.parent
    stage = parent / f".live-user-qa.setup-{uuid4().hex}"
    final: Path | None = None
    stage_identity: tuple[int, int] | None = None
    try:
        stage.mkdir(mode=0o700)
        os.chown(stage, 0, 0)
        os.chmod(stage, 0o700)
        _sync_directory(parent)
        inventory = stage / "inventory.json"
        _write_new_private_json(
            inventory,
            {
                "version": 1,
                "marker": marker,
                "user_ids": list(roster_ids),
                "tournament_ids": [],
                "media_ids": [],
            },
        )
        phase_path = stage / STATE_PHASE_FILE
        _write_new_private_json(
            phase_path,
            _phase_payload(marker=marker, phase=STATE_PHASE_SETUP),
        )
        _sync_directory(stage)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        for _attempt in range(128):
            suffix = "".join(secrets.choice(alphabet) for _ in range(6))
            candidate = parent / f"live-user-qa.{suffix}"
            if not candidate.exists() and not candidate.is_symlink():
                final = candidate
                break
        if final is None:
            raise GuardError("could not allocate a unique live QA state name")
        _publish_private_json(
            phase_path,
            _phase_payload(marker=marker, phase=STATE_PHASE_ROOT),
        )
        stage_stat = stage.lstat()
        stage_identity = (stage_stat.st_dev, stage_stat.st_ino)
        os.rename(stage, final)
        _sync_directory(parent)
        validate_root_state(bundle_path, final)
        return final
    except BaseException:
        if stage.exists() and stage.is_dir() and not stage.is_symlink():
            try:
                for name in ("inventory.json", STATE_PHASE_FILE):
                    (stage / name).unlink(missing_ok=True)
                stage.rmdir()
                _sync_directory(parent)
            except OSError:
                # An interrupted publication is intentionally retained for the
                # explicit setup-recovery command.
                pass
        if (
            public_failure_cleanup_recovery
            and stage.exists()
            and stage.is_dir()
            and not stage.is_symlink()
        ):
            try:
                retained_stage = stage.lstat()
                if (
                    retained_stage.st_uid == 0
                    and stat.S_IMODE(retained_stage.st_mode) == 0o700
                    and SETUP_NAME_PATTERN.fullmatch(stage.name)
                ):
                    print(
                        "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                        f"state={stage.name}"
                    )
            except OSError:
                pass
        if final is not None and stage_identity is not None:
            try:
                retained = final.lstat()
                if (
                    stat.S_ISDIR(retained.st_mode)
                    and (retained.st_dev, retained.st_ino) == stage_identity
                ):
                    if (
                        public_failure_cleanup_recovery
                        and STATE_NAME_PATTERN.fullmatch(final.name)
                    ):
                        print(
                            "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                            f"state={final.name}"
                        )
                    else:
                        print(
                            f"Live QA root state retained at: {final}",
                            file=sys.stderr,
                        )
            except OSError:
                # Do not replace the original publication failure with a
                # secondary diagnostic error or claim an unverified path.
                pass
        raise


def prepare_root_state(bundle_path: Path) -> Path:
    marker, roster_ids = _bundle_roster_ids(bundle_path)
    return _publish_root_state(bundle_path, marker=marker, roster_ids=roster_ids)


def prepare_stale_bundle_cleanup_state(
    bundle_path: Path,
    *,
    platform_root: Path,
    target_sha: str,
    lock_fd: int,
) -> Path:
    """Create only the exact bundle-derived inventory for stale roster cleanup."""

    _assert_release_lock_supervisor()
    assert_bundle_lock(bundle_path, lock_fd)
    marker, roster_ids = _validated_stale_bundle_roster(
        bundle_path, platform_root=platform_root, target_sha=target_sha
    )
    assert_no_recovery_state(bundle_path, include_manual=True)
    assert_liveqa_idle()
    return _publish_root_state(bundle_path, marker=marker, roster_ids=roster_ids)


def remove_setup_state(bundle_path: Path, setup_dir: Path) -> None:
    marker, roster_ids = _bundle_roster_ids(bundle_path)
    if (
        not setup_dir.is_absolute()
        or setup_dir.parent != bundle_path.parent
        or not SETUP_NAME_PATTERN.fullmatch(setup_dir.name)
    ):
        raise GuardError("setup recovery path is unsafe")
    metadata = setup_dir.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise GuardError("setup recovery directory metadata is unsafe")
    publication_temps = _validated_publication_temps(setup_dir)
    entries = {entry.name for entry in setup_dir.iterdir()} - {
        path.name for path in publication_temps
    }
    if not entries.issubset({"inventory.json", STATE_PHASE_FILE}):
        raise GuardError("setup recovery directory has unexpected contents")
    inventory = setup_dir / "inventory.json"
    if "inventory.json" in entries:
        ids = _validate_inventory(_read_private_json(inventory), marker=marker)
        if ids != {
            "user_ids": roster_ids,
            "tournament_ids": (),
            "media_ids": (),
        }:
            raise GuardError("setup recovery inventory is not pristine")
    phase_path = setup_dir / STATE_PHASE_FILE
    if STATE_PHASE_FILE in entries:
        _validate_phase(
            _read_private_json(phase_path),
            marker=marker,
            allowed=frozenset({STATE_PHASE_SETUP, STATE_PHASE_ROOT}),
        )
    if "inventory.json" in entries:
        inventory.unlink()
    if STATE_PHASE_FILE in entries:
        phase_path.unlink()
    for temporary in publication_temps:
        temporary.unlink()
    setup_dir.rmdir()
    _sync_directory(setup_dir.parent)


def _ensure_root_directory(path: Path, mode: int) -> None:
    created = False
    try:
        path.mkdir(mode=mode, parents=False, exist_ok=False)
        created = True
    except FileExistsError:
        pass
    except OSError as exc:
        raise GuardError("required live QA directory could not be prepared") from exc
    try:
        if created:
            os.chown(path, 0, 0)
            os.chmod(path, mode)
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("required live QA directory could not be prepared") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) != mode
        or resolved != path
    ):
        raise GuardError("required live QA directory metadata is unsafe")


def prepare_browser_gate(bundle_path: Path, state_dir: Path) -> Path:
    assert_liveqa_idle()
    marker, inventory, sessions = validate_root_state(bundle_path, state_dir)
    if sessions is None:
        raise GuardError("browser session fixture is required before privilege drop")
    uid, gid = liveqa_identity()
    _ensure_root_directory(RUN_GATE_ROOT, 0o711)
    gate = RUN_GATE_ROOT / state_dir.name
    _publish_private_json(
        state_dir / STATE_PHASE_FILE,
        _phase_payload(marker=marker, phase=STATE_PHASE_BROWSER_READY),
    )
    try:
        gate.mkdir(mode=0o700)
        inventory_target = gate / "inventory.json"
        sessions_target = gate / "browser-sessions.json"
        shutil.copyfile(inventory, inventory_target)
        shutil.copyfile(sessions, sessions_target)
        for target in (inventory_target, sessions_target):
            os.chown(target, uid, gid)
            os.chmod(target, 0o600)
        for name in ("home", "tmp", "test-results"):
            directory = gate / name
            directory.mkdir(mode=0o700)
            os.chown(directory, uid, gid)
            os.chmod(directory, 0o700)
        _sync_directory(gate)
        os.chown(gate, uid, gid)
        os.chmod(gate, 0o700)
        _sync_directory(RUN_GATE_ROOT)
        payload = _read_private_json(inventory_target, expected_uid=uid)
        _validate_inventory(payload, marker=marker)
        _validate_session_payload(
            _read_private_json(sessions_target, expected_uid=uid), marker=marker
        )
    except BaseException:
        if gate.exists() and gate.is_dir() and not gate.is_symlink():
            shutil.rmtree(gate)
        raise
    _publish_private_json(
        state_dir / STATE_PHASE_FILE,
        _phase_payload(marker=marker, phase=STATE_PHASE_BROWSER_PUBLISHED),
    )
    return gate


def prepare_public_browser_gate() -> Path:
    assert_liveqa_idle()
    uid, gid = liveqa_identity()
    _ensure_root_directory(RUN_GATE_ROOT, 0o711)
    gate = Path(tempfile.mkdtemp(prefix="public-live-qa.", dir=RUN_GATE_ROOT))
    try:
        if not PUBLIC_GATE_NAME_PATTERN.fullmatch(gate.name):
            raise GuardError("public browser gate name is unsafe")
        for name in ("home", "tmp", "test-results"):
            directory = gate / name
            directory.mkdir(mode=0o700)
            os.chown(directory, uid, gid)
            os.chmod(directory, 0o700)
        _sync_directory(gate)
        # Ownership of the gate itself is the final atomic publication step.
        os.chown(gate, uid, gid)
        os.chmod(gate, 0o700)
        _sync_directory(RUN_GATE_ROOT)
    except BaseException:
        if gate.exists() and gate.is_dir() and not gate.is_symlink():
            shutil.rmtree(gate)
        raise
    return gate


def _assert_public_browser_failure_lock() -> None:
    bundle_text = os.environ.get("PLATFORM_LIVE_CSP_QA_BUNDLE", "")
    descriptor_text = os.environ.get(LOCK_ENV_NAME, "")
    if (
        bundle_text != str(TRUSTED_SECRET_ROOT / "csp-live-qa.json")
        or not descriptor_text.isascii()
        or not descriptor_text.isdecimal()
    ):
        raise GuardError("private browser diagnostics require the canonical QA lock")
    try:
        descriptor = int(descriptor_text)
    except ValueError as exc:
        raise GuardError("private browser diagnostics require the canonical QA lock") from exc
    assert_bundle_lock(Path(bundle_text), descriptor)


def _validate_public_browser_gate(gate: Path, *, source_sha: str, app_sha: str, marker_sha256: str) -> None:
    if (
        gate.parent != RUN_GATE_ROOT
        or PUBLIC_GATE_NAME_PATTERN.fullmatch(gate.name) is None
        or COMMIT_PATTERN.fullmatch(source_sha) is None
        or COMMIT_PATTERN.fullmatch(app_sha) is None
        or DIGEST_PATTERN.fullmatch(marker_sha256) is None
    ):
        raise GuardError("private browser diagnostics binding is invalid")
    try:
        root_metadata = RUN_GATE_ROOT.lstat()
        gate_metadata = gate.lstat()
        results_path = gate / "test-results"
        results_metadata = results_path.lstat()
    except OSError as exc:
        raise GuardError("private browser diagnostics gate is unavailable") from exc
    uid, gid = liveqa_identity()
    if (
        stat.S_ISLNK(root_metadata.st_mode)
        or not stat.S_ISDIR(root_metadata.st_mode)
        or RUN_GATE_ROOT.resolve(strict=True) != RUN_GATE_ROOT
        or root_metadata.st_uid != 0
        or root_metadata.st_gid != 0
        or stat.S_IMODE(root_metadata.st_mode) != 0o711
        or stat.S_ISLNK(gate_metadata.st_mode)
        or not stat.S_ISDIR(gate_metadata.st_mode)
        or gate_metadata.st_uid != uid
        or gate_metadata.st_gid != gid
        or stat.S_IMODE(gate_metadata.st_mode) != 0o700
        or stat.S_ISLNK(results_metadata.st_mode)
        or not stat.S_ISDIR(results_metadata.st_mode)
        or results_metadata.st_uid != uid
        or results_metadata.st_gid != gid
        or stat.S_IMODE(results_metadata.st_mode) != 0o700
    ):
        raise GuardError("private browser diagnostics gate metadata is unsafe")


def _read_active_failure_manifest(app_sha: str) -> dict[str, object]:
    install_root = Path(os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT", ""))
    target_sha = os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA", "")
    expected_root = TRUSTED_PAYLOAD_ROOT / app_sha
    _validate_root_secret_parent(TRUSTED_ACTIVE_MANIFEST)
    if (
        COMMIT_PATTERN.fullmatch(app_sha) is None
        or target_sha != app_sha
        or str(install_root) != str(expected_root)
    ):
        raise GuardError("private browser diagnostics target is not the active payload")
    try:
        root_metadata = TRUSTED_SECRET_ROOT.lstat()
        releases_metadata = TRUSTED_PAYLOAD_ROOT.lstat()
        manifest_metadata = TRUSTED_ACTIVE_MANIFEST.lstat()
        pointer_metadata = TRUSTED_ACTIVE_POINTER.lstat()
        pointer_target = TRUSTED_ACTIVE_POINTER.resolve(strict=True)
        payload_metadata = expected_root.lstat()
    except OSError as exc:
        raise GuardError("active private browser diagnostics manifest is unavailable") from exc
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or root_metadata.st_uid != 0
        or root_metadata.st_gid != 0
        or stat.S_IMODE(root_metadata.st_mode) != 0o700
        or not stat.S_ISDIR(releases_metadata.st_mode)
        or releases_metadata.st_uid != 0
        or releases_metadata.st_gid != 0
        or stat.S_IMODE(releases_metadata.st_mode) != 0o755
        or stat.S_ISLNK(manifest_metadata.st_mode)
        or not stat.S_ISREG(manifest_metadata.st_mode)
        or manifest_metadata.st_uid != 0
        or manifest_metadata.st_gid != 0
        or manifest_metadata.st_nlink != 1
        or stat.S_IMODE(manifest_metadata.st_mode) != 0o444
        or manifest_metadata.st_size > MAX_ACTIVE_MANIFEST_BYTES
        or not stat.S_ISLNK(pointer_metadata.st_mode)
        or pointer_metadata.st_uid != 0
        or pointer_metadata.st_gid != 0
        or pointer_metadata.st_nlink != 1
        or pointer_target != expected_root
        or stat.S_ISLNK(payload_metadata.st_mode)
        or not stat.S_ISDIR(payload_metadata.st_mode)
        or payload_metadata.st_uid != 0
        or payload_metadata.st_gid != 0
        or stat.S_IMODE(payload_metadata.st_mode) != 0o555
        or expected_root.resolve(strict=True) != expected_root
    ):
        raise GuardError("active private browser diagnostics metadata is unsafe")
    try:
        descriptor = os.open(
            TRUSTED_ACTIVE_MANIFEST,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            raw = os.read(descriptor, MAX_ACTIVE_MANIFEST_BYTES + 1)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (
            len(raw) > MAX_ACTIVE_MANIFEST_BYTES
            or _fingerprint(opened) != _fingerprint(manifest_metadata)
            or _fingerprint(after) != _fingerprint(opened)
        ):
            raise GuardError("active private browser diagnostics manifest changed")
        manifest = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("active private browser diagnostics manifest is invalid")
            ),
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("active private browser diagnostics manifest is invalid") from exc
    expected_fields = {
        "version",
        "source_sha",
        "release_slug",
        "payload",
        "payload_tree_sha256",
        "files",
    }
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or set(manifest) != expected_fields
        or manifest.get("version") != 1
        or manifest.get("source_sha") != app_sha
        or manifest.get("payload") != str(expected_root)
        or not isinstance(manifest.get("release_slug"), str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", manifest["release_slug"]) is None
        or not isinstance(manifest.get("payload_tree_sha256"), str)
        or DIGEST_PATTERN.fullmatch(manifest["payload_tree_sha256"]) is None
        or not isinstance(files, dict)
        or any(
            not isinstance(relative, str)
            or not relative
            or relative.startswith("/")
            or "\\" in relative
            or any(part in {"", ".", ".."} for part in relative.split("/"))
            or not isinstance(digest, str)
            or DIGEST_PATTERN.fullmatch(digest) is None
            for relative, digest in files.items()
        )
    ):
        raise GuardError("active private browser diagnostics manifest schema is invalid")
    return {
        "source_sha": app_sha,
        "payload_root": expected_root,
        "payload_tree_sha256": manifest["payload_tree_sha256"],
        "manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "files": files,
    }


def _read_bound_failure_source(
    manifest: Mapping[str, object],
    relative: str,
    *,
    allowed_sources: Mapping[str, str] | None = None,
) -> bytes:
    source_map = allowed_sources or LIVE_BROWSER_FAILURE_SOURCE_FILES
    if relative not in source_map:
        raise GuardError("private browser failure source is outside its fixed manifest")
    payload_root = manifest.get("payload_root")
    files = manifest.get("files")
    manifest_path = source_map[relative]
    if not isinstance(payload_root, Path) or not isinstance(files, dict):
        raise GuardError("private browser failure source manifest is invalid")
    expected_digest = files.get(manifest_path)
    if not isinstance(expected_digest, str) or DIGEST_PATTERN.fullmatch(expected_digest) is None:
        raise GuardError("private browser failure source is absent from the active manifest")
    source_path = payload_root / manifest_path
    try:
        metadata = source_path.lstat()
        descriptor = os.open(
            source_path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened = os.fstat(descriptor)
            raw = os.read(descriptor, 1024 * 1024 + 1)
            after = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) not in {0o444, 0o555}
            or metadata.st_size > 1024 * 1024
            or source_path.resolve(strict=True) != source_path
            or len(raw) != metadata.st_size
            or _fingerprint(opened) != _fingerprint(metadata)
            or _fingerprint(after) != _fingerprint(opened)
            or hashlib.sha256(raw).hexdigest() != expected_digest
        ):
            raise GuardError("private browser failure source changed from its manifest")
    except OSError as exc:
        raise GuardError("private browser failure source is unavailable") from exc
    return raw


def _validate_failure_location(
    record: Mapping[str, object],
    manifest: Mapping[str, object],
) -> None:
    source_file = record.get("source_file")
    source_line = record.get("source_line")
    source_column = record.get("source_column")
    source_kind = record.get("source_kind")
    if source_kind == "unavailable":
        if source_file is not None or source_line is not None or source_column is not None:
            raise GuardError("private browser failure location is malformed")
        return
    if (
        not isinstance(source_file, str)
        or source_file not in LIVE_BROWSER_FAILURE_SOURCE_FILES
        or source_file.startswith("/")
        or "\\" in source_file
        or any(part in {"", ".", ".."} for part in source_file.split("/"))
        or type(source_line) is not int
        or not 1 <= source_line <= 10000
        or type(source_column) is not int
        or not 1 <= source_column <= 10000
        or not isinstance(source_kind, str)
        or source_kind not in {"assertion", "test_source", "declaration"}
    ):
        raise GuardError("private browser failure location is malformed")
    source = _read_bound_failure_source(manifest, source_file)
    lines = source.splitlines()
    if source_line > len(lines) or source_column > len(lines[source_line - 1]) + 1:
        raise GuardError("private browser failure location is outside its source")
    line = lines[source_line - 1]
    assertion = re.search(rb"\bexpect(?:\.poll)?\s*\(|\.to[A-Z][A-Za-z0-9]*\s*\(", line)
    if source_kind == "assertion" and assertion is None:
        raise GuardError("private browser assertion location is not an assertion")
    if source_kind == "declaration" and (
        source_file != "tests/smoke/live-launch.spec.ts"
        or re.search(rb"\btest\s*\(", line) is None
    ):
        raise GuardError("private browser declaration location is not a test declaration")


def _validate_page_error_evidence(record: Mapping[str, object]) -> None:
    state = record.get("page_error_state")
    truncated = record.get("page_errors_truncated")
    events = record.get("page_errors")
    if (
        not isinstance(state, str)
        or state not in {"captured", "absent", "unavailable"}
        or type(truncated) is not bool
        or not isinstance(events, list)
        or len(events) > 4
    ):
        raise GuardError("private browser page-error evidence is malformed")
    if state == "absent":
        if truncated or events:
            raise GuardError("private browser absent page-error evidence is malformed")
        return
    if state == "unavailable":
        if events:
            raise GuardError("private browser unavailable page-error evidence is malformed")
        return
    if state == "captured" and not events:
        raise GuardError("private browser captured page-error evidence is empty")
    for event in events:
        if (
            not isinstance(event, list)
            or len(event) != 5
            or not isinstance(event[0], str)
            or event[0] not in LIVE_BROWSER_PAGE_ERROR_CLASSES
            or not isinstance(event[1], str)
            or event[1] not in LIVE_BROWSER_PAGE_ERROR_ROUTES
        ):
            raise GuardError("private browser page-error event is malformed")
        basename, line, column = event[2:]
        no_location = basename is None and line is None and column is None
        bounded_location = (
            isinstance(basename, str)
            and LIVE_BROWSER_PAGE_ERROR_ASSET_BASENAME.fullmatch(basename) is not None
            and type(line) is int
            and 1 <= line <= 1_000_000
            and type(column) is int
            and 1 <= column <= 1_000_000
        )
        if not no_location and not bounded_location:
            raise GuardError("private browser page-error location is malformed")


def _validate_objective_screenshot_evidence(record: Mapping[str, object]) -> None:
    state = record.get("objective_screenshot_state")
    evidence = record.get("objective_screenshot")
    if state == "unavailable":
        if evidence is not None:
            raise GuardError("private objective screenshot unavailable state is malformed")
        return
    current_keys = {
        "schema", "category", "error_name", "phase", "viewport",
        "document_height_bucket", "elapsed_bucket", "page_closed",
        "browser_connected", "crash_observed", "error_code",
    }
    legacy_keys = current_keys - {"error_code"}
    if (
        state != "captured"
        or not isinstance(evidence, dict)
        or frozenset(evidence) not in {frozenset(current_keys), frozenset(legacy_keys)}
    ):
        raise GuardError("private objective screenshot evidence is malformed")
    viewport = evidence.get("viewport")
    if (
        type(evidence.get("schema")) is not int
        or evidence["schema"] != 1
        or not isinstance(evidence.get("category"), str)
        or evidence.get("category") not in {
            "capture_timeout", "test_timeout", "browser_closed_or_crashed",
            "capture_unavailable", "page_navigating", "invalid_geometry",
            "output_eacces", "output_erofs", "output_enospc", "output_efbig",
            "output_enoent", "context_closed", "protocol_capture_error",
            "capture_empty_image", "capture_dimensions_too_large",
            "capture_invalid_clip_dimension", "other",
        }
        or not isinstance(evidence.get("error_name"), str)
        or evidence.get("error_name") not in {"TimeoutError", "TargetClosedError", "Error", "unknown"}
        or not isinstance(evidence.get("phase"), str)
        or evidence.get("phase") not in {"capture"} | ({"resolve_options"} if "error_code" in evidence else set())
        or (
            evidence.get("category") in {
                "context_closed", "protocol_capture_error", "capture_empty_image",
                "capture_dimensions_too_large", "capture_invalid_clip_dimension",
            }
            and evidence.get("phase") != "capture"
        )
        or (
            "error_code" in evidence
            and (
                not isinstance(evidence.get("error_code"), str)
                or evidence.get("error_code") not in {
                    "none", "EACCES", "EROFS", "ENOSPC", "EFBIG", "ENOENT",
                    "EIO", "ETIMEDOUT", "ECONNRESET", "EPIPE", "other",
                }
            )
        )
        or not isinstance(evidence.get("document_height_bucket"), str)
        or evidence.get("document_height_bucket") not in {
            "unavailable", "<10k", "10k-30k", "30k-60k", ">=60k",
        }
        or not isinstance(evidence.get("elapsed_bucket"), str)
        or evidence.get("elapsed_bucket") not in {"<100ms", "<1s", "<5s", "<30s", ">=30s"}
        or type(evidence.get("page_closed")) is not bool
        or type(evidence.get("browser_connected")) is not bool
        or type(evidence.get("crash_observed")) is not bool
        or not isinstance(viewport, dict)
        or set(viewport) != {"width", "height"}
        or any(
            value is not None
            and (type(value) is not int or not 1 <= value <= 10_000)
            for value in viewport.values()
        )
    ):
        raise GuardError("private objective screenshot evidence is malformed")


def _validate_navigation_failure_evidence(record: Mapping[str, object]) -> None:
    state = record.get("navigation_failure_state")
    evidence = record.get("navigation_failure")
    if state == "unavailable":
        if evidence is not None:
            raise GuardError("private navigation failure unavailable state is malformed")
        return
    if state != "captured" or not isinstance(evidence, dict) or set(evidence) != {
        "schema", "test_id", "result_route", "query_present", "hash_present",
        "trailing_slash", "click_dispatched", "click_default_prevented",
        "document_response", "info_rsc_response", "info_rsc_response_phase",
        "info_rsc_response_timing", "main_frame_commit", "soft_nonce", "reload_nonce",
    }:
        raise GuardError("private navigation failure evidence is malformed")
    if (
        type(evidence.get("schema")) is not int
        or evidence["schema"] != 1
        or any(not isinstance(evidence.get(field), str) for field in (
            "test_id", "result_route", "click_default_prevented", "document_response",
            "info_rsc_response", "info_rsc_response_phase", "info_rsc_response_timing",
            "main_frame_commit", "soft_nonce", "reload_nonce",
        ))
        or evidence.get("test_id") != "csp_nonce_rotation"
        or evidence.get("result_route") not in {"root", "info", "other"}
        or any(type(evidence.get(field)) is not bool for field in (
            "query_present", "hash_present", "trailing_slash", "click_dispatched",
        ))
        or evidence.get("click_default_prevented") not in {"unavailable", "true", "false"}
        or evidence.get("document_response") not in {"not_seen", "2xx", "non_2xx", "failed"}
        or evidence.get("info_rsc_response") not in {
            "not_seen", "pending", "2xx", "non_2xx", "failed",
        }
        or evidence.get("info_rsc_response_phase") not in {
            "not_seen", "before_click", "during_click", "after_click",
        }
        or evidence.get("info_rsc_response_timing") not in {
            "unavailable", "<100ms", "<1s", "<5s", ">=5s",
        }
        or (
            evidence.get("info_rsc_response_phase") == "not_seen"
            and (
                evidence.get("info_rsc_response") != "not_seen"
                or evidence.get("info_rsc_response_timing") != "unavailable"
            )
        )
        or (
            evidence.get("info_rsc_response_phase") != "not_seen"
            and evidence.get("info_rsc_response") == "not_seen"
        )
        or evidence.get("main_frame_commit") not in {
            "not_seen", "info", "other_origin", "failed",
        }
        or evidence.get("soft_nonce") not in {"not_read", "missing", "stable", "changed"}
        or evidence.get("reload_nonce") not in {
            "not_read", "missing", "rotated", "unchanged",
        }
    ):
        raise GuardError("private navigation failure evidence is malformed")


def _validate_decoded_image_failure_evidence(record: Mapping[str, object]) -> None:
    state = record.get("decoded_image_failure_state")
    evidence = record.get("decoded_image_failure")
    if state == "unavailable":
        if evidence is not None:
            raise GuardError("private decoded-image unavailable state is malformed")
        return
    if state != "captured" or not isinstance(evidence, dict) or set(evidence) != {
        "schema", "patch_id", "role", "section_index", "element_index", "state",
        "decode_error", "current_src_present", "current_src_changed",
        "width_bucket", "height_bucket",
    }:
        raise GuardError("private decoded-image evidence is malformed")
    patch_id = evidence.get("patch_id")
    role = evidence.get("role")
    section_index = evidence.get("section_index")
    element_index = evidence.get("element_index")
    if (
        type(evidence.get("schema")) is not int
        or evidence["schema"] != 1
        or not isinstance(patch_id, str)
        or re.fullmatch(r"[1-9][0-9]{0,15}", patch_id) is None
        or any(not isinstance(evidence.get(field), str) for field in (
            "role", "state", "decode_error", "width_bucket", "height_bucket",
        ))
        or role not in {"hero", "objective", "ability"}
        or (section_index is not None and (type(section_index) is not int or not 0 <= section_index <= 127))
        or (element_index is not None and (type(element_index) is not int or not 0 <= element_index <= 1023))
        or (role in {"hero", "objective"} and (
            section_index is None or element_index is not None
        ))
        or (role == "ability" and (section_index is None or element_index is None))
        or evidence.get("state") not in {
            "not_complete", "decode_pending", "decode_rejected", "zero_dimensions",
        }
        or evidence.get("decode_error") not in {"none", "timeout", "rejected", "other"}
        or type(evidence.get("current_src_present")) is not bool
        or type(evidence.get("current_src_changed")) is not bool
        or evidence.get("width_bucket") not in {"zero", "1-32", "33-128", "129-512", ">512", "unavailable"}
        or evidence.get("height_bucket") not in {"zero", "1-32", "33-128", "129-512", ">512", "unavailable"}
        or (evidence["state"] == "zero_dimensions" and (
            evidence["width_bucket"] != "zero" and evidence["height_bucket"] != "zero"
        ))
        or (evidence["state"] == "decode_rejected" and evidence["decode_error"] == "none")
    ):
        raise GuardError("private decoded-image evidence is malformed")


def _validate_image_inventory_evidence(record: Mapping[str, object]) -> None:
    state = record.get("image_inventory_state")
    inventory = record.get("image_inventory")
    if state == "unavailable":
        if inventory is not None:
            raise GuardError("private image inventory unavailable state is malformed")
        return
    if state != "captured" or not isinstance(inventory, dict) or set(inventory) != {
        "schema", "routes",
    }:
        raise GuardError("private image inventory evidence is malformed")
    schema = inventory.get("schema")
    routes = inventory.get("routes")
    if (
        type(schema) is not int
        or schema not in {1, 2}
        or not isinstance(routes, list)
        or not 1 <= len(routes) <= 3
    ):
        raise GuardError("private image inventory schema is malformed")
    seen_routes: set[str] = set()
    for route in routes:
        if not isinstance(route, dict):
            raise GuardError("private image inventory route is malformed")
        legacy_keys = {
            "schema", "route", "image_count", "missing_current_src_count",
            "unloaded_count", "complete", "counts_truncated",
        }
        expected_keys = legacy_keys if schema == 1 else legacy_keys | {
            "coverage", "image_entries_truncated", "images",
        }
        if set(route) != expected_keys:
            raise GuardError("private image inventory route is malformed")
        route_name = route.get("route")
        image_count = route.get("image_count")
        missing_current_src = route.get("missing_current_src_count")
        unloaded = route.get("unloaded_count")
        complete = route.get("complete")
        counts_truncated = route.get("counts_truncated")
        if (
            type(route.get("schema")) is not int
            or route.get("schema") != schema
            or not isinstance(route_name, str)
            or route_name not in LIVE_BROWSER_IMAGE_INVENTORY_ROUTES
            or route_name in seen_routes
            or type(image_count) is not int
            or not 0 <= image_count <= LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT
            or type(missing_current_src) is not int
            or not 0 <= missing_current_src <= LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT
            or type(unloaded) is not int
            or not 0 <= unloaded <= LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT
            or type(complete) is not bool
            or type(counts_truncated) is not bool
            or missing_current_src > image_count
            or unloaded > image_count
            or (counts_truncated and image_count != LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT)
            or (complete and (
                image_count == 0 or missing_current_src != 0 or unloaded != 0
            ))
        ):
            raise GuardError("private image inventory route values are malformed")
        if schema == 2:
            _validate_image_inventory_route_v2(
                route, image_count=image_count,
            )
        seen_routes.add(route_name)


def _validate_image_inventory_route_v2(
    route: Mapping[str, object],
    *,
    image_count: int,
) -> None:
    coverage = route.get("coverage")
    images = route.get("images")
    if (
        not isinstance(coverage, dict)
        or set(coverage) != {
            "network_state", "csp_state", "unmatched_csp_count", "csp_events_truncated",
        }
        or not isinstance(coverage.get("network_state"), str)
        or coverage.get("network_state") not in {"captured", "truncated", "unavailable"}
        or not isinstance(coverage.get("csp_state"), str)
        or coverage.get("csp_state") not in {"captured", "truncated", "unavailable"}
        or type(coverage.get("unmatched_csp_count")) is not int
        or not 0 <= coverage["unmatched_csp_count"] <= LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_EVENTS
        or type(coverage.get("csp_events_truncated")) is not bool
        or (coverage["csp_events_truncated"] and coverage["csp_state"] != "truncated")
        or not isinstance(images, list)
        or len(images) > LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_ENTRIES
        or type(route.get("image_entries_truncated")) is not bool
        or (route["image_entries_truncated"] and len(images) >= image_count)
        or (not route["image_entries_truncated"] and len(images) != image_count)
    ):
        raise GuardError("private image inventory coverage is malformed")

    seen_ordinals: set[int] = set()
    for image in images:
        if not isinstance(image, dict) or set(image) != {
            "ordinal", "generation", "src_present", "srcset_present", "complete",
            "natural_width_positive", "current_src_present", "loading", "viewport_state",
            "scroll_attempted", "request_state", "response_received",
            "response_status_class", "request_finished", "request_failed",
            "request_failure_class", "csp_state", "csp_image_block_count",
            "terminal_duration_bucket",
        }:
            raise GuardError("private image inventory image is malformed")
        ordinal = image.get("ordinal")
        generation = image.get("generation")
        boolean_fields = (
            "src_present", "srcset_present", "complete", "natural_width_positive",
            "current_src_present", "scroll_attempted",
        )
        if (
            type(ordinal) is not int
            or not 1 <= ordinal <= LIVE_BROWSER_IMAGE_INVENTORY_MAX_COUNT
            or ordinal in seen_ordinals
            or ordinal > image_count
            or type(generation) is not int
            or not 1 <= generation <= 1024
            or any(type(image.get(field)) is not bool for field in boolean_fields)
            or not isinstance(image.get("loading"), str)
            or image.get("loading") not in {"lazy", "eager", "unknown"}
            or not isinstance(image.get("viewport_state"), str)
            or image.get("viewport_state") not in {"intersecting", "outside", "unknown"}
            or not isinstance(image.get("request_state"), str)
            or image.get("request_state") not in {
                "not_observed", "pending", "response_received", "request_finished",
                "request_failed", "ambiguous", "unavailable",
            }
            or (
                image.get("response_received") is not None
                and type(image.get("response_received")) is not bool
            )
            or not isinstance(image.get("response_status_class"), str)
            or image.get("response_status_class") not in {
                "none", "2xx", "3xx", "4xx", "5xx", "other", "ambiguous", "unavailable",
            }
            or (
                image.get("request_finished") is not None
                and type(image.get("request_finished")) is not bool
            )
            or (
                image.get("request_failed") is not None
                and type(image.get("request_failed")) is not bool
            )
            or not isinstance(image.get("request_failure_class"), str)
            or image.get("request_failure_class") not in {
                "none", "dns", "connection", "timeout", "tls", "aborted", "other",
                "ambiguous", "unavailable",
            }
            or not isinstance(image.get("csp_state"), str)
            or image.get("csp_state") not in {"matched", "not_observed", "ambiguous", "unavailable"}
            or type(image.get("csp_image_block_count")) is not int
            or not 0 <= image["csp_image_block_count"] <= LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_EVENTS
            or not isinstance(image.get("terminal_duration_bucket"), str)
            or image.get("terminal_duration_bucket") not in {
                "<100ms", "<1s", "<5s", ">=5s", "not_observed", "ambiguous", "unavailable",
            }
        ):
            raise GuardError("private image inventory image values are malformed")

        state = image["request_state"]
        response = image["response_received"]
        status = image["response_status_class"]
        finished = image["request_finished"]
        failed = image["request_failed"]
        failure_class = image["request_failure_class"]
        duration = image["terminal_duration_bucket"]
        if (
            (state == "not_observed" and (
                response is not False or status != "none" or finished is not False
                or failed is not False or failure_class != "none" or duration != "not_observed"
            ))
            or (state == "pending" and (
                response is not False or status != "none"
                or finished is not False or failed is not False or failure_class != "none"
                or duration not in {"<100ms", "<1s", "<5s", ">=5s"}
            ))
            or (state == "response_received" and (
                response is not True or finished is not False or failed is not False
                or status in {"none", "ambiguous", "unavailable"}
                or duration not in {"<100ms", "<1s", "<5s", ">=5s"}
            ))
            or (state == "request_finished" and (
                finished is not True or failed is not False or failure_class != "none"
                or duration not in {"<100ms", "<1s", "<5s", ">=5s"}
            ))
            or (state == "request_failed" and (
                failed is not True or finished is not False or failure_class == "none"
                or duration not in {"<100ms", "<1s", "<5s", ">=5s"}
            ))
            or (state in {"ambiguous", "unavailable"} and (
                response is not None or status != state or finished is not None
                or failed is not None or failure_class != state or duration != state
            ))
            or ((response is False) != (status == "none"))
            or (response is True and status in {"none", "ambiguous", "unavailable"})
            or (finished is True and failed is True)
            or ((image["csp_state"] == "matched") != (image["csp_image_block_count"] > 0))
            or (image["csp_state"] == "not_observed" and image["csp_image_block_count"] != 0)
            or (coverage["network_state"] != "captured" and state != "unavailable")
            or (coverage["csp_state"] == "unavailable" and image["csp_state"] != "unavailable")
            or (coverage["csp_state"] == "truncated" and image["csp_state"] == "not_observed")
        ):
            raise GuardError("private image inventory lifecycle is malformed")
        seen_ordinals.add(ordinal)


def _validate_browser_request_failure_evidence(record: Mapping[str, object]) -> None:
    state = record.get("browser_request_failure_state")
    evidence = record.get("browser_request_failures")
    if state == "unavailable":
        if evidence is not None:
            raise GuardError("private browser request-failure evidence is malformed")
        return
    if not isinstance(state, str) or state not in {"captured", "truncated"} or not isinstance(evidence, dict):
        raise GuardError("private browser request-failure evidence is malformed")
    schema = evidence.get("schema", 1)
    expected_evidence_keys = {"failure_phase", "truncated", "events"}
    if schema == 2:
        expected_evidence_keys.add("schema")
    if type(schema) is not int or schema not in {1, 2} or set(evidence) != expected_evidence_keys:
        raise GuardError("private browser request-failure evidence is malformed")
    events = evidence.get("events")
    truncated = evidence.get("truncated")
    if (
        not isinstance(evidence.get("failure_phase"), str)
        or evidence.get("failure_phase") not in {"body", "hook", "both", "unknown"}
        or type(truncated) is not bool
        or state != ("truncated" if truncated else "captured")
        or not isinstance(events, list)
        or len(events) > LIVE_BROWSER_REQUEST_FAILURE_MAX_ENTRIES
    ):
        raise GuardError("private browser request-failure evidence is malformed")
    for index, event in enumerate(events):
        expected_event_keys = {
            "ordinal", "resource_type", "route_scope", "navigation_relation",
            "failure_class", "duration_bucket",
        }
        if schema == 2:
            expected_event_keys.update({
                "method", "failure_route_scope", "endpoint_family", "navigation_phase",
            })
        if not isinstance(event, dict) or set(event) != expected_event_keys:
            raise GuardError("private browser request-failure event is malformed")
        if (
            type(event.get("ordinal")) is not int
            or event["ordinal"] != index + 1
            or not isinstance(event.get("resource_type"), str)
            or event.get("resource_type") not in {
                "document", "image", "stylesheet", "script", "font", "media",
                "xhr", "fetch", "other", "unknown",
            }
            or not isinstance(event.get("route_scope"), str)
            or event.get("route_scope") not in {
                "home", "patch", "tournaments", "other", "unknown",
            }
            or not isinstance(event.get("navigation_relation"), str)
            or event.get("navigation_relation") not in {"same", "changed", "unknown"}
            or not isinstance(event.get("failure_class"), str)
            or event.get("failure_class") not in {
                "dns", "connection", "timeout", "tls", "aborted", "cancelled", "other",
            }
            or not isinstance(event.get("duration_bucket"), str)
            or event.get("duration_bucket") not in {
                "<100ms", "<1s", "<5s", ">=5s", "unavailable",
            }
        ):
            raise GuardError("private browser request-failure event is malformed")
        if schema == 2 and (
            not isinstance(event.get("method"), str)
            or event.get("method") not in LIVE_USER_BROWSER_GATE_METHODS
            or not isinstance(event.get("failure_route_scope"), str)
            or event.get("failure_route_scope") not in {
                "home", "patch", "tournaments", "other", "unknown",
            }
            or not isinstance(event.get("endpoint_family"), str)
            or event.get("endpoint_family") not in {
                "api_content", "api_patch_content", "api_tournaments", "api_users",
                "api_other", "same_origin_other", "external", "unknown",
            }
            or not isinstance(event.get("navigation_phase"), str)
            or event.get("navigation_phase") not in {
                "none", "pending_same_route", "pending_route_change", "unknown",
            }
        ):
            raise GuardError("private browser request-failure event is malformed")


def _validate_live_user_api_failure(value: object) -> None:
    if not isinstance(value, dict) or set(value) != {
        "kind", "operation", "method", "expected_status", "actual_status",
    }:
        raise GuardError("private UserQA API failure evidence is malformed")
    kind = value.get("kind")
    operation = value.get("operation")
    method = value.get("method")
    expected_status = value.get("expected_status")
    actual_status = value.get("actual_status")
    expected = LIVE_USER_FAILURE_OPERATIONS.get(operation) if isinstance(operation, str) else None
    if (
        not isinstance(kind, str)
        or kind not in {"unexpected_status", "invalid_json", "request_error"}
        or expected is None
        or not isinstance(method, str)
        or method != expected[0]
        or type(expected_status) is not int
        or expected_status != expected[1]
        or (
            kind == "request_error"
            and actual_status is not None
        )
        or (
            kind != "request_error"
            and (type(actual_status) is not int or not 100 <= actual_status <= 599)
        )
        or (
            kind == "unexpected_status"
            and actual_status == expected_status
        )
        or (
            kind == "invalid_json"
            and actual_status != expected_status
        )
    ):
        raise GuardError("private UserQA API failure evidence is malformed")


def _validate_live_user_browser_gate_evidence(record: Mapping[str, object], *, retained: bool = False) -> None:
    state = record.get("browser_gate_state")
    evidence = record.get("browser_gate")
    if state == "unavailable":
        if evidence is not None:
            raise GuardError("private UserQA browser-gate evidence is malformed")
        return
    if state != "captured" or not isinstance(evidence, dict):
        raise GuardError("private UserQA browser-gate evidence is malformed")
    if (
        set(evidence) != {
            "schema", "coverage", "counts", "counts_truncated", "events_truncated", "events",
        }
        or type(evidence.get("schema")) is not int
        or evidence.get("schema") not in {2, 3}
        or evidence.get("coverage") != "journey_logout_before_context_close"
        or type(evidence.get("counts_truncated")) is not bool
        or type(evidence.get("events_truncated")) is not bool
        or not isinstance(evidence.get("counts"), dict)
        or set(evidence["counts"]) != set(LIVE_USER_BROWSER_GATE_COUNT_FIELDS)
        or any(
            type(evidence["counts"].get(field)) is not int
            or not 0 <= evidence["counts"][field] <= LIVE_USER_BROWSER_GATE_MAX_COUNT
            for field in LIVE_USER_BROWSER_GATE_COUNT_FIELDS
        )
        or not isinstance(evidence.get("events"), list)
        or len(evidence["events"]) > LIVE_USER_BROWSER_GATE_MAX_EVENTS
        or (
            evidence["events_truncated"]
            and len(evidence["events"]) != LIVE_USER_BROWSER_GATE_MAX_EVENTS
        )
    ):
        raise GuardError("private UserQA browser-gate evidence is malformed")

    origin_families = RETAINED_BROWSER_GATE_ORIGIN_FAMILIES if retained else LIVE_USER_BROWSER_GATE_ORIGIN_FAMILIES
    sampled_counts = dict.fromkeys(LIVE_USER_BROWSER_GATE_COUNT_FIELDS, 0)
    for event in evidence["events"]:
        kind = event.get("kind") if isinstance(event, dict) else None
        phase = event.get("phase") if isinstance(event, dict) else None
        if (
            not isinstance(event, dict)
            or not isinstance(kind, str)
            or kind not in LIVE_USER_BROWSER_GATE_KINDS
            or not isinstance(phase, str)
            or phase not in {"journey", "logout"}
        ):
            raise GuardError("private UserQA browser-gate event is malformed")
        expected_keys = {
            "csp_violation": {"kind", "phase", "disposition", "directive"},
            "csp_console": {"kind", "phase"},
            "forbidden_request": {"kind", "phase", "resource_type", "method", "route"},
            "page_error": {"kind", "phase"},
            "request_failed": (
                {
                    "kind", "phase", "resource_type", "method", "route", "failure_class",
                }
                if evidence["schema"] == 2
                else {
                    "kind", "phase", "resource_type", "method", "route", "failure_class",
                    "origin_family", "context_role", "checkpoint",
                }
            ),
        }[kind]
        if set(event) != expected_keys:
            raise GuardError("private UserQA browser-gate event has unknown fields")
        disposition = event.get("disposition")
        directive = event.get("directive")
        if kind == "csp_violation" and (
            not isinstance(disposition, str)
            or disposition not in {"enforce", "report_only", "unknown"}
            or not isinstance(directive, str)
            or directive not in LIVE_USER_BROWSER_GATE_DIRECTIVES
        ):
            raise GuardError("private UserQA CSP event is malformed")
        resource_type = event.get("resource_type")
        method = event.get("method")
        route = event.get("route")
        if kind in {"forbidden_request", "request_failed"} and (
            not isinstance(resource_type, str)
            or resource_type not in LIVE_USER_BROWSER_GATE_RESOURCE_TYPES
            or not isinstance(method, str)
            or method not in LIVE_USER_BROWSER_GATE_METHODS
            or not isinstance(route, str)
            or route not in LIVE_USER_BROWSER_GATE_ROUTES
        ):
            raise GuardError("private UserQA browser request event is malformed")
        failure_class = event.get("failure_class")
        if kind == "request_failed" and (
            not isinstance(failure_class, str)
            or failure_class not in LIVE_USER_BROWSER_GATE_FAILURE_CLASSES
        ):
            raise GuardError("private UserQA browser request failure is malformed")
        if kind == "request_failed" and evidence["schema"] == 3 and (
            not isinstance(event.get("origin_family"), str)
            or event.get("origin_family") not in origin_families
            or not isinstance(event.get("context_role"), str)
            or event.get("context_role") not in LIVE_USER_BROWSER_GATE_CONTEXT_ROLES
            or not isinstance(event.get("checkpoint"), str)
            or event.get("checkpoint") not in LIVE_USER_BROWSER_GATE_CHECKPOINTS
        ):
            raise GuardError("private UserQA browser request context is malformed")
        sampled_counts[kind] += 1
    if any(
        evidence["counts"][field] < sampled_counts[field]
        for field in LIVE_USER_BROWSER_GATE_COUNT_FIELDS
    ):
        raise GuardError("private UserQA browser-gate counts are inconsistent")


def _validate_live_user_failure_location(
    record: Mapping[str, object],
    manifest: Mapping[str, object] | None = None,
) -> None:
    source_file = record.get("source_file")
    source_line = record.get("source_line")
    source_column = record.get("source_column")
    source_kind = record.get("source_kind")
    if source_kind == "unavailable":
        if source_file is not None or source_line is not None or source_column is not None:
            raise GuardError("private UserQA failure location is malformed")
        return
    if (
        source_kind != "test_error_location"
        or not isinstance(source_file, str)
        or source_file not in LIVE_USER_FAILURE_SOURCE_FILES
        or type(source_line) is not int
        or not 1 <= source_line <= 10000
        or type(source_column) is not int
        or not 1 <= source_column <= 10000
    ):
        raise GuardError("private UserQA failure location is malformed")
    if manifest is not None:
        source = _read_bound_failure_source(
            manifest,
            source_file,
            allowed_sources=LIVE_USER_FAILURE_SOURCE_FILES,
        )
        lines = source.splitlines()
        if source_line > len(lines) or source_column > len(lines[source_line - 1]) + 1:
            raise GuardError("private UserQA failure location is outside its source")


def _failure_report_store_directory(*, create: bool) -> int:
    _validate_root_secret_parent(TRUSTED_FAILURE_DIAGNOSTICS_ROOT)
    if create:
        _ensure_root_directory(TRUSTED_FAILURE_DIAGNOSTICS_ROOT, 0o700)
    try:
        path_metadata = TRUSTED_FAILURE_DIAGNOSTICS_ROOT.lstat()
        descriptor = os.open(
            TRUSTED_FAILURE_DIAGNOSTICS_ROOT,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened = os.fstat(descriptor)
        resolved = TRUSTED_FAILURE_DIAGNOSTICS_ROOT.resolve(strict=True)
    except OSError as exc:
        raise GuardError("private browser diagnostics store is unavailable") from exc
    if (
        resolved != TRUSTED_FAILURE_DIAGNOSTICS_ROOT
        or stat.S_ISLNK(path_metadata.st_mode)
        or not stat.S_ISDIR(path_metadata.st_mode)
        or path_metadata.st_uid != 0
        or path_metadata.st_gid != 0
        or stat.S_IMODE(path_metadata.st_mode) != 0o700
        or path_metadata.st_nlink < 2
        or (path_metadata.st_dev, path_metadata.st_ino)
        != (opened.st_dev, opened.st_ino)
    ):
        os.close(descriptor)
        raise GuardError("private browser diagnostics store metadata is unsafe")
    return descriptor


def _assert_failure_report_name_unused(gate: Path) -> None:
    descriptor = _failure_report_store_directory(create=False)
    try:
        names = (
            [f"{gate.name}.failure-v3.json"]
            if STATE_NAME_PATTERN.fullmatch(gate.name)
            else [f"{gate.name}.failure-v{version}.json" for version in (1, 2, 4)]
        )
        for name in names:
            try:
                os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise GuardError("private browser diagnostics gate identity cannot be checked") from exc
            raise GuardError("private browser diagnostics gate identity was already used")
    finally:
        os.close(descriptor)


def _read_failure_store_file(directory_fd: int, name: str) -> tuple[os.stat_result, bytes]:
    try:
        path_metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        descriptor = os.open(
            name,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        try:
            opened = os.fstat(descriptor)
            if (
                not stat.S_ISREG(path_metadata.st_mode)
                or stat.S_ISLNK(path_metadata.st_mode)
                or path_metadata.st_uid != 0
                or path_metadata.st_gid != 0
                or path_metadata.st_nlink != 1
                or stat.S_IMODE(path_metadata.st_mode) != 0o600
                or path_metadata.st_size > LIVE_BROWSER_FAILURES_MAX_BYTES
                or _fingerprint(path_metadata) != _fingerprint(opened)
            ):
                raise GuardError("private browser diagnostics entry metadata is unsafe")
            raw = os.read(descriptor, LIVE_BROWSER_FAILURES_MAX_BYTES + 1)
            after = os.fstat(descriptor)
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (
                len(raw) != opened.st_size
                or len(raw) > LIVE_BROWSER_FAILURES_MAX_BYTES
                or _fingerprint(after) != _fingerprint(opened)
                or _fingerprint(current) != _fingerprint(opened)
            ):
                raise GuardError("private browser diagnostics entry changed while reading")
        finally:
            os.close(descriptor)
    except OSError as exc:
        raise GuardError("private browser diagnostics entry is unavailable") from exc
    return path_metadata, raw


def _validate_retained_failure_report(name: str, raw: bytes) -> None:
    if name.endswith(".failure-v3.json"):
        schema = 3
        gate = name.removesuffix(".failure-v3.json")
    elif name.endswith(".failure-v4.json"):
        schema = 4
        gate = name.removesuffix(".failure-v4.json")
    elif name.endswith(".failure-v1.json"):
        schema = 1
        gate = name.removesuffix(".failure-v1.json")
    elif name.endswith(".failure-v2.json"):
        schema = 2
        gate = name.removesuffix(".failure-v2.json")
    else:
        raise GuardError("retained private browser diagnostics name is invalid")
    try:
        payload = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("private browser diagnostics JSON is invalid")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GuardError("retained private browser diagnostics record is invalid") from exc
    valid_gate = (
        bool(STATE_NAME_PATTERN.fullmatch(gate))
        if schema == 3
        else bool(PUBLIC_GATE_NAME_PATTERN.fullmatch(gate))
    )
    expected_keys = {
        "schema", "gate", "source_sha", "app_sha", "marker_sha256",
        "payload_manifest_sha256", "payload_tree_sha256", "observed_at",
        "run_status", "failures",
    }
    if schema == 4:
        expected_keys = {
            "schema", "gate", "source_sha", "app_sha", "marker_sha256",
            "observed_at", "run_status", "failure_reason", "failures",
        }
    if (
        not isinstance(payload, dict)
        or set(payload) != expected_keys
        or type(payload.get("schema")) is not int
        or payload.get("schema") != schema
        or payload.get("gate") != gate
        or not valid_gate
        or not isinstance(payload.get("source_sha"), str)
        or COMMIT_PATTERN.fullmatch(payload["source_sha"]) is None
        or not isinstance(payload.get("app_sha"), str)
        or COMMIT_PATTERN.fullmatch(payload["app_sha"]) is None
        or not isinstance(payload.get("marker_sha256"), str)
        or DIGEST_PATTERN.fullmatch(payload["marker_sha256"]) is None
        or (schema != 4 and not isinstance(payload.get("payload_manifest_sha256"), str))
        or (schema != 4 and DIGEST_PATTERN.fullmatch(payload["payload_manifest_sha256"]) is None)
        or (schema != 4 and not isinstance(payload.get("payload_tree_sha256"), str))
        or (schema != 4 and DIGEST_PATTERN.fullmatch(payload["payload_tree_sha256"]) is None)
        or not isinstance(payload.get("observed_at"), str)
        or re.fullmatch(r"20[0-9]{2}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", payload["observed_at"]) is None
        or not isinstance(payload.get("run_status"), str)
        or payload.get("run_status") not in {"failed", "timedout", "interrupted"}
        or not isinstance(payload.get("failures"), list)
        or (schema == 4 and payload.get("failure_reason") != "rich_report_unavailable")
        or (
            len(payload["failures"]) != 1
            if schema == 3
            else len(payload["failures"]) > 32768
        )
    ):
        raise GuardError("retained private browser diagnostics schema is invalid")


    seen: set[tuple[str, str, int]] = set()
    for failure in payload["failures"]:
        expected_failure_keys = {
            "id", "project", "status", "attempt", "source_file",
            "source_line", "source_column", "source_kind",
        }
        if schema == 2:
            expected_failure_keys.update(
                {"page_error_state", "page_errors_truncated", "page_errors"}
            )
        elif schema == 4:
            expected_failure_keys = {"id", "project", "status", "attempt"}
        elif schema == 3:
            expected_failure_keys.update(
                {"api_failure_state", "api_failure"}
            )
        allowed_failure_key_sets = {frozenset(expected_failure_keys)}
        failure_id = failure.get("id") if isinstance(failure, dict) else None
        browser_request_failure_keys = {
            "browser_request_failure_state", "browser_request_failures",
        }
        if (
            schema == 2
            and failure_id in LIVE_BROWSER_FAILURE_DIAGNOSTIC_NAMES
            and failure_id != "image_csp_hosts"
        ):
            allowed_failure_key_sets.add(
                frozenset(expected_failure_keys | browser_request_failure_keys)
            )
        if schema == 3:
            allowed_failure_key_sets.add(
                frozenset(expected_failure_keys | {"browser_gate_state", "browser_gate"})
            )
        if schema == 2 and failure_id == "image_csp_hosts":
            image_keys = {"image_inventory_state", "image_inventory"}
            allowed_failure_key_sets.update({
                frozenset(expected_failure_keys | image_keys),
                frozenset(expected_failure_keys | image_keys | browser_request_failure_keys),
            })
        if schema == 2 and failure_id == "objective_icons":
            screenshot_keys = {"objective_screenshot_state", "objective_screenshot"}
            allowed_failure_key_sets.add(frozenset(expected_failure_keys | screenshot_keys))
            allowed_failure_key_sets.add(
                frozenset(expected_failure_keys | screenshot_keys | browser_request_failure_keys)
            )
        if schema == 2 and failure_id == "csp_nonce_rotation":
            navigation_keys = {"navigation_failure_state", "navigation_failure"}
            allowed_failure_key_sets.add(frozenset(expected_failure_keys | navigation_keys))
            allowed_failure_key_sets.add(
                frozenset(expected_failure_keys | navigation_keys | browser_request_failure_keys)
            )
        if schema == 2 and failure_id in PATCH_OWNER_SECTION_READER_IDS:
            decoded_image_keys = {"decoded_image_failure_state", "decoded_image_failure"}
            allowed_failure_key_sets.add(frozenset(expected_failure_keys | decoded_image_keys))
            allowed_failure_key_sets.add(
                frozenset(expected_failure_keys | decoded_image_keys | browser_request_failure_keys)
            )
        source_location_keys = {
            "source_file", "source_line", "source_column", "source_kind",
        }
        allowed_failure_key_sets.update(
            frozenset(set(keys) - source_location_keys)
            for keys in tuple(allowed_failure_key_sets)
            if source_location_keys.issubset(keys)
        )
        if (
            not isinstance(failure, dict)
            or (
                frozenset(failure) not in allowed_failure_key_sets
                and frozenset(set(failure) - {"duration_vs_timeout"})
                not in allowed_failure_key_sets
            )
            or not isinstance(failure.get("id"), str)
            or failure["id"] not in ({"live_user_journey"} if schema == 3 else LIVE_BROWSER_FAILURE_DIAGNOSTIC_NAMES)
            or not isinstance(failure.get("project"), str)
            or failure["project"] not in ({"live-desktop"} if schema == 3 else {
                "live-desktop", "live-mobile", "live-webkit-mobile",
            })
            or not isinstance(failure.get("status"), str)
            or failure["status"] not in {"failed", "timedOut", "interrupted"}
            or type(failure.get("attempt")) is not int
            or (failure["attempt"] != 1 if schema == 3 else not 1 <= failure["attempt"] <= 32768)
        ):
            raise GuardError("retained private browser diagnostics record is invalid")
        key = (failure["id"], failure["project"], failure["attempt"])
        if key in seen:
            raise GuardError("retained private browser diagnostics record is duplicated")
        seen.add(key)
        if schema == 2:
            _validate_failure_duration_vs_timeout(failure)
            _validate_page_error_evidence(failure)
            if "objective_screenshot_state" in failure or "objective_screenshot" in failure:
                if failure.get("id") != "objective_icons":
                    raise GuardError("private objective screenshot evidence is bound to the wrong test")
                _validate_objective_screenshot_evidence(failure)
            if "image_inventory_state" in failure or "image_inventory" in failure:
                _validate_image_inventory_evidence(failure)
            if "browser_request_failure_state" in failure or "browser_request_failures" in failure:
                _validate_browser_request_failure_evidence(failure)
            if "navigation_failure_state" in failure or "navigation_failure" in failure:
                if failure.get("id") != "csp_nonce_rotation":
                    raise GuardError("private navigation evidence is bound to the wrong test")
                _validate_navigation_failure_evidence(failure)
            if "decoded_image_failure_state" in failure or "decoded_image_failure" in failure:
                if failure.get("id") not in PATCH_OWNER_SECTION_READER_IDS:
                    raise GuardError("private decoded-image evidence is bound to the wrong test")
                _validate_decoded_image_failure_evidence(failure)
        if schema == 4:
            continue
        if schema == 3:
            expected_run_status = {
                "failed": "failed",
                "timedOut": "timedout",
                "interrupted": "interrupted",
            }.get(failure["status"])
            if payload["run_status"] != expected_run_status:
                raise GuardError("retained UserQA failure status does not match run status")
            _validate_live_user_failure_location(failure)
            api_state = failure.get("api_failure_state")
            api_failure = failure.get("api_failure")
            if api_state == "unavailable":
                if api_failure is not None:
                    raise GuardError("retained UserQA API evidence is invalid")
            elif api_state == "captured":
                if failure.get("source_kind") != "test_error_location":
                    raise GuardError("retained UserQA API evidence lacks a terminal error location")
                _validate_live_user_api_failure(api_failure)
            else:
                raise GuardError("retained UserQA API evidence is invalid")
            if "browser_gate_state" in failure or "browser_gate" in failure:
                _validate_live_user_browser_gate_evidence(failure, retained=True)
            continue
        if schema == 2 and not source_location_keys.intersection(failure):
            continue
        source_file = failure.get("source_file")
        source_line = failure.get("source_line")
        source_column = failure.get("source_column")
        source_kind = failure.get("source_kind")
        if source_kind == "unavailable":
            if source_file is not None or source_line is not None or source_column is not None:
                raise GuardError("retained private browser diagnostics location is invalid")
            continue
        allowed_source_files = (
            LIVE_USER_FAILURE_SOURCE_FILES
            if schema == 3
            else LIVE_BROWSER_FAILURE_SOURCE_FILES
        )
        allowed_source_kinds = (
            {"test_error_location"}
            if schema == 3
            else {"assertion", "test_source", "declaration"}
        )
        if (
            not isinstance(source_file, str)
            or source_file not in allowed_source_files
            or type(source_line) is not int
            or not 1 <= source_line <= 10000
            or type(source_column) is not int
            or not 1 <= source_column <= 10000
            or not isinstance(source_kind, str)
            or source_kind not in allowed_source_kinds
        ):
            raise GuardError("retained private browser diagnostics location is invalid")


def _validate_failure_duration_vs_timeout(record: Mapping[str, object]) -> None:
    if "duration_vs_timeout" not in record:
        return
    value = record.get("duration_vs_timeout")
    if not isinstance(value, str) or value not in {
        "unavailable", "timeout_disabled", "under_50_percent",
        "50_to_89_percent", "90_to_99_percent", "at_or_over_timeout",
    }:
        raise GuardError("private browser duration/timeout evidence is malformed")


def _prune_browser_failure_diagnostics(*, reserve_slots: int) -> None:
    directory_fd = _failure_report_store_directory(create=False)
    try:
        reports: list[tuple[str, os.stat_result, bytes]] = []
        names = os.listdir(directory_fd)
        if len(names) > LIVE_BROWSER_FAILURES_STORE_MAX_FILES + 22:
            raise GuardError("private browser diagnostics store exceeds its entry bound")
        for name in names:
            if (
                LIVE_BROWSER_FAILURE_REPORT_NAME_PATTERN.fullmatch(name)
                or LIVE_USER_FAILURE_REPORT_NAME_PATTERN.fullmatch(name)
            ):
                metadata, raw = _read_failure_store_file(directory_fd, name)
                _validate_retained_failure_report(name, raw)
                reports.append((name, metadata, raw))
            elif (
                LIVE_BROWSER_FAILURE_TEMP_NAME_PATTERN.fullmatch(name)
                or LIVE_USER_FAILURE_TEMP_NAME_PATTERN.fullmatch(name)
            ):
                metadata, _raw = _read_failure_store_file(directory_fd, name)
                _unlink_failure_store_entry(directory_fd, name, metadata)
            else:
                raise GuardError("private browser diagnostics store contains an unknown entry")
        now = time.time()
        for name, metadata, _raw in list(reports):
            if metadata.st_mtime > now + 300:
                raise GuardError("private browser diagnostics timestamp is unsafe")
            if now - metadata.st_mtime > LIVE_BROWSER_FAILURES_RETENTION_SECONDS:
                _unlink_failure_store_entry(directory_fd, name, metadata)
                reports.remove((name, metadata, _raw))
        target_count = LIVE_BROWSER_FAILURES_STORE_MAX_FILES - reserve_slots
        if target_count < 0:
            raise GuardError("private browser diagnostics retention reservation is invalid")
        reports.sort(key=lambda item: (item[1].st_mtime_ns, item[0]))
        while len(reports) > target_count:
            name, metadata, _raw = reports.pop(0)
            _unlink_failure_store_entry(directory_fd, name, metadata)
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _unlink_failure_store_entry(
    directory_fd: int,
    name: str,
    expected: os.stat_result,
) -> None:
    if not (
        LIVE_BROWSER_FAILURE_REPORT_NAME_PATTERN.fullmatch(name)
        or LIVE_BROWSER_FAILURE_TEMP_NAME_PATTERN.fullmatch(name)
        or LIVE_USER_FAILURE_REPORT_NAME_PATTERN.fullmatch(name)
        or LIVE_USER_FAILURE_TEMP_NAME_PATTERN.fullmatch(name)
    ):
        raise GuardError("private browser diagnostics retention name is invalid")
    try:
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as exc:
        raise GuardError("private browser diagnostics retention entry changed") from exc
    if (
        not stat.S_ISREG(current.st_mode)
        or stat.S_ISLNK(current.st_mode)
        or current.st_uid != 0
        or current.st_gid != 0
        or current.st_nlink != 1
        or stat.S_IMODE(current.st_mode) != 0o600
        or _fingerprint(current) != _fingerprint(expected)
    ):
        raise GuardError("private browser diagnostics retention entry changed")
    try:
        os.unlink(name, dir_fd=directory_fd)
    except OSError as exc:
        raise GuardError("private browser diagnostics retention cleanup failed") from exc
    os.fsync(directory_fd)


def prepare_public_browser_failure_diagnostics(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
) -> None:
    _validate_public_browser_gate(
        gate,
        source_sha=source_sha,
        app_sha=app_sha,
        marker_sha256=marker_sha256,
    )
    manifest = _read_active_failure_manifest(app_sha)
    for source_file in LIVE_BROWSER_FAILURE_SOURCE_FILES:
        _read_bound_failure_source(manifest, source_file)
    descriptor = _failure_report_store_directory(create=True)
    os.close(descriptor)
    _assert_failure_report_name_unused(gate)
    _prune_browser_failure_diagnostics(reserve_slots=1)


def _validate_live_user_failure_gate(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
) -> None:
    if (
        gate.parent != RUN_GATE_ROOT
        or STATE_NAME_PATTERN.fullmatch(gate.name) is None
        or COMMIT_PATTERN.fullmatch(source_sha) is None
        or COMMIT_PATTERN.fullmatch(app_sha) is None
        or DIGEST_PATTERN.fullmatch(marker_sha256) is None
    ):
        raise GuardError("UserQA failure diagnostics binding is invalid")
    try:
        root_metadata = RUN_GATE_ROOT.lstat()
        gate_metadata = gate.lstat()
        results_metadata = (gate / "test-results").lstat()
        resolved_root = RUN_GATE_ROOT.resolve(strict=True)
    except OSError as exc:
        raise GuardError("UserQA failure diagnostics gate is unavailable") from exc
    uid, gid = liveqa_identity()
    if (
        resolved_root != RUN_GATE_ROOT
        or stat.S_ISLNK(root_metadata.st_mode)
        or not stat.S_ISDIR(root_metadata.st_mode)
        or root_metadata.st_uid != 0
        or root_metadata.st_gid != 0
        or stat.S_IMODE(root_metadata.st_mode) != 0o711
        or stat.S_ISLNK(gate_metadata.st_mode)
        or not stat.S_ISDIR(gate_metadata.st_mode)
        or gate_metadata.st_uid != uid
        or gate_metadata.st_gid != gid
        or stat.S_IMODE(gate_metadata.st_mode) != 0o700
        or stat.S_ISLNK(results_metadata.st_mode)
        or not stat.S_ISDIR(results_metadata.st_mode)
        or results_metadata.st_uid != uid
        or results_metadata.st_gid != gid
        or stat.S_IMODE(results_metadata.st_mode) != 0o700
    ):
        raise GuardError("UserQA failure diagnostics gate metadata is unsafe")


def prepare_live_user_failure_diagnostics(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
) -> None:
    """Best-effort preparation for one exact provisioned UserQA gate."""

    _validate_live_user_failure_gate(
        gate,
        source_sha=source_sha,
        app_sha=app_sha,
        marker_sha256=marker_sha256,
    )
    manifest = _read_active_failure_manifest(app_sha)
    _read_bound_failure_source(
        manifest,
        "tests/smoke/live-user-journey.spec.ts",
        allowed_sources=LIVE_USER_FAILURE_SOURCE_FILES,
    )
    descriptor = _failure_report_store_directory(create=True)
    os.close(descriptor)
    _assert_failure_report_name_unused(gate)
    _prune_browser_failure_diagnostics(reserve_slots=1)


def _failure_report_required(counts: Mapping[str, object]) -> bool:
    return (
        counts.get("run_status") != "passed"
        or any(
            counts.get(field, 0) > 0
            for field in (
                "logical_fail", "logical_expected_fail", "logical_flaky",
                "logical_interrupted", "attempt_fail", "attempt_interrupted",
                "attempt_timedout",
            )
        )
    )


def _encode_failure_summary_token(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
    failures: list[dict[str, object]],
    failure_reason: str,
) -> str | None:
    if (
        failure_reason not in {"private_store_available", "private_store_unavailable"}
        or not 1 <= len(failures) <= LIVE_BROWSER_FAILURE_SUMMARY_MAX_RECORDS
    ):
        return None
    payload = {
        "schema": 1,
        "gate": gate.name,
        "source_sha": source_sha,
        "app_sha": app_sha,
        "marker_sha256": marker_sha256,
        "run_status": counts["run_status"],
        "failure_reason": failure_reason,
        "failures": [
            [failure["id"], failure["project"], failure["status"], failure["attempt"]]
            for failure in failures
        ],
    }
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    ).rstrip(b"=").decode("ascii")
    if len(encoded) > LIVE_BROWSER_FAILURE_SUMMARY_MAX_TOKEN_CHARS:
        return None
    return encoded


def _read_ephemeral_live_user_failure_report(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
    manifest: Mapping[str, object],
) -> list[dict[str, object]]:
    uid, gid = liveqa_identity()
    results_path = gate / "test-results"
    try:
        results_metadata = results_path.lstat()
        results_fd = os.open(
            results_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened_results = os.fstat(results_fd)
            path_metadata = os.stat(
                LIVE_USER_FAILURES_FILE, dir_fd=results_fd, follow_symlinks=False
            )
            descriptor = os.open(
                LIVE_USER_FAILURES_FILE,
                os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=results_fd,
            )
            try:
                opened = os.fstat(descriptor)
                raw = os.read(descriptor, LIVE_BROWSER_FAILURES_MAX_BYTES + 1)
                after = os.fstat(descriptor)
                current = os.stat(
                    LIVE_USER_FAILURES_FILE, dir_fd=results_fd, follow_symlinks=False
                )
                results_after = results_path.lstat()
            finally:
                os.close(descriptor)
        finally:
            os.close(results_fd)
    except OSError as exc:
        raise GuardError("ephemeral UserQA failure report is unavailable") from exc
    if (
        stat.S_ISLNK(results_metadata.st_mode)
        or not stat.S_ISDIR(results_metadata.st_mode)
        or results_metadata.st_uid != uid
        or results_metadata.st_gid != gid
        or stat.S_IMODE(results_metadata.st_mode) != 0o700
        or _fingerprint(results_metadata) != _fingerprint(opened_results)
        or _fingerprint(results_after) != _fingerprint(opened_results)
        or stat.S_ISLNK(path_metadata.st_mode)
        or not stat.S_ISREG(path_metadata.st_mode)
        or path_metadata.st_uid != uid
        or path_metadata.st_gid != gid
        or path_metadata.st_nlink != 1
        or stat.S_IMODE(path_metadata.st_mode) != 0o600
        or path_metadata.st_size > LIVE_BROWSER_FAILURES_MAX_BYTES
        or len(raw) != path_metadata.st_size
        or len(raw) > LIVE_BROWSER_FAILURES_MAX_BYTES
        or _fingerprint(opened) != _fingerprint(path_metadata)
        or _fingerprint(after) != _fingerprint(opened)
        or _fingerprint(current) != _fingerprint(opened)
        or not raw.endswith(b"\n")
        or raw.endswith(b"\n\n")
    ):
        raise GuardError("ephemeral UserQA failure report metadata is unsafe")
    try:
        payload = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("ephemeral UserQA failure JSON is invalid")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GuardError("ephemeral UserQA failure report is invalid") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {
            "schema", "gate", "source_sha", "app_sha", "marker_sha256",
            "run_status", "failures",
        }
        or type(payload.get("schema")) is not int
        or payload.get("schema") != 3
        or payload.get("gate") != gate.name
        or payload.get("source_sha") != source_sha
        or payload.get("app_sha") != app_sha
        or payload.get("marker_sha256") != marker_sha256
        or payload.get("run_status") != counts.get("run_status")
        or not isinstance(payload.get("failures"), list)
        or len(payload["failures"]) != 1
    ):
        raise GuardError("ephemeral UserQA failure report binding is invalid")
    record = payload["failures"][0]
    expected_record_keys = {
        "id", "project", "status", "attempt", "source_file", "source_line",
        "source_column", "source_kind", "api_failure_state", "api_failure",
    }
    browser_gate_keys = {"browser_gate_state", "browser_gate"}
    if (
        not isinstance(record, dict)
        or frozenset(record) not in {
            frozenset(expected_record_keys),
            frozenset(expected_record_keys | browser_gate_keys),
        }
        or record.get("id") != "live_user_journey"
        or record.get("project") != "live-desktop"
        or not isinstance(record.get("status"), str)
        or record.get("status") not in {"failed", "timedOut", "interrupted"}
        or type(record.get("attempt")) is not int
        or record.get("attempt") != 1
    ):
        raise GuardError("ephemeral UserQA failure record is invalid")
    status_to_run_status = {
        "failed": "failed",
        "timedOut": "timedout",
        "interrupted": "interrupted",
    }
    if status_to_run_status[record["status"]] != counts.get("run_status"):
        raise GuardError("ephemeral UserQA failure status does not match counts")
    status_count_fields = {
        "failed": "attempt_fail",
        "timedOut": "attempt_timedout",
        "interrupted": "attempt_interrupted",
    }
    status_logical_count_fields = {
        "failed": "logical_fail",
        "timedOut": "logical_fail",
        "interrupted": "logical_interrupted",
    }
    nonzero_logical_field = status_logical_count_fields[record["status"]]
    nonzero_attempt_field = status_count_fields[record["status"]]
    if (
        counts.get("logical_total") != 1
        or counts.get("attempt_total") != 1
        or counts.get(nonzero_logical_field) != 1
        or counts.get(nonzero_attempt_field) != 1
        or any(
            counts.get(field) != (1 if field == nonzero_logical_field else 0)
            for field in (
                "logical_pass", "logical_fail", "logical_expected_fail",
                "logical_flaky", "logical_skip", "logical_interrupted",
            )
        )
        or any(
            counts.get(field) != (1 if field == nonzero_attempt_field else 0)
            for field in (
                "attempt_pass", "attempt_fail", "attempt_skip",
                "attempt_interrupted", "attempt_timedout",
            )
        )
    ):
        raise GuardError("ephemeral UserQA failure count is not one terminal test attempt")
    _validate_live_user_failure_location(record, manifest)
    api_state = record.get("api_failure_state")
    api_failure = record.get("api_failure")
    if api_state == "unavailable":
        if api_failure is not None:
            raise GuardError("ephemeral UserQA API evidence is malformed")
    elif api_state == "captured":
        if record.get("source_kind") != "test_error_location":
            raise GuardError("ephemeral UserQA API evidence lacks a terminal error location")
        _validate_live_user_api_failure(api_failure)
    else:
        raise GuardError("ephemeral UserQA API evidence is malformed")
    if browser_gate_keys.issubset(record):
        _validate_live_user_browser_gate_evidence(record)
    return [record]


def _publish_private_live_user_failure_report(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
) -> None:
    if not _failure_report_required(counts):
        return
    _validate_live_user_failure_gate(
        gate,
        source_sha=source_sha,
        app_sha=app_sha,
        marker_sha256=marker_sha256,
    )
    manifest = _read_active_failure_manifest(app_sha)
    failures = _read_ephemeral_live_user_failure_report(
        gate,
        source_sha=source_sha,
        app_sha=app_sha,
        marker_sha256=marker_sha256,
        counts=counts,
        manifest=manifest,
    )
    payload = {
        "schema": 3,
        "gate": gate.name,
        "source_sha": source_sha,
        "app_sha": app_sha,
        "marker_sha256": marker_sha256,
        "payload_manifest_sha256": manifest["manifest_sha256"],
        "payload_tree_sha256": manifest["payload_tree_sha256"],
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "run_status": counts["run_status"],
        "failures": failures,
    }
    encoded = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(encoded) > LIVE_BROWSER_FAILURES_MAX_BYTES:
        raise GuardError("private UserQA failure report exceeds its size limit")
    _assert_failure_report_name_unused(gate)
    _prune_browser_failure_diagnostics(reserve_slots=1)
    directory_fd = _failure_report_store_directory(create=False)
    final_name = f"{gate.name}.failure-v3.json"
    temporary_name = f".{final_name}.{uuid4().hex}.tmp"
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        os.fchown(descriptor, 0, 0)
        os.fchmod(descriptor, 0o600)
        _write_all(descriptor, encoded, failure="private UserQA failure report could not be written")
        os.fsync(descriptor)
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size != len(encoded)
        ):
            raise GuardError("private UserQA failure report temp metadata is unsafe")
        os.close(descriptor)
        descriptor = None
        os.link(
            temporary_name,
            final_name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
            follow_symlinks=False,
        )
        os.unlink(temporary_name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        published = os.stat(final_name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(published.st_mode)
            or published.st_uid != 0
            or published.st_gid != 0
            or published.st_nlink != 1
            or stat.S_IMODE(published.st_mode) != 0o600
            or published.st_size != len(encoded)
        ):
            raise GuardError("private UserQA failure report publication metadata is unsafe")
    except OSError as exc:
        raise GuardError("private UserQA failure report could not be published") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory_fd)


def _read_ephemeral_failure_report(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
    manifest: Mapping[str, object],
) -> list[dict[str, object]]:
    uid, gid = liveqa_identity()
    results_path = gate / "test-results"
    try:
        results_path_metadata = results_path.lstat()
        results_fd = os.open(
            results_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            opened_results = os.fstat(results_fd)
            path_metadata = os.stat(
                LIVE_BROWSER_FAILURES_FILE,
                dir_fd=results_fd,
                follow_symlinks=False,
            )
            descriptor = os.open(
                LIVE_BROWSER_FAILURES_FILE,
                os.O_RDONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=results_fd,
            )
            try:
                opened = os.fstat(descriptor)
                raw = os.read(descriptor, LIVE_BROWSER_FAILURES_MAX_BYTES + 1)
                after = os.fstat(descriptor)
                current = os.stat(
                    LIVE_BROWSER_FAILURES_FILE,
                    dir_fd=results_fd,
                    follow_symlinks=False,
                )
                results_after = results_path.lstat()
            finally:
                os.close(descriptor)
        finally:
            os.close(results_fd)
    except OSError as exc:
        raise GuardError("ephemeral browser failure report is unavailable") from exc
    if (
        stat.S_ISLNK(results_path_metadata.st_mode)
        or not stat.S_ISDIR(results_path_metadata.st_mode)
        or results_path_metadata.st_uid != uid
        or results_path_metadata.st_gid != gid
        or stat.S_IMODE(results_path_metadata.st_mode) != 0o700
        or _fingerprint(results_path_metadata) != _fingerprint(opened_results)
        or _fingerprint(results_after) != _fingerprint(opened_results)
        or stat.S_ISLNK(path_metadata.st_mode)
        or not stat.S_ISREG(path_metadata.st_mode)
        or path_metadata.st_uid != uid
        or path_metadata.st_gid != gid
        or path_metadata.st_nlink != 1
        or stat.S_IMODE(path_metadata.st_mode) != 0o600
        or path_metadata.st_size > LIVE_BROWSER_FAILURES_MAX_BYTES
        or len(raw) != path_metadata.st_size
        or len(raw) > LIVE_BROWSER_FAILURES_MAX_BYTES
        or _fingerprint(opened) != _fingerprint(path_metadata)
        or _fingerprint(after) != _fingerprint(opened)
        or _fingerprint(current) != _fingerprint(opened)
    ):
        raise GuardError("ephemeral browser failure report metadata is unsafe")
    try:
        payload = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("ephemeral browser failure JSON is invalid")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GuardError("ephemeral browser failure report is invalid") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {
            "schema", "gate", "source_sha", "app_sha", "marker_sha256", "run_status", "failures",
        }
        or type(payload.get("schema")) is not int
        or payload.get("schema") != 2
        or payload.get("gate") != gate.name
        or payload.get("source_sha") != source_sha
        or payload.get("app_sha") != app_sha
        or payload.get("marker_sha256") != marker_sha256
        or payload.get("run_status") != counts.get("run_status")
        or not isinstance(payload.get("failures"), list)
    ):
        raise GuardError("ephemeral browser failure report binding is invalid")
    failures = payload["failures"]
    expected_attempt_failures = sum(
        int(counts[field])
        for field in ("attempt_fail", "attempt_interrupted", "attempt_timedout")
    )
    if len(failures) != expected_attempt_failures:
        raise GuardError("ephemeral browser failure report is incomplete")
    seen: set[tuple[str, str, int]] = set()
    failure_status_counts = {"failed": 0, "interrupted": 0, "timedOut": 0}
    for record in failures:
        base_record_keys = {
            "id", "project", "status", "attempt", "source_file", "source_line",
            "source_column", "source_kind", "page_error_state",
            "page_errors_truncated", "page_errors",
        }
        image_inventory_keys = {"image_inventory_state", "image_inventory"}
        browser_request_failure_keys = {
            "browser_request_failure_state", "browser_request_failures",
        }
        navigation_failure_keys = {"navigation_failure_state", "navigation_failure"}
        decoded_image_failure_keys = {
            "decoded_image_failure_state", "decoded_image_failure",
        }
        objective_screenshot_keys = {
            "objective_screenshot_state", "objective_screenshot",
        }
        allowed_ephemeral_keys = {
            frozenset(base_record_keys),
            frozenset(base_record_keys | image_inventory_keys),
            frozenset(base_record_keys | browser_request_failure_keys),
            frozenset(base_record_keys | image_inventory_keys | browser_request_failure_keys),
            frozenset(base_record_keys | objective_screenshot_keys),
            frozenset(base_record_keys | objective_screenshot_keys | browser_request_failure_keys),
            frozenset(base_record_keys | navigation_failure_keys),
            frozenset(base_record_keys | navigation_failure_keys | browser_request_failure_keys),
            frozenset(base_record_keys | decoded_image_failure_keys),
            frozenset(base_record_keys | decoded_image_failure_keys | browser_request_failure_keys),
        }
        source_location_keys = {
            "source_file", "source_line", "source_column", "source_kind",
        }
        allowed_ephemeral_keys.update(
            frozenset(set(keys) - source_location_keys)
            for keys in tuple(allowed_ephemeral_keys)
        )
        if (
            not isinstance(record, dict)
            or (
                frozenset(record) not in allowed_ephemeral_keys
                and frozenset(set(record) - {"duration_vs_timeout"})
                not in allowed_ephemeral_keys
            )
            or record.get("id") not in LIVE_BROWSER_FAILURE_DIAGNOSTIC_NAMES
            or record.get("project") not in {"live-desktop", "live-mobile", "live-webkit-mobile"}
            or record.get("status") not in {"failed", "timedOut", "interrupted"}
            or type(record.get("attempt")) is not int
            or not 1 <= record["attempt"] <= 32768
        ):
            raise GuardError("ephemeral browser failure record is invalid")
        key = (str(record["id"]), str(record["project"]), record["attempt"])
        if key in seen:
            raise GuardError("ephemeral browser failure record is duplicated")
        seen.add(key)
        failure_status_counts[record["status"]] += 1
        _validate_failure_duration_vs_timeout(record)
        _validate_page_error_evidence(record)
        if image_inventory_keys.issubset(record):
            _validate_image_inventory_evidence(record)
        if browser_request_failure_keys.issubset(record):
            _validate_browser_request_failure_evidence(record)
        if objective_screenshot_keys.issubset(record):
            if record.get("id") != "objective_icons":
                raise GuardError("ephemeral objective screenshot evidence is bound to the wrong test")
            _validate_objective_screenshot_evidence(record)
        if navigation_failure_keys.issubset(record):
            if record.get("id") != "csp_nonce_rotation":
                raise GuardError("ephemeral navigation evidence is bound to the wrong test")
            _validate_navigation_failure_evidence(record)
        if decoded_image_failure_keys.issubset(record):
            if record.get("id") not in PATCH_OWNER_SECTION_READER_IDS:
                raise GuardError("ephemeral decoded-image evidence is bound to the wrong test")
            _validate_decoded_image_failure_evidence(record)
        if not source_location_keys.intersection(record):
            continue
        _validate_failure_location(record, manifest)
    if failure_status_counts != {
        "failed": counts["attempt_fail"],
        "interrupted": counts["attempt_interrupted"],
        "timedOut": counts["attempt_timedout"],
    }:
        raise GuardError("private browser failure statuses do not match the count record")
    return failures


def _read_ephemeral_failure_identity_summary(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
) -> list[dict[str, object]]:
    """Read the reporter's independent, location-free failure identity summary."""
    uid, gid = liveqa_identity()
    results_path = gate / "test-results"
    results_fd: int | None = None
    descriptor: int | None = None
    try:
        results_metadata = results_path.lstat()
        results_fd = os.open(
            results_path,
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened_results = os.fstat(results_fd)
        path_metadata = os.stat(
            LIVE_BROWSER_FAILURE_IDENTITIES_FILE,
            dir_fd=results_fd,
            follow_symlinks=False,
        )
        descriptor = os.open(
            LIVE_BROWSER_FAILURE_IDENTITIES_FILE,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=results_fd,
        )
        opened = os.fstat(descriptor)
        raw = os.read(descriptor, LIVE_BROWSER_FAILURES_MAX_BYTES + 1)
        after = os.fstat(descriptor)
        current = os.stat(
            LIVE_BROWSER_FAILURE_IDENTITIES_FILE,
            dir_fd=results_fd,
            follow_symlinks=False,
        )
        results_after = results_path.lstat()
    except OSError as exc:
        raise GuardError("ephemeral browser failure identity summary is unavailable") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if results_fd is not None:
            os.close(results_fd)
    if (
        stat.S_ISLNK(results_metadata.st_mode)
        or not stat.S_ISDIR(results_metadata.st_mode)
        or results_metadata.st_uid != uid
        or results_metadata.st_gid != gid
        or stat.S_IMODE(results_metadata.st_mode) != 0o700
        or _fingerprint(results_metadata) != _fingerprint(opened_results)
        or _fingerprint(results_after) != _fingerprint(opened_results)
        or stat.S_ISLNK(path_metadata.st_mode)
        or not stat.S_ISREG(path_metadata.st_mode)
        or path_metadata.st_uid != uid
        or path_metadata.st_gid != gid
        or path_metadata.st_nlink != 1
        or stat.S_IMODE(path_metadata.st_mode) != 0o600
        or path_metadata.st_size > LIVE_BROWSER_FAILURES_MAX_BYTES
        or len(raw) != opened.st_size
        or len(raw) > LIVE_BROWSER_FAILURES_MAX_BYTES
        or _fingerprint(path_metadata) != _fingerprint(opened)
        or _fingerprint(after) != _fingerprint(opened)
        or _fingerprint(current) != _fingerprint(opened)
    ):
        raise GuardError("ephemeral browser failure identity summary metadata is unsafe")
    try:
        payload = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("ephemeral browser failure identity JSON is invalid")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GuardError("ephemeral browser failure identity summary is invalid") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {
            "schema", "gate", "source_sha", "app_sha", "marker_sha256", "run_status", "failures",
        }
        or type(payload.get("schema")) is not int
        or payload.get("schema") != 1
        or payload.get("gate") != gate.name
        or payload.get("source_sha") != source_sha
        or payload.get("app_sha") != app_sha
        or payload.get("marker_sha256") != marker_sha256
        or payload.get("run_status") != counts.get("run_status")
        or not isinstance(payload.get("failures"), list)
    ):
        raise GuardError("ephemeral browser failure identity summary binding is invalid")
    failures = payload["failures"]
    expected_count = sum(
        int(counts[field])
        for field in ("attempt_fail", "attempt_interrupted", "attempt_timedout")
    )
    if not 1 <= len(failures) <= LIVE_BROWSER_FAILURE_SUMMARY_MAX_RECORDS or len(failures) != expected_count:
        raise GuardError("ephemeral browser failure identity summary is incomplete")
    status_counts = {"failed": 0, "interrupted": 0, "timedOut": 0}
    seen: set[tuple[str, str, int]] = set()
    for record in failures:
        if (
            not isinstance(record, dict)
            or set(record) != {"id", "project", "status", "attempt"}
            or record.get("id") not in LIVE_BROWSER_FAILURE_DIAGNOSTIC_NAMES
            or record.get("project") not in {"live-desktop", "live-mobile", "live-webkit-mobile"}
            or record.get("status") not in status_counts
            or type(record.get("attempt")) is not int
            or not 1 <= record["attempt"] <= 32768
        ):
            raise GuardError("ephemeral browser failure identity record is invalid")
        key = (str(record["id"]), str(record["project"]), record["attempt"])
        if key in seen:
            raise GuardError("ephemeral browser failure identity record is duplicated")
        seen.add(key)
        status_counts[str(record["status"])] += 1
    if status_counts != {
        "failed": counts["attempt_fail"],
        "interrupted": counts["attempt_interrupted"],
        "timedOut": counts["attempt_timedout"],
    }:
        raise GuardError("ephemeral browser failure identities do not match the count record")
    return failures


def _publish_private_browser_failure_report(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    counts: Mapping[str, object],
) -> None:
    if not _failure_report_required(counts):
        return
    identity_only = False
    manifest: Mapping[str, object] | None = None
    try:
        manifest = _read_active_failure_manifest(app_sha)
        failures = _read_ephemeral_failure_report(
            gate,
            source_sha=source_sha,
            app_sha=app_sha,
            marker_sha256=marker_sha256,
            counts=counts,
            manifest=manifest,
        )
    except GuardError:
        failures = _read_ephemeral_failure_identity_summary(
            gate,
            source_sha=source_sha,
            app_sha=app_sha,
            marker_sha256=marker_sha256,
            counts=counts,
        )
        identity_only = True
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    payload: dict[str, object] = {
        "schema": 4 if identity_only else 2,
        "gate": gate.name,
        "source_sha": source_sha,
        "app_sha": app_sha,
        "marker_sha256": marker_sha256,
        "observed_at": observed_at,
        "run_status": counts["run_status"],
        "failures": failures,
    }
    if identity_only:
        payload["failure_reason"] = "rich_report_unavailable"
    else:
        assert manifest is not None
        payload["payload_manifest_sha256"] = manifest["manifest_sha256"]
        payload["payload_tree_sha256"] = manifest["payload_tree_sha256"]
    encoded = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(encoded) > LIVE_BROWSER_FAILURES_MAX_BYTES:
        raise GuardError("private browser failure report exceeds its size limit")
    _assert_failure_report_name_unused(gate)
    _prune_browser_failure_diagnostics(reserve_slots=1)
    directory_fd = _failure_report_store_directory(create=False)
    final_name = f"{gate.name}.failure-v{'4' if identity_only else '2'}.json"
    temporary_name = f".{final_name}.{uuid4().hex}.tmp"
    descriptor: int | None = None
    try:
        descriptor = os.open(
            temporary_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=directory_fd,
        )
        os.fchown(descriptor, 0, 0)
        os.fchmod(descriptor, 0o600)
        _write_all(descriptor, encoded, failure="private browser failure report could not be written")
        os.fsync(descriptor)
        temporary_metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(temporary_metadata.st_mode)
            or temporary_metadata.st_uid != 0
            or temporary_metadata.st_gid != 0
            or temporary_metadata.st_nlink != 1
            or stat.S_IMODE(temporary_metadata.st_mode) != 0o600
            or temporary_metadata.st_size != len(encoded)
        ):
            raise GuardError("private browser failure report temp metadata is unsafe")
        os.close(descriptor)
        descriptor = None
        # linkat-style publication is atomic and refuses to replace an existing run record.
        os.link(
            temporary_name,
            final_name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
            follow_symlinks=False,
        )
        os.unlink(temporary_name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        final_metadata = os.stat(final_name, dir_fd=directory_fd, follow_symlinks=False)
        if (
            not stat.S_ISREG(final_metadata.st_mode)
            or final_metadata.st_uid != 0
            or final_metadata.st_gid != 0
            or final_metadata.st_nlink != 1
            or stat.S_IMODE(final_metadata.st_mode) != 0o600
            or final_metadata.st_size != len(encoded)
        ):
            raise GuardError("private browser failure report publication metadata is unsafe")
    except OSError as exc:
        raise GuardError("private browser failure report could not be published") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            os.unlink(temporary_name, dir_fd=directory_fd)
        except FileNotFoundError:
            pass
        finally:
            os.close(directory_fd)


def _browser_count_fingerprint(metadata: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def public_browser_counts_line(
    gate: Path,
    *,
    source_sha: str,
    app_sha: str,
    marker_sha256: str,
    persist_failure_report: bool = False,
    fail_on_failure_counts: bool = False,
) -> str:
    """Read one exact private Playwright count record and project closed fields."""

    if (
        gate.parent != RUN_GATE_ROOT
        or not (
            PUBLIC_GATE_NAME_PATTERN.fullmatch(gate.name)
            or STATE_NAME_PATTERN.fullmatch(gate.name)
        )
        or SHA1_RE.fullmatch(source_sha) is None
        or SHA1_RE.fullmatch(app_sha) is None
        or SHA256_RE.fullmatch(marker_sha256) is None
    ):
        raise GuardError("browser count binding is invalid")
    uid, gid = liveqa_identity()
    try:
        root_metadata = RUN_GATE_ROOT.lstat()
        gate_metadata = gate.lstat()
        results_path = gate / "test-results"
        results_metadata = results_path.lstat()
    except OSError as exc:
        raise GuardError("browser count path is unavailable") from exc
    if (
        stat.S_ISLNK(root_metadata.st_mode)
        or not stat.S_ISDIR(root_metadata.st_mode)
        or RUN_GATE_ROOT.resolve(strict=True) != RUN_GATE_ROOT
        or root_metadata.st_uid != 0
        or root_metadata.st_gid != 0
        or stat.S_IMODE(root_metadata.st_mode) != 0o711
        or stat.S_ISLNK(gate_metadata.st_mode)
        or not stat.S_ISDIR(gate_metadata.st_mode)
        or gate_metadata.st_uid != uid
        or gate_metadata.st_gid != gid
        or stat.S_IMODE(gate_metadata.st_mode) != 0o700
        or stat.S_ISLNK(results_metadata.st_mode)
        or not stat.S_ISDIR(results_metadata.st_mode)
        or results_metadata.st_uid != uid
        or results_metadata.st_gid != gid
        or stat.S_IMODE(results_metadata.st_mode) != 0o700
    ):
        raise GuardError("browser count directory metadata is unsafe")

    report_path = results_path / LIVE_BROWSER_COUNTS_FILE
    descriptor: int | None = None
    try:
        path_metadata = report_path.lstat()
        descriptor = os.open(
            report_path,
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        opened_metadata = os.fstat(descriptor)
        if (
            stat.S_ISLNK(path_metadata.st_mode)
            or not stat.S_ISREG(path_metadata.st_mode)
            or path_metadata.st_uid != uid
            or path_metadata.st_gid != gid
            or path_metadata.st_nlink != 1
            or stat.S_IMODE(path_metadata.st_mode) != 0o600
            or path_metadata.st_size > LIVE_BROWSER_COUNTS_MAX_BYTES
            or _browser_count_fingerprint(path_metadata)
            != _browser_count_fingerprint(opened_metadata)
        ):
            raise GuardError("browser count file metadata is unsafe")
        raw = os.read(descriptor, LIVE_BROWSER_COUNTS_MAX_BYTES + 1)
        final_metadata = os.fstat(descriptor)
        current_path_metadata = report_path.lstat()
        if (
            len(raw) != opened_metadata.st_size
            or len(raw) > LIVE_BROWSER_COUNTS_MAX_BYTES
            or _browser_count_fingerprint(final_metadata)
            != _browser_count_fingerprint(opened_metadata)
            or _browser_count_fingerprint(current_path_metadata)
            != _browser_count_fingerprint(opened_metadata)
        ):
            raise GuardError("browser count file changed while reading")
    except OSError as exc:
        raise GuardError("browser count file is unavailable") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)

    if not raw.endswith(b"\n") or raw.endswith(b"\n\n"):
        raise GuardError("browser count JSON framing is invalid")
    try:
        payload = json.loads(
            raw.decode("ascii"),
            object_pairs_hook=_strict_object,
            parse_constant=lambda _value: (_ for _ in ()).throw(
                GuardError("browser count JSON is invalid")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise GuardError("browser count JSON is invalid") from exc
    expected_keys = {
        "schema",
        "source_sha",
        "app_sha",
        "marker_sha256",
        "run_status",
        *LIVE_BROWSER_COUNT_FIELDS,
    }
    if (
        not isinstance(payload, dict)
        or set(payload) != expected_keys
        or type(payload.get("schema")) is not int
        or payload["schema"] != 1
        or payload.get("source_sha") != source_sha
        or payload.get("app_sha") != app_sha
        or payload.get("marker_sha256") != marker_sha256
        or not isinstance(payload.get("run_status"), str)
        or payload["run_status"] not in LIVE_BROWSER_COUNTS_RUN_STATUSES
    ):
        raise GuardError("browser count binding is incomplete")
    counts: dict[str, int] = {}
    for field in LIVE_BROWSER_COUNT_FIELDS:
        value = payload.get(field)
        if type(value) is not int or not 0 <= value <= 32768:
            raise GuardError("browser count value is invalid")
        counts[field] = value
    if (
        sum(
            counts[field]
            for field in (
                "logical_pass",
                "logical_fail",
                "logical_expected_fail",
                "logical_flaky",
                "logical_skip",
                "logical_interrupted",
            )
        )
        != counts["logical_total"]
        or sum(
            counts[field]
            for field in (
                "attempt_pass",
                "attempt_fail",
                "attempt_skip",
                "attempt_interrupted",
                "attempt_timedout",
            )
        )
        != counts["attempt_total"]
        or counts["logical_total"] > 4096
    ):
        raise GuardError("browser count partitions are incomplete")

    ordered = [
        f"run_status={payload['run_status']}",
        *(f"{field}={counts[field]}" for field in LIVE_BROWSER_COUNT_FIELDS),
        f"source_sha={source_sha}",
        f"app_sha={app_sha}",
        f"marker_sha256={marker_sha256}",
    ]
    line = "LIVE_BROWSER_COUNTS schema=1 " + " ".join(ordered) + "\n"
    if persist_failure_report:
        try:
            if STATE_NAME_PATTERN.fullmatch(gate.name):
                _publish_private_live_user_failure_report(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha256,
                    counts=payload,
                )
            else:
                _publish_private_browser_failure_report(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha256,
                    counts=payload,
                )
        except Exception as exc:
            # Preserve the public counts record and original browser exit. The
            # wrapper converts this fixed status into its closed marker kind.
            # The identity-only sidecar independently preserves the closed test
            # IDs if rich report publication or the private store is unavailable.
            failure_summary_token = None
            failure_reason = "identity_summary_unavailable"
            try:
                identity_failures = _read_ephemeral_failure_identity_summary(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha256,
                    counts=payload,
                )
                failure_summary_token = _encode_failure_summary_token(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha256,
                    counts=payload,
                    failures=identity_failures,
                    failure_reason="private_store_unavailable",
                )
                if failure_summary_token is not None:
                    failure_reason = "private_store_unavailable"
            except GuardError:
                pass
            raise BrowserFailureReportUnavailable(
                line,
                failure_reason=failure_reason,
                failure_summary_token=failure_summary_token,
            ) from exc
    if fail_on_failure_counts and _failure_report_required(payload):
        failure_reason = "identity_summary_unavailable"
        failure_summary_token = None
        try:
            # The private report was successfully published above. Re-read the
            # independent identity sidecar through its strict file, identity,
            # and count validator before transporting only its closed fields.
            identity_failures = _read_ephemeral_failure_identity_summary(
                gate,
                source_sha=source_sha,
                app_sha=app_sha,
                marker_sha256=marker_sha256,
                counts=payload,
            )
            failure_summary_token = _encode_failure_summary_token(
                gate,
                source_sha=source_sha,
                app_sha=app_sha,
                marker_sha256=marker_sha256,
                counts=payload,
                failures=identity_failures,
                failure_reason="private_store_available",
            )
            if failure_summary_token is not None:
                failure_reason = "private_store_available"
        except GuardError:
            # Missing optional identity transport does not change the failed
            # count or expose unvalidated report contents.
            pass
        raise BrowserFailureCounts(
            line,
            failure_reason=failure_reason,
            failure_summary_token=failure_summary_token,
        )
    return line


def _walk_nofollow(root: Path) -> list[Path]:
    paths: list[Path] = []
    for directory, names, filenames in os.walk(root, topdown=True, followlinks=False):
        directory_path = Path(directory)
        names.sort()
        filenames.sort()
        for name in names:
            paths.append(directory_path / name)
        for name in filenames:
            paths.append(directory_path / name)
    return paths


def reclaim_browser_gate(state_dir: Path) -> Path | None:
    assert_liveqa_idle()
    if state_dir.parent == RUN_GATE_ROOT:
        gate = state_dir
    else:
        gate = RUN_GATE_ROOT / state_dir.name
    if (
        not (
            STATE_NAME_PATTERN.fullmatch(gate.name)
            or PUBLIC_GATE_NAME_PATTERN.fullmatch(gate.name)
        )
        or gate.parent != RUN_GATE_ROOT
    ):
        raise GuardError("browser gate path is unsafe")
    if not gate.exists() and not gate.is_symlink():
        return None
    uid, _gid = liveqa_identity()
    metadata = gate.lstat()
    # Root ownership denotes an interrupted publication or a prior reclaim.
    allowed_owner = {0, uid}
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid not in allowed_owner
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise GuardError("browser gate ownership is unsafe")
    for target in reversed(_walk_nofollow(gate)):
        item = target.lstat()
        if stat.S_ISLNK(item.st_mode):
            os.lchown(target, 0, 0)
        elif stat.S_ISDIR(item.st_mode):
            os.chown(target, 0, 0, follow_symlinks=False)
            os.chmod(target, 0o700, follow_symlinks=False)
        elif stat.S_ISREG(item.st_mode):
            if item.st_nlink != 1:
                raise GuardError("browser gate contains an unsafe hard link")
            os.chown(target, 0, 0, follow_symlinks=False)
            os.chmod(target, 0o600, follow_symlinks=False)
        else:
            raise GuardError("browser gate contains an unsafe special file")
    os.chown(gate, 0, 0, follow_symlinks=False)
    os.chmod(gate, 0o700, follow_symlinks=False)
    return gate


def _publish_private_json(path: Path, payload: dict[str, object]) -> None:
    before = path.lstat()
    if (
        stat.S_ISLNK(before.st_mode)
        or not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_uid != 0
        or stat.S_IMODE(before.st_mode) != 0o600
    ):
        raise GuardError("inventory target metadata is unsafe")
    encoded = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) > MAX_JSON_BYTES:
        raise GuardError("inventory publication exceeds its size limit")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        if _fingerprint(path.lstat()) != _fingerprint(before):
            raise GuardError("inventory changed before atomic publication")
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def merge_browser_inventory(bundle_path: Path, state_dir: Path) -> None:
    marker, root_inventory, _sessions = validate_root_state(bundle_path, state_dir)
    phase = _validate_phase(
        _read_private_json(state_dir / STATE_PHASE_FILE),
        marker=marker,
        allowed=ROOT_STATE_PHASES,
    )
    gate_path = RUN_GATE_ROOT / state_dir.name
    browser_was_published = phase == STATE_PHASE_BROWSER_PUBLISHED
    if gate_path.exists() and not gate_path.is_symlink():
        uid, _gid = liveqa_identity()
        browser_was_published = browser_was_published or gate_path.lstat().st_uid == uid
    gate = reclaim_browser_gate(state_dir)
    if gate is None:
        return
    if not browser_was_published:
        # The gate ownership transfer is the final publication step. A
        # root-owned partial gate was never available to the browser runner,
        # so the root inventory remains the sole exact cleanup authority.
        return
    candidate_path = gate / "inventory.json"
    root_payload = _read_private_json(root_inventory)
    candidate = _read_private_json(candidate_path)
    root_ids = _validate_inventory(root_payload, marker=marker)
    candidate_ids = _validate_inventory(candidate, marker=marker)
    if (
        candidate_ids["user_ids"] != root_ids["user_ids"]
        or not set(root_ids["tournament_ids"]).issubset(candidate_ids["tournament_ids"])
        or not set(root_ids["media_ids"]).issubset(candidate_ids["media_ids"])
    ):
        raise GuardError("browser inventory is not a monotonic exact-ID extension")
    _publish_private_json(root_inventory, candidate)


LIVE_USER_CLEANUP_ZERO_COUNTS = frozenset(
    {
        "users",
        "tournaments",
        "media",
        "sessions",
        "audit_logs",
        "marker_users",
        "marker_tournaments",
    }
)


def _validate_live_user_cleanup_absence_record(
    payload: object,
) -> dict[str, object]:
    required = {
        "schema",
        "status",
        "runner_source_sha",
        "app_sha",
        "marker_sha256",
        "gate_id_sha256",
        "inventory_sha256",
        "zero_counts",
    }
    if not isinstance(payload, dict) or set(payload) != required:
        raise GuardError("live-user QA absence receipt schema is invalid")
    if (
        payload.get("schema") != 1
        or payload.get("status") != "verified_absent"
        or not isinstance(payload.get("runner_source_sha"), str)
        or COMMIT_PATTERN.fullmatch(str(payload["runner_source_sha"])) is None
        or not isinstance(payload.get("app_sha"), str)
        or COMMIT_PATTERN.fullmatch(str(payload["app_sha"])) is None
        or not isinstance(payload.get("marker_sha256"), str)
        or DIGEST_PATTERN.fullmatch(str(payload["marker_sha256"])) is None
        or not isinstance(payload.get("gate_id_sha256"), str)
        or DIGEST_PATTERN.fullmatch(str(payload["gate_id_sha256"])) is None
        or not isinstance(payload.get("inventory_sha256"), str)
        or DIGEST_PATTERN.fullmatch(str(payload["inventory_sha256"])) is None
    ):
        raise GuardError("live-user QA absence receipt identity is invalid")
    counts = payload.get("zero_counts")
    if (
        not isinstance(counts, dict)
        or set(counts) != LIVE_USER_CLEANUP_ZERO_COUNTS
        or any(type(value) is not int or value != 0 for value in counts.values())
    ):
        raise GuardError("live-user QA absence receipt counts are invalid")
    return payload


def _validate_live_user_cleanup_absence_proof(
    path: Path,
    *,
    state_dir: Path,
    marker: str,
    inventory: Path,
) -> dict[str, object]:
    payload = _validate_live_user_cleanup_absence_record(_read_private_json(path))
    if (
        payload["marker_sha256"] != hashlib.sha256(marker.encode("ascii")).hexdigest()
        or payload["gate_id_sha256"]
        != hashlib.sha256(state_dir.name.encode("ascii")).hexdigest()
        or payload["inventory_sha256"]
        != _sha256_regular(inventory, expected_uid=0, expected_mode=0o600)
    ):
        raise GuardError("live-user QA absence receipt does not match exact state")
    return payload


def _publish_live_user_cleanup_absence_receipt(
    payload: dict[str, object],
) -> None:
    receipt = _validate_live_user_cleanup_absence_record(payload)
    path = LIVE_USER_CLEANUP_ABSENCE_RECEIPT
    _validate_root_secret_parent(path)
    if path.exists() or path.is_symlink():
        existing = _read_private_json(path)
        _validate_live_user_cleanup_absence_record(existing)
        _publish_private_json(path, receipt)
    else:
        _write_new_private_json(path, receipt)
        _sync_directory(TRUSTED_SECRET_ROOT)


def remove_browser_gate(state_dir: Path) -> None:
    if state_dir.parent == RUN_GATE_ROOT:
        gate = state_dir
    else:
        gate = RUN_GATE_ROOT / state_dir.name
    if (
        not (
            STATE_NAME_PATTERN.fullmatch(gate.name)
            or PUBLIC_GATE_NAME_PATTERN.fullmatch(gate.name)
        )
        or gate.parent != RUN_GATE_ROOT
    ):
        raise GuardError("browser gate path is unsafe")
    if not gate.exists() and not gate.is_symlink():
        return
    metadata = gate.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise GuardError("reclaimed browser gate is unsafe")
    shutil.rmtree(gate)


def remove_public_browser_gate(gate: Path) -> None:
    if gate.parent != RUN_GATE_ROOT or not PUBLIC_GATE_NAME_PATTERN.fullmatch(
        gate.name
    ):
        raise GuardError("public browser recovery gate path is unsafe")
    reclaim_browser_gate(gate)
    remove_browser_gate(gate)


def remove_root_state(bundle_path: Path, state_dir: Path) -> None:
    marker, inventory, sessions = validate_root_state(bundle_path, state_dir)
    publication_temps = _validated_publication_temps(state_dir)
    if (RUN_GATE_ROOT / state_dir.name).exists() or (
        RUN_GATE_ROOT / state_dir.name
    ).is_symlink():
        raise GuardError("browser gate must be removed before recovery state")
    proof_path = state_dir / LIVE_USER_CLEANUP_ABSENCE_FILE
    if not proof_path.exists() or proof_path.is_symlink():
        raise GuardError("live-user QA absence proof is required before state removal")
    proof = _validate_live_user_cleanup_absence_proof(
        proof_path,
        state_dir=state_dir,
        marker=marker,
        inventory=inventory,
    )
    app_sha = _active_release_commit()
    if proof["app_sha"] != app_sha:
        raise GuardError("live-user QA absence proof app binding is stale")
    expected_runner_source_sha = os.environ.get(
        "PLATFORM_LIVE_QA_RUNNER_SHA", app_sha
    )
    if proof["runner_source_sha"] != expected_runner_source_sha:
        raise GuardError("live-user QA absence proof runner binding is stale")
    _publish_live_user_cleanup_absence_receipt(proof)
    for target in (
        sessions,
        inventory,
        state_dir / STATE_PHASE_FILE,
        proof_path,
    ):
        if target is not None:
            target.unlink()
    for temporary in publication_temps:
        temporary.unlink()
    state_dir.rmdir()
    _sync_directory(state_dir.parent)


def _tree_digest(
    root: Path,
    *,
    ignored_relatives: frozenset[Path] = frozenset(),
) -> str:
    digest = hashlib.sha256()
    for target in sorted(
        _walk_nofollow(root), key=lambda item: item.relative_to(root).as_posix()
    ):
        relative_path = target.relative_to(root)
        relative = relative_path.as_posix()
        if any(
            relative_path == ignored or ignored in relative_path.parents
            for ignored in ignored_relatives
        ):
            continue
        metadata = target.lstat()
        digest.update(relative.encode("utf-8") + b"\0")
        if stat.S_ISDIR(metadata.st_mode):
            digest.update(b"d\0")
        elif stat.S_ISLNK(metadata.st_mode):
            link = os.readlink(target)
            try:
                resolved_link = (target.parent / link).resolve(strict=True)
                resolved_link.relative_to(root.resolve(strict=True))
            except (OSError, ValueError) as exc:
                raise GuardError("runtime cache contains an escaping symlink") from exc
            if Path(link).is_absolute():
                raise GuardError("runtime cache contains an escaping symlink")
            digest.update(b"l\0" + link.encode("utf-8") + b"\0")
        elif stat.S_ISREG(metadata.st_mode):
            digest.update(b"x\0" if metadata.st_mode & 0o111 else b"f\0")
            with target.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    digest.update(chunk)
        else:
            raise GuardError("runtime cache source contains a special file")
    return digest.hexdigest()


def _validate_cache_tree_permissions(
    root: Path,
    *,
    sandbox_relative: Path | None = None,
) -> None:
    root_metadata = root.lstat()
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or root_metadata.st_nlink < 2
        or root_metadata.st_uid != 0
        or root_metadata.st_gid != 0
        or root_metadata.st_mode & 0o7000
        or stat.S_IMODE(root_metadata.st_mode) != 0o555
    ):
        raise GuardError("runtime cache root permissions are unsafe")
    for target in _walk_nofollow(root):
        metadata = target.lstat()
        if (
            metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_dev != root_metadata.st_dev
        ):
            raise GuardError("runtime cache contains unsafe ownership or device")
        if stat.S_ISLNK(metadata.st_mode):
            try:
                link = os.readlink(target)
                if Path(link).is_absolute():
                    raise ValueError
                (target.parent / link).resolve(strict=True).relative_to(
                    root.resolve(strict=True)
                )
            except (OSError, ValueError) as exc:
                raise GuardError("runtime cache symlink escapes its tree") from exc
        elif stat.S_ISDIR(metadata.st_mode):
            if (
                metadata.st_nlink < 2
                or
                metadata.st_mode & 0o7000
                or stat.S_IMODE(metadata.st_mode) != 0o555
            ):
                raise GuardError("runtime cache directory permissions are unsafe")
        elif stat.S_ISREG(metadata.st_mode):
            expected_modes = {0o444, 0o555}
            relative = target.relative_to(root)
            if sandbox_relative is not None and relative == sandbox_relative:
                expected_modes = {0o4755}
            elif metadata.st_mode & (stat.S_ISUID | stat.S_ISGID):
                raise GuardError("runtime cache contains an unexpected set-id file")
            if target.name == "chrome_sandbox" and relative != sandbox_relative:
                raise GuardError("runtime cache contains an unexpected sandbox helper")
            if (
                metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) not in expected_modes
            ):
                raise GuardError("runtime cache file permissions are unsafe")
        else:
            raise GuardError("runtime cache contains a special file")


def _normalize_cache_tree(root: Path, *, sandbox: Path | None = None) -> None:
    for target in reversed(_walk_nofollow(root)):
        metadata = target.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            os.lchown(target, 0, 0)
        elif stat.S_ISDIR(metadata.st_mode):
            os.chown(target, 0, 0, follow_symlinks=False)
            # Read/execute is intentional; only root retains mutation rights.
            os.chmod(target, 0o555, follow_symlinks=False)  # nosec B103
        elif stat.S_ISREG(metadata.st_mode):
            if metadata.st_nlink != 1:
                raise GuardError("runtime cache input contains an unsafe hard link")
            os.chown(target, 0, 0, follow_symlinks=False)
            if sandbox is not None and target == sandbox:
                # The checksum-verified canonical Chromium helper requires setuid.
                os.chmod(target, 0o4755, follow_symlinks=False)  # nosec B103
            else:
                if metadata.st_mode & (stat.S_ISUID | stat.S_ISGID):
                    raise GuardError(
                        "runtime cache input contains an unexpected set-id file"
                    )
                if target.name == "chrome_sandbox":
                    raise GuardError(
                        "runtime cache input contains an unexpected sandbox helper"
                    )
                os.chmod(
                    target,
                    0o555 if metadata.st_mode & 0o111 else 0o444,
                    follow_symlinks=False,
                )
        else:
            raise GuardError("runtime cache contains a special file")
    os.chown(root, 0, 0)
    # The published runtime root is immutable but readable/executable.
    os.chmod(root, 0o555)  # nosec B103


def _write_immutable_manifest(
    path: Path,
    payload: dict[str, object],
    *,
    failure: str,
) -> None:
    descriptor = os.open(
        path,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o444,
    )
    try:
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("ascii")
        _write_all(descriptor, raw, failure=failure)
        # Root production shells intentionally use umask 0077. The manifest is
        # non-secret provenance and must remain readable by the unprivileged QA
        # runner after the cache tree becomes root-owned and immutable.
        os.fchmod(descriptor, 0o444)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_tracked_web(platform_root: Path, target: Path) -> None:
    repo = platform_root.parent
    prefix = Path("platform/apps/platform_web")
    raw_paths = _git(repo, "ls-files", "-z", "--", str(prefix)).split(b"\0")
    paths = [Path(value.decode("utf-8")) for value in raw_paths if value]
    if not paths:
        raise GuardError("tracked web runner source is unavailable")
    web_target = target / "web"
    web_target.mkdir()
    for repo_relative in paths:
        try:
            web_relative = repo_relative.relative_to(prefix)
        except ValueError as exc:
            raise GuardError("tracked web runner path escaped its prefix") from exc
        if not web_relative.parts or any(
            part in {"", ".", ".."} for part in web_relative.parts
        ):
            raise GuardError("tracked web runner path is unsafe")
        source = repo / repo_relative
        destination = web_target / web_relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        metadata = source.lstat()
        if stat.S_ISREG(metadata.st_mode):
            shutil.copyfile(source, destination)
            os.chmod(destination, stat.S_IMODE(metadata.st_mode))
        elif stat.S_ISLNK(metadata.st_mode):
            link = os.readlink(source)
            if Path(link).is_absolute():
                raise GuardError("tracked web runner symlink escapes its tree")
            try:
                (destination.parent / link).resolve(strict=False).relative_to(
                    web_target.resolve(strict=True)
                )
            except ValueError as exc:
                raise GuardError("tracked web runner symlink escapes its tree") from exc
            destination.symlink_to(link)
        else:
            raise GuardError("tracked web runner contains a special file")
    if not (web_target / "package-lock.json").is_file():
        raise GuardError("tracked web package lock is unavailable")


def _download_exact(
    *,
    url: str,
    expected_sha256: str,
    expected_size: int,
    archive: Path,
    label: str,
) -> None:
    digest = hashlib.sha256()
    try:
        # Every caller supplies a source-code constant HTTPS URL.
        request = urllib.request.Request(  # nosec B310
            url,
            headers={"User-Agent": "OldSparky-liveqa-runtime/1"},
        )
        # The URL, exact byte count, and digest are independently pinned above.
        with (
            urllib.request.urlopen(request, timeout=30) as response,  # nosec B310
            archive.open("xb") as output,
        ):  # nosec B310
            if response.geturl() != url:
                raise GuardError(f"{label} download redirected unexpectedly")
            content_length = response.headers.get("Content-Length")
            if content_length is not None and (
                not content_length.isdecimal() or int(content_length) != expected_size
            ):
                raise GuardError(f"{label} download size header is invalid")
            total = 0
            while total <= expected_size:
                chunk = response.read(min(1024 * 1024, expected_size + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > expected_size:
                    raise GuardError(f"{label} download exceeds its pinned size")
                digest.update(chunk)
                output.write(chunk)
            if total != expected_size:
                raise GuardError(f"{label} download size mismatch")
            output.flush()
            os.fsync(output.fileno())
    except (OSError, urllib.error.URLError):
        archive.unlink(missing_ok=True)
        raise GuardError(f"{label} download failed") from None
    except GuardError:
        archive.unlink(missing_ok=True)
        raise
    if digest.hexdigest() != expected_sha256:
        archive.unlink(missing_ok=True)
        raise GuardError(f"{label} checksum mismatch")


def _download_node_runtime(target: Path) -> None:
    archive = target / NODE_ARCHIVE_NAME
    _download_exact(
        url=NODE_ARCHIVE_URL,
        expected_sha256=NODE_ARCHIVE_SHA256,
        expected_size=NODE_ARCHIVE_SIZE,
        archive=archive,
        label="pinned Node runtime",
    )
    extract_root = target / ".node-extract"
    extract_root.mkdir()
    try:
        with tarfile.open(archive, mode="r:xz") as source:
            expected_root = f"node-v{NODE_VERSION}-linux-x64"
            members = source.getmembers()
            if len(members) > MAX_TAR_ENTRIES:
                raise GuardError("pinned Node archive has too many entries")
            seen: set[str] = set()
            total_size = 0
            for member in members:
                member_path = Path(member.name)
                canonical_name = PurePosixPath(*member_path.parts).as_posix()
                if (
                    not member_path.parts
                    or member_path.parts[0] != expected_root
                    or member_path.is_absolute()
                    or ".." in member_path.parts
                    or "\\" in member.name
                    or member.name.rstrip("/") != canonical_name
                    or canonical_name in seen
                ):
                    raise GuardError("pinned Node archive layout is unsafe")
                seen.add(canonical_name)
                if not (
                    member.isfile()
                    or member.isdir()
                    or member.issym()
                    or member.islnk()
                ):
                    raise GuardError("pinned Node archive contains a special file")
                if member.mode & (stat.S_ISUID | stat.S_ISGID):
                    raise GuardError("pinned Node archive contains a set-id entry")
                if member.size < 0 or member.size > MAX_TAR_MEMBER_BYTES:
                    raise GuardError(
                        "pinned Node archive member exceeds its size limit"
                    )
                total_size += member.size
                if total_size > MAX_TAR_UNCOMPRESSED_BYTES:
                    raise GuardError("pinned Node archive exceeds its extraction limit")
            # Python's data filter is defense in depth after pinned hash/layout checks.
            source.extractall(extract_root, members=members, filter="data")
        os.rename(extract_root / expected_root, target / "node")
    finally:
        archive.unlink(missing_ok=True)
        if extract_root.exists():
            shutil.rmtree(extract_root)


def _validated_zip_members(
    source: zipfile.ZipFile,
) -> list[tuple[zipfile.ZipInfo, tuple[str, ...], str]]:
    members = source.infolist()
    if len(members) > MAX_ZIP_ENTRIES:
        raise GuardError("pinned Playwright archive has too many entries")
    seen: dict[str, str] = {}
    result: list[tuple[zipfile.ZipInfo, tuple[str, ...], str]] = []
    total_size = 0
    for member in members:
        raw_name = member.filename
        directory_entry = member.is_dir()
        if (
            not raw_name
            or raw_name.startswith(("/", "\\"))
            or "\\" in raw_name
            or "\x00" in raw_name
            or member.flag_bits & 0x1
        ):
            raise GuardError("pinned Playwright archive layout is unsafe")
        raw_parts = raw_name.split("/")
        if directory_entry and raw_parts[-1] == "":
            raw_parts = raw_parts[:-1]
        if not raw_parts or any(part in {"", ".", ".."} for part in raw_parts):
            raise GuardError("pinned Playwright archive layout is unsafe")
        posix_path = PurePosixPath(*raw_parts)
        canonical = posix_path.as_posix()
        mode = member.external_attr >> 16
        file_type = stat.S_IFMT(mode)
        if mode & (stat.S_ISUID | stat.S_ISGID):
            raise GuardError("pinned Playwright archive contains a set-id entry")
        if directory_entry:
            if member.file_size != 0 or file_type not in {0, stat.S_IFDIR}:
                raise GuardError("pinned Playwright archive directory is invalid")
            kind = "directory"
        elif file_type == stat.S_IFLNK:
            if member.file_size > MAX_ZIP_SYMLINK_BYTES:
                raise GuardError("pinned Playwright archive symlink is too large")
            kind = "symlink"
        elif file_type in {0, stat.S_IFREG}:
            kind = "file"
        else:
            raise GuardError("pinned Playwright archive contains a special file")
        if member.file_size < 0 or member.file_size > MAX_ZIP_MEMBER_BYTES:
            raise GuardError("pinned Playwright archive member exceeds its size limit")
        total_size += member.file_size
        if total_size > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise GuardError("pinned Playwright archive exceeds its extraction limit")
        if canonical in seen:
            raise GuardError("pinned Playwright archive contains a duplicate path")
        parents = ["/".join(raw_parts[:index]) for index in range(1, len(raw_parts))]
        if any(seen.get(parent) not in {None, "directory"} for parent in parents):
            raise GuardError("pinned Playwright archive path crosses a file")
        if kind != "directory" and any(
            existing.startswith(f"{canonical}/") for existing in seen
        ):
            raise GuardError("pinned Playwright archive path replaces a directory")
        seen[canonical] = kind
        result.append((member, tuple(raw_parts), kind))
    return result


def _download_pinned_zip_impl(
    url: str,
    expected_sha256: str,
    expected_size: int,
    target: Path,
    *,
    retained_paths: frozenset[PurePosixPath] | None = None,
) -> None:
    retained_names: frozenset[str] | None = None
    if retained_paths is not None:
        retained_names = frozenset(path.as_posix() for path in retained_paths)
        if not retained_names or any(
            not name
            or PurePosixPath(name).is_absolute()
            or any(part in {"", ".", ".."} for part in PurePosixPath(name).parts)
            or PurePosixPath(*PurePosixPath(name).parts).as_posix() != name
            for name in retained_names
        ):
            raise GuardError("pinned archive retention paths are unsafe")
    retained_found: set[str] = set()
    archive = target.with_suffix(".zip")
    _download_exact(
        url=url,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
        archive=archive,
        label="pinned Playwright archive",
    )
    target.mkdir()
    try:
        with zipfile.ZipFile(archive) as source:
            members = _validated_zip_members(source)
            resolved_target = target.resolve(strict=True)
            for member, member_parts, kind in members:
                member_name = PurePosixPath(*member_parts).as_posix()
                destination = target.joinpath(*member_parts)
                if kind == "symlink":
                    try:
                        link = source.read(member).decode("utf-8")
                    except (UnicodeError, zipfile.BadZipFile) as exc:
                        raise GuardError(
                            "pinned Playwright archive symlink is invalid"
                        ) from exc
                    if not link or "\x00" in link or Path(link).is_absolute():
                        raise GuardError("pinned Playwright archive symlink is unsafe")
                    try:
                        (destination.parent / link).resolve(strict=False).relative_to(
                            resolved_target
                        )
                    except (OSError, RuntimeError, ValueError) as exc:
                        raise GuardError(
                            "pinned Playwright archive symlink escapes"
                        ) from exc
                if retained_names is not None:
                    if kind == "directory":
                        if not any(
                            name.startswith(f"{member_name}/")
                            for name in retained_names
                        ):
                            continue
                    elif member_name not in retained_names:
                        continue
                    elif kind != "file":
                        raise GuardError(
                            "pinned archive retained member is not a regular file"
                        )
                mode = member.external_attr >> 16
                if kind == "directory":
                    destination.mkdir(parents=True, exist_ok=True)
                    os.chmod(destination, 0o755)  # nosec B103
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                if kind == "symlink":
                    destination.symlink_to(link)
                else:
                    with (
                        source.open(member) as input_file,
                        destination.open("xb") as output,
                    ):
                        remaining = member.file_size
                        while remaining:
                            chunk = input_file.read(min(1024 * 1024, remaining))
                            if not chunk:
                                raise GuardError(
                                    "pinned Playwright archive member was truncated"
                                )
                            output.write(chunk)
                            remaining -= len(chunk)
                        if input_file.read(1):
                            raise GuardError(
                                "pinned Playwright archive member exceeded its bound"
                            )
                    os.chmod(
                        destination,
                        0o755 if mode & 0o111 else 0o644,
                    )
                    if retained_names is not None:
                        retained_found.add(member_name)
            if retained_names is not None and retained_found != set(retained_names):
                raise GuardError("pinned archive retained member is unavailable")
        (target / "INSTALLATION_COMPLETE").touch(mode=0o644, exist_ok=False)
    except (OSError, zipfile.BadZipFile) as exc:
        raise GuardError("pinned Playwright archive extraction failed") from exc
    finally:
        archive.unlink(missing_ok=True)


def _download_pinned_zip(
    url: str,
    expected_sha256: str,
    expected_size: int,
    target: Path,
    *,
    retained_paths: frozenset[PurePosixPath] | None = None,
) -> None:
    """Download one pinned archive and expose only bounded failure metadata."""

    try:
        _download_pinned_zip_impl(
            url,
            expected_sha256,
            expected_size,
            target,
            retained_paths=retained_paths,
        )
    except PinnedArchiveError:
        raise
    except GuardError as exc:
        archive_id = target.name if target.name in PINNED_ARCHIVE_IDS else "unknown"
        raise PinnedArchiveError(
            archive_id,
            pinned_archive_failure_class(exc),
        ) from None
    except OSError:
        archive_id = target.name if target.name in PINNED_ARCHIVE_IDS else "unknown"
        raise PinnedArchiveError(archive_id, "io") from None


def _assert_playwright_revision(web: Path) -> None:
    try:
        payload = json.loads(
            (web / "node_modules/playwright-core/browsers.json").read_text(
                encoding="utf-8"
            )
        )
        browsers = {
            item["name"]: (item["revision"], item.get("browserVersion"))
            for item in payload["browsers"]
        }
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise GuardError(
            "lock-installed Playwright browser manifest is invalid"
        ) from exc
    expected = {
        "chromium": ("1228", "149.0.7827.55"),
        "chromium-headless-shell": ("1228", "149.0.7827.55"),
        "webkit": ("2311", "26.5"),
        "ffmpeg": ("1011", None),
    }
    if any(browsers.get(name) != revision for name, revision in expected.items()):
        raise GuardError(
            "Playwright browser revisions do not match the pinned archives"
        )


def _install_locked_dependencies(target: Path) -> Path:
    web = target / "web"
    node = target / "node/bin/node"
    npm_cli = target / "node/lib/node_modules/npm/bin/npm-cli.js"
    if not node.is_file() or not npm_cli.is_file():
        raise GuardError("pinned Node npm runtime is incomplete")
    npm_cache = target / ".npm-cache"
    npm_cache.mkdir(mode=0o700)
    clean_env = {
        "HOME": "/nonexistent",
        "LANG": "C.UTF-8",
        "PATH": f"{target / 'node/bin'}:/usr/bin:/bin",
        "npm_config_cache": str(npm_cache),
        "npm_config_fetch_retries": "0",
    }
    _run_clean(
        [
            "/usr/bin/prlimit",
            f"--fsize={MAX_NPM_FILE_BYTES}",
            "--",
            str(node),
            str(npm_cli),
            "ci",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--fetch-retries=0",
        ],
        cwd=web,
        env=clean_env,
    )
    shutil.rmtree(npm_cache)
    _assert_playwright_revision(web)
    browsers = target / "browsers"
    browsers.mkdir()
    for directory_name, url, checksum, byte_size in PLAYWRIGHT_ARCHIVES:
        retained_paths = (
            CHROMIUM_ARCHIVE_RETAINED_PATHS
            if directory_name == "chromium-1228"
            else None
        )
        _download_pinned_zip(
            url,
            checksum,
            byte_size,
            browsers / directory_name,
            retained_paths=retained_paths,
        )
    sandbox = target / CHROMIUM_SANDBOX_RELATIVE
    try:
        metadata = sandbox.lstat()
    except OSError as exc:
        raise GuardError("runtime cache sandbox helper is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_size != CHROMIUM_SANDBOX_SIZE
        or _sha256_regular(sandbox, expected_uid=0) != CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("canonical Chromium sandbox helper checksum is invalid")
    helpers = list(target.rglob("chrome_sandbox"))
    if helpers != [sandbox]:
        raise GuardError("runtime input contains an unexpected sandbox helper")
    return sandbox


def _sandbox_path(runtime_cache: Path) -> Path:
    sandbox_root = runtime_cache
    if runtime_cache.parent == RUNNER_CACHE_ROOT and RUNTIME_NAME_PATTERN.fullmatch(
        runtime_cache.name
    ):
        pass
    else:
        engine_root = _trusted_runtime_root()
        active_payload = TRUSTED_ACTIVE_POINTER.resolve(strict=True)
        if runtime_cache != active_payload / "runtime":
            raise GuardError("runtime cache path is unsafe")
        sandbox_root = engine_root
    sandbox = sandbox_root / CHROMIUM_SANDBOX_RELATIVE
    try:
        sandboxes = list(sandbox_root.rglob("chrome_sandbox"))
    except OSError as exc:
        raise GuardError("runtime cache sandbox helper is unavailable") from exc
    if sandboxes != [sandbox]:
        raise GuardError("runtime cache sandbox helper is ambiguous")
    try:
        metadata = sandbox.lstat()
    except OSError as exc:
        raise GuardError("runtime cache sandbox helper is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o4755
        or metadata.st_size != CHROMIUM_SANDBOX_SIZE
        or _sha256_regular(sandbox, expected_uid=0, expected_mode=0o4755)
        != CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("runtime cache sandbox helper metadata is unsafe")
    return sandbox


def _trusted_runtime_root() -> Path:
    """Resolve the fixed immutable engine provider referenced by active QA."""

    try:
        active_payload = TRUSTED_ACTIVE_POINTER.resolve(strict=True)
    except OSError as exc:
        raise GuardError("active live-QA generation pointer is unavailable") from exc
    source_sha = _validate_installed_payload_root(active_payload)
    # _validate_installed_payload_root accepts only the fixed active generation;
    # use its verified manifest to locate the compact suite payload.
    payload_root = TRUSTED_PAYLOAD_ROOT / source_sha
    try:
        provider_path = payload_root / "runtime-provider.json"
        provider_meta = provider_path.lstat()
        if provider_meta.st_size > MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES:
            raise GuardError("active live-QA engine provider manifest is too large")
        provider_raw = provider_path.read_bytes()
        provider = json.loads(provider_raw.decode("ascii"), object_pairs_hook=_strict_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("active live-QA engine provider is unavailable") from exc
    provider_version = provider.get("version") if isinstance(provider, dict) else None
    required = {
        "version", "source_sha", "provider_sha", "engine_tree_sha256",
        "node_version", "package_lock_sha256", "engine_files",
    }
    if provider_version == 2:
        required.add("engine_links")
    if (
        stat.S_ISLNK(provider_meta.st_mode)
        or not stat.S_ISREG(provider_meta.st_mode)
        or provider_meta.st_uid != 0
        or provider_meta.st_gid != 0
        or provider_meta.st_nlink != 1
        or stat.S_IMODE(provider_meta.st_mode) != 0o444
        or type(provider_version) is not int
        or provider_version not in {1, 2}
        or set(provider) != required
        or provider.get("source_sha") != source_sha
        or not isinstance(provider.get("provider_sha"), str)
        or not COMMIT_PATTERN.fullmatch(provider["provider_sha"])
        or provider.get("node_version") != NODE_VERSION
        or not isinstance(provider.get("package_lock_sha256"), str)
        or not DIGEST_PATTERN.fullmatch(provider["package_lock_sha256"])
        or not isinstance(provider.get("engine_tree_sha256"), str)
        or not DIGEST_PATTERN.fullmatch(provider["engine_tree_sha256"])
        or not isinstance(provider.get("engine_files"), dict)
    ):
        raise GuardError("active live-QA engine provider identity is invalid")
    engine_links = _provider_link_map(provider) if provider_version == 2 else {}
    try:
        suite_manifest = json.loads(
            (payload_root / "runtime/runtime-manifest.json").read_text(encoding="ascii"),
            object_pairs_hook=_strict_object,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("active live-QA suite manifest is unavailable") from exc
    if (
        not isinstance(suite_manifest, dict)
        or suite_manifest.get("version") != provider_version + 1
        or suite_manifest.get("node_version") != provider.get("node_version")
        or suite_manifest.get("package_lock_sha256") != provider.get("package_lock_sha256")
        or suite_manifest.get("engine_tree_sha256") != provider.get("engine_tree_sha256")
        or suite_manifest.get("engine_files") != provider.get("engine_files")
        or suite_manifest.get("engine_links", {}) != engine_links
    ):
        raise GuardError("active live-QA suite and engine provider disagree")
    provider_sha = provider["provider_sha"]
    provider_payload = TRUSTED_PAYLOAD_ROOT / provider_sha
    provider_root = provider_payload / ("provider-runtime" if provider_version == 2 else "runtime")
    source_marker = provider_payload / "source-sha"
    recovered_provider = False
    try:
        payload_meta = provider_payload.lstat()
        root_meta = provider_root.lstat()
    except OSError as exc:
        raise GuardError("referenced live-QA engine provider is unavailable") from exc
    if (
        stat.S_ISLNK(payload_meta.st_mode)
        or not stat.S_ISDIR(payload_meta.st_mode)
        or payload_meta.st_uid != 0 or payload_meta.st_gid != 0
        or payload_meta.st_nlink < 2 or stat.S_IMODE(payload_meta.st_mode) != 0o555
        or stat.S_ISLNK(root_meta.st_mode)
        or not stat.S_ISDIR(root_meta.st_mode)
        or root_meta.st_uid != 0 or root_meta.st_gid != 0
        or root_meta.st_nlink < 2 or stat.S_IMODE(root_meta.st_mode) != 0o555
    ):
        raise GuardError("referenced live-QA engine provider metadata is unsafe")
    try:
        source_meta = source_marker.lstat()
    except FileNotFoundError as exc:
        try:
            provider_entries = {entry.name for entry in provider_payload.iterdir()}
        except OSError as entry_exc:
            raise GuardError("referenced live-QA engine provider is unavailable") from entry_exc
        if provider_version != 1 or provider_sha != PROVIDER_RECOVERY_SOURCE_SHA or provider_entries != {"runtime"}:
            raise GuardError("referenced live-QA engine provider is unavailable") from exc
        recorded_source = None
        recovered_provider = True
    except OSError as exc:
        raise GuardError("referenced live-QA engine provider is unavailable") from exc
    else:
        try:
            recorded_source = source_marker.read_text(encoding="ascii")
        except (OSError, UnicodeError) as exc:
            raise GuardError("referenced live-QA engine provider is unavailable") from exc
    if (
        stat.S_ISLNK(payload_meta.st_mode)
        or not stat.S_ISDIR(payload_meta.st_mode)
        or payload_meta.st_uid != 0 or payload_meta.st_gid != 0
        or payload_meta.st_nlink < 2 or stat.S_IMODE(payload_meta.st_mode) != 0o555
        or stat.S_ISLNK(root_meta.st_mode)
        or not stat.S_ISDIR(root_meta.st_mode)
        or root_meta.st_uid != 0 or root_meta.st_gid != 0
        or root_meta.st_nlink < 2 or stat.S_IMODE(root_meta.st_mode) != 0o555
        or not recovered_provider and (
            stat.S_ISLNK(source_meta.st_mode)
            or not stat.S_ISREG(source_meta.st_mode)
            or source_meta.st_uid != 0 or source_meta.st_gid != 0
            or source_meta.st_nlink != 1 or stat.S_IMODE(source_meta.st_mode) != 0o444
            or recorded_source != provider_sha + "\n"
        )
    ):
        raise GuardError("referenced live-QA engine provider metadata is unsafe")
    if provider_sha != source_sha:
        try:
            provider_entries = {entry.name for entry in provider_payload.iterdir()}
        except OSError as exc:
            raise GuardError("referenced live-QA engine provider is unavailable") from exc
        required_provider_entries = {
            "provider-runtime" if provider_version == 2 else "runtime",
            "source-sha",
        }
        if recovered_provider:
            required_provider_entries = {"runtime"}
        if not required_provider_entries.issubset(provider_entries):
            raise GuardError("referenced live-QA engine provider is incomplete")
    expected_files = provider["engine_files"]
    if any(
        not isinstance(path, str)
        or path.startswith("/")
        or "\\" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
        or not (
            path == "node/bin/node"
            or any(path.startswith(f"browsers/{browser}/") for browser in LIVE_QA_BROWSER_ROOTS)
            or any(
                path == package_root or path.startswith(package_root + "/")
                for package_root in (
                    "web/node_modules/@playwright/test",
                    "web/node_modules/playwright",
                    "web/node_modules/playwright-core",
                )
            )
        )
        or "node_modules" in path.split("/")[3:]
        or not isinstance(digest, str)
        or not DIGEST_PATTERN.fullmatch(digest)
        for path, digest in expected_files.items()
    ):
        raise GuardError("active live-QA engine file map is invalid")
    actual_files: dict[str, str] = {}
    actual_links: dict[str, str] = {}
    for path in sorted(provider_root.rglob("*")):
        relative = path.relative_to(provider_root).as_posix()
        metadata = path.lstat()
        if metadata.st_uid != 0 or metadata.st_gid != 0:
            raise GuardError("referenced live-QA engine provider contains unsafe metadata")
        if stat.S_ISLNK(metadata.st_mode):
            target = os.readlink(path)
            if provider_version != 2:
                raise GuardError("referenced live-QA engine provider contains unsafe metadata")
            if (
                relative not in engine_links
                or target != engine_links[relative]
                or metadata.st_nlink != 1
                or metadata.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX)
                or not relative.startswith("browsers/")
            ):
                raise GuardError("referenced live-QA engine provider contains an undeclared link")
            try:
                resolved = path.resolve(strict=True)
                resolved.relative_to(provider_root.resolve(strict=True))
                if not stat.S_ISREG(resolved.lstat().st_mode):
                    raise ValueError("link target is not a regular file")
            except (OSError, ValueError) as exc:
                raise GuardError("referenced live-QA engine provider link target is unsafe") from exc
            actual_links[relative] = target
            continue
        if stat.S_ISDIR(metadata.st_mode):
            if stat.S_IMODE(metadata.st_mode) != 0o555 or metadata.st_nlink < 2:
                raise GuardError("referenced live-QA engine provider directory is unsafe")
            if relative.split("/", 1)[0] not in {"node", "browsers", "web"}:
                raise GuardError("referenced live-QA engine provider has an unreviewed directory")
            if relative.startswith("web/"):
                allowed_web_directories = {
                    "web/node_modules",
                    "web/node_modules/@playwright",
                    "web/node_modules/@playwright/test",
                    "web/node_modules/playwright",
                    "web/node_modules/playwright-core",
                }
                if provider_version == 1:
                    allowed_web_directories.update(
                        {"web/tests", "web/tests/smoke", "web/tests/support"}
                    )
                package_subtree = any(
                    relative.startswith(prefix)
                    for prefix in (
                        "web/node_modules/@playwright/test/",
                        "web/node_modules/playwright/",
                        "web/node_modules/playwright-core/",
                    )
                )
                if relative not in allowed_web_directories and not package_subtree:
                    raise GuardError(
                        "referenced live-QA engine provider has an unreviewed directory"
                    )
            continue
        allowed_modes = {0o4755} if relative == CHROMIUM_SANDBOX_RELATIVE.as_posix() else {0o444, 0o555}
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) not in allowed_modes
        ):
            raise GuardError("referenced live-QA engine provider file is unsafe")
        if relative.startswith(("node/", "browsers/", "web/node_modules/")):
            actual_files[relative] = _sha256_regular(
                path,
                expected_uid=0,
                maximum=MAX_ZIP_MEMBER_BYTES,
            )
        elif relative == "web/package-lock.json":
            pass
        elif provider_version == 1 and relative in {
            "web/playwright.live.config.ts",
            "web/tests/smoke/live-launch.spec.ts",
            "web/tests/smoke/live-user-journey.spec.ts",
            "web/tests/support/live-qa-origin.ts",
            "web/tests/support/live-qa-sandbox.ts",
            "web/tests/support/live-image-inventory.ts",
            "web/tests/support/live-count-reporter.cjs",
            "web/tests/support/live-engine-preflight.cjs",
            "runtime-manifest.json",
        }:
            pass
        elif provider_version == 1 and any(
            relative.startswith(prefix)
            for prefix in (
                "web/node_modules/@playwright/test/",
                "web/node_modules/playwright/",
                "web/node_modules/playwright-core/",
            )
        ):
            pass
        else:
            raise GuardError("referenced live-QA engine provider contains an unreviewed file")
    if (
        actual_files != expected_files
        or actual_links != engine_links
        or expected_files.get(CHROMIUM_SANDBOX_RELATIVE.as_posix()) != CHROMIUM_SANDBOX_SHA256
        or not {"node/bin/node"}.issubset(expected_files)
        or not all(any(path.startswith(f"browsers/{browser}/") for path in expected_files) for browser in LIVE_QA_BROWSER_ROOTS)
        or hashlib.sha256((provider_root / "web/package-lock.json").read_bytes()).hexdigest()
        != provider["package_lock_sha256"]
    ):
        raise GuardError("referenced live-QA engine provider digest does not match")
    digest = hashlib.sha256(
        (b"oldsparky-liveqa-engine-v2\0" if provider_version == 2 else b"oldsparky-liveqa-engine-v1\0") + NODE_VERSION.encode("ascii") + b"\0"
        + provider["package_lock_sha256"].encode("ascii") + b"\0"
    )
    for relative in sorted(
        actual_files.keys() | actual_links.keys(),
        key=lambda value: PurePosixPath(value).parts,
    ):
        digest.update(relative.encode("utf-8") + b"\0")
        if relative in actual_files:
            digest.update(b"f\0" + bytes.fromhex(actual_files[relative]))
        else:
            digest.update(b"l\0" + actual_links[relative].encode("utf-8") + b"\0")
    if digest.hexdigest() != provider["engine_tree_sha256"]:
        raise GuardError("referenced live-QA engine provider digest does not match")
    return provider_root


def _runtime_mount_aliases(gate_path: Path) -> tuple[str, str, str, str, str]:
    """Create empty root-owned mount targets for one validated QA gate."""

    public_gate = PUBLIC_GATE_NAME_PATTERN.fullmatch(gate_path.name)
    user_gate = STATE_NAME_PATTERN.fullmatch(gate_path.name)
    if gate_path.parent != RUN_GATE_ROOT or not (public_gate or user_gate):
        raise GuardError("browser gate path is unsafe for runtime mapping")
    suffix = (
        gate_path.name.removeprefix("public-live-qa.")
        if public_gate
        else hashlib.sha256(gate_path.name.encode("ascii")).hexdigest()[:8]
    )
    uid, gid = liveqa_identity()
    try:
        gate_metadata = gate_path.lstat()
        gate_resolved = gate_path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("public browser gate is unavailable for runtime mapping") from exc
    if (
        gate_resolved != gate_path
        or stat.S_ISLNK(gate_metadata.st_mode)
        or not stat.S_ISDIR(gate_metadata.st_mode)
        or gate_metadata.st_uid != uid
        or gate_metadata.st_gid != gid
        or gate_metadata.st_nlink < 2
        or stat.S_IMODE(gate_metadata.st_mode) != 0o700
    ):
        raise GuardError("public browser gate metadata is unsafe for runtime mapping")

    try:
        active_payload = TRUSTED_ACTIVE_POINTER.resolve(strict=True)
    except OSError as exc:
        raise GuardError("active live-QA generation pointer is unavailable") from exc
    source_sha = _validate_installed_payload_root(active_payload)
    engine_root = _trusted_runtime_root()
    provider_sha = engine_root.parent.name
    if COMMIT_PATTERN.fullmatch(source_sha) is None or COMMIT_PATTERN.fullmatch(provider_sha) is None:
        raise GuardError("validated live-QA runtime identity is invalid")

    _ensure_root_directory(RUNNER_CACHE_ROOT, 0o755)
    _assert_root_controlled_path(RUNNER_CACHE_ROOT, directory=True)
    base_metadata = RUNNER_CACHE_ROOT.lstat()
    if (
        base_metadata.st_gid != 0
        or base_metadata.st_nlink < 2
        or stat.S_IMODE(base_metadata.st_mode) != 0o755
    ):
        raise GuardError("runtime mapping parent directory is unsafe")
    suite_target = RUNNER_CACHE_ROOT / f"runtime-suite-{source_sha}-{suffix}"
    engine_target = RUNNER_CACHE_ROOT / f"runtime-engine-{provider_sha}-{suffix}"
    if suite_target == engine_target or suite_target.parent != RUNNER_CACHE_ROOT or engine_target.parent != RUNNER_CACHE_ROOT:
        raise GuardError("runtime mapping target identity is invalid")

    created: list[tuple[Path, tuple[int, int]]] = []
    try:
        for target in (suite_target, engine_target):
            if os.path.lexists(target):
                raise GuardError("runtime mapping target already exists")
            os.mkdir(target, 0o555)
            created_metadata = target.lstat()
            created.append((target, (created_metadata.st_dev, created_metadata.st_ino)))
            os.chown(target, 0, 0)
            os.chmod(target, 0o555)
            metadata = target.lstat()
            if (
                stat.S_ISLNK(metadata.st_mode)
                or not stat.S_ISDIR(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_gid != 0
                or metadata.st_nlink != 2
                or stat.S_IMODE(metadata.st_mode) != 0o555
                or target.resolve(strict=True) != target
                or any(target.iterdir())
            ):
                raise GuardError("runtime mapping target metadata is unsafe")
        _sync_directory(RUNNER_CACHE_ROOT)
    except BaseException:
        for target, identity in reversed(created):
            try:
                metadata = target.lstat()
                if (
                    stat.S_ISDIR(metadata.st_mode)
                    and not stat.S_ISLNK(metadata.st_mode)
                    and metadata.st_uid == 0
                    and metadata.st_gid == 0
                    and (metadata.st_dev, metadata.st_ino) == identity
                    and not any(target.iterdir())
                ):
                    os.chmod(target, 0o700)
                    target.rmdir()
            except OSError:
                pass
        raise
    suite_metadata = suite_target.lstat()
    engine_metadata = engine_target.lstat()
    return (
        source_sha,
        provider_sha,
        suffix,
        f"{suite_metadata.st_dev}:{suite_metadata.st_ino}",
        f"{engine_metadata.st_dev}:{engine_metadata.st_ino}",
    )


def _cleanup_runtime_mount_aliases(
    source_sha: str,
    provider_sha: str,
    suffix: str,
    suite_identity: str,
    engine_identity: str,
) -> None:
    """Remove only the exact empty mount targets created for this gate."""

    if (
        COMMIT_PATTERN.fullmatch(source_sha) is None
        or COMMIT_PATTERN.fullmatch(provider_sha) is None
        or re.fullmatch(r"[a-z0-9_]{8}", suffix) is None
    ):
        raise GuardError("runtime mapping cleanup identity is invalid")
    identities: list[tuple[int, int]] = []
    for value in (suite_identity, engine_identity):
        if re.fullmatch(r"[0-9]+:[0-9]+", value) is None:
            raise GuardError("runtime mapping cleanup inode identity is invalid")
        device, inode = value.split(":", 1)
        identities.append((int(device), int(inode)))
    targets = (
        RUNNER_CACHE_ROOT / f"runtime-suite-{source_sha}-{suffix}",
        RUNNER_CACHE_ROOT / f"runtime-engine-{provider_sha}-{suffix}",
    )
    _assert_root_controlled_path(RUNNER_CACHE_ROOT, directory=True)
    for target, identity in zip(targets, identities, strict=True):
        try:
            metadata = target.lstat()
            resolved = target.resolve(strict=True)
        except OSError as exc:
            raise GuardError("runtime mapping cleanup target is unavailable") from exc
        if (
            resolved != target
            or stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or metadata.st_nlink != 2
            or stat.S_IMODE(metadata.st_mode) != 0o555
            or (metadata.st_dev, metadata.st_ino) != identity
            or any(target.iterdir())
        ):
            raise GuardError("runtime mapping cleanup target is unsafe")
    for target in targets:
        os.chmod(target, 0o700)
        target.rmdir()
    _sync_directory(RUNNER_CACHE_ROOT)


def _assert_runtime_unit_collected() -> None:
    """Require the transient browser unit to be gone before mountpoint cleanup."""

    assert_liveqa_idle()
    try:
        result = subprocess.run(
            [
                "/usr/bin/systemctl",
                "show",
                LIVE_QA_SYSTEMD_UNIT,
                "--property=LoadState",
                "--value",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("transient live QA unit collection could not be verified") from exc
    if result.returncode != 0 or result.stdout.strip() != "not-found":
        raise GuardError("transient live QA unit has not been collected")


_RUNTIME_BROWSER_PROBE_SCRIPT = (
    'const p=require(process.argv[2]);const k=process.argv[1];'
    '(async()=>{let b;try{'
    'if(k==="chromium")b=await p.chromium.launch({headless:true,chromiumSandbox:true});'
    'else if(k==="webkit")b=await p.webkit.launch({headless:true});'
    'else throw new Error("invalid probe");'
    'const page=await b.newPage();await page.goto("about:blank");await page.close();'
    '}finally{if(b)await b.close();}})().catch(()=>{process.exitCode=1;});'
)


def _runtime_browser_probe_command(
    runtime: Path, *, uid: int, gid: int, engine: str
) -> list[str]:
    if engine not in {"chromium", "webkit"}:
        raise GuardError("live QA runtime probe engine is invalid")
    node = runtime / "node/bin/node"
    package = runtime / "web/node_modules/playwright-core"
    browsers = runtime / "browsers"
    sandbox = runtime / CHROMIUM_SANDBOX_RELATIVE
    return [
        "/usr/bin/systemd-run",
        "--no-ask-password",
        "--quiet",
        "--wait",
        "--collect",
        "--pipe",
        "--service-type=exec",
        "--expand-environment=no",
        f"--unit={LIVE_QA_SYSTEMD_UNIT}",
        f"--uid={uid}",
        f"--gid={gid}",
        f"--working-directory={runtime}",
        "--property=KillMode=control-group",
        "--property=Restart=no",
        "--property=RuntimeMaxSec=45s",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=5s",
        "--property=UMask=0077",
        "--property=PrivateTmp=yes",
        "--property=PrivateNetwork=yes",
        "--property=ProtectHome=yes",
        "--property=ProtectSystem=strict",
        "--property=NoNewPrivileges=no",
        f"--property=BindReadOnlyPaths={runtime}",
        "--",
        "/usr/bin/env",
        "-i",
        "HOME=/tmp",
        "LANG=C",
        f"PATH={runtime / 'node/bin'}:/usr/bin",
        "TMPDIR=/tmp",
        "XDG_CACHE_HOME=/tmp/.cache",
        f"PLAYWRIGHT_BROWSERS_PATH={browsers}",
        f"CHROME_DEVEL_SANDBOX={sandbox}",
        str(node),
        "-e",
        _RUNTIME_BROWSER_PROBE_SCRIPT,
        engine,
        str(package),
    ]


def probe_compacted_legacy_runtime_cache(runtime_path: Path) -> None:
    """Verify the fixed compacted 4a cache in isolated Chromium and WebKit children.

    The caller must already hold the canonical live-QA lock. This function never
    accepts a caller-selected runtime, browser, URL, environment or command.
    """

    expected = RUNNER_CACHE_ROOT / _runtime_cache_commit_name(
        LEGACY_FALLBACK_RUNTIME_COMMIT
    )
    if runtime_path != expected:
        raise GuardError("live QA runtime probe path is not the fixed fallback")
    _validate_runtime_cache_root(RUNNER_CACHE_ROOT)
    try:
        metadata = runtime_path.lstat()
        resolved = runtime_path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("live QA compacted runtime is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o555
        or resolved != expected
    ):
        raise GuardError("live QA compacted runtime identity is unsafe")
    _validate_legacy_fallback_runtime_cache()
    sandbox = runtime_path / CHROMIUM_SANDBOX_RELATIVE
    sandbox_metadata = sandbox.lstat()
    if (
        stat.S_ISLNK(sandbox_metadata.st_mode)
        or not stat.S_ISREG(sandbox_metadata.st_mode)
        or sandbox_metadata.st_uid != 0
        or sandbox_metadata.st_gid != 0
        or sandbox_metadata.st_nlink != 1
        or stat.S_IMODE(sandbox_metadata.st_mode) != 0o4755
        or sandbox_metadata.st_size != CHROMIUM_SANDBOX_SIZE
        or _sha256_regular(sandbox, expected_uid=0, expected_mode=0o4755)
        != CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("live QA compacted runtime sandbox helper is invalid")
    uid, gid = liveqa_identity()
    assert_liveqa_idle()
    for engine in ("chromium", "webkit"):
        command = _runtime_browser_probe_command(
            runtime_path, uid=uid, gid=gid, engine=engine
        )
        child_exit, marker = _capture_qa_child(
            command, timeout_seconds=LIVE_QA_RUNTIME_PROBE_TIMEOUT_SECONDS
        )
        if child_exit == 124 and not _stop_timed_out_qa_browser_unit():
            raise GuardError("live QA runtime probe cleanup could not be confirmed")
        _assert_runtime_unit_collected()
        assert_liveqa_idle()
        match = LIVE_QA_CHILD_MARKER_RE.fullmatch(marker)
        if (
            child_exit != 0
            or match is None
            or match.group(2) != "none"
            or match.group(6) != "0"
        ):
            raise GuardError("live QA compacted runtime browser probe failed")


def prepare_runtime_cache(platform_root: Path, commit: str) -> Path:
    if not COMMIT_PATTERN.fullmatch(commit):
        raise GuardError("runtime cache commit is invalid")
    if platform_root != TRUSTED_PLATFORM_ROOT:
        raise GuardError("runtime cache requires the fixed root-controlled checkout")
    liveqa_identity()
    assert_liveqa_idle()
    _ensure_root_directory(RUNNER_CACHE_ROOT, 0o755)
    target = RUNNER_CACHE_ROOT / f"runtime-{commit}"
    if target.exists() or target.is_symlink():
        metadata = target.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o555
        ):
            raise GuardError("existing live QA runtime cache is unsafe")
        _validate_existing_runtime_cache(target, platform_root, commit)
        return target
    stage = RUNNER_CACHE_ROOT / f".runtime-{commit}.building-{uuid4().hex}"
    try:
        stage.mkdir(mode=0o700)
        _copy_tracked_web(platform_root, stage)
        _download_node_runtime(stage)
        sandbox = _install_locked_dependencies(stage)
        # No reusable QA-UID process may race the exact helper promotion.
        assert_liveqa_idle()
        _normalize_cache_tree(stage, sandbox=sandbox)
        tree_digest = _tree_digest(stage)
        package_lock_digest = hashlib.sha256(
            (stage / "web/package-lock.json").read_bytes()
        ).hexdigest()
        browsers_manifest_digest = hashlib.sha256(
            (stage / "web/node_modules/playwright-core/browsers.json").read_bytes()
        ).hexdigest()
        # Temporarily writable only by root while the manifest is published.
        os.chmod(stage, 0o755)  # nosec B103
        _write_immutable_manifest(
            stage / ".manifest.json",
            {
                "version": 1,
                "source_commit": commit,
                "tree_sha256": tree_digest,
                "node_archive_sha256": NODE_ARCHIVE_SHA256,
                "package_lock_sha256": package_lock_digest,
                "playwright_browsers_sha256": browsers_manifest_digest,
            },
            failure="runtime cache manifest could not be written",
        )
        # Published runtime directories are immutable but readable/executable.
        os.chmod(stage, 0o555)  # nosec B103
        os.rename(stage, target)
        parent_fd = os.open(
            RUNNER_CACHE_ROOT, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        _validate_cache_tree_permissions(
            target,
            sandbox_relative=CHROMIUM_SANDBOX_RELATIVE,
        )
        _sandbox_path(target)
    except BaseException:
        if stage.exists() and stage.is_dir() and not stage.is_symlink():
            os.chmod(stage, 0o700)
            for item in _walk_nofollow(stage):
                try:
                    if item.is_dir() and not item.is_symlink():
                        os.chmod(item, 0o700)
                    elif not item.is_symlink():
                        os.chmod(item, 0o600)
                except OSError:
                    pass
            shutil.rmtree(stage)
        raise
    return target


def _validate_existing_runtime_cache(
    target: Path, platform_root: Path, commit: str
) -> dict[str, object]:
    """Apply the same no-create validator used by existing cache callers."""

    package_lock_digest = hashlib.sha256(
        (platform_root / "apps/platform_web/package-lock.json").read_bytes()
    ).hexdigest()
    return _validate_runtime_cache_provenance(
        target,
        commit=commit,
        node_archive_digest=NODE_ARCHIVE_SHA256,
        package_lock_digest=package_lock_digest,
        expected_playwright_browsers_digest=None,
    )


def _validate_legacy_fallback_runtime_cache() -> dict[str, object]:
    """Validate only the immutable 4a fallback against its source-pinned inputs.

    Normal cache preparation remains bound to the current checkout's package
    lock. This no-argument legacy path is reserved for the fixed compaction and
    recovery transaction; callers cannot select a path, source commit, or
    provenance digest.
    """

    target = RUNNER_CACHE_ROOT / _runtime_cache_commit_name(
        LEGACY_FALLBACK_RUNTIME_COMMIT
    )
    manifest = _validate_runtime_cache_provenance(
        target,
        commit=LEGACY_FALLBACK_RUNTIME_COMMIT,
        node_archive_digest=LEGACY_FALLBACK_NODE_ARCHIVE_SHA256,
        package_lock_digest=LEGACY_FALLBACK_PACKAGE_LOCK_SHA256,
        expected_playwright_browsers_digest=(
            LEGACY_FALLBACK_PLAYWRIGHT_BROWSERS_SHA256
        ),
    )
    _assert_playwright_revision(target / "web")
    sandbox = target / CHROMIUM_SANDBOX_RELATIVE
    sandbox_metadata = sandbox.lstat()
    if (
        stat.S_ISLNK(sandbox_metadata.st_mode)
        or not stat.S_ISREG(sandbox_metadata.st_mode)
        or sandbox_metadata.st_nlink != 1
        or sandbox_metadata.st_size != LEGACY_FALLBACK_CHROMIUM_SANDBOX_SIZE
        or _sha256_regular(
            sandbox, expected_uid=0, expected_mode=0o4755
        )
        != LEGACY_FALLBACK_CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("fallback Chromium sandbox helper is not pinned")
    return manifest


def _validate_runtime_cache_provenance(
    target: Path,
    *,
    commit: str,
    node_archive_digest: str,
    package_lock_digest: str,
    expected_playwright_browsers_digest: str | None,
) -> dict[str, object]:
    """Share strict tree checks while keeping current and legacy pins separate."""

    metadata = target.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o555
    ):
        raise GuardError("existing live QA runtime cache is unsafe")
    manifest = _read_private_json(target / ".manifest.json", expected_uid=0, mode=0o444)
    if (
        set(manifest)
        != {
            "version",
            "source_commit",
            "tree_sha256",
            "node_archive_sha256",
            "package_lock_sha256",
            "playwright_browsers_sha256",
        }
        or manifest.get("version") != 1
        or manifest.get("source_commit") != commit
    ):
        raise GuardError("runtime cache manifest is invalid")
    expected = manifest.get("tree_sha256")
    if not isinstance(expected, str) or expected != _tree_digest(
        target,
        ignored_relatives=frozenset({Path(".manifest.json")}),
    ):
        raise GuardError("runtime cache content drifted from its manifest")
    browsers_manifest_digest = hashlib.sha256(
        (target / "web/node_modules/playwright-core/browsers.json").read_bytes()
    ).hexdigest()
    if (
        manifest.get("node_archive_sha256") != node_archive_digest
        or manifest.get("package_lock_sha256") != package_lock_digest
        or manifest.get("playwright_browsers_sha256") != browsers_manifest_digest
        or (
            expected_playwright_browsers_digest is not None
            and browsers_manifest_digest != expected_playwright_browsers_digest
        )
        or (
            expected_playwright_browsers_digest is not None
            and _sha256_regular(
                target / "web/package-lock.json",
                expected_uid=0,
                expected_mode=0o444,
                maximum=4 * 1024 * 1024,
            )
            != package_lock_digest
        )
    ):
        raise GuardError("runtime cache dependency provenance is invalid")
    _validate_cache_tree_permissions(
        target,
        sandbox_relative=CHROMIUM_SANDBOX_RELATIVE,
    )
    _sandbox_path(target)
    return manifest


def _canonical_cache_manifest(raw: bytes) -> dict[str, object]:
    try:
        payload = json.loads(raw.decode("ascii"), object_pairs_hook=_strict_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError("runtime cache manifest is invalid") from exc
    expected_keys = {
        "version",
        "source_commit",
        "tree_sha256",
        "node_archive_sha256",
        "package_lock_sha256",
        "playwright_browsers_sha256",
    }
    if (
        not isinstance(payload, dict)
        or set(payload) != expected_keys
        or payload.get("version") != 1
        or not isinstance(payload.get("source_commit"), str)
        or COMMIT_PATTERN.fullmatch(str(payload["source_commit"])) is None
        or any(
            not isinstance(payload.get(key), str)
            or DIGEST_PATTERN.fullmatch(str(payload[key])) is None
            for key in expected_keys - {"version", "source_commit"}
        )
    ):
        raise GuardError("runtime cache manifest schema is invalid")
    canonical = (json.dumps(payload, separators=(",", ":")) + "\n").encode("ascii")
    if raw != canonical:
        raise GuardError("runtime cache manifest encoding is not canonical")
    return payload


def _read_cache_manifest(path: Path) -> tuple[dict[str, object], bytes, tuple[int, ...]]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise GuardError("runtime cache manifest is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o444
        or metadata.st_size > MAX_JSON_BYTES
    ):
        raise GuardError("runtime cache manifest metadata is unsafe")
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        opened = os.fstat(descriptor)
        if _fingerprint(opened) != _fingerprint(metadata):
            raise GuardError("runtime cache manifest changed while opening")
        raw = bytearray()
        while len(raw) <= MAX_JSON_BYTES:
            chunk = os.read(descriptor, min(64 * 1024, MAX_JSON_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > MAX_JSON_BYTES or _fingerprint(os.fstat(descriptor)) != _fingerprint(opened):
            raise GuardError("runtime cache manifest changed while reading")
    finally:
        os.close(descriptor)
    encoded = bytes(raw)
    return _canonical_cache_manifest(encoded), encoded, _fingerprint(metadata)


def _cache_manifest_payload(
    original: Mapping[str, object], *, tree_sha256: str
) -> dict[str, object]:
    if DIGEST_PATTERN.fullmatch(tree_sha256) is None:
        raise GuardError("runtime cache digest is invalid")
    return {
        "version": 1,
        "source_commit": original["source_commit"],
        "tree_sha256": tree_sha256,
        "node_archive_sha256": original["node_archive_sha256"],
        "package_lock_sha256": original["package_lock_sha256"],
        "playwright_browsers_sha256": original["playwright_browsers_sha256"],
    }


def _encode_cache_manifest(payload: Mapping[str, object]) -> bytes:
    return (json.dumps(dict(payload), separators=(",", ":")) + "\n").encode("ascii")


def _atomic_replace_cache_manifest(
    target: Path, payload: Mapping[str, object], *, temporary_name: str
) -> bytes:
    if (
        not temporary_name.startswith(".manifest.json.compact-")
        or re.fullmatch(r"\.manifest\.json\.compact-[0-9a-f]{32}", temporary_name)
        is None
    ):
        raise GuardError("runtime cache temporary manifest name is unsafe")
    temporary = target / temporary_name
    manifest = target / ".manifest.json"
    raw = _encode_cache_manifest(payload)
    if len(raw) > MAX_JSON_BYTES:
        raise GuardError("runtime cache manifest exceeds its bound")
    descriptor = os.open(
        temporary,
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o444,
    )
    try:
        _write_all(descriptor, raw, failure="runtime cache manifest write failed")
        os.fchmod(descriptor, 0o444)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(temporary, manifest)
    _sync_directory(target)
    return raw


def _read_allocated_tree_bytes(root: Path) -> int:
    total = 0
    for path in (root, *_walk_nofollow(root)):
        metadata = path.lstat()
        total += metadata.st_blocks * 512
    return total


def _hash_runtime_file(path: Path, *, expected: os.stat_result) -> str:
    if expected.st_size > MAX_ZIP_MEMBER_BYTES:
        raise GuardError("runtime cache compaction file exceeds its bound")
    descriptor = os.open(
        path,
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    digest = hashlib.sha256()
    total = 0
    try:
        opened = os.fstat(descriptor)
        if _fingerprint(opened) != _fingerprint(expected):
            raise GuardError("runtime cache compaction file changed while opening")
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > expected.st_size:
                raise GuardError("runtime cache compaction file exceeds its bound")
            digest.update(chunk)
        if total != expected.st_size or _fingerprint(os.fstat(descriptor)) != _fingerprint(opened):
            raise GuardError("runtime cache compaction file changed while reading")
    finally:
        os.close(descriptor)
    return digest.hexdigest()


def _inventory_runtime_tree(root: Path) -> tuple[list[dict[str, object]], str]:
    paths = [root, *_walk_nofollow(root)]
    if len(paths) > MAX_RUNTIME_COMPACTION_ENTRIES:
        raise GuardError("runtime cache compaction subtree has too many entries")
    entries: list[dict[str, object]] = []
    for path in sorted(paths, key=lambda item: item.relative_to(root).as_posix()):
        metadata = path.lstat()
        relative = path.relative_to(root).as_posix()
        if relative == ".":
            relative = ""
        entry: dict[str, object] = {
            "path": relative,
            "dev": metadata.st_dev,
            "ino": metadata.st_ino,
            "mode": stat.S_IMODE(metadata.st_mode),
            "uid": metadata.st_uid,
            "gid": metadata.st_gid,
            "nlink": metadata.st_nlink,
            "size": metadata.st_size,
            "mtime_ns": metadata.st_mtime_ns,
            "ctime_ns": metadata.st_ctime_ns,
        }
        if stat.S_ISDIR(metadata.st_mode):
            entry["kind"] = "directory"
        elif stat.S_ISREG(metadata.st_mode):
            entry["kind"] = "file"
            entry["sha256"] = _hash_runtime_file(path, expected=metadata)
        elif stat.S_ISLNK(metadata.st_mode):
            link = os.readlink(path)
            if not _relative_link_stays_within(root, path, link):
                raise GuardError("runtime cache compaction symlink is unsafe")
            entry["kind"] = "symlink"
            entry["target"] = link
        else:
            raise GuardError("runtime cache compaction subtree has a special file")
        entries.append(entry)
    encoded = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(encoded) > MAX_RUNTIME_COMPACTION_INTENT_BYTES:
        raise GuardError("runtime cache compaction inventory exceeds its bound")
    return entries, hashlib.sha256(encoded).hexdigest()


def _validate_compaction_inventory(
    entries: object,
    *,
    count: object,
    digest: object,
) -> list[dict[str, object]]:
    if (
        not isinstance(entries, list)
        or type(count) is not int
        or count != len(entries)
        or count < 1
        or count > MAX_RUNTIME_COMPACTION_ENTRIES
    ):
        raise GuardError("runtime cache compaction inventory is invalid")
    encoded = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode("ascii")
    if (
        len(encoded) > MAX_RUNTIME_COMPACTION_INTENT_BYTES
        or not isinstance(digest, str)
        or hashlib.sha256(encoded).hexdigest() != digest
    ):
        raise GuardError("runtime cache compaction inventory digest is invalid")
    checked: list[dict[str, object]] = []
    seen: set[str] = set()
    kind_by_path: dict[str, str] = {}
    sort_keys: list[str] = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise GuardError("runtime cache compaction inventory entry is invalid")
        kind = raw.get("kind")
        keys = {
            "path", "dev", "ino", "mode", "uid", "gid", "nlink", "size",
            "mtime_ns", "ctime_ns", "kind",
        }
        if kind == "file":
            keys.add("sha256")
        elif kind == "symlink":
            keys.add("target")
        elif kind != "directory":
            raise GuardError("runtime cache compaction inventory type is invalid")
        if set(raw) != keys:
            raise GuardError("runtime cache compaction inventory fields are invalid")
        relative = raw.get("path")
        if not isinstance(relative, str) or relative in seen:
            raise GuardError("runtime cache compaction inventory path is invalid")
        if relative:
            parsed = PurePosixPath(relative)
            if (
                parsed.is_absolute()
                or "\\" in relative
                or any(part in {"", ".", ".."} for part in parsed.parts)
                or parsed.as_posix() != relative
            ):
                raise GuardError("runtime cache compaction inventory path is unsafe")
        elif kind != "directory":
            raise GuardError("runtime cache compaction inventory root is invalid")
        seen.add(relative)
        kind_by_path[relative] = str(kind)
        sort_keys.append(relative)
        for name in ("dev", "ino", "mode", "uid", "gid", "nlink", "size", "mtime_ns", "ctime_ns"):
            if type(raw.get(name)) is not int or int(raw[name]) < 0:
                raise GuardError("runtime cache compaction inventory metadata is invalid")
        if (
            raw["dev"] <= 0
            or raw["ino"] <= 0
            or raw["uid"] != 0
            or raw["gid"] != 0
            or raw["nlink"] < 1
            or raw["mode"] > 0o7777
        ):
            raise GuardError("runtime cache compaction inventory identity is unsafe")
        if kind == "directory" and (
            raw["mode"] != 0o555 or raw["nlink"] < 2
        ):
            raise GuardError("runtime cache compaction inventory directory is unsafe")
        if kind == "file" and (
            raw["nlink"] != 1
            or raw["mode"] not in {0o444, 0o555, 0o4755}
            or (raw["mode"] == 0o4755 and relative != "chrome-linux64/chrome_sandbox")
            or not isinstance(raw.get("sha256"), str)
            or DIGEST_PATTERN.fullmatch(str(raw["sha256"])) is None
        ):
            raise GuardError("runtime cache compaction inventory file is unsafe")
        if kind == "symlink" and (
            raw["nlink"] != 1
            or raw["mode"] != 0o777
            or not isinstance(raw.get("target"), str)
            or not _relative_link_stays_within(Path("/inventory"), Path("/inventory") / relative, str(raw["target"]))
        ):
            raise GuardError("runtime cache compaction inventory symlink is unsafe")
        checked.append(dict(raw))
    if not checked or checked[0].get("path") != "" or checked[0].get("kind") != "directory":
        raise GuardError("runtime cache compaction inventory root is missing")
    if any(entry["dev"] != checked[0]["dev"] for entry in checked):
        raise GuardError("runtime cache compaction inventory crosses devices")
    if sort_keys != sorted(sort_keys):
        raise GuardError("runtime cache compaction inventory order is invalid")
    for entry in checked[1:]:
        parent = PurePosixPath(str(entry["path"])).parent.as_posix()
        if parent != "." and kind_by_path.get(parent) != "directory":
            raise GuardError("runtime cache compaction inventory parent is missing")
    return checked


def _validate_inventory_survivors(
    root: Path,
    entries: list[dict[str, object]],
    *,
    allow_missing: bool,
) -> set[str]:
    expected = {str(entry["path"]): entry for entry in entries}
    if root.exists() or root.is_symlink():
        if root.is_symlink():
            raise GuardError("runtime cache rollback root became a symlink")
        actual_paths = {""}
        actual_paths.update(path.relative_to(root).as_posix() for path in _walk_nofollow(root))
    else:
        actual_paths = set()
    unknown = actual_paths - expected.keys()
    missing = expected.keys() - actual_paths
    if unknown or (missing and not allow_missing):
        raise GuardError("runtime cache rollback inventory does not close")
    for relative in sorted(actual_paths):
        entry = expected[relative]
        path = root if not relative else root.joinpath(*PurePosixPath(relative).parts)
        metadata = path.lstat()
        kind = (
            "directory" if stat.S_ISDIR(metadata.st_mode)
            else "file" if stat.S_ISREG(metadata.st_mode)
            else "symlink" if stat.S_ISLNK(metadata.st_mode)
            else "special"
        )
        if (
            kind != entry["kind"]
            or metadata.st_dev != entry["dev"]
            or metadata.st_ino != entry["ino"]
            or stat.S_IMODE(metadata.st_mode) != entry["mode"]
            or metadata.st_uid != entry["uid"]
            or metadata.st_gid != entry["gid"]
        ):
            raise GuardError("runtime cache rollback entry identity changed")
        descendants_missing = any(
            name.startswith(f"{relative}/") if relative else name != ""
            for name in missing
        )
        if kind == "directory" and allow_missing and descendants_missing:
            if metadata.st_nlink < 2 or metadata.st_nlink > entry["nlink"]:
                raise GuardError("runtime cache rollback directory links changed")
        elif (
            metadata.st_nlink != entry["nlink"]
            or metadata.st_size != entry["size"]
            or metadata.st_mtime_ns != entry["mtime_ns"]
            or (relative != "" and metadata.st_ctime_ns != entry["ctime_ns"])
        ):
            raise GuardError("runtime cache rollback entry metadata changed")
        if kind == "file" and _hash_runtime_file(path, expected=metadata) != entry["sha256"]:
            raise GuardError("runtime cache rollback file content changed")
        if kind == "symlink" and os.readlink(path) != entry["target"]:
            raise GuardError("runtime cache rollback symlink changed")
    return missing


def _delete_inventory_tree(root: Path, entries: list[dict[str, object]]) -> None:
    missing = _validate_inventory_survivors(root, entries, allow_missing=True)
    by_path = {str(entry["path"]): entry for entry in entries}
    if "" in missing:
        if missing != set(by_path):
            raise GuardError("runtime cache rollback tree is partially unavailable")
        return
    for relative in sorted(
        (path for path in by_path if path not in missing and path),
        key=lambda value: (-len(PurePosixPath(value).parts), value),
    ):
        entry = by_path[relative]
        path = root.joinpath(*PurePosixPath(relative).parts)
        parent = path.parent
        parent_metadata = parent.lstat()
        parent_relative = parent.relative_to(root).as_posix()
        parent_entry = by_path.get("" if parent_relative == "." else parent_relative)
        if parent_entry is None or (parent_metadata.st_dev, parent_metadata.st_ino) != (
            parent_entry["dev"], parent_entry["ino"]
        ):
            raise GuardError("runtime cache rollback parent changed before unlink")
        descriptor = os.open(
            parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        try:
            if (os.fstat(descriptor).st_dev, os.fstat(descriptor).st_ino) != (
                parent_entry["dev"], parent_entry["ino"]
            ):
                raise GuardError("runtime cache rollback parent changed while opening")
            current = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
            current_kind = (
                "directory" if stat.S_ISDIR(current.st_mode)
                else "file" if stat.S_ISREG(current.st_mode)
                else "symlink" if stat.S_ISLNK(current.st_mode)
                else "special"
            )
            if (
                current_kind != entry["kind"]
                or (current.st_dev, current.st_ino) != (entry["dev"], entry["ino"])
                or stat.S_IMODE(current.st_mode) != entry["mode"]
                or current.st_uid != entry["uid"]
                or current.st_gid != entry["gid"]
            ):
                raise GuardError("runtime cache rollback entry changed before unlink")
            descendants_missing = any(
                name.startswith(f"{relative}/") if relative else name != ""
                for name in missing
            )
            if current_kind == "directory" and descendants_missing:
                if current.st_nlink < 2 or current.st_nlink > entry["nlink"]:
                    raise GuardError("runtime cache rollback directory changed before unlink")
            elif (
                current.st_nlink != entry["nlink"]
                or current.st_size != entry["size"]
                or current.st_mtime_ns != entry["mtime_ns"]
                or current.st_ctime_ns != entry["ctime_ns"]
            ):
                raise GuardError("runtime cache rollback entry changed before unlink")
            if current_kind == "file" and _hash_runtime_file(path, expected=current) != entry["sha256"]:
                raise GuardError("runtime cache rollback file changed before unlink")
            if current_kind == "symlink" and os.readlink(path, dir_fd=descriptor) != entry["target"]:
                raise GuardError("runtime cache rollback link changed before unlink")
            if entry["kind"] == "directory":
                os.rmdir(path.name, dir_fd=descriptor)
            else:
                os.unlink(path.name, dir_fd=descriptor)
            os.fsync(descriptor)
            missing.add(relative)
        finally:
            os.close(descriptor)
    root_entry = by_path[""]
    root_metadata = root.lstat()
    if (root_metadata.st_dev, root_metadata.st_ino) != (root_entry["dev"], root_entry["ino"]):
        raise GuardError("runtime cache rollback root changed before removal")
    parent_fd = os.open(
        root.parent,
        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        os.rmdir(root.name, dir_fd=parent_fd)
        os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def _runtime_cache_commit_name(commit: str) -> str:
    return f"runtime-{commit}"


def _compaction_rollback_name(commit: str) -> str:
    return f".runtime-{commit}.chromium-compaction-{uuid4().hex}"


def _compaction_temp_manifest_name(rollback_name: str) -> str:
    match = re.fullmatch(
        rf"\.runtime-{LEGACY_FALLBACK_RUNTIME_COMMIT}\.chromium-compaction-([0-9a-f]{{32}})",
        rollback_name,
    )
    if match is None:
        raise GuardError("runtime cache rollback name is invalid")
    return f".manifest.json.compact-{match.group(1)}"


def _compaction_record_base(
    *,
    run_id: int,
    attempt: int,
    operation_source_sha: str,
    cache_metadata: os.stat_result,
    manifest: Mapping[str, object],
    manifest_raw: bytes,
    manifest_sha256: str,
    old_tree_sha256: str,
    old_non_chromium_tree_sha256: str,
    chromium_metadata: os.stat_result,
    chromium_tree_sha256: str,
    chromium_allocated_bytes: int,
    chromium_inventory: list[dict[str, object]],
    chromium_inventory_sha256: str,
    rollback_name: str,
) -> dict[str, object]:
    return {
        "schema": 1,
        "event": LEGACY_COMPACTION_EVENT,
        "run_id": run_id,
        "attempt": attempt,
        "operation_source_sha": operation_source_sha,
        "source_commit": LEGACY_FALLBACK_RUNTIME_COMMIT,
        "cache_dev": cache_metadata.st_dev,
        "cache_ino": cache_metadata.st_ino,
        "old_tree_sha256": old_tree_sha256,
        "old_non_chromium_tree_sha256": old_non_chromium_tree_sha256,
        "old_manifest_sha256": manifest_sha256,
        "old_manifest": dict(manifest),
        "old_manifest_raw_b64": base64.b64encode(manifest_raw).decode("ascii"),
        "old_chromium_tree_sha256": chromium_tree_sha256,
        "old_chromium_entry_count": len(chromium_inventory),
        "old_chromium_inventory_sha256": chromium_inventory_sha256,
        "old_chromium_inventory": chromium_inventory,
        "old_chromium_dev": chromium_metadata.st_dev,
        "old_chromium_ino": chromium_metadata.st_ino,
        "old_chromium_allocated_bytes": chromium_allocated_bytes,
        "old_sandbox_sha256": CHROMIUM_SANDBOX_SHA256,
        "rollback_name": rollback_name,
        "phase": "intent",
    }


def _validate_compaction_record(
    record: Mapping[str, object],
    *,
    phase: str,
    run_id: int,
    attempt: int,
    operation_source_sha: str,
) -> dict[str, object]:
    common = {
        "schema",
        "event",
        "run_id",
        "attempt",
        "operation_source_sha",
        "source_commit",
        "cache_dev",
        "cache_ino",
        "old_tree_sha256",
        "old_non_chromium_tree_sha256",
        "old_manifest_sha256",
        "old_manifest",
        "old_manifest_raw_b64",
        "old_chromium_tree_sha256",
        "old_chromium_entry_count",
        "old_chromium_inventory_sha256",
        "old_chromium_dev",
        "old_chromium_ino",
        "old_chromium_allocated_bytes",
        "old_sandbox_sha256",
        "rollback_name",
        "phase",
    }
    fields = {
        "intent": common | {"old_chromium_inventory"},
        "validated": common | {"intent_sha256", "new_tree_sha256", "new_manifest_sha256"},
        "complete": common | {"intent_sha256", "new_tree_sha256", "new_manifest_sha256", "reclaimed_bytes", "result"},
    }
    payload = dict(record)
    if (
        phase not in fields
        or set(payload) != fields[phase]
        or payload.get("schema") != 1
        or payload.get("event") != LEGACY_COMPACTION_EVENT
        or payload.get("phase") != phase
        or payload.get("run_id") != run_id
        or payload.get("attempt") != attempt
        or payload.get("operation_source_sha") != operation_source_sha
        or payload.get("source_commit") != LEGACY_FALLBACK_RUNTIME_COMMIT
        or not isinstance(payload.get("old_manifest"), dict)
        or payload.get("old_sandbox_sha256") != CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("runtime cache compaction receipt binding is invalid")
    if phase == "intent":
        _validate_compaction_inventory(
            payload.get("old_chromium_inventory"),
            count=payload.get("old_chromium_entry_count"),
            digest=payload.get("old_chromium_inventory_sha256"),
        )
        if len(_encode_compaction_record(payload)) > MAX_RUNTIME_COMPACTION_INTENT_BYTES:
            raise GuardError("runtime cache compaction intent exceeds its bound")
    elif len(_encode_compaction_record(payload)) > MAX_RUNTIME_COMPACTION_RECORD_BYTES:
        raise GuardError("runtime cache compaction receipt exceeds its bound")
    elif (
        type(payload.get("old_chromium_entry_count")) is not int
        or int(payload["old_chromium_entry_count"]) < 1
        or int(payload["old_chromium_entry_count"]) > MAX_RUNTIME_COMPACTION_ENTRIES
        or not isinstance(payload.get("old_chromium_inventory_sha256"), str)
        or DIGEST_PATTERN.fullmatch(str(payload["old_chromium_inventory_sha256"])) is None
        or not isinstance(payload.get("intent_sha256"), str)
        or DIGEST_PATTERN.fullmatch(str(payload["intent_sha256"])) is None
    ):
        raise GuardError("runtime cache compaction inventory binding is invalid")
    if (
        not isinstance(payload.get("operation_source_sha"), str)
        or COMMIT_PATTERN.fullmatch(str(payload["operation_source_sha"])) is None
    ):
        raise GuardError("runtime cache compaction receipt source binding is invalid")
    for name in (
        "old_tree_sha256",
        "old_non_chromium_tree_sha256",
        "old_manifest_sha256",
        "old_chromium_tree_sha256",
    ):
        if not isinstance(payload.get(name), str) or DIGEST_PATTERN.fullmatch(str(payload[name])) is None:
            raise GuardError("runtime cache compaction receipt digest is invalid")
    integer_fields = (
        "cache_dev",
        "cache_ino",
        "old_chromium_dev",
        "old_chromium_ino",
        "old_chromium_allocated_bytes",
    )
    if any(type(payload.get(name)) is not int or int(payload[name]) <= 0 for name in integer_fields):
        raise GuardError("runtime cache compaction receipt identity is invalid")
    if re.fullmatch(
        rf"\.runtime-{LEGACY_FALLBACK_RUNTIME_COMMIT}\.chromium-compaction-[0-9a-f]{{32}}",
        str(payload.get("rollback_name")),
    ) is None:
        raise GuardError("runtime cache compaction rollback binding is invalid")
    old_manifest = payload["old_manifest"]
    if not isinstance(old_manifest, dict):
        raise GuardError("runtime cache compaction manifest binding is invalid")
    encoded_manifest = payload.get("old_manifest_raw_b64")
    if (
        not isinstance(encoded_manifest, str)
        or len(encoded_manifest) > ((MAX_JSON_BYTES + 2) // 3) * 4
    ):
        raise GuardError("runtime cache compaction manifest bytes exceed their bound")
    try:
        old_manifest_raw = base64.b64decode(encoded_manifest, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise GuardError("runtime cache compaction manifest bytes are invalid") from exc
    if (
        len(old_manifest_raw) > MAX_JSON_BYTES
        or base64.b64encode(old_manifest_raw).decode("ascii") != encoded_manifest
        or _canonical_cache_manifest(old_manifest_raw) != old_manifest
    ):
        raise GuardError("runtime cache compaction manifest bytes do not match")
    if (
        hashlib.sha256(old_manifest_raw).hexdigest() != payload["old_manifest_sha256"]
        or old_manifest.get("source_commit") != LEGACY_FALLBACK_RUNTIME_COMMIT
        or old_manifest.get("tree_sha256") != payload["old_tree_sha256"]
    ):
        raise GuardError("runtime cache compaction original manifest binding is invalid")
    if phase in {"validated", "complete"}:
        for name in ("new_tree_sha256", "new_manifest_sha256"):
            if not isinstance(payload.get(name), str) or DIGEST_PATTERN.fullmatch(str(payload[name])) is None:
                raise GuardError("runtime cache compaction validated digest is invalid")
    if phase == "complete":
        if (
            type(payload.get("reclaimed_bytes")) is not int
            or int(payload["reclaimed_bytes"]) < 0
            or payload.get("result") not in {"compacted", "restored"}
            or (
                payload.get("result") == "restored"
                and (
                    payload["reclaimed_bytes"] != 0
                    or payload["new_tree_sha256"] != payload["old_tree_sha256"]
                    or payload["new_manifest_sha256"] != payload["old_manifest_sha256"]
                )
            )
            or (
                payload.get("result") == "compacted"
                and payload["reclaimed_bytes"] != payload["old_chromium_allocated_bytes"]
            )
        ):
            raise GuardError("runtime cache compaction completion is invalid")
    return payload


def _encode_compaction_record(payload: Mapping[str, object]) -> bytes:
    return (json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _compact_validated_record(
    intent: Mapping[str, object], *, new_tree_sha256: str, new_manifest_sha256: str
) -> dict[str, object]:
    record = {key: value for key, value in intent.items() if key != "old_chromium_inventory"}
    record["intent_sha256"] = hashlib.sha256(_encode_compaction_record(intent)).hexdigest()
    record["new_tree_sha256"] = new_tree_sha256
    record["new_manifest_sha256"] = new_manifest_sha256
    record["phase"] = "validated"
    return record


def _assert_compaction_records_match(
    intent: Mapping[str, object], validated: Mapping[str, object]
) -> None:
    intent_hash = hashlib.sha256(_encode_compaction_record(intent)).hexdigest()
    if validated.get("intent_sha256") != intent_hash:
        raise GuardError("runtime cache recovery intent digest does not match")
    for key, value in intent.items():
        if key in {"old_chromium_inventory", "phase"}:
            continue
        if validated.get(key) != value:
            raise GuardError("runtime cache recovery receipts do not match")


def _compaction_snapshot(
    target: Path,
) -> tuple[
    dict[str, object], bytes, os.stat_result, os.stat_result, str, str, str, int,
    list[dict[str, object]], str,
]:
    cache_metadata = target.lstat()
    manifest, manifest_raw, _manifest_fingerprint = _read_cache_manifest(
        target / ".manifest.json"
    )
    if target != RUNNER_CACHE_ROOT / _runtime_cache_commit_name(
        LEGACY_FALLBACK_RUNTIME_COMMIT
    ):
        raise GuardError("legacy runtime cache path is not fixed")
    _validate_legacy_fallback_runtime_cache()
    chromium = target / "browsers/chromium-1228"
    chromium_metadata = chromium.lstat()
    _validate_cache_tree_permissions(
        chromium, sandbox_relative=Path("chrome-linux64/chrome_sandbox")
    )
    sandbox = chromium / "chrome-linux64/chrome_sandbox"
    if (
        sandbox.stat(follow_symlinks=False).st_size != CHROMIUM_SANDBOX_SIZE
        or _sha256_regular(sandbox, expected_uid=0, expected_mode=0o4755)
        != CHROMIUM_SANDBOX_SHA256
    ):
        raise GuardError("fallback Chromium sandbox helper is not pinned")
    inventory, inventory_sha256 = _inventory_runtime_tree(chromium)
    return (
        manifest,
        manifest_raw,
        cache_metadata,
        chromium_metadata,
        _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")})),
        _tree_digest(
            target,
            ignored_relatives=frozenset(
                {Path(".manifest.json"), Path("browsers/chromium-1228")}
            ),
        ),
        _tree_digest(chromium),
        _read_allocated_tree_bytes(chromium),
        inventory,
        inventory_sha256,
    )


def _copy_verified_sandbox(source: Path, destination: Path) -> None:
    try:
        metadata = source.lstat()
    except OSError as exc:
        raise GuardError("fallback Chromium sandbox helper is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o4755
        or metadata.st_size != CHROMIUM_SANDBOX_SIZE
    ):
        raise GuardError("fallback Chromium sandbox helper metadata is unsafe")
    source_fd = os.open(
        source,
        os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
    )
    destination_fd = -1
    try:
        if _fingerprint(os.fstat(source_fd)) != _fingerprint(metadata):
            raise GuardError("fallback Chromium sandbox helper changed while opening")
        destination_fd = os.open(
            destination,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        digest = hashlib.sha256()
        copied = 0
        while True:
            chunk = os.read(source_fd, 64 * 1024)
            if not chunk:
                break
            copied += len(chunk)
            if copied > CHROMIUM_SANDBOX_SIZE:
                raise GuardError("fallback Chromium sandbox helper exceeds its bound")
            digest.update(chunk)
            _write_all(destination_fd, chunk, failure="sandbox helper copy failed")
        if (
            copied != CHROMIUM_SANDBOX_SIZE
            or digest.hexdigest() != CHROMIUM_SANDBOX_SHA256
            or _fingerprint(os.fstat(source_fd)) != _fingerprint(metadata)
        ):
            raise GuardError("fallback Chromium sandbox helper changed while copying")
        os.fchown(destination_fd, 0, 0)
        os.fchmod(destination_fd, 0o4755)
        os.fsync(destination_fd)
    finally:
        os.close(source_fd)
        if destination_fd >= 0:
            os.close(destination_fd)


def _remove_compacted_chromium(target: Path) -> None:
    chromium = target / "browsers/chromium-1228"
    try:
        metadata = chromium.lstat()
    except FileNotFoundError:
        return
    cache_metadata = target.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_dev != cache_metadata.st_dev
        or stat.S_IMODE(metadata.st_mode) not in {0o555, 0o755}
    ):
        raise GuardError("partial compact Chromium subtree is unsafe")
    entries = {item.name for item in chromium.iterdir()}
    if entries - {"chrome-linux64", "INSTALLATION_COMPLETE"}:
        raise GuardError("partial compact Chromium subtree has unexpected entries")
    complete = chromium / "INSTALLATION_COMPLETE"
    if complete.exists() or complete.is_symlink():
        complete_metadata = complete.lstat()
        if (
            stat.S_ISLNK(complete_metadata.st_mode)
            or not stat.S_ISREG(complete_metadata.st_mode)
            or complete_metadata.st_uid != 0
            or complete_metadata.st_gid != 0
            or complete_metadata.st_nlink != 1
            or complete_metadata.st_size != 0
            or stat.S_IMODE(complete_metadata.st_mode) != 0o444
        ):
            raise GuardError("partial compact Chromium marker is unsafe")
    linux = chromium / "chrome-linux64"
    if linux.exists() or linux.is_symlink():
        linux_metadata = linux.lstat()
        if (
            not stat.S_ISDIR(linux_metadata.st_mode)
            or linux_metadata.st_uid != 0
            or linux_metadata.st_gid != 0
            or linux_metadata.st_dev != metadata.st_dev
            or stat.S_IMODE(linux_metadata.st_mode) not in {0o555, 0o755}
            or {item.name for item in linux.iterdir()} - {"chrome_sandbox"}
        ):
            raise GuardError("partial compact Chromium subtree is unsafe")
        sandbox = linux / "chrome_sandbox"
        if sandbox.exists() or sandbox.is_symlink():
            sandbox_metadata = sandbox.lstat()
            if (
                stat.S_ISLNK(sandbox_metadata.st_mode)
                or not stat.S_ISREG(sandbox_metadata.st_mode)
                or sandbox_metadata.st_uid != 0
                or sandbox_metadata.st_gid != 0
                or sandbox_metadata.st_dev != metadata.st_dev
                or sandbox_metadata.st_nlink != 1
                or sandbox_metadata.st_size != CHROMIUM_SANDBOX_SIZE
                or stat.S_IMODE(sandbox_metadata.st_mode) != 0o4755
                or _sha256_regular(
                    sandbox, expected_uid=0, expected_mode=0o4755
                ) != CHROMIUM_SANDBOX_SHA256
            ):
                raise GuardError("partial compact Chromium sandbox is unsafe")
    if complete.exists() or complete.is_symlink():
        complete_metadata = complete.lstat()
        if (
            stat.S_ISLNK(complete_metadata.st_mode)
            or not stat.S_ISREG(complete_metadata.st_mode)
            or complete_metadata.st_uid != 0
            or complete_metadata.st_gid != 0
            or complete_metadata.st_dev != metadata.st_dev
            or complete_metadata.st_nlink != 1
            or complete_metadata.st_size != 0
            or stat.S_IMODE(complete_metadata.st_mode) != 0o444
        ):
            raise GuardError("partial compact Chromium marker is unsafe")
    for candidate in (complete, linux / "chrome_sandbox", linux, chromium):
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        if candidate.is_dir() and not candidate.is_symlink():
            candidate.rmdir()
        else:
            candidate.unlink()
    _sync_directory(chromium.parent)


def _restore_legacy_runtime_from_intent(
    target: Path, record: Mapping[str, object]
) -> None:
    try:
        cache_metadata = target.lstat()
    except OSError as exc:
        raise GuardError("runtime cache recovery target is unavailable") from exc
    if (
        stat.S_ISLNK(cache_metadata.st_mode)
        or not stat.S_ISDIR(cache_metadata.st_mode)
        or cache_metadata.st_uid != 0
        or cache_metadata.st_gid != 0
        or stat.S_IMODE(cache_metadata.st_mode) != 0o555
        or (cache_metadata.st_dev, cache_metadata.st_ino)
        != (record["cache_dev"], record["cache_ino"])
    ):
        raise GuardError("runtime cache recovery target identity changed")
    rollback = RUNNER_CACHE_ROOT / str(record["rollback_name"])
    old_manifest = dict(record["old_manifest"])
    encoded_manifest = record.get("old_manifest_raw_b64")
    if (
        not isinstance(encoded_manifest, str)
        or len(encoded_manifest) > ((MAX_JSON_BYTES + 2) // 3) * 4
    ):
        raise GuardError("runtime cache rollback manifest bytes are unavailable")
    try:
        old_manifest_raw = base64.b64decode(encoded_manifest, validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise GuardError("runtime cache rollback manifest bytes are invalid") from exc
    if (
        len(old_manifest_raw) > MAX_JSON_BYTES
        or base64.b64encode(old_manifest_raw).decode("ascii") != encoded_manifest
        or _canonical_cache_manifest(old_manifest_raw) != old_manifest
        or hashlib.sha256(old_manifest_raw).hexdigest() != record["old_manifest_sha256"]
    ):
        raise GuardError("runtime cache rollback manifest is not bound")
    temporary = target / _compaction_temp_manifest_name(str(record["rollback_name"]))
    expected_non_chromium = str(record["old_non_chromium_tree_sha256"])
    non_chromium_digest = _tree_digest(
        target,
        ignored_relatives=frozenset(
            {Path(".manifest.json"), Path("browsers/chromium-1228")}
        ),
    )
    if non_chromium_digest != expected_non_chromium:
        raise GuardError("runtime cache non-Chromium contents changed during compaction")
    manifest_path = target / ".manifest.json"
    if not (rollback.exists() or rollback.is_symlink()):
        if not target.exists() or target.is_symlink():
            raise GuardError("runtime cache original tree is unavailable")
        current_manifest, current_raw, _ = _read_cache_manifest(manifest_path)
        if (
            current_manifest != old_manifest
            or current_raw != old_manifest_raw
            or _tree_digest(
                target, ignored_relatives=frozenset({Path(".manifest.json")})
            ) != record["old_tree_sha256"]
        ):
            raise GuardError("runtime cache changed without a rollback subtree")
        if temporary.exists() or temporary.is_symlink():
            if _read_regular_compaction_manifest(temporary) != old_manifest_raw:
                raise GuardError("runtime cache temporary manifest is unexpected")
            temporary.unlink()
            _sync_directory(target)
        return

    inventory = _validate_compaction_inventory(
        record.get("old_chromium_inventory"),
        count=record.get("old_chromium_entry_count"),
        digest=record.get("old_chromium_inventory_sha256"),
    )
    rollback_metadata = rollback.lstat()
    if (
        stat.S_ISLNK(rollback_metadata.st_mode)
        or not stat.S_ISDIR(rollback_metadata.st_mode)
        or rollback_metadata.st_dev != cache_metadata.st_dev
        or (rollback_metadata.st_dev, rollback_metadata.st_ino)
        != (record["old_chromium_dev"], record["old_chromium_ino"])
        or _tree_digest(rollback) != record["old_chromium_tree_sha256"]
    ):
        raise GuardError("runtime cache rollback subtree changed")
    _validate_inventory_survivors(rollback, inventory, allow_missing=False)
    _validate_cache_tree_permissions(
        rollback, sandbox_relative=Path("chrome-linux64/chrome_sandbox")
    )

    compacted_manifest_raw: bytes | None = None
    if temporary.exists() or temporary.is_symlink():
        temp_raw = _read_regular_compaction_manifest(temporary)
        temp_payload = _canonical_cache_manifest(temp_raw)
        if temp_payload == old_manifest:
            pass
        elif (
            _cache_manifest_payload(
                old_manifest,
                tree_sha256=str(temp_payload.get("tree_sha256")),
            )
            == temp_payload
            and _tree_digest(
                target, ignored_relatives=frozenset({Path(".manifest.json")})
            ) == temp_payload["tree_sha256"]
        ):
            compacted_manifest_raw = temp_raw
        else:
            raise GuardError("runtime cache temporary manifest is unexpected")

    current_manifest, current_raw, _ = _read_cache_manifest(manifest_path)
    compacted_manifest: dict[str, object] | None = None
    if current_raw == old_manifest_raw:
        # A compact manifest may exist only as the exact atomic-write temporary;
        # the durable manifest is still old and recovery will discard that temp.
        pass
    else:
        if compacted_manifest_raw is not None:
            raise GuardError("runtime cache compaction manifest transition is inconsistent")
        if (
            current_manifest.get("source_commit") != LEGACY_FALLBACK_RUNTIME_COMMIT
            or current_manifest.get("node_archive_sha256") != old_manifest["node_archive_sha256"]
            or current_manifest.get("package_lock_sha256") != old_manifest["package_lock_sha256"]
            or current_manifest.get("playwright_browsers_sha256") != old_manifest["playwright_browsers_sha256"]
            or current_manifest.get("tree_sha256")
            != _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")}))
        ):
            raise GuardError("runtime cache manifest cannot be rolled back")
        compacted_manifest = current_manifest
    chromium = target / "browsers/chromium-1228"
    if chromium.exists() or chromium.is_symlink():
        _remove_compacted_chromium(target)
    if compacted_manifest is not None:
        if temporary.exists() or temporary.is_symlink():
            temporary.unlink()
            _sync_directory(target)
        _atomic_replace_cache_manifest(
            target,
            old_manifest,
            temporary_name=_compaction_temp_manifest_name(str(record["rollback_name"])),
        )
    elif temporary.exists() or temporary.is_symlink():
        temporary.unlink()
        _sync_directory(target)
    if chromium.exists() or chromium.is_symlink():
        raise GuardError("runtime cache compact subtree could not be removed")
    os.rename(rollback, chromium)
    _sync_directory(rollback.parent)
    _sync_directory(chromium.parent)
    _validate_legacy_fallback_runtime_cache()
    if _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")})) != record["old_tree_sha256"]:
        raise GuardError("runtime cache original tree was not restored")


def _read_regular_compaction_manifest(path: Path) -> bytes:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise GuardError("runtime cache temporary manifest is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink != 1
        or stat.S_IMODE(metadata.st_mode) != 0o444
        or metadata.st_size > MAX_JSON_BYTES
    ):
        raise GuardError("runtime cache temporary manifest metadata is unsafe")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(descriptor)
        if _fingerprint(opened) != _fingerprint(metadata):
            raise GuardError("runtime cache temporary manifest changed")
        data = os.read(descriptor, MAX_JSON_BYTES + 1)
        if len(data) > MAX_JSON_BYTES or _fingerprint(os.fstat(descriptor)) != _fingerprint(opened):
            raise GuardError("runtime cache temporary manifest changed")
        _canonical_cache_manifest(data)
        return data
    finally:
        os.close(descriptor)


def compact_legacy_runtime_cache(
    *,
    run_id: int,
    attempt: int,
    operation_source_sha: str,
    write_intent: Callable[[Mapping[str, object]], None],
    write_validated: Callable[[Mapping[str, object]], None],
    write_completion: Callable[[Mapping[str, object]], None],
    probe_runtime: Callable[[Path], None],
) -> Mapping[str, object]:
    """Atomically replace only the unused full Chromium payload in fixed 4a cache.

    The caller must hold the canonical release, retained, source/build and live-QA
    locks. Receipts are durable caller-owned root-private records.
    """

    if (
        os.geteuid() != 0
        or type(run_id) is not int
        or run_id <= 0
        or type(attempt) is not int
        or attempt <= 0
        or COMMIT_PATTERN.fullmatch(operation_source_sha) is None
    ):
        raise GuardError("runtime cache compaction operation binding is invalid")
    target = RUNNER_CACHE_ROOT / _runtime_cache_commit_name(LEGACY_FALLBACK_RUNTIME_COMMIT)
    _validate_runtime_cache_root(RUNNER_CACHE_ROOT)
    root_metadata = RUNNER_CACHE_ROOT.lstat()
    if root_metadata.st_uid != 0 or root_metadata.st_gid != 0:
        raise GuardError("runtime cache root identity is unsafe")
    stale_rollbacks = tuple(
        RUNNER_CACHE_ROOT.glob(
            f".runtime-{LEGACY_FALLBACK_RUNTIME_COMMIT}.chromium-compaction-*"
        )
    )
    if stale_rollbacks:
        raise GuardError("runtime cache has an unresolved compaction rollback")
    rollback_name = _compaction_rollback_name(LEGACY_FALLBACK_RUNTIME_COMMIT)
    if os.path.lexists(RUNNER_CACHE_ROOT / rollback_name):
        raise GuardError("runtime cache compaction rollback name is occupied")
    (
        old_manifest,
        old_manifest_raw,
        cache_metadata,
        chromium_metadata,
        old_tree_sha256,
        old_non_chromium_tree_sha256,
        old_chromium_tree_sha256,
        old_chromium_allocated_bytes,
        old_chromium_inventory,
        old_chromium_inventory_sha256,
    ) = _compaction_snapshot(target)
    record = _compaction_record_base(
        run_id=run_id,
        attempt=attempt,
        operation_source_sha=operation_source_sha,
        cache_metadata=cache_metadata,
        manifest=old_manifest,
        manifest_raw=old_manifest_raw,
        manifest_sha256=hashlib.sha256(old_manifest_raw).hexdigest(),
        old_tree_sha256=old_tree_sha256,
        old_non_chromium_tree_sha256=old_non_chromium_tree_sha256,
        chromium_metadata=chromium_metadata,
        chromium_tree_sha256=old_chromium_tree_sha256,
        chromium_allocated_bytes=old_chromium_allocated_bytes,
        chromium_inventory=old_chromium_inventory,
        chromium_inventory_sha256=old_chromium_inventory_sha256,
        rollback_name=rollback_name,
    )
    assert_liveqa_idle()
    write_intent(dict(record))
    validated_attempted = False
    rollback = RUNNER_CACHE_ROOT / rollback_name
    target_chromium = target / "browsers/chromium-1228"
    temporary_name = _compaction_temp_manifest_name(rollback_name)
    try:
        if (
            _compaction_snapshot(target)[4:] != (
                old_tree_sha256,
                old_non_chromium_tree_sha256,
                old_chromium_tree_sha256,
                old_chromium_allocated_bytes,
                old_chromium_inventory,
                old_chromium_inventory_sha256,
            )
            or _fingerprint(target.lstat()) != _fingerprint(cache_metadata)
            or _fingerprint(target_chromium.lstat()) != _fingerprint(chromium_metadata)
        ):
            raise GuardError("runtime cache changed after compaction intent")
        assert_liveqa_idle()
        os.rename(target_chromium, rollback)
        _sync_directory(target / "browsers")
        _sync_directory(RUNNER_CACHE_ROOT)
        reduced = target_chromium
        (reduced / "chrome-linux64").mkdir(parents=True, mode=0o755)
        source_sandbox = rollback / "chrome-linux64/chrome_sandbox"
        _copy_verified_sandbox(source_sandbox, reduced / "chrome-linux64/chrome_sandbox")
        marker_fd = os.open(
            reduced / "INSTALLATION_COMPLETE",
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o444,
        )
        try:
            os.fchmod(marker_fd, 0o444)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)
        _normalize_cache_tree(reduced, sandbox=reduced / "chrome-linux64/chrome_sandbox")
        new_tree_sha256 = _tree_digest(
            target, ignored_relatives=frozenset({Path(".manifest.json")})
        )
        new_manifest = _cache_manifest_payload(old_manifest, tree_sha256=new_tree_sha256)
        manifest_raw = _atomic_replace_cache_manifest(
            target, new_manifest, temporary_name=temporary_name
        )
        _validate_legacy_fallback_runtime_cache()
        if _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")})) != new_tree_sha256:
            raise GuardError("compacted runtime cache changed after validation")
        assert_liveqa_idle()
        probe_runtime(target)
        assert_liveqa_idle()
        validated = _compact_validated_record(
            record,
            new_tree_sha256=new_tree_sha256,
            new_manifest_sha256=hashlib.sha256(manifest_raw).hexdigest(),
        )
        validated_attempted = True
        write_validated(validated)
        _finish_legacy_runtime_compaction(
            target,
            record,
            validated,
            write_completion=write_completion,
            probe_runtime=probe_runtime,
        )
        return {
            **validated,
            "reclaimed_bytes": old_chromium_allocated_bytes,
            "result": "compacted",
            "phase": "complete",
        }
    except BaseException:
        if not validated_attempted:
            try:
                assert_liveqa_idle()
                _restore_legacy_runtime_from_intent(target, record)
                restored = {
                    **_compact_validated_record(
                        record,
                        new_tree_sha256=old_tree_sha256,
                        new_manifest_sha256=hashlib.sha256(old_manifest_raw).hexdigest(),
                    ),
                    "reclaimed_bytes": 0,
                    "result": "restored",
                    "phase": "complete",
                }
                write_completion(restored)
            except BaseException as rollback_exc:
                raise GuardError("runtime cache compaction failed with rollback incomplete") from rollback_exc
        raise


def _finish_legacy_runtime_compaction(
    target: Path,
    intent: Mapping[str, object],
    validated: Mapping[str, object],
    *,
    write_completion: Callable[[Mapping[str, object]], None],
    probe_runtime: Callable[[Path], None],
) -> None:
    rollback = RUNNER_CACHE_ROOT / str(validated["rollback_name"])
    manifest, raw, _ = _read_cache_manifest(target / ".manifest.json")
    expected_manifest = _cache_manifest_payload(
        dict(validated["old_manifest"]),
        tree_sha256=str(validated["new_tree_sha256"]),
    )
    if (
        hashlib.sha256(raw).hexdigest() != validated["new_manifest_sha256"]
        or manifest != expected_manifest
        or _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")}))
        != validated["new_tree_sha256"]
    ):
        raise GuardError("validated runtime cache no longer matches its receipt")
    _validate_legacy_fallback_runtime_cache()
    assert_liveqa_idle()
    probe_runtime(target)
    assert_liveqa_idle()
    if rollback.exists() or rollback.is_symlink():
        inventory = _validate_compaction_inventory(
            intent.get("old_chromium_inventory"),
            count=intent.get("old_chromium_entry_count"),
            digest=intent.get("old_chromium_inventory_sha256"),
        )
        root_entry = inventory[0]
        rollback_metadata = rollback.lstat()
        if (
            stat.S_ISLNK(rollback_metadata.st_mode)
            or not stat.S_ISDIR(rollback_metadata.st_mode)
            or (rollback_metadata.st_dev, rollback_metadata.st_ino)
            != (root_entry["dev"], root_entry["ino"])
        ):
            raise GuardError("validated runtime rollback subtree changed")
        assert_liveqa_idle()
        _delete_inventory_tree(rollback, inventory)
        if rollback.exists() or rollback.is_symlink():
            raise GuardError("validated runtime rollback cleanup is incomplete")
        _sync_directory(RUNNER_CACHE_ROOT)
    completion = {
        **dict(validated),
        "reclaimed_bytes": int(validated["old_chromium_allocated_bytes"]),
        "result": "compacted",
        "phase": "complete",
    }
    write_completion(completion)


def recover_legacy_runtime_cache(
    intent_record: Mapping[str, object],
    validated_record: Mapping[str, object] | None,
    *,
    run_id: int,
    attempt: int,
    operation_source_sha: str,
    write_completion: Callable[[Mapping[str, object]], None],
    probe_runtime: Callable[[Path], None],
) -> Mapping[str, object]:
    """Resume or roll back only the fixed 4a cache transaction from receipts."""

    intent = _validate_compaction_record(
        intent_record,
        phase="intent",
        run_id=run_id,
        attempt=attempt,
        operation_source_sha=operation_source_sha,
    )
    validated = (
        None
        if validated_record is None
        else _validate_compaction_record(
            validated_record,
            phase="validated",
            run_id=run_id,
            attempt=attempt,
            operation_source_sha=operation_source_sha,
        )
    )
    if validated is not None:
        _assert_compaction_records_match(intent, validated)
    target = RUNNER_CACHE_ROOT / _runtime_cache_commit_name(LEGACY_FALLBACK_RUNTIME_COMMIT)
    cache_metadata = target.lstat()
    if (cache_metadata.st_dev, cache_metadata.st_ino) != (
        intent["cache_dev"], intent["cache_ino"]
    ):
        raise GuardError("runtime cache recovery target changed")
    assert_liveqa_idle()
    if validated is None:
        _restore_legacy_runtime_from_intent(target, intent)
        _validate_legacy_fallback_runtime_cache()
        if _tree_digest(target, ignored_relatives=frozenset({Path(".manifest.json")})) != intent["old_tree_sha256"]:
            raise GuardError("runtime cache recovery did not restore original tree")
        probe_runtime(target)
        assert_liveqa_idle()
        completion = {
            **_compact_validated_record(
                intent,
                new_tree_sha256=str(intent["old_tree_sha256"]),
                new_manifest_sha256=str(intent["old_manifest_sha256"]),
            ),
            "reclaimed_bytes": 0,
            "result": "restored",
            "phase": "complete",
        }
        write_completion(completion)
        return completion
    _assert_compaction_records_match(intent, validated)
    _finish_legacy_runtime_compaction(
        target,
        intent,
        validated,
        write_completion=write_completion,
        probe_runtime=probe_runtime,
    )
    return {
        **dict(validated),
        "reclaimed_bytes": int(validated["old_chromium_allocated_bytes"]),
        "result": "compacted",
        "phase": "complete",
    }


def _validate_runtime_cache_root(root: Path) -> None:
    try:
        metadata = root.lstat()
        resolved = root.resolve(strict=True)
    except OSError as exc:
        raise GuardError("live QA runtime cache root is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink < 2
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o755
        or resolved != root
    ):
        raise GuardError("live QA runtime cache root metadata is unsafe")


def _validate_runtime_retention_entry(
    path: Path, *, root: Path
) -> RuntimeCacheEntry:
    match = RUNTIME_NAME_PATTERN.fullmatch(path.name)
    if path.parent != root or match is None:
        raise GuardError("runtime cache retention target name is unsafe")
    commit = match.group(1)
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("runtime cache retention target is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_nlink < 2
        or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o555
        or metadata.st_dev != root.lstat().st_dev
        or resolved != path
    ):
        raise GuardError("runtime cache retention target metadata is unsafe")
    _validate_cache_tree_permissions(
        path,
        sandbox_relative=CHROMIUM_SANDBOX_RELATIVE,
    )
    manifest_path = path / ".manifest.json"
    try:
        manifest_metadata = manifest_path.lstat()
    except OSError as exc:
        raise GuardError("runtime cache retention manifest is unavailable") from exc
    if (
        stat.S_ISLNK(manifest_metadata.st_mode)
        or not stat.S_ISREG(manifest_metadata.st_mode)
        or manifest_metadata.st_nlink != 1
        or manifest_metadata.st_uid != 0
        or manifest_metadata.st_gid != 0
        or stat.S_IMODE(manifest_metadata.st_mode) != 0o444
    ):
        raise GuardError("runtime cache retention manifest metadata is unsafe")
    manifest = _read_private_json(manifest_path, expected_uid=0, mode=0o444)
    digest_fields = {
        "tree_sha256",
        "node_archive_sha256",
        "package_lock_sha256",
        "playwright_browsers_sha256",
    }
    if (
        set(manifest) != {"version", "source_commit", *digest_fields}
        or manifest.get("version") != 1
        or manifest.get("source_commit") != commit
        or any(
            not isinstance(manifest.get(name), str)
            or DIGEST_PATTERN.fullmatch(str(manifest[name])) is None
            for name in digest_fields
        )
    ):
        raise GuardError("runtime cache retention manifest is invalid")
    return RuntimeCacheEntry(
        path=path,
        commit=commit,
        modified_at_ns=metadata.st_mtime_ns,
        fingerprint=_fingerprint(metadata),
    )


def _relative_link_stays_within(root: Path, target: Path, link: str) -> bool:
    if Path(link).is_absolute():
        return False
    depth = 0
    relative_parent = target.parent.relative_to(root)
    for part in (*relative_parent.parts, *PurePosixPath(link).parts):
        if part in {"", "."}:
            continue
        if part == "..":
            if depth == 0:
                return False
            depth -= 1
        else:
            depth += 1
    return True


def _validate_runtime_tombstone(
    path: Path, *, root: Path
) -> RuntimeCacheTombstone:
    match = RUNTIME_TOMBSTONE_NAME_PATTERN.fullmatch(path.name)
    if path.parent != root or match is None:
        raise GuardError("runtime cache tombstone name is unsafe")
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise GuardError("runtime cache tombstone is unavailable") from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0
        or metadata.st_gid != 0
        or metadata.st_nlink < 2
        or stat.S_IMODE(metadata.st_mode) not in {0o555, 0o700}
        or metadata.st_dev != root.lstat().st_dev
        or resolved != path
    ):
        raise GuardError("runtime cache tombstone metadata is unsafe")
    for target in _walk_nofollow(path):
        target_metadata = target.lstat()
        if (
            target_metadata.st_uid != 0
            or target_metadata.st_gid != 0
            or target_metadata.st_dev != metadata.st_dev
        ):
            raise GuardError("runtime cache tombstone has unsafe ownership")
        if stat.S_ISLNK(target_metadata.st_mode):
            try:
                link = os.readlink(target)
            except OSError as exc:
                raise GuardError("runtime cache tombstone symlink is unsafe") from exc
            if not _relative_link_stays_within(path, target, link):
                raise GuardError("runtime cache tombstone symlink is unsafe")
        elif stat.S_ISDIR(target_metadata.st_mode):
            if target_metadata.st_nlink < 2 or stat.S_IMODE(target_metadata.st_mode) not in {0o555, 0o700}:
                raise GuardError("runtime cache tombstone directory mode is unsafe")
        elif stat.S_ISREG(target_metadata.st_mode):
            relative = target.relative_to(path)
            allowed_modes = {0o444, 0o555}
            if relative == CHROMIUM_SANDBOX_RELATIVE:
                allowed_modes.add(0o4755)
            elif target_metadata.st_mode & (stat.S_ISUID | stat.S_ISGID):
                raise GuardError("runtime cache tombstone has an unexpected set-id file")
            if target.name == "chrome_sandbox" and relative != CHROMIUM_SANDBOX_RELATIVE:
                raise GuardError("runtime cache tombstone has an unexpected sandbox")
            if (
                target_metadata.st_nlink != 1
                or stat.S_IMODE(target_metadata.st_mode) not in allowed_modes
            ):
                raise GuardError("runtime cache tombstone file metadata is unsafe")
        else:
            raise GuardError("runtime cache tombstone contains a special file")
    return RuntimeCacheTombstone(
        path=path,
        commit=match.group(1),
        fingerprint=_fingerprint(metadata),
    )


def build_runtime_cache_retention_plan(
    root: Path,
    *,
    protected_commits: frozenset[str],
    keep: int,
) -> RuntimeCacheRetentionPlan:
    if keep < 1 or keep > 100:
        raise GuardError("runtime cache keep must be between 1 and 100")
    if any(COMMIT_PATTERN.fullmatch(commit) is None for commit in protected_commits):
        raise GuardError("protected runtime cache commit is invalid")
    if not os.path.lexists(root):
        return RuntimeCacheRetentionPlan((), (), (), ())
    _validate_runtime_cache_root(root)
    tombstones = tuple(
        _validate_runtime_tombstone(path, root=root)
        for path in sorted(root.iterdir(), key=lambda item: item.name)
        if RUNTIME_TOMBSTONE_NAME_PATTERN.fullmatch(path.name)
    )
    entries = tuple(
        _validate_runtime_retention_entry(path, root=root)
        for path in sorted(root.iterdir(), key=lambda item: item.name)
        if RUNTIME_NAME_PATTERN.fullmatch(path.name)
    )
    protected = tuple(entry for entry in entries if entry.commit in protected_commits)
    unprotected = sorted(
        (entry for entry in entries if entry.commit not in protected_commits),
        key=lambda entry: (-entry.modified_at_ns, entry.path.name),
    )
    retained = tuple(unprotected[:keep])
    candidates = tuple(unprotected[keep:])
    return RuntimeCacheRetentionPlan(protected, retained, candidates, tombstones)


def _make_runtime_tree_removable(path: Path) -> None:
    for target in reversed([path, *_walk_nofollow(path)]):
        metadata = target.lstat()
        if stat.S_ISDIR(metadata.st_mode):
            os.chmod(target, 0o700, follow_symlinks=False)


def _remove_runtime_tombstone(
    tombstone: RuntimeCacheTombstone, *, root: Path
) -> None:
    current = _validate_runtime_tombstone(tombstone.path, root=root)
    if current.fingerprint != tombstone.fingerprint or current.commit != tombstone.commit:
        raise GuardError("runtime cache tombstone changed after planning")
    _make_runtime_tree_removable(tombstone.path)
    shutil.rmtree(tombstone.path)
    _sync_directory(root)


def apply_runtime_cache_retention_plan(
    plan: RuntimeCacheRetentionPlan, *, root: Path
) -> None:
    _validate_runtime_cache_root(root)
    protected_paths = {entry.path for entry in (*plan.protected, *plan.retained)}
    for tombstone in plan.tombstones:
        _remove_runtime_tombstone(tombstone, root=root)
    for entry in plan.candidates:
        if entry.path in protected_paths:
            raise GuardError("runtime cache retention plan overlaps protected entries")
        current = _validate_runtime_retention_entry(entry.path, root=root)
        if current.fingerprint != entry.fingerprint or current.commit != entry.commit:
            raise GuardError("runtime cache retention target changed after planning")
        tombstone_path = root / f".{entry.path.name}.pruning-{uuid4().hex}"
        if os.path.lexists(tombstone_path):
            raise GuardError("runtime cache tombstone already exists")
        os.rename(entry.path, tombstone_path)
        _sync_directory(root)
        tombstone = _validate_runtime_tombstone(tombstone_path, root=root)
        _remove_runtime_tombstone(tombstone, root=root)


def prune_runtime_cache_release_lock_held(
    *,
    apply: bool,
    keep: int,
    root: Path = RUNNER_CACHE_ROOT,
    app_dir: Path = APP_DIR,
) -> RuntimeCacheRetentionPlan:
    """Prune while the caller holds the platform release-operation lock."""

    if keep < 1 or keep > 100:
        raise GuardError("runtime cache keep must be between 1 and 100")
    if not os.path.lexists(root):
        return RuntimeCacheRetentionPlan((), (), (), ())
    descriptor = _open_machine_lock()
    try:
        assert_liveqa_idle()
        protected_commits = _protected_release_commits(app_dir)
        plan = build_runtime_cache_retention_plan(
            root,
            protected_commits=protected_commits,
            keep=keep,
        )
        if apply and (plan.candidates or plan.tombstones):
            assert_liveqa_idle()
            if _protected_release_commits(app_dir) != protected_commits:
                raise GuardError("release pointers changed during runtime cache retention")
            apply_runtime_cache_retention_plan(plan, root=root)
        return plan
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def prune_runtime_cache(
    *,
    apply: bool,
    keep: int,
    root: Path = RUNNER_CACHE_ROOT,
    app_dir: Path = APP_DIR,
) -> RuntimeCacheRetentionPlan:
    # Global lock order: release operation, then live-QA machine lock.
    with _release_operation_lock(app_dir):
        return prune_runtime_cache_release_lock_held(
            apply=apply,
            keep=keep,
            root=root,
            app_dir=app_dir,
        )


def _print_runtime_cache_retention_plan(
    plan: RuntimeCacheRetentionPlan, *, apply: bool
) -> None:
    mode = "apply" if apply else "dry-run"
    print(
        f"Live QA runtime cache retention ({mode}): "
        f"protected={len(plan.protected)}, retained={len(plan.retained)}, "
        f"delete={len(plan.candidates)}, "
        f"reclaim_tombstones={len(plan.tombstones)}"
    )
    for tombstone in plan.tombstones:
        print(f"reclaim tombstone: {tombstone.path}")
    for entry in plan.candidates:
        print(f"delete: {entry.path}")


def prepare_build_node() -> Path:
    _ensure_root_directory(BUILD_NODE_ROOT, 0o755)
    target = BUILD_NODE_ROOT / f"node-v{NODE_VERSION}"
    manifest_path = target / ".manifest.json"
    if target.exists() or target.is_symlink():
        metadata = target.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o555
        ):
            raise GuardError("existing pinned build Node runtime is unsafe")
        manifest = _read_private_json(manifest_path, expected_uid=0, mode=0o444)
        if (
            set(manifest) != {"version", "node_archive_sha256", "tree_sha256"}
            or manifest.get("version") != 1
            or manifest.get("node_archive_sha256") != NODE_ARCHIVE_SHA256
        ):
            raise GuardError("pinned build Node manifest is invalid")
        expected = manifest.get("tree_sha256")
        if not isinstance(expected, str) or expected != _tree_digest(
            target,
            ignored_relatives=frozenset({Path(".manifest.json")}),
        ):
            raise GuardError("pinned build Node content drifted")
        _validate_cache_tree_permissions(target)
        return target
    stage = BUILD_NODE_ROOT / f".node-v{NODE_VERSION}.building-{uuid4().hex}"
    try:
        stage.mkdir(mode=0o700)
        _download_node_runtime(stage)
        node_home = stage / "node"
        _normalize_cache_tree(node_home)
        tree_digest = _tree_digest(node_home)
        # Temporarily writable only by root while the manifest is published.
        os.chmod(node_home, 0o755)  # nosec B103
        _write_immutable_manifest(
            node_home / ".manifest.json",
            {
                "version": 1,
                "node_archive_sha256": NODE_ARCHIVE_SHA256,
                "tree_sha256": tree_digest,
            },
            failure="pinned build Node manifest could not be written",
        )
        # Published runtime directories are immutable but readable/executable.
        os.chmod(node_home, 0o555)  # nosec B103
        os.rename(node_home, target)
        stage.rmdir()
        parent_fd = os.open(
            BUILD_NODE_ROOT, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        )
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        _validate_cache_tree_permissions(target)
    except BaseException:
        if stage.exists() and stage.is_dir() and not stage.is_symlink():
            for item in _walk_nofollow(stage):
                try:
                    if item.is_dir() and not item.is_symlink():
                        os.chmod(item, 0o700)
                    elif not item.is_symlink():
                        os.chmod(item, 0o600)
                except OSError:
                    pass
            shutil.rmtree(stage)
        raise
    return target


def _qa_child_failure_kind(
    stdout_prefix: bytes, stderr_prefix: bytes, *, child_exit: int
) -> str:
    if child_exit == 0:
        return "none"
    combined = (stdout_prefix + b"\n" + stderr_prefix).lower()
    if b"cannot find module" in combined or b"module_not_found" in combined:
        return "node_module_missing"
    if b"executable doesn't exist" in combined or b"executable does not exist" in combined:
        return "browser_executable_missing"
    if b"unknown option" in combined or b"unknown argument" in combined:
        return "playwright_cli_usage"
    if b"browsertype.launch:" in combined or b"browser launch failed" in combined:
        return "browser_launch_error"
    if child_exit == 124:
        return "child_timeout"
    return "unclassified"


def _terminate_qa_child_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.terminate()
        except OSError:
            pass
    try:
        process.wait(timeout=2.0)
        return
    except (subprocess.TimeoutExpired, ChildProcessError):
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=2.0)
    except (subprocess.TimeoutExpired, ChildProcessError):
        pass


def _stop_timed_out_qa_browser_unit() -> bool:
    """Stop and verify only the fixed browser unit after its client times out."""

    try:
        stopped = subprocess.run(  # nosec B603
            ["/usr/bin/systemctl", "--no-ask-password", "stop", LIVE_QA_SYSTEMD_UNIT],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C", "PATH": SAFE_PATH},
            close_fds=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if stopped.returncode != 0:
        return False

    deadline = time.monotonic() + 5.0
    while _liveqa_cgroup_process_ids() and time.monotonic() < deadline:
        time.sleep(0.05)
    if _liveqa_cgroup_process_ids():
        try:
            _kill_liveqa_cgroup(timeout=2.0)
        except GuardError:
            return False
    if _liveqa_cgroup_process_ids():
        return False
    if _liveqa_process_ids():
        return False

    try:
        state = subprocess.run(  # nosec B603
            [
                "/usr/bin/systemctl",
                "show",
                "--no-pager",
                "--property=LoadState",
                "--property=ActiveState",
                LIVE_QA_SYSTEMD_UNIT,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"LANG": "C", "PATH": SAFE_PATH},
            close_fds=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if len(state.stdout) > 256:
        return False
    rows = state.stdout.decode("ascii", errors="ignore").splitlines()
    if state.returncode == 0 and rows == ["LoadState=loaded", "ActiveState=inactive"]:
        return True
    if (
        state.returncode == 0
        and rows == ["LoadState=not-found", "ActiveState=inactive"]
        and not _liveqa_cgroup_process_ids()
        and not _liveqa_process_ids()
    ):
        # `systemd-run --collect` may remove the fixed transient unit as soon
        # as the stopped service is reaped.  Treat that collected state as
        # clean only after the cgroup and dedicated QA identity are both empty.
        return True
    return (
        state.returncode == 1
        and rows == ["LoadState=not-found", "ActiveState="]
        and not _liveqa_cgroup_process_ids()
        and not _liveqa_process_ids()
    )


def _capture_qa_child(
    command: list[str], *, timeout_seconds: float, live_user_browser: bool = False
) -> tuple[int, str]:
    """Drain both QA streams while retaining only bounded classifier prefixes."""

    timeout_limit = (
        LIVE_USER_BROWSER_TIMEOUT_SECONDS
        if live_user_browser
        else (
            PUBLIC_BROWSER_QA_TIMEOUT_SECONDS
            if _is_fixed_public_live_browser_command(command)
            else LIVE_QA_CHILD_CAPTURE_TIMEOUT_SECONDS
        )
    )
    if (
        not command
        or len(command) > 64
        or any(not arg or len(arg) > 4096 or "\x00" in arg for arg in command)
        or type(live_user_browser) is not bool
        or (live_user_browser and not _is_fixed_live_user_browser_command(command))
        or type(timeout_seconds) not in (int, float)
        or not 0 < timeout_seconds <= timeout_limit
    ):
        raise GuardError("QA child command shape is invalid")
    process = subprocess.Popen(  # nosec B603
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    streams = {"stdout": process.stdout, "stderr": process.stderr}
    if any(stream is None for stream in streams.values()):
        _terminate_qa_child_group(process)
        raise GuardError("QA child streams are unavailable")
    selector = selectors.DefaultSelector()
    prefixes = {"stdout": bytearray(), "stderr": bytearray()}
    observed = {"stdout": 0, "stderr": 0}
    try:
        for name, stream in streams.items():
            assert stream is not None
            descriptor = stream.fileno()
            os.set_blocking(descriptor, False)
            selector.register(descriptor, selectors.EVENT_READ, name)
        deadline = time.monotonic() + timeout_seconds
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_qa_child_group(process)
                child_exit = 124
                break
            for key, _ in selector.select(min(remaining, 0.1)):
                try:
                    chunk = os.read(key.fd, 8192)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                name = key.data
                observed[name] += len(chunk)
                prefix = prefixes[name]
                if len(prefix) < LIVE_QA_CHILD_CAPTURE_BYTES:
                    prefix.extend(chunk[: LIVE_QA_CHILD_CAPTURE_BYTES - len(prefix)])
        else:
            child_exit = process.returncode if process.returncode is not None else 2
        if process.poll() is not None and child_exit != 124:
            child_exit = process.returncode if process.returncode is not None else 2
        truncated = any(
            observed[name] > len(prefixes[name]) for name in prefixes
        )
        reported_exit = child_exit if 0 <= child_exit <= 255 else 2
        kind = _qa_child_failure_kind(
            bytes(prefixes["stdout"]), bytes(prefixes["stderr"]), child_exit=reported_exit
        )
        return reported_exit, (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 "
            f"kind={kind} stdout_bytes={observed['stdout']} "
            f"stderr_bytes={observed['stderr']} truncated={'true' if truncated else 'false'} "
            f"child_exit={reported_exit}\n"
        )
    except BaseException:
        _terminate_qa_child_group(process)
        raise
    finally:
        selector.close()
        for stream in streams.values():
            if stream is not None:
                stream.close()


def _is_fixed_live_browser_command(command: list[str]) -> bool:
    if not command or command[0] != "/usr/bin/systemd-run":
        return False
    if command.count("--") != 1:
        return False
    separator = command.index("--")
    if separator < 1 or command[separator + 1 : separator + 3] != ["/usr/bin/env", "-i"]:
        return False
    required = {
        "--no-ask-password",
        "--quiet",
        "--wait",
        "--collect",
        "--pipe",
        "--service-type=exec",
        "--expand-environment=no",
        f"--unit={LIVE_QA_SYSTEMD_UNIT}",
        "--property=KillMode=control-group",
        "--property=Restart=no",
        "--property=RuntimeMaxSec=30min",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=5s",
        "--property=UMask=0077",
    }
    before = command[:separator]
    if not required.issubset(before):
        return False
    if not any(re.fullmatch(r"--uid=[1-9][0-9]{0,8}", item) for item in before):
        return False
    if not any(re.fullmatch(r"--gid=[1-9][0-9]{0,8}", item) for item in before):
        return False
    if not any(
        item.startswith((
            "--working-directory=/var/lib/oldsparky-liveqa/",
            "--working-directory=/root/.oldsparky/liveqa/releases/",
        ))
        for item in before
    ):
        return False
    if any(
        not (
            item in required
            or item.startswith("--uid=")
            or item.startswith("--gid=")
            or item.startswith((
                "--working-directory=/var/lib/oldsparky-liveqa/",
                "--working-directory=/root/.oldsparky/liveqa/releases/",
            ))
            or item.startswith("--property=BindReadOnlyPaths=/")
        )
        for item in before[1:]
    ):
        return False
    tail = command[separator + 3 :]
    if len(tail) < 2:
        return False
    env_keys = {
        "CHROME_DEVEL_SANDBOX",
        "HOME",
        "LANG",
        "NODE_PATH",
        "PATH",
        "PLATFORM_LIVE_EXPECTED_ORIGIN",
        "PLATFORM_LIVE_USER_QA_UID",
        "PLATFORM_QA_BROWSER_GATE_DIR",
        "PLATFORM_LIVE_QA_RUNNER_SHA",
        "PLATFORM_LIVE_QA_TARGET_SHA",
        "PLATFORM_LIVE_QA_MARKER_SHA256",
        "PLATFORM_LIVE_USER_QA",
        "PLATFORM_LIVE_USER_QA_INVENTORY",
        "PLATFORM_LIVE_USER_QA_MARKER",
        "PLATFORM_LIVE_USER_QA_SESSIONS",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_LIVE_BASE_URL",
        "TMPDIR",
        "XDG_CACHE_HOME",
    }
    env_end = 0
    while env_end < len(tail) and "=" in tail[env_end]:
        key, _value = tail[env_end].split("=", 1)
        if key not in env_keys or not re.fullmatch(r"[A-Z0-9_]+", key):
            return False
        env_end += 1
    if env_end == 0 or env_end + 2 > len(tail):
        return False
    def runtime_root_ok(value: str) -> bool:
        return value.startswith(
            (
                "/var/lib/oldsparky-liveqa/",
                "/opt/oldsparky/platform/shared/",
                "/root/.oldsparky/liveqa/releases/",
            )
        )
    node, executable, *arguments = tail[env_end:]
    if not runtime_root_ok(node) or not node.endswith("/node/bin/node"):
        return False
    if (
        not arguments
        and (
            re.fullmatch(
                r"/var/lib/oldsparky-liveqa/runtime-suite-[0-9a-f]{40}-[a-z0-9_]{8}"
                r"/web/tests/support/live-engine-preflight\.cjs",
                executable,
            )
            or re.fullmatch(
                r"/root/\.oldsparky/liveqa/releases/[0-9a-f]{40}/runtime"
                r"/web/tests/support/live-engine-preflight\.cjs",
                executable,
            )
        )
    ):
        return True
    if len(arguments) < 3:
        return False
    cli, subcommand, config, spec, *extra = [executable, *arguments]
    if (
        not runtime_root_ok(cli)
        or not cli.endswith("/web/node_modules/@playwright/test/cli.js")
        or subcommand != "test"
        or not config.startswith("--config=")
        or not config.endswith("/web/playwright.live.config.ts")
        or not runtime_root_ok(spec)
        or not re.search(r"/web/tests/smoke/live-(?:launch|user-journey)\.spec\.ts$", spec)
        or extra not in ([], ["--project=live-desktop"])
    ):
        return False
    return True


def _is_fixed_live_user_browser_command(command: list[str]) -> bool:
    if not _is_fixed_live_browser_command(command) or command[-1] != "--project=live-desktop":
        return False
    separator = command.index("--")
    before = command[:separator]
    tail = command[separator + 3 :]
    env: dict[str, str] = {}
    env_end = 0
    while env_end < len(tail) and "=" in tail[env_end]:
        key, value = tail[env_end].split("=", 1)
        env[key] = value
        env_end += 1
    if env_end + 5 > len(tail):
        return False
    node, cli, subcommand, config, spec, *extra = tail[env_end:]
    if subcommand != "test" or extra != ["--project=live-desktop"]:
        return False
    cli_suffix = "/web/node_modules/@playwright/test/cli.js"
    node_suffix = "/node/bin/node"
    if not node.endswith(node_suffix) or not cli.endswith(cli_suffix):
        return False
    engine_root = node[: -len(node_suffix)]
    if cli != engine_root + cli_suffix:
        return False
    if not config.startswith("--config="):
        return False
    config_path = config.removeprefix("--config=")
    config_suffix = "/web/playwright.live.config.ts"
    if not config_path.endswith(config_suffix):
        return False
    suite_root = config_path[: -len(config_suffix)]
    if (
        not suite_root
        or spec != suite_root + "/web/tests/smoke/live-user-journey.spec.ts"
        or not any(
            item == f"--working-directory={suite_root}/web" for item in before
        )
        or env.get("NODE_PATH") != engine_root + "/web/node_modules"
        or env.get("PATH") != engine_root + "/node/bin:/usr/bin:/bin"
        or env.get("PLAYWRIGHT_BROWSERS_PATH") != engine_root + "/browsers"
        or env.get("CHROME_DEVEL_SANDBOX")
        != engine_root + "/" + CHROMIUM_SANDBOX_RELATIVE.as_posix()
    ):
        return False
    bind_paths = [
        item.removeprefix("--property=BindReadOnlyPaths=")
        for item in before
        if item.startswith("--property=BindReadOnlyPaths=")
    ]
    if suite_root == engine_root:
        return not bind_paths and RUNTIME_NAME_PATTERN.fullmatch(Path(suite_root).name) is not None
    suite_match = re.fullmatch(
        r"/var/lib/oldsparky-liveqa/runtime-suite-([0-9a-f]{40})-([a-z0-9_]{8})",
        suite_root,
    )
    engine_match = re.fullmatch(
        r"/var/lib/oldsparky-liveqa/runtime-engine-([0-9a-f]{40})-([a-z0-9_]{8})",
        engine_root,
    )
    return (
        suite_match is not None
        and engine_match is not None
        and suite_match.group(2) == engine_match.group(2)
        and bind_paths == [f"{suite_root}:{suite_root}", f"{engine_root}:{engine_root}"]
    )


def _is_fixed_public_live_browser_command(command: list[str]) -> bool:
    if not _is_fixed_live_browser_command(command):
        return False
    try:
        expected_uid, expected_gid = liveqa_identity()
    except (GuardError, OSError):
        return False
    separator = command.index("--")
    before = command[:separator]
    tail = command[separator + 3 :]
    env: dict[str, str] = {}
    env_end = 0
    while env_end < len(tail) and "=" in tail[env_end]:
        key, value = tail[env_end].split("=", 1)
        env[key] = value
        env_end += 1
    if len(env) != env_end or env_end + 5 != len(tail):
        return False
    if set(env) != {
        "CHROME_DEVEL_SANDBOX",
        "HOME",
        "LANG",
        "NODE_PATH",
        "PATH",
        "PLATFORM_LIVE_EXPECTED_ORIGIN",
        "PLATFORM_LIVE_USER_QA_UID",
        "PLATFORM_QA_BROWSER_GATE_DIR",
        "PLATFORM_LIVE_QA_RUNNER_SHA",
        "PLATFORM_LIVE_QA_TARGET_SHA",
        "PLATFORM_LIVE_QA_MARKER_SHA256",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLAYWRIGHT_LIVE_BASE_URL",
        "TMPDIR",
        "XDG_CACHE_HOME",
    }:
        return False
    node, cli, subcommand, config, spec = tail[env_end:]
    node_suffix = "/node/bin/node"
    cli_suffix = "/web/node_modules/@playwright/test/cli.js"
    if (
        not node.endswith(node_suffix)
        or not cli.endswith(cli_suffix)
        or subcommand != "test"
        or not config.startswith("--config=")
    ):
        return False
    engine_root = node.removesuffix(node_suffix)
    config_path = config.removeprefix("--config=")
    config_suffix = "/web/playwright.live.config.ts"
    if not config_path.endswith(config_suffix):
        return False
    suite_root = config_path.removesuffix(config_suffix)
    gate = env["PLATFORM_QA_BROWSER_GATE_DIR"]
    if (
        re.fullmatch(r"/run/oldsparky-liveqa/public-live-qa\.[a-z0-9_]{8}", gate) is None
        or env["HOME"] != gate + "/home"
        or env["TMPDIR"] != gate + "/tmp"
        or env["XDG_CACHE_HOME"] != gate + "/home/.cache"
        or env["LANG"] != "C.UTF-8"
        or env["PLATFORM_LIVE_EXPECTED_ORIGIN"] != "https://old-sparky.com"
        or env["PLAYWRIGHT_LIVE_BASE_URL"] != "https://old-sparky.com"
        or re.fullmatch(r"[1-9][0-9]{0,8}", env["PLATFORM_LIVE_USER_QA_UID"]) is None
        or re.fullmatch(r"[0-9a-f]{40}", env["PLATFORM_LIVE_QA_RUNNER_SHA"]) is None
        or re.fullmatch(r"[0-9a-f]{40}", env["PLATFORM_LIVE_QA_TARGET_SHA"]) is None
        or re.fullmatch(r"[0-9a-f]{64}", env["PLATFORM_LIVE_QA_MARKER_SHA256"]) is None
    ):
        return False
    if (
        not suite_root
        or cli != engine_root + cli_suffix
        or spec != suite_root + "/web/tests/smoke/live-launch.spec.ts"
        or not any(item == f"--working-directory={suite_root}/web" for item in before)
        or env.get("NODE_PATH") != engine_root + "/web/node_modules"
        or env.get("PATH") != engine_root + "/node/bin:/usr/bin:/bin"
        or env.get("PLAYWRIGHT_BROWSERS_PATH") != engine_root + "/browsers"
        or env.get("CHROME_DEVEL_SANDBOX")
        != engine_root + "/" + CHROMIUM_SANDBOX_RELATIVE.as_posix()
        or any(
            name in env
            for name in (
                "PLATFORM_LIVE_USER_QA",
                "PLATFORM_LIVE_USER_QA_INVENTORY",
                "PLATFORM_LIVE_USER_QA_MARKER",
                "PLATFORM_LIVE_USER_QA_SESSIONS",
            )
        )
    ):
        return False
    uid_args = [item for item in before if item.startswith("--uid=")]
    gid_args = [item for item in before if item.startswith("--gid=")]
    working_directory_args = [
        item for item in before if item.startswith("--working-directory=")
    ]
    if (
        len(uid_args) != 1
        or len(gid_args) != 1
        or len(working_directory_args) != 1
        or re.fullmatch(r"--uid=[1-9][0-9]{0,8}", uid_args[0]) is None
        or re.fullmatch(r"--gid=[1-9][0-9]{0,8}", gid_args[0]) is None
        or uid_args[0] != f"--uid={expected_uid}"
        or gid_args[0] != f"--gid={expected_gid}"
        or uid_args[0] != f"--uid={env['PLATFORM_LIVE_USER_QA_UID']}"
        or working_directory_args[0] != f"--working-directory={suite_root}/web"
    ):
        return False
    bind_paths = [
        item.removeprefix("--property=BindReadOnlyPaths=")
        for item in before
        if item.startswith("--property=BindReadOnlyPaths=")
    ]
    if suite_root == engine_root:
        runtime_match = RUNTIME_NAME_PATTERN.fullmatch(Path(suite_root).name)
        if bind_paths or runtime_match is None or runtime_match.group(1) != env["PLATFORM_LIVE_QA_TARGET_SHA"]:
            return False
        expected_bind_args: list[str] = []
    else:
        suite_match = re.fullmatch(
            r"/var/lib/oldsparky-liveqa/runtime-suite-([0-9a-f]{40})-([a-z0-9_]{8})",
            suite_root,
        )
        engine_match = re.fullmatch(
            r"/var/lib/oldsparky-liveqa/runtime-engine-([0-9a-f]{40})-([a-z0-9_]{8})",
            engine_root,
        )
        if (
            suite_match is None
            or engine_match is None
            or suite_match.group(1) != env["PLATFORM_LIVE_QA_TARGET_SHA"]
            or suite_match.group(2) != engine_match.group(2)
        ):
            return False
        try:
            suite_source = TRUSTED_PAYLOAD_ROOT / suite_match.group(1) / "runtime"
            engine_source = _trusted_runtime_root()
        except (GuardError, OSError):
            return False
        if bind_paths != [
            f"{suite_source}:{suite_root}",
            f"{engine_source}:{engine_root}",
        ]:
            return False
        expected_bind_args = [
            f"--property=BindReadOnlyPaths={suite_source}:{suite_root}",
            f"--property=BindReadOnlyPaths={engine_source}:{engine_root}",
        ]
    expected_before = [
        "/usr/bin/systemd-run",
        "--no-ask-password",
        "--quiet",
        "--wait",
        "--collect",
        "--pipe",
        "--service-type=exec",
        "--expand-environment=no",
        f"--unit={LIVE_QA_SYSTEMD_UNIT}",
        uid_args[0],
        gid_args[0],
        working_directory_args[0],
        "--property=KillMode=control-group",
        "--property=Restart=no",
        "--property=RuntimeMaxSec=30min",
        "--property=SendSIGKILL=yes",
        "--property=TimeoutStopSec=5s",
        "--property=UMask=0077",
        *expected_bind_args,
    ]
    return before == expected_before


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Guard production live QA execution.")
    commands = parser.add_subparsers(dest="command", required=True)
    locked = commands.add_parser("locked-exec")
    locked.add_argument("--bundle-path", type=Path, required=True)
    locked.add_argument("argv", nargs=argparse.REMAINDER)
    recovery_locked = commands.add_parser("recovery-locked-exec")
    recovery_locked.add_argument("--bundle-path", type=Path, required=True)
    recovery_locked.add_argument("argv", nargs=argparse.REMAINDER)
    prepare_stale_cleanup = commands.add_parser(
        "prepare-stale-bundle-cleanup-state"
    )
    prepare_stale_cleanup.add_argument("--bundle-path", type=Path, required=True)
    prepare_stale_cleanup.add_argument("--platform-root", type=Path, required=True)
    prepare_stale_cleanup.add_argument("--target-sha", required=True)
    prepare_stale_cleanup.add_argument("--fd", type=int, required=True)
    public_fingerprint = commands.add_parser(
        "public-failure-roster-fingerprint"
    )
    public_fingerprint.add_argument("--bundle-path", type=Path, required=True)
    public_fingerprint.add_argument("--platform-root", type=Path, required=True)
    public_fingerprint.add_argument("--target-sha", required=True)
    public_fingerprint.add_argument("--marker", required=True)
    retained_public_fingerprint = commands.add_parser(
        "retained-public-failure-roster-fingerprint"
    )
    retained_public_fingerprint.add_argument("--bundle-path", type=Path, required=True)
    retained_public_fingerprint.add_argument("--platform-root", type=Path, required=True)
    retained_public_fingerprint.add_argument("--target-sha", required=True)
    retained_public_fingerprint.add_argument("--source-sha", required=True)
    public_cleanup = commands.add_parser(
        "prepare-confirmed-public-failure-cleanup-state"
    )
    public_cleanup.add_argument("--bundle-path", type=Path, required=True)
    public_cleanup.add_argument("--platform-root", type=Path, required=True)
    public_cleanup.add_argument("--target-sha", required=True)
    public_cleanup.add_argument("--source-sha", required=True)
    public_cleanup.add_argument("--marker", required=True)
    public_cleanup.add_argument("--expected-roster-fingerprint", required=True)
    public_cleanup.add_argument("--count-line", required=True)
    public_cleanup.add_argument("--diagnostic-kind", required=True)
    public_cleanup.add_argument("--diagnostic-child-exit", required=True)
    public_cleanup.add_argument("--teardown-line", required=True)
    public_cleanup.add_argument("--fd", type=int, required=True)
    retained_public_recovery = commands.add_parser(
        "prepare-confirmed-retained-public-failure-recovery-state"
    )
    retained_public_recovery.add_argument("--bundle-path", type=Path, required=True)
    retained_public_recovery.add_argument("--platform-root", type=Path, required=True)
    retained_public_recovery.add_argument("--target-sha", required=True)
    retained_public_recovery.add_argument("--source-sha", required=True)
    retained_public_recovery.add_argument("--expected-roster-fingerprint", required=True)
    retained_public_recovery.add_argument("--count-line", required=True)
    retained_public_recovery.add_argument("--diagnostic-kind", required=True)
    retained_public_recovery.add_argument("--diagnostic-child-exit", required=True)
    retained_public_recovery.add_argument("--teardown-line", required=True)
    asserted = commands.add_parser("assert-lock")
    asserted.add_argument("--bundle-path", type=Path, required=True)
    asserted.add_argument("--fd", type=int, required=True)
    provenance = commands.add_parser("verify-provenance")
    provenance.add_argument("--platform-root", type=Path, required=True)
    provenance.add_argument("--bundle-path", type=Path)
    provenance.add_argument("--helper-path", type=Path)
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--bundle-path", type=Path, required=True)
    preflight.add_argument(
        "--mode", choices=("automated", "manual-prepare", "provision"), required=True
    )
    validate = commands.add_parser("validate-recovery")
    validate.add_argument("--bundle-path", type=Path, required=True)
    validate.add_argument("--state-dir", type=Path, required=True)
    prepare_state = commands.add_parser("prepare-root-state")
    prepare_state.add_argument("--bundle-path", type=Path, required=True)
    remove_setup = commands.add_parser("remove-setup-state")
    remove_setup.add_argument("--bundle-path", type=Path, required=True)
    remove_setup.add_argument("--setup-dir", type=Path, required=True)
    runtime = commands.add_parser("prepare-runtime-cache")
    runtime.add_argument("--platform-root", type=Path, required=True)
    runtime.add_argument("--commit", required=True)
    commands.add_parser("runtime-root")
    prepare_mounts = commands.add_parser("prepare-runtime-mounts")
    prepare_mounts.add_argument("--gate-path", type=Path, required=True)
    cleanup_mounts = commands.add_parser("cleanup-runtime-mounts")
    cleanup_mounts.add_argument("--source-sha", required=True)
    cleanup_mounts.add_argument("--provider-sha", required=True)
    cleanup_mounts.add_argument("--suffix", required=True)
    cleanup_mounts.add_argument("--suite-identity", required=True)
    cleanup_mounts.add_argument("--engine-identity", required=True)
    prune_runtime = commands.add_parser(
        "prune-runtime-cache",
        description=(
            "Bound live QA runtime caches. Dry-run is the default; deletion "
            "requires --apply."
        ),
    )
    prune_runtime.add_argument("--keep", type=int, default=1)
    prune_runtime.add_argument("--apply", action="store_true")
    commands.add_parser("prepare-build-node")
    sandbox = commands.add_parser("sandbox-path")
    sandbox.add_argument("--runtime-cache", type=Path, required=True)
    gate = commands.add_parser("prepare-browser-gate")
    gate.add_argument("--bundle-path", type=Path, required=True)
    gate.add_argument("--state-dir", type=Path, required=True)
    commands.add_parser("prepare-public-browser-gate")
    failure_diagnostics = commands.add_parser("prepare-public-failure-diagnostics")
    failure_diagnostics.add_argument("--gate", type=Path, required=True)
    failure_diagnostics.add_argument("--source-sha", required=True)
    failure_diagnostics.add_argument("--app-sha", required=True)
    failure_diagnostics.add_argument("--marker-sha256", required=True)
    user_failure_diagnostics = commands.add_parser("prepare-live-user-failure-diagnostics")
    user_failure_diagnostics.add_argument("--gate", type=Path, required=True)
    user_failure_diagnostics.add_argument("--source-sha", required=True)
    user_failure_diagnostics.add_argument("--app-sha", required=True)
    user_failure_diagnostics.add_argument("--marker-sha256", required=True)
    browser_counts = commands.add_parser("emit-public-browser-counts")
    browser_counts.add_argument("--gate", type=Path, required=True)
    browser_counts.add_argument("--source-sha", required=True)
    browser_counts.add_argument("--app-sha", required=True)
    browser_counts.add_argument("--marker-sha256", required=True)
    browser_counts.add_argument("--persist-failure-report", action="store_true")
    browser_counts.add_argument("--fail-on-failure-counts", action="store_true")
    merge = commands.add_parser("merge-browser-inventory")
    merge.add_argument("--bundle-path", type=Path, required=True)
    merge.add_argument("--state-dir", type=Path, required=True)
    remove_gate = commands.add_parser("remove-browser-gate")
    remove_gate.add_argument("--state-dir", type=Path, required=True)
    remove_public = commands.add_parser("remove-public-browser-gate")
    remove_public.add_argument("--gate", type=Path, required=True)
    remove_state = commands.add_parser("remove-root-state")
    remove_state.add_argument("--bundle-path", type=Path, required=True)
    remove_state.add_argument("--state-dir", type=Path, required=True)
    qa_child = commands.add_parser("capture-qa-browser-child")
    qa_child.add_argument("argv", nargs=argparse.REMAINDER)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if os.geteuid() != 0:
            raise GuardError("live QA guard requires root")
        if args.command == "locked-exec":
            command = list(args.argv)
            if command and command[0] == "--":
                command = command[1:]
            locked_exec(args.bundle_path, command)
        if args.command == "capture-qa-browser-child":
            command = list(args.argv)
            if command and command[0] == "--":
                command = command[1:]
            if not _is_fixed_live_browser_command(command):
                raise GuardError("QA browser child command is not the fixed systemd scope")
            live_user_browser = _is_fixed_live_user_browser_command(command)
            public_browser = _is_fixed_public_live_browser_command(command)
            child_exit, marker = _capture_qa_child(
                command,
                timeout_seconds=(
                    LIVE_USER_BROWSER_TIMEOUT_SECONDS
                    if live_user_browser
                    else (
                        PUBLIC_BROWSER_QA_TIMEOUT_SECONDS
                        if public_browser
                        else LIVE_QA_CHILD_CAPTURE_TIMEOUT_SECONDS
                    )
                ),
                live_user_browser=live_user_browser,
            )
            if child_exit == 124 and not _stop_timed_out_qa_browser_unit():
                matched = LIVE_QA_CHILD_MARKER_RE.fullmatch(marker)
                if matched is not None:
                    marker = (
                        "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=cleanup_failure "
                        f"stdout_bytes={matched.group(3)} stderr_bytes={matched.group(4)} "
                        f"truncated={matched.group(5)} child_exit=2\n"
                    )
                child_exit = 2
            print(marker, end="")
            return child_exit
        if args.command == "recovery-locked-exec":
            command = list(args.argv)
            if command and command[0] == "--":
                command = command[1:]
            recovery_locked_exec(args.bundle_path, command)
        if args.command == "prepare-stale-bundle-cleanup-state":
            print(
                prepare_stale_bundle_cleanup_state(
                    args.bundle_path,
                    platform_root=args.platform_root,
                    target_sha=args.target_sha,
                    lock_fd=args.fd,
                )
            )
            return 0
        if args.command == "public-failure-roster-fingerprint":
            _assert_release_lock_supervisor()
            descriptor = _open_machine_lock()
            try:
                assert_no_recovery_state(args.bundle_path, include_manual=True)
                assert_liveqa_idle()
                print(
                    _public_failure_roster_fingerprint(
                        args.bundle_path,
                        platform_root=args.platform_root,
                        target_sha=args.target_sha,
                        marker=args.marker,
                    )
                )
            finally:
                os.close(descriptor)
            return 0
        if args.command == "retained-public-failure-roster-fingerprint":
            _assert_release_lock_supervisor()
            if os.environ.get("PLATFORM_LIVE_QA_MARKER_SHA256") != hashlib.sha256(b"").hexdigest():
                raise GuardError("retained public QA requires an empty launch marker")
            descriptor = _open_bundle_lock(args.bundle_path)
            try:
                assert_bundle_lock(args.bundle_path, descriptor)
                assert_no_recovery_state(args.bundle_path, include_manual=True)
                assert_liveqa_idle()
                print(
                    _retained_public_failure_roster_fingerprint(
                        args.bundle_path,
                        platform_root=args.platform_root,
                        target_sha=args.target_sha,
                        source_sha=args.source_sha,
                    )
                )
            finally:
                os.close(descriptor)
            return 0
        if args.command == "prepare-confirmed-public-failure-cleanup-state":
            print(
                prepare_confirmed_public_failure_cleanup_state(
                    args.bundle_path,
                    platform_root=args.platform_root,
                    target_sha=args.target_sha,
                    source_sha=args.source_sha,
                    marker=args.marker,
                    expected_roster_fingerprint=args.expected_roster_fingerprint,
                    count_line=args.count_line,
                    diagnostic_kind=args.diagnostic_kind,
                    diagnostic_child_exit=args.diagnostic_child_exit,
                    teardown_line=args.teardown_line,
                    lock_fd=args.fd,
                )
            )
            return 0
        if args.command == "prepare-confirmed-retained-public-failure-recovery-state":
            descriptor = _open_bundle_lock(args.bundle_path)
            try:
                assert_bundle_lock(args.bundle_path, descriptor)
                state = prepare_confirmed_retained_public_failure_recovery_state(
                    args.bundle_path,
                    platform_root=args.platform_root,
                    target_sha=args.target_sha,
                    source_sha=args.source_sha,
                    expected_roster_fingerprint=args.expected_roster_fingerprint,
                    count_line=args.count_line,
                    diagnostic_kind=args.diagnostic_kind,
                    diagnostic_child_exit=args.diagnostic_child_exit,
                    teardown_line=args.teardown_line,
                    lock_fd=descriptor,
                )
                print(
                    "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                    f"state={state.name}"
                )
            finally:
                os.close(descriptor)
            return 0
        if args.command == "assert-lock":
            assert_bundle_lock(args.bundle_path, args.fd)
        elif args.command == "verify-provenance":
            commit = verify_checkout_provenance(args.platform_root)
            if args.bundle_path is not None:
                _marker, helper = _bundle_marker_and_helper(args.bundle_path)
                verify_helper_binding(
                    platform_root=args.platform_root, installed_helper=helper
                )
            elif args.helper_path is not None:
                verify_helper_binding(
                    platform_root=args.platform_root, installed_helper=args.helper_path
                )
            else:
                raise GuardError("helper binding input is required")
            print(commit)
        elif args.command == "preflight":
            if args.mode == "automated":
                validate_chromium_apparmor_contract()
                installed_root = os.environ.get("PLATFORM_LIVE_QA_INSTALL_ROOT")
                target_sha = os.environ.get("PLATFORM_LIVE_QA_TARGET_SHA")
                if installed_root is not None:
                    if target_sha is None or COMMIT_PATTERN.fullmatch(target_sha) is None:
                        raise GuardError("installed live-QA target SHA is invalid")
                    _validate_installed_payload_root(Path(installed_root), target_sha=target_sha)
            assert_no_recovery_state(
                args.bundle_path,
                include_manual=args.mode in {"automated", "provision"},
            )
        elif args.command == "validate-recovery":
            marker, _inventory, _sessions = validate_root_state(
                args.bundle_path, args.state_dir
            )
            print(marker)
        elif args.command == "prepare-root-state":
            print(prepare_root_state(args.bundle_path))
        elif args.command == "remove-setup-state":
            remove_setup_state(args.bundle_path, args.setup_dir)
        elif args.command == "prepare-runtime-cache":
            print(prepare_runtime_cache(args.platform_root, args.commit))
        elif args.command == "runtime-root":
            print(_trusted_runtime_root())
        elif args.command == "prepare-runtime-mounts":
            values = _runtime_mount_aliases(args.gate_path)
            print("\t".join(values))
        elif args.command == "cleanup-runtime-mounts":
            _assert_runtime_unit_collected()
            _cleanup_runtime_mount_aliases(
                args.source_sha,
                args.provider_sha,
                args.suffix,
                args.suite_identity,
                args.engine_identity,
            )
        elif args.command == "prune-runtime-cache":
            plan = prune_runtime_cache(
                apply=args.apply,
                keep=args.keep,
            )
            _print_runtime_cache_retention_plan(plan, apply=args.apply)
        elif args.command == "prepare-build-node":
            print(prepare_build_node())
        elif args.command == "sandbox-path":
            print(_sandbox_path(args.runtime_cache))
        elif args.command == "prepare-browser-gate":
            print(prepare_browser_gate(args.bundle_path, args.state_dir))
        elif args.command == "prepare-public-browser-gate":
            print(prepare_public_browser_gate())
        elif args.command == "prepare-public-failure-diagnostics":
            _assert_public_browser_failure_lock()
            prepare_public_browser_failure_diagnostics(
                args.gate,
                source_sha=args.source_sha,
                app_sha=args.app_sha,
                marker_sha256=args.marker_sha256,
            )
        elif args.command == "prepare-live-user-failure-diagnostics":
            _assert_public_browser_failure_lock()
            prepare_live_user_failure_diagnostics(
                args.gate,
                source_sha=args.source_sha,
                app_sha=args.app_sha,
                marker_sha256=args.marker_sha256,
            )
        elif args.command == "emit-public-browser-counts":
            if args.fail_on_failure_counts and not args.persist_failure_report:
                raise GuardError("failure-count rejection requires a private failure report")
            if args.persist_failure_report:
                _assert_public_browser_failure_lock()
            try:
                line = public_browser_counts_line(
                    args.gate,
                    source_sha=args.source_sha,
                    app_sha=args.app_sha,
                    marker_sha256=args.marker_sha256,
                    persist_failure_report=args.persist_failure_report,
                    fail_on_failure_counts=args.fail_on_failure_counts,
                )
            except BrowserFailureReportUnavailable as exc:
                print(exc.count_line, end="")
                print(
                    "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                    f"reason={exc.failure_reason} "
                    f"token={exc.failure_summary_token or 'none'}"
                )
                return LIVE_BROWSER_FAILURE_REPORT_EXIT
            except BrowserFailureCounts as exc:
                print(exc.count_line, end="")
                print(
                    "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                    f"reason={exc.failure_reason} "
                    f"token={exc.failure_summary_token or 'none'}"
                )
                return LIVE_BROWSER_FAILURE_COUNTS_EXIT
            print(line, end="")
        elif args.command == "merge-browser-inventory":
            merge_browser_inventory(args.bundle_path, args.state_dir)
        elif args.command == "remove-browser-gate":
            reclaim_browser_gate(args.state_dir)
            remove_browser_gate(args.state_dir)
        elif args.command == "remove-public-browser-gate":
            remove_public_browser_gate(args.gate)
        elif args.command == "remove-root-state":
            remove_root_state(args.bundle_path, args.state_dir)
        return 0
    except GuardError as exc:
        print(f"Live QA guard refused: {exc}", file=sys.stderr)
        return 2
    except Exception:
        print("Live QA guard failed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
