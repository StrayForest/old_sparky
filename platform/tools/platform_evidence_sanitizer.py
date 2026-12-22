#!/usr/bin/env python3
"""Closed-schema helpers for load and live-QA evidence.

The load/QA producers receive paths, headers and correlation material because
they need them while making a request.  This module is the boundary between
that transient state and anything written to a report, log or CI artifact.
Unknown values deliberately collapse to ``other``; this is preferable to
trying to redact arbitrary input after it has already become evidence.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
from pathlib import Path
import re
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit


CAPACITY_ATTRIBUTION_LAG_FLOOR_MS = 2.0
SAFE_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
SAFE_ROUTE_CLASSES = frozenset(
    {
        "auth_bootstrap",
        "auth_csrf",
        "auth_session",
        "auth_logout",
        "users_me",
        "profiles_me",
        "profile_deadlock",
        "profile_dream_slots",
        "tournaments_collection",
        "tournament_detail",
        "tournament_workspace",
        "tournament_bracket",
        "tournament_participants",
        "ready_check_state",
        "ready_vote",
        "ready_lock",
        "auto_assignment",
        "tournament_page",
        "other",
    }
)
SAFE_ERROR_CLASSES = frozenset(
    {
        "none",
        "timeout",
        "transport",
        "http_error",
        "unexpected_status",
        "auth",
        "rate_limited",
        "validation",
        "server_error",
        "other",
    }
)
SAFE_CF_ERROR_CLASSES = frozenset(
    {"none", "cf_520", "cf_521", "cf_522", "cf_523", "cf_524", "origin", "other"}
)
PUBLIC_FAILURE_STAGE_CLASSES = frozenset(
    {"connect_or_request_write", "response_headers", "body_receive", "unknown", "other"}
)
PUBLIC_TRANSPORT_ERROR_CODES = frozenset(
    {
        "timeout",
        "dns_resolution",
        "tls",
        "remote_disconnect",
        "incomplete_response",
        "http_protocol",
        "connection_reset",
        "connection_refused",
        "connection_aborted",
        "broken_pipe",
        "network_unreachable",
        "host_unreachable",
        "not_connected",
        "url_error",
        "os_error",
        "other",
    }
)
SAFE_BACKENDS = frozenset({"api", "web", "worker", "qa", "observer", "postgres", "other"})
SAFE_PROFILE_SIGNAL_REASONS = frozenset(
    {
        "uid_unavailable",
        "invalid_pid",
        "worker_missing",
        "identity_mismatch",
        "pidfd_unavailable",
        "pidfd_open_failed",
        "pidfd_send_failed",
    }
)
SAFE_PROFILE_FUNCTION_NAME_RE = re.compile(
    r"(?:[A-Za-z_][A-Za-z0-9_]*|<[A-Za-z_][A-Za-z0-9_]*>)"
    r"(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|<[A-Za-z_][A-Za-z0-9_]*>))*"
)
SAFE_WAIT_STATES = frozenset(
    {"active", "idle", "lock", "io", "lwlock", "client", "ipc", "timeout", "other"}
)
SAFE_PHASES = frozenset(
    {
        "auth",
        "register",
        "tournament",
        "participants",
        "ready",
        "assignment",
        "bracket",
        "workspace",
        "read_mix",
        "primary",
        "duplicate",
        "state",
        "ramp",
        "capacity_ramp",
        "manual_refresh",
        "authenticated_page_load",
        "registration_join", "registration_close", "ready_start", "ready_deadline", "ready_vote",
        "ready_close", "captain_start", "assignment_queue", "assignment_poll",
        "assignment_publish", "assignment_lock", "roster_detail", "initial_bracket",
        "initial_conditional", "teammate_profile", "opponent_profile", "tournament_start",
        "completed_workspace",
        *(f"{operation}_round_{number}" for operation in ("score", "graph", "conditional") for number in range(1, 7)),
        "write_burst",
        "close_a",
        "keepalive_b",
        "keepalive_c",
        "close_d",
        "write_external_vote_close_a",
        "write_external_vote_keepalive_b",
        "write_external_vote_keepalive_c",
        "write_external_vote_close_d",
        "page_load",
        "other",
    }
)
SAFE_ROUTE_TEMPLATES = {
    "auth_bootstrap": "/auth/bootstrap",
    "auth_csrf": "/auth/csrf",
    "auth_session": "/auth/session",
    "auth_logout": "/auth/logout",
    "users_me": "/users/me",
    "profiles_me": "/profiles/me",
    "profile_deadlock": "/profiles/me/deadlock",
    "profile_dream_slots": "/profiles/me/deadlock/dream-slots",
    "tournaments_collection": "/tournaments",
    "tournament_detail": "/tournaments/{slug}",
    "tournament_workspace": "/tournaments/{slug}/workspace",
    "tournament_bracket": "/tournaments/{slug}/bracket",
    "tournament_participants": "/tournaments/{slug}/participants",
    "ready_check_state": "/tournaments/{slug}/deadlock/ready-check",
    "ready_vote": "/tournaments/{slug}/deadlock/ready-check/vote",
    "ready_lock": "/tournaments/{slug}/deadlock/ready-check/lock",
    "auto_assignment": "/tournaments/{slug}/deadlock/assignment",
    "tournament_page": "/tournaments/{slug}",
    "other": "/other",
}
SAFE_STAGE_NAMES = frozenset(
    {
        "http_request_start",
        "auth_bootstrap",
        "auth_bootstrap_fetch",
        "auth_http_fetch",
        "auth_body_parse",
        "auth_projection",
        "auth_session",
        "tournament_detail",
        "tournament_detail_data_ready",
        "tournament_workspace",
        "internal_read_admission_wait",
        "workspace_http_fetch",
        "workspace_body_parse",
        "workspace_projection",
        "proxy_start",
        "proxy_to_root_layout_start",
        "request_to_proxy",
        "request_start",
        "root_layout_start",
        "root_layout",
        "ready_check",
        "ready_vote",
        "assignment",
        "page_component",
        "response_stream_start",
        "first_body_write_attempt",
        "response_finish",
        "response_close",
        "response_error",
        "response",
        "other",
    }
)

SAFE_OUTCOMES = frozenset(
    {
        "ok",
        "error",
        "timeout",
        "shed",
        "hit",
        "miss",
        "read_error",
        "write_error",
        "read_write_error",
        "build_error",
        "other",
    }
)

_DYNAMIC_SEGMENT = r"[^/]+"
_ROUTE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^auth/bootstrap$"), "auth_bootstrap"),
    (re.compile(r"^auth/csrf$"), "auth_csrf"),
    (re.compile(r"^auth/session$"), "auth_session"),
    (re.compile(r"^auth/logout$"), "auth_logout"),
    (re.compile(r"^users/me$"), "users_me"),
    (re.compile(r"^profiles/me$"), "profiles_me"),
    (re.compile(r"^profiles/me/deadlock$"), "profile_deadlock"),
    (re.compile(r"^profiles/me/deadlock/dream-slots$"), "profile_dream_slots"),
    (re.compile(r"^tournaments$"), "tournaments_collection"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}$"), "tournament_detail"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/workspace$"), "tournament_workspace"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/bracket(?:/[^/]*)?$"), "tournament_bracket"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/participants$"), "tournament_participants"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/(?:join|invites?)$"), "tournament_participants"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/status$"), "tournament_detail"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/deadlock/ready-check$"), "ready_check_state"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/deadlock/ready-check/(?:start|close|captain-round(?:/start)?)$"), "ready_check_state"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/deadlock/ready-check/vote$"), "ready_vote"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/deadlock/ready-check/lock$"), "ready_lock"),
    (re.compile(rf"^tournaments/{_DYNAMIC_SEGMENT}/deadlock/assignment(?:/[^/]*)?$"), "auto_assignment"),
)


def _path_without_query(value: Any) -> str:
    """Return a path for matching only; never return it as evidence."""

    if not isinstance(value, str):
        return ""
    candidate = value.split("?", 1)[0].split("#", 1)[0]
    if "://" in candidate:
        try:
            candidate = urlsplit(candidate).path
        except ValueError:
            return ""
    return candidate


def safe_route_class(path: Any, *, page: bool = False) -> str:
    """Map a request path to a closed route class, with no path echo."""

    candidate = _path_without_query(path).strip()
    if page:
        if re.fullmatch(r"/tournaments/[^/]+", candidate):
            return "tournament_page"
        if re.fullmatch(r"/tournaments/[^/]+/workspace", candidate):
            return "tournament_workspace"
        return "other"
    candidate = candidate.lstrip("/")
    if candidate.startswith("api/v1/"):
        candidate = candidate[7:]
    elif candidate == "api/v1":
        candidate = ""
    for pattern, route_class in _ROUTE_RULES:
        if pattern.fullmatch(candidate):
            return route_class
    # The browser page route is accepted in server access logs as well.
    if re.fullmatch(r"tournaments/[^/]+", candidate):
        return "tournament_page"
    if re.fullmatch(r"tournaments/[^/]+/workspace", candidate):
        return "tournament_workspace"
    return "other"


def safe_method(value: Any) -> str:
    method = str(value or "").upper()
    return method if method in SAFE_METHODS else "OTHER"


def safe_route_key(method: Any, path: Any, *, page: bool = False) -> str:
    return f"{safe_method(method)} {safe_route_class(path, page=page)}"


def safe_route_template(path: Any, *, page: bool = False) -> str:
    """Return a fixed route template without a user-controlled segment."""

    return SAFE_ROUTE_TEMPLATES[safe_route_class(path, page=page)]


def safe_status(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        status = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return status if 0 <= status <= 599 else 0


def safe_phase(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_")
    if raw in SAFE_PHASES:
        return raw
    # Read-mix concurrency ramps use a stable producer-owned phase shape.
    # Preserve the bounded stage value so public timing windows remain
    # distinguishable, without accepting arbitrary labels or values beyond
    # the runner's closed concurrency limit.
    for prefix in ("scale_external_read_mix_c", "read_mix_c"):
        if raw.startswith(prefix):
            suffix = raw[len(prefix) :]
            if re.fullmatch(r"[1-9][0-9]{0,2}", suffix):
                concurrency = int(suffix)
                if concurrency <= 512:
                    return f"read_mix_c{concurrency}"
            return "other"
    if re.fullmatch(r"rate_[0-9]{1,4}", raw):
        return raw if int(raw.split("_", 1)[1]) <= 10_000 else "other"
    if raw in {
        "normal_before",
        "burst",
        "normal_after",
        "lifecycle_capacity_low",
        "lifecycle_capacity_mid",
        "lifecycle_capacity_high",
    }:
        return raw
    for prefix, phase in (
        ("write", "write_burst"),
        ("ready", "ready"),
        ("assign", "assignment"),
        ("bracket", "bracket"),
        ("workspace", "workspace"),
        ("auth", "auth"),
        ("register", "register"),
        ("participant", "participants"),
        ("read", "read_mix"),
        ("page", "page_load"),
        ("manual", "page_load"),
    ):
        if raw.startswith(prefix):
            return phase
    return "other"


def safe_stage(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_")
    return raw if raw in SAFE_STAGE_NAMES else "other"


def safe_outcome(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_")
    return raw if raw in SAFE_OUTCOMES else "other"


def safe_error_class(value: Any, *, status: Any = 0) -> str:
    raw = str(value or "").strip().lower()
    numeric_status = safe_status(status)
    if numeric_status == 408 or numeric_status == 504 or "timeout" in raw or "timedout" in raw:
        return "timeout"
    if numeric_status == 429 or "rate" in raw or "overload" in raw or "busy" in raw:
        return "rate_limited"
    if (
        numeric_status in {401, 403}
        or (
            raw != "authoritative_state_mismatch"
            and ("auth" in raw or "csrf" in raw)
        )
    ):
        return "auth"
    if 400 <= numeric_status <= 499:
        return "validation" if numeric_status in {400, 404, 409, 422} else "http_error"
    if numeric_status >= 500:
        return "server_error"
    if "transport" in raw or "connection" in raw or "urlerror" in raw:
        return "transport"
    if "http" in raw or "status" in raw:
        return "http_error"
    if raw in {"", "none", "ok", "success"}:
        return "none"
    return "other"


def sanitize_public_load_report(value: Any, artifact_type: str) -> Any:
    """Compatibility wrapper requiring an explicit closed artifact schema."""

    return project_public_artifact(artifact_type, value)


def safe_cf_error_class(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if not raw or raw in {"-", "none", "ok"}:
        return "none"
    if raw in {"520", "cf_520"}:
        return "cf_520"
    if raw in {"521", "cf_521"}:
        return "cf_521"
    if raw in {"522", "cf_522"}:
        return "cf_522"
    if raw in {"523", "cf_523"}:
        return "cf_523"
    if raw in {"524", "cf_524"}:
        return "cf_524"
    if raw in {"origin", "origin_error", "origin_failure", "connection_failure", "origin_timeout"}:
        return "origin"
    return "other"


def safe_backend(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"api", "deadlock-api", "oldsparky-api", "platform-api"} or "gunicorn" in raw:
        return "api"
    if raw in {"web", "deadlock-web", "platform-web", "next-server"} or "next" in raw:
        return "web"
    if raw in {
        "worker",
        "deadlock-worker",
        "oldsparky-worker",
        "celery",
        "platform-worker",
    }:
        return "worker"
    if raw in {"qa", "production-qa", "load"}:
        return "qa"
    if raw in {"observer", "external-load-observer"}:
        return "observer"
    if raw in {"postgres", "postgresql", "database", "db"}:
        return "postgres"
    return "other"


def safe_wait_state(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("_", "")
    if not raw or raw in {"-", "none"}:
        return "other"
    if raw == "active":
        return "active"
    if raw == "idle" or raw.startswith("idleintransaction"):
        return "idle"
    for token, normalized in (
        ("lock", "lock"),
        ("io", "io"),
        ("lwlock", "lwlock"),
        ("client", "client"),
        ("ipc", "ipc"),
        ("timeout", "timeout"),
    ):
        if token in raw:
            return normalized
    return "other"


def safe_query_category(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_")
    allowed = {
        "auth": "auth",
        "bootstrap": "auth",
        "read": "read",
        "write": "write",
        "ready_vote": "ready_vote",
        "assignment": "assignment",
        "other": "other",
    }
    return allowed.get(raw, "other")


def finite_number(value: Any, *, maximum: float = 1_000_000_000_000.0) -> float | None:
    # Public numeric fields are accepted only when the producer supplied a
    # JSON number. Coercing arbitrary strings would make the projector a
    # permissive parser and could preserve attacker-owned data under an
    # allowlisted key.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or number > maximum:
        return None
    return number


def safe_int(value: Any, *, maximum: int = 1_000_000_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number <= maximum else None


def _safe_numeric_map_key(value: Any, *, maximum: int) -> int | None:
    """Parse a bounded JSON object key without treating it as a metric."""

    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 0 <= number <= maximum else None


PUBLIC_ARTIFACT_TYPES = frozenset(
    {"external_load", "server_observability", "timeout_diagnostics"}
)

# Text emitted by a failed load/QA command is hostile input.  Keep the reader
# bounded even when the producer hangs, emits one giant line, or never emits a
# newline.  The public summary never needs the tail of a diagnostic log: when
# a boundary is reached it is explicitly marked incomplete and the workflow
# rejects it for mandatory evidence.
MAX_LOG_TOTAL_BYTES = 1_048_576
MAX_LOG_LINE_BYTES = 64 * 1024
MAX_LOG_LINES = 10_000
LOG_READ_CHUNK_BYTES = 8 * 1024
MAX_JSON_INPUT_BYTES = 8 * 1024 * 1024


def _bounded_utf8_bytes(value: Any, limit: int) -> tuple[bytes | None, bool]:
    """Convert one input chunk without materializing an unbounded value."""

    if limit <= 0:
        return b"", True
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            view = memoryview(value)
            # ``len(memoryview)`` counts elements, not bytes, for formats
            # such as ``I``.  A byte cast keeps the boundary a true byte
            # limit without copying an attacker-sized source first.
            byte_view = view.cast("B")
            oversized = byte_view.nbytes > limit
            return byte_view[:limit].tobytes(), oversized
        except (TypeError, ValueError):
            return None, True
    if isinstance(value, str):
        # Slicing before encoding bounds work for a hostile text iterable.  A
        # multibyte prefix can still exceed the byte limit, so trim the
        # encoded result as a second byte-level guard.
        candidate = value[:limit]
        oversized = len(value) > len(candidate)
        try:
            encoded = candidate.encode("utf-8", "replace")
        except Exception:
            return None, True
        if len(encoded) > limit:
            oversized = True
            encoded = encoded[:limit]
        return encoded, oversized
    return None, True


@dataclass(slots=True)
class BoundedLineReader:
    """Read text or binary lines under hard byte/line limits.

    File handles are consumed with bounded ``read`` calls rather than an
    unbounded line read. Iterable inputs remain supported for unit tests and small
    in-memory callers, but unknown item types fail closed without stringifying
    the value.  Once any boundary is reached the reader stops consuming the
    source, so an endless producer cannot keep the sanitizer alive forever.
    """

    source: Any
    max_lines: int
    max_total_bytes: int = MAX_LOG_TOTAL_BYTES
    max_line_bytes: int = MAX_LOG_LINE_BYTES
    total_bytes: int = 0
    line_count: int = 0
    truncated: bool = False
    error: bool = False
    _started: bool = False

    def __post_init__(self) -> None:
        for field_name, default, ceiling in (
            ("max_lines", 1, MAX_LOG_LINES),
            ("max_total_bytes", MAX_LOG_TOTAL_BYTES, MAX_LOG_TOTAL_BYTES),
            ("max_line_bytes", MAX_LOG_LINE_BYTES, MAX_LOG_LINE_BYTES),
        ):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                setattr(self, field_name, default)
            else:
                setattr(self, field_name, min(value, ceiling))

    def __iter__(self) -> Iterator[str]:
        if self._started:
            return iter(())
        self._started = True
        try:
            read = getattr(self.source, "read", None)
        except Exception:
            self.error = True
            self.truncated = True
            return iter(())
        if callable(read):
            return self._iter_stream()
        return self._iter_items()

    def _decode_line(self, raw_line: bytes) -> str:
        return raw_line.decode("utf-8", "replace")

    def _emit_partial(self, buffer: bytearray) -> Iterator[str]:
        if not buffer or self.line_count >= self.max_lines:
            return
        raw_line = bytes(buffer[: self.max_line_bytes])
        buffer.clear()
        self.line_count += 1
        yield self._decode_line(raw_line)

    def _iter_stream(self) -> Iterator[str]:
        buffer = bytearray()
        while True:
            if self.line_count >= self.max_lines:
                self.truncated = True
                return
            remaining = self.max_total_bytes - self.total_bytes
            if remaining <= 0:
                self.truncated = True
                yield from self._emit_partial(buffer)
                return
            try:
                chunk = self.source.read(min(LOG_READ_CHUNK_BYTES, remaining))
            except Exception:
                self.error = True
                self.truncated = True
                return
            raw_chunk, oversized = _bounded_utf8_bytes(chunk, remaining)
            if raw_chunk is None:
                self.error = True
                self.truncated = True
                return
            if not raw_chunk:
                if oversized:
                    self.truncated = True
                    yield from self._emit_partial(buffer)
                    return
                yield from self._emit_partial(buffer)
                return
            self.total_bytes += len(raw_chunk)
            buffer.extend(raw_chunk)

            while True:
                newline = buffer.find(b"\n")
                if newline < 0:
                    break
                raw_line = bytes(buffer[:newline])
                del buffer[: newline + 1]
                if len(raw_line) > self.max_line_bytes:
                    self.line_count += 1
                    self.truncated = True
                    yield self._decode_line(raw_line[: self.max_line_bytes])
                    return
                self.line_count += 1
                yield self._decode_line(raw_line.rstrip(b"\r"))
                if self.line_count >= self.max_lines:
                    self.truncated = True
                    return

            if len(buffer) > self.max_line_bytes:
                self.line_count += 1
                self.truncated = True
                yield self._decode_line(bytes(buffer[: self.max_line_bytes]))
                return
            if oversized or self.total_bytes >= self.max_total_bytes:
                self.truncated = True
                yield from self._emit_partial(buffer)
                return

    def _iter_items(self) -> Iterator[str]:
        try:
            items = iter(self.source)
        except Exception:
            self.error = True
            self.truncated = True
            return
        while True:
            # Check before asking the source for another item.  This matters
            # for endless generators: max_lines must not consume one hidden
            # tail item merely to discover that the limit was reached.
            if self.line_count >= self.max_lines:
                self.truncated = True
                return
            try:
                item = next(items)
            except StopIteration:
                return
            except Exception:
                self.error = True
                self.truncated = True
                return
            remaining = self.max_total_bytes - self.total_bytes
            if remaining <= 0:
                self.truncated = True
                return
            raw_line, oversized = _bounded_utf8_bytes(item, remaining)
            if raw_line is None:
                self.error = True
                self.truncated = True
                return
            self.total_bytes += len(raw_line)
            if len(raw_line) > self.max_line_bytes:
                self.line_count += 1
                self.truncated = True
                yield self._decode_line(raw_line[: self.max_line_bytes])
                return
            self.line_count += 1
            yield self._decode_line(raw_line.rstrip(b"\r\n"))
            if oversized or self.total_bytes >= self.max_total_bytes:
                self.truncated = True
                return


def _read_bounded_json(path: Path, *, maximum: int = MAX_JSON_INPUT_BYTES) -> bytes | None:
    """Read a JSON source with a hard byte ceiling before parsing it."""

    chunks: list[bytes] = []
    total = 0
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(min(LOG_READ_CHUNK_BYTES, maximum - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > maximum:
                    return None
                chunks.append(chunk)
                if total == maximum:
                    # A full budget is deliberately treated as incomplete;
                    # a final byte cannot be read without exceeding the hard
                    # ceiling, so fail closed rather than claiming complete.
                    return None
    except Exception:
        return None
    return b"".join(chunks)


PUBLIC_METRIC_FIELDS = frozenset(
    {
        "count",
        "avg",
        "p50",
        "p90",
        "p95",
        "p99",
        "max",
        "avg_ms",
        "p50_ms",
        "p90_ms",
        "p95_ms",
        "p99_ms",
        "max_ms",
        "avg_bytes",
        "p50_bytes",
        "p95_bytes",
        "p99_bytes",
        "max_bytes",
        "total_bytes",
        "min",
        "last",
        "first",
        "delta",
        "avg_percent",
        "max_percent",
        "avg_used_mb",
        "max_used_mb",
        "total_mb",
        "avg_cpu_percent",
        "max_cpu_percent",
        "avg_rss_mb",
        "max_rss_mb",
        "avg_read_mb_per_second",
        "max_read_mb_per_second",
        "avg_write_mb_per_second",
        "max_write_mb_per_second",
        "percent",
    }
)
PUBLIC_SUMMARY_INT_FIELDS = frozenset(
    {
        "requests",
        "actions",
        "errors",
        "successful_responses",
        "successes",
        "final_successes",
        "final_failures",
        "temporary_overload_responses",
        "retry_attempts",
        "total_retries",
        "unexpected_statuses",
        "configured_actions",
        "submitted_actions",
        "missing_actions",
        "configured_logical_actions",
        "submitted_logical_actions",
        "missing_logical_actions",
        "state_read_requests",
        "total_requests_including_state",
        "primary_actions",
        "duplicate_actions",
        "configured_duplicate_actions",
        "submitted_duplicate_actions",
        "missing_duplicate_actions",
        "candidate_actions",
        "completed_actions",
        "configured_reads",
        "submitted_reads",
        "completed_reads",
        "missing_reads",
        "logged_requests",
        "sampled_requests",
        "logged_stages",
        "logged_events",
        "route_classes",
        "api_rows",
        "matched_by_request_id",
        "matched_by_diagnostic_id",
        "matched_by_cf_ray",
        "samples",
        "process_count",
        "process_count_last",
        "process_count_max",
        "new_processes",
        "missing_processes",
        "max_lock_waiters",
        "max_waiting_backends",
        "max_ungranted_locks",
        "mismatches",
        "cf_ray_present",
        "cf_ray_count",
        "error_sample_total",
        "error_sample_truncated",
        "timeout_diagnostic_total",
        "timeout_diagnostic_truncated",
    }
)
PUBLIC_SUMMARY_NUMBER_FIELDS = frozenset(
    {
        "final_failure_rate_percent",
        "temporary_overload_rate_percent",
        "retry_amplification_percent",
        "retries_per_action",
        "wall_seconds",
        "requests_per_second",
        "attempts_per_second",
        "throughput_per_second",
        "goodput_per_second",
        "successful_goodput_actions_per_second",
        "offered_requests_per_second",
        "actual_arrival_requests_per_second",
        "offered_logical_actions_per_second",
        "actual_arrival_logical_actions_per_second",
        "target_logical_actions_per_second",
        "offered_window_seconds",
        "duration_seconds",
        "opening_spread_seconds",
        "p95_ms",
        "p99_ms",
        "request_time_ms",
        "upstream_connect_time_ms",
        "upstream_header_time_ms",
        "upstream_time_ms",
        "unattributed_upstream_after_data_ms",
        "avg_sql_queries_per_request",
        "avg_db_time_ms",
        "avg_compute_time_ms",
        "max_sql_time_ms",
        "request_ms",
        "sql_ms",
        "pool_checkout_wait_ms",
        "pool_connection_hold_ms",
        "authenticated_read_admission_wait_ms",
        "non_sql_after_pool_time",
        "connection_after_sql_ms",
        "db_sql_ms",
        "compute_ms",
        "request_time_ms",
        "upstream_connect_time_ms",
        "upstream_header_time_ms",
        "upstream_time_ms",
        "planning_time_ms",
        "execution_time_ms",
    }
)
PUBLIC_SUMMARY_BOOL_FIELDS = frozenset(
    {
        "complete",
        "partial",
        "authoritative",
        "dispatchable",
        "stream_clock_aligned",
    }
)
PUBLIC_TIMING_INT_FIELDS = frozenset(
    {
        "timing_schema",
        "expected_count",
        "submitted_count",
        "completed_count",
        "scheduled_count",
        "started_count",
        "actual_request_start_count",
        "actual_start_count",
        "response_completion_count",
        "user_observed_count",
        "late_start_count",
        "dropped_work",
        "missing_schedule_context",
        "missing_timing_context",
        "invalid_timing_context",
    }
)
PUBLIC_TIMING_NUMBER_FIELDS = frozenset(
    {
        "late_start_percent",
        "response_completion_window_seconds",
        "actual_arrival_window_seconds",
        "offered_arrival_window_seconds",
        "offered_requests_per_second",
        "actual_arrival_requests_per_second",
        "offered_logical_actions_per_second",
        "actual_arrival_logical_actions_per_second",
    }
)
PUBLIC_TIMING_METRICS = frozenset(
    {
        "service_latency",
        "user_observed_latency",
        "executor_queue_wait",
        "schedule_delay",
        "late_start",
    }
)
PUBLIC_TRANSPORT_PHASES = frozenset(
    {
        "dns_ms",
        "tcp_connect_ms",
        "tls_handshake_ms",
        "request_write_ms",
        "edge_wait_ms",
        "ttfb_ms",
        "body_receive_ms",
        "total_ms",
    }
)
PUBLIC_TRANSPORT_NAMES = frozenset(
    {"urllib-http1-close", "http1-close", "http1-keepalive", "other"}
)
PUBLIC_CLIENT_TRANSPORTS = frozenset(
    {*PUBLIC_TRANSPORT_NAMES, "ready-vote-http1-reuse-pair"}
)
PUBLIC_HTTP_VERSIONS = frozenset({"1.0", "1.1", "2", "3", "other"})
PUBLIC_PROCESS_LABELS = frozenset(
    {
        "deadlock-api",
        "deadlock-web",
        "deadlock-worker",
        "postgresql",
        "redis-server",
        "nginx",
        "load-generator",
    }
)
PUBLIC_SOCKET_STATES = frozenset(
    {
        "ESTAB",
        "LISTEN",
        "TIME_WAIT",
        "SYN_SENT",
        "SYN_RECV",
        "FIN_WAIT1",
        "FIN_WAIT2",
        "CLOSE_WAIT",
        "LAST_ACK",
        "CLOSING",
        "CLOSED",
        "other",
    }
)
PUBLIC_QUEUE_NAMES = frozenset(
    {
        "deadlock-platform-high",
        "deadlock-platform-default",
        "deadlock-platform-low",
    }
)
PUBLIC_CPU_CORE_KEYS = frozenset(f"cpu{index}" for index in range(256))
PUBLIC_OBSERVER_TIMELINE_LIMIT = 4096
PUBLIC_CLIENT_RESOURCE_SAMPLE_LIMIT = 4096
PUBLIC_DIAGNOSTIC_ACTIVATION_OUTCOMES = frozenset({
    "trace_absent",
    "trace_invalid",
    "no_valid_plan",
    "run_mismatch",
    "outside_phase",
    "prearm_accepted",
    "event_loop_unavailable",
    "plan_active_off",
    "plan_active_on",
    "other",
})
PUBLIC_REQUEST_PERF_STAGES = frozenset(
    {
        "auth_bootstrap_auth_query_ms",
        "auth_bootstrap_avatar_query_ms",
        "auth_bootstrap_response_build_ms",
        "workspace_auth_ms",
        "workspace_conditional_preflight_ms",
        "workspace_tournament_base_ms",
        "workspace_media_ms",
        "workspace_access_ms",
        "workspace_invite_ms",
        "workspace_bracket_ms",
        "workspace_ready_check_ms",
        "workspace_serialization_ms",
        "workspace_etag_ms",
        "ready_vote_auth_ms",
        "ready_vote_checkout_count",
        "ready_vote_checkout_ms",
        "ready_vote_admission_inflight",
        "ready_vote_admission_limit",
        "ready_vote_admission_wait_ms",
        "ready_vote_admitted_total",
        "ready_vote_shed_total",
        "ready_vote_controller_limit_changes",
        "ready_vote_cpu_pressure",
        "ready_vote_pool_wait_ms",
        "ready_vote_cpu_monitor_sample_ms",
        "ready_vote_cpu_monitor_samples",
        "ready_vote_preflight_ms",
        "ready_vote_upsert_ms",
        "ready_vote_commit_ms",
        "ready_vote_response_ms",
    }
)
PUBLIC_CONTROLLER_STATES = frozenset(
    {"open", "closed", "locked", "admitting", "pressure", "shed", "other"}
)
PUBLIC_ACCEPTANCE_CHECK_KEYS = frozenset(
    {
        "contract", "goodput_positive", "observer_binding", "origin_safety", "lifecycle_receipts",
        "accepted_p50_ms", "accepted_p90_ms", "accepted_p95_ms", "accepted_p99_ms",
        "logical_p95_ms", "logical_p99_ms",
        "complete",
        "contract_ok",
        "timing_complete",
        "phase_present",
        "complete_flag",
        "raw_outcome_consistent",
        "logical_outcome_consistent",
        "raw_requests_match_timing",
        "raw_population_complete",
        "ready_count_evidence_present",
        "ready_count_maps_typed",
        "ready_count_maps_match",
        "duplicate_has_no_state_changes",
        "raw_unexpected_statuses_zero",
        "capacity_ramp_evidence",
        "successful_goodput_measured",
        "minimum_useful_goodput",
        "logical_final_failure",
        "phase_population_reconcilable",
        "phase_summaries_reconcilable",
        "phase_retry_totals_reconcilable",
        "raw_requests_reconcile_to_logical_population",
        "authoritative_binding",
    }
)
PUBLIC_BINDING_CHECK_KEYS = frozenset(
    {
        "lifecycle_identity",
        "report_schema",
        "measurement_schema",
        "timing_schema",
        "profile_id",
        "profile_version",
        "profile_digest",
        "contract_schema",
        "contract",
        "mode",
        "environment",
        "source_git_sha",
        "app_target_sha",
        "source_binding",
        "source_binding_sha256",
        "run_identity",
        "authoritative",
        "dispatchable",
        "runtime_budget",
        "evidence_envelope",
    }
)
PUBLIC_DECISIONS = frozenset(
    {
        "SLO PASS",
        "SLO FAIL",
        "STRESS BEHAVIOR PASS",
        "STRESS BEHAVIOR FAIL",
        "SPIKE BEHAVIOR PASS",
        "SPIKE BEHAVIOR FAIL",
        "CAPACITY TARGET PASS",
        "CAPACITY EXPERIMENT COMPLETE TARGET FAIL",
        "CAPACITY EXPERIMENT INCOMPLETE",
        "CAPACITY PENDING ORIGIN EVIDENCE",
        "LOAD RUN FAILED",
        "LOAD RUNTIME BUDGET EXCEEDED",
        "LOAD REPORT BINDING FAIL",
        "LOAD PROFILE NON-AUTHORITATIVE",
        "LEGACY DIAGNOSTIC NON-AUTHORITATIVE",
        "other",
    }
)
PUBLIC_TIMEOUT_CLASSIFICATIONS = frozenset(
    {
        "before_origin_observed",
        "nginx_or_edge_before_next",
        "api_or_next_after_api",
        "api_or_next_incomplete",
        "next_ssr_or_node_queue",
        "next_accept_or_node_queue",
        "client_or_edge_before_origin",
        "origin_completion_after_client_timeout",
        "client_or_edge_after_origin",
        "other",
    }
)
PUBLIC_TIMEOUT_REASON_CLASSES = frozenset(
    {
        "no_origin_observation",
        "next_not_accepted",
        "api_completed",
        "api_incomplete",
        "ssr_observed",
        "next_accepted_without_ssr",
        "origin_started_after_timeout",
        "origin_completed_after_timeout",
        "origin_completed_before_timeout",
        "other",
    }
)
PUBLIC_REQUEST_COMPLETIONS = frozenset(
    {"completed", "timeout", "aborted", "other"}
)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _allowed_string(value: Any, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _copy_int(source: dict[str, Any], key: str) -> int | None:
    return safe_int(source.get(key)) if key in source else None


def _copy_number(source: dict[str, Any], key: str) -> float | None:
    return finite_number(source.get(key)) if key in source else None


def _copy_bool(source: dict[str, Any], key: str) -> bool | None:
    value = source.get(key)
    return value if type(value) is bool else None


def _safe_utc_timestamp(value: Any) -> tuple[str, datetime] | None:
    """Accept only bounded timezone-aware ISO timestamps and normalize UTC."""

    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (OverflowError, TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    normalized = parsed.astimezone(UTC)
    return normalized.isoformat(), normalized


def _project_timestamp_window(
    source: dict[str, Any], *, lower: datetime | None = None, upper: datetime | None = None
) -> dict[str, str] | None:
    start = _safe_utc_timestamp(source.get("started_at"))
    finish = _safe_utc_timestamp(source.get("finished_at"))
    if start is None or finish is None or start[1] >= finish[1]:
        return None
    if lower is not None and start[1] < lower:
        return None
    if upper is not None and finish[1] > upper:
        return None
    return {"started_at": start[0], "finished_at": finish[0]}


def _project_request_perf_sampling(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    raw_counts = _mapping(source.get("selection_reason_counts"))
    allowed_reasons = frozenset({"trigger", "interval", "trigger_and_interval"})
    counts: dict[str, int] = {}
    for reason in allowed_reasons:
        count = safe_int(raw_counts.get(reason))
        if count is not None:
            counts[reason] = count
    if not counts:
        return {}
    output: dict[str, Any] = {
        "selection_reason_counts": dict(sorted(counts.items())),
        "annotated_rows": sum(counts.values()),
        "interval_selected_rows": counts.get("interval", 0)
        + counts.get("trigger_and_interval", 0),
    }
    interval = safe_int(source.get("sample_interval"), maximum=1024)
    if interval is not None and interval > 0:
        output["sample_interval"] = interval
    return output


def _project_admission_shed_counts(value: Any) -> dict[str, int] | None:
    """Project the fixed admission-shed population counters fail-closed."""

    source = _mapping(value)
    fields = ("observed", "shed", "not_shed", "unknown")
    if set(source) != set(fields):
        return None
    counts: dict[str, int] = {}
    for key in fields:
        number = source.get(key)
        if type(number) is not int or number < 0 or number > 1_000_000_000_000:
            return None
        counts[key] = number
    if counts["observed"] != counts["shed"] + counts["not_shed"] + counts["unknown"]:
        return None
    return counts


def _copy_status(source: dict[str, Any], key: str) -> int | None:
    value = source.get(key)
    if type(value) is not int:
        return None
    return value if 0 <= value <= 599 else None


def _copy_fixed_fields(
    source: dict[str, Any],
    keys: Iterable[str],
    *,
    integer_keys: frozenset[str] = frozenset(),
    number_keys: frozenset[str] = frozenset(),
    boolean_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for key in keys:
        if key in integer_keys:
            value = _copy_int(source, key)
        elif key in number_keys:
            value = _copy_number(source, key)
        elif key in boolean_keys:
            value = _copy_bool(source, key)
        else:
            value = None
        if value is not None:
            output[key] = value
    return output


def _project_metric(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in PUBLIC_METRIC_FIELDS:
        if key not in source:
            continue
        if key == "count":
            number = safe_int(source[key])
        else:
            number = finite_number(source[key])
        if number is not None:
            output[key] = number
    return output


def _project_ready_vote_unit_metrics(value: Any) -> dict[str, Any]:
    """Project unit-labelled ready-vote gauges without treating them as time."""

    source = _mapping(value)
    output: dict[str, Any] = {}
    percent = _mapping(source.get("ready_vote_cpu_pressure_percent"))
    percent_output: dict[str, Any] = {}
    for key in ("sample_count", "avg_percent", "p50_percent", "p95_percent", "p99_percent", "max_percent"):
        selected = safe_int(percent.get(key)) if key == "sample_count" else finite_number(percent.get(key))
        if selected is not None:
            percent_output[key] = selected
    if percent_output:
        output["ready_vote_cpu_pressure_percent"] = percent_output
    counts = _mapping(source.get("ready_vote_count_metrics"))
    count_keys = (
        "ready_vote_checkout_count",
        "ready_vote_admission_inflight",
        "ready_vote_admission_limit",
        "ready_vote_admitted_total",
        "ready_vote_shed_total",
        "ready_vote_controller_limit_changes",
        "ready_vote_cpu_monitor_samples",
    )
    count_output: dict[str, Any] = {}
    for name in count_keys:
        metric = _mapping(counts.get(name))
        projected: dict[str, Any] = {}
        for key in ("sample_count", "avg_count", "p50_count", "p95_count", "p99_count", "max_count"):
            selected = safe_int(metric.get(key)) if key == "sample_count" else finite_number(metric.get(key))
            if selected is not None:
                projected[key] = selected
        if projected:
            count_output[name] = projected
    if count_output:
        output["ready_vote_count_metrics"] = count_output
    deprecated = source.get("legacy_ready_vote_fields_deprecated")
    if type(deprecated) is bool:
        output["legacy_ready_vote_fields_deprecated"] = deprecated
    return output


def _project_counter(value: Any, allowed: frozenset[str]) -> dict[str, int]:
    source = _mapping(value)
    output: dict[str, int] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str) or raw_key not in allowed:
            continue
        key = raw_key
        count = safe_int(raw_value)
        if count is not None:
            output[key] = count
    return dict(sorted(output.items()))


def _project_status_counter(value: Any) -> dict[str, int]:
    source = _mapping(value)
    output: dict[str, int] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str):
            continue
        key = raw_key
        if not re.fullmatch(r"[0-9]{1,3}", key):
            continue
        status = safe_status(key)
        count = safe_int(raw_value)
        if count is not None and 100 <= status <= 599:
            output[str(status)] = count
    return dict(sorted(output.items(), key=lambda item: int(item[0])))


def _project_status_summary_map(value: Any) -> dict[str, dict[str, Any]]:
    """Project per-status aggregates through a closed, numeric-key schema."""

    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str) or not re.fullmatch(r"[1-5][0-9]{2}", raw_key):
            continue
        status = safe_status(raw_key)
        if not 100 <= status <= 599:
            continue
        row = _mapping(raw_value)
        projected: dict[str, Any] = {}
        requests = _copy_int(row, "requests")
        if requests is not None:
            projected["requests"] = requests
        upstream_statuses = _project_status_counter(row.get("upstream_statuses"))
        if upstream_statuses:
            projected["upstream_statuses"] = upstream_statuses
        upstream_status_unknown_attempts = _copy_int(
            row, "upstream_status_unknown_attempts"
        )
        if upstream_status_unknown_attempts is not None:
            projected["upstream_status_unknown_attempts"] = (
                upstream_status_unknown_attempts
            )
        for key in (
            "request_time_ms",
            "upstream_connect_time_ms",
            "upstream_header_time_ms",
            "upstream_time_ms",
        ):
            metric = _project_metric(row.get(key))
            if metric:
                projected[key] = metric
        if projected:
            output[str(status)] = projected
    return dict(sorted(output.items(), key=lambda item: int(item[0])))


def _project_route_metric_map(value: Any) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str):
            continue
        parts = raw_key.split(" ", 1)
        if len(parts) != 2:
            continue
        method, route_class = parts
        if (
            safe_method(method) == "OTHER"
            or _allowed_string(route_class, SAFE_ROUTE_CLASSES) is None
        ):
            continue
        metric = _project_metric(raw_value)
        if metric:
            output[f"{safe_method(method)} {route_class}"] = metric
    return dict(sorted(output.items()))


def _project_route_summary_map(
    value: Any,
    *,
    method_route: bool,
) -> dict[str, dict[str, Any]]:
    """Project diagnostic route summaries with bounded route keys."""

    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str):
            continue
        if method_route:
            parts = raw_key.split(" ", 1)
            if len(parts) != 2 or safe_method(parts[0]) == "OTHER":
                continue
            route_class = parts[1]
            if _allowed_string(route_class, SAFE_ROUTE_CLASSES) is None:
                continue
            key = f"{safe_method(parts[0])} {route_class}"
        else:
            if raw_key not in SAFE_ROUTE_CLASSES:
                continue
            key = raw_key
        raw_mapping = _mapping(raw_value)
        if not any(
            field in raw_mapping
            for field in ("requests", "total", "request", "by_route", "by_method_route")
        ):
            # Some producers use the compact route metric shape rather than
            # the request-performance summary shape.  It is still safe when
            # the route key is closed and the value is reduced to numeric
            # metric fields only.
            projected = _project_metric(raw_value)
        else:
            projected = _project_summary(raw_value)
        if projected:
            output[key] = projected
    return dict(sorted(output.items()))


def _project_phase_summary_map(value: Any) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        phase = safe_phase(raw_key)
        if phase == "other" and raw_key != "other":
            continue
        raw_mapping = _mapping(raw_value)
        if not any(
            field in raw_mapping
            for field in ("requests", "total", "request", "by_phase", "by_qa_phase")
        ):
            projected = _project_metric(raw_value)
        else:
            projected = _project_summary(raw_value)
        if projected:
            output[phase] = projected
    return dict(sorted(output.items()))


def _project_phase_metric_map(value: Any) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        phase = safe_phase(raw_key)
        if phase == "other" and raw_key != "other":
            continue
        metric = _project_metric(raw_value)
        if metric:
            output[phase] = metric
    return dict(sorted(output.items()))


def _project_stage_metric_map(value: Any) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in source.items():
        stage = safe_stage(raw_key)
        if stage == "other" and raw_key != "other":
            continue
        metric = _project_metric(raw_value)
        if metric:
            output[stage] = metric
    return dict(sorted(output.items()))


def _project_timing(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output = _copy_fixed_fields(
        source,
        PUBLIC_TIMING_INT_FIELDS | PUBLIC_TIMING_NUMBER_FIELDS,
        integer_keys=PUBLIC_TIMING_INT_FIELDS,
        number_keys=PUBLIC_TIMING_NUMBER_FIELDS,
    )
    partial = _copy_bool(source, "partial")
    if partial is not None:
        output["partial"] = partial
    for key in PUBLIC_TIMING_METRICS:
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    return output


def _project_transport(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    names = _project_counter(source.get("names"), PUBLIC_TRANSPORT_NAMES)
    versions = _project_counter(source.get("http_versions"), PUBLIC_HTTP_VERSIONS)
    if names:
        output["names"] = names
    if versions:
        output["http_versions"] = versions
    for key in ("connection_reused", "connection_new"):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    phase_timings = _mapping(source.get("phase_timings"))
    projected_phases: dict[str, dict[str, Any]] = {}
    for key in PUBLIC_TRANSPORT_PHASES:
        metric = _project_metric(phase_timings.get(key))
        if metric:
            projected_phases[key] = metric
    if projected_phases:
        output["phase_timings"] = dict(sorted(projected_phases.items()))
    return output


def _project_nested_metric_map(
    value: Any,
    allowed: frozenset[str],
) -> dict[str, Any]:
    """Project a fixed-key aggregate map whose values may be scalar/metric."""

    source = _mapping(value)
    output: dict[str, Any] = {}
    for raw_key, raw_value in source.items():
        if not isinstance(raw_key, str) or raw_key not in allowed:
            continue
        if isinstance(raw_value, dict):
            metric = _project_metric(raw_value)
            if metric:
                output[raw_key] = metric
            continue
        count = safe_int(raw_value)
        if count is not None:
            output[raw_key] = count
    return dict(sorted(output.items()))


def _project_named_metric_map(
    value: Any,
    allowed: frozenset[str],
) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for key in sorted(allowed):
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    return output


def _project_error_row(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    status = _copy_status(source, "status")
    source_route_class = source.get("route_class")
    output: dict[str, Any] = {
        "phase": safe_phase(source.get("phase")),
        "method": safe_method(source.get("method")),
        "route_class": (
            source_route_class
            if _allowed_string(source_route_class, SAFE_ROUTE_CLASSES) is not None
            else safe_route_class(source.get("path"))
        ),
        "error_class": safe_error_class(source.get("error_class"), status=source.get("status")),
        "cf_error_class": safe_cf_error_class(source.get("cf_error_class")),
        "cf_error_origin_class": safe_cf_error_class(source.get("cf_error_origin_class")),
    }
    if status is not None:
        output["status"] = status
    for key in ("ttfb_ms", "elapsed_ms"):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    if "failure_stage" in source:
        failure_stage = source.get("failure_stage")
        output["failure_stage"] = (
            failure_stage
            if isinstance(failure_stage, str)
            and failure_stage in PUBLIC_FAILURE_STAGE_CLASSES
            else "other"
        )
    if "observed_status" in source:
        output["observed_status"] = _copy_status(source, "observed_status")
    if "connection_state" in source:
        connection_state = source.get("connection_state")
        output["connection_state"] = (
            connection_state
            if isinstance(connection_state, str)
            and connection_state in {"reused", "new", "unknown"}
            else "unknown"
        )
    if "transport_error_code" in source:
        code = source.get("transport_error_code")
        output["transport_error_code"] = (
            code
            if isinstance(code, str) and code in PUBLIC_TRANSPORT_ERROR_CODES
            else "other"
        )
    return output


def _project_failure_diagnostics(
    value: Any,
    *,
    expected_errors: int,
) -> dict[str, Any] | None:
    source = _mapping(value)
    required = {
        "failure_stage_counts",
        "observed_status_counts",
        "connection_state_counts",
    }
    optional_transport_codes = {"transport_error_code_counts"}
    if frozenset(source) not in {
        frozenset(required),
        frozenset(required | optional_transport_codes),
    }:
        return None

    def counter(
        raw: Any,
        allowed: frozenset[str],
        *,
        exact_total: bool = True,
    ) -> dict[str, int] | None:
        values = _mapping(raw)
        if set(values) - allowed:
            return None
        output: dict[str, int] = {}
        for key, number in values.items():
            if type(number) is not int or not 0 <= number <= 1_000_000_000:
                return None
            output[key] = number
        if exact_total and sum(output.values()) != expected_errors:
            return None
        if not exact_total and sum(output.values()) > expected_errors:
            return None
        return dict(sorted(output.items()))

    stages = counter(source.get("failure_stage_counts"), PUBLIC_FAILURE_STAGE_CLASSES)
    statuses_allowed = frozenset(
        {"unknown", *(str(status) for status in range(100, 600))}
    )
    statuses = counter(source.get("observed_status_counts"), statuses_allowed)
    connections = counter(
        source.get("connection_state_counts"), frozenset({"reused", "new", "unknown"})
    )
    if stages is None or statuses is None or connections is None:
        return None
    result = {
        "failure_stage_counts": stages,
        "observed_status_counts": statuses,
        "connection_state_counts": connections,
    }
    if "transport_error_code_counts" in source:
        transport_codes = counter(
            source.get("transport_error_code_counts"),
            PUBLIC_TRANSPORT_ERROR_CODES,
            exact_total=False,
        )
        if transport_codes is None:
            return None
        result["transport_error_code_counts"] = transport_codes
    return result


def _project_error_rows(value: Any, *, limit: int = 64) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [_project_error_row(item) for item in value[:limit] if isinstance(item, dict)]


def _project_summary(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    scope = source.get("scope")
    if _allowed_string(
        scope,
        frozenset(
            {"full_population", "logical_user_actions", "diagnostic_sample", "other"}
        ),
    ) is not None:
        output["scope"] = scope
    for key in PUBLIC_SUMMARY_INT_FIELDS:
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    for key in PUBLIC_SUMMARY_NUMBER_FIELDS:
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    for key in PUBLIC_SUMMARY_BOOL_FIELDS:
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    for key in (
        "latency",
        "end_to_end_latency",
        "accepted_request_latency",
        "time_to_first_byte",
        "response_bytes",
        "overall",
        "request_ms",
        "sql_ms",
        "db_sql_ms",
        "compute_ms",
        "total",
        "request",
        "non_sql_time",
        "non_sql_after_pool_time",
        "connection_after_sql_ms",
        "pool_checkout_wait_ms",
        "pool_connection_hold_ms",
        "authenticated_read_admission_wait_ms",
        "request_time_ms",
        "upstream_connect_time_ms",
        "upstream_header_time_ms",
        "upstream_time_ms",
        "unattributed_upstream_after_data_ms",
    ):
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    request_perf_sampling = _project_request_perf_sampling(
        source.get("request_perf_sampling")
    )
    if request_perf_sampling:
        output["request_perf_sampling"] = request_perf_sampling
    diagnostic_activation_counts = _project_counter(
        source.get("diagnostic_activation_counts"),
        PUBLIC_DIAGNOSTIC_ACTIVATION_OUTCOMES,
    )
    if diagnostic_activation_counts:
        output["diagnostic_activation_counts"] = diagnostic_activation_counts
    admission_shed = _project_admission_shed_counts(
        source.get("authenticated_read_admission_shed")
    )
    if admission_shed is not None:
        output["authenticated_read_admission_shed"] = admission_shed
    timing = _project_timing(source.get("timing"))
    if timing:
        output["timing"] = timing
    transport = _project_transport(source.get("transport"))
    if transport:
        output["transport"] = transport
    routes = _project_route_metric_map(source.get("by_route"))
    if routes:
        output["by_route"] = routes
    route_summaries = _project_route_summary_map(source.get("by_route"), method_route=False)
    if route_summaries:
        output["by_route"] = route_summaries
    method_route_summaries = _project_route_summary_map(
        source.get("by_method_route"), method_route=True
    )
    if method_route_summaries:
        output["by_method_route"] = method_route_summaries
    phases = _project_phase_metric_map(source.get("by_phase"))
    if phases:
        output["by_phase"] = phases
    phase_summaries = _project_phase_summary_map(source.get("by_qa_phase"))
    if phase_summaries:
        output["by_qa_phase"] = phase_summaries
    for key in (
        "status_counts",
        "final_status_counts",
        "statuses",
        "upstream_statuses",
    ):
        statuses = _project_status_counter(source.get(key))
        if statuses:
            output[key] = statuses
    upstream_status_unknown_attempts = _copy_int(
        source, "upstream_status_unknown_attempts"
    )
    if upstream_status_unknown_attempts is not None:
        output["upstream_status_unknown_attempts"] = upstream_status_unknown_attempts
    status_summaries = _project_status_summary_map(source.get("by_status"))
    if status_summaries:
        output["by_status"] = status_summaries
    for key in ("error_kinds", "cf_error_type_counts", "cf_error_origin_counts"):
        counters = _project_counter(source.get(key), SAFE_ERROR_CLASSES | SAFE_CF_ERROR_CLASSES)
        if counters:
            output[key] = counters
    expected_errors = _copy_int(source, "errors")
    if expected_errors is not None:
        failure_diagnostics = _project_failure_diagnostics(
            source.get("failure_diagnostics"),
            expected_errors=expected_errors,
        )
        if failure_diagnostics is not None:
            output["failure_diagnostics"] = failure_diagnostics
    changed = _project_counter(source.get("changed_counts"), frozenset({"False", "True"}))
    if changed:
        output["changed_counts"] = changed
    for key in ("error_samples", "timeout_diagnostics"):
        rows = _project_error_rows(source.get(key))
        if rows:
            output[key] = rows
    read_models = _mapping(source.get("redis_read_models"))
    if read_models:
        read_output: dict[str, Any] = {}
        events = _copy_int(read_models, "events")
        if events is not None:
            read_output["events"] = events
        for key, allowed in (
            ("by_model", frozenset({"teams", "workspace_detail", "bracket_summary", "bracket_full", "user_account", "other"})),
            ("by_outcome", SAFE_OUTCOMES),
        ):
            counters = _project_counter(read_models.get(key), allowed)
            if counters:
                read_output[key] = counters
        for key in ("get_ms", "build_ms", "set_ms", "payload_bytes"):
            metric = _project_metric(read_models.get(key))
            if metric:
                read_output[key] = metric
        if read_output:
            output["redis_read_models"] = read_output
    for key in ("ready_vote", "workspace", "auth_bootstrap"):
        stage_metrics = _project_named_metric_map(
            source.get(key), PUBLIC_REQUEST_PERF_STAGES
        )
        if stage_metrics:
            output[key] = stage_metrics
    output.update(_project_ready_vote_unit_metrics(source))
    controller_states = _project_counter(
        source.get("ready_vote_controller_state_counts"), PUBLIC_CONTROLLER_STATES
    )
    if controller_states:
        output["ready_vote_controller_state_counts"] = controller_states
    return output


def _project_ramp_analysis(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    stages = source.get("stages")
    if isinstance(stages, list):
        projected_stages: list[dict[str, Any]] = []
        for item in stages[:128]:
            row = _mapping(item)
            projected: dict[str, Any] = {}
            for key in ("concurrency",):
                number = _copy_int(row, key)
                if number is not None:
                    projected[key] = number
            for key in (
                "p95_ms",
                "p99_ms",
                "requests_per_second",
            ):
                number = _copy_number(row, key)
                if number is not None:
                    projected[key] = number
            if projected:
                projected_stages.append(projected)
        if projected_stages:
            output["stages"] = projected_stages
    comparisons = source.get("comparisons")
    if isinstance(comparisons, list):
        projected_comparisons: list[dict[str, Any]] = []
        for item in comparisons[:128]:
            row = _mapping(item)
            projected: dict[str, Any] = {}
            for key in ("from_concurrency", "to_concurrency"):
                number = _copy_int(row, key)
                if number is not None:
                    projected[key] = number
            for key in ("p95_growth_percent", "throughput_growth_percent"):
                number = _copy_number(row, key)
                if number is not None:
                    projected[key] = number
            if projected:
                projected_comparisons.append(projected)
        if projected_comparisons:
            output["comparisons"] = projected_comparisons
    knee = _mapping(source.get("knee"))
    knee_output: dict[str, Any] = {}
    for key in ("stable_concurrency", "first_queued_concurrency"):
        number = _copy_int(knee, key)
        if number is not None:
            knee_output[key] = number
    reason = knee.get("reason")
    if _allowed_string(
        reason,
        frozenset(
            {"p95 grew at least 50% while throughput grew at most 10%"}
        ),
    ) is not None:
        knee_output["reason"] = reason
    if knee_output:
        output["knee"] = knee_output
    recommended = _copy_int(source, "recommended_max_concurrency")
    if recommended is not None:
        output["recommended_max_concurrency"] = recommended
    rollout_required = _copy_bool(source, "rollout_required")
    if rollout_required is not None:
        output["rollout_required"] = rollout_required
    return output


def _project_phase(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output = _project_summary(source)
    if _allowed_string(source.get("method"), frozenset({"GET", "POST", "PATCH"})) is not None:
        output["method"] = source["method"]
    for key in ("configured_actions", "submitted_actions", "missing_actions", "candidate_actions", "completed_actions"):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    for key in ("target_logical_actions_per_second", "offered_window_seconds", "duration_seconds"):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    window = _project_timestamp_window(source)
    if window is not None:
        output.update(window)
    for key in ("complete",):
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    status = source.get("status")
    if _allowed_string(status, frozenset({"complete", "incomplete", "other"})) is not None:
        output["status"] = status
    transport = source.get("transport")
    if _allowed_string(
        transport, frozenset({"http1-close", "http1-keepalive"})
    ) is not None:
        output["transport"] = transport
    concurrency_stages = source.get("concurrency_stages")
    if isinstance(concurrency_stages, list):
        projected_stages: list[int] = []
        for item in concurrency_stages[:128]:
            number = safe_int(item, maximum=10_000)
            if number is None:
                projected_stages = []
                break
            projected_stages.append(number)
        if projected_stages:
            output["concurrency_stages"] = projected_stages
    analysis = _project_ramp_analysis(source.get("analysis"))
    if analysis:
        output["analysis"] = analysis
    for key in ("raw_http", "logical"):
        summary = _project_summary(source.get(key))
        if summary:
            output[key] = summary
    nested_phases = _mapping(source.get("phases"))
    phase_output: dict[str, Any] = {}
    for raw_key, raw_value in nested_phases.items():
        phase = safe_phase(raw_key)
        if phase != "other" or raw_key == "other":
            projected = _project_phase(raw_value)
            if projected:
                phase_output[phase] = projected
    if phase_output:
        output["phases"] = dict(sorted(phase_output.items()))
    stages = _mapping(source.get("stages"))
    stage_output: dict[str, Any] = {}
    # Stage keys are concurrency values rather than a closed enum. Keep the
    # producer's useful ramp shape, but bound the map before it becomes public
    # evidence; malformed/dynamic keys are still dropped below.
    for raw_key, raw_value in list(stages.items())[:128]:
        concurrency = _safe_numeric_map_key(raw_key, maximum=10_000)
        if concurrency is None:
            continue
        projected = _project_summary(raw_value)
        if isinstance(raw_value, Mapping):
            ready_state = _project_ready_check_state(raw_value.get("ready_check_state"))
            if ready_state is not None:
                projected["ready_check_state"] = ready_state
        if projected:
            stage_output[str(concurrency)] = projected
    if stage_output:
        output["stages"] = dict(sorted(stage_output.items(), key=lambda item: int(item[0])))
    return output


def _project_ready_check_state(value: Any) -> dict[str, Any] | None:
    """Project only aggregate, identifier-free read-ramp state evidence."""

    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in (
        "expected_cohort_count",
        "observed_cohort_count",
        "active_cohort_count",
        "missing_cohort_count",
    ):
        number = safe_int(source.get(key), maximum=64)
        if number is not None:
            output[key] = number
    for key in (
        "minimum_remaining_seconds",
        "minimum_headroom_seconds",
        "required_remaining_seconds",
    ):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    passed = _copy_bool(source, "passed")
    if passed is not None:
        output["passed"] = passed
    required = {
        "expected_cohort_count",
        "observed_cohort_count",
        "active_cohort_count",
        "missing_cohort_count",
        "passed",
    }
    optional = {
        "minimum_remaining_seconds",
        "minimum_headroom_seconds",
        "required_remaining_seconds",
    }
    return output if required <= set(output) and set(output) <= required | optional else None


def _project_acceptance(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in (
        "passed",
        "contract_ok",
        "authoritative",
        "dispatchable",
        "complete",
        "experiment_complete",
        "target_passed",
        "pending_origin_evidence",
        "phase_completion",
    ):
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    decision = source.get("decision")
    output["decision"] = (
        decision if _allowed_string(decision, PUBLIC_DECISIONS) is not None else "other"
    )
    for key in (
        "p95_ms",
        "p99_ms",
        "accepted_request_p50_ms",
        "accepted_request_p90_ms",
        "accepted_request_p95_ms",
        "accepted_request_p99_ms",
        "logical_p95_ms",
        "logical_p99_ms",
        "logical_final_failure_rate_percent",
        "shed_percent",
        "retry_amplification_percent",
        "slo_capacity_logical_actions_per_second",
        "max_stable_goodput_actions_per_second",
        "minimum_useful_goodput_actions_per_second",
        "successful_goodput_actions_per_second",
        "target_logical_actions_per_second",
    ):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    checks = _mapping(source.get("checks"))
    projected_checks: dict[str, bool] = {}
    for key in PUBLIC_ACCEPTANCE_CHECK_KEYS:
        value = checks.get(key)
        if type(value) is bool:
            projected_checks[key] = value
    if projected_checks:
        output["checks"] = dict(sorted(projected_checks.items()))
    outcome = _mapping(source.get("outcome_evidence"))
    outcome_output: dict[str, dict[str, Any]] = {}
    for key in ("logical", "raw_http"):
        summary = _project_summary(outcome.get(key))
        if summary:
            outcome_output[key] = summary
    if outcome_output:
        output["outcome_evidence"] = outcome_output
    return output


def _project_report_binding(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    complete = _copy_bool(source, "complete")
    if complete is not None:
        output["complete"] = complete
    checks = _mapping(source.get("checks"))
    projected_checks = {
        key: checks[key]
        for key in PUBLIC_BINDING_CHECK_KEYS
        if type(checks.get(key)) is bool
    }
    if projected_checks:
        output["checks"] = dict(sorted(projected_checks.items()))
    return output


def _safe_profile_id(value: Any) -> str | None:
    if (
        isinstance(value, str)
        and len(value) <= 128
        and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*-v[0-9]{1,4}", value)
    ):
        return value
    return None


def _safe_profile_digest(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return value
    return None


_SOURCE_BINDING_KEYS = frozenset(
    {
        "schema",
        "binding_mode",
        "runner_sha",
        "app_target_sha",
        "baseline_identity",
        "receipt_document_sha256",
        "receipt_artifact_id",
        "receipt_artifact_name",
        "receipt_artifact_digest",
        "receipt_archive_sha256",
        "cumulative_manifest_sha256",
        "source_security_run_id",
        "source_security_run_attempt",
        "autodeploy_run_id",
        "autodeploy_run_attempt",
        "production_deploy_run_id",
        "production_deploy_run_attempt",
    }
)
_SOURCE_BASELINE_KEYS = frozenset(
    {
        "schema",
        "source_sha",
        "release_slug",
        "release_json_sha256",
        "current_link_dev",
        "current_link_ino",
        "release_dev",
        "release_ino",
        "pending_operation",
    }
)


def _project_source_identity(source: dict[str, Any], output: dict[str, Any]) -> None:
    """Preserve only a closed, digest-bound runner/app identity tuple."""

    runner_sha = source.get("source_git_sha")
    app_target_sha = source.get("app_target_sha")
    binding = source.get("source_binding")
    binding_digest = source.get("source_binding_sha256")
    if runner_sha is None and app_target_sha is None and binding is None and binding_digest is None:
        return
    report_binding = _mapping(source.get("report_binding"))
    binding_checks = _mapping(report_binding.get("checks"))
    required_checks = (
        "source_git_sha",
        "app_target_sha",
        "source_binding",
        "source_binding_sha256",
    )
    if (
        runner_sha is not None
        and app_target_sha is None
        and binding is None
        and binding_digest is None
        and not any(key in binding_checks for key in required_checks[1:])
    ):
        # Older, same-source diagnostic reports exposed only a runner SHA.
        # Keep that legacy value private; canonical reports use the complete
        # four-check identity contract below.
        return
    if not all(binding_checks.get(key) is True for key in required_checks):
        raise ValueError("external load source binding checks are missing")
    if not isinstance(runner_sha, str) or re.fullmatch(r"[0-9a-f]{40}", runner_sha) is None:
        raise ValueError("external load runner source identity is malformed")
    if not isinstance(app_target_sha, str) or re.fullmatch(r"[0-9a-f]{40}", app_target_sha) is None:
        raise ValueError("external load app target identity is malformed")
    if binding is None:
        if app_target_sha != runner_sha or binding_digest is not None:
            raise ValueError("external load same-source binding is inconsistent")
        output["source_git_sha"] = runner_sha
        output["app_target_sha"] = app_target_sha
        output["source_binding"] = None
        output["source_binding_sha256"] = None
        return
    if not isinstance(binding, dict) or set(binding) != _SOURCE_BINDING_KEYS:
        raise ValueError("external load no-op source binding schema is malformed")
    if (
        type(binding.get("schema")) is not int
        or binding.get("schema") != 1
        or binding.get("binding_mode") != "verified-noop"
        or binding.get("runner_sha") != runner_sha
        or binding.get("app_target_sha") != app_target_sha
        or runner_sha == app_target_sha
    ):
        raise ValueError("external load no-op source identity is inconsistent")
    baseline = binding.get("baseline_identity")
    if (
        not isinstance(baseline, dict)
        or set(baseline) != _SOURCE_BASELINE_KEYS
        or type(baseline.get("schema")) is not int
        or baseline.get("schema") != 1
        or baseline.get("source_sha") != app_target_sha
        or not isinstance(baseline.get("release_slug"), str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}", baseline["release_slug"]) is None
        or not isinstance(baseline.get("release_json_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", baseline["release_json_sha256"]) is None
        or baseline.get("pending_operation") is not False
    ):
        raise ValueError("external load active release tuple is malformed")
    for key in ("current_link_dev", "release_dev"):
        if type(baseline.get(key)) is not int or baseline[key] < 0:
            raise ValueError("external load active release device is malformed")
    for key in ("current_link_ino", "release_ino"):
        if type(baseline.get(key)) is not int or baseline[key] <= 0:
            raise ValueError("external load active release inode is malformed")
    run_values = (
        binding.get("receipt_artifact_id"),
        binding.get("source_security_run_id"),
        binding.get("source_security_run_attempt"),
        binding.get("autodeploy_run_id"),
        binding.get("autodeploy_run_attempt"),
        binding.get("production_deploy_run_id"),
        binding.get("production_deploy_run_attempt"),
    )
    if any(not isinstance(value, str) or re.fullmatch(r"[1-9][0-9]{0,31}", value) is None for value in run_values):
        raise ValueError("external load source run identity is malformed")
    deploy_id = binding["production_deploy_run_id"]
    deploy_attempt = binding["production_deploy_run_attempt"]
    if binding.get("receipt_artifact_name") != f"platform-production-noop-source-receipt-{deploy_id}-{deploy_attempt}":
        raise ValueError("external load source receipt artifact name is malformed")
    if (
        not isinstance(binding.get("receipt_document_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", binding["receipt_document_sha256"]) is None
        or not isinstance(binding.get("cumulative_manifest_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", binding["cumulative_manifest_sha256"]) is None
        or not isinstance(binding.get("receipt_archive_sha256"), str)
        or re.fullmatch(r"[0-9a-f]{64}", binding["receipt_archive_sha256"]) is None
        or not isinstance(binding.get("receipt_artifact_digest"), str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", binding["receipt_artifact_digest"]) is None
        or binding["receipt_artifact_digest"].removeprefix("sha256:") != binding["receipt_archive_sha256"]
    ):
        raise ValueError("external load source receipt digest is malformed")
    try:
        canonical = json.dumps(
            binding, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("external load source binding is not canonical JSON") from exc
    if not isinstance(binding_digest, str) or hashlib.sha256(canonical).hexdigest() != binding_digest:
        raise ValueError("external load source binding digest does not match")
    output["source_git_sha"] = runner_sha
    output["app_target_sha"] = app_target_sha
    output["source_binding"] = dict(binding)
    output["source_binding_sha256"] = binding_digest


def _safe_queryid(value: Any) -> str | None:
    """Keep PostgreSQL's numeric query identifier without an unbounded echo."""

    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    raw = str(value)
    if re.fullmatch(r"-?[0-9]{1,19}", raw) is None:
        return None
    try:
        number = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    # PostgreSQL queryids are signed 64-bit values.  Constraining the value
    # here also bounds the public field if a malformed producer report is
    # presented to the projector.
    if not -(2**63) <= number <= (2**63 - 1):
        return None
    return str(number)


