"""Hosted CI adapter for the canonical tournament lifecycle. No target arguments."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, ExitStack, suppress
from dataclasses import dataclass
import os
from pathlib import Path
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
        self.begin(None)

    def begin(self, name: str | None) -> None:
        with self.lock:
            self.name = name
            self.rows = []
            self.dropped = 0

    def drain(self, stream) -> None:
        while raw := stream.readline(self.MAX_LINE):
            if not raw.endswith(b"\n"):
                while raw and not raw.endswith(b"\n"):
                    raw = stream.readline(self.MAX_LINE)
                with self.lock:
                    self.dropped += 1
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


def build_qa(shape: Shape, scratch: Path, server: ServerSamples):
    import httpx
    from tools.platform_production_qa import ProductionQa

    failures = TransportFailures()
    pending_scores = set()

    class HostedClient(httpx.AsyncClient):
        async def request(self, *args, **kwargs):
            phase_failures = failures
            started = time.monotonic()
            try:
                return await super().request(*args, **kwargs)
            except httpx.TransportError as exc:
                phase_failures.record(exc, started)
                raise

    class HostedQa(ProductionQa):
        score_client = None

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
