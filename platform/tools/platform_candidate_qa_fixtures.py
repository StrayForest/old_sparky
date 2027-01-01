#!/usr/bin/env python3
"""Create and clean up the exact synthetic fixture for candidate browser QA."""

from __future__ import annotations

import argparse
import ast
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import ssl
import stat
import sys
import threading
import time
from typing import TYPE_CHECKING
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, uuid5

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import TextClause


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_ROOT))
os.environ["PLATFORM_ENV_FILE"] = "/dev/null"

MARKER_RE = re.compile(r"^[0-9]{1,20}-[1-9][0-9]{0,8}$")
SHA_RE = re.compile(r"^[a-f0-9]{40}$")
ROLES = ("organizer", *(f"roster-{index:02d}" for index in range(1, 13)), "player")
CANDIDATE_QA_PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
CANDIDATE_SESSION_COUNT = len(ROLES) * len(CANDIDATE_QA_PROJECTS)
CANDIDATE_PROFILE_DEFAULT_ROLES = ("Carry",)
SESSION_COOKIE_NAME = "__Host-platform_candidate_session"
SESSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{64,128}$")
CANDIDATE_EMAIL_DOMAIN = "example.com"
TOURNAMENT_NAME_PREFIX = "CQA-"
TOURNAMENT_DESCRIPTION_PREFIX = "Candidate acceptance marker "
RECEIPT_SCHEMA = 1
MAX_PRIVATE_FILE_BYTES = 64 * 1024
PATCH_INDEX_URL = "https://old-sparky.com/api/v1/content/patch-index"
PATCH_DETAIL_URL = "https://old-sparky.com/api/v1/content/patches/{patch_id}"
_RETAINED_OWNER = "53174942996.1.e5d3ae282db8038e60f32f97741508d0f487337f"
_RETAINED_EXPIRES_AT = datetime(2027, 1, 2, 17, 41, 47, tzinfo=UTC)
_R893_FIXTURE_ROOT = PLATFORM_ROOT / "tests" / "fixtures" / "r893-public-content"
_R893_DETAILS = {
    "1852363463753014": 4662, "1852363463743392": 21354,
    "1851729137116116": 4306, "1850460852999375": 2097,
}
_RETAINED_MANIFESTS = {
    "e5d3ae282db8038e60f32f97741508d0f487337f": "9ec619e00ee2b93d6868e881c17c4889722b78c6f3403708583f5bb7f0043dbe",
    "99a91d75aad596ba71ad346c118638b4af2fdce6": "0f0779e2bd5f4a408684a57a1957f9f8803e27df3ca72fd1d6c54688e28584ee",
}
IMAGE_PROBE_URLS = (
    "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/soul_jar_marker_psd.png",
    "https://assets-bucket.deadlock-api.com/assets-api-res/icons/minimap/minimap_icon_koth.png",
)
PUBLIC_REPORT_JOURNEYS = (
    "candidate:artifact-identity",
    "candidate:anonymous-public-routes",
    "candidate:public-content-rendering",
)
REPORT_PROJECTS = ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
REPORT_JOURNEYS = tuple(
    f"{journey}@{project}"
    for project in REPORT_PROJECTS
    for journey in PUBLIC_REPORT_JOURNEYS
) + ("candidate:user-workflow@desktop-chromium",)
MAX_PATCH_INDEX_BYTES = 1 * 1024 * 1024
MAX_PATCH_DETAIL_BYTES = 2 * 1024 * 1024
MAX_PATCH_SERVICE_BYTES = 1 * 1024 * 1024
MAX_PUBLIC_FIXTURE_BYTES = 8 * 1024 * 1024
MAX_PROBE_IMAGE_BYTES = 2 * 1024 * 1024
PUBLIC_REQUEST_TIMEOUT_SECONDS = 15
PATCH_ASSET_PENDING_RETRY_KEY = "platform:home-content:patch-assets-pending-retry:v1"
CANDIDATE_REDIS_KEY_TTL_SECONDS = 60 * 60
PUBLIC_MANIFEST_SCHEMA = 1
PATCH_ID_RE = re.compile(r"^[0-9]{1,32}$")
CANDIDATE_DATABASE_NAME = "platformdb_test"
CANDIDATE_POSTGRES_PORT = 5432
RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
FIXTURE_COMMANDS = frozenset({"fetch-public", "prepare", "cleanup", "finalize-report"})
PUBLIC_FETCH_STAGES = frozenset({"setup", "index", "detail", "image", "manifest", "unknown"})
PUBLIC_FETCH_REASONS = frozenset({
    "http_403",
    "http_404",
    "http_429",
    "http_5xx",
    "http_other",
    "redirect",
    "transport_timeout",
    "request_deadline",
    "transport_tls",
    "transport_other",
    "content_type",
    "size",
    "structure",
    "manifest",
    "write",
    "other",
})
PREPARE_FAILURE_REASONS = frozenset({
    "postgres_service_endpoint",
    "postgres_service_unavailable",
    "redis_url_contract",
    "redis_service_unavailable",
    "redis_server_identity",
    "redis_namespace",
    "candidate_marker",
    "candidate_source_identity",
    "receipt_path",
    "session_path",
    "public_fixture_paths",
    "public_manifest_validation",
    "public_manifest_binding",
})
PREPARE_UNEXPECTED_REASON = "prepare_unexpected"
PREPARE_FAILURE_STAGES = frozenset({
    "prepare_imports",
    "prepare_request_validation",
    "prepare_service_probe",
    "prepare_public_manifest",
    "prepare_receipt_write",
    "prepare_database_setup",
    "prepare_database_query_commit",
    "prepare_redis_seed",
    "prepare_session_receipt",
    "prepare_rollback",
    "prepare_engine_cleanup",
})
PREPARE_EXCEPTION_FAMILIES = frozenset({
    "dependency",
    "database_integrity",
    "database_operational",
    "database_programming",
    "database_other",
    "redis",
    "filesystem",
    "type",
    "attribute",
    "key",
    "value",
    "timeout",
    "assertion",
    "fixture",
    "other",
})
FIXTURE_ERROR_REASONS = frozenset({
    "fixture_error",
    PREPARE_UNEXPECTED_REASON,
    "database_url_contract",
    "database_service_identity",
    *PREPARE_FAILURE_REASONS,
    *PUBLIC_FETCH_REASONS,
})


class FixtureError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        reason_code: str = "fixture_error",
        stage_code: str | None = None,
        prepare_stage_code: str | None = None,
        exception_family: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code if reason_code in FIXTURE_ERROR_REASONS else "fixture_error"
        self.stage_code = stage_code if stage_code in PUBLIC_FETCH_STAGES else None
        self.prepare_stage_code = (
            prepare_stage_code if prepare_stage_code in PREPARE_FAILURE_STAGES else None
        )
        self.exception_family = (
            exception_family if exception_family in PREPARE_EXCEPTION_FAMILIES else None
        )


def _prepare_exception_family(error: Exception) -> str:
    if isinstance(error, FixtureError):
        return "fixture"
    error_module = type(error).__module__
    error_name = type(error).__name__
    if error_module.startswith("sqlalchemy."):
        return {
            "IntegrityError": "database_integrity",
            "OperationalError": "database_operational",
            "ProgrammingError": "database_programming",
        }.get(error_name, "database_other")
    if error_module.startswith(("asyncpg.", "psycopg.")):
        return "database_other"
    if error_module.startswith("redis."):
        return "redis"
    if isinstance(error, ImportError):
        return "dependency"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, OSError):
        return "filesystem"
    if isinstance(error, AttributeError):
        return "attribute"
    if isinstance(error, KeyError):
        return "key"
    if isinstance(error, TypeError):
        return "type"
    if isinstance(error, ValueError):
        return "value"
    if isinstance(error, AssertionError):
        return "assertion"
    return "other"


@contextmanager
def _prepare_failure_stage(stage_code: str, *, wrap_fixture_error: bool = False) -> Iterator[None]:
    if stage_code not in PREPARE_FAILURE_STAGES:
        raise FixtureError("candidate prepare diagnostic stage is invalid")
    try:
        yield
    except FixtureError as exc:
        if not wrap_fixture_error:
            raise
        raise FixtureError(
            "candidate setup rollback failed",
            reason_code=PREPARE_UNEXPECTED_REASON,
            prepare_stage_code=stage_code,
            exception_family=_prepare_exception_family(exc),
        ) from exc
    except Exception as exc:
        raise FixtureError(
            "candidate setup stage failed",
            reason_code=PREPARE_UNEXPECTED_REASON,
            prepare_stage_code=stage_code,
            exception_family=_prepare_exception_family(exc),
        ) from exc


