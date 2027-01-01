from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from functools import wraps
import logging
import os
import re
from time import perf_counter
from typing import Any, Iterator, Literal
from uuid import uuid4

from sqlalchemy import event

from python_packages.platform_infra.config import get_settings
from python_packages.platform_infra.performance_diagnostic import (
    ApiCpuDiagnostic,
    DIAGNOSTIC_ACTIVATION_OUTCOMES,
    authorize_html_request_perf_capture,
)

logger = logging.getLogger("platform.performance")
REQUEST_PERF_SAMPLE_INTERVAL = 16
HTML_DIAGNOSTIC_REQUEST_PERF_ROWS_PER_PROCESS = 2_500
QA_PHASE_RE = re.compile(
    r"^(?:write|browser|scale|qa|lifecycle|mass|registration|ready|captain|"
    r"auto|assignment|post|teammate|opponent|bracket|mixed|tournament|"
    r"completed|match|initial)_[a-z0-9_]{1,63}$"
)
# The external tournament profile is a closed diagnostic cohort. Never use a
# caller-supplied phase as a counter key, a logging trigger or proof of origin.
_LIFECYCLE_PHASES = frozenset({
    "registration_join", "registration_close", "ready_start", "ready_deadline",
    "ready_vote", "ready_close", "captain_start", "assignment_queue",
    "assignment_poll", "assignment_publish", "assignment_lock", "roster_detail",
    "initial_bracket", "initial_conditional", "teammate_profile", "opponent_profile",
    "tournament_start", "completed_workspace",
    *(f"{operation}_round_{number}" for operation in ("score", "graph", "conditional")
      for number in range(1, 7)),
})
WORKSPACE_PERF_KEYS = (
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
)
_WORKSPACE_STAGE_NAMES = frozenset(
    key.removesuffix("_ms") for key in WORKSPACE_PERF_KEYS
)
AUTH_BOOTSTRAP_PERF_KEYS = (
    "auth_bootstrap_auth_query_ms",
    "auth_bootstrap_avatar_query_ms",
    "auth_bootstrap_response_build_ms",
)
_AUTH_BOOTSTRAP_STAGE_NAMES = frozenset(
    key.removesuffix("_ms") for key in AUTH_BOOTSTRAP_PERF_KEYS
)
LOCK_SQL_STAGES = (
    "snapshot", "users", "eligible", "captains", "teams", "members",
    "guard", "activate", "matches", "run", "other",
)
# Fixed precedence also handles concurrent siblings that finish out of order.
_PHASE_PRIORITY = ("flush", "commit", "rollback", "close", "orm", "auth", "model", "access")


@dataclass(slots=True)
class _DependencyCost:
    seconds: float = 0.0
    count: int = 0
    errors: int = 0


@dataclass(slots=True)
class _LifecycleTiming:
    last_edge: float | None = None
    phase: str = "middleware"
    active: dict[str, int] = field(default_factory=dict)
    exclusive: dict[str, float] = field(default_factory=dict)
    lock_sql: list[tuple[int, int]] | None = None
    sql: _DependencyCost = field(default_factory=_DependencyCost)
    acquire: _DependencyCost = field(default_factory=_DependencyCost)
    redis: _DependencyCost = field(default_factory=_DependencyCost)
    pipeline_count: int = 0
    body_sent_at: float | None = None
    open_spans: int = 0
    union_started_at: float = 0.0
    union_seconds: float = 0.0
    closed: bool = False

    def advance(self, now: float) -> None:
        # Charge every interval once. Dependency time belongs only to the
        # existing union, including across nested and concurrent operations.
        if not self.open_spans and self.last_edge is not None:
            owner = self.phase
            if self.active:
                for name in _PHASE_PRIORITY:
                    if self.active.get(name):
                        owner = name
                        break
            self.exclusive[owner] = self.exclusive.get(owner, 0.0) + now - self.last_edge
        self.last_edge = now

    def change(self, name: str, delta: int, now: float) -> None:
        if not self.closed:
            self.advance(now)
            self.active[name] = self.active.get(name, 0) + delta
            if not self.active[name]:
                del self.active[name]

    def begin(self, now: float) -> None:
        # Concurrent awaits share the request's ContextVar value. Only the
        # outer edges advance the union, even if spans end out of order.
        if self.open_spans == 0:
            self.advance(now)
            self.union_started_at = now
        self.open_spans += 1

    def end(
        self, cost: _DependencyCost, started_at: float, now: float, failed: bool,
    ) -> None:
        if self.closed:
            return
        cost.seconds += now - started_at
        cost.count += 1
        cost.errors += int(failed)
        self.open_spans -= 1
        if self.open_spans == 0:
            self.union_seconds += now - self.union_started_at
            self.last_edge = now

    def snapshot(self, metrics: RequestPerformanceMetrics, now: float) -> dict[str, int | float]:
        # Detached tasks can retain a copy of the context. Clip outstanding
        # work at request end and keep late completions out of all blocks.
        self.advance(now)
        self.closed = True
        if self.open_spans:
            self.union_seconds += now - self.union_started_at
        return {
            "api_ms": (now - metrics.started_at) * 1000,
            **{name + "_us": round(seconds * 1_000_000) for name, seconds in self.exclusive.items()},
            "body_ms": (
                (self.body_sent_at - metrics.started_at) * 1000
                if self.body_sent_at is not None else 0.0
            ),
            "body_count": int(self.body_sent_at is not None),
            "sql_ms": self.sql.seconds * 1000,
            "sql_count": self.sql.count,
            "sql_errors": self.sql.errors,
            "acquire_ms": self.acquire.seconds * 1000,
            "acquire_count": self.acquire.count,
            "acquire_errors": self.acquire.errors,
            "hold_ms": metrics.pool_connection_hold_seconds * 1000,
            "hold_count": metrics.pool_connection_hold_count,
            "redis_ms": self.redis.seconds * 1000,
            "redis_count": self.redis.count,
            "redis_errors": self.redis.errors,
            "pipeline_count": self.pipeline_count,
            "io_union_ms": self.union_seconds * 1000,
            "open_spans": self.open_spans,
            "workspace_serialization_ms": metrics.workspace_stage_seconds.get(
                "workspace_serialization", 0.0
            ) * 1000,
            "response_bytes": metrics.response_bytes,
        }


