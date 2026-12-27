"""Hosted CI adapter for the canonical tournament lifecycle. No target arguments."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, ExitStack, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
import math
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback

from tools.platform_evidence_sanitizer import safe_error_class, safe_status
from tools.platform_test_runner import (
    _require_nonproduction_test_host,
    validate_test_resource_configuration,
)


ORIGIN = "http://127.0.0.1:8010"
HOSTED = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux"}
TARGET = {
    "PLATFORM_ENV_FILE": "/dev/null",
    "PLATFORM_ENVIRONMENT": "test",
    "PLATFORM_DATABASE_URL": "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
    "PLATFORM_DB_SCHEMA": "platform",
    "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
    "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/13",
    "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/14",
    "PLATFORM_OBJECT_STORAGE_BACKEND": "local",
    "PLATFORM_WEB_ORIGIN": ORIGIN,
    "PLATFORM_CSRF_ENABLED": "true",
    "PLATFORM_READY_VOTE_ADMISSION_MIN_CONCURRENCY": "8",
    "PLATFORM_READY_VOTE_ADMISSION_INITIAL_CONCURRENCY": "8",
    "PLATFORM_READY_VOTE_ADMISSION_MAX_CONCURRENCY": "8",
}


def configure() -> None:
    if any(os.environ.get(key) != value for key, value in HOSTED.items()):
        raise RuntimeError("Requires a GitHub-hosted Linux runner")
    _require_nonproduction_test_host()
    if set(os.environ) - {*HOSTED, "LANG", "PATH", "HOME", "TMPDIR", "LC_CTYPE"}:
        raise RuntimeError("Expected the workflow's empty environment")
    os.environ.update(TARGET, PLATFORM_SECRET_KEY=secrets.token_urlsafe(48), PLATFORM_RUNTIME_SERVICE="qa")
    validate_test_resource_configuration()
    from python_packages.platform_infra.config import get_settings, validate_platform_settings

    settings = get_settings()
    validate_platform_settings(settings)
    validate_test_resource_configuration(settings)
    if any(
        str(getattr(settings, key.lower())).lower() != value
        for key, value in TARGET.items() if key != "PLATFORM_ENV_FILE"
    ):
        raise RuntimeError("Unexpected effective target")


def emit(line: str) -> None:
    # FD 3 alone is public. Process output and tracebacks stay in runner scratch.
    os.write(3, (line + "\n").encode())


def failure_summary(exc: BaseException) -> str:
    root = Path(__file__).resolve().parents[1]
    frames = []
    for frame in traceback.extract_tb(exc.__traceback__):
        source = Path(frame.filename)
        if source.is_relative_to(root):
            module = source.relative_to(root)
            if module.parts[0] in {"tools", "apps", "python_packages", "alembic"}:
                frames.append(f"{module}:{frame.lineno}")
    kind = type(exc).__name__
    if kind not in {
        "QaFailure", "RuntimeError", "ValueError", "ValidationError", "KeyError",
        "TypeError", "AttributeError", "CancelledError", "CalledProcessError",
        "TestResourceConfigurationError", "ModuleNotFoundError", "IntegrityError",
        "HTTPStatusError", "TimeoutExpired", "TimeoutError",
    }:
        kind = safe_error_class(kind)
    if isinstance(exc, subprocess.CalledProcessError):
        kind += f" exit={exc.returncode}"
    return f"\n**FAILED** {kind} {' → '.join(frames)}"


@dataclass(frozen=True)
class Shape:
    tournaments: int
    players: int
    teams: int
    concurrency: int

    def expected(self) -> dict[str, int]:
        users = self.tournaments * self.players
        matches = self.tournaments * (self.teams - 1)
        roster = self.tournaments * self.teams * 7
        return {
            "users": users, "sessions": users, "tournaments": self.tournaments,
            "min_revision": self.teams, "max_revision": self.teams,
            "completed": self.tournaments, "joins": users, "votes": users, "yes_votes": users,
            "teams": self.tournaments * self.teams, "members": roster,
            "commitments": roster, "active_commitments": 0, "matches": matches, "decided": matches,
        }


SMOKE = Shape(2, 28, 4, 8)
FULL = Shape(20, 500, 64, 128)


async def counts() -> dict[str, int]:
    # Whole-table checks are intentional. Each job owns a fresh database.
    from sqlalchemy import text
    from python_packages.platform_infra.db import engine

    async with engine().connect() as connection:
        result = await connection.execute(text("""
            SELECT
              (SELECT count(*) FROM platform.users) AS users,
              (SELECT count(*) FROM platform.sessions) AS sessions,
              (SELECT count(*) FROM platform.tournaments) AS tournaments,
              (SELECT coalesce(min(bracket_revision), 0) FROM platform.tournaments) AS min_revision,
              (SELECT coalesce(max(bracket_revision), 0) FROM platform.tournaments) AS max_revision,
              (SELECT count(*) FROM platform.tournaments WHERE status = 'completed') AS completed,
              (SELECT count(*) FROM platform.tournament_participants) AS joins,
              (SELECT count(*) FROM platform.tournament_deadlock_ready_votes) AS votes,
              (SELECT count(*) FROM platform.tournament_deadlock_ready_votes WHERE choice = 'yes') AS yes_votes,
              (SELECT count(*) FROM platform.tournament_teams) AS teams,
              (SELECT count(*) FROM platform.tournament_team_members) AS members,
              (SELECT count(*) FROM platform.player_tournament_commitments) AS commitments,
              (SELECT count(*) FROM platform.player_tournament_commitments
               WHERE released_at IS NULL) AS active_commitments,
              (SELECT count(*) FROM platform.tournament_matches) AS matches,
              (SELECT count(*) FROM platform.tournament_matches
               WHERE status = 'completed' AND winner_side IS NOT NULL) AS decided
        """))
        return dict(result.mappings().one())


def require_complete(shape: Shape, observed: dict[str, int], report: dict) -> None:
    expected = shape.expected()
    cleanup = report.get("cleanup", {})
    if (
        observed != expected
        or report.get("passed") is not True
        or report.get("created_users") != expected["users"]
        or report.get("teams_count") != expected["teams"]
        or report.get("matches_count") != expected["matches"]
        or cleanup.get("ok") is not True
        or cleanup.get("users") != expected["users"]
        or cleanup.get("tournaments") != expected["tournaments"]
        or cleanup.get("read_models_cleanup_error")
    ):
        raise RuntimeError("Incomplete lifecycle or cleanup")


@contextmanager
def service(role: str, *args: str, stderr=None):
    child = subprocess.Popen(
        [sys.executable, "-B", "-m", *args],
        env={**os.environ, "PLATFORM_RUNTIME_SERVICE": role},
        start_new_session=True,
        stderr=stderr,
    )
    try:
        yield child
    finally:
        with suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGTERM)
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)


async def ready(api: subprocess.Popen, worker: subprocess.Popen) -> None:
    import httpx
    from apps.platform_worker.worker import ping

    async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False, timeout=3) as client:
        while api.poll() is None and worker.poll() is None:
            try:
                response = await client.get(f"{ORIGIN}/api/v1/health/ready")
            except httpx.TransportError:
                await asyncio.sleep(1)
                continue
            if response.status_code in {502, 503}:
                await asyncio.sleep(1)
                continue
            response.raise_for_status()
            if response.json()["status"] == "ok" and await asyncio.to_thread(
                lambda: ping.delay().get(timeout=45)
            ) == "pong":
                return
            break
    raise RuntimeError("API or queue readiness failed")


class ServerSamples:
    """Drain private API stderr continuously. Retain only bounded, numeric phase data."""

    MAX_ROWS = 50_000
    MAX_LINE = 16_384
    METRICS = ("pool_checkout_wait_ms", "pool_connection_hold_ms", "sql_ms", "sql_count")

    def __init__(self):
        from tools.platform_production_qa import parse_request_perf_line

        self.parse = parse_request_perf_line
        self.lock = threading.Lock()
        self.lock_queries = []
        self.begin(None)

    def begin(self, name: str | None) -> None:
        with self.lock:
            self.name = name
            self.rows = []
            self.dropped = 0

    def begin_step(self, marker: str) -> int:
        # Retain the whole phase sample but exclude late rows from prior steps.
        with self.lock:
            self.name = marker
            return len(self.rows)

    def drain(self, stream) -> None:
        while raw := stream.readline(self.MAX_LINE):
            if not raw.endswith(b"\n"):
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(self.MAX_LINE)
                with self.lock:
                    self.dropped += 1
                continue
            if b" platform.performance lock_sql_us " in raw:
                match = re.search(
                    rb" lock_sql_us count=([0-9]{1,2}) errors=0 calls=([0-9:,]{1,1024})\n$", raw,
                )
                if match:
                    calls = match[2].split(b",")
                    if len(calls) == int(match[1]) <= 64 and all(
                        re.fullmatch(rb"[0-9]{1,2}:[0-9]{1,9}", call) for call in calls
                    ):
                        with self.lock:
                            if len(self.lock_queries) < FULL.tournaments + 1:
                                self.lock_queries.append([tuple(map(int, call.split(b":"))) for call in calls])
                continue
            if b" platform.performance request_perf " not in raw:
                continue
            row = self.parse(raw.decode("utf-8", errors="replace"))
            if not row:
                continue
            with self.lock:
                if self.name is None or row.get("qa_phase") != self.name:
                    continue
                status = safe_status(row.get("status"))
                values = tuple(row.get(field) for field in self.METRICS)
                if (
                    len(self.rows) >= self.MAX_ROWS or status < 100
                    or not all(isinstance(v, (int, float)) and 0 <= v <= 1e9 for v in values)
                ):
                    self.dropped += 1
                    continue
                self.rows.append((status, *values))

    def lock_summary(self, expected: int) -> str:
        from python_packages.platform_infra.performance import LOCK_SQL_STAGES
        from tools.platform_production_qa import percentile

        with self.lock:
            queries, self.lock_queries = self.lock_queries, []
        if len(queries) != expected or any(
            stage >= len(LOCK_SQL_STAGES) for row in queries for stage, _ in row
        ):
            return f"Lock SQL coverage incomplete ({len(queries)}/{expected})."
        groups = {}
        for row in queries:
            for ordinal, (stage, us) in enumerate(row, 1):
                groups.setdefault((ordinal, stage), []).append(us / 1000)
        lines = [
            f"Lock SQL across {expected} responses. Ordinals are per request in completion order.",
            "", "| Ordinal | Label | Count | Sum ms | Mean ms | p95 ms | Max ms |",
            "|---:|---|---:|---:|---:|---:|---:|",
        ]
        for (ordinal, stage), values in sorted(groups.items()):
            lines.append(
                f"| {ordinal} | {LOCK_SQL_STAGES[stage]} | {len(values)} | {sum(values):.3f} | "
                f"{sum(values)/len(values):.3f} | {percentile(values, 95):.3f} | {max(values):.3f} |"
            )
        return "\n".join(lines)

    def step_sql(self, start: int) -> str:
        from tools.platform_production_qa import percentile

        with self.lock:
            sample = self.rows[start:]
        if not sample:
            return "API p95 unavailable."
        values = "/".join(
            f"{percentile([row[i] for row in sample], 95):.2f}" for i in range(1, len(self.METRICS) + 1)
        )
        return f"API sample n={len(sample)} p95 {values}."

    def finish(self) -> str:
        from tools.platform_production_qa import percentile

        with self.lock:
            self.name = None
            rows, dropped = self.rows, self.dropped
        busy = [row for row in rows if row[0] == 503]
        other = sum(row[0] >= 400 and row[0] != 503 for row in rows)

        def percentiles(sample):
            if not sample:
                return "unavailable"
            return "/".join(
                f"{percentile([row[i] for row in sample], 95):.2f}" for i in range(1, len(self.METRICS) + 1)
            )

        return f"{len(rows)}/{len(busy)}/{other}/{dropped} | {percentiles(rows)} | {percentiles(busy)}"


@dataclass
class TransportTiming:
    count: int = 0
    total_ms: float = 0
    max_ms: float = 0
    last_at: float = 0


class TransportFailures:
    """Keep one numeric aggregate per known exception type, including failed GET attempts."""

    def __init__(self):
        self.started = time.monotonic()
        self.by_kind: dict[str, TransportTiming] = {}

    def record(self, exc: Exception, started: float) -> None:
        kind = type(exc).__name__
        if kind not in {
            "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
            "ConnectError", "ReadError", "WriteError", "CloseError",
            "LocalProtocolError", "RemoteProtocolError", "ProxyError", "UnsupportedProtocol",
        }:
            kind = "OtherTransportError"
        now = time.monotonic()
        elapsed_ms = (now - started) * 1000
        timing = self.by_kind.setdefault(kind, TransportTiming())
        timing.count += 1
        timing.total_ms += elapsed_ms
        timing.max_ms = max(timing.max_ms, elapsed_ms)
        timing.last_at = now - self.started

    def summary(self) -> str:
        return " ".join(
            f"{kind}={t.count} mean/max={t.total_ms / t.count:.2f}/{t.max_ms:.2f}ms last=+{t.last_at:.2f}s"
            for kind, t in sorted(self.by_kind.items())
        ) or "none"


def phase_row(
    name: str, seconds: float, http: dict, completed: bool, server: str = "— | — | —", transport: str = "—",
) -> str:
    # The canonical lifecycle only continues past failed attempts on a bounded
    # retry. A partial phase cannot establish that the retry was sent.
    retries = http["errors"] if completed else "unknown"
    statuses = " ".join(f"{int(k)}={int(v)}" for k, v in http.get("status_counts", {}).items())
    return (
        f"| {name} | {seconds:.2f} | {http['requests']} | {http['errors']} | {retries} | "
        f"{http['overall']['p95_ms']} | {http['overall']['p99_ms']} | "
        f"{http['goodput_per_second']} | {statuses} | {server} | {transport} |"
    )


def resource_summary(samples: list[dict]) -> str:
    # The generic sampler fills missing gauges with zero. Count only successful
    # PostgreSQL snapshots and intervals with a visible API process at both ends.
    pg = [row for sample in samples if (row := sample.get("postgres_waits"))
          and "backend_connections" in row and "lock_waiters" in row]
    api = [sample.get("processes", {}).get("deadlock-api", {}) for sample in samples]
    cpu = [after["cpu_percent"] for before, after in zip(api, api[1:])
           if before.get("process_count") and after.get("process_count") and "cpu_percent" in after]
    rss = [row["rss_bytes"] for row in api if row.get("process_count") and row.get("rss_bytes")]
    mean_cpu = f"{sum(cpu) / len(cpu):.2f}%" if cpu else "unavailable"
    peak_rss = f"{max(rss) / 2**20:.2f} MiB" if rss else "unavailable"
    connections = max((row["backend_connections"] for row in pg), default="unavailable")
    waiters = max((row["lock_waiters"] for row in pg), default="unavailable")
    return (
        f"API mean CPU {mean_cpu} (intervals={len(cpu)}), peak RSS {peak_rss} (samples={len(rss)}). "
        f"PostgreSQL samples {len(pg)}/{len(samples)}, peak connections {connections}, "
        f"peak lock waiters {waiters}."
    )


BRACKET_STEPS = (
    ("warmup", 10, 100),
    *(("measure", rate, 14 * rate) for rate in (5, 10, 20, 30, 40, 60, 80, 100, 150, 200)),
    ("recovery", 10, 170),
)


def latency_summary(samples: list[float]) -> str:
    from tools.platform_production_qa import percentile

    if not samples:
        return "unavailable"
    values = (sum(samples) / len(samples), *(percentile(samples, p) for p in (50, 90, 95, 99)), max(samples))
    return "/".join(f"{value:.2f}" for value in values)


async def compare_guards(tournament_ids, diagnostics, *, after_lock):
    """Run only against the isolated full fixture, outside the HTTP windows."""
    from sqlalchemy import text
    from python_packages.platform_infra.db import session_factory
    from tests.test_platform_tournament_teams import compare_assignment_guards

    labels = ("outer", "intersect", "array")

    async def configure_snapshot(db):
        await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout = '15s'"))

    async def cohort(state):
        offset = 0
        for width, repeats in ((1, 6), (5, 2), (10, 1), (20, 1)):
            active = peak = 0
            checkout, samples = [], {key: [] for key in labels}

            async def compare(order, tournament_id):
                nonlocal active, peak
                async with session_factory()() as db, db.begin():
                    start = time.monotonic()
                    await db.connection()
                    checkout.append((time.monotonic() - start) * 1000)
                    await configure_snapshot(db)
                    active += 1
                    peak = max(peak, active)
                    try:
                        costs = await compare_assignment_guards(
                            db, tournament_id, after_lock=after_lock, order=order, other_only=state == "other",
                        )
                    finally:
                        active -= 1
                    if set(costs) != set(labels) or not all(
                        type(ms) in (float, int) and math.isfinite(ms) and 0 <= ms < 240_000
                        for ms in costs.values()
                    ):
                        raise RuntimeError("Invalid guard measurement")
                    for label in labels:
                        samples[label].append(costs[label])

            start = time.monotonic()
            for _ in range(repeats):
                async with asyncio.TaskGroup() as group:
                    for index in range(width):
                        group.create_task(compare(offset + index, tournament_ids[index]))
                offset += width
            diagnostics.append(
                f"Guard {state} width {width}, peak comparisons {peak}, "
                f"triples {len(checkout)}, elapsed {time.monotonic() - start:.2f}s. "
                f"Checkout ms {latency_summary(checkout)}. "
                + " ".join(f"{key} ms {latency_summary(samples[key])}." for key in labels)
            )

    async with asyncio.timeout(240):
        if after_lock:
            expected = dict.fromkeys(tournament_ids, FULL.teams * 7)
            if len(tournament_ids) != FULL.tournaments or len(expected) != FULL.tournaments:
                raise RuntimeError("Unexpected guard tournament population")
            async with session_factory()() as db, db.begin():
                await configure_snapshot(db)
                result = await db.execute(text(
                    "SELECT tournament_id, count(*) FROM platform.player_tournament_commitments "
                    "WHERE released_at IS NULL GROUP BY tournament_id"
                ))
                if dict(result.all()) != expected:
                    raise RuntimeError("Unexpected active guard commitments")
            diagnostics.append(
                f"Verified {len(expected)} locked tournaments, {FULL.teams * 7} active commitments each, "
                f"{(len(expected) - 1) * FULL.teams * 7} peer commitments."
            )
        await cohort("locked" if after_lock else "published")
        if after_lock:
            await cohort("other")


def activation_plan_summary(plan, *, inserted):
    """Keep SQL, plan expressions, object names and bound values private."""
    def metric(row, key):
        value = row[key]
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value < 1e15:
            raise RuntimeError("Invalid activation plan metric")
        return value

    document, = plan
    root = document["Plan"]
    pending = [root]
    scans = []
    for _ in range(128):
        if not pending:
            break
        node = pending.pop()
        pending.extend(node.get("Plans", []))
        if node.get("Relation Name") == "player_tournament_commitments" and node["Node Type"] != "ModifyTable":
            scans.append("/".join(str(metric(node, key)) for key in ("Plan Rows", "Actual Rows", "Actual Loops")))
    triggers = document.get("Triggers", [])
    if pending or len(triggers) > 16:
        raise RuntimeError("Oversized activation plan")
    totals = []
    for label, name in (
        ("all", None),
        ("0041", "trg_player_tournament_commitments_assignment_tournament"),
        ("0059", "trg_player_commitment_period"),
    ):
        rows = [t for t in triggers if name is None or t["Trigger Name"] == name]
        calls = sum(metric(t, "Calls") for t in rows)
        if name and calls != inserted:
            raise RuntimeError("Unexpected activation trigger count")
        totals.append(f"{label} {calls}/{sum(metric(t, 'Time') for t in rows):.3f}")
    buffers = "/".join(str(metric(root, key)) for key in (
        "Shared Hit Blocks", "Shared Read Blocks", "Shared Dirtied Blocks", "Temp Written Blocks",
    ))
    return (
        f"cost {metric(root, 'Total Cost')}, execution ms {metric(document, 'Execution Time')}, "
        f"buffers hit/read/dirtied/temp-written {buffers}, commitment scans estimate/actual/loops "
        f"{', '.join(scans) or 'none'}, trigger calls/ms {', '.join(totals)}"
    )


async def _explain_activation(db, statement, *, inserted):
    # Compile only the fixed SQLAlchemy arms below. Keep asyncpg positional
    # binds separate, including the timestamp and repeated tournament ID.
    connection = await db.connection()
    compiled = statement.compile(dialect=connection.dialect)
    if not compiled.positiontup or compiled.post_compile_params or compiled.literal_execute_params:
        raise RuntimeError("Unexpected activation plan bindings")
    params = compiled.params
    result = await connection.exec_driver_sql(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(compiled),
        tuple(params[key] for key in compiled.positiontup),
    )
    return activation_plan_summary(result.scalar_one(), inserted=inserted)


@asynccontextmanager
async def _rollback_probe(checkouts=None):
    from sqlalchemy import text
    from python_packages.platform_infra.db import session_factory

    async with session_factory()() as db:
        try:
            if checkouts is not None:
                before = time.monotonic()
                await db.connection()
                checkouts.append((time.monotonic() - before) * 1000)
            await db.execute(text("SET LOCAL statement_timeout = '15s'"))
            yield db
        finally:
            await db.rollback()


async def _published_runs(db, tournament_ids):
    from sqlalchemy import text

    result = await db.execute(text("""
        SELECT a.id, t.id AS tournament_id, t.organizer_user_id, t.bracket_revision
        FROM platform.tournaments t LEFT JOIN platform.tournament_deadlock_assignment_runs a
          ON a.tournament_id = t.id AND a.status = 'published'
        ORDER BY t.id
    """))
    runs = result.all()
    counts = (await db.execute(text("""
        SELECT (SELECT count(*) FROM platform.player_tournament_commitments),
               (SELECT count(*) FROM platform.tournament_matches),
               count(*), count(DISTINCT user_id) FROM platform.tournament_team_members
    """))).one()
    members = FULL.tournaments * FULL.teams * 7
    if (
        len(runs) != FULL.tournaments or len(tournament_ids) != FULL.tournaments
        or {row.tournament_id for row in runs} != set(tournament_ids)
        or len(set(tournament_ids)) != FULL.tournaments
        or any(not row.id or not row.organizer_user_id or row.bracket_revision != 0 for row in runs)
        or counts != (0, 0, members, members)
    ):
        raise RuntimeError("Unexpected published rollback fixture")
    return runs


async def _verify_activations(db, expected):
    from sqlalchemy import text

    result = await db.execute(text("""
        SELECT tournament_id, count(*), count(*) FILTER (WHERE released_at IS NULL)
        FROM platform.player_tournament_commitments GROUP BY tournament_id
    """))
    size = FULL.teams * 7
    if {key: (total, active) for key, total, active in result.all()} != dict.fromkeys(expected, (size, size)):
        raise RuntimeError("Unexpected activation rollback population")


async def _compare_activation_arms(db, runs, diagnostics):
    from tests.test_platform_tournament_teams import assignment_activation_statements

    size = FULL.teams * 7
    now = datetime.now(UTC)
    target, *others = runs
    arms = assignment_activation_statements(target, activated_at=now, member_count=size)
    guard, insert = arms["baseline"]
    fused, = arms["fused"]
    peers = []
    for populated in (False, True):
        if populated:
            for run in others:
                statement, = assignment_activation_statements(run, activated_at=now, member_count=size)["fused"]
                if (await db.execute(statement)).one() != (size, False, size):
                    raise RuntimeError("Unexpected peer activation")
                peers.append(run.tournament_id)
        label = f"Activation with {len(peers) * size} peer commitments"
        # EXPLAIN ANALYZE performs writes too. Give every arm a new
        # savepoint and verify rollback outside the measured interval.
        for arm in ("baseline", "fused", "fused", "baseline", "plan-baseline", "plan-fused"):
            savepoint = await db.begin_nested()
            try:
                await _verify_activations(db, peers)
                start = time.monotonic()
                if arm in {"baseline", "plan-baseline"}:
                    if (await db.execute(guard)).one() != (size, False):
                        raise RuntimeError("Unexpected baseline activation guard")
                    guarded = time.monotonic()
                    if arm == "plan-baseline":
                        guard_plan = await _explain_activation(db, guard, inserted=0)
                        detail = f"guard {guard_plan}. Insert " + await _explain_activation(db, insert, inserted=size)
                    else:
                        if (await db.execute(insert)).one() != (size,):
                            raise RuntimeError("Incomplete baseline activation")
                        end = time.monotonic()
                        detail = (
                            f"guard/insert/combined ms {(guarded - start)*1000:.3f}/"
                            f"{(end - guarded)*1000:.3f}/{(end - start)*1000:.3f}"
                        )
                elif arm == "plan-fused":
                    detail = await _explain_activation(db, fused, inserted=size)
                else:
                    if (await db.execute(fused)).one() != (size, False, size):
                        raise RuntimeError("Incomplete fused activation")
                    detail = f"combined ms {(time.monotonic() - start)*1000:.3f}"
                await _verify_activations(db, [*peers, target.tournament_id])
            finally:
                await savepoint.rollback()
            await _verify_activations(db, peers)
            diagnostics.append(f"{label}, {arm}, {detail}.")


async def _service_locks(runs, width, diagnostics):
    from sqlalchemy import text
    from apps.platform_api.app.services.tournament_workflow import finalize_deadlock_assignment_with_commitments
    from python_packages.platform_infra.config import get_settings
    from python_packages.platform_infra.models import Tournament, TournamentDeadlockAssignmentRun
    from tools.platform_production_qa import cpu_percentages, read_cpu_totals

    if width > get_settings().platform_db_pool_size or len(runs) % width:
        raise RuntimeError("Cannot synchronize service lock width")
    barrier = asyncio.Barrier(width)
    durations, checkouts, rollbacks = [], [], []

    async def lock(row):
        async with _rollback_probe(checkouts) as db:
            tournament = await db.get(Tournament, row.tournament_id)
            run = await db.get(TournamentDeadlockAssignmentRun, row.id)
            async with asyncio.timeout(15):
                await barrier.wait()
            start = time.monotonic()
            outcome = await finalize_deadlock_assignment_with_commitments(
                db, tournament=tournament, run_row=run,
                actor_user_id=row.organizer_user_id, now=datetime.now(UTC),
            )
            await db.flush()
            durations.append((time.monotonic() - start) * 1000)
            state = (await db.execute(text("""
                SELECT t.bracket_revision, a.status,
                       (SELECT count(*) FROM platform.player_tournament_commitments c
                        WHERE c.assignment_run_id = a.id AND c.tournament_id = t.id AND c.released_at IS NULL),
                       (SELECT count(*) FROM platform.tournament_matches m WHERE m.tournament_id = t.id)
                FROM platform.tournaments t JOIN platform.tournament_deadlock_assignment_runs a ON t.id = a.tournament_id
                WHERE t.id = :cup AND a.id = :run
            """), {"cup": row.tournament_id, "run": row.id})).one()
            if outcome != (False, ()) or state != (1, "locked", FULL.teams * 7, FULL.teams - 1):
                raise RuntimeError("Incomplete service lock")
            end = time.monotonic()
        rollbacks.append((time.monotonic() - end) * 1000)

    system = read_cpu_totals()
    start, cpu = time.monotonic(), time.process_time()
    for offset in range(0, len(runs), width):
        async with asyncio.TaskGroup() as group:
            for row in runs[offset:offset + width]:
                group.create_task(lock(row))
    elapsed, cpu_ms = time.monotonic() - start, (time.process_time() - cpu) * 1000
    cores = cpu_percentages(system, read_cpu_totals()).values()
    busy = f"{sum(cores) / len(cores):.2f}%" if cores else "unavailable"
    if len(rollbacks) != FULL.tournaments:
        raise RuntimeError("Incomplete service rollback wave")
    async with _rollback_probe() as db:
        if await _published_runs(db, [run.tournament_id for run in runs]) != runs:
            raise RuntimeError("Published runs changed during rollback")
    diagnostics.append(
        f"Service locks width {width}, {len(durations)} verified, elapsed {elapsed:.3f}s, "
        f"runner process CPU {cpu_ms:.2f}ms, host mean CPU {busy}. Checkout ms {latency_summary(checkouts)}. "
        f"Service through flush ms {latency_summary(durations)}. Rollback and close ms {latency_summary(rollbacks)}."
    )


async def compare_activations(tournament_ids, diagnostics):
    async with asyncio.timeout(240):
        async with _rollback_probe() as db:
            runs = await _published_runs(db, tournament_ids)
            await _compare_activation_arms(db, runs, diagnostics)
        async with _rollback_probe() as db:
            if await _published_runs(db, tournament_ids) != runs:
                raise RuntimeError("Published runs changed during activation comparison")
        for width in (1, 5, 10, 20):
            await _service_locks(runs, width, diagnostics)


@dataclass
class BracketStep:
    rate: int
    marker: str = ""
    starts: list[float] = field(default_factory=list)
    delays: list[float] = field(default_factory=list)
    durations: list[float] = field(default_factory=list)
    partial: list[float] = field(default_factory=list)
    peak: int = 0
    attempts: int = 0
    errors: int = 0
    completed: int = 0
    deferred: int = 0
    elapsed: float = 0

    async def run(self, items, read, *, clock=time.monotonic, sleep=asyncio.sleep):
        started = clock()

        async def launch(item, due):
            now = clock()
            if now - due > 1:
                raise RuntimeError("Bracket arrival schedule stalled")
            self.starts.append(now)
            self.delays.append(1000 * (now - due))
            self.peak = max(self.peak, len(self.starts) - len(self.durations))
            try:
                await read(item)
            except BaseException:
                self.partial.append(1000 * (clock() - now))
                raise
            self.completed += 1
            self.durations.append(1000 * (clock() - now))

        try:
            async with asyncio.timeout(len(items) / self.rate + 15), asyncio.TaskGroup() as group:
                for index, item in enumerate(items):
                    due = started + index / self.rate
                    # Preserve the arrival clock even if a prior read is slow.
                    # Allow small timer jitter, never replay a delayed burst.
                    earliest = max(due, self.starts[-1] + 0.75 / self.rate) if self.starts else due
                    await sleep(max(0, earliest - clock()))
                    if clock() - due > 1 or index - len(self.durations) >= FULL.concurrency:
                        raise RuntimeError("Bracket arrival schedule stalled")
                    # Preserve the hard stop above, but drain outstanding reads
                    # before growing a sustained generator backlog any further.
                    if len(self.delays) >= 8 and min(self.delays[-8:]) > 100:
                        self.deferred = len(items) - index
                        break
                    group.create_task(launch(item, due))
                    await sleep(0)
        finally:
            self.elapsed = clock() - started

    @property
    def launch_rate(self) -> float | None:
        if len(self.starts) < 2:
            return None
        span = self.starts[-1] - self.starts[0]
        return (len(self.starts) - 1) / span if span > 0 else 0

    def pressure(self):
        from tools.platform_production_qa import percentile

        rate = self.launch_rate
        return (
            self.errors or (rate is not None and rate < 0.95 * self.rate)
            or not self.durations or percentile(self.durations, 95) > 1000
            or max(self.delays, default=0) > 100
            or not self.delays or percentile(self.delays, 95) > 50
        )

    def summary(self, name, planned):
        goodput = self.completed / self.elapsed if self.elapsed else 0
        scheduled = planned - self.deferred
        rate = self.launch_rate
        actual = f"{rate:.2f}/s" if rate is not None else "unavailable"
        retries = self.attempts - len(self.starts) if self.completed == scheduled else "unknown"
        return (
            f"{name} target {self.rate}/s, actual {actual}, validated {goodput:.2f}/s, "
            f"planned/started/validated/unconfirmed {planned}/{len(self.starts)}/{self.completed}/"
            f"{scheduled - self.completed}, deferred {self.deferred}, "
            f"attempts/errors/retries {self.attempts}/{self.errors}/{retries}, "
            f"peak {self.peak}, elapsed {self.elapsed:.2f}s, "
            f"launch lag ms {latency_summary(self.delays)}, validated-read interval ms "
            f"{latency_summary(self.durations)}, partial n={len(self.partial)} ms {latency_summary(self.partial)}."
        )


def build_qa(shape: Shape, scratch: Path, server: ServerSamples):
    import httpx
    from tools.platform_production_qa import ProductionQa

    failures = TransportFailures()
    pending_scores = set()
    step = None

    class HostedClient(httpx.AsyncClient):
        async def request(self, *args, **kwargs):
            phase_failures = failures
            started = time.monotonic()
            if step is not None:
                step.attempts += 1
            try:
                response = await super().request(*args, **kwargs)
                if step is not None and response.status_code != 200:
                    step.errors += 1
                return response
            except httpx.TransportError as exc:
                if step is not None:
                    step.errors += 1
                phase_failures.record(exc, started)
                raise

    class HostedQa(ProductionQa):
        score_client = None
        diagnostics = []

        async def lifecycle_lock_wave(self, tournaments, lock, bounded_map, read_detail, tournament_users):
            if shape != FULL:
                return await super().lifecycle_lock_wave(tournaments, lock, bounded_map, read_detail, tournament_users)
            remaining = len(tournaments)
            post_durations, durations, checked = [], [], set()

            async def lock_then_read(tournament):
                nonlocal remaining
                start = time.monotonic()
                result = await lock(tournament)
                post_durations.append((time.monotonic() - start) * 1000)
                remaining -= 1
                if result["payload"].get("status") == "locked":
                    # Leave the first user for the authoritative roster check.
                    for user in tournament_users[tournament["slug"]][1:5]:
                        if not remaining:
                            break
                        begin = time.monotonic()
                        await read_detail(
                            {"tournament": tournament, "user": user}, expected_team_count=shape.teams,
                        )
                        durations.append((time.monotonic() - begin) * 1000)
                        checked.add(user["id"])
                return result

            tasks = [asyncio.create_task(lock_then_read(tournament)) for tournament in tournaments]
            # A failed lock must not cancel peer mutations before cleanup.
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            self.diagnostics.append(
                f"Lock POSTs {len(post_durations)}, interval ms {latency_summary(post_durations)}. "
                f"Detail reads started while other lock responses were outstanding: {len(checked)}. "
                f"Validated-read interval ms {latency_summary(durations)}."
            )
            return results, checked

        async def lifecycle_initial_reads(self, items, read, bounded_map):
            if shape != FULL:
                return await super().lifecycle_initial_reads(items, read, bounded_map)
            if len(items) != sum(count for _, _, count in BRACKET_STEPS):
                raise RuntimeError("Unexpected bracket population")
            # Interleave tournaments so a single hot cohort cannot fill a step.
            cohorts = [items[i:i + shape.players] for i in range(0, len(items), shape.players)]
            items = [item for row in zip(*cohorts, strict=True) for item in row]
            offset = 0
            validated = 0

            async def batch(name, rate, count, marker):
                nonlocal step, offset, validated
                step = BracketStep(rate, marker=marker)
                start = len(self.system_sampler.samples)
                server_start = server.begin_step(step.marker)
                try:
                    await step.run(items[offset:offset + count], read)
                    if (
                        step.completed != count - step.deferred or step.completed != len(step.starts)
                        or step.partial or step.attempts != step.completed + step.errors
                    ):
                        raise RuntimeError("Incomplete bracket step")
                    offset += step.completed
                    if step.deferred or step.pressure():
                        if rate <= 5 or name == "recovery":
                            raise RuntimeError("Persistent pressure during bracket reads")
                        state = "Partial" if step.deferred else "Pressure"
                        self.diagnostics.append(f"{state} at {rate}/s. No capacity credit. Reducing to 5/s.")
                        return True, step.deferred
                    return False, 0
                finally:
                    validated += step.completed
                    self.diagnostics.append(
                        step.summary(name, count) + " " + resource_summary(self.system_sampler.samples[start:])
                        + " " + server.step_sql(server_start)
                    )
                    step = None

            backing_off = False
            try:
                for index, (name, rate, count) in enumerate(BRACKET_STEPS):
                    marker = f"initial_step_{index}"
                    if backing_off:
                        if name == "measure":
                            self.diagnostics.append(f"Skipped target {rate}/s for {count} reads. No capacity credit.")
                            name = "backoff"
                        await batch(name, 5, count, marker)
                        continue
                    backing_off, deferred = await batch(name, rate, count, marker)
                    if deferred:
                        await batch("backoff", 5, deferred, marker + "_tail")
                if offset != len(items):
                    raise RuntimeError("Incomplete bracket population")
            finally:
                self.diagnostics.append(
                    f"Initial bracket reads planned/validated/unconfirmed "
                    f"{len(items)}/{validated}/{len(items) - validated}."
                )

        def _client(self, *, reuse: bool):
            client = HostedClient(
                base_url=f"{ORIGIN}/api/v1", follow_redirects=False, trust_env=False,
                timeout=httpx.Timeout(self.http_timeout),
                limits=httpx.Limits(
                    max_connections=self.http_max_connections,
                    max_keepalive_connections=self.http_max_connections if reuse else 0,
                    keepalive_expiry=1.0,
                ),
            )
            self.clients.append(client)
            return client

        async def new_client(self, origin=None):
            if origin not in (None, ORIGIN):
                raise ValueError("Unexpected client origin")
            return self._client(reuse=True)

        async def request_as(self, client, user, method, path, **kwargs):
            if step is not None:
                kwargs["extra_headers"] = {**(kwargs.get("extra_headers") or {}), "X-Platform-QA-Phase": step.marker}
            if method == "GET" and self.current_phase == "assignment_lock":
                kwargs["extra_headers"] = {"X-Platform-QA-Phase": "mixed_lock_detail"}
            if method != "POST" or not self.current_phase.startswith("match_report_round_"):
                return await super().request_as(client, user, method, path, **kwargs)
            if self.score_client is None:
                self.score_client = self._client(reuse=False)
            task = asyncio.current_task()
            pending_scores.add(task)
            try:
                return await super().request_as(self.score_client, user, method, path, **kwargs)
            finally:
                pending_scores.discard(task)

        async def stop_performance_collection(self):
            # No production journal or nginx log on a disposable Actions VM.
            await self.system_sampler.stop()
            emit(phase_row(
                "all HTTP", time.monotonic() - started, self.http_metrics.summary(),
                "completed_state_read_storm" in self.lifecycle_phase_metrics,
            ))

        async def run_lifecycle_phase(self, name, operation):
            nonlocal failures
            if shape == FULL and name in {"assignment_lock", "post_assignment_detail_read"}:
                if len(self.tournament_ids) != shape.tournaments:
                    raise RuntimeError("Unexpected comparison population")
                await compare_guards(
                    self.tournament_ids, self.diagnostics,
                    after_lock=name == "post_assignment_detail_read",
                )
                if name == "assignment_lock":
                    await compare_activations(self.tournament_ids, self.diagnostics)
            failures = TransportFailures()
            server.begin(name)
            started = time.monotonic()

            async def run_wave():
                try:
                    return await operation()
                except Exception:
                    # gather propagates the first exception while peer POSTs may
                    # still be running. Finish counting them in the same phase.
                    if pending_scores:
                        await asyncio.gather(*pending_scores, return_exceptions=True)
                    raise

            try:
                return await super().run_lifecycle_phase(name, run_wave)
            finally:
                phase = self.lifecycle_phase_metrics.get(name)
                http = phase["http"] if phase else self.http_metrics.summary(phases={name})
                duration = phase["phase_duration_seconds"] if phase else time.monotonic() - started
                emit(phase_row(name, duration, http, phase is not None, server.finish(), failures.summary()))
                if phase is None:
                    diagnostics = self.report.get("http_failure_diagnostics", [])
                    status = safe_status(diagnostics[0].get("status")) if diagnostics else 0
                    reason = safe_error_class("unexpected_status", status=status) if status else "incomplete"
                    emit(f"\nFailed phase {name}, {reason}, unexpected HTTP status {status or 'unavailable'}")

        async def cleanup_targeted(self):
            try:
                self.observed = await counts()
                emit(f"\nDatabase before cleanup {self.observed}")
            finally:
                cleanup = await super().cleanup_targeted()
            return cleanup

    started = time.monotonic()
    return HostedQa(
        origin=ORIGIN, request_origin=ORIGIN, report_path=scratch / "private.json",
        mode="tournament-lifecycle", keep_data=False, http_timeout=60,
        lifecycle_tournament_count=shape.tournaments, lifecycle_users_per_tournament=shape.players,
        lifecycle_teams_count=shape.teams, concurrency=shape.concurrency,
    )


async def exercise(shape: Shape, scratch: Path, server: ServerSamples) -> None:
    if any((await counts()).values()):
        raise RuntimeError("Fixture tables must start empty")
    qa = build_qa(shape, scratch, server)
    emit(f"\n### {shape.tournaments} tournaments × {shape.players} users, {shape.teams} teams each")
    emit(f"\nSQL-seeded users, HTTP tournament registrations. Concurrency {shape.concurrency}, Ready Vote cap 8.")
    emit("\nAPI diagnostics sample every 16th completion per worker plus triggers. "
         "Sample p95 columns show pool checkout ms / connection hold ms / SQL ms / SQL count.")
    emit("\n| Phase | Seconds | Attempts | Errors | Retries | p95 ms | p99 ms | Success/s | HTTP statuses "
         "| API sample/503/other errors/dropped | Sample p95 | 503 sample p95 | Transport failures |")
    emit("|---|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|---|")
    started = time.monotonic()
    try:
        report = await qa.run_tournament_lifecycle()
        require_complete(shape, qa.observed, report)
    finally:
        emit("\n" + server.lock_summary(shape.tournaments))
        if qa.diagnostics:
            emit("\nIntervals in ms show mean/p50/p90/p95/p99/max.\n\n" + "\n\n".join(qa.diagnostics))
        emit(f"\nElapsed {time.monotonic() - started:.2f}s through cleanup attempt. "
             + resource_summary(qa.system_sampler.samples))
        residuals = await counts()
        emit(f"\nResidual rows {residuals}")
        if any(residuals.values()):
            raise RuntimeError("Fixture cleanup failed")


async def run() -> None:
    from python_packages.platform_infra.db import dispose_engine
    from python_packages.platform_infra.redis import dispose_redis_clients

    task = asyncio.current_task()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    emit("## Isolated tournament load\n\nMigrating disposable database")
    subprocess.run([sys.executable, "-B", "-m", "alembic", "upgrade", "head"], check=True, timeout=180)
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        server = ServerSamples()
        # Stop Gunicorn before waiting for EOF on its private log pipe.
        reader = None
        stack.callback(lambda: reader.join(timeout=3) if reader else None)
        api = stack.enter_context(service(
            "api", "gunicorn", "apps.platform_api.app.main:app", "--bind", "127.0.0.1:8010",
            "--worker-class", "apps.platform_api.app.uvicorn_worker.PlatformUvicornWorker",
            "--workers", "2", "--timeout", "120", "--keep-alive", "5", stderr=subprocess.PIPE,
        ))
        reader = threading.Thread(target=server.drain, args=(api.stderr,), daemon=True)
        reader.start()
        worker = stack.enter_context(service(
            "worker", "celery", "-A", "apps.platform_worker.worker:celery_app", "worker",
            "--queues", "deadlock-platform-default", "--concurrency", "2",
        ))
        try:
            await ready(api, worker)
            for shape in (SMOKE, FULL):
                await exercise(shape, scratch, server)
                if api.poll() is not None or worker.poll() is not None or not reader.is_alive():
                    raise RuntimeError("Service stopped during load")
        finally:
            await dispose_redis_clients()
            await dispose_engine()


if __name__ == "__main__":
    try:
        configure()
        asyncio.run(run())
    except BaseException as exc:
        emit(failure_summary(exc))
        raise
    emit("\n**PASSED** Both lifecycle runs and cleanup verified.")