def _safe_failure_line(command: str, error: Exception) -> str:
    phase = command if command in FIXTURE_COMMANDS else "unknown"
    if phase == "fetch-public":
        stage = error.stage_code if isinstance(error, FixtureError) else None
        reason = error.reason_code if isinstance(error, FixtureError) else None
        if stage not in PUBLIC_FETCH_STAGES:
            stage = "unknown"
        if reason not in PUBLIC_FETCH_REASONS:
            reason = "other"
        return f"candidate-fixture: phase=fetch-public stage={stage} reason={reason}"
    if phase == "prepare" and isinstance(error, FixtureError) and error.reason_code == PREPARE_UNEXPECTED_REASON:
        stage = error.prepare_stage_code or "unknown"
        family = error.exception_family or "other"
        return f"candidate-fixture: phase=prepare stage={stage} reason=unexpected_error family={family}"
    reason = error.reason_code if isinstance(error, FixtureError) else "unexpected_error"
    if reason not in FIXTURE_ERROR_REASONS and reason != "unexpected_error":
        reason = "fixture_error"
    return f"candidate-fixture: phase={phase} reason={reason}"


def _required_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise FixtureError(f"{name} is required")
    return value


def _absolute_private_path(name: str, *, must_exist: bool = False) -> Path:
    raw = _required_env(name)
    path = Path(raw)
    if not path.is_absolute() or path.is_symlink():
        raise FixtureError(f"{name} must be an absolute non-symlink path")
    if must_exist:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise FixtureError(f"{name} must be runner-owned mode 0600")
    return path


def _write_private_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise FixtureError("private receipt path already exists")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_encode_private_json(payload).decode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def _replace_private_json(path: Path, payload: dict[str, object]) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise FixtureError("private receipt identity changed")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_encode_private_json(payload).decode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def _read_private_json(path: Path) -> dict[str, object]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_PRIVATE_FILE_BYTES:
        raise FixtureError("private fixture file identity or size is invalid")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise FixtureError("private fixture file schema is invalid")
    return value


def _encode_private_json(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"


def _marker_id(marker: str, role: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"oldsparky:candidate-qa:{marker}:{role}"))


def _candidate_user_ids(marker: str) -> list[str]:
    if not MARKER_RE.fullmatch(marker):
        raise FixtureError("candidate user identity marker is invalid")
    return [_marker_id(marker, role) for role in ROLES]


def _candidate_session_id(marker: str, project: str, role: str) -> str:
    if not MARKER_RE.fullmatch(marker) or project not in CANDIDATE_QA_PROJECTS or role not in ROLES:
        raise FixtureError("candidate session identity is invalid")
    return str(uuid5(NAMESPACE_URL, f"oldsparky:candidate-session:{marker}:{project}:{role}"))


def _candidate_session_cleanup_condition(marker: str):
    from python_packages.platform_infra.models import UserSession

    return UserSession.user_id.in_(_candidate_user_ids(marker))


def _candidate_sessions_by_project(
    tokens_by_project: dict[str, dict[str, str]],
) -> dict[str, dict[str, object]]:
    if not isinstance(tokens_by_project, dict) or set(tokens_by_project) != set(CANDIDATE_QA_PROJECTS):
        raise FixtureError("candidate project session inventory is invalid")
    sessions_by_project: dict[str, dict[str, object]] = {}
    all_tokens: list[str] = []
    for project in CANDIDATE_QA_PROJECTS:
        role_tokens = tokens_by_project[project]
        if not isinstance(role_tokens, dict) or set(role_tokens) != set(ROLES):
            raise FixtureError("candidate session role inventory is invalid")
        for role in ROLES:
            token = role_tokens[role]
            if not isinstance(token, str) or not SESSION_TOKEN_RE.fullmatch(token):
                raise FixtureError("candidate session token is invalid")
            all_tokens.append(token)
        sessions_by_project[project] = {
            "organizer": role_tokens["organizer"],
            "player": role_tokens["player"],
            "roster": [role_tokens[f"roster-{index:02d}"] for index in range(1, 13)],
        }
    if len(set(all_tokens)) != CANDIDATE_SESSION_COUNT:
        raise FixtureError("candidate session tokens are not unique")
    return sessions_by_project


def _candidate_session_file_payload(
    marker: str,
    source_sha: str,
    created_at: str,
    expires_at: str,
    tokens_by_project: dict[str, dict[str, str]],
) -> dict[str, object]:
    if not MARKER_RE.fullmatch(marker) or not SHA_RE.fullmatch(source_sha):
        raise FixtureError("candidate session file identity is invalid")
    return {
        "schema_version": 2,
        "marker": marker,
        "source_sha": source_sha,
        "cookie_name": SESSION_COOKIE_NAME,
        "created_at": created_at,
        "expires_at": expires_at,
        "sessions_by_project": _candidate_sessions_by_project(tokens_by_project),
    }


def _candidate_tournament_cleanup_conditions(marker: str):
    from python_packages.platform_infra.models import Tournament

    if not MARKER_RE.fullmatch(marker):
        raise FixtureError("candidate tournament cleanup marker is invalid")
    return (
        Tournament.organizer_user_id == _marker_id(marker, "organizer"),
        Tournament.name.startswith(TOURNAMENT_NAME_PREFIX),
        Tournament.description.startswith(f"{TOURNAMENT_DESCRIPTION_PREFIX}{marker} "),
    )