def _timing_fields(prefix: str, values: dict[str, int | float]) -> str:
    return "".join(
        f" {prefix}_{name}={value:.3f}" if name.endswith("_ms")
        else f" {prefix}_{name}={value}"
        for name, value in values.items()
    )


@dataclass(slots=True)
class RequestPerformanceMetrics:
    request_id: str
    method: str
    path: str
    started_at: float
    sql_query_count: int = 0
    sql_time_seconds: float = 0.0
    max_sql_time_seconds: float = 0.0
    compute_blocks: int = 0
    compute_time_seconds: float = 0.0
    response_bytes: int = 0
    pool_checkout_wait_seconds: float = 0.0
    pool_new_connection_seconds: float = 0.0
    pool_new_connection_count: int = 0
    pool_connection_hold_seconds: float = 0.0
    pool_connection_hold_count: int = 0
    authenticated_read_admission_wait_seconds: float = 0.0
    authenticated_read_admission_limit: int = 0
    authenticated_read_admission_inflight: int = 0
    authenticated_read_admission_shed: bool = False
    auth_bootstrap_stage_seconds: dict[str, float] = field(default_factory=dict)
    redis_read_model_events: list[dict[str, Any]] = field(default_factory=list)
    profile_read_model_events: list[dict[str, Any]] = field(default_factory=list)
    tournament_profile_access_events: list[dict[str, Any]] = field(default_factory=list)
    profile_read_model_fallback_count: int = 0
    workspace_stage_seconds: dict[str, float] = field(default_factory=dict)
    # Ready Vote owns one dedicated session checkout for the complete
    # auth/preflight/upsert/commit transaction. Keep this separate from the
    # aggregate pool wait and from generic SQL timing so physical checkout
    # cardinality is visible in request_perf diagnostics.
    ready_vote_checkout_count: int = 0
    ready_vote_checkout_ms: float = 0.0
    ready_vote_admission_inflight: int = 0
    ready_vote_admission_limit: int = 0
    ready_vote_admission_wait_ms: float = 0.0
    ready_vote_admitted_total: int = 0
    ready_vote_shed_total: int = 0
    ready_vote_controller_state: str = "-"
    ready_vote_controller_limit_changes: int = 0
    ready_vote_cpu_pressure: float = 0.0
    ready_vote_pool_wait_ms: float = 0.0
    ready_vote_cpu_monitor_sample_ms: float = 0.0
    ready_vote_cpu_monitor_samples: int = 0
    ready_vote_admission_shed: bool = False
    qa_phase: str | None = None
    cf_ray: str | None = None
    client_fingerprint: str | None = None
    ready_vote_spans: dict[str, float] = field(default_factory=dict)
    diagnostic_run_id: str | None = None
    diagnostic_phase: str | None = None
    diagnostic_activation: str | None = None
    diagnostic_request_perf_capture: bool = False
    diagnostic_plan_bound: bool = False
    lifecycle_timing: _LifecycleTiming | None = None


_current_metrics: ContextVar[RequestPerformanceMetrics | None] = ContextVar(
    "platform_request_performance_metrics",
    default=None,
)
_instrumented_engine_ids: set[int] = set()


def request_timing() -> _LifecycleTiming | None:
    metrics = _current_metrics.get()
    timing = metrics.lifecycle_timing if metrics is not None else None
    return timing if timing is not None and not timing.closed else None


def mark_session_entry() -> None:
    timing = request_timing()
    if timing is not None and timing.phase == "dispatch":
        timing.advance(perf_counter())
        timing.phase = "app"


def timed_request_call(name: str):
    """Decorate async boundaries without reading a clock for untagged calls."""
    if name not in _PHASE_PRIORITY:
        raise ValueError("Unknown request phase")

    def decorate(call):
        @wraps(call)
        async def measured(*args, **kwargs):
            timing = request_timing()
            if timing is None:
                return await call(*args, **kwargs)
            timing.change(name, 1, perf_counter())
            try:
                return await call(*args, **kwargs)
            finally:
                timing.change(name, -1, perf_counter())

        return measured

    return decorate


@contextmanager
def measure_request_dependency(kind: Literal["acquire", "redis", "pipeline"]) -> Iterator[None]:
    metrics = _current_metrics.get()
    timing = metrics.lifecycle_timing if metrics is not None else None
    if timing is None or timing.closed:
        yield
        return
    started_at = perf_counter()
    timing.begin(started_at)
    failed = True
    try:
        yield
        failed = False
    finally:
        if kind == "pipeline" and not timing.closed:
            timing.pipeline_count += 1
        cost = timing.acquire if kind == "acquire" else timing.redis
        timing.end(cost, started_at, perf_counter(), failed)


