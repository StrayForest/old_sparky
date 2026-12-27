#!/usr/bin/env python3
"""Prepare a retained Ready Check vote fixture for an external HTTP runner.

Only deterministic fixture setup runs on the origin.  The returned manifest is
temporary credential material and must be copied only to the external runner's
private temporary directory; it is never part of a report or an artifact.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import time
from typing import Any, Iterator
from uuid import UUID, uuid4

try:
    from platform_production_qa import (
        HERO_PATTERNS, ROLE_PATTERNS, VALID_RANKS, qa_display_name,
        ProductionQa,
        QaFailure,
        dispose_engine,
        load_env_file,
        metric_stats,
    )
    from platform_evidence_sanitizer import safe_route_key
    from platform_workflow_input_guard import LIVE_MARKER_RE, MAX_EMAIL_LENGTH, validate_control_email
except ModuleNotFoundError as exc:  # Imported as ``tools.*`` by focused tests.
    if exc.name != "platform_production_qa":
        raise
    from tools.platform_production_qa import (
        HERO_PATTERNS, ROLE_PATTERNS, VALID_RANKS, qa_display_name,
        ProductionQa,
        QaFailure,
        dispose_engine,
        load_env_file,
        metric_stats,
    )
    from tools.platform_evidence_sanitizer import safe_route_key
    from tools.platform_workflow_input_guard import LIVE_MARKER_RE, MAX_EMAIL_LENGTH, validate_control_email

from sqlalchemy import JSON, cast, func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB

from python_packages.platform_infra import models as m
from python_packages.platform_infra import retained_tournament_lifecycle as lifecycle
from python_packages.platform_infra.config import get_settings, validate_platform_settings
from python_packages.platform_infra.db import session_factory
from python_packages.platform_infra.security import new_session_token, session_token_digest


PUBLIC_ORIGIN = "https://old-sparky.com"
LOCAL_API_ORIGIN = "http://127.0.0.1:8010"
PRIVATE_READY_KIND = "external_ready_private_v1"
MIN_USERS_PER_TOURNAMENT = 14
MAX_USERS_PER_TOURNAMENT = 500
MAX_TOURNAMENTS = 40
MAX_USERS = MAX_USERS_PER_TOURNAMENT * MAX_TOURNAMENTS
SOURCE_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
READ_MIX_SCHEDULE_PROFILE = "read-mix-concurrency-ramp-v1"
READY_WORKER_POLL_SECONDS = 5
READY_WORKER_WAIT_SECONDS = 360
FIXTURE_TIMING_STAGES = (
    "bulk_user_creation",
    "permission_grants",
    "tournament_api_setup",
    "ready_check_starts",
    "fixture_finalization",
)
MAX_FIXTURE_STAGE_DURATION_MS = 180 * 60 * 1000
FIXTURE_SETUP_ROUTE_KEYS = frozenset(
    {
        "POST tournaments_collection",
        "POST tournament_participants",
        "PATCH tournament_detail",
        "other",
    }
)


class FixtureStageTimings:
    """Keep one monotonic duration for each bounded fixture-setup stage."""

    def __init__(self) -> None:
        self._stages: dict[str, dict[str, Any]] = {}

    @contextmanager
    def measure(self, name: str) -> Iterator[None]:
        if name not in FIXTURE_TIMING_STAGES or name in self._stages:
            raise ValueError("external fixture timing stage is invalid")
        started = time.perf_counter()
        started_at_utc = datetime.now(UTC).isoformat()
        completed = False
        try:
            yield
            completed = True
        finally:
            elapsed_seconds = max(0.0, time.perf_counter() - started)
            self._stages[name] = {
                "duration_ms": round(elapsed_seconds * 1000, 3),
                "completed": completed,
                "started_at_utc": started_at_utc,
                "finished_at_utc": datetime.now(UTC).isoformat(),
            }

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {name: dict(stage) for name, stage in self._stages.items()}


def atomic_write_json(
    path: Path, payload: dict[str, Any], *, mode: int, canonical: bool = False, exclusive: bool = False,
) -> None:
    if not exclusive:
        path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        dir=path.parent,
        text=True,
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            if canonical:
                json.dump(payload, stream, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            else:
                json.dump(payload, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # The retained supervisor holds the exclusive run lock and the parent
        # directory is private. Never reuse an earlier attempt's identity.
        if exclusive and os.path.lexists(path):
            raise QaFailure("Private Ready Check attempt already exists")
        os.replace(temporary_path, path)
        os.chmod(path, mode)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def write_fixture_timing_receipt(
    path: Path,
    timings: FixtureStageTimings,
    *,
    setup_http: dict[str, Any] | None = None,
) -> None:
    """Persist only bounded phase durations, separate from credential reports."""

    atomic_write_json(
        path,
        {
            "schema": 1,
            "clock": "time.perf_counter",
            "stages": timings.snapshot(),
            **({"setup_http": setup_http} if setup_http is not None else {}),
        },
        mode=0o600,
    )


def summarize_fixture_setup_http(qa: ProductionQa) -> dict[str, Any]:
    """Keep bounded route aggregates for tournament API fixture setup only."""

    rows: dict[str, list[Any]] = defaultdict(list)
    recorder = getattr(qa, "http_metrics", None)
    for sample in getattr(recorder, "samples", ()):
        if sample.phase != "external_vote_fixture_setup":
            continue
        route_key = safe_route_key(sample.method, sample.path)
        route = route_key if route_key in FIXTURE_SETUP_ROUTE_KEYS else "other"
        rows[route].append(sample)
    by_route: dict[str, Any] = {}
    for route, samples in sorted(rows.items()):
        statuses = Counter(str(sample.status_code) for sample in samples)
        by_route[route] = {
            "requests": len(samples),
            "errors": sum(not sample.ok for sample in samples),
            "status_counts": dict(sorted(statuses.items())),
            "latency_ms": metric_stats([sample.elapsed_ms for sample in samples]),
            "response_bytes_total": sum(sample.response_bytes for sample in samples),
        }
    return {
        "requests": sum(len(samples) for samples in rows.values()),
        "errors": sum(
            not sample.ok for samples in rows.values() for sample in samples
        ),
        "by_route": by_route,
    }


def project_fixture_setup_http(value: Any) -> dict[str, Any]:
    """Validate the fixed numeric route/status summary; discard all other keys."""

    if not isinstance(value, dict) or set(value) != {"requests", "errors", "by_route"}:
        raise ValueError("fixture setup HTTP summary schema is invalid")

    def bounded_int(raw: Any, maximum: int) -> int:
        if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= maximum:
            raise ValueError("fixture setup HTTP count is invalid")
        return raw

    requests = bounded_int(value["requests"], 50_000)
    errors = bounded_int(value["errors"], requests)
    raw_routes = value["by_route"]
    if not isinstance(raw_routes, dict) or set(raw_routes) - FIXTURE_SETUP_ROUTE_KEYS:
        raise ValueError("fixture setup HTTP route summary is invalid")
    by_route: dict[str, Any] = {}
    route_requests = 0
    route_errors = 0
    for route, raw in sorted(raw_routes.items()):
        if not isinstance(raw, dict) or set(raw) != {
            "requests",
            "errors",
            "status_counts",
            "latency_ms",
            "response_bytes_total",
        }:
            raise ValueError("fixture setup HTTP route row is invalid")
        count = bounded_int(raw["requests"], 50_000)
        route_error_count = bounded_int(raw["errors"], count)
        raw_statuses = raw["status_counts"]
        if not isinstance(raw_statuses, dict):
            raise ValueError("fixture setup HTTP status summary is invalid")
        statuses: dict[str, int] = {}
        for status, status_count in raw_statuses.items():
            if (
                not isinstance(status, str)
                or not re.fullmatch(r"[0-9]{1,3}", status)
                or int(status) > 599
            ):
                raise ValueError("fixture setup HTTP status summary is invalid")
            statuses[status] = bounded_int(status_count, count)
        if sum(statuses.values()) != count:
            raise ValueError("fixture setup HTTP status counts do not match requests")
        latency = raw["latency_ms"]
        latency_keys = {"count", "avg_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms"}
        if not isinstance(latency, dict) or set(latency) != latency_keys:
            raise ValueError("fixture setup HTTP latency summary is invalid")
        if bounded_int(latency["count"], 50_000) != count:
            raise ValueError("fixture setup HTTP latency count does not match requests")
        safe_latency: dict[str, Any] = {"count": count}
        for key in latency_keys - {"count"}:
            number = latency[key]
            if (
                isinstance(number, bool)
                or not isinstance(number, (int, float))
                or not math.isfinite(number)
                or not 0 <= number <= 3_600_000
            ):
                raise ValueError("fixture setup HTTP latency value is invalid")
            safe_latency[key] = number
        response_bytes = bounded_int(raw["response_bytes_total"], 10_000_000_000)
        by_route[route] = {
            "requests": count,
            "errors": route_error_count,
            "status_counts": dict(sorted(statuses.items())),
            "latency_ms": safe_latency,
            "response_bytes_total": response_bytes,
        }
        route_requests += count
        route_errors += route_error_count
    if route_requests != requests or route_errors != errors:
        raise ValueError("fixture setup HTTP route totals do not match summary")
    return {"requests": requests, "errors": errors, "by_route": by_route}


def read_fixture_timing_projection(
    path: Path,
    *,
    qa_succeeded: bool,
) -> dict[str, Any]:
    """Read only the fixed, non-sensitive timing fields for the run summary."""

    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        if qa_succeeded:
            raise ValueError("successful fixture has no timing receipt") from None
        return {"schema": 1, "clock": "time.perf_counter", "stages": {}}
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != os.geteuid()
            or stat.S_IMODE(before.st_mode) != 0o600
            or before.st_size < 1
            or before.st_size > 16 * 1024
        ):
            raise ValueError("fixture timing receipt identity is invalid")
        raw = bytearray()
        while len(raw) <= 16 * 1024:
            chunk = os.read(descriptor, min(4096, 16 * 1024 + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        after = os.fstat(descriptor)
        if (
            before.st_dev != after.st_dev
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or len(raw) != after.st_size
            or len(raw) > 16 * 1024
        ):
            raise ValueError("fixture timing receipt changed while reading")
    finally:
        os.close(descriptor)

    def reject_nonfinite(value: str) -> None:
        raise ValueError("fixture timing duration is not finite")

    try:
        payload = json.loads(raw, parse_constant=reject_nonfinite)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("fixture timing receipt is invalid") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) not in (
            {"schema", "clock", "stages"},
            {"schema", "clock", "stages", "setup_http"},
        )
        or type(payload.get("schema")) is not int
        or payload["schema"] != 1
        or payload.get("clock") != "time.perf_counter"
        or not isinstance(payload.get("stages"), dict)
    ):
        raise ValueError("fixture timing receipt schema is invalid")

    stages = payload["stages"]
    if set(stages) - set(FIXTURE_TIMING_STAGES):
        raise ValueError("fixture timing receipt has an unknown stage")
    safe_stages: dict[str, dict[str, Any]] = {}
    for stage_name in FIXTURE_TIMING_STAGES:
        if stage_name not in stages:
            continue
        stage = stages[stage_name]
        if not isinstance(stage, dict) or set(stage) != {
            "duration_ms",
            "completed",
            "started_at_utc",
            "finished_at_utc",
        }:
            raise ValueError("fixture timing stage schema is invalid")
        duration_ms = stage["duration_ms"]
        completed = stage["completed"]
        timestamps: dict[str, str] = {}
        parsed_timestamps: dict[str, datetime] = {}
        for key in ("started_at_utc", "finished_at_utc"):
            value = stage[key]
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except (AttributeError, TypeError, ValueError):
                raise ValueError("fixture timing timestamp is invalid") from None
            if parsed.tzinfo is None:
                raise ValueError("fixture timing timestamp is invalid")
            parsed_timestamps[key] = parsed.astimezone(UTC)
            timestamps[key] = parsed.astimezone(UTC).isoformat()
        if parsed_timestamps["finished_at_utc"] < parsed_timestamps["started_at_utc"]:
            raise ValueError("fixture timing timestamp order is invalid")
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, (int, float))
            or duration_ms < 0
            or duration_ms > MAX_FIXTURE_STAGE_DURATION_MS
            or (isinstance(duration_ms, float) and not math.isfinite(duration_ms))
            or not isinstance(completed, bool)
        ):
            raise ValueError("fixture timing stage value is invalid")
        safe_stages[stage_name] = {
            "duration_ms": duration_ms,
            "completed": completed,
            **timestamps,
        }

    if qa_succeeded and (
        tuple(safe_stages) != FIXTURE_TIMING_STAGES
        or any(stage["completed"] is not True for stage in safe_stages.values())
    ):
        raise ValueError("successful fixture timing is incomplete")
    safe_receipt: dict[str, Any] = {
        "schema": 1,
        "clock": "time.perf_counter",
        "stages": safe_stages,
    }
    if "setup_http" in payload:
        safe_receipt["setup_http"] = project_fixture_setup_http(payload["setup_http"])
    elif qa_succeeded:
        raise ValueError("successful fixture timing has no setup HTTP metrics")
    return safe_receipt


def project_fixture_timing_summary(
    receipt_path: Path,
    source_summary_path: Path,
    destination_path: Path,
    *,
    qa_succeeded: bool,
) -> None:
    """Build the fixed safe matrix export inside the root-private run directory."""

    timing = read_fixture_timing_projection(receipt_path, qa_succeeded=qa_succeeded)
    try:
        summary_descriptor = os.open(
            source_summary_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
        )
    except FileNotFoundError:
        payload: dict[str, Any] = {}
    else:
        try:
            summary_stat = os.fstat(summary_descriptor)
            if (
                not stat.S_ISREG(summary_stat.st_mode)
                or summary_stat.st_nlink != 1
                or summary_stat.st_uid != os.geteuid()
                or stat.S_IMODE(summary_stat.st_mode) != 0o600
                or summary_stat.st_size < 1
                or summary_stat.st_size > 64 * 1024
            ):
                raise ValueError("matrix summary identity is invalid")
            raw = bytearray()
            while len(raw) <= 64 * 1024:
                chunk = os.read(summary_descriptor, min(8192, 64 * 1024 + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            after = os.fstat(summary_descriptor)
            if (
                summary_stat.st_dev != after.st_dev
                or summary_stat.st_ino != after.st_ino
                or summary_stat.st_size != after.st_size
                or len(raw) != after.st_size
                or len(raw) > 64 * 1024
            ):
                raise ValueError("matrix summary changed while reading")
        finally:
            os.close(summary_descriptor)
        try:
            loaded = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            loaded = {}
        payload = loaded if isinstance(loaded, dict) else {}

    rows = payload.get("rows") if isinstance(payload.get("rows"), list) else []
    safe_rows = []
    for row in rows[:20]:
        if not isinstance(row, dict):
            continue
        result = row.get("result") if isinstance(row.get("result"), dict) else {}
        synthetic_users = row.get("synthetic_users")
        if (
            isinstance(synthetic_users, bool)
            or not isinstance(synthetic_users, int)
            or synthetic_users < 0
            or synthetic_users > 1_000_000_000
        ):
            synthetic_users = 0
        safe_rows.append(
            {
                "synthetic_users": synthetic_users,
                "result": {"passed": result.get("passed") is True},
            }
        )

    def safe_count(key: str) -> int:
        value = payload.get(key)
        return (
            value
            if isinstance(value, int)
            and not isinstance(value, bool)
            and 0 <= value <= 1_000_000_000
            else 0
        )

    mode = payload.get("mode")
    if not isinstance(mode, str) or mode not in {"scale", "read-mix", "write-burst"}:
        mode = "other"
    control_account_preserved = payload.get("control_account_preserved")
    if control_account_preserved is not None and type(control_account_preserved) is not bool:
        raise ValueError("control account projection value is invalid")
    safe_summary = {
        "schema": 1,
        "mode": mode,
        "control_account_preserved": control_account_preserved,
        "planned_tournaments": safe_count("planned_tournaments"),
        "completed_tournaments": safe_count("completed_tournaments"),
        "planned_users": safe_count("planned_users"),
        "completed_users": safe_count("completed_users"),
        "passed": payload.get("passed") is True,
        "rows": safe_rows,
        "external_vote_fixture": {
            "fixture_setup_timings": timing,
            **(
                {"fixture_setup_http": timing["setup_http"]}
                if "setup_http" in timing
                else {}
            ),
        },
    }
    try:
        parent_stat = os.lstat(destination_path.parent)
    except OSError as exc:
        raise ValueError("matrix export destination is unavailable") from exc
    if (
        not stat.S_ISDIR(parent_stat.st_mode)
        or stat.S_ISLNK(parent_stat.st_mode)
        or parent_stat.st_uid != os.geteuid()
        or stat.S_IMODE(parent_stat.st_mode) != 0o700
    ):
        raise ValueError("matrix export destination identity is invalid")
    atomic_write_json(destination_path, safe_summary, mode=0o600)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prepare one exact retained Ready Check fixture for an external runner.",
        allow_abbrev=False,
    )
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--origin", default=PUBLIC_ORIGIN)
    parser.add_argument("--local-origin", default=LOCAL_API_ORIGIN)
    parser.add_argument("--report-path", type=Path, required=True)
    parser.add_argument("--manifest-path", type=Path, required=True)
    parser.add_argument("--tournament-count", type=int, default=1)
    parser.add_argument("--users-per-tournament", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--http-timeout", type=float, default=30.0)
    parser.add_argument("--runner-sha")
    parser.add_argument("--source-binding-base64")
    parser.add_argument("--fixture-schedule", choices=(READ_MIX_SCHEDULE_PROFILE,))
    parser.add_argument("--private-ready", nargs=3, metavar=("RUN", "ATTEMPT", "HANDOFF"))
    parser.add_argument("--lifecycle", nargs=3, metavar=("RUN", "ATTEMPT", "HANDOFF"))
    parser.add_argument("--verify-lifecycle", action="store_true")
    return parser.parse_args()


def project_fixture_timing_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Project the fixed external fixture timing receipt into its safe summary."
    )
    parser.add_argument("receipt_path", type=Path)
    parser.add_argument("source_summary_path", type=Path)
    parser.add_argument("destination_path", type=Path)
    parser.add_argument("qa_status", type=int)
    args = parser.parse_args(argv)
    if not 0 <= args.qa_status <= 255:
        raise ValueError("external fixture QA status is invalid")
    try:
        project_fixture_timing_summary(
            args.receipt_path,
            args.source_summary_path,
            args.destination_path,
            qa_succeeded=args.qa_status == 0,
        )
    except (OSError, ValueError):
        raise SystemExit("external fixture timing projection failed") from None
    return 0


async def _seed_sessions(qa: ProductionQa, report: dict[str, Any]) -> list[dict[str, str]]:
    """Commit each whole cohort with its inventory, including the first run row."""
    now = datetime.now(UTC)
    expires = now + timedelta(days=get_settings().platform_session_ttl_days)
    users = []
    control = sys.stdin.buffer.read(256)
    lifecycle.require(0 < len(control) <= 255 and control.endswith(b"\n") and control.count(b"\n") == 1)
    control_email = control[:-1].decode("ascii").lower()
    async with session_factory()() as db:
        lifecycle.require(await db.scalar(select(func.count()).select_from(m.User)
                          .where(func.lower(m.User.email) == control_email)) == 1)
        lifecycle.require(not control_email.startswith(f"{qa.marker}-"))
        roles = list((await db.scalars(select(m.Role).where(
            m.Role.slug.in_(("authenticated_user", "player"))
        ))).all())
        lifecycle.require({role.slug for role in roles} == {"authenticated_user", "player"})
        lifecycle.require(await db.scalar(select(m.PreprodTestRun.id).where(
            m.PreprodTestRun.report_path == str(qa.report_path)
        )) is None)
        run = m.PreprodTestRun(
            marker=qa.marker, status="running", origin=PUBLIC_ORIGIN,
            requested_users=10_000, report_path=str(qa.report_path), started_at=now,
        )
        db.add(run)
        for start in range(0, 10_000, 500):
            batch = []
            for index in range(start, start + 500):
                label = f"p{index:05d}"
                uid = str(uuid4())
                batch.append(m.User(
                    id=uid, email=f"{qa.marker}-{label}@example.com",
                    display_name=qa_display_name(qa.marker, label),
                    status="active", email_verified_at=now,
                    public_tournament_credits=0, private_tournament_credits=0,
                ))
            db.add_all(batch)
            await db.flush()
            for index, user in enumerate(batch, start):
                token = new_session_token()
                qa.session_tokens_by_user_id[user.id] = token
                users.append({"id": user.id})
                db.add_all([
                    m.PlayerProfile(user_id=user.id, display_name=user.display_name,
                                    captain_team_name=f"T{index + 1:05d}"),
                    m.DeadlockProfile(
                        user_id=user.id, rank=VALID_RANKS[index % len(VALID_RANKS)],
                        subrank=6 - index % 6, playtime="1501-2000",
                        roles=list(ROLE_PATTERNS[index % len(ROLE_PATTERNS)]),
                        pool=list(HERO_PATTERNS[index % len(HERO_PATTERNS)]),
                        captain_priority="yes" if index % 500 < 128 else "neutral",
                    ),
                    m.UserSession(user_id=user.id, token_digest=session_token_digest(token),
                                  ip_address="127.0.0.1", user_agent=lifecycle.KIND, expires_at=expires),
                    *(m.UserRole(user_id=user.id, role_id=role.id) for role in roles),
                ])
            report["user_ids"] = [user["id"] for user in users]
            run.report = dict(report)
            run.created_users = len(users)
            await db.commit()
    qa.preseed_csrf_tokens(users)
    return users


async def _open_cohorts(qa: ProductionQa, users: list[dict[str, str]]) -> list[dict[str, Any]]:
    api_client = await qa.new_client(LOCAL_API_ORIGIN)

    async def create(index: int) -> dict[str, Any]:
        owner = users[index * 500]
        code = secrets.token_hex(12).upper()
        created = await qa.request_as(
            api_client, owner, "POST", "/tournaments", expected=201,
            json_payload={
                "name": lifecycle.cohort_name(qa.marker, index),
                "description": lifecycle.description(qa.marker, index),
                "visibility": "invite_only", "format_slug": "solo", "invite_code": code,
                "allowed_ranks": VALID_RANKS, "max_participants": 500, "teams_count": 64,
                "match_format": "bo3", "final_format": "bo5",
            },
        )
        slug = created["slug"]
        lifecycle.require(slug == lifecycle.cohort_name(qa.marker, index).lower())
        await qa.request_as(
            api_client, owner, "PATCH", f"/tournaments/{slug}/status",
            expected=200, json_payload={"status": "registration_open"},
        )
        return {"id": created["id"], "slug": slug, "user_count": 500,
                "organizer_user_id": owner["id"], "invite_code": code}

    try:
        # Drain even the failed cohort. A lost response must never replay a POST.
        results = await asyncio.gather(*(create(i) for i in range(20)), return_exceptions=True)
        lifecycle.require(all(isinstance(row, dict) for row in results))
        return [row for row in results if isinstance(row, dict)]
    finally:
        await api_client.aclose()


async def _lifecycle(
    args: argparse.Namespace, qa: ProductionQa, app_sha: str | None,
    source_binding: dict[str, Any] | None, binding_digest: str | None,
) -> dict[str, Any]:
    run_id, attempt, input_sha = args.lifecycle
    identity = {
        "fixture_kind": lifecycle.KIND, "external_run_id": run_id, "external_run_attempt": attempt,
        "source_git_sha": args.runner_sha, "app_target_sha": app_sha,
        "source_binding_sha256": binding_digest, "input_handoff_sha256": input_sha,
    }
    lifecycle.validate_identity(identity, str(args.report_path))
    settings = get_settings()
    validate_platform_settings(settings)
    lifecycle.require(settings.platform_environment == "production" and settings.platform_web_origin.rstrip("/") == PUBLIC_ORIGIN)
    lifecycle.require((args.tournament_count, args.users_per_tournament, args.concurrency) == (20, 500, 20))
    lifecycle.require(args.fixture_schedule is None and args.manifest_path == args.report_path.with_name("manifest.json"))
    terminal = args.verify_lifecycle
    if terminal:
        raw = args.manifest_path.read_bytes()
        manifest = json.loads(raw)
        report = json.loads(args.report_path.read_text(encoding="utf-8"))
        lifecycle.require(report["lifecycle"] == identity and report["passed"] is True)
        lifecycle.require(manifest["marker"] == report["marker"])
        lifecycle.require(hashlib.sha256(raw).hexdigest() == report["fixture_manifest_sha256"])
    else:
        report = {
            "marker": qa.marker, "origin_class": "production_origin", "mode": "write-burst",
            "report_path": str(args.report_path), "tournament_visibility": "invite_only",
            "lifecycle": identity, "tournament_ids": [], "passed": False,
        }
        atomic_write_json(args.report_path.parent.parent / "lifecycle-attempt.json",
                          {**identity, "marker": qa.marker}, mode=0o600, canonical=True)
        users = await _seed_sessions(qa, report)
        tournaments = await _open_cohorts(qa, users)
        manifest = {
            "schema": 2, "purpose": lifecycle.PURPOSE, "origin": PUBLIC_ORIGIN,
            "session_cookie_name": qa.session_cookie_name, "csrf_cookie_name": qa.csrf_cookie_name,
            "marker": qa.marker, "created_at": datetime.now(UTC).isoformat(),
            "runner_sha": args.runner_sha, "app_target_sha": app_sha,
            "source_binding": source_binding, "source_binding_sha256": binding_digest,
            "run_id": run_id, "run_attempt": attempt, "input_handoff_sha256": input_sha,
            "tournaments": tournaments,
            "users": [{
                "user_id": uid, "tournament_slug": tournaments[i // 500]["slug"],
                "session_token": qa.session_tokens_by_user_id[uid],
                "csrf_token": qa.csrf_tokens_by_user_id[uid],
            } for i, uid in enumerate(report["user_ids"])],
        }
        report["tournament_ids"] = [row["id"] for row in tournaments]
    async with session_factory()() as db:
        run = (await db.scalars(select(m.PreprodTestRun).where(
            m.PreprodTestRun.report_path == str(args.report_path)
        ).with_for_update())).one()
        lifecycle.require(run.marker == report["marker"] and run.origin == PUBLIC_ORIGIN and not run.cleanup_state)
        lifecycle.require(run.report["lifecycle"] == identity and run.report["user_ids"] == report["user_ids"])
        if terminal:
            lifecycle.require(run.report == report and run.status == "passed")
        else:
            lifecycle.require(run.status == "running" and run.report["tournament_ids"] == [])
        _, counts = await lifecycle.inspect_scope(
            db, report, stage="terminal" if terminal else "handoff",
            session_digests={user["user_id"]: session_token_digest(user["session_token"]) for user in manifest["users"]},
            codes={row["id"]: row["invite_code"] for row in manifest["tournaments"]},
        )
        if terminal:
            proof = {key: identity[key] for key in (
                "fixture_kind", "external_run_id", "external_run_attempt", "source_git_sha",
                "app_target_sha", "source_binding_sha256",
            )}
            proof.update(fixture_manifest_sha256=report["fixture_manifest_sha256"], counts=counts)
            atomic_write_json(args.report_path.with_name("terminal.json"),
                              {"schema": 1, "passed": True, "lifecycle": proof}, mode=0o600)
        else:
            atomic_write_json(args.manifest_path, manifest, mode=0o600)
            report["fixture_manifest_sha256"] = hashlib.sha256(args.manifest_path.read_bytes()).hexdigest()
            report.update(passed=True, created_users=10_000)
            run.report = report
            run.tournaments_created = 20
            run.status = "passed"
            run.finished_at = datetime.now(UTC)
            await db.commit()
            atomic_write_json(args.report_path, report, mode=0o600)
    return report


def _private_owner(metadata: os.stat_result) -> bool:
    return metadata.st_uid == metadata.st_gid == 0


def _check_private_directory(path: Path) -> os.stat_result:
    metadata = path.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700 or not _private_owner(metadata):
        raise QaFailure("Invalid private Ready Check directory")
    return metadata


class _PrivateReadyRun:
    """Keep ordered, exact recovery inventory for the unscheduled private fixture."""

    def __init__(self, qa: ProductionQa) -> None:
        self.qa = qa
        self.run_id = str(uuid4())

    async def start(self, attempt: list[str]) -> None:
        qa = self.qa
        # Match the lifecycle stdin framing. Read one extra byte to detect
        # overflow and never carry the control identity into fixture evidence.
        raw = sys.stdin.buffer.read(MAX_EMAIL_LENGTH + 2)
        if (
            not isinstance(raw, bytes) or len(raw) > MAX_EMAIL_LENGTH + 1
            or not raw.endswith(b"\n") or raw.count(b"\n") != 1
        ):
            raise QaFailure("Invalid private Ready Check control input")
        control = validate_control_email(raw[:-1].decode("ascii"))
        local = control.split("@", 1)[0]
        if (
            local.startswith(f"{qa.marker}-")
            or re.match(r"(?:preprod|qa)[0-9]{12}[0-9a-f]{4}(?:-|$)", local)
            or LIVE_MARKER_RE.fullmatch(local.rsplit("+", 1)[-1])
        ):
            raise QaFailure("Invalid private Ready Check control identity")
        run_root = qa.report_path.parent.parent
        root_identity = _check_private_directory(run_root)
        async with session_factory()() as db:
            # A disconnected client may still have a server-side COMMIT in
            # flight. Empty recovery must acquire the same transaction key.
            # Derive it from the immutable dispatcher run, independent of
            # the presence of the intent file and the synthetic row UUID.
            digest = hashlib.sha256(f"oldsparky:retained-load:{attempt[0]}".encode("ascii")).digest()
            key = int.from_bytes(digest[:8], "big", signed=True)
            if await db.scalar(select(func.pg_try_advisory_xact_lock(key))) is not True:
                raise QaFailure("Private Ready Check transaction unavailable")
            control_ids = (await db.scalars(select(m.User.id).where(
                func.lower(m.User.email) == control
            ).limit(2))).all()
            if len(control_ids) != 1:
                raise QaFailure("Private Ready Check control account is unavailable")
            if await db.scalar(select(m.PreprodTestRun.id).where(
                (m.PreprodTestRun.report_path == str(qa.report_path)) | (m.PreprodTestRun.marker == qa.marker)
            )) is not None:
                raise QaFailure("Private Ready Check run already exists")
            if not os.path.samestat(root_identity, _check_private_directory(run_root)):
                raise QaFailure("Private Ready Check run directory changed")
            intent = {
                "schema": 1, "fixture_kind": PRIVATE_READY_KIND, "external_run_id": attempt[0],
                "external_run_attempt": attempt[1], "input_handoff_sha256": attempt[2],
                "marker": qa.marker, "report_path": str(qa.report_path),
                "preprod_run_id": self.run_id, "control_user_id": str(UUID(str(control_ids[0]))),
                **{k: qa.report[k] for k in ("runner_sha", "app_target_sha", "source_binding_sha256")},
                **{k: qa.report["external_vote"][k] for k in ("tournament_count", "users_per_tournament")},
            }
            atomic_write_json(
                run_root / "private-ready-attempt.json", intent, mode=0o600, canonical=True, exclusive=True,
            )
            qa.report_path.parent.mkdir(mode=0o700)
            _check_private_directory(qa.report_path.parent)
            directory = os.open(run_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if not os.path.samestat(root_identity, os.fstat(directory)):
                    raise QaFailure("Private Ready Check run directory changed")
                os.fsync(directory)
            finally:
                os.close(directory)
            db.add(m.PreprodTestRun(
                id=self.run_id, marker=qa.marker, status="running", origin=PUBLIC_ORIGIN,
                requested_users=qa.scale_users, created_users=0, tournaments_created=0,
                report_path=str(qa.report_path), started_at=datetime.now(UTC), report=qa.report,
            ))
            await db.commit()

    def _identity(self):
        return (
            m.PreprodTestRun.id == self.run_id,
            m.PreprodTestRun.marker == self.qa.marker,
            m.PreprodTestRun.report_path == str(self.qa.report_path),
            m.PreprodTestRun.requested_users == self.qa.scale_users,
            m.PreprodTestRun.status == "running",
        )

    async def _checkpoint(self, db, users: int, tournaments: int, **changes) -> None:
        saved = await db.scalar(
            update(m.PreprodTestRun).where(
                *self._identity(),
                m.PreprodTestRun.created_users == users,
                m.PreprodTestRun.tournaments_created == tournaments,
            ).values(**changes).returning(m.PreprodTestRun.id)
        )
        if saved != self.run_id:
            raise QaFailure("Private Ready Check inventory changed")

    async def users(self, db, batch_start: int) -> None:
        # The caller commits this UPDATE with the users, roles and sessions.
        ids = list(self.qa.user_ids)
        await self._checkpoint(
            db, batch_start, 0, created_users=len(ids),
            report={**self.qa.report, "user_ids": ids, "created_users": len(ids)},
        )

    async def tournament(self, index: int, tournament_id: str) -> None:
        # Store only the changed fields over the wire. A lost POST response
        # can leave at most the next cohort absent from this ordered prefix.
        ids = [*self.qa.tournament_ids, tournament_id]
        delta = literal({"tournament_ids": ids, "invite_code_present": True}, type_=JSONB)
        async with session_factory()() as db:
            await self._checkpoint(
                db, self.qa.scale_users, index - 1, tournaments_created=index,
                report=cast(cast(m.PreprodTestRun.report, JSONB).op("||")(delta), JSON),
            )
            await db.commit()
        self.qa.report["invite_code_present"] = True

    async def check_owners(self, organizers: list[dict[str, Any]]) -> None:
        qa = self.qa
        ids = [row["id"] for row in organizers]
        if (
            len(qa.user_ids) != qa.scale_users
            or ids != qa.user_ids[::qa.write_burst_users_per_tournament]
            or len(set(ids)) != len(ids)
        ):
            raise QaFailure("Private Ready Check owners do not match their cohorts")
        async with session_factory()() as db:
            rows = await db.execute(
                select(m.User.id, m.Role.slug)
                .join(m.UserRole, m.UserRole.user_id == m.User.id)
                .join(m.Role, m.UserRole.role_id == m.Role.id)
                .where(m.User.id.in_(ids), m.User.public_tournament_credits == 0,
                       m.User.private_tournament_credits == 0)
            )
            if set(rows) != {(uid, role) for uid in ids for role in ("authenticated_user", "player")}:
                raise QaFailure("Private Ready Check owners have unexpected grants")

    async def finish(self, *, passed: bool) -> None:
        qa = self.qa
        async with session_factory()() as db:
            run = await db.scalar(select(m.PreprodTestRun).where(*self._identity()).with_for_update())
            if run is None:
                raise QaFailure("Private Ready Check inventory is unavailable")
            if passed:
                if (
                    run.created_users != qa.scale_users
                    or run.tournaments_created != qa.report["external_vote"]["tournament_count"]
                    or run.report["user_ids"] != qa.user_ids
                    or run.report["tournament_ids"] != qa.tournament_ids
                ):
                    raise QaFailure("Private Ready Check inventory is incomplete")
            else:
                # COMMIT may have succeeded even when its acknowledgement was
                # lost. Never substitute uncommitted local IDs on this path.
                qa.report = {**run.report, "passed": False, "finished_at": qa.report["finished_at"]}
            run.status = "passed" if passed else "failed"
            run.report = qa.report
            run.finished_at = datetime.now(UTC)
            await db.commit()
        atomic_write_json(qa.report_path, qa.report, mode=0o600, canonical=True)


async def prepare(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "private_ready", None) is None:
        return await _prepare(args)
    try:
        return await _prepare(args)
    except Exception:
        # Never forward a transport exception, task group or response body
        # that could include the ephemeral invite or session credentials.
        pass
    raise QaFailure("Private Ready Check fixture preparation failed")


async def _prepare(args: argparse.Namespace) -> dict[str, Any]:
    if os.geteuid() != 0:
        raise QaFailure("external production fixture preparation must run as root")
    runner_sha = getattr(args, "runner_sha", None)
    source_binding_b64 = getattr(args, "source_binding_base64", None)
    source_binding: dict[str, Any] | None = None
    source_binding_sha256: str | None = None
    app_target_sha: str | None = None
    if runner_sha is not None:
        if not isinstance(runner_sha, str) or SOURCE_SHA_RE.fullmatch(runner_sha) is None:
            raise QaFailure("external fixture runner source identity is invalid")
        app_target_sha = runner_sha
        if source_binding_b64 is not None:
            try:
                from platform_noop_source_binding import validate_active_runtime_binding_argument

                source_binding = validate_active_runtime_binding_argument(
                    source_binding_b64,
                    expected_runner_sha=runner_sha,
                )
            except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
                raise QaFailure("external fixture source binding is invalid") from exc
            app_target_sha = str(source_binding["app_target_sha"])
            canonical_binding = json.dumps(
                source_binding,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            source_binding_sha256 = hashlib.sha256(canonical_binding).hexdigest()
    elif source_binding_b64 is not None:
        raise QaFailure("external fixture source binding has no runner identity")
    if args.origin.rstrip("/") != PUBLIC_ORIGIN:
        raise QaFailure("external fixture preparation requires the canonical public origin")
    if args.local_origin.rstrip("/") != LOCAL_API_ORIGIN:
        raise QaFailure("external fixture preparation requires the loopback API origin")
    if not 1 <= args.tournament_count <= MAX_TOURNAMENTS:
        raise QaFailure("tournament-count is outside the supported bound")
    if not MIN_USERS_PER_TOURNAMENT <= args.users_per_tournament <= MAX_USERS_PER_TOURNAMENT:
        raise QaFailure("users-per-tournament is outside the supported bound")
    if not 1 <= args.concurrency <= 256:
        raise QaFailure("concurrency is outside the supported bound")
    total_users = args.tournament_count * args.users_per_tournament
    if total_users > MAX_USERS:
        raise QaFailure("external fixture exceeds the supported user bound")
    fixture_schedule = getattr(args, "fixture_schedule", None)
    attempt = getattr(args, "private_ready", None)
    private_ready = attempt is not None
    if private_ready and (
        not isinstance(attempt, list) or len(attempt) != 3 or not all(isinstance(item, str) for item in attempt)
        or attempt[1] != "1" or not re.fullmatch(r"[a-f0-9]{64}", attempt[2])
        or args.report_path.parent.parent.name != f"gha-{attempt[0]}"
        or runner_sha is None or fixture_schedule is not None
        or getattr(args, "lifecycle", None) is not None or getattr(args, "verify_lifecycle", False)
        or args.report_path.parent.parent.parent != lifecycle.ROOT
        or args.report_path.parent.resolve() != args.report_path.parent
        or not re.fullmatch(r"gha-[1-9][0-9]{0,31}", args.report_path.parent.parent.name)
        or args.report_path.parent.name != "external-vote" or args.report_path.name != "external-vote.json"
        or args.manifest_path != args.report_path.with_name("manifest.json")
        or os.path.lexists(args.report_path.parent)
        or os.path.lexists(args.report_path.parent.parent / "private-ready-attempt.json")
    ):
        raise QaFailure("Invalid private Ready Check fixture binding")
    if fixture_schedule is not None and (
        fixture_schedule != READ_MIX_SCHEDULE_PROFILE
        or args.tournament_count != MAX_TOURNAMENTS
        or args.users_per_tournament != MAX_USERS_PER_TOURNAMENT
    ):
        raise QaFailure("scheduled Ready Check fixture dimensions are invalid")

    load_env_file(args.env_file)
    os.environ["PLATFORM_RUNTIME_SERVICE"] = "qa"
    qa = ProductionQa(
        origin=args.origin,
        request_origin=args.origin,
        report_path=args.report_path,
        keep_data=True,
        http_timeout=args.http_timeout,
        mode="write-burst",
        scale_users=total_users,
        concurrency=args.concurrency,
        http_max_connections=max(100, args.concurrency),
        collect_performance=False,
        collect_http_metrics=True,
        write_burst_profile="single-ready",
        write_burst_users_per_tournament=args.users_per_tournament,
        tournament_visibility="invite_only" if private_ready else "public",
    )
    # The write-burst constructor normally sizes one single-ready fixture.
    # This preparation mode deliberately creates a multi-tournament cohort.
    qa.scale_users = total_users
    if getattr(args, "lifecycle", None):
        return await _lifecycle(args, qa, app_target_sha, source_binding, source_binding_sha256)
    if getattr(args, "verify_lifecycle", False):
        raise QaFailure("lifecycle verification requires a bound attempt")
    qa.report["requested_users"] = total_users
    qa.report["external_vote"] = {
        "tournament_count": args.tournament_count,
        "users_per_tournament": args.users_per_tournament,
        "preparation_origin": args.local_origin,
        "measurement_origin": args.origin,
    }
    private_run = _PrivateReadyRun(qa) if private_ready else None
    if private_run:
        qa.report["external_vote"].update(
            fixture_kind=PRIVATE_READY_KIND, preparation_origin=LOCAL_API_ORIGIN, measurement_origin=PUBLIC_ORIGIN,
        )
        qa.report.update(
            created_users=0, runner_sha=runner_sha, app_target_sha=app_target_sha,
            source_binding_sha256=source_binding_sha256,
        )
        await private_run.start(attempt)
    fixture_timings = FixtureStageTimings()
    fixture_timing_path = args.report_path.with_name("fixture-timing.json")
    fixture_setup_http: dict[str, Any] | None = None

    api_client = await qa.new_client(args.local_origin)
    try:
        if not private_run:
            await qa.record_preprod_run(status="running", requested_users=total_users)
        with fixture_timings.measure("bulk_user_creation"):
            if private_run:
                users = await qa.bulk_register_scale_users(private_user_checkpoint=private_run.users)
            else:
                users = await qa.bulk_register_scale_users()
        qa.preseed_csrf_tokens(users)
        qa.scenario(
            "external_vote_fixture_users_created",
            len(users) == total_users,
            {"users": len(users), "expected": total_users},
        )

        chunks = [
            users[index : index + args.users_per_tournament]
            for index in range(0, total_users, args.users_per_tournament)
        ]
        with fixture_timings.measure("permission_grants"):
            organizers = [chunk[0] for chunk in chunks]
            if private_run:
                await private_run.check_owners(organizers)
            else:
                await qa.grant_tournament_permissions(organizers, [])
        tournament_entries: list[dict[str, Any]] = []
        manifest_users: list[dict[str, str]] = []
        prepared_tournaments: list[dict[str, Any]] = []
        # This aggregate includes creation, participant joins and registration
        # close performed by prepare_ready_burst_tournament for each cohort.
        with fixture_timings.measure("tournament_api_setup"):
            for index, chunk in enumerate(chunks, start=1):
                with qa.phase("external_vote_fixture_setup"):
                    tournament = await qa.prepare_ready_burst_tournament(
                        api_client,
                        organizer=chunk[0],
                        participants=chunk,
                        label="external_ready",
                        index=index,
                        start_ready_check=False,
                        scheduled_ready_window=(fixture_schedule is not None),
                        **({"private_tournament_checkpoint": private_run.tournament} if private_run else {}),
                    )
                prepared_tournaments.append(tournament)
                slug = str(tournament["slug"])
                tournament_entries.append(
                    {
                        "id": str(tournament["id"]),
                        "slug": slug,
                        "user_count": len(chunk),
                        **(
                            {
                                "ready_check_starts_at": tournament[
                                    "ready_check_starts_at"
                                ],
                                "ready_check_ends_at": tournament[
                                    "ready_check_ends_at"
                                ],
                            }
                            if fixture_schedule is not None
                            else {}
                        ),
                    }
                )
                for user in chunk:
                    user_id = str(user["id"])
                    manifest_users.append(
                        {
                            "user_id": user_id,
                            "tournament_slug": slug,
                            "session_token": qa.session_tokens_by_user_id[user_id],
                            "csrf_token": qa.csrf_tokens_by_user_id[user_id],
                        }
                    )
        fixture_setup_http = summarize_fixture_setup_http(qa)

        # Manual windows are started only after the complete fixture exists.
        # The read-mix capacity profile instead uses the public scheduled
        # workflow and waits for the normal automation worker to materialize
        # every active round.
        with fixture_timings.measure("ready_check_starts"):
            if fixture_schedule is None:
                for tournament in prepared_tournaments:
                    with qa.phase("external_vote_fixture_start"):
                        await qa.request_as(
                            api_client,
                            tournament["organizer"],
                            "POST",
                            f"/tournaments/{tournament['slug']}/deadlock/ready-check/start",
                            expected=201,
                        )
            else:
                deadline = time.monotonic() + READY_WORKER_WAIT_SECONDS
                active_count = 0
                while True:
                    active_count = 0

                    async def check_active_round(tournament: dict[str, Any]) -> None:
                        nonlocal active_count
                        with qa.phase("external_vote_fixture_scheduled_ready_check_poll"):
                            state = await qa.request_as(
                                api_client,
                                tournament["organizer"],
                                "GET",
                                f"/tournaments/{tournament['slug']}/deadlock/ready-check",
                                expected=200,
                            )
                        active_round = (
                            state.get("active_round") if isinstance(state, dict) else None
                        )
                        if isinstance(active_round, dict) and active_round.get("status") == "active":
                            active_count += 1

                    await qa.bounded_each(prepared_tournaments, check_active_round)
                    if active_count == len(prepared_tournaments):
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise QaFailure(
                            "scheduled Ready Checks did not become active within the bounded worker wait"
                        )
                    await asyncio.sleep(min(READY_WORKER_POLL_SECONDS, remaining))
                now = datetime.now(UTC)
                scheduled_deadlines = [
                    datetime.fromisoformat(
                        str(tournament["ready_check_ends_at"]).replace("Z", "+00:00")
                    ).astimezone(UTC)
                    for tournament in tournament_entries
                ]
                minimum_remaining_seconds = min(
                    (deadline_at - now).total_seconds()
                    for deadline_at in scheduled_deadlines
                )
                if minimum_remaining_seconds <= 3_900:
                    raise QaFailure(
                        "scheduled Ready Checks do not leave the read-ramp runtime and startup margin"
                    )
                qa.report["external_vote"]["scheduled_ready_state"] = {
                    "expected_active_rounds": len(prepared_tournaments),
                    "active_rounds": active_count,
                    "minimum_remaining_seconds": round(minimum_remaining_seconds, 3),
                    "required_remaining_seconds": 3_900,
                    "passed": True,
                }

        with fixture_timings.measure("fixture_finalization"):
            qa.report["tournament_ids"] = list(qa.tournament_ids)
            qa.report["external_vote"]["manifest_user_count"] = len(manifest_users)
            qa.scenario(
                "external_vote_fixture_ready_rounds_created",
                len(tournament_entries) == args.tournament_count
                and len(manifest_users) == total_users,
                {
                    "tournaments": len(tournament_entries),
                    "users": len(manifest_users),
                },
            )

            manifest_payload: dict[str, Any] = {
                "schema": 1 if runner_sha is None else 2,
                "purpose": "external_ready_vote",
                "origin": PUBLIC_ORIGIN,
                "session_cookie_name": qa.session_cookie_name,
                "csrf_cookie_name": qa.csrf_cookie_name,
                "marker": qa.marker,
                "created_at": datetime.now(UTC).isoformat(),
                "tournaments": tournament_entries,
                "users": manifest_users,
            }
            if fixture_schedule is not None:
                manifest_payload["fixture_schedule"] = fixture_schedule
            if runner_sha is not None:
                manifest_payload.update(
                    {
                        "runner_sha": runner_sha,
                        "app_target_sha": app_target_sha,
                        "source_binding": source_binding,
                        "source_binding_sha256": source_binding_sha256,
                    }
                )
                qa.report["runner_sha"] = runner_sha
                qa.report["app_target_sha"] = app_target_sha
                qa.report["source_binding_sha256"] = source_binding_sha256
            atomic_write_json(
                args.manifest_path,
                manifest_payload,
                mode=0o600,
            )
            qa.report["finished_at"] = datetime.now(UTC).isoformat()
            qa.report["passed"] = True
            qa.report["report_path"] = str(args.report_path)
            if private_run:
                await private_run.finish(passed=True)
            else:
                args.report_path.parent.mkdir(parents=True, exist_ok=True)
                args.report_path.write_text(
                    json.dumps(qa.report, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                await qa.record_preprod_run(
                    status="passed",
                    requested_users=total_users,
                    created_users=len(users),
                    tournaments_created=len(tournament_entries),
                    finished_at=datetime.now(UTC),
                )
        write_fixture_timing_receipt(
            fixture_timing_path,
            fixture_timings,
            setup_http=fixture_setup_http,
        )
        return qa.report
    except Exception:
        qa.report["finished_at"] = datetime.now(UTC).isoformat()
        qa.report["passed"] = False
        qa.report["report_path"] = str(args.report_path)
        if private_run:
            await private_run.finish(passed=False)
        else:
            args.report_path.parent.mkdir(parents=True, exist_ok=True)
            args.report_path.write_text(
                json.dumps(qa.report, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            try:
                await qa.record_preprod_run(status="failed", finished_at=datetime.now(UTC))
            except Exception:
                pass
        write_fixture_timing_receipt(
            fixture_timing_path,
            fixture_timings,
            setup_http=fixture_setup_http,
        )
        raise
    finally:
        await api_client.aclose()


async def async_main() -> int:
    args = parse_args()
    report = await prepare(args)
    print(
        json.dumps(
            {
                "mode": "external-vote-prepare",
                "passed": report.get("passed"),
                "marker": report.get("marker"),
                "users": report.get("created_users"),
                "tournaments": len(report.get("tournament_ids") or []),
            },
            ensure_ascii=False,
        )
    )
    return 0


async def main() -> int:
    try:
        return await async_main()
    finally:
        await dispose_engine()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--project-fixture-timing"]:
        raise SystemExit(project_fixture_timing_main(sys.argv[2:]))
    raise SystemExit(asyncio.run(main()))