def _identity_digest(value: dict[str, object]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _session_file_matches_receipt(receipt: dict[str, object], session_path: Path, marker: str, source_sha: str, initially_present: bool) -> bool:
    if not initially_present:
        return receipt.get("setup_phase") in {"preparing", "session-committing", "setup-failed"}
    try:
        session_payload = _read_private_json(session_path)
        return (
            session_payload.get("marker") == marker
            and session_payload.get("source_sha") == source_sha
            and hashlib.sha256(session_path.read_bytes()).hexdigest() == receipt.get("session_file_sha256")
        )
    except Exception:
        return False


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise FixtureError("public source JSON contains duplicate fields")
        result[key] = value
    return result


@contextmanager
def _public_fetch_stage(stage_code: str, fallback_reason: str) -> Iterator[None]:
    if stage_code not in PUBLIC_FETCH_STAGES or fallback_reason not in PUBLIC_FETCH_REASONS:
        raise FixtureError("public fixture diagnostic stage is invalid", reason_code="other")
    try:
        yield
    except FixtureError as exc:
        if exc.stage_code == stage_code:
            raise
        reason = exc.reason_code if exc.reason_code in PUBLIC_FETCH_REASONS else fallback_reason
        raise FixtureError(
            "public fixture stage failed",
            reason_code=reason,
            stage_code=stage_code,
        ) from exc
    except Exception as exc:
        raise FixtureError(
            "public fixture stage failed",
            reason_code="other",
            stage_code=stage_code,
        ) from exc


def _write_public_fixture(path: Path, body: bytes, *, stage_code: str) -> None:
    try:
        _atomic_private_bytes(path, body)
    except Exception as exc:
        raise FixtureError(
            "public fixture output write failed",
            reason_code="write",
            stage_code=stage_code,
        ) from exc


def _http_failure_reason(status: object) -> str:
    if type(status) is not int or not 100 <= status <= 599:
        return "http_other"
    if status == 403:
        return "http_403"
    if status == 404:
        return "http_404"
    if status == 429:
        return "http_429"
    if 500 <= status <= 599:
        return "http_5xx"
    return "http_other"


def _transport_failure_reason(error: Exception) -> str:
    candidates = [error]
    if isinstance(error, urllib.error.URLError):
        candidates.append(error.reason)
    if any(isinstance(candidate, TimeoutError) for candidate in candidates):
        return "transport_timeout"
    if any(isinstance(candidate, ssl.SSLError) for candidate in candidates):
        return "transport_tls"
    return "transport_other"


class _PublicRequestDeadlineExceeded(Exception):
    """Marks the absolute request deadline separately from socket timeouts."""


@contextmanager
def _public_request_deadline(stage_code: str) -> Iterator[None]:
    if stage_code not in {"index", "detail", "image"}:
        raise FixtureError("public request deadline stage is invalid", reason_code="other", stage_code="unknown")
    if threading.current_thread() is not threading.main_thread():
        raise FixtureError("public request deadline requires the main thread", reason_code="other", stage_code=stage_code)
    try:
        previous_timer = signal.getitimer(signal.ITIMER_REAL)
        previous_handler = signal.getsignal(signal.SIGALRM)
    except (AttributeError, OSError, ValueError) as exc:
        raise FixtureError("public request deadline is unavailable", reason_code="other", stage_code=stage_code) from exc
    if previous_timer[0] > 0 or previous_timer[1] > 0:
        raise FixtureError("another real-time deadline is active", reason_code="other", stage_code=stage_code)

    def expire_public_request(_signum: int, _frame: object) -> None:
        raise _PublicRequestDeadlineExceeded

    handler_installed = False
    timer_started = False
    try:
        signal.signal(signal.SIGALRM, expire_public_request)
        handler_installed = True
        replaced_timer = signal.setitimer(signal.ITIMER_REAL, PUBLIC_REQUEST_TIMEOUT_SECONDS)
        timer_started = True
        if replaced_timer[0] > 0 or replaced_timer[1] > 0:
            signal.setitimer(signal.ITIMER_REAL, 0)
            timer_started = False
            signal.signal(signal.SIGALRM, previous_handler)
            handler_installed = False
            signal.setitimer(signal.ITIMER_REAL, *replaced_timer)
            raise FixtureError("another real-time deadline is active", reason_code="other", stage_code=stage_code)
        try:
            yield
        except _PublicRequestDeadlineExceeded as exc:
            raise FixtureError(
                "public source request exceeded its wall-clock bound",
                reason_code="request_deadline",
                stage_code=stage_code,
            ) from exc
    finally:
        if timer_started:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if handler_installed:
            signal.signal(signal.SIGALRM, previous_handler)


class _RetainedMaintenance(FixtureError):
    """The live index returned the exact retained deployment's maintenance response."""


def _is_retained_maintenance(error: urllib.error.HTTPError) -> bool:
    body = b'{"status":"maintenance"}'
    headers = error.headers
    if (
        error.code != 503 or error.geturl() != PATCH_INDEX_URL
        or os.environ.get("PLATFORM_CANDIDATE_E5D3_OWNER") != _RETAINED_OWNER
        or datetime.now(UTC) >= _RETAINED_EXPIRES_AT
        or headers.get_all("X-Old-Sparky-Maintenance") != [_RETAINED_OWNER]
        or headers.get_all("Retry-After") != ["60"]
        or headers.get_all("Content-Length") not in (None, [str(len(body))])
    ):
        return False
    transfer = [value.strip().lower() for value in headers.get_all("Transfer-Encoding", [])]
    encoding = [value.strip().lower() for value in headers.get_all("Content-Encoding", [])]
    if (
        transfer not in ([], ["chunked"]) or (transfer and "Content-Length" in headers)
        or encoding not in ([], ["identity"])
    ):
        return False
    mime = headers.get_all("Content-Type", [])
    controls = headers.get_all("Cache-Control", [])
    if len(mime) != 1 or len(controls) != 1:
        return False
    directives = [token.strip().lower() for token in controls[0].split(",")]
    return (
        re.fullmatch(r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', mime[0].strip().lower()) is not None
        and "no-store" in directives and len(directives) == len(set(directives))
        and set(directives) <= {"no-store", "no-transform", "no-cache", "max-age=0", "must-revalidate", "private"}
        and error.read(len(body) + 1) == body
    )


def _fetch_public_bytes(
    url: str,
    *,
    stage_code: str,
    max_bytes: int,
    expected_content_type: str,
) -> tuple[bytes, str]:
    if stage_code not in {"index", "detail", "image"}:
        raise FixtureError("public source stage is invalid", reason_code="other", stage_code="unknown")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise FixtureError("public source URL is not a fixed HTTPS endpoint", reason_code="structure", stage_code=stage_code)
    request = urllib.request.Request(
        url,
        headers={"Accept": expected_content_type, "User-Agent": "OldSparky-Candidate-QA/1"},
        method="GET",
    )

    class RejectRedirects(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
            raise FixtureError(
                "public source redirect is forbidden",
                reason_code="redirect",
                stage_code=stage_code,
            )

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        RejectRedirects(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    deadline = time.monotonic() + PUBLIC_REQUEST_TIMEOUT_SECONDS
    try:
        with _public_request_deadline(stage_code):
            try:
                response = opener.open(request, timeout=PUBLIC_REQUEST_TIMEOUT_SECONDS)
            except urllib.error.HTTPError as error:
                with error:
                    if stage_code == "index" and url == PATCH_INDEX_URL and _is_retained_maintenance(error):
                        raise _RetainedMaintenance("recognized maintenance response", stage_code="index") from None
                raise
            with response:
                if response.status != 200 or response.geturl() != url:
                    raise FixtureError(
                        "public source response identity is invalid",
                        reason_code="structure",
                        stage_code=stage_code,
                    )
                content_type = response.headers.get_content_type().lower()
                expected_type = expected_content_type.split(";", 1)[0].strip().lower()
                if content_type != expected_type:
                    raise FixtureError(
                        "public source content type is invalid",
                        reason_code="content_type",
                        stage_code=stage_code,
                    )
                declared = response.headers.get("Content-Length")
                declared_length: int | None = None
                if declared is not None:
                    try:
                        declared_length = int(declared)
                    except ValueError as exc:
                        raise FixtureError(
                            "public source length is invalid",
                            reason_code="size",
                            stage_code=stage_code,
                        ) from exc
                    if declared_length < 0 or declared_length > max_bytes:
                        raise FixtureError(
                            "public source response exceeds its byte bound",
                            reason_code="size",
                            stage_code=stage_code,
                        )
                body = bytearray()
                while declared_length is None or len(body) < declared_length:
                    if time.monotonic() > deadline:
                        raise FixtureError(
                            "public source request exceeded its wall-clock bound",
                            reason_code="request_deadline",
                            stage_code=stage_code,
                        )
                    chunk = response.read1(min(64 * 1024, max_bytes + 1 - len(body)))
                    if not chunk:
                        if declared_length is not None and len(body) != declared_length:
                            raise FixtureError(
                                "public source response ended before its declared length",
                                reason_code="size",
                                stage_code=stage_code,
                            )
                        break
                    body.extend(chunk)
                    if len(body) > max_bytes or (
                        declared_length is not None and len(body) > declared_length
                    ):
                        raise FixtureError(
                            "public source response exceeds its byte bound",
                            reason_code="size",
                            stage_code=stage_code,
                        )
                return bytes(body), content_type
    except urllib.error.HTTPError as exc:
        raise FixtureError(
            "public source returned a non-success HTTP status",
            reason_code=_http_failure_reason(exc.code),
            stage_code=stage_code,
        ) from exc
    except http.client.IncompleteRead as exc:
        raise FixtureError(
            "public source response is incomplete",
            reason_code="structure",
            stage_code=stage_code,
        ) from exc
    except FixtureError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FixtureError(
            "public source request failed",
            reason_code=_transport_failure_reason(exc),
            stage_code=stage_code,
        ) from exc
    except Exception as exc:
        raise FixtureError(
            "public source request failed",
            reason_code="other",
            stage_code=stage_code,
        ) from exc


def _atomic_private_bytes(path: Path, body: bytes) -> None:
    if not path.is_absolute() or path.exists() or path.is_symlink():
        raise FixtureError("public fixture output path is not fresh")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise


def validate_public_manifest(manifest_path: Path, fixture_dir: Path) -> tuple[dict[str, object], str]:
    manifest = _read_private_json(manifest_path)
    expected_keys = {
        "schema_version", "kind", "expected_source_sha", "run_id", "source_id",
        "patch_index_sha256", "patch_details", "image_probes", "payload_tree_sha256",
    }
    if (
        set(manifest) != expected_keys
        or manifest.get("schema_version") != PUBLIC_MANIFEST_SCHEMA
        or manifest.get("kind") != "platform-candidate-public-patch-fixture"
        or manifest.get("source_id") != PATCH_INDEX_URL
    ):
        raise FixtureError("public source manifest schema is invalid")
    root = fixture_dir.resolve(strict=True)
    files: list[dict[str, str]] = []
    aggregate_bytes = 0
    items = [("patch-index.json", manifest.get("patch_index_sha256"))]
    details = manifest.get("patch_details")
    images = manifest.get("image_probes")
    if not isinstance(details, list) or len(details) != 4 or not isinstance(images, list) or len(images) != 2:
        raise FixtureError("public source manifest coverage is incomplete")
    for detail in details:
        if not isinstance(detail, dict) or set(detail) != {"id", "path", "sha256"} or not PATCH_ID_RE.fullmatch(str(detail.get("id"))):
            raise FixtureError("public patch detail binding is invalid")
        if detail["path"] != f"patch-details/{detail['id']}.json":
            raise FixtureError("public patch detail path is invalid")
        items.append((str(detail["path"]), detail.get("sha256")))
    for index, image in enumerate(images):
        if not isinstance(image, dict) or set(image) != {"url", "path", "sha256", "content_type", "byte_length"}:
            raise FixtureError("public image probe binding is invalid")
        if image.get("url") != IMAGE_PROBE_URLS[index] or image.get("path") != f"images/probe-{index + 1}.png" or image.get("content_type") != "image/png":
            raise FixtureError("public image probe source is invalid")
        items.append((str(image["path"]), image.get("sha256")))
    for relative, expected_digest in items:
        if not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest):
            raise FixtureError("public fixture file digest is invalid")
        raw_candidate = root / relative
        if raw_candidate.is_symlink():
            raise FixtureError("public fixture file path is a symlink")
        candidate = raw_candidate.resolve(strict=True)
        if root not in candidate.parents or not candidate.is_file():
            raise FixtureError("public fixture file escaped its private root")
        body = candidate.read_bytes()
        bound = MAX_PATCH_INDEX_BYTES if relative == "patch-index.json" else MAX_PROBE_IMAGE_BYTES if relative.startswith("images/") else MAX_PATCH_DETAIL_BYTES
        if len(body) > bound:
            raise FixtureError("public fixture file exceeds its size bound")
        aggregate_bytes += len(body)
        if hashlib.sha256(body).hexdigest() != expected_digest:
            raise FixtureError("public fixture file digest does not match its manifest")
        if relative.startswith("images/"):
            entry = next(item for item in images if item.get("path") == relative)
            if entry.get("byte_length") != len(body) or body[:8] != b"\x89PNG\r\n\x1a\n":
                raise FixtureError("public image probe bytes do not match their manifest")
        files.append({"path": relative, "sha256": expected_digest})
    if aggregate_bytes > MAX_PUBLIC_FIXTURE_BYTES:
        raise FixtureError("public fixture total exceeds its size bound")
    tree_digest = _identity_digest({"files": sorted(files, key=lambda item: item["path"])})
    if tree_digest != manifest.get("payload_tree_sha256"):
        raise FixtureError("public fixture tree digest does not match its manifest")
    return manifest, hashlib.sha256(manifest_path.read_bytes()).hexdigest()


def _read_public_fixture_payloads(manifest: dict[str, object], fixture_dir: Path) -> tuple[dict[str, object], list[dict[str, object]]]:
    index = json.loads((fixture_dir / "patch-index.json").read_text(encoding="utf-8"))
    details = [
        json.loads((fixture_dir / str(entry["path"])).read_text(encoding="utf-8"))
        for entry in manifest["patch_details"]
    ]
    if not isinstance(index, dict) or not isinstance(index.get("patches"), list):
        raise FixtureError("public fixture patch index is invalid")
    return index, details


def _candidate_patch_detail_prefix() -> str:
    # The same harness serves the target and baseline. Read the authenticated
    # archive's literal without importing either release's application code.
    root = Path(_required_env("PLATFORM_CANDIDATE_ROOT"))
    source = root / "apps/platform_api/app/services/home_content.py"
    if root != Path.cwd() or source.resolve() != source or not source.is_file():
        raise FixtureError("candidate patch service path is invalid")
    try:
        with source.open("rb") as stream:
            data = stream.read(MAX_PATCH_SERVICE_BYTES + 1)
        if len(data) > MAX_PATCH_SERVICE_BYTES:
            raise FixtureError("candidate patch service exceeds its size bound")
        module = ast.parse(data)
    except (OSError, SyntaxError, ValueError) as exc:
        raise FixtureError("candidate patch service is unreadable") from exc
    bindings = [
        node for node in ast.walk(module)
        if isinstance(node, ast.Name) and node.id == "PATCH_DETAIL_KEY_PREFIX"
        and isinstance(node.ctx, ast.Store)
    ]
    for statement in module.body:
        if (
            isinstance(statement, ast.Assign) and len(bindings) == 1
            and statement.targets == bindings and isinstance(statement.value, ast.Constant)
            and statement.value.value in ("platform:home-content:patch:v20:", "platform:home-content:patch:v21:")
        ):
            return statement.value.value
    raise FixtureError("candidate patch detail namespace is missing, ambiguous or unsupported")


async def _seed_candidate_redis(manifest: dict[str, object], fixture_dir: Path, patch_prefix: str) -> int:
    from redis.asyncio import Redis

    index, details = _read_public_fixture_payloads(manifest, fixture_dir)
    url = _candidate_redis_url()
    client = Redis.from_url(url, decode_responses=True)
    home = {
        "patches": [
            {
                "id": str(detail["id"]),
                "title": str(detail.get("title") or ""),
                "excerpt": str(detail.get("content") or "")[:300],
                "published_at": str(detail.get("published_at") or ""),
                "url": str(detail.get("url") or ""),
            }
            for detail in details
        ],
        "videos": [],
        "generated_at": datetime.now(UTC).isoformat(),
        "patches_available": True,
        "videos_available": False,
    }
    writes: dict[str, str] = {
        "platform:seo:patch-index:v1": json.dumps(index["patches"], ensure_ascii=False, separators=(",", ":")),
        "platform:home-content:v4": json.dumps(home, ensure_ascii=False, separators=(",", ":")),
        "platform:home-content:stale:v4": json.dumps(home, ensure_ascii=False, separators=(",", ":")),
        PATCH_ASSET_PENDING_RETRY_KEY: "pending",
    }
    for detail in details:
        writes[f"{patch_prefix}{detail['id']}"] = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
    try:
        if await client.dbsize() != 0:
            raise FixtureError("candidate Redis acquired keys before fixture seeding")
        async with client.pipeline(transaction=True) as pipeline:
            for key, value in writes.items():
                pipeline.set(key, value, ex=CANDIDATE_REDIS_KEY_TTL_SECONDS)
            await pipeline.execute()
        return len(writes)
    finally:
        await client.aclose()


async def _cleanup_candidate_redis(manifest: dict[str, object], fixture_dir: Path, patch_prefix: str) -> int:
    from redis.asyncio import Redis

    index, details = _read_public_fixture_payloads(manifest, fixture_dir)
    del index
    keys = [
        "platform:seo:patch-index:v1",
        "platform:home-content:patch-assets:v9",
        PATCH_ASSET_PENDING_RETRY_KEY,
        "platform:home-content:v4",
        "platform:home-content:stale:v4",
        *(f"{patch_prefix}{detail['id']}" for detail in details),
    ]
    client = Redis.from_url(_candidate_redis_url(), decode_responses=True)
    try:
        if not await client.info(section="server"):
            raise FixtureError("candidate Redis identity is unavailable during cleanup")
        if keys:
            await client.delete(*keys)
        remaining = 0
        for key in keys:
            remaining += int(bool(await client.exists(key)))
        return remaining
    finally:
        await client.aclose()


def _read_r893_snapshot() -> dict[str, bytes]:
    # Read only the reviewed checkout beside this helper, never the served archive.
    root = _R893_FIXTURE_ROOT
    details = root / "patch-details"
    if (
        root.resolve(strict=True) != root or details.is_symlink()
        or {p.name for p in root.iterdir()} != {"patch-index.json", "patch-details"}
        or {p.name for p in details.iterdir()} != {f"{patch_id}.json" for patch_id in _R893_DETAILS}
    ):
        raise FixtureError("retained public fixture inventory differs")
    sizes = {"patch-index.json": 269, **{f"patch-details/{k}.json": v for k, v in _R893_DETAILS.items()}}
    snapshot = {}
    for relative, size in sizes.items():
        fd = os.open(root / relative, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                raise FixtureError("retained public fixture file differs")
            body = stream.read(size + 1)
            if len(body) != size:
                raise FixtureError("retained public fixture size differs")
            snapshot[relative] = body
    return snapshot


def _verify_retained_manifests(payload: dict[str, object]) -> None:
    # Only the role's source and run marker differ from the original captures.
    # Both original receipts must authenticate all five JSON bodies and both live PNGs.
    for source, expected in _RETAINED_MANIFESTS.items():
        original = dict(payload, expected_source_sha=source, run_id="53174942996-1")
        if hashlib.sha256(_encode_private_json(original)).hexdigest() != expected:
            raise FixtureError("retained public fixture differs from its acceptance receipt")
    if datetime.now(UTC) >= _RETAINED_EXPIRES_AT:
        raise FixtureError("retained public fixture evidence expired")


def fetch_public(output_dir: Path, manifest_path: Path, expected_source_sha: str, run_id: str) -> None:
    with _public_fetch_stage("setup", "other"):
        if not SHA_RE.fullmatch(expected_source_sha) or not MARKER_RE.fullmatch(run_id):
            raise FixtureError("public fixture source or run binding is invalid")
        if not output_dir.is_absolute() or output_dir.is_symlink() or not manifest_path.is_absolute() or manifest_path.is_symlink():
            raise FixtureError("public fixture output paths must be absolute and nonsymlink")
        if output_dir.exists() and any(output_dir.iterdir()):
            raise FixtureError("public fixture directory must be empty")
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(output_dir, 0o700)
        if output_dir.stat().st_uid != os.geteuid() or stat.S_IMODE(output_dir.stat().st_mode) != 0o700:
            raise FixtureError("public fixture directory identity is invalid")
        if manifest_path.parent.resolve() != output_dir.resolve():
            raise FixtureError("public manifest must be inside the private fixture directory")

    snapshot = None
    total_bytes = 0
    with _public_fetch_stage("index", "structure"):
        try:
            index_bytes, _ = _fetch_public_bytes(
                PATCH_INDEX_URL,
                stage_code="index",
                max_bytes=MAX_PATCH_INDEX_BYTES,
                expected_content_type="application/json",
            )
        except _RetainedMaintenance:
            snapshot = _read_r893_snapshot()
            index_bytes = snapshot["patch-index.json"]
        total_bytes += len(index_bytes)
        try:
            index = json.loads(index_bytes.decode("utf-8"), object_pairs_hook=_strict_json_object)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise FixtureError("public patch index JSON is invalid") from exc
        if not isinstance(index, dict) or not isinstance(index.get("patches"), list) or len(index["patches"]) < 4:
            raise FixtureError("public patch index must contain four current entries")
        patch_ids: list[str] = []
        for entry in index["patches"][:4]:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not PATCH_ID_RE.fullmatch(entry["id"]):
                raise FixtureError("public patch index entry is invalid")
            patch_ids.append(entry["id"])
        if len(set(patch_ids)) != 4:
            raise FixtureError("public patch index contains duplicate current IDs")
        if snapshot is not None and patch_ids != list(_R893_DETAILS):
            raise FixtureError("retained public patch order differs")
        index_path = output_dir / "patch-index.json"
        _write_public_fixture(index_path, index_bytes, stage_code="index")

    patch_details: list[dict[str, str]] = []
    with _public_fetch_stage("detail", "structure"):
        detail_dir = output_dir / "patch-details"
        detail_dir.mkdir(mode=0o700)
    for patch_id in patch_ids:
        with _public_fetch_stage("detail", "structure"):
            relative = f"patch-details/{patch_id}.json"
            if snapshot is not None:
                detail_bytes = snapshot[relative]
            else:
                detail_bytes, _ = _fetch_public_bytes(
                    PATCH_DETAIL_URL.format(patch_id=patch_id),
                    stage_code="detail",
                    max_bytes=MAX_PATCH_DETAIL_BYTES,
                    expected_content_type="application/json",
                )
            total_bytes += len(detail_bytes)
            if total_bytes > MAX_PUBLIC_FIXTURE_BYTES:
                raise FixtureError("public content fixture exceeds aggregate bound", reason_code="size")
            try:
                detail = json.loads(detail_bytes.decode("utf-8"), object_pairs_hook=_strict_json_object)
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise FixtureError("public patch detail JSON is invalid") from exc
            if not isinstance(detail, dict) or detail.get("id") != patch_id or not isinstance(detail.get("sections"), list):
                raise FixtureError("public patch detail identity or shape is invalid")
            _write_public_fixture(output_dir / relative, detail_bytes, stage_code="detail")
            patch_details.append({"id": patch_id, "path": relative, "sha256": hashlib.sha256(detail_bytes).hexdigest()})

    image_probes: list[dict[str, object]] = []
    with _public_fetch_stage("image", "structure"):
        image_dir = output_dir / "images"
        image_dir.mkdir(mode=0o700)
    for probe_index, url in enumerate(IMAGE_PROBE_URLS):
        with _public_fetch_stage("image", "structure"):
            body, content_type = _fetch_public_bytes(
                url,
                stage_code="image",
                max_bytes=MAX_PROBE_IMAGE_BYTES,
                expected_content_type="image/png",
            )
            total_bytes += len(body)
            if total_bytes > MAX_PUBLIC_FIXTURE_BYTES:
                raise FixtureError("public image fixture exceeds aggregate bound", reason_code="size")
            if body[:8] != b"\x89PNG\r\n\x1a\n":
                raise FixtureError("public image probe bytes are invalid", reason_code="structure")
            relative = f"images/probe-{probe_index + 1}.png"
            _write_public_fixture(output_dir / relative, body, stage_code="image")
            image_probes.append({
                "url": url,
                "path": relative,
                "sha256": hashlib.sha256(body).hexdigest(),
                "content_type": content_type,
                "byte_length": len(body),
            })

    with _public_fetch_stage("manifest", "manifest"):
        indexed_ids = [record["id"] for record in patch_details]
        index_records = index["patches"][:4]
        if [entry["id"] for entry in index_records] != indexed_ids:
            raise FixtureError("patch details do not preserve index ordering")
        files = [{"path": "patch-index.json", "sha256": hashlib.sha256(index_bytes).hexdigest()}]
        files.extend({"path": item["path"], "sha256": item["sha256"]} for item in patch_details)
        files.extend({"path": str(item["path"]), "sha256": str(item["sha256"])} for item in image_probes)
        payload = {
            "schema_version": PUBLIC_MANIFEST_SCHEMA,
            "kind": "platform-candidate-public-patch-fixture",
            "expected_source_sha": expected_source_sha,
            "run_id": run_id,
            "source_id": PATCH_INDEX_URL,
            "patch_index_sha256": hashlib.sha256(index_bytes).hexdigest(),
            "patch_details": patch_details,
            "image_probes": image_probes,
            "payload_tree_sha256": _identity_digest({"files": sorted(files, key=lambda item: item["path"])}),
        }
        if snapshot is not None:
            _verify_retained_manifests(payload)
        try:
            _write_private_json(manifest_path, payload)
        except Exception as exc:
            raise FixtureError("public fixture manifest write failed", reason_code="write") from exc
        validate_public_manifest(manifest_path, output_dir)


def _candidate_database_url() -> str:
    raw = _required_env("PLATFORM_DATABASE_URL")
    parsed = urlsplit(raw)
    if (
        parsed.scheme != "postgresql+asyncpg"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or parsed.path != f"/{CANDIDATE_DATABASE_NAME}"
        or parsed.username != "platform_candidate"
        or parsed.query
        or parsed.fragment
    ):
        raise FixtureError(
            "database URL is outside the isolated candidate service",
            reason_code="database_url_contract",
        )
    return raw


def _candidate_user_insert_values(
    *,
    user_id: str,
    email: str,
    display_name: str,
    email_verified_at: datetime,
) -> dict[str, object]:
    """Return only columns shared by the baseline and candidate User schemas.

    The baseline acceptance harness comes from the target checkout while its
    database is still at the active release's Alembic head. Keep this INSERT
    independent of ORM columns introduced after that head.
    """

    return {
        "id": user_id,
        "email": email,
        "display_name": display_name,
        "status": "active",
        "email_verified_at": email_verified_at,
        "public_tournament_credits": 3,
        "private_tournament_credits": 3,
    }


def _candidate_player_profile_insert(*, user_id: str, display_name: str) -> TextClause:
    # Even a Core insert against PlayerProfile.__table__ includes client-side
    # defaults for visibility flags that do not exist on the baseline schema.
    from sqlalchemy import text

    return text(
        "INSERT INTO platform.player_profiles (user_id, display_name) "
        "VALUES (:user_id, :display_name)"
    ).bindparams(user_id=user_id, display_name=display_name)


def _candidate_redis_url() -> str:
    raw = _required_env("PLATFORM_REDIS_URL")
    parsed = urlsplit(raw)
    try:
        port = parsed.port
    except ValueError as exc:
        raise FixtureError(
            "Redis URL is outside the isolated candidate service",
            reason_code="redis_url_contract",
        ) from exc
    if (
        parsed.scheme != "redis"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or port not in {6379, 6380}
        or parsed.path != "/15"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise FixtureError("Redis URL is outside the isolated candidate service", reason_code="redis_url_contract")
    return raw


def _validate_postgres_identity(database: object, user: object, schema: object) -> None:
    if (database, user, schema) != (CANDIDATE_DATABASE_NAME, "platform_candidate", "platform"):
        raise FixtureError(
            "connected PostgreSQL identity does not match candidate fixture service",
            reason_code="database_service_identity",
        )


def _validate_postgres_server_endpoint(server_addr: object, server_port: object) -> None:
    expected_raw = os.environ.get("PLATFORM_CANDIDATE_POSTGRES_SERVER_ADDR", "")
    try:
        expected = ipaddress.ip_address(expected_raw)
    except ValueError as exc:
        raise FixtureError(
            "candidate PostgreSQL service endpoint binding is invalid",
            reason_code="postgres_service_endpoint",
        ) from exc
    if (
        not isinstance(expected, ipaddress.IPv4Address)
        or not any(expected in network for network in RFC1918_NETWORKS)
    ):
        raise FixtureError(
            "candidate PostgreSQL service endpoint binding is outside its private network",
            reason_code="postgres_service_endpoint",
        )
    try:
        actual = ipaddress.ip_address(server_addr) if isinstance(server_addr, str) else None
    except ValueError as exc:
        raise FixtureError(
            "connected PostgreSQL server endpoint is invalid",
            reason_code="postgres_service_endpoint",
        ) from exc
    if actual != expected or type(server_port) is not int or server_port != CANDIDATE_POSTGRES_PORT:
        raise FixtureError(
            "connected PostgreSQL server endpoint does not match the job-owned service",
            reason_code="postgres_service_endpoint",
        )


async def _verify_services(*, require_empty_redis: bool) -> tuple[dict[str, object], dict[str, object]]:
    from redis.asyncio import Redis
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    database_url = _candidate_database_url()
    redis_url = _candidate_redis_url()
    engine = create_async_engine(database_url, connect_args={"server_settings": {"search_path": "platform"}})
    redis_client = Redis.from_url(redis_url, decode_responses=True)
    try:
        try:
            async with engine.connect() as connection:
                row = (await connection.execute(text(
                    "SELECT current_database(), current_user, current_schema(), "
                    "host(inet_server_addr()), inet_server_port(), current_setting('server_version_num')"
                ))).one()
        except FixtureError:
            raise
        except Exception as exc:
            raise FixtureError(
                "candidate PostgreSQL service query failed",
                reason_code="postgres_service_unavailable",
            ) from exc
        pg = {
            "database": row[0],
            "user": row[1],
            "schema": row[2],
            "server_addr": row[3],
            "server_port": row[4],
            "server_version_num": row[5],
        }
        _validate_postgres_identity(pg["database"], pg["user"], pg["schema"])
        _validate_postgres_server_endpoint(pg["server_addr"], pg["server_port"])
        try:
            info = await redis_client.info(section="server")
            client_info = await redis_client.client_info()
            key_count = await redis_client.dbsize()
        except FixtureError:
            raise
        except Exception as exc:
            raise FixtureError(
                "candidate Redis service query failed",
                reason_code="redis_service_unavailable",
            ) from exc
        try:
            redis_db = int(client_info.get("db", -1))
        except (TypeError, ValueError):
            redis_db = -1
        redis = {
            "run_id": info.get("run_id"),
            "version": info.get("redis_version"),
            "db": redis_db,
            "key_count": key_count,
        }
        if not isinstance(redis["run_id"], str) or not re.fullmatch(r"[a-f0-9]{40}", redis["run_id"]):
            raise FixtureError("Redis server run identity is unavailable", reason_code="redis_server_identity")
        if redis["db"] != 15 or (require_empty_redis and redis["key_count"] != 0):
            raise FixtureError("Redis database identity or initial emptiness is invalid", reason_code="redis_namespace")
        return pg, redis
    finally:
        await redis_client.aclose()
        await engine.dispose()


async def prepare(marker: str, receipt_path: Path) -> None:
    with _prepare_failure_stage("prepare_imports"):
        from sqlalchemy import insert, select
        from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
        from python_packages.platform_infra.models import DeadlockProfile, User, UserSession
        from python_packages.platform_infra.security import new_session_token, session_token_digest

    with _prepare_failure_stage("prepare_request_validation"):
        try:
            source_sha = _required_env("PLATFORM_CANDIDATE_SOURCE_SHA")
        except FixtureError as exc:
            raise FixtureError(
                "candidate source identity is unavailable",
                reason_code="candidate_source_identity",
            ) from exc
        if not SHA_RE.fullmatch(source_sha):
            raise FixtureError("candidate source identity is invalid", reason_code="candidate_source_identity")
        if not receipt_path.is_absolute() or receipt_path.exists() or receipt_path.is_symlink():
            raise FixtureError(
                "candidate setup intent receipt path must be absolute and fresh",
                reason_code="receipt_path",
            )
        try:
            session_path = _absolute_private_path("PLATFORM_CANDIDATE_SESSION_FILE")
        except FixtureError as exc:
            raise FixtureError("session bootstrap path is invalid", reason_code="session_path") from exc
        if session_path.exists() or session_path.is_symlink():
            raise FixtureError("session bootstrap path already exists", reason_code="session_path")
    with _prepare_failure_stage("prepare_service_probe"):
        pg_identity, redis_identity = await _verify_services(require_empty_redis=True)
    with _prepare_failure_stage("prepare_public_manifest"):
        try:
            public_fixture_dir = Path(_required_env("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR"))
            public_manifest_path = Path(_required_env("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST"))
        except FixtureError as exc:
            raise FixtureError(
                "public source fixture path binding is unavailable",
                reason_code="public_fixture_paths",
            ) from exc
        if not public_fixture_dir.is_absolute() or not public_manifest_path.is_absolute():
            raise FixtureError("public source fixture paths must be absolute", reason_code="public_fixture_paths")
        try:
            public_manifest, public_manifest_sha = validate_public_manifest(
                public_manifest_path, public_fixture_dir
            )
        except Exception as exc:
            raise FixtureError(
                "public source fixture manifest validation failed",
                reason_code="public_manifest_validation",
            ) from exc
        if public_manifest.get("expected_source_sha") != source_sha or public_manifest.get("run_id") != marker:
            raise FixtureError(
                "public source fixture does not match candidate source and run",
                reason_code="public_manifest_binding",
            )
    with _prepare_failure_stage("prepare_request_validation"):
        patch_prefix = _candidate_patch_detail_prefix()
        user_ids = _candidate_user_ids(marker)
        email_prefix = f"candidate-{marker}-"
        receipt = {
            "schema_version": RECEIPT_SCHEMA,
            "setup_phase": "preparing",
            "marker": marker,
            "source_sha": source_sha,
            "public_fixture_manifest_sha256": public_manifest_sha,
            "public_source_id": public_manifest["source_id"],
            "postgres_identity_digest": _identity_digest(pg_identity),
            "redis_identity_digest": _identity_digest({key: redis_identity[key] for key in ("run_id", "version", "db")}),
            "session_file_sha256": hashlib.sha256(b"").hexdigest(),
            "created_counts": {
                "users": len(ROLES), "sessions": CANDIDATE_SESSION_COUNT, "player_profiles": len(ROLES),
                "deadlock_profiles": len(ROLES), "tournaments": 0, "redis_keys": 8,
            },
            "cleanup": None,
        }
    with _prepare_failure_stage("prepare_receipt_write"):
        _write_private_json(receipt_path, receipt)
    with _prepare_failure_stage("prepare_database_setup"):
        engine = create_async_engine(
            _candidate_database_url(),
            connect_args={"server_settings": {"search_path": "platform"}},
        )
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
    tokens_by_project: dict[str, dict[str, str]] = {
        project: {} for project in CANDIDATE_QA_PROJECTS
    }
    expires = datetime.now(UTC) + timedelta(minutes=45)
    try:
        with _prepare_failure_stage("prepare_database_query_commit"):
            async with session_factory() as session:
                existing_ids = (await session.execute(select(User.id).where(User.id.in_(user_ids)))).scalars().all()
                existing_emails = (await session.execute(select(User.id).where(User.email.like(f"{email_prefix}%@{CANDIDATE_EMAIL_DOMAIN}")))).scalars().all()
                if existing_ids or existing_emails:
                    raise FixtureError("candidate fixture marker is already present")
                for index, role in enumerate(ROLES):
                    user_id = user_ids[index]
                    display_name = f"Candidate-{marker}-{role}"[:40]
                    await session.execute(
                        insert(User.__table__).values(
                            _candidate_user_insert_values(
                                user_id=user_id,
                                email=f"{email_prefix}{role}@{CANDIDATE_EMAIL_DOMAIN}",
                                display_name=display_name,
                                email_verified_at=datetime.now(UTC),
                            )
                        )
                    )
                    await session.execute(
                        _candidate_player_profile_insert(user_id=user_id, display_name=display_name)
                    )
                    session.add(DeadlockProfile(
                        user_id=user_id,
                        rank="Phantom",
                        subrank=1,
                        playtime="1501-2000",
                        roles=list(CANDIDATE_PROFILE_DEFAULT_ROLES),
                        pool=["Abrams", "Apollo", "Bebop"],
                    ))
                    for project in CANDIDATE_QA_PROJECTS:
                        token = new_session_token()
                        tokens_by_project[project][role] = token
                        session.add(UserSession(
                            id=_candidate_session_id(marker, project, role),
                            user_id=user_id,
                            token_digest=session_token_digest(token),
                            ip_address="127.0.0.1",
                            user_agent="candidate-qa-fixture",
                            expires_at=expires,
                        ))
                await session.commit()

        with _prepare_failure_stage("prepare_redis_seed"):
            redis_key_count = await _seed_candidate_redis(public_manifest, public_fixture_dir, patch_prefix)
        with _prepare_failure_stage("prepare_session_receipt"):
            payload = _candidate_session_file_payload(
                marker=marker,
                source_sha=source_sha,
                created_at=datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                expires_at=expires.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
                tokens_by_project=tokens_by_project,
            )
            receipt["session_file_sha256"] = hashlib.sha256(_encode_private_json(payload)).hexdigest()
            receipt["setup_phase"] = "session-committing"
            _replace_private_json(receipt_path, receipt)
            _write_private_json(session_path, payload)
            receipt["created_counts"]["redis_keys"] = redis_key_count  # type: ignore[index]
            receipt.pop("setup_phase", None)
            _replace_private_json(receipt_path, receipt)
    except BaseException as setup_error:
        with _prepare_failure_stage("prepare_rollback", wrap_fixture_error=True):
            await _rollback_failed_setup(marker, receipt_path, session_path, engine)
        raise setup_error
    finally:
        with _prepare_failure_stage("prepare_engine_cleanup"):
            await engine.dispose()


async def cleanup(marker: str, receipt_path: Path) -> None:
    from sqlalchemy import delete, func, select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from python_packages.platform_infra.models import AuditLog, DeadlockProfile, PlayerProfile, Tournament, User, UserSession

    receipt = _read_private_json(receipt_path)
    if receipt.get("schema_version") != RECEIPT_SCHEMA or receipt.get("marker") != marker or receipt.get("source_sha") != _required_env("PLATFORM_CANDIDATE_SOURCE_SHA"):
        raise FixtureError("fixture receipt identity does not match cleanup request")
    patch_prefix = _candidate_patch_detail_prefix()
    user_ids = _candidate_user_ids(marker)
    session_cleanup_condition = _candidate_session_cleanup_condition(marker)
    engine = create_async_engine(_candidate_database_url(), connect_args={"server_settings": {"search_path": "platform"}})
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    session_path = Path(_required_env("PLATFORM_CANDIDATE_SESSION_FILE"))
    if not session_path.is_absolute():
        raise FixtureError("session bootstrap path must be absolute")
    session_file_initially_present = session_path.exists() and not session_path.is_symlink()
    public_fixture_dir = Path(_required_env("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_DIR"))
    public_manifest_path = Path(_required_env("PLATFORM_CANDIDATE_PUBLIC_FIXTURE_MANIFEST"))
    absence: dict[str, int] = {}
    status = "failed"
    try:
        pg_identity, redis_identity = await _verify_services(require_empty_redis=False)
        if (
            receipt.get("postgres_identity_digest") != _identity_digest(pg_identity)
            or receipt.get("redis_identity_digest") != _identity_digest({key: redis_identity[key] for key in ("run_id", "version", "db")})
        ):
            raise FixtureError("candidate services changed since fixture preparation")
        public_manifest, public_manifest_sha = validate_public_manifest(public_manifest_path, public_fixture_dir)
        if (
            public_manifest.get("expected_source_sha") != receipt.get("source_sha")
            or public_manifest.get("run_id") != marker
            or public_manifest_sha != receipt.get("public_fixture_manifest_sha256")
            or public_manifest.get("source_id") != receipt.get("public_source_id")
        ):
            raise FixtureError("public source fixture changed after preparation")
        session_binding_valid = _session_file_matches_receipt(receipt, session_path, marker, str(receipt.get("source_sha", "")), session_file_initially_present)
        tournament_cleanup_conditions = _candidate_tournament_cleanup_conditions(marker)
        async with session_factory() as session:
            tournaments = (await session.execute(select(Tournament.id).where(
                *tournament_cleanup_conditions,
            ))).scalars().all()
            tournament_ids = list(tournaments)
            await session.execute(delete(AuditLog).where(
                (AuditLog.actor_user_id.in_(user_ids))
                | (AuditLog.subject_id.in_([*user_ids, *tournament_ids]))
            ))
            if tournament_ids:
                await session.execute(delete(Tournament).where(Tournament.id.in_(tournament_ids)))
            await session.execute(delete(UserSession).where(session_cleanup_condition))
            await session.execute(delete(User).where(User.id.in_(user_ids)))
            await session.commit()

        async with session_factory() as session:
            absence = {
                "users": int((await session.execute(select(func.count()).select_from(User).where(User.id.in_(user_ids)))).scalar_one()),
                "sessions": int((await session.execute(select(func.count()).select_from(UserSession).where(session_cleanup_condition))).scalar_one()),
                "player_profiles": int((await session.execute(select(func.count()).select_from(PlayerProfile).where(PlayerProfile.user_id.in_(user_ids)))).scalar_one()),
                "deadlock_profiles": int((await session.execute(select(func.count()).select_from(DeadlockProfile).where(DeadlockProfile.user_id.in_(user_ids)))).scalar_one()),
                "tournaments": int((await session.execute(select(func.count()).select_from(Tournament).where(
                    *tournament_cleanup_conditions,
                ))).scalar_one()),
                "audit_logs": int((await session.execute(select(func.count()).select_from(AuditLog).where(
                    (AuditLog.actor_user_id.in_(user_ids))
                    | (AuditLog.subject_id.in_([*user_ids, *tournament_ids]))
                ))).scalar_one()),
            }
        absence["redis_keys"] = await _cleanup_candidate_redis(public_manifest, public_fixture_dir, patch_prefix)
        if any(absence.values()):
            raise FixtureError("candidate fixture absence proof is nonzero")
        status = "passed" if session_binding_valid else "failed"
        created_counts = receipt.get("created_counts")
        if isinstance(created_counts, dict):
            created_counts["tournaments"] = len(tournament_ids)
    finally:
        try:
            session_info = session_path.lstat()
            if session_info.st_uid == os.geteuid() and (stat.S_ISREG(session_info.st_mode) or stat.S_ISLNK(session_info.st_mode)):
                session_path.unlink()
            else:
                status = "failed"
        except FileNotFoundError:
            pass
        if session_path.exists() or session_path.is_symlink():
            status = "failed"
        await engine.dispose()
        receipt["cleanup"] = {
            "status": status,
            "exact_created_rows_absent": status == "passed" and not any(absence.values()),
            "absence_counts": absence,
            "session_file_absent": not session_path.exists() and not session_path.is_symlink(),
        }
        _replace_private_json(receipt_path, receipt)


async def _rollback_failed_setup(marker: str, receipt_path: Path, session_path: Path, engine: object) -> None:
    disk_receipt = _read_private_json(receipt_path)
    disk_receipt["setup_phase"] = "setup-failed"
    _replace_private_json(receipt_path, disk_receipt)
    try:
        await engine.dispose()  # type: ignore[attr-defined]
        await cleanup(marker, receipt_path)
    except BaseException as cleanup_error:
        try:
            disk_receipt = _read_private_json(receipt_path)
            if disk_receipt.get("cleanup") is None:
                disk_receipt["cleanup"] = {
                    "status": "failed",
                    "exact_created_rows_absent": False,
                    "absence_counts": {},
                    "session_file_absent": not session_path.exists() and not session_path.is_symlink(),
                }
                _replace_private_json(receipt_path, disk_receipt)
        except BaseException as evidence_error:
            raise FixtureError("candidate setup rollback failure evidence could not be recorded") from evidence_error
        raise FixtureError("candidate setup failed and rollback could not prove cleanup") from cleanup_error


def finalize_report(receipt_path: Path, report_path: Path, session_path: Path, source_sha: str, marker: str) -> None:
    if not session_path.is_absolute() or source_sha != _required_env("PLATFORM_CANDIDATE_SOURCE_SHA") or marker != _required_env("PLATFORM_CANDIDATE_RUN_ID"):
        raise FixtureError("final report inputs do not match candidate run")
    receipt = _read_private_json(receipt_path)
    report = _read_private_json(report_path)
    session_absent = not session_path.exists() and not session_path.is_symlink()
    cleanup = receipt.get("cleanup")
    counts = report.get("test_counts")
    expected_journeys = list(REPORT_JOURNEYS)
    report_valid = (
        set(report) == {"schema_version", "status", "source_sha", "release_slug", "run_id", "test_counts", "test_identity_sha256", "journeys", "public_fixture_manifest_sha256", "public_source_id", "cleanup_receipt_sha256"}
        and report.get("schema_version") == 1
        and report.get("source_sha") == source_sha
        and report.get("run_id") == marker
        and report.get("public_fixture_manifest_sha256") == receipt.get("public_fixture_manifest_sha256")
        and re.fullmatch(r"[a-f0-9]{64}", str(report.get("public_fixture_manifest_sha256"))) is not None
        and report.get("public_source_id") == PATCH_INDEX_URL
        and report.get("public_source_id") == receipt.get("public_source_id")
        and isinstance(report.get("release_slug"), str)
        and report.get("release_slug")
        and report.get("journeys") == expected_journeys
        and isinstance(counts, dict)
        and set(counts) == {"total", "passed", "failed", "skipped", "flaky"}
        and all(type(value) is int for value in counts.values())
        and counts.get("total") == len(expected_journeys)
        and counts.get("passed") == len(expected_journeys)
        and counts.get("failed") == 0
        and counts.get("skipped") == 0
        and counts.get("flaky") == 0
        and re.fullmatch(r"[a-f0-9]{64}", str(report.get("test_identity_sha256"))) is not None
        and report.get("status") == "passed"
    )
    absence = cleanup.get("absence_counts") if isinstance(cleanup, dict) else None
    created_counts = receipt.get("created_counts")
    cleanup_valid = (
        set(receipt) == {"schema_version", "marker", "source_sha", "public_fixture_manifest_sha256", "public_source_id", "postgres_identity_digest", "redis_identity_digest", "session_file_sha256", "created_counts", "cleanup"}
        and receipt.get("schema_version") == RECEIPT_SCHEMA
        and receipt.get("marker") == marker
        and receipt.get("source_sha") == source_sha
        and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("public_fixture_manifest_sha256"))) is not None
        and receipt.get("public_source_id") == PATCH_INDEX_URL
        and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("postgres_identity_digest"))) is not None
        and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("redis_identity_digest"))) is not None
        and re.fullmatch(r"[a-f0-9]{64}", str(receipt.get("session_file_sha256"))) is not None
        and isinstance(cleanup, dict)
        and set(cleanup) == {"status", "exact_created_rows_absent", "absence_counts", "session_file_absent"}
        and cleanup.get("status") == "passed"
        and cleanup.get("exact_created_rows_absent") is True
        and cleanup.get("session_file_absent") is True
        and isinstance(absence, dict)
        and isinstance(created_counts, dict)
        and set(created_counts) == {"users", "sessions", "player_profiles", "deadlock_profiles", "tournaments", "redis_keys"}
        and all(type(value) is int and value >= 0 for value in created_counts.values())
        and created_counts.get("users") == len(ROLES)
        and created_counts.get("sessions") == CANDIDATE_SESSION_COUNT
        and created_counts.get("player_profiles") == len(ROLES)
        and created_counts.get("deadlock_profiles") == len(ROLES)
        and created_counts.get("redis_keys") == 8
        and created_counts.get("tournaments") == 2
        and set(absence) == {"users", "sessions", "player_profiles", "deadlock_profiles", "tournaments", "audit_logs", "redis_keys"}
        and all(type(value) is int and value == 0 for value in absence.values())
    )
    if (
        not report_valid
        or not cleanup_valid
        or not session_absent
    ):
        report["status"] = "failed"
    report["cleanup_receipt_sha256"] = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
    _replace_private_json(report_path, report)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "cleanup"):
        item = sub.add_parser(name)
        item.add_argument("--marker", required=True)
        item.add_argument("--receipt", required=True, type=Path)
    finalize = sub.add_parser("finalize-report")
    finalize.add_argument("--receipt", required=True, type=Path)
    finalize.add_argument("--report", required=True, type=Path)
    finalize.add_argument("--expected-source-sha", required=True)
    finalize.add_argument("--expected-marker", required=True)
    finalize.add_argument("--session-file", required=True, type=Path)
    fetch = sub.add_parser("fetch-public")
    fetch.add_argument("--output-dir", required=True, type=Path)
    fetch.add_argument("--manifest", required=True, type=Path)
    fetch.add_argument("--expected-source-sha", required=True)
    fetch.add_argument("--run-id", required=True)
    args = parser.parse_args()
    try:
        if args.command == "fetch-public":
            fetch_public(args.output_dir, args.manifest, args.expected_source_sha, args.run_id)
        elif args.command == "finalize-report":
            if not SHA_RE.fullmatch(args.expected_source_sha) or not MARKER_RE.fullmatch(args.expected_marker):
                raise FixtureError("final report binding is invalid")
            finalize_report(args.receipt, args.report, args.session_file, args.expected_source_sha, args.expected_marker)
        else:
            if not MARKER_RE.fullmatch(args.marker):
                raise FixtureError("candidate fixture marker is invalid", reason_code="candidate_marker")
            if not args.receipt.is_absolute() or args.receipt.is_symlink():
                raise FixtureError("receipt path must be an absolute non-symlink path", reason_code="receipt_path")
            if args.command == "prepare":
                asyncio.run(prepare(args.marker, args.receipt))
            else:
                asyncio.run(cleanup(args.marker, args.receipt))
        return 0
    except Exception as exc:
        print(_safe_failure_line(args.command, exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