def install_sqlalchemy_query_metrics(sync_engine: Any) -> None:
    engine_id = id(sync_engine)
    if engine_id in _instrumented_engine_ids:
        return
    _instrumented_engine_ids.add(engine_id)

    @event.listens_for(sync_engine, "before_cursor_execute")
    def before_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        started_at = perf_counter()
        context._platform_query_started_at = started_at
        metrics = _current_metrics.get()
        if metrics is not None and metrics.lifecycle_timing is not None:
            timing = metrics.lifecycle_timing
            if not timing.closed:
                timing.begin(started_at)

    @event.listens_for(sync_engine, "after_cursor_execute")
    def after_cursor_execute(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        finish_query(context, failed=False)

    @event.listens_for(sync_engine, "handle_error")
    def handle_error(exception_context: Any) -> None:
        # Connect/pre-ping failures can arrive without a cursor execution.
        finish_query(exception_context.execution_context, failed=True)

    def finish_query(context: Any, *, failed: bool) -> None:
        started_at = getattr(context, "_platform_query_started_at", None)
        if started_at is None:
            return
        context._platform_query_started_at = None
        metrics = _current_metrics.get()
        if metrics is None:
            return
        now = perf_counter()
        if metrics.lifecycle_timing is not None:
            timing = metrics.lifecycle_timing
            timing.end(timing.sql, started_at, now, failed)
            if not timing.closed and timing.lock_sql is not None and len(timing.lock_sql) < 64:
                stage = context.execution_options.get("assignment_lock_stage")
                index = LOCK_SQL_STAGES.index(stage if stage in LOCK_SQL_STAGES else "other")
                timing.lock_sql.append((index, round((now - started_at) * 1_000_000)))
        if failed:
            return
        elapsed = now - started_at
        metrics.sql_query_count += 1
        metrics.sql_time_seconds += elapsed
        metrics.max_sql_time_seconds = max(metrics.max_sql_time_seconds, elapsed)

    # Time successful physical connection setup within acquisition. Existing
    # connections skip both signals. The remaining checkout span can include
    # scheduling and pre-ping as well as waiting for an available connection.
    @event.listens_for(sync_engine, "do_connect")
    def before_connect(
        _dialect: Any, connection_record: Any, _args: Any, _params: Any
    ) -> None:
        if _current_metrics.get() is not None:
            connection_record.info["platform_connect_started_at"] = perf_counter()

    @event.listens_for(sync_engine.pool, "connect")
    def after_connect(_dbapi_connection: Any, connection_record: Any) -> None:
        started_at = connection_record.info.pop("platform_connect_started_at", None)
        metrics = _current_metrics.get()
        if started_at is not None and metrics is not None:
            metrics.pool_new_connection_count += 1
            metrics.pool_new_connection_seconds += max(0.0, perf_counter() - started_at)

    # Pool events run on the synchronous engine behind SQLAlchemy's async
    # engine.  Store the timestamp on ConnectionRecord rather than on the
    # driver connection: asyncpg connections do not guarantee arbitrary
    # attributes and the record survives the checkout/checkin pair.
    @event.listens_for(sync_engine.pool, "checkout")
    def pool_checkout(
        _dbapi_connection: Any,
        connection_record: Any,
        _connection_proxy: Any,
    ) -> None:
        connection_record.info["platform_checked_out_at"] = perf_counter()

    @event.listens_for(sync_engine.pool, "checkin")
    def pool_checkin(
        _dbapi_connection: Any,
        connection_record: Any,
    ) -> None:
        started_at = connection_record.info.pop("platform_checked_out_at", None)
        if started_at is None:
            return
        record_pool_connection_hold(perf_counter() - started_at)


def _request_phase(scope: dict[str, Any]) -> tuple[str | None, bool]:
    phase = None
    lifecycle = False
    seen = False
    for raw_name, raw_value in scope.get("headers") or []:
        if raw_name.lower() != b"x-platform-qa-phase":
            continue
        if seen:
            return phase, False
        seen = True
        value = raw_value.decode("ascii", errors="ignore").lower()
        lifecycle = value in _LIFECYCLE_PHASES and raw_value == value.encode("ascii")
        if lifecycle or QA_PHASE_RE.fullmatch(value):
            phase = value
    return phase, lifecycle


def qa_phase_from_scope(scope: dict[str, Any]) -> str | None:
    return _request_phase(scope)[0]


def _header_from_scope(scope: dict[str, Any], name: bytes) -> str | None:
    for raw_name, raw_value in scope.get("headers") or []:
        if raw_name.lower() == name:
            value = raw_value.decode("ascii", errors="ignore").strip()
            return value[:80] if value else None
    return None


def _request_identity_from_scope(
    scope: dict[str, Any], *, diagnostic_run_id: str | None = None
) -> tuple[str | None, str | None]:
    request_id = _header_from_scope(scope, b"x-request-id")
    cf_ray = _header_from_scope(scope, b"cf-ray")
    # Public Nginx API proxy locations clear these headers. The loopback web
    # hop sets them only from its already-sampled, Nginx-correlated SSR trace.
    trace_marker = _header_from_scope(scope, b"x-platform-ssr-trace")
    if trace_marker == "1" or (
        diagnostic_run_id is not None and trace_marker == diagnostic_run_id
    ):
        ssr_request_id = _header_from_scope(scope, b"x-platform-ssr-request-id")
        ssr_cf_ray = _header_from_scope(scope, b"x-platform-ssr-cf-ray")
        if ssr_request_id and ssr_request_id not in {"unknown", "-"}:
            request_id = ssr_request_id
        if ssr_cf_ray and ssr_cf_ray not in {"unknown", "-"}:
            cf_ray = ssr_cf_ray
    return request_id, cf_ray


def _client_fingerprint(scope: dict[str, Any]) -> str | None:
    client = scope.get("client")
    if not client or not client[0]:
        return None
    import hmac
    from hashlib import sha256

    settings = get_settings()
    return hmac.new(
        settings.platform_secret_key.encode("utf-8"),
        str(client[0]).encode("utf-8"),
        sha256,
    ).hexdigest()[:16]


def start_request_metrics(
    method: str,
    path: str,
    *,
    qa_phase: str | None = None,
    request_id: str | None = None,
    cf_ray: str | None = None,
    client_fingerprint: str | None = None,
    diagnostic_run_id: str | None = None,
    diagnostic_phase: str | None = None,
    diagnostic_activation: str | None = None,
) -> Token[RequestPerformanceMetrics | None]:
    metrics = RequestPerformanceMetrics(
        request_id=request_id or uuid4().hex[:12],
        method=method,
        path=path,
        started_at=perf_counter(),
        qa_phase=qa_phase,
        cf_ray=cf_ray,
        client_fingerprint=client_fingerprint,
        diagnostic_run_id=diagnostic_run_id,
        diagnostic_phase=diagnostic_phase,
        diagnostic_activation=(
            diagnostic_activation
            if diagnostic_activation in DIAGNOSTIC_ACTIVATION_OUTCOMES
            else None
        ),
    )
    return _current_metrics.set(metrics)


def current_request_metrics() -> RequestPerformanceMetrics | None:
    return _current_metrics.get()


def record_workspace_stage(name: str, elapsed_seconds: float) -> None:
    """Attach a workspace stage to the existing request diagnostic record."""

    metrics = _current_metrics.get()
    if metrics is None or not metrics.path.endswith("/workspace"):
        return
    if name not in _WORKSPACE_STAGE_NAMES:
        return
    metrics.workspace_stage_seconds[name] = (
        metrics.workspace_stage_seconds.get(name, 0.0)
        + max(0.0, float(elapsed_seconds))
    )


@contextmanager
def measure_workspace_stage(name: str) -> Iterator[None]:
    started_at = perf_counter()
    timing = request_timing()
    phase = {"workspace_serialization": "model", "workspace_access": "access"}.get(name)
    if timing is not None and phase:
        timing.change(phase, 1, started_at)
    try:
        yield
    finally:
        now = perf_counter()
        if timing is not None and phase:
            timing.change(phase, -1, now)
        record_workspace_stage(name, now - started_at)


def record_pool_checkout_wait(elapsed_seconds: float) -> None:
    metrics = _current_metrics.get()
    if metrics is not None:
        metrics.pool_checkout_wait_seconds += max(0.0, elapsed_seconds)


def record_pool_connection_hold(elapsed_seconds: float) -> None:
    """Record the wall time from pool checkout until connection checkin."""

    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.pool_connection_hold_seconds += max(0.0, elapsed_seconds)
    metrics.pool_connection_hold_count += 1


def record_authenticated_read_admission(
    *,
    wait_seconds: float,
    limit: int,
    inflight: int,
    admitted: bool,
) -> None:
    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.authenticated_read_admission_wait_seconds = max(
        0.0, float(wait_seconds)
    )
    metrics.authenticated_read_admission_limit = max(0, int(limit))
    metrics.authenticated_read_admission_inflight = max(0, int(inflight))
    metrics.authenticated_read_admission_shed = not admitted


def record_auth_bootstrap_stage(name: str, elapsed_seconds: float) -> None:
    """Attach one bounded stage from the authoritative bootstrap path."""

    metrics = _current_metrics.get()
    if metrics is None or name not in _AUTH_BOOTSTRAP_STAGE_NAMES:
        return
    metrics.auth_bootstrap_stage_seconds[name] = (
        metrics.auth_bootstrap_stage_seconds.get(name, 0.0)
        + max(0.0, float(elapsed_seconds))
    )


@contextmanager
def measure_auth_bootstrap_stage(name: str) -> Iterator[None]:
    started_at = perf_counter()
    try:
        yield
    finally:
        record_auth_bootstrap_stage(name, perf_counter() - started_at)


def record_redis_read_model_event(
    *,
    model: str,
    outcome: str,
    get_ms: float = 0.0,
    build_ms: float = 0.0,
    set_ms: float = 0.0,
    payload_bytes: int = 0,
    revision: int | None = None,
    include_payload_metadata: bool = True,
) -> None:
    """Attach shared Redis read-model evidence to the current request.

    The event stays on the existing request performance record so lifecycle
    QA and normal request diagnostics use one metrics pipeline.
    """

    metrics = _current_metrics.get()
    if metrics is None:
        return
    event = {
        "model": str(model),
        "outcome": str(outcome),
        "get_ms": round(max(0.0, float(get_ms)), 3),
        "build_ms": round(max(0.0, float(build_ms)), 3),
        "set_ms": round(max(0.0, float(set_ms)), 3),
    }
    if include_payload_metadata:
        event["payload_bytes"] = max(0, int(payload_bytes))
        event["revision"] = int(revision) if revision is not None else None
    metrics.redis_read_model_events.append(event)


def record_profile_read_model_event(
    event: str,
    *,
    build_ms: float = 0.0,
    pipeline_ms: float = 0.0,
    payload_bytes: int = 0,
    revision: int | None = None,
) -> None:
    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.profile_read_model_events.append(
        {
            "event": str(event),
            "build_ms": round(max(0.0, float(build_ms)), 3),
            "pipeline_ms": round(max(0.0, float(pipeline_ms)), 3),
            "payload_bytes": max(0, int(payload_bytes)),
            "revision": int(revision) if revision is not None else None,
        }
    )
    if str(event) == "profile_read_model_db_fallback":
        metrics.profile_read_model_fallback_count += 1


def record_tournament_profile_access_event(
    event: str,
    *,
    pipeline_ms: float = 0.0,
    build_ms: float = 0.0,
    payload_bytes: int = 0,
    revision: int | None = None,
) -> None:
    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.tournament_profile_access_events.append(
        {
            "event": str(event),
            "pipeline_ms": round(max(0.0, float(pipeline_ms)), 3),
            "build_ms": round(max(0.0, float(build_ms)), 3),
            "payload_bytes": max(0, int(payload_bytes)),
            "revision": int(revision) if revision is not None else None,
        }
    )


def record_ready_vote_checkout(elapsed_seconds: float) -> None:
    """Record the dedicated Ready Vote checkout at its sole owner."""

    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.ready_vote_checkout_count += 1
    metrics.ready_vote_checkout_ms += max(0.0, elapsed_seconds) * 1000


def record_ready_vote_span(name: str, elapsed_seconds: float) -> None:
    metrics = _current_metrics.get()
    if metrics is not None and name.startswith("ready_vote_"):
        metrics.ready_vote_spans[name] = max(0.0, elapsed_seconds)


def record_ready_vote_admission_start(
    *,
    snapshot: Any,
    wait_ms: float,
    admitted: bool,
) -> None:
    """Attach the process-local admission decision to the current request."""

    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.ready_vote_admission_inflight = int(snapshot.inflight)
    metrics.ready_vote_admission_limit = int(snapshot.limit)
    metrics.ready_vote_admission_wait_ms = max(0.0, float(wait_ms))
    metrics.ready_vote_admitted_total = int(snapshot.admitted_total)
    metrics.ready_vote_shed_total = int(snapshot.shed_total)
    metrics.ready_vote_controller_state = str(snapshot.state)
    metrics.ready_vote_controller_limit_changes = int(snapshot.limit_changes)
    metrics.ready_vote_cpu_pressure = max(0.0, float(snapshot.cpu_pressure))
    metrics.ready_vote_cpu_monitor_sample_ms = max(
        0.0,
        float(snapshot.cpu_monitor_sample_ms),
    )
    metrics.ready_vote_cpu_monitor_samples = int(snapshot.cpu_monitor_samples)
    metrics.ready_vote_admission_shed = not admitted


def record_ready_vote_admission_completion(*, snapshot: Any, pool_wait_ms: float) -> None:
    """Record completion pressure without changing the request's admission snapshot."""

    metrics = _current_metrics.get()
    if metrics is None:
        return
    metrics.ready_vote_pool_wait_ms = max(0.0, float(pool_wait_ms))
    # Keep cumulative controller values current for slow-request diagnostics.
    metrics.ready_vote_admitted_total = int(snapshot.admitted_total)
    metrics.ready_vote_shed_total = int(snapshot.shed_total)
    metrics.ready_vote_controller_limit_changes = int(snapshot.limit_changes)
    metrics.ready_vote_cpu_pressure = max(0.0, float(snapshot.cpu_pressure))
    metrics.ready_vote_cpu_monitor_sample_ms = max(
        0.0,
        float(snapshot.cpu_monitor_sample_ms),
    )
    metrics.ready_vote_cpu_monitor_samples = int(snapshot.cpu_monitor_samples)


def reset_request_metrics(token: Token[RequestPerformanceMetrics | None]) -> None:
    _current_metrics.reset(token)


@contextmanager
def measure_compute_block() -> Iterator[None]:
    started_at = perf_counter()
    try:
        yield
    finally:
        metrics = _current_metrics.get()
        if metrics is not None:
            metrics.compute_blocks += 1
            metrics.compute_time_seconds += perf_counter() - started_at


class RequestDispatchMiddleware:
    """Mark the inner edge of admission and CSRF before framework dispatch."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        timing = request_timing()
        if timing is not None:
            timing.advance(perf_counter())
            timing.phase = "dispatch"
        await self.app(scope, receive, send)


class RequestPerformanceMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app
        # Set only by the disposable API launcher, never by a request.
        self._hosted_detail = (
            os.environ.get("PLATFORM_HOSTED_DETAIL_TIMINGS") == "1"
            and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("PLATFORM_RUNTIME_SERVICE") == "api"
        )
        # One middleware instance is created per API process. Count every
        # completed HTTP request while request_perf logging is enabled so
        # successful fast requests are sampled without consulting identity,
        # route, or request headers.
        self._completed_request_count = 0
        self._block_started_at = 0.0
        self._block_qa_count = 0
        self._block_totals: dict[str, int | float] = {}
        self._diagnostic_capture_run_id: str | None = None
        self._diagnostic_capture_rows = 0
        self._diagnostic_capture_truncated = False

    def _claim_diagnostic_capture_row(self, run_id: str | None) -> bool:
        if run_id is None:
            return False
        if self._diagnostic_capture_run_id != run_id:
            self._diagnostic_capture_run_id = run_id
            self._diagnostic_capture_rows = 0
            self._diagnostic_capture_truncated = False
        if self._diagnostic_capture_rows < HTML_DIAGNOSTIC_REQUEST_PERF_ROWS_PER_PROCESS:
            self._diagnostic_capture_rows += 1
            return True
        if not self._diagnostic_capture_truncated:
            self._diagnostic_capture_truncated = True
            logger.warning(
                "ssr_api_request_perf_coverage run_id=%s status=truncated",
                run_id,
            )
        return False

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        diagnostic_plan, diagnostic_phase, diagnostic_activation = (
            ApiCpuDiagnostic.activate_for_scope(scope)
        )
        request_perf_plan, request_perf_phase, request_perf_eligible = authorize_html_request_perf_capture(
            scope, plan=diagnostic_plan,
        )
        if request_perf_plan is not None:
            diagnostic_plan = request_perf_plan
            diagnostic_phase = request_perf_phase
        settings = get_settings()
        diagnostic_capture_slot = (
            self._claim_diagnostic_capture_row(request_perf_plan.run_id)
            if request_perf_eligible and request_perf_plan is not None else False
        )
        if not settings.platform_perf_log_enabled and not diagnostic_capture_slot:
            await self.app(scope, receive, send)
            return

        request_id, cf_ray = _request_identity_from_scope(
            scope,
            diagnostic_run_id=(
                diagnostic_plan.run_id if diagnostic_plan is not None else None
            ),
        )
        if request_perf_eligible:
            # The SSR request ID is sufficient for the private exact join;
            # avoid adding client fingerprints or edge correlation tokens.
            cf_ray = None
        qa_phase, lifecycle = _request_phase(scope)
        token = start_request_metrics(
            method=str(scope.get("method") or "GET"),
            path=str(scope.get("path") or ""),
            qa_phase=qa_phase,
            request_id=request_id,
            cf_ray=cf_ray,
            client_fingerprint=(
                None if request_perf_eligible else _client_fingerprint(scope)
            ),
            diagnostic_run_id=diagnostic_plan.run_id if diagnostic_plan is not None else None,
            diagnostic_phase=diagnostic_phase,
            diagnostic_activation=diagnostic_activation,
        )
        metrics = current_request_metrics()
        if metrics is not None:
            metrics.diagnostic_request_perf_capture = diagnostic_capture_slot
            metrics.diagnostic_plan_bound = request_perf_plan is not None
            if lifecycle and settings.platform_perf_log_enabled:
                metrics.lifecycle_timing = _LifecycleTiming(last_edge=metrics.started_at)
                if qa_phase == "assignment_lock" and getattr(settings, "platform_environment", "") == "test":
                    metrics.lifecycle_timing.lock_sql = []
        status_code = 500

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                if metrics is not None and metrics.lifecycle_timing is not None:
                    metrics.lifecycle_timing.advance(perf_counter())
                    metrics.lifecycle_timing.phase = "send"
                status_code = int(message.get("status") or status_code)
                if (
                    self._hosted_detail and getattr(settings, "platform_environment", "") == "test"
                    and metrics is not None and metrics.method == "GET" and status_code == 200
                    and qa_phase in {"mixed_lock_detail", "mixed_control_detail", "mixed_compact_detail"}
                    and getattr(scope.get("route"), "path", "") in {
                        "/{slug}/workspace", "/api/v1/tournaments/{slug}/workspace",
                    }
                ):
                    # Attach only durations through response start and a count.
                    # The caller can match its own response without a trace ID.
                    durations = (
                        perf_counter() - metrics.started_at,
                        metrics.pool_checkout_wait_seconds, metrics.pool_connection_hold_seconds,
                        metrics.sql_time_seconds,
                        *(metrics.workspace_stage_seconds.get(key, 0.0) for key in (
                            "workspace_auth", "workspace_tournament_base", "workspace_bracket", "workspace_serialization",
                        )),
                    )
                    timings = ",".join([*(str(round(t * 1e6)) for t in durations), str(metrics.sql_query_count)])
                    message = {**message, "headers": [
                        *(message.get("headers") or []), (b"x-platform-detail-us", timings.encode("ascii")),
                    ]}
                if metrics is not None and metrics.redis_read_model_events:
                    headers = list(message.get("headers") or [])
                    outcome_header = ",".join(
                        f"{event['model']}:{event['outcome']}"
                        for event in metrics.redis_read_model_events
                    )
                    headers.append(
                        (b"x-platform-read-model", outcome_header.encode("ascii"))
                    )
                    message = {**message, "headers": headers}
            elif message["type"] == "http.response.body" and metrics is not None:
                metrics.response_bytes += len(message.get("body") or b"")
            await send(message)
            if (
                metrics is not None
                and metrics.lifecycle_timing is not None
                and message["type"] == "http.response.body"
                and not message.get("more_body", False)
            ):
                timing = metrics.lifecycle_timing
                timing.body_sent_at = perf_counter()
                timing.advance(timing.body_sent_at)
                timing.phase = "post"

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            finished_metrics = current_request_metrics()
            reset_request_metrics(token)
            if finished_metrics is not None:
                self._log_if_slow(scope, finished_metrics, status_code)

    def _timing_suffix(
        self, metrics: RequestPerformanceMetrics, now: float, *, selected: bool,
    ) -> str:
        # Count every completion, including unlogged successes. A block can
        # end on an unrelated request and must never inherit its phase.
        index = (self._completed_request_count - 1) % REQUEST_PERF_SAMPLE_INTERVAL
        if index == 0:
            self._block_started_at = now
        suffix = ""
        if metrics.lifecycle_timing is not None:
            values = metrics.lifecycle_timing.snapshot(metrics, now)
            if metrics.lifecycle_timing.lock_sql is not None:
                # Disposable test API only. No SQL, values or identifiers.
                logger.info(
                    "lock_sql_us count=%d errors=%d calls=%s",
                    values["sql_count"], values["sql_errors"],
                    ",".join(f"{stage}:{us}" for stage, us in metrics.lifecycle_timing.lock_sql),
                )
            self._block_qa_count += 1
            for name, value in values.items():
                self._block_totals[name] = self._block_totals.get(name, 0) + value
            if selected:
                suffix = _timing_fields("timing", values)
        if index + 1 == REQUEST_PERF_SAMPLE_INTERVAL and self._block_qa_count:
            suffix += (
                f" block_count={REQUEST_PERF_SAMPLE_INTERVAL}"
                f" block_span_ms={(now - self._block_started_at) * 1000:.3f}"
                f" block_qa_count={self._block_qa_count}"
                + _timing_fields("block", self._block_totals)
            )
            self._block_qa_count = 0
            self._block_totals.clear()
        return suffix

    def _log_if_slow(
        self,
        scope: dict[str, Any],
        metrics: RequestPerformanceMetrics,
        status_code: int,
    ) -> None:
        settings = get_settings()
        now = perf_counter()
        total_seconds = now - metrics.started_at
        total_ms = total_seconds * 1000
        sql_ms = metrics.sql_time_seconds * 1000
        route = scope.get("route")
        route_path = getattr(route, "path", None) or metrics.path
        is_ready_vote_route = (
            metrics.method.upper() == "POST"
            and str(route_path).endswith("/deadlock/ready-check/vote")
        )
        is_sampled_ssr_auth_bootstrap = (
            settings.platform_perf_auth_bootstrap_log_enabled
            and metrics.method.upper() == "GET"
            and str(route_path).endswith("/auth/bootstrap")
            and _header_from_scope(scope, b"x-platform-ssr-trace") == "1"
        )
        self._completed_request_count += 1
        completion_count = self._completed_request_count
        interval_sampled = completion_count % REQUEST_PERF_SAMPLE_INTERVAL == 0
        policy_triggered = (
            status_code >= 500
            or (
                settings.platform_perf_log_mutations
                and metrics.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
                and not is_ready_vote_route
            )
            or total_ms >= settings.platform_perf_slow_request_ms
            or sql_ms >= settings.platform_perf_slow_db_ms
            or metrics.sql_query_count >= settings.platform_perf_sql_count_threshold
            # Ready Vote is instrumented on every request, but a successful
            # burst must not turn the pool/scheduling span into one INFO log
            # per vote. Slow requests and failures still remain observable.
            or (
                not is_ready_vote_route
                and metrics.pool_checkout_wait_seconds >= 0.1
            )
            or (
                is_ready_vote_route
                and metrics.ready_vote_admission_wait_ms >= 25.0
            )
            or metrics.pool_connection_hold_seconds >= 0.5
            or is_sampled_ssr_auth_bootstrap
            or metrics.authenticated_read_admission_shed
            or any(
                event["outcome"] in {
                    "error",
                    "fallback_db",
                    "read_error",
                    "write_error",
                    "read_write_error",
                    "build_error",
                }
                for event in metrics.redis_read_model_events
            )
            or any(
                event["event"].endswith(("redis_error", "db_fallback"))
                for event in (
                    metrics.profile_read_model_events
                    + metrics.tournament_profile_access_events
                )
            )
        )
        should_log = (
            policy_triggered or interval_sampled
            or metrics.diagnostic_request_perf_capture
        )
        timing_suffix = self._timing_suffix(metrics, now, selected=should_log)
        if not should_log:
            return
        if metrics.pool_new_connection_count:
            timing_suffix += (
                f" pool_new_connection_count={metrics.pool_new_connection_count}"
                f" pool_new_connection_ms={metrics.pool_new_connection_seconds * 1000:.2f}"
            )

        if metrics.diagnostic_request_perf_capture:
            selection_reason = "diagnostic_plan"
        elif policy_triggered and interval_sampled:
            selection_reason = "trigger_and_interval"
        elif policy_triggered:
            selection_reason = "trigger"
        else:
            selection_reason = "interval"

        log_method = logger.warning if status_code >= 500 else logger.info
        safe_diagnostic_path = route_path
        if metrics.diagnostic_plan_bound:
            if str(route_path).endswith("/auth/bootstrap"):
                safe_diagnostic_path = "/api/v1/auth/bootstrap"
            elif str(route_path).endswith("/workspace"):
                safe_diagnostic_path = "/api/v1/tournaments/{slug}/workspace"
        log_method(
            "request_perf request_id=%s method=%s path=%s route=%s status=%s "
            "total_ms=%.2f request_ms=%.2f sql_ms=%.2f db_sql_ms=%.2f "
            "sql_count=%s max_sql_ms=%.2f "
            "pool_checkout_wait_ms=%.2f pool_connection_hold_ms=%.2f "
            "pool_connection_hold_count=%s "
            "authenticated_read_admission_wait_ms=%.2f "
            "authenticated_read_admission_limit=%s "
            "authenticated_read_admission_inflight=%s "
            "authenticated_read_admission_shed=%s "
            "auth_bootstrap_auth_query_ms=%.2f "
            "auth_bootstrap_avatar_query_ms=%.2f "
            "auth_bootstrap_response_build_ms=%.2f "
            "compute_ms=%.2f compute_blocks=%s "
            "ready_vote_auth_ms=%.2f ready_vote_checkout_count=%s "
            "ready_vote_checkout_ms=%.2f "
            "ready_vote_preflight_ms=%.2f ready_vote_upsert_ms=%.2f "
            "ready_vote_commit_ms=%.2f "
            "ready_vote_response_ms=%.2f "
            "ready_vote_admission_inflight=%s ready_vote_admission_limit=%s "
            "ready_vote_admission_wait_ms=%.2f ready_vote_admitted_total=%s "
            "ready_vote_shed_total=%s ready_vote_controller_state=%s "
            "ready_vote_controller_limit_changes=%s ready_vote_cpu_pressure=%.2f "
            "ready_vote_admission_shed=%s ready_vote_pool_wait_ms=%.2f "
            "ready_vote_cpu_monitor_sample_ms=%.2f "
            "ready_vote_cpu_monitor_samples=%s "
            "redis_read_model_models=%s redis_read_model_outcomes=%s "
            "redis_read_model_get_ms=%.2f redis_read_model_build_ms=%.2f "
            "redis_read_model_set_ms=%.2f redis_read_model_payload_bytes=%s "
            "redis_read_model_revisions=%s "
            "profile_read_model_metrics=%s tournament_profile_access_metrics=%s "
            "profile_read_model_fallback_count=%s "
            "workspace_auth_ms=%.2f workspace_conditional_preflight_ms=%.2f "
            "workspace_tournament_base_ms=%.2f "
            "workspace_media_ms=%.2f workspace_access_ms=%.2f "
            "workspace_invite_ms=%.2f workspace_bracket_ms=%.2f "
            "workspace_ready_check_ms=%.2f workspace_serialization_ms=%.2f "
            "workspace_etag_ms=%.2f "
            "response_bytes=%s qa_phase=%s "
            "pool_wait_ms=%.2f cf_ray=%s client=%s%s "
            "request_perf_selection=%s request_perf_completion_count=%s "
            "request_perf_sample_interval=%s%s%s",
            metrics.request_id,
            metrics.method,
            safe_diagnostic_path if metrics.diagnostic_plan_bound else metrics.path,
            safe_diagnostic_path,
            status_code,
            total_ms,
            total_ms,
            sql_ms,
            sql_ms,
            metrics.sql_query_count,
            metrics.max_sql_time_seconds * 1000,
            metrics.pool_checkout_wait_seconds * 1000,
            metrics.pool_connection_hold_seconds * 1000,
            metrics.pool_connection_hold_count,
            metrics.authenticated_read_admission_wait_seconds * 1000,
            metrics.authenticated_read_admission_limit,
            metrics.authenticated_read_admission_inflight,
            metrics.authenticated_read_admission_shed,
            metrics.auth_bootstrap_stage_seconds.get("auth_bootstrap_auth_query", 0.0) * 1000,
            metrics.auth_bootstrap_stage_seconds.get("auth_bootstrap_avatar_query", 0.0) * 1000,
            metrics.auth_bootstrap_stage_seconds.get("auth_bootstrap_response_build", 0.0) * 1000,
            metrics.compute_time_seconds * 1000,
            metrics.compute_blocks,
            metrics.ready_vote_spans.get("ready_vote_auth_ms", 0.0) * 1000,
            metrics.ready_vote_checkout_count,
            metrics.ready_vote_checkout_ms,
            metrics.ready_vote_spans.get("ready_vote_preflight_ms", 0.0) * 1000,
            metrics.ready_vote_spans.get("ready_vote_upsert_ms", 0.0) * 1000,
            metrics.ready_vote_spans.get("ready_vote_commit_ms", 0.0) * 1000,
            metrics.ready_vote_spans.get("ready_vote_response_ms", 0.0) * 1000,
            metrics.ready_vote_admission_inflight,
            metrics.ready_vote_admission_limit,
            metrics.ready_vote_admission_wait_ms,
            metrics.ready_vote_admitted_total,
            metrics.ready_vote_shed_total,
            metrics.ready_vote_controller_state,
            metrics.ready_vote_controller_limit_changes,
            metrics.ready_vote_cpu_pressure,
            metrics.ready_vote_admission_shed,
            metrics.ready_vote_pool_wait_ms,
            metrics.ready_vote_cpu_monitor_sample_ms,
            metrics.ready_vote_cpu_monitor_samples,
            "|".join(
                str(event["model"])
                for event in metrics.redis_read_model_events
            ) or "-",
            "|".join(
                str(event["outcome"])
                for event in metrics.redis_read_model_events
            ) or "-",
            sum(float(event.get("get_ms") or 0) for event in metrics.redis_read_model_events),
            sum(float(event.get("build_ms") or 0) for event in metrics.redis_read_model_events),
            sum(float(event.get("set_ms") or 0) for event in metrics.redis_read_model_events),
            sum(int(event.get("payload_bytes") or 0) for event in metrics.redis_read_model_events),
            "|".join(
                str(event["revision"])
                for event in metrics.redis_read_model_events
                if event.get("revision") is not None
            ) or "-",
            "|".join(
                str(event["event"])
                for event in metrics.profile_read_model_events
            ) or "-",
            "|".join(
                str(event["event"])
                for event in metrics.tournament_profile_access_events
            ) or "-",
            metrics.profile_read_model_fallback_count,
            metrics.workspace_stage_seconds.get("workspace_auth", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_conditional_preflight", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_tournament_base", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_media", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_access", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_invite", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_bracket", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_ready_check", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_serialization", 0.0) * 1000,
            metrics.workspace_stage_seconds.get("workspace_etag", 0.0) * 1000,
            metrics.response_bytes,
            metrics.qa_phase or "-",
            metrics.pool_checkout_wait_seconds * 1000,
            metrics.cf_ray or "-",
            metrics.client_fingerprint or "-",
            timing_suffix,
            selection_reason,
            completion_count,
            REQUEST_PERF_SAMPLE_INTERVAL,
            (
                f" diagnostic_run_id={metrics.diagnostic_run_id}"
                f" diagnostic_phase={metrics.diagnostic_phase}"
                if metrics.diagnostic_run_id is not None and metrics.diagnostic_phase is not None
                else ""
            ),
            (
                f" diagnostic_activation={metrics.diagnostic_activation}"
                if metrics.diagnostic_activation in DIAGNOSTIC_ACTIVATION_OUTCOMES
                else ""
            ),
        )