_WORKER_FAILURE_FIELDS = frozenset(
    {"schema", "stage", "exception_class", "module", "line", "traceback_truncated"}
)
_WORKER_FAILURE_STAGES = frozenset(
    {
        "worker_config_read",
        "worker_config_validate",
        "worker_identity",
        "worker_callback",
        "worker_report_write",
        "other",
    }
)
_WORKER_FAILURE_CLASSES = frozenset(
    {
        "assertion_error",
        "json_decode_error",
        "key_error",
        "namespace_integrity_error",
        "os_error",
        "other",
        "overflow_error",
        "runtime_error",
        "timeout_error",
        "type_error",
        "unicode_decode_error",
        "value_error",
    }
)
_WORKER_FAILURE_MODULES = frozenset(
    {"external_load", "load", "load_acceptance", "load_runtime", "load_worker", "other"}
)
_WORKER_FAILURE_MAX_LINE = 1_000_000


def _project_worker_failure(value: Any) -> dict[str, Any] | None:
    """Retain only the worker's closed, path-free failure discriminator."""

    if not isinstance(value, Mapping) or set(value) != _WORKER_FAILURE_FIELDS:
        return None
    schema = value.get("schema")
    stage = value.get("stage")
    exception_class = value.get("exception_class")
    module = value.get("module")
    line = value.get("line")
    truncated = value.get("traceback_truncated")
    if (
        type(schema) is not int
        or schema != 1
        or not isinstance(stage, str)
        or stage not in _WORKER_FAILURE_STAGES
        or not isinstance(exception_class, str)
        or exception_class not in _WORKER_FAILURE_CLASSES
        or not isinstance(module, str)
        or module not in _WORKER_FAILURE_MODULES
        or type(truncated) is not bool
        or (line is not None and (type(line) is not int or not 1 <= line <= _WORKER_FAILURE_MAX_LINE))
        or (module == "other" and line is not None)
        or (module != "other" and line is None)
        or (truncated is True and (module != "other" or line is not None))
    ):
        return None
    return {
        "schema": schema,
        "stage": stage,
        "exception_class": exception_class,
        "module": module,
        "line": line,
        "traceback_truncated": truncated,
    }


def _project_external_load(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {
        "schema": 1,
        "public_projection": True,
        "authoritative": False,
    }
    _project_source_identity(source, output)
    worker_failure = _project_worker_failure(source.get("worker_failure"))
    if worker_failure is not None:
        output["worker_failure"] = worker_failure
    passed = _copy_bool(source, "passed")
    if passed is not None:
        output["passed"] = passed
    status = source.get("status")
    if _allowed_string(
        status, frozenset({"complete", "incomplete", "failed", "unavailable", "other"})
    ) is not None:
        output["status"] = status
    for key in ("measurement_schema", "timing_schema"):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    run_window = _project_timestamp_window(source)
    run_started_at: datetime | None = None
    run_finished_at: datetime | None = None
    if run_window is not None:
        output["run_window"] = run_window
        run_started = _safe_utc_timestamp(run_window["started_at"])
        run_finished = _safe_utc_timestamp(run_window["finished_at"])
        if run_started is not None and run_finished is not None:
            run_started_at = run_started[1]
            run_finished_at = run_finished[1]
        output["run_window_status"] = "complete"
    else:
        output["run_window_status"] = "unavailable"
    mode = source.get("mode")
    output["mode"] = (
        mode
        if _allowed_string(mode, frozenset({"ready-vote", "read-mix", "page-load", "external-tournament-lifecycle", "other"}))
        is not None
        else "other"
    )
    if mode == "external-tournament-lifecycle":
        for key, fields in (
            ("terminal_counts", ("users", "tournaments", "min_revision", "max_revision", "completed",
                                 "joins", "votes", "yes_votes", "teams", "members", "matches", "decided")),
            ("profile_reads", ("teammate", "opponent", "other_roster")),
        ):
            counters = _mapping(source.get(key))
            output[key] = {
                name: counters[name] for name in fields
                if type(counters.get(name)) is int and 0 <= counters[name] <= 10000
            }
        polls = source.get("assignment_polls")
        if isinstance(polls, list) and len(polls) == 20 and all(type(n) is int and 1 <= n <= 120 for n in polls):
            output["assignment_polls"] = {"minimum": min(polls), "maximum": max(polls), "total": sum(polls)}
        identity = _mapping(_mapping(source.get("report_binding")).get("checks"))
        if identity.get("lifecycle_identity") is True:
            for field, regex in (
                ("external_run_attempt", r"[1-9][0-9]{0,8}"), ("fixture_manifest_sha256", r"[0-9a-f]{64}"),
            ):
                value = source.get(field)
                if isinstance(value, str) and re.fullmatch(regex, value):
                    output[field] = value
    arrival_model = source.get("arrival_model")
    if arrival_model in {
        "open_loop_scheduled_rate", "closed_loop_concurrency_ramp", "closed_loop_staggered_cohort"
    }:
        output["arrival_model"] = arrival_model
    scope = source.get("scope")
    if _allowed_string(
        scope, frozenset({"full_population", "logical_user_actions", "other"})
    ) is not None:
        output["scope"] = scope
    output["origin_class"] = "production_origin" if source.get("origin_class") == "production_origin" else "other"
    profile = _mapping(source.get("load_contract"))
    profile_id = _safe_profile_id(profile.get("profile_id")) or _safe_profile_id(source.get("profile_id"))
    if profile_id is not None:
        output["profile_id"] = profile_id
    profile_version = _copy_int(profile, "profile_version")
    if profile_version is None:
        profile_version = _copy_int(source, "profile_version")
    if profile_version is not None:
        output["profile_version"] = profile_version
    profile_digest = _safe_profile_digest(profile.get("profile_digest")) or _safe_profile_digest(source.get("profile_digest"))
    if profile_digest is not None:
        output["profile_digest"] = profile_digest
    for key in (
        "users",
        "tournaments",
        "duplicate_count",
        "manual_refresh_count",
        "concurrency",
        "dropped_work",
        "late_start_count",
    ):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    for key in (
        "wall_seconds",
        "opening_spread_seconds",
        "offered_logical_actions_per_second",
        "actual_arrival_logical_actions_per_second",
        "actual_arrival_requests_per_second",
        "offered_requests_per_second",
    ):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    concurrency_stages = source.get("concurrency_stages")
    if isinstance(concurrency_stages, list):
        projected_stages: list[int] = []
        for item in concurrency_stages[:128]:
            number = safe_int(item, maximum=10_000)
            if number is None:
                projected_stages = []
                break
            projected_stages.append(number)
        if projected_stages:
            output["concurrency_stages"] = projected_stages
    for key in ("partial_work", "dispatchable"):
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    inflight_unknown = _copy_bool(source, "inflight_unknown")
    if inflight_unknown is not None:
        output["inflight_unknown"] = inflight_unknown
    runtime = _mapping(source.get("runtime_budget"))
    runtime_output: dict[str, Any] = {}
    max_duration = _copy_int(runtime, "max_duration_seconds")
    if max_duration is not None:
        runtime_output["max_duration_seconds"] = max_duration
    for key in (
        "max_runner_minutes",
        "actual_elapsed_seconds",
        "actual_runner_seconds",
        "actual_runner_minutes",
    ):
        number = _copy_number(runtime, key)
        if number is not None:
            runtime_output[key] = number
    for key in (
        "within_duration_budget",
        "within_runner_budget",
        "budget_exceeded",
    ):
        flag = _copy_bool(runtime, key)
        if flag is not None:
            runtime_output[key] = flag
    runtime_phase = safe_phase(runtime.get("phase"))
    if runtime_phase != "other":
        runtime_output["phase"] = runtime_phase
    runtime_reason = runtime.get("reason")
    if runtime_reason in {"none", "max_duration_seconds", "max_runner_minutes"}:
        runtime_output["reason"] = runtime_reason
    if runtime_output:
        output["runtime_budget"] = runtime_output
    scenario = source.get("scenario_kind")
    if _allowed_string(
        scenario, frozenset({"slo", "stress", "spike", "capacity", "other"})
    ) is not None:
        output["scenario_kind"] = scenario
    transport = source.get("client_transport")
    if _allowed_string(transport, PUBLIC_CLIENT_TRANSPORTS) is not None:
        output["client_transport"] = transport
    trace = _mapping(source.get("trace"))
    if trace:
        trace_output: dict[str, Any] = {}
        available = _copy_bool(trace, "available")
        if available is not None:
            trace_output["available"] = available
        status = _copy_status(trace, "status")
        if status is not None:
            trace_output["status"] = status
        if "error_class" in trace:
            trace_output["error_class"] = safe_error_class(trace.get("error_class"))
        if trace_output:
            output["trace"] = trace_output
    for key in ("overall", "raw_http", "logical"):
        summary = _project_summary(source.get(key))
        if summary:
            output[key] = summary
    phases = _mapping(source.get("phases"))
    phase_output: dict[str, Any] = {}
    for raw_key, raw_value in phases.items():
        phase = safe_phase(raw_key)
        if phase != "other" or raw_key == "other":
            projected = _project_phase(raw_value)
            if projected:
                phase_output[phase] = projected
    if phase_output:
        output["phases"] = dict(sorted(phase_output.items()))
    phase_windows_source = source.get("phase_windows")
    phase_windows: list[dict[str, str]] = []
    phase_windows_status = "unavailable"
    if isinstance(phase_windows_source, list):
        if len(phase_windows_source) > 64:
            phase_windows_status = "truncated"
        elif run_started_at is not None and run_finished_at is not None:
            previous_finish: datetime | None = None
            valid_windows = True
            for item in phase_windows_source:
                row = _mapping(item)
                phase = safe_phase(row.get("phase"))
                window = _project_timestamp_window(
                    row, lower=run_started_at, upper=run_finished_at
                )
                if phase == "other" or window is None:
                    valid_windows = False
                    break
                start = _safe_utc_timestamp(window["started_at"])
                finish = _safe_utc_timestamp(window["finished_at"])
                if (
                    start is None
                    or finish is None
                    or (previous_finish is not None and start[1] < previous_finish)
                ):
                    valid_windows = False
                    break
                previous_finish = finish[1]
                phase_windows.append({"phase": phase, **window})
            if valid_windows:
                phase_windows_status = "complete"
            else:
                phase_windows = []
                phase_windows_status = "invalid"
        else:
            phase_windows_status = "unavailable"
    output["phase_windows_status"] = phase_windows_status
    if phase_windows_status == "complete":
        output["phase_windows"] = phase_windows
    output["client_resource_usage"] = _project_client_resource_usage(
        source.get("client_resource_usage"),
        run_started_at=run_started_at,
        run_finished_at=run_finished_at,
    )
    runner_cgroup_usage = _project_runner_cgroup_usage(source.get("runner_cgroup_usage"))
    if runner_cgroup_usage is not None:
        output["runner_cgroup_usage"] = runner_cgroup_usage
    capacity_attribution = _project_capacity_attribution(source.get("capacity_attribution"))
    if capacity_attribution is not None:
        if capacity_attribution.get("status") == "eligible" and not _capacity_claim_has_complete_inputs(
            source, output.get("client_resource_usage"), runner_cgroup_usage, capacity_attribution
        ):
            capacity_attribution = {
                "schema": 1,
                "status": "unknown",
                "reason": "effective_generator_quota_unknown",
                "capacity_attribution_eligible": None,
                "server_capacity_claim": None,
                "server_capacity_claim_status": "unknown",
                "server_capacity_claim_reason": "resource_correlation_not_provided",
                "capacity_scope": "generator_headroom_only",
                **(
                    {"load_model": capacity_attribution["load_model"]}
                    if "load_model" in capacity_attribution else {}
                ),
            }
        output["capacity_attribution"] = capacity_attribution
    timeout = _mapping(source.get("timeout_path_diagnostics"))
    if timeout:
        timeout_output: dict[str, Any] = {}
        enabled = _copy_bool(timeout, "enabled")
        if enabled is not None:
            timeout_output["enabled"] = enabled
        count = _copy_int(timeout, "request_count")
        if count is not None:
            timeout_output["request_count"] = count
        if timeout_output:
            output["timeout_path_diagnostics"] = timeout_output
    acceptance = _project_acceptance(source.get("acceptance"))
    if acceptance:
        output["acceptance"] = acceptance
    performance = _project_performance(source.get("performance"))
    if performance:
        output["performance"] = performance
    event_loop = _project_event_loop(source.get("event_loop"))
    if event_loop:
        output["event_loop"] = event_loop
    report_binding = _project_report_binding(source.get("report_binding"))
    if report_binding:
        output["report_binding"] = report_binding
    return output


def _project_connection_counts(value: Any) -> dict[str, int]:
    return _project_counter(value, frozenset({"total", "established", "limit", "used", "available"}))


def _project_waits(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in (
        "samples",
        "lock_waiters",
        "waiting_backends",
        "active_backends",
        "ungranted_locks",
        "backend_connections",
        "max_lock_waiters",
        "max_waiting_backends",
        "max_ungranted_locks",
        "mismatches",
    ):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    for key in (
        "max_waiting_query_ms",
        "max_lock_waiting_query_ms",
    ):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    waits = _project_nested_metric_map(source.get("wait_state_counts"), SAFE_WAIT_STATES)
    ownership = _project_nested_metric_map(
        source.get("backend_ownership"), SAFE_BACKENDS
    )
    if waits:
        output["wait_state_counts"] = waits
    if ownership:
        output["backend_ownership"] = ownership
    consistency = _mapping(source.get("backend_ownership_consistency"))
    consistency_output = _copy_fixed_fields(
        consistency,
        {"samples", "mismatches"},
        integer_keys=frozenset({"samples", "mismatches"}),
    )
    all_match = _copy_bool(consistency, "all_match")
    if all_match is not None:
        consistency_output["all_match"] = all_match
    if consistency_output:
        output["backend_ownership_consistency"] = consistency_output
    error = source.get("error_class")
    if error is not None:
        output["error_class"] = safe_error_class(error)
    return output


def _project_process_metrics(value: Any) -> dict[str, dict[str, Any]]:
    source = _mapping(value)
    output: dict[str, dict[str, Any]] = {}
    for label in PUBLIC_PROCESS_LABELS:
        row = _mapping(source.get(label))
        if not row:
            continue
        projected: dict[str, Any] = {}
        for key in (
            "process_count",
            "samples",
            "process_count_last",
            "process_count_max",
        ):
            number = _copy_int(row, key)
            if number is not None:
                projected[key] = number
        for key in (
            "cpu_percent",
            "rss_bytes",
            "read_bytes_per_second",
            "write_bytes_per_second",
            "avg_cpu_percent",
            "max_cpu_percent",
            "avg_rss_mb",
            "max_rss_mb",
            "avg_read_mb_per_second",
            "max_read_mb_per_second",
            "avg_write_mb_per_second",
            "max_write_mb_per_second",
        ):
            number = _copy_number(row, key)
            if number is not None:
                projected[key] = number
        if projected:
            output[label] = projected
    return dict(sorted(output.items()))


def _project_runner_cgroup_usage(value: Any) -> dict[str, Any] | None:
    """Project host-side runner evidence without PID, path or raw cgroup data."""

    source = _mapping(value)
    if type(source.get("schema")) is not int or source.get("schema") != 1:
        return None
    status = source.get("status")
    reason = source.get("reason")
    allowed_reasons = {
        "none", "trusted_runner_context_unavailable", "workload_cgroup_mismatch",
        "runner_namespace_binding_invalid", "runner_cgroup_snapshot_incomplete",
        "workload_identity_changed", "runner_cgroup_identity_changed", "runner_sample_limit",
        "runner_sampler_join_timeout", "runner_membership_changed", "runner_final_snapshot_invalid",
        "runner_samples_incomplete", "runner_hierarchy_changed", "runner_cpuset_incomplete",
        "runner_cpu_quota_changed", "runner_cpu_quota_incomplete", "runner_sample_clock_invalid",
        "runner_cpu_stat_incomplete", "runner_cpu_counter_reset", "runner_throttle_evidence_unavailable", "runner_snapshot_unavailable",
        "runner_snapshot_invalid", "runner_context_unavailable",
    }
    if status not in {"complete", "unknown"} or reason not in allowed_reasons:
        return None
    environment = source.get("runner_environment")
    if environment not in {"github-hosted", "unknown"}:
        return None
    identity_source = _mapping(source.get("identity"))
    identity_keys = {
        "outer_pid_namespace_matches_pid1", "outer_mount_namespace_matches_pid1",
        "outer_cgroup_namespace_matches_pid1", "target_cgroup_namespace_matches_outer",
        "target_mount_namespace_is_isolated", "target_pid_namespace_is_isolated",
        "global_cgroup2_mount", "workload_membership_matches_outer",
    }
    identity: dict[str, bool] = {}
    if identity_source:
        if set(identity_source) != identity_keys or any(type(v) is not bool for v in identity_source.values()):
            return None
        identity = dict(identity_source)
    output: dict[str, Any] = {
        "schema": 1, "status": status, "reason": reason,
        "runner_environment": environment,
        "sample_count": safe_int(source.get("sample_count"), maximum=4096) or 0,
        "identity": identity,
    }
    if status == "unknown":
        return output
    if (
        reason != "none" or environment != "github-hosted"
        or set(identity) != identity_keys or any(value is not True for value in identity.values())
    ):
        return {**output, "status": "unknown", "reason": "runner_namespace_binding_invalid"}
    window = finite_number(source.get("window_seconds"))
    capacity = finite_number(source.get("effective_cpu_capacity_cores"))
    usage = finite_number(source.get("max_cgroup_cpu_usage_cores"))
    throttled = safe_int(source.get("max_visible_throttled_periods_delta"), maximum=10**15)
    sample_count = safe_int(source.get("sample_count"), maximum=4096)
    if (
        window is None or not 0 < window <= 14400
        or capacity is None or not 0 < capacity <= 4096
        or usage is None or not 0 <= usage <= 4096
        or throttled is None or sample_count is None or sample_count < 3
    ):
        return {**output, "status": "unknown", "reason": "runner_samples_incomplete"}
    output.update({
        "sample_count": sample_count,
        "window_seconds": window,
        "effective_cpu_capacity_cores": capacity,
        "max_cgroup_cpu_usage_cores": usage,
        "max_visible_throttled_periods_delta": throttled,
    })
    return output


def _project_capacity_attribution(value: Any) -> dict[str, Any] | None:
    source = _mapping(value)
    if type(source.get("schema")) is not int or source.get("schema") != 1:
        return None
    status = source.get("status")
    reason = source.get("reason")
    load_model = source.get("load_model")
    allowed = {
        "headroom_observed", "client_queue_lag", "work_under_delivered",
        "generator_quota_throttled", "generator_cpu_saturated",
        "effective_generator_quota_unknown", "quota_hierarchy_incomplete",
        "generator_cpu_evidence_invalid", "delivery_evidence_missing",
        "delivery_evidence_invalid", "queue_evidence_missing", "queue_evidence_invalid",
        "invalid_load_model", "not_capacity_profile",
        "trusted_runner_evidence_missing", "trusted_runner_evidence_incomplete",
        "runner_window_incomplete",
    }
    if status not in {"eligible", "ineligible", "unknown", "not_applicable"} or reason not in allowed:
        return None
    if load_model not in {
        "open_loop_scheduled_rate", "closed_loop_concurrency_ramp", "closed_loop_staggered_cohort"
    }:
        if reason != "invalid_load_model" or status != "unknown":
            return None
    claim = source.get("server_capacity_claim")
    attribution_eligible = source.get("capacity_attribution_eligible")
    expected_eligible = True if status == "eligible" else False if status == "ineligible" else None
    if (
        claim is not None
        or source.get("server_capacity_claim_status") != "unknown"
        or source.get("server_capacity_claim_reason") != "resource_correlation_not_provided"
        or attribution_eligible is not expected_eligible
        or source.get("capacity_scope") != "generator_headroom_only"
    ):
        return None
    if status == "eligible" and reason != "headroom_observed":
        return None
    if status == "not_applicable" and reason != "not_capacity_profile":
        return None
    if status == "unknown" and reason not in {
        "effective_generator_quota_unknown", "quota_hierarchy_incomplete",
        "generator_cpu_evidence_invalid", "delivery_evidence_missing",
        "delivery_evidence_invalid", "queue_evidence_missing", "queue_evidence_invalid",
        "invalid_load_model",
        "trusted_runner_evidence_missing", "trusted_runner_evidence_incomplete",
        "runner_window_incomplete",
    }:
        return None
    output: dict[str, Any] = {
        "schema": 1, "status": status, "reason": reason,
        "capacity_attribution_eligible": attribution_eligible,
        "server_capacity_claim": None,
        "server_capacity_claim_status": "unknown",
        "server_capacity_claim_reason": "resource_correlation_not_provided",
        "capacity_scope": "generator_headroom_only",
    }
    if load_model in {"open_loop_scheduled_rate", "closed_loop_concurrency_ramp", "closed_loop_staggered_cohort"}:
        output["load_model"] = load_model
    for key in ("offered_actions", "started_actions", "max_visible_throttled_periods_delta"):
        number = _copy_int(source, key)
        if number is not None and number >= 0:
            output[key] = number
    for key in (
        "effective_cpu_capacity_cores", "max_process_cpu_percent", "max_cgroup_cpu_usage_cores",
        "client_queue_lag_floor_ms", "executor_queue_p95_ms", "executor_queue_p99_ms",
        "schedule_delay_p95_ms", "schedule_delay_p99_ms",
    ):
        number = _copy_number(source, key)
        if number is not None and number >= 0:
            output[key] = number
    if status == "eligible" and (
        output.get("client_queue_lag_floor_ms") != CAPACITY_ATTRIBUTION_LAG_FLOOR_MS
        or output.get("executor_queue_p95_ms") is None
        or output.get("executor_queue_p99_ms") is None
        or (load_model == "open_loop_scheduled_rate" and (
            output.get("schedule_delay_p95_ms") is None or output.get("schedule_delay_p99_ms") is None
        ))
        or (load_model != "open_loop_scheduled_rate" and (
            output.get("schedule_delay_p95_ms") is not None or output.get("schedule_delay_p99_ms") is not None
        ))
    ):
        return None
    return output


def _capacity_claim_has_complete_inputs(
    report: Mapping[str, Any], usage: Any, runner_usage: Any,
    attribution: Mapping[str, Any],
) -> bool:
    """Refuse server-capacity claims without complete quota and delivery proof."""

    usage_row = _mapping(usage)
    cgroup = _mapping(usage_row.get("cgroup_diagnostics"))
    if (
        usage_row.get("status") != "complete"
        or usage_row.get("cpu_capacity_status") not in {"known", "unknown"}
        or cgroup.get("status") != "complete"
    ):
        return False
    runner = _mapping(runner_usage)
    identity = _mapping(runner.get("identity"))
    if (
        runner.get("status") != "complete"
        or runner.get("reason") != "none"
        or runner.get("runner_environment") != "github-hosted"
        or not identity or any(value is not True for value in identity.values())
        or (safe_int(runner.get("sample_count"), maximum=4096) or 0) < 3
        or (finite_number(runner.get("window_seconds")) or 0) <= 0
    ):
        return False
    runner_capacity = runner.get("effective_cpu_capacity_cores")
    samples = usage_row.get("samples")
    ancestors = cgroup.get("visible_ancestors")
    if (
        isinstance(runner_capacity, bool) or not isinstance(runner_capacity, (int, float))
        or not math.isfinite(runner_capacity) or runner_capacity <= 0
        or not isinstance(samples, list) or not samples
        or type(usage_row.get("sample_count")) is not int
        or usage_row["sample_count"] != len(samples)
        or not isinstance(ancestors, list) or not ancestors
    ):
        return False
    process_cpu_values = []
    for sample in samples:
        row = _mapping(sample)
        value = finite_number(row.get("process_cpu_percent"))
        if value is None or value < 0:
            return False
        process_cpu_values.append(value)
    throttled_values = []
    for ancestor in ancestors:
        row = _mapping(ancestor)
        delta = _mapping(row.get("cpu_stat_delta"))
        value = safe_int(delta.get("nr_throttled"), maximum=10**15)
        if row.get("cpu_stat_completeness") != "complete" or value is None:
            return False
        throttled_values.append(value)
    if (
        attribution.get("max_process_cpu_percent") != round(max(process_cpu_values), 4)
        or attribution.get("max_visible_throttled_periods_delta") != max(throttled_values)
        or attribution.get("max_visible_throttled_periods_delta") != 0
        or attribution.get("effective_cpu_capacity_cores") != runner_capacity
        or attribution.get("max_cgroup_cpu_usage_cores") != runner.get("max_cgroup_cpu_usage_cores")
        or runner.get("max_visible_throttled_periods_delta") != 0
        or runner.get("max_cgroup_cpu_usage_cores", math.inf) >= runner.get("effective_cpu_capacity_cores", 0)
    ):
        return False
    timing_root = _mapping(report.get("logical"))
    timing = _mapping(timing_root.get("timing"))
    names = (
        "expected_count", "submitted_count", "started_count", "completed_count",
        "scheduled_count", "response_completion_count", "user_observed_count",
    )
    values = [timing.get(name) for name in names]
    dropped = timing.get("dropped_work")
    late_starts = timing.get("late_start_count")
    if (
        timing.get("partial") is not False
        or any(type(value) is not int or value < 0 for value in values)
        or len(set(values)) != 1
        or type(dropped) is not int or dropped != 0
        or type(late_starts) is not int or late_starts < 0
    ):
        return False
    queue = _mapping(timing.get("executor_queue_wait"))
    queue_count, queue_max = queue.get("count"), queue.get("max_ms")
    queue_p95, queue_p99 = queue.get("p95_ms"), queue.get("p99_ms")
    schedule = _mapping(timing.get("schedule_delay"))
    schedule_p95, schedule_p99 = schedule.get("p95_ms"), schedule.get("p99_ms")
    model = attribution.get("load_model")
    if report.get("arrival_model") != model:
        return False
    if (
        type(queue_count) is not int or queue_count != values[3]
        or isinstance(queue_max, bool) or not isinstance(queue_max, (int, float))
        or not math.isfinite(queue_max) or queue_max < 0
        or isinstance(queue_p95, bool) or not isinstance(queue_p95, (int, float))
        or not math.isfinite(queue_p95) or not 0 <= queue_p95 <= queue_max
        or isinstance(queue_p99, bool) or not isinstance(queue_p99, (int, float))
        or not math.isfinite(queue_p99) or not queue_p95 <= queue_p99 <= queue_max
        or attribution.get("client_queue_lag_floor_ms") != CAPACITY_ATTRIBUTION_LAG_FLOOR_MS
        or attribution.get("executor_queue_p95_ms") != round(float(queue_p95), 3)
        or attribution.get("executor_queue_p99_ms") != round(float(queue_p99), 3)
        or queue_p99 > CAPACITY_ATTRIBUTION_LAG_FLOOR_MS
    ):
        return False
    if model == "open_loop_scheduled_rate":
        if (
            isinstance(schedule_p95, bool) or not isinstance(schedule_p95, (int, float))
            or not math.isfinite(schedule_p95) or schedule_p95 < 0
            or isinstance(schedule_p99, bool) or not isinstance(schedule_p99, (int, float))
            or not math.isfinite(schedule_p99) or schedule_p99 < schedule_p95
            or schedule_p99 > CAPACITY_ATTRIBUTION_LAG_FLOOR_MS
            or attribution.get("schedule_delay_p95_ms") != round(float(schedule_p95), 3)
            or attribution.get("schedule_delay_p99_ms") != round(float(schedule_p99), 3)
        ):
            return False
    elif attribution.get("schedule_delay_p95_ms") is not None or attribution.get("schedule_delay_p99_ms") is not None:
        return False
    return (
        attribution.get("reason") == "headroom_observed"
        and attribution.get("capacity_attribution_eligible") is True
        and attribution.get("server_capacity_claim") is None
        and attribution.get("server_capacity_claim_status") == "unknown"
        and attribution.get("server_capacity_claim_reason") == "resource_correlation_not_provided"
        and attribution.get("capacity_scope") == "generator_headroom_only"
        and attribution.get("offered_actions") == values[0]
        and attribution.get("started_actions") == values[2]
    )


def _project_cpu_core_percent(value: Any) -> dict[str, float]:
    source = _mapping(value)
    output: dict[str, float] = {}
    for key, raw in source.items():
        if not isinstance(key, str) or key not in PUBLIC_CPU_CORE_KEYS:
            continue
        if isinstance(raw, bool):
            return {}
        number = finite_number(raw)
        if number is None or not 0 <= number <= 100:
            return {}
        output[key] = number
    return dict(sorted(output.items()))


def _observer_timeline_metrics_valid(row: dict[str, Any]) -> bool:
    """Reject malformed values for selected metrics without rejecting absence."""

    for key in ("cpu_per_core_percent", "cpu_steal_per_core_percent"):
        value = row.get(key)
        if value is None:
            continue
        if not isinstance(value, dict):
            return False
        for core, raw in value.items():
            if core not in PUBLIC_CPU_CORE_KEYS or raw is None:
                continue
            number = finite_number(raw)
            if number is None or number > 100:
                return False

    postgres_cpu = row.get("postgres_cpu_percent")
    if postgres_cpu is not None:
        number = finite_number(postgres_cpu)
        if number is None or number > 100_000:
            return False

    process_integer_fields = frozenset(
        {"process_count", "samples", "process_count_last", "process_count_max"}
    )
    process_number_fields = frozenset(
        {
            "cpu_percent",
            "rss_bytes",
            "read_bytes_per_second",
            "write_bytes_per_second",
            "avg_cpu_percent",
            "max_cpu_percent",
            "avg_rss_mb",
            "max_rss_mb",
            "avg_read_mb_per_second",
            "max_read_mb_per_second",
            "avg_write_mb_per_second",
            "max_write_mb_per_second",
        }
    )
    for key in ("api_process", "web_process", "nginx_process"):
        process = row.get(key)
        if process is None:
            continue
        if not isinstance(process, dict):
            return False
        for field in process_integer_fields:
            if field in process and process[field] is not None:
                if safe_int(process[field]) is None:
                    return False
        for field in process_number_fields:
            if field in process and process[field] is not None:
                number = finite_number(process[field])
                if number is None or (key == "nginx_process" and number < 0):
                    return False

    nginx_cpu_status = row.get("nginx_cpu_status")
    nginx_process = row.get("nginx_process")
    if nginx_cpu_status is not None:
        if nginx_cpu_status not in {"known", "unknown"}:
            return False
        if nginx_cpu_status == "known":
            if not isinstance(nginx_process, dict):
                return False
            process_count = safe_int(nginx_process.get("process_count"))
            cpu_percent = finite_number(nginx_process.get("cpu_percent"))
            core_source = row.get("cpu_per_core_percent")
            has_valid_core_sample = isinstance(core_source, dict) and any(
                isinstance(core, str)
                and core in PUBLIC_CPU_CORE_KEYS
                and finite_number(value) is not None
                and 0 <= finite_number(value) <= 100
                for core, value in core_source.items()
            )
            if (
                process_count is None
                or process_count <= 0
                or cpu_percent is None
                or cpu_percent < 0
                or not has_valid_core_sample
            ):
                return False
        elif nginx_process is not None:
            return False
    elif nginx_process is not None:
        return False

    connection_fields = frozenset({"total", "established", "limit", "used", "available"})
    for key in ("api_connections",):
        counts = row.get(key)
        if counts is None:
            continue
        if not isinstance(counts, dict):
            return False
        for field in connection_fields:
            if field in counts and counts[field] is not None:
                if safe_int(counts[field]) is None:
                    return False

    for key in (
        "postgres_tcp_established_connections",
        "postgres_backend_connections",
    ):
        value = row.get(key)
        if value is not None and safe_int(value, maximum=1_000_000) is None:
            return False

    waits = row.get("postgres_waits")
    if waits is not None:
        if not isinstance(waits, dict):
            return False
        wait_integer_fields = frozenset(
            {
                "samples",
                "lock_waiters",
                "waiting_backends",
                "active_backends",
                "ungranted_locks",
                "backend_connections",
                "max_lock_waiters",
                "max_waiting_backends",
                "max_ungranted_locks",
                "mismatches",
            }
        )
        wait_number_fields = frozenset(
            {"max_waiting_query_ms", "max_lock_waiting_query_ms"}
        )
        for field in wait_integer_fields:
            if field in waits and waits[field] is not None and safe_int(waits[field]) is None:
                return False
        for field in wait_number_fields:
            if field in waits and waits[field] is not None and finite_number(waits[field]) is None:
                return False
        for map_key, allowed in (
            ("wait_state_counts", SAFE_WAIT_STATES),
            ("backend_ownership", SAFE_BACKENDS),
        ):
            metric_map = waits.get(map_key)
            if metric_map is None:
                continue
            if not isinstance(metric_map, dict):
                return False
            for label, raw in metric_map.items():
                if label not in allowed or raw is None:
                    continue
                if isinstance(raw, dict):
                    for field in PUBLIC_METRIC_FIELDS:
                        if field not in raw or raw[field] is None:
                            continue
                        number = safe_int(raw[field]) if field == "count" else finite_number(raw[field])
                        if number is None:
                            return False
                elif safe_int(raw) is None:
                    return False
        consistency = waits.get("backend_ownership_consistency")
        if consistency is not None:
            if not isinstance(consistency, dict):
                return False
            for field in ("samples", "mismatches"):
                if field in consistency and consistency[field] is not None:
                    if safe_int(consistency[field]) is None:
                        return False
            if (
                "all_match" in consistency
                and consistency["all_match"] is not None
                and type(consistency["all_match"]) is not bool
            ):
                return False

    backlog = row.get("celery_backlog")
    if backlog is not None:
        if not isinstance(backlog, dict):
            return False
        if "samples" in backlog and backlog["samples"] is not None:
            if safe_int(backlog["samples"]) is None:
                return False
        queue_map = backlog.get("by_queue")
        if queue_map is not None:
            if not isinstance(queue_map, dict):
                return False
            for queue, raw in queue_map.items():
                if queue not in PUBLIC_QUEUE_NAMES or raw is None:
                    continue
                if isinstance(raw, dict):
                    for field in PUBLIC_METRIC_FIELDS:
                        if field not in raw or raw[field] is None:
                            continue
                        number = safe_int(raw[field]) if field == "count" else finite_number(raw[field])
                        if number is None:
                            return False
                elif safe_int(raw) is None:
                    return False
    return True


def _project_observer_timeline(
    value: Any,
    *,
    started_at: datetime | None,
    finished_at: datetime | None,
    expected_samples: int | None,
) -> tuple[str, list[dict[str, Any]]]:
    """Project bounded resource samples only when the complete series is valid."""

    if started_at is None or finished_at is None or not isinstance(value, list):
        return "unavailable", []
    if len(value) > PUBLIC_OBSERVER_TIMELINE_LIMIT:
        return "truncated", []
    if expected_samples is None or expected_samples != len(value) or not value:
        return "invalid", []
    output: list[dict[str, Any]] = []
    previous: datetime | None = None
    for item in value:
        row = _mapping(item)
        timestamp = _safe_utc_timestamp(row.get("timestamp"))
        if (
            timestamp is None
            or timestamp[1] < started_at
            or timestamp[1] > finished_at
            or (previous is not None and timestamp[1] <= previous)
            or not _observer_timeline_metrics_valid(row)
        ):
            return "invalid", []
        previous = timestamp[1]
        projected: dict[str, Any] = {"timestamp": timestamp[0]}
        for key in ("cpu_per_core_percent", "cpu_steal_per_core_percent"):
            cores = _project_cpu_core_percent(row.get(key))
            if cores:
                projected[key] = cores
        postgres_cpu = row.get("postgres_cpu_percent")
        if not isinstance(postgres_cpu, bool):
            number = finite_number(postgres_cpu)
            if number is not None and 0 <= number <= 100_000:
                projected["postgres_cpu_percent"] = number
        process_source = {
            "deadlock-api": row.get("api_process"),
            "deadlock-web": row.get("web_process"),
        }
        nginx_cpu_status = row.get("nginx_cpu_status")
        if nginx_cpu_status is not None:
            projected["nginx_cpu_status"] = nginx_cpu_status
            if nginx_cpu_status == "known":
                process_source["nginx"] = row.get("nginx_process")
        processes = _project_process_metrics(process_source)
        if processes:
            projected["processes"] = processes
        for key in ("api_connections",):
            connections = _project_connection_counts(row.get(key))
            if connections:
                projected[key] = connections
        for key in (
            "postgres_tcp_established_connections",
            "postgres_backend_connections",
        ):
            number = safe_int(row.get(key), maximum=1_000_000)
            if number is not None:
                projected[key] = number
        waits = _project_waits(row.get("postgres_waits"))
        if waits:
            projected["postgres_waits"] = waits
        backlog_source = _mapping(row.get("celery_backlog"))
        backlog = _project_nested_metric_map(
            backlog_source.get("by_queue"), PUBLIC_QUEUE_NAMES
        )
        if backlog:
            projected["celery_backlog"] = backlog
        output.append(projected)
    return "complete", output


def _project_client_resource_usage(
    value: Any,
    *,
    run_started_at: datetime | None,
    run_finished_at: datetime | None,
) -> dict[str, Any]:
    source = _mapping(value)
    status = source.get("status")
    if status not in {"complete", "incomplete", "unavailable", "truncated"}:
        status = "unavailable"
    output: dict[str, Any] = {
        "schema": 1,
        "status": status,
        "scope": "load_worker_process",
        "cpu_capacity_basis": "affinity_and_cgroup_v2_cpu_max",
    }
    interval = _copy_int(source, "sample_interval_ms")
    if interval is not None and 100 <= interval <= 60_000:
        output["sample_interval_ms"] = interval
    capacity = _copy_int(source, "affinity_cpu_count")
    if capacity is not None and 1 <= capacity <= 4096:
        output["affinity_cpu_count"] = capacity
    effective_capacity = source.get("effective_cpu_capacity_cores")
    effective_number: float | None = None
    if not isinstance(effective_capacity, bool):
        effective_number = finite_number(effective_capacity)
    capacity_status = source.get("cpu_capacity_status")
    capacity_reason = source.get("cpu_capacity_reason")
    allowed_capacity_reasons = {
        "known",
        "cgroup_record_unavailable",
        "cgroup_record_invalid",
        "cgroup_v2_unavailable",
        "cgroup_path_invalid",
        "cpu_max_missing",
        "cpu_max_unavailable",
        "cpu_max_invalid",
        "cgroup_ancestor_limit",
        "affinity_unavailable",
        "affinity_invalid",
        "cgroup_capacity_unavailable",
        "trusted_host_root_unproven",
    }
    if capacity_reason not in allowed_capacity_reasons:
        capacity_reason = "unknown"
    if (
        capacity_status == "known"
        and capacity_reason == "known"
        and effective_number is not None
        and 0 < effective_number <= 4096
    ):
        output["effective_cpu_capacity_cores"] = effective_number
        output["cpu_capacity_status"] = "known"
    else:
        output["cpu_capacity_status"] = "unknown"
        if capacity_status == "known" or capacity_reason == "known":
            capacity_reason = "unknown"
    output["cpu_capacity_reason"] = capacity_reason
    cgroup_diagnostics = _project_cgroup_diagnostics(source.get("cgroup_diagnostics"))
    if cgroup_diagnostics is not None:
        output["cgroup_diagnostics"] = cgroup_diagnostics
    raw_rows = source.get("samples")
    expected = _copy_int(source, "sample_count")
    if not isinstance(raw_rows, list):
        output["status"] = "unavailable"
        output["sample_count"] = 0
        output["samples"] = []
        return output
    if len(raw_rows) > PUBLIC_CLIENT_RESOURCE_SAMPLE_LIMIT:
        output["status"] = "truncated"
        output["sample_count"] = 0
        output["samples"] = []
        return output
    if status != "complete":
        output["sample_count"] = 0
        output["samples"] = []
        return output
    if expected != len(raw_rows) or run_started_at is None or run_finished_at is None:
        output["status"] = "incomplete"
        output["sample_count"] = 0
        output["samples"] = []
        return output
    projected_rows: list[dict[str, Any]] = []
    previous: datetime | None = None
    for item in raw_rows:
        row = _mapping(item)
        interval_start = _safe_utc_timestamp(row.get("interval_started_at"))
        timestamp = _safe_utc_timestamp(row.get("timestamp"))
        process_cpu = row.get("process_cpu_percent")
        interval_elapsed = row.get("interval_elapsed_ms")
        if (
            interval_start is None
            or timestamp is None
            or interval_start[1] < run_started_at
            or timestamp[1] > run_finished_at
            or interval_start[1] >= timestamp[1]
            or (previous is not None and interval_start[1] < previous)
            or (previous is not None and timestamp[1] <= previous)
            or isinstance(process_cpu, bool)
            or isinstance(interval_elapsed, bool)
        ):
            output["status"] = "incomplete"
            output["sample_count"] = 0
            output["samples"] = []
            return output
        process_number = finite_number(process_cpu)
        elapsed_number = finite_number(interval_elapsed)
        if (
            process_number is None
            or not 0 <= process_number <= 100_000
            or elapsed_number is None
            or not 100 <= elapsed_number <= 60_000
            or abs((timestamp[1] - interval_start[1]).total_seconds() * 1000 - elapsed_number)
            > max(500.0, elapsed_number * 0.25)
        ):
            output["status"] = "incomplete"
            output["sample_count"] = 0
            output["samples"] = []
            return output
        previous = timestamp[1]
        safe_row: dict[str, Any] = {
            "interval_started_at": interval_start[0],
            "timestamp": timestamp[0],
            "interval_elapsed_ms": elapsed_number,
            "process_cpu_percent": process_number,
        }
        projected_rows.append(safe_row)
    output["sample_count"] = len(projected_rows)
    output["samples"] = projected_rows
    if not projected_rows and status == "complete":
        output["status"] = "incomplete"
    return output


def _project_cgroup_diagnostics(value: Any) -> dict[str, Any] | None:
    """Project bounded path-free generator cgroup evidence through a closed schema."""

    source = _mapping(value)
    if not source:
        return None
    allowed_reasons = {
        "cgroup_record_unavailable",
        "cgroup_record_invalid",
        "cgroup2_mount_missing",
        "cgroup2_mount_ambiguous",
        "mountinfo_unavailable",
        "mountinfo_invalid",
        "cgroup_mount_mapping_invalid",
        "namespace_identity_unavailable",
        "cpu_max_unavailable",
        "cpu_max_invalid",
        "cpu_stat_unavailable",
        "cpu_stat_invalid",
        "cpu_stat_partial",
        "cpu_stat_keys_changed",
        "visible_ancestor_limit",
        "namespace_identity_changed",
        "membership_changed",
        "mount_identity_changed",
        "cpu_max_changed",
        "cpu_stat_reset",
        "trusted_host_root_unproven",
        "diagnostics_invalid",
    }
    raw_reasons = source.get("reasons")
    reasons: list[str] = []
    malformed = False
    if "reasons" in source and not isinstance(raw_reasons, list):
        malformed = True
    if isinstance(raw_reasons, list):
        if len(raw_reasons) > 16:
            malformed = True
        for reason in raw_reasons[:16]:
            if not isinstance(reason, str):
                malformed = True
                continue
            if reason not in allowed_reasons:
                malformed = True
            elif reason not in reasons:
                reasons.append(reason)
    if "trusted_host_root_unproven" not in reasons:
        reasons.append("trusted_host_root_unproven")
    raw_status = source.get("status")
    visible_status = source.get("visible_evidence_status")
    valid_statuses = {"complete", "incomplete", "unavailable"}
    if (
        "status" not in source
        or not isinstance(raw_status, str)
        or raw_status not in valid_statuses
    ):
        malformed = True
    if (
        not isinstance(visible_status, str)
        or visible_status not in valid_statuses
    ):
        malformed = True
    if (
        isinstance(raw_status, str)
        and raw_status in valid_statuses
        and isinstance(visible_status, str)
        and visible_status in valid_statuses
        and raw_status != visible_status
    ):
        malformed = True
    requested_status = (
        visible_status
        if isinstance(visible_status, str) and visible_status in valid_statuses
        else "unavailable"
    )
    incomplete_reasons = allowed_reasons - {"trusted_host_root_unproven"}
    if requested_status == "complete" and any(
        reason in incomplete_reasons for reason in reasons
    ):
        malformed = True
    if malformed:
        requested_status = "incomplete"
    output: dict[str, Any] = {
        "schema": 1,
        "status": requested_status,
        "quota_completeness": "unknown",
        "reasons": sorted(reasons),
    }
    for key in (
        "namespace_identity_stable",
        "membership_stable",
        "mount_identity_stable",
        "visible_mount_root_is_global",
    ):
        value_bool = _copy_bool(source, key)
        if value_bool is not None:
            output[key] = value_bool
    raw_rows = source.get("visible_ancestors")
    declared_count = safe_int(source.get("visible_ancestor_count"), maximum=32)
    rows: list[dict[str, Any]] = []
    malformed = malformed or not isinstance(raw_rows, list) or len(raw_rows) > 32
    if isinstance(raw_rows, list) and len(raw_rows) <= 32:
        for raw_row in raw_rows:
            row = _mapping(raw_row)
            kind = row.get("cpu_max_kind")
            period = safe_int(row.get("cpu_max_period_us"), maximum=10**15)
            if (
                not isinstance(kind, str)
                or kind not in {"max", "quota", "unavailable"}
            ):
                malformed = True
                break
            projected_row: dict[str, Any] = {"cpu_max_kind": kind}
            counter_completeness = row.get("cpu_stat_completeness")
            if not isinstance(counter_completeness, str) or counter_completeness not in {
                "complete",
                "partial",
                "unavailable",
            }:
                malformed = True
                break
            projected_row["cpu_stat_completeness"] = counter_completeness
            cpuset_count = safe_int(row.get("cpuset_cpu_count"), maximum=4096)
            if cpuset_count is not None:
                if cpuset_count <= 0:
                    malformed = True
                    break
                projected_row["cpuset_cpu_count"] = cpuset_count
            if kind in {"max", "quota"}:
                if period is None or period <= 0:
                    malformed = True
                    break
                projected_row["cpu_max_period_us"] = period
            elif "cpu_max_period_us" in row or "cpu_max_quota_us" in row:
                malformed = True
                break
            if kind == "quota":
                quota = safe_int(row.get("cpu_max_quota_us"), maximum=10**15)
                if quota is None or quota <= 0:
                    malformed = True
                    break
                projected_row["cpu_max_quota_us"] = quota
            elif "cpu_max_quota_us" in row:
                malformed = True
                break
            raw_delta = row.get("cpu_stat_delta")
            if raw_delta is not None:
                delta = _mapping(raw_delta)
                expected_keys = {
                    "usage_usec",
                    "user_usec",
                    "system_usec",
                    "nr_periods",
                    "nr_throttled",
                    "throttled_usec",
                }
                projected_delta: dict[str, int] = {}
                if not delta or not set(delta).issubset(expected_keys):
                    malformed = True
                    break
                for key in sorted(delta):
                    number = safe_int(delta.get(key), maximum=10**15)
                    if number is None:
                        malformed = True
                        break
                    projected_delta[key] = number
                if malformed:
                    break
                if counter_completeness == "unavailable" or (
                    counter_completeness == "complete"
                    and set(projected_delta) != expected_keys
                ) or (
                    counter_completeness == "partial"
                    and set(projected_delta)
                    != {"usage_usec", "user_usec", "system_usec"}
                ):
                    malformed = True
                    break
                projected_row["cpu_stat_delta"] = projected_delta
            elif counter_completeness != "unavailable":
                malformed = True
                break
            rows.append(projected_row)
    if declared_count is None or declared_count != len(rows):
        malformed = True
    if requested_status == "complete":
        identity_flags = (
            "namespace_identity_stable",
            "membership_stable",
            "mount_identity_stable",
        )
        if (
            not rows
            or any(row.get("cpu_max_kind") not in {"max", "quota"} for row in rows)
            or any(output.get(key) is not True for key in identity_flags)
            or any(
                not isinstance(row.get("cpu_stat_delta"), dict)
                or row.get("cpu_stat_completeness") != "complete"
                or set(row["cpu_stat_delta"])
                != {
                    "usage_usec",
                    "user_usec",
                    "system_usec",
                    "nr_periods",
                    "nr_throttled",
                    "throttled_usec",
                }
                for row in rows
            )
        ):
            malformed = True
    identities_stable = all(
        output.get(key) is True
        for key in (
            "namespace_identity_stable",
            "membership_stable",
            "mount_identity_stable",
        )
    )
    unsafe_partial_reasons = {
        "namespace_identity_changed",
        "membership_changed",
        "mount_identity_changed",
        "cpu_stat_reset",
        "diagnostics_invalid",
    }
    if malformed:
        output["status"] = "incomplete"
        if "diagnostics_invalid" not in output["reasons"]:
            output["reasons"] = sorted([*output["reasons"], "diagnostics_invalid"])
        rows = []
    elif requested_status == "unavailable" or not identities_stable or any(
        reason in unsafe_partial_reasons for reason in output["reasons"]
    ):
        rows = []
    output["visible_ancestor_count"] = len(rows)
    output["visible_ancestors"] = rows
    return output


def _project_system(
    value: Any,
    *,
    observation_started_at: datetime | None = None,
    observation_finished_at: datetime | None = None,
) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in ("samples",):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    for key in ("interval_seconds", "postgres_cpu_percent"):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    for key in ("memory", "swap", "load_average_1m", "postgres_cpu_percent", "gunicorn_workers"):
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    for key in (
        "nginx_established_connections",
        "postgres_tcp_established_connections",
        "postgres_backend_connections",
        "redis_established_connections",
    ):
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    cpu_by_core = _mapping(source.get("cpu_per_core"))
    projected_cpu: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in cpu_by_core.items():
        if isinstance(raw_key, str) and raw_key in PUBLIC_CPU_CORE_KEYS:
            metric = _project_metric(raw_value)
            if metric:
                projected_cpu[raw_key] = metric
    if projected_cpu:
        output["cpu_per_core"] = dict(sorted(projected_cpu.items()))
    steal = _mapping(source.get("cpu_steal_per_core"))
    projected_steal: dict[str, dict[str, Any]] = {}
    for raw_key, raw_value in steal.items():
        if isinstance(raw_key, str) and raw_key in PUBLIC_CPU_CORE_KEYS:
            metric = _project_metric(raw_value)
            if metric:
                projected_steal[raw_key] = metric
    if projected_steal:
        output["cpu_steal_per_core"] = dict(sorted(projected_steal.items()))
    processes = _project_process_metrics(source.get("processes"))
    if processes:
        output["processes"] = processes
    waits_source = _mapping(source.get("postgres_waits"))
    if "postgres_backend_ownership" in source and "backend_ownership" not in waits_source:
        waits_source = {
            **waits_source,
            "backend_ownership": source.get("postgres_backend_ownership"),
        }
    if "postgres_backend_ownership_consistency" in source:
        waits_source = {
            **waits_source,
            "backend_ownership_consistency": source.get(
                "postgres_backend_ownership_consistency"
            ),
        }
    waits = _project_waits(waits_source)
    if waits:
        output["postgres_waits"] = waits
    socket_states = _project_counter(source.get("tcp_socket_states"), PUBLIC_SOCKET_STATES)
    if socket_states:
        output["tcp_socket_states"] = socket_states
    for key in ("redis_connections",):
        counters = _project_connection_counts(source.get(key))
        if counters:
            output[key] = counters
    listen_source = _mapping(source.get("tcp_listen_counters"))
    listen_output: dict[str, dict[str, Any]] = {}
    for key in ("ListenOverflows", "ListenDrops"):
        metric = _project_metric(listen_source.get(key))
        if metric:
            listen_output[key] = metric
    if listen_output:
        output["tcp_listen_counters"] = listen_output
    conntrack = _mapping(source.get("conntrack"))
    conntrack_output: dict[str, Any] = {}
    available = _copy_bool(conntrack, "available")
    if available is not None:
        conntrack_output["available"] = available
    max_percent = _copy_number(conntrack, "max_percent")
    if max_percent is not None:
        conntrack_output["max_percent"] = max_percent
    if conntrack_output:
        output["conntrack"] = conntrack_output
    queue_source = _mapping(source.get("celery_backlog"))
    queue_output: dict[str, Any] = {}
    samples = _copy_int(queue_source, "samples")
    if samples is not None:
        queue_output["samples"] = samples
    by_queue = _project_nested_metric_map(queue_source.get("by_queue"), PUBLIC_QUEUE_NAMES)
    if by_queue:
        queue_output["by_queue"] = by_queue
    backlog = queue_output
    if backlog:
        output["celery_backlog"] = backlog
    lifecycle_source = _mapping(source.get("process_lifecycle"))
    lifecycle_output: dict[str, Any] = {}
    for label in PUBLIC_PROCESS_LABELS:
        row = _mapping(lifecycle_source.get(label))
        if not row:
            continue
        projected = _copy_fixed_fields(
            row,
            {"new_processes", "missing_processes"},
            integer_keys=frozenset({"new_processes", "missing_processes"}),
        )
        if projected:
            lifecycle_output[label] = projected
    if lifecycle_output:
        output["process_lifecycle"] = dict(sorted(lifecycle_output.items()))
    timeline_status, timeline = _project_observer_timeline(
        source.get("timeline"),
        started_at=observation_started_at,
        finished_at=observation_finished_at,
        expected_samples=_copy_int(source, "samples"),
    )
    output["timeline_status"] = timeline_status
    if timeline_status == "complete":
        output["timeline"] = timeline
    return output


def _project_event_loop(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    samples = _copy_int(source, "samples")
    if samples is not None:
        output["samples"] = samples
    for key in ("p95_ms", "p99_ms", "max_ms", "elu", "cpu_pct", "gc_duration_ms", "gc_count"):
        metric = _project_metric(source.get(key))
        if metric:
            output[key] = metric
    memory = _mapping(source.get("memory"))
    memory_output: dict[str, Any] = {}
    for key in ("rss_bytes", "heap_total_bytes", "heap_used_bytes", "external_bytes", "array_buffers_bytes"):
        metric = _project_metric(memory.get(key))
        if metric:
            memory_output[key] = metric
    if memory_output:
        output["memory"] = memory_output
    details = source.get("samples_detail")
    if isinstance(details, list):
        safe_details: list[dict[str, Any]] = []
        for item in details[:256]:
            metric = _project_metric(item)
            if metric:
                safe_details.append(metric)
        if safe_details:
            output["samples_detail"] = safe_details
    return output


def _project_ssr(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    event_loop = _project_event_loop(source.get("event_loop"))
    if event_loop:
        output["event_loop"] = event_loop
    for section in ("ssr_stages", "ssr_stream"):
        section_source = _mapping(source.get(section))
        section_output: dict[str, Any] = {}
        for key in ("logged_stages", "logged_events", "sampled_requests"):
            number = _copy_int(section_source, key)
            if number is not None:
                section_output[key] = number
        if section == "ssr_stream":
            by_stage = _project_counter(section_source.get("by_stage"), SAFE_STAGE_NAMES)
        else:
            by_stage = _project_stage_metric_map(section_source.get("by_stage"))
        if by_stage:
            section_output["by_stage"] = by_stage
        integrity = _mapping(section_source.get("integrity"))
        integrity_output = _copy_fixed_fields(
            integrity,
            {
                "response_finish_requests",
                "response_close_requests",
                "response_error_requests",
                "close_without_finish_requests",
            },
            integer_keys=frozenset(
                {
                    "response_finish_requests",
                    "response_close_requests",
                    "response_error_requests",
                    "close_without_finish_requests",
                }
            ),
        )
        for key in ("write_count", "body_bytes"):
            metric = _project_metric(integrity.get(key))
            if metric:
                integrity_output[key] = metric
        if integrity_output:
            section_output["integrity"] = integrity_output
        if section_output:
            output[section] = section_output
    html = _mapping(source.get("nginx_html"))
    html_output = _project_summary(html)
    if html_output:
        output["nginx_html"] = html_output
    api = _mapping(source.get("nginx_api"))
    api_output: dict[str, Any] = {}
    for key in ("requests", "route_classes"):
        number = _copy_int(api, key)
        if number is not None:
            api_output[key] = number
    groups = _project_route_summary_map(api.get("by_method_route"), method_route=True)
    if not groups:
        groups = _project_route_metric_map(api.get("by_method_route"))
    if groups:
        api_output["by_method_route"] = groups
    if api_output:
        output["nginx_api"] = api_output
    correlated = _mapping(source.get("correlated_html"))
    correlated_output = _project_summary(correlated)
    for key in ("stage_presence", "stream_stage_presence"):
        counters = _project_counter(correlated.get(key), SAFE_STAGE_NAMES)
        if counters:
            correlated_output[key] = counters
    stage_ms = _project_stage_metric_map(correlated.get("stage_ms"))
    if stage_ms:
        correlated_output["stage_ms"] = stage_ms
    joins = _project_counter(
        correlated.get("api_request_perf_join"),
        frozenset({"api_rows", "matched_by_request_id", "matched_by_diagnostic_id", "matched_by_cf_ray"}),
    )
    if joins:
        correlated_output["api_request_perf_join"] = joins
    if correlated_output:
        output["correlated_html"] = correlated_output
    errors = _mapping(source.get("ssr_workspace_errors"))
    if errors:
        population = errors.get("population")
        error_output: dict[str, Any] = {
            "population": (
                population if population == "sampled_ssr_requests" else "unknown"
            )
        }
        for key in (
            "observed_records",
            "invalid_records",
            "matched_by_request_id",
            "unmatched_request_ids",
            "ambiguous_request_ids",
        ):
            number = _copy_int(errors, key)
            if number is not None:
                error_output[key] = number
        for key, allowed in (
            ("by_stage", frozenset({"tournament_workspace", "other"})),
            ("by_family", frozenset({"platform_api_error", "other"})),
            ("by_response_code", frozenset({"unavailable", "other"})),
        ):
            counts = _project_counter(errors.get(key), allowed)
            if counts:
                error_output[key] = counts
        for key in (
            "by_status",
            "matched_nginx_statuses",
            "matched_upstream_statuses",
        ):
            counts = _project_status_counter(errors.get(key))
            if counts:
                error_output[key] = counts
        output["ssr_workspace_errors"] = error_output
    timeout = _project_timeout_collection(source.get("timeout_diagnostics"))
    if timeout:
        output["timeout_diagnostics"] = timeout
    return output


def _project_cpu_profile(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    enabled = _copy_bool(source, "enabled")
    if enabled is not None:
        output["enabled"] = enabled
    raw_profiles = source.get("profiles")
    if isinstance(raw_profiles, list):
        profiles: list[dict[str, Any]] = []
        for raw_profile in raw_profiles[:32]:
            profile_source = _mapping(raw_profile)
            profile_available = _copy_bool(profile_source, "profile_available")
            profile_output: dict[str, Any] = {}
            if profile_available is not None:
                profile_output["profile_available"] = profile_available
            raw_functions = profile_source.get("functions")
            if isinstance(raw_functions, list):
                functions: list[dict[str, Any]] = []
                for raw_function in raw_functions[:100]:
                    function_source = _mapping(raw_function)
                    function_name = function_source.get("function")
                    if (
                        isinstance(function_name, str)
                        and len(function_name) <= 128
                        and SAFE_PROFILE_FUNCTION_NAME_RE.fullmatch(function_name)
                    ):
                        safe_function_name = function_name
                    else:
                        safe_function_name = "other"
                    function_output: dict[str, Any] = {
                        "function": safe_function_name,
                    }
                    for key in ("line", "primitive_calls", "calls"):
                        number = function_source.get(key)
                        if type(number) is int and 0 <= number <= 1_000_000_000_000:
                            function_output[key] = number
                    for key in ("self_seconds", "cumulative_seconds"):
                        number = _copy_number(function_source, key)
                        if number is not None:
                            function_output[key] = number
                    functions.append(function_output)
                profile_output["functions"] = functions
            if profile_output:
                profiles.append(profile_output)
        output["profiles"] = profiles
    retention = _mapping(source.get("retention"))
    for key in (
        "max_profiles",
        "available_profiles",
        "bound_profiles",
        "summarized_profiles",
        "ignored_unbound_profiles",
        "ignored_stale_profiles",
        "invalid_profiles",
        "truncated_profiles",
    ):
        number = _copy_int(retention, key)
        if number is not None:
            output[key] = number
    artifacts = _copy_bool(retention, "artifacts_preserved")
    if artifacts is not None:
        output["artifacts_preserved"] = artifacts
    signal_delivery = _mapping(source.get("signal_delivery"))
    safe_signal_delivery: dict[str, Any] = {}
    for phase in ("arm", "flush"):
        phase_source = _mapping(signal_delivery.get(phase))
        phase_output: dict[str, Any] = {}
        for key in ("requested_count", "delivered_count", "rejected_count"):
            number = _copy_int(phase_source, key)
            if number is not None:
                phase_output[key] = number
        available = _copy_bool(phase_source, "pidfd_api_available")
        if available is not None:
            phase_output["pidfd_api_available"] = available
        availability_reason = phase_source.get("availability_reason")
        if isinstance(availability_reason, str) and availability_reason in SAFE_PROFILE_SIGNAL_REASONS:
            phase_output["availability_reason"] = availability_reason
        reasons = _mapping(phase_source.get("rejection_reasons"))
        safe_reasons: dict[str, int] = {}
        for raw_reason, raw_count in reasons.items():
            reason = str(raw_reason)
            count = _copy_int(reasons, raw_reason)
            if reason in SAFE_PROFILE_SIGNAL_REASONS and count is not None:
                safe_reasons[reason] = count
        if safe_reasons:
            phase_output["rejection_reasons"] = dict(sorted(safe_reasons.items()))
        if phase_output:
            safe_signal_delivery[phase] = phase_output
    if safe_signal_delivery:
        output["signal_delivery"] = safe_signal_delivery
    if output:
        return output
    return {"enabled": False}


def _project_performance(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in (
        "p50_ms",
        "p90_ms",
        "p95_ms",
        "p99_ms",
        "max_ms",
        "avg_ms",
        "rss_bytes",
        "event_loop_lag_ms",
    ):
        number = _copy_number(source, key)
        if number is not None:
            output[key] = number
    return output


def _project_statement_snapshot(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    available = _copy_bool(source, "available")
    if available is not None:
        output["available"] = available
    complete = _copy_bool(source, "complete")
    if complete is not None:
        output["complete"] = complete
    truncated = _copy_bool(source, "truncated")
    if truncated is not None:
        output["truncated"] = truncated
    for key in ("before_truncated", "after_truncated"):
        value = _copy_bool(source, key)
        if value is not None:
            output[key] = value
    reason = source.get("reason")
    safe_reasons = frozenset(
        {
            "complete",
            "partial_coverage",
            "snapshot_unavailable",
            "reset_metadata_unavailable",
            "statistics_reset",
            "deallocation_metadata_unavailable",
            "counter_regression",
            "statement_eviction",
            "counter_unavailable",
        }
    )
    if isinstance(reason, str) and reason in safe_reasons:
        output["reason"] = reason
    if "error_class" in source:
        output["error_class"] = safe_error_class(source.get("error_class"))
    for key in (
        "dealloc",
        "total_rows",
        "unknown_identity_groups",
        "before_unknown_identity_groups",
        "after_unknown_identity_groups",
        "matched_rows",
        "after_only_rows",
        "excluded_after_only_rows",
        "ambiguous_rows",
    ):
        number = _copy_int(source, key)
        if number is not None and number >= 0:
            output[key] = number
    rows = source.get("rows")
    if isinstance(rows, list):
        projected_rows: list[dict[str, Any]] = []
        for item in rows[:500]:
            row = _mapping(item)
            queryid = _safe_queryid(row.get("queryid"))
            if queryid is None:
                continue
            projected: dict[str, Any] = {
                "queryid": queryid,
                "query_category": safe_query_category(row.get("query_category")),
                "backend": safe_backend(row.get("backend")),
            }
            for key in ("calls", "rows", "shared_blks_hit", "shared_blks_read", "temp_blks_written"):
                number = _copy_int(row, key)
                if number is not None:
                    projected[key] = number
            for key in ("total_exec_ms", "mean_exec_ms"):
                number = _copy_number(row, key)
                if number is not None:
                    projected[key] = number
            projected_rows.append(projected)
        output["rows"] = projected_rows
    return output


def _project_plan(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    available = _copy_bool(source, "available")
    if available is not None:
        output["available"] = available
    if "error_class" in source:
        output["error_class"] = safe_error_class(source.get("error_class"))
    plans = _mapping(source.get("plans"))
    plan_output: dict[str, Any] = {}
    allowed_nodes = frozenset(
        {
            "aggregate", "append", "bitmap_heap_scan", "bitmap_index_scan", "delete",
            "hash_join", "index_scan", "insert", "limit", "modify_table", "nested_loop",
            "result", "seq_scan", "sort", "update", "window_aggregate", "other",
        }
    )
    numeric_keys = frozenset(
        {
            "actual_rows", "actual_loops", "actual_total_time_ms", "actual_startup_time_ms",
            "plan_rows", "plan_width", "shared_hit_blocks", "shared_read_blocks",
            "shared_dirtied_blocks", "shared_written_blocks", "temp_read_blocks",
            "temp_written_blocks", "wal_records", "wal_fpi", "wal_bytes",
            "planning_time_ms", "execution_time_ms",
        }
    )
    for name in ("auth", "preflight", "upsert"):
        plan = _mapping(plans.get(name))
        if not plan:
            continue
        projected: dict[str, Any] = {}
        nodes = _project_counter(plan.get("node_type_counts"), allowed_nodes)
        if nodes:
            projected["node_type_counts"] = nodes
        for key in numeric_keys:
            number = _copy_number(plan, key)
            if number is not None:
                projected[key] = number
        if projected:
            plan_output[name] = projected
    if plan_output:
        output["plans"] = plan_output
    return output


def _project_observer(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {
        "schema": 1,
        "public_projection": True,
        "authoritative": False,
    }
    available = _copy_bool(source, "available")
    if available is None:
        available = any(
            isinstance(source.get(key), dict) and bool(source.get(key))
            for key in (
                "system",
                "server_request_perf_logs",
                "server_ssr_observability",
                "cpu_profile",
                "postgres_stat_statements",
                "postgres_explain",
            )
        )
    output["available"] = available
    for key in ("stop_file_seen", "timed_out"):
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    observation_window = _project_timestamp_window(source)
    observation_started_at: datetime | None = None
    observation_finished_at: datetime | None = None
    if observation_window is not None:
        output["observation_window"] = observation_window
        output["observation_window_status"] = "complete"
        started = _safe_utc_timestamp(observation_window["started_at"])
        finished = _safe_utc_timestamp(observation_window["finished_at"])
        if started is not None and finished is not None:
            observation_started_at = started[1]
            observation_finished_at = finished[1]
    else:
        output["observation_window_status"] = "unavailable"
    system = _project_system(
        source.get("system"),
        observation_started_at=observation_started_at,
        observation_finished_at=observation_finished_at,
    )
    if system:
        output["system"] = system
    request_perf = _project_summary(source.get("server_request_perf_logs"))
    if request_perf:
        output["server_request_perf_logs"] = request_perf
    ssr = _project_ssr(source.get("server_ssr_observability"))
    if ssr:
        output["server_ssr_observability"] = ssr
    cpu_profile = _project_cpu_profile(source.get("cpu_profile"))
    if cpu_profile:
        output["cpu_profile"] = cpu_profile
    statements = _mapping(source.get("postgres_stat_statements"))
    statement_output: dict[str, Any] = {}
    for key in ("before", "after", "delta"):
        projected = _project_statement_snapshot(statements.get(key))
        if projected:
            statement_output[key] = projected
    if statement_output:
        output["postgres_stat_statements"] = statement_output
    explain = _project_plan(source.get("postgres_explain"))
    if explain:
        output["postgres_explain"] = explain
    return output


def _project_timeout_row(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {
        "observation_index": _copy_int(source, "observation_index") or 0,
        "classification": (
            source.get("classification")
            if _allowed_string(
                source.get("classification"), PUBLIC_TIMEOUT_CLASSIFICATIONS
            )
            is not None
            else "other"
        ),
        "classification_reason_class": (
            source.get("classification_reason_class")
            if _allowed_string(
                source.get("classification_reason_class"),
                PUBLIC_TIMEOUT_REASON_CLASSES,
            )
            is not None
            else "other"
        ),
    }
    for key in (
        "server_completed_at_or_after_client_timeout",
        "upstream_completed_at_or_after_client_timeout",
        "origin_request_started_after_client_timeout",
        "origin_request_start_timing_ambiguous",
        "nearest_system_sample_available",
        "nearest_event_loop_sample_available",
    ):
        flag = _copy_bool(source, key)
        if flag is not None:
            output[key] = flag
    route_class = source.get("route_class")
    output["route_class"] = (
        route_class
        if _allowed_string(route_class, SAFE_ROUTE_CLASSES) is not None
        else "other"
    )
    output["method"] = safe_method(source.get("method"))
    status = _copy_status(source, "status")
    if status is not None:
        output["status"] = status
    if "error_class" in source:
        output["error_class"] = safe_error_class(
            source.get("error_class"), status=source.get("status")
        )
    request_completion = source.get("request_completion")
    if _allowed_string(request_completion, PUBLIC_REQUEST_COMPLETIONS) is not None:
        output["request_completion"] = request_completion
    for section_name in ("next", "ssr", "api"):
        section = _mapping(source.get(section_name))
        section_output: dict[str, Any] = {}
        for field in (
            "accepted",
            "upstream_completed",
            "started_observed",
            "call_started_observed",
            "call_completed_observed",
        ):
            flag = _copy_bool(section, field)
            if flag is not None:
                section_output[field] = flag
        for field in (
            "upstream_status",
            "request_perf_start_count",
            "stage_event_count",
            "stream_event_count",
            "request_perf_count",
        ):
            number = _copy_int(section, field)
            if number is not None:
                section_output[field] = number
        for field in (
            "request_time_ms",
            "upstream_connect_ms",
            "upstream_header_ms",
            "upstream_ms",
        ):
            number = _copy_number(section, field)
            if number is not None:
                section_output[field] = number
        if isinstance(section.get("stage_events"), list):
            section_output["stage_event_count"] = len(section["stage_events"])
        if isinstance(section.get("stream_events"), list):
            section_output["stream_event_count"] = len(section["stream_events"])
        if isinstance(section.get("request_perf"), list):
            section_output["request_perf_count"] = len(section["request_perf"])
        if section_output:
            output[section_name] = section_output
    client = _project_error_row(source.get("client")) if source.get("client") is not None else None
    if client:
        output["client"] = client
    origin = _mapping(source.get("origin"))
    if origin:
        origin_output: dict[str, Any] = {}
        for key in ("route_class", "method", "error_class", "request_completion"):
            raw = origin.get(key)
            if key == "route_class":
                origin_output[key] = (
                    raw if _allowed_string(raw, SAFE_ROUTE_CLASSES) is not None else "other"
                )
            elif key == "method":
                origin_output[key] = safe_method(raw)
            elif key == "error_class":
                origin_output[key] = safe_error_class(raw, status=origin.get("status"))
            elif _allowed_string(raw, PUBLIC_REQUEST_COMPLETIONS) is not None:
                origin_output[key] = raw
        for key in ("status",):
            number = _copy_status(origin, key)
            if number is not None:
                origin_output[key] = number
        for section_name in ("next", "ssr", "api"):
            section = _mapping(origin.get(section_name))
            section_output: dict[str, Any] = {}
            for field in (
                "accepted",
                "upstream_completed",
                "started_observed",
                "call_started_observed",
                "call_completed_observed",
            ):
                flag = _copy_bool(section, field)
                if flag is not None:
                    section_output[field] = flag
            for field in (
                "upstream_status",
                "request_perf_start_count",
                "stage_event_count",
                "stream_event_count",
            ):
                number = _copy_int(section, field)
                if number is not None:
                    section_output[field] = number
            for field in (
                "request_time_ms",
                "upstream_connect_ms",
                "upstream_header_ms",
                "upstream_ms",
            ):
                number = _copy_number(section, field)
                if number is not None:
                    section_output[field] = number
            if section_output:
                origin_output[section_name] = section_output
        if origin_output:
            output["origin"] = origin_output
    return output


def _project_timeout_collection(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {}
    for key in ("requested_ids", "nginx_records"):
        number = _copy_int(source, key)
        if number is not None:
            output[key] = number
    rows = source.get("rows")
    if isinstance(rows, list):
        output["rows"] = [_project_timeout_row(row) for row in rows[:1000] if isinstance(row, dict)]
    return output


def _project_timeout(value: Any) -> dict[str, Any]:
    source = _mapping(value)
    output: dict[str, Any] = {
        "schema": 1,
        "public_projection": True,
        "authoritative": False,
        "kind": "timeout_path_diagnostics",
    }
    profile = _safe_profile_id(_mapping(source.get("load_contract")).get("profile_id"))
    if profile is None:
        profile = _safe_profile_id(source.get("profile_id"))
    if profile is not None:
        output["profile_id"] = profile
    status = source.get("status")
    if _allowed_string(
        status,
        frozenset({"complete", "incomplete", "failed", "not_requested", "unavailable", "other"}),
    ) is not None:
        output["status"] = status
    else:
        output["status"] = "other"
    summary = _mapping(source.get("summary"))
    summary_output: dict[str, Any] = {}
    for key in (
        "client_timeout_errors",
        "origin_rows",
        "nginx_matches",
        "next_accepted_matches",
        "api_completed_matches",
        "server_completed_at_or_after_client_timeout",
        "upstream_completed_at_or_after_client_timeout",
        "origin_requests_started_after_client_timeout",
        "origin_request_start_timing_ambiguous",
        "origin_completed_before_timeout",
        "origin_event_loop_samples",
    ):
        number = _copy_int(summary, key)
        if number is not None:
            summary_output[key] = number
    classes = _project_counter(summary.get("classifications"), PUBLIC_TIMEOUT_CLASSIFICATIONS)
    if classes:
        summary_output["classifications"] = classes
    if summary_output:
        output["summary"] = summary_output
    output["nginx_timeout_policy"] = {
        "proxy_connect_timeout_seconds": 5,
        "proxy_read_timeout_seconds": 30,
        "proxy_send_timeout_seconds": 30,
        "send_timeout_seconds": 30,
        "source": "canonical_nginx_timeout_policy",
    }
    rows = source.get("rows")
    if isinstance(rows, list):
        output["rows"] = [_project_timeout_row(row) for row in rows[:1000] if isinstance(row, dict)]
    return output


def project_public_artifact(artifact_type: str, value: Any) -> dict[str, Any]:
    """Project one named artifact through its closed public schema.

    This is deliberately not a recursive redactor.  Every producer has its
    own allowlisted shape; arbitrary keys, strings, lists and dynamic maps are
    dropped before the result can reach an artifact or step summary.
    """

    if not isinstance(artifact_type, str):
        raise ValueError("public artifact type is invalid")
    if artifact_type == "external_load":
        return _project_external_load(value)
    if artifact_type == "server_observability":
        return _project_observer(value)
    if artifact_type == "timeout_diagnostics":
        return _project_timeout(value)
    raise ValueError("unknown public artifact type")


def sanitized_log_summary(
    lines: Iterable[str] | Any,
    *,
    max_lines: int = 300,
    max_total_bytes: int = MAX_LOG_TOTAL_BYTES,
    max_line_bytes: int = MAX_LOG_LINE_BYTES,
) -> dict[str, Any]:
    """Reduce arbitrary process output to fixed counts and safe classifiers.

    The source is consumed through :class:`BoundedLineReader`; its tail is
    never read after a hard limit.  ``truncated`` is therefore an explicit
    signal that the aggregate is not complete.
    """

    counts: Counter[str] = Counter()
    route_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    reader = BoundedLineReader(
        lines,
        max_lines=max_lines,
        max_total_bytes=max_total_bytes,
        max_line_bytes=max_line_bytes,
    )
    for line in reader:
        lowered = line.lower()
        # Prefer explicit fixed-schema status values over key names such as
        # ``error_class``.  A previously sanitized JSON line should not be
        # classified as a failure merely because its schema has an error
        # field whose value is ``none``.
        explicit_status = re.search(
            r'"(?:status|outcome)"\s*:\s*"([a-z_-]+)"', lowered
        )
        explicit_success = re.search(
            r'"(?:success|passed)"\s*:\s*(true|false)', lowered
        )
        explicit_value = explicit_status.group(1) if explicit_status else ""
        explicit_boolean = explicit_success.group(1) if explicit_success else ""
        if explicit_value in {"passed", "success", "complete", "completed", "ok"} or explicit_boolean == "true":
            counts["success"] += 1
        elif explicit_value in {"failed", "failure", "error", "timeout", "unavailable"} or explicit_boolean == "false":
            counts["timeout"] += 1 if explicit_value == "timeout" else 0
            counts["failure"] += 1 if explicit_value != "timeout" else 0
        elif (
            "timeout" in lowered
            or "timed out" in lowered
            or "error" in lowered
            or "fail" in lowered
            or "exception" in lowered
            or '"passed": false' in lowered
            or '"success": false' in lowered
        ):
            counts["timeout"] += 1 if "timeout" in lowered or "timed out" in lowered else 0
            counts["failure"] += 1 if "timeout" not in lowered and "timed out" not in lowered else 0
        elif "success" in lowered or "passed" in lowered or "complete" in lowered:
            counts["success"] += 1
        else:
            counts["other"] += 1
        route = "other"
        for candidate in SAFE_ROUTE_CLASSES:
            if candidate in lowered:
                route = candidate
                break
        route_counts[route] += 1
        status_match = re.search(r"\bstatus\s*[=:]\s*(\d{3})\b", lowered)
        if status_match:
            status_counts[str(safe_status(status_match.group(1)))] += 1
    if reader.error:
        status = "error"
    elif counts["failure"] or counts["timeout"]:
        status = "failed"
    elif reader.truncated:
        status = "truncated"
    elif counts["success"]:
        status = "passed"
    else:
        status = "empty" if not reader.line_count else "unknown"
    return {
        "schema": 1,
        "status": status,
        "line_count": reader.line_count,
        "retained_line_count": reader.line_count,
        "truncated": reader.truncated,
        "class_counts": dict(sorted(counts.items())),
        "route_class_counts": dict(sorted(route_counts.items())),
        "status_counts": dict(sorted(status_counts.items())),
    }


def sanitize_log_file(source: Path, destination: Path) -> dict[str, Any]:
    try:
        with source.open("rb") as handle:
            summary = sanitized_log_summary(handle)
    except OSError:
        summary = {
            "schema": 1,
            "status": "unavailable",
            "line_count": 0,
            "retained_line_count": 0,
            "truncated": False,
            "class_counts": {"other": 1},
            "route_class_counts": {"other": 1},
            "status_counts": {},
        }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
    return summary


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Sanitize process output into fixed evidence.")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--json",
        action="store_true",
        help="sanitize a finished JSON evidence tree instead of summarizing text",
    )
    parser.add_argument(
        "--artifact-type",
        help="closed public schema to use with --json",
    )
    args = parser.parse_args()
    if args.json:
        if args.artifact_type is None:
            parser.error("--artifact-type is required with --json")
        if args.artifact_type not in PUBLIC_ARTIFACT_TYPES:
            # Do not let argparse include a caller-controlled artifact type in
            # its diagnostic; this command is also used at a privacy boundary.
            parser.error("unknown public artifact type")
        raw_json = _read_bounded_json(args.input)
        try:
            payload = json.loads(raw_json) if raw_json is not None else {}
        except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
            # A malformed/private input must fail closed to the producer's
            # empty public schema; never preserve an error string from the
            # parser as evidence.
            payload = {}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(
                sanitize_public_load_report(payload, args.artifact_type),
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
    elif args.artifact_type is not None:
        parser.error("--artifact-type requires --json")
    else:
        sanitize_log_file(args.input, args.output)
