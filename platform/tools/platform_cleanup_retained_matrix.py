#!/usr/bin/env python3
"""Delete exactly one retained production load-matrix run.

The input manifest is the matrix summary and its detailed reports. No query
selects all historical QA rows: every marker, report path, synthetic email,
and tournament description must match the selected GitHub run before a delete
is allowed.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any
from uuid import UUID

from sqlalchemy import String, any_, bindparam, delete, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY

PLATFORM_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from python_packages.platform_infra.config import get_settings, validate_platform_settings
from python_packages.platform_infra import retained_tournament_lifecycle as lifecycle
from python_packages.platform_infra import models as m
from python_packages.platform_infra.db import dispose_engine, session_factory
from python_packages.platform_infra.media.hard_delete import purge_deleted_media_metadata
from python_packages.platform_infra.redis import dispose_redis_clients, redis_client
from apps.platform_api.app.services.tournament_read_models import read_model_key
from python_packages.platform_infra.models import (
    AuditLog,
    PlayerTournamentCommitment,
    PreprodTestRun,
    Tournament,
    TournamentParticipant,
    User,
    UserSession,
)
from platform_workflow_input_guard import validate_control_email, WorkflowInputError
_HELPER_PATH = Path(__file__).resolve().with_name("platform_cleanup_live_user_qa.py")
_HELPER_SPEC = importlib.util.spec_from_file_location(
    "platform_cleanup_live_user_qa_retained_helpers", _HELPER_PATH
)
if _HELPER_SPEC is None or _HELPER_SPEC.loader is None:
    raise RuntimeError("live-QA cleanup helper module is unavailable")
_HELPER_MODULE = importlib.util.module_from_spec(_HELPER_SPEC)
sys.modules[_HELPER_SPEC.name] = _HELPER_MODULE
_HELPER_SPEC.loader.exec_module(_HELPER_MODULE)
_audit_subject_ids_for_scope = _HELPER_MODULE._audit_subject_ids_for_scope
_audit_scope_chunks = _HELPER_MODULE._audit_scope_chunks
_validate_audit_scope = _HELPER_MODULE._validate_audit_scope
_validate_tournament_graph_boundary = _HELPER_MODULE._validate_tournament_graph_boundary


CONFIRMATION = "DELETE-PRODUCTION-RETAINED-LOAD"
EXPECTED_ORIGIN = "https://old-sparky.com"
MAX_MATRIX_ROWS = 20
PRIVATE_READY_KIND = "external_ready_private_v1"
MARKER_PATTERN = re.compile(r"^preprod[0-9]{12}[0-9a-f]{4}$")
EMAIL_PATTERN = re.compile(
    r"^(?P<marker>preprod[0-9]{12}[0-9a-f]{4})-[a-z0-9-]+@example\.com$"
)
WRITE_BURST_TOURNAMENT_DESCRIPTION_PATTERN = re.compile(
    r"^Write burst profile (?P<marker>preprod[0-9]{12}[0-9a-f]{4}) "
    r"(?P<category>[a-z0-9_-]+)\.$"
)
READ_MODEL_KINDS = ("teams", "workspace_detail", "bracket_summary", "bracket_full")
CLEANUP_RESULT_KEYS = frozenset(
    {
        "ok",
        "markers",
        "users_deleted",
        "tournaments_deleted",
        "control_account_preserved",
        "remaining_users",
        "remaining_tournaments",
        "remaining_sessions",
        "remaining_audit_logs",
        "read_models",
    }
)
READ_MODEL_RESULT_KEYS = frozenset(
    {"keys_expected", "keys_deleted", "keys_remaining"}
)


def validate_cleanup_completion_result(result: object) -> None:
    """Require the closed post-commit proof before emitting completion evidence."""

    if not isinstance(result, dict):
        raise RuntimeError("retained cleanup result is incomplete")
    result_keys = set(result)
    already_cleaned = result.get("already_cleaned")
    never_started = result.get("never_started")
    expected_keys = CLEANUP_RESULT_KEYS
    if "already_cleaned" in result:
        if already_cleaned is not True:
            raise RuntimeError("retained cleanup result is incomplete")
        expected_keys = CLEANUP_RESULT_KEYS | {"already_cleaned"}
    if "never_started" in result:
        if never_started is not True or "already_cleaned" in result:
            raise RuntimeError("retained cleanup result is incomplete")
        expected_keys = CLEANUP_RESULT_KEYS | {
            "never_started", "load_run_id", "load_run_attempt", "load_source_sha"
        }
    if result_keys != expected_keys:
        raise RuntimeError("retained cleanup result is incomplete")
    if result.get("ok") is not True or result.get("control_account_preserved") is not True:
        raise RuntimeError("retained cleanup result is incomplete")
    marker_count = result.get("markers")
    if (
        type(marker_count) is not int
        or (marker_count != 0 if never_started is True else marker_count < 1)
    ):
        raise RuntimeError("retained cleanup result is incomplete")
    if never_started is True and (
        not isinstance(result.get("load_run_id"), str)
        or re.fullmatch(r"[1-9][0-9]{0,31}", result["load_run_id"]) is None
        or not isinstance(result.get("load_run_attempt"), str)
        or re.fullmatch(r"[1-9][0-9]{0,31}", result["load_run_attempt"]) is None
        or not isinstance(result.get("load_source_sha"), str)
        or re.fullmatch(r"[0-9a-f]{40}", result["load_source_sha"]) is None
    ):
        raise RuntimeError("retained cleanup result is incomplete")
    for key in ("users_deleted", "tournaments_deleted"):
        value = result.get(key)
        if (
            type(value) is not int
            or value < 0
            or (never_started is True and value != 0)
        ):
            raise RuntimeError("retained cleanup result is incomplete")
    if never_started is True or already_cleaned is True:
        if result["users_deleted"] != 0 or result["tournaments_deleted"] != 0:
            raise RuntimeError("retained cleanup result is incomplete")
    elif result["users_deleted"] < 1:
        raise RuntimeError("retained cleanup result is incomplete")
    for key in (
        "remaining_users",
        "remaining_tournaments",
        "remaining_sessions",
        "remaining_audit_logs",
    ):
        if type(result.get(key)) is not int or result[key] != 0:
            raise RuntimeError("retained cleanup result is incomplete")
    read_models = result.get("read_models")
    if not isinstance(read_models, dict) or set(read_models) != READ_MODEL_RESULT_KEYS:
        raise RuntimeError("retained cleanup result is incomplete")
    for key in READ_MODEL_RESULT_KEYS:
        value = read_models.get(key)
        if type(value) is not int or value < 0:
            raise RuntimeError("retained cleanup result is incomplete")
    if (
        read_models["keys_remaining"] != 0
        or read_models["keys_deleted"] > read_models["keys_expected"]
        or (never_started is True and any(read_models.values()))
    ):
        raise RuntimeError("retained cleanup result is incomplete")


def emit_cleanup_completion_result(result: dict[str, Any]) -> None:
    """Print the ordinary result and one fixed success marker after validation."""

    validate_cleanup_completion_result(result)
    print(json.dumps(result, ensure_ascii=False))
    print('{"status":"completed"}')


def _tournament_description_matches(
    description: object,
    *,
    marker: str,
    mode: str,
) -> bool:
    description_text = str(description or "")
    if mode in {"scale", "read-mix"}:
        return description_text == f"Large preprod QA tournament {marker}."
    patterns = (WRITE_BURST_TOURNAMENT_DESCRIPTION_PATTERN,)
    for pattern in patterns:
        match = pattern.fullmatch(description_text)
        if match is not None and match.group("marker") == marker:
            return True
    return False


def _regular_root_file(
    path: Path,
    *,
    root: Path,
    repair_permissions: bool = False,
) -> Path:
    if not path.is_absolute():
        raise ValueError("manifest paths must be absolute")
    root_resolved = root.resolve(strict=True)
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("manifest path escapes the selected run root") from exc
    resolved = path.resolve(strict=True)
    metadata = path.lstat()
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ValueError("manifest files must be root-owned regular 0600 files")
    if metadata.st_uid != 0 or stat.S_IMODE(metadata.st_mode) != 0o600:
        if not repair_permissions or os.geteuid() != 0:
            raise ValueError("manifest files must be root-owned regular 0600 files")
        try:
            os.chown(path, 0, 0)
            os.chmod(path, 0o600)
        except OSError as exc:
            raise ValueError("manifest files must be root-owned regular 0600 files") from exc
        metadata = path.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o600
        ):
            raise ValueError("manifest files must be root-owned regular 0600 files")
    return resolved


def _uuid_list(value: object, *, field: str, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list) or (not allow_empty and not value):
        raise ValueError(f"{field} must be a JSON list")
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError(f"{field} must contain UUID strings")
        try:
            normalized = str(UUID(raw))
        except ValueError as exc:
            raise ValueError(f"{field} must contain canonical UUID strings") from exc
        if raw != normalized:
            raise ValueError(f"{field} must contain canonical UUID strings")
        result.append(raw)
    if len(result) != len(set(result)):
        raise ValueError(f"{field} must not contain duplicate IDs")
    return result


def _require_private(condition: bool) -> None:
    if not condition:
        raise RuntimeError("private Ready fixture identity or cleanup proof is inconsistent")


def private_ready_identity(report: dict[str, Any]) -> dict[str, Any] | None:
    """Only an explicitly bound private external-vote report can select this scope."""
    meta = report.get("external_vote")
    path = str(report.get("report_path") or "")
    if not isinstance(meta, dict) or "fixture_kind" not in meta:
        if "lifecycle" not in report and report.get("tournament_visibility") == "invite_only":
            _require_private("external_vote" not in report and not path.endswith("/external-vote/external-vote.json"))
        return None
    expected = {"fixture_kind", "tournament_count", "users_per_tournament", "preparation_origin", "measurement_origin"}
    _require_private(
        meta["fixture_kind"] == PRIVATE_READY_KIND and "lifecycle" not in report
        and set(meta) in (expected, expected | {"manifest_user_count"})
        and meta.get("preparation_origin") == "http://127.0.0.1:8010"
        and meta.get("measurement_origin") == EXPECTED_ORIGIN
        and report.get("origin_class") == "production_origin"
        and report.get("mode") == "write-burst" and report.get("tournament_visibility") == "invite_only"
        and MARKER_PATTERN.fullmatch(str(report.get("marker"))) is not None
        and re.fullmatch(re.escape(str(lifecycle.ROOT)) + r"/gha-[1-9][0-9]{0,31}/external-vote/external-vote\.json", path)
        is not None
    )
    count, width = meta["tournament_count"], meta["users_per_tournament"]
    created = report.get("created_users")
    _require_private(
        type(count) is int and 1 <= count <= 40 and type(width) is int and 14 <= width <= 500
        and type(report.get("requested_users")) is int and report["requested_users"] == count * width
        and type(created) is int and 0 <= created <= count * width
        and (created == count * width or created % 500 == 0)
    )
    declared = _uuid_list(report.get("tournament_ids"), field="private tournaments")
    # All private checkpoints commit the complete ordered inventory with
    # the fixture rows. A compact legacy sample is never sufficient here.
    _require_private(isinstance(report.get("user_ids"), list))
    _require_private(len(_uuid_list(report["user_ids"], field="private users")) == created)
    _require_private(len(declared) <= count and (not declared or created == count * width))
    if "manifest_user_count" in meta or report.get("passed") is True:
        _require_private(
            type(meta.get("manifest_user_count")) is int
            and meta["manifest_user_count"] == count * width and len(declared) == count
        )
    runner, app = report.get("runner_sha"), report.get("app_target_sha")
    digest = report.get("source_binding_sha256")
    _require_private(
        all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) for value in (runner, app))
        and "source_binding_sha256" in report and (
            digest is None if runner == app else isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
        )
    )
    return {
        "tournament_count": count, "users_per_tournament": width, "created_users": created,
        "runner_sha": runner, "app_target_sha": app, "source_binding_sha256": digest,
    }


def _ordered_private_users(rows: list[Any], marker: str, count: int) -> list[str]:
    by_email = {row.email: str(row.id) for row in rows}
    _require_private(len(rows) == len(by_email) == count)
    labels = ("organizer" if index == 0 else f"p{index:05d}" for index in range(count))
    return _uuid_list([by_email.get(f"{marker}-{label}@example.com") for label in labels], field="private users")


def validate_private_inventory(run: Any, identity: dict[str, Any], users: list[str]) -> None:
    stored = run.report
    _require_private(
        private_ready_identity(stored) == identity
        and stored["marker"] == run.marker and stored["report_path"] == run.report_path
        and run.origin == EXPECTED_ORIGIN
        and type(run.requested_users) is int and run.requested_users == stored["requested_users"]
        and type(run.created_users) is int and run.created_users == identity["created_users"] == len(users)
        and type(run.tournaments_created) is int and run.tournaments_created == len(stored["tournament_ids"])
        and stored["user_ids"] == users
    )


MAX_CONTROL_EMAIL_STDIN_BYTES = 255


def add_control_email_argument(parser: argparse.ArgumentParser) -> None:
    """Add mutually exclusive legacy argv and private stdin identity options."""

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--control-email")
    group.add_argument(
        "--control-email-stdin",
        action="store_true",
        help="read one bounded ASCII control email line from stdin",
    )


def resolve_control_email(args: argparse.Namespace, *, stdin: Any = None) -> str:
    """Validate and canonicalize control identity before cleanup side effects."""

    if getattr(args, "control_email_stdin", False):
        stream = stdin if stdin is not None else sys.stdin.buffer
        raw = stream.read(MAX_CONTROL_EMAIL_STDIN_BYTES + 1)
        if not isinstance(raw, bytes) or len(raw) > MAX_CONTROL_EMAIL_STDIN_BYTES:
            raise RuntimeError("control email input is invalid")
        if raw.endswith(b"\n"):
            raw = raw[:-1]
        if b"\n" in raw or b"\r" in raw:
            raise RuntimeError("control email input is invalid")
        try:
            value = raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise RuntimeError("control email input is invalid") from exc
    else:
        value = getattr(args, "control_email", None)
    try:
        return validate_control_email(value)
    except WorkflowInputError as exc:
        raise RuntimeError("control email input is invalid") from exc


def _is_canonical_matrix_origin(report: dict[str, Any], *, mode: str) -> bool:
    """Accept only reports produced through the canonical public origin."""
    if report.get("origin_class") == "production_origin":
        return True
    origin = str(report.get("origin") or "").rstrip("/")
    return origin == EXPECTED_ORIGIN


def load_matrix_manifest(
    summary_path: Path,
    *,
    run_root: Path,
    expected_control_email: str,
    repair_permissions: bool = False,
) -> dict[str, Any]:
    summary_path = _regular_root_file(
        summary_path,
        root=run_root,
        repair_permissions=repair_permissions,
    )
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("matrix summary must contain valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("matrix summary must be a JSON object")
    rows = payload.get("rows")
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_MATRIX_ROWS:
        raise ValueError("matrix summary must contain one to twenty rows")
    # New summaries carry only the preservation boolean.  Accept the legacy
    # address field for one-way compatibility, but never copy it into the
    # returned manifest/result (the cleanup input remains transient).
    legacy_control_email = str(payload.get("control_email") or "").strip().lower()
    if legacy_control_email and legacy_control_email != expected_control_email.strip().lower():
        raise ValueError("matrix control account does not match the cleanup input")
    mode = str(payload.get("mode") or "scale")
    if mode not in {"scale", "read-mix", "write-burst"}:
        raise ValueError("matrix mode is not supported")
    if mode in {"read-mix", "write-burst"} and len(rows) != 1:
        raise ValueError(f"{mode} manifest must contain exactly one row")

    markers: set[str] = set()
    user_ids: set[str] = set()
    tournament_ids: set[str] = set()
    manifests: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("matrix rows must be JSON objects")
        result = row.get("result")
        if not isinstance(result, dict):
            raise ValueError("matrix row result is missing")
        marker = str(result.get("marker") or "")
        if not MARKER_PATTERN.fullmatch(marker) or marker in markers:
            raise ValueError("matrix row has an invalid or duplicate marker")
        report_raw = result.get("report_path") or row.get("report_path")
        if not isinstance(report_raw, str):
            raise ValueError("matrix row report path is missing")
        report_path = _regular_root_file(
            Path(report_raw),
            root=run_root,
            repair_permissions=repair_permissions,
        )
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("matrix detail report must contain valid JSON") from exc
        if not isinstance(report, dict):
            raise ValueError("matrix detail report must be a JSON object")
        if report.get("marker") != marker or report.get("report_path") != str(report_path):
            raise ValueError("matrix report identity does not match its summary row")
        if report.get("mode") != mode or not _is_canonical_matrix_origin(report, mode=mode):
            raise ValueError("matrix report is not a canonical production retained-load report")
        row_users = _uuid_list(
            report.get("user_ids"), field=f"{marker}.user_ids", allow_empty=True
        )
        row_tournaments = _uuid_list(
            report.get("tournament_ids"),
            field=f"{marker}.tournament_ids",
            allow_empty=True,
        )
        if "lifecycle" in report:
            lifecycle.inventory(report)
            lifecycle.require(len(rows) == 1 and run_root == report_path.parent.parent)
        private = private_ready_identity(report)
        if private is not None:
            _require_private(
                len(rows) == 1 and run_root == report_path.parent.parent
                and len(row_users) == private["created_users"]
                and type(row.get("synthetic_users")) is int
                and type(payload.get("completed_tournaments")) is int
            )
        if mode in {"scale", "read-mix"} and len(row_tournaments) > 1:
            raise ValueError("a matrix row may own at most one tournament")
        max_tournaments = (
            64 if mode == "write-burst" else 1 if mode == "read-mix" else MAX_MATRIX_ROWS
        )
        if mode == "write-burst" and not 0 <= len(row_tournaments) <= max_tournaments:
            raise ValueError(f"{mode} manifest has an invalid tournament count")
        if int(row.get("synthetic_users", len(row_users))) != len(row_users):
            raise ValueError("matrix synthetic user count does not match its report")
        if markers.intersection({marker}) or user_ids.intersection(row_users) or tournament_ids.intersection(row_tournaments):
            raise ValueError("matrix reports must not share fixture identity")
        markers.add(marker)
        user_ids.update(row_users)
        tournament_ids.update(row_tournaments)
        manifests.append(
            {
                "marker": marker,
                "report_path": str(report_path),
                "user_ids": row_users,
                "tournament_ids": row_tournaments,
                "visibility": report.get("tournament_visibility"),
                **({"private_ready": private} if private is not None else {}),
                **({"lifecycle": report["lifecycle"]} if "lifecycle" in report else {}),
                "request_origin": str(report.get("request_origin") or "").rstrip("/"),
            }
        )
    if not user_ids and "private_ready" not in manifests[0]:
        raise ValueError("matrix manifest contains no synthetic users")
    expected_completed_tournaments = (
        len(rows)
        if mode == "scale"
        else sum(len(row["tournament_ids"]) for row in manifests)
    )
    if payload.get("completed_tournaments") != expected_completed_tournaments:
        raise ValueError("matrix completed tournament count does not match its rows")
    # The exact control address is an in-memory cleanup capability, not part
    # of a serializable manifest/result.  Keep it under a private key so a
    # caller cannot accidentally publish the address as evidence.
    return {
        "_control_email": expected_control_email.strip().lower(),
        "mode": mode,
        "markers": markers,
        "user_ids": user_ids,
        "tournament_ids": tournament_ids,
        "rows": manifests,
        "summary_path": str(summary_path),
    }


async def _count_ids(db_session, model: Any, ids: set[str]) -> int:
    if not ids:
        return 0
    return int(
        await db_session.scalar(
            select(func.count()).select_from(model).where(model.id.in_(ids))
        )
        or 0
    )


def _private_name(marker: str, index: int) -> str:
    return f"WB{index:02d}-{marker[-10:]}-exter"


def _private_inventory(row: dict[str, Any], owned: dict[str, str]) -> list[str]:
    """Validate locked or committed identity, including a single lost POST response."""
    meta = row["private_ready"]
    declared = row["tournament_ids"]
    count, width = meta["tournament_count"], meta["users_per_tournament"]
    _require_private(
        isinstance(owned, dict) and len(declared) <= len(owned) <= min(count, len(declared) + 1)
        and (not owned or len(row["user_ids"]) == count * width)
    )
    ids = _uuid_list(list(owned), field="private owned")
    by_base = {_private_name(row["marker"], i).lower(): i for i in range(1, len(ids) + 1)}
    by_index = {}
    for tid, slug in owned.items():
        _require_private(isinstance(slug, str) and len(slug) <= 140)
        base = re.sub(r"-(?:[2-9]|[1-9][0-9]+)\Z", "", slug)
        _require_private(base in by_base and by_base[base] not in by_index)
        by_index[by_base[base]] = tid
    ordered = [by_index[i] for i in range(1, len(ids) + 1)]
    _require_private(ordered[:len(declared)] == declared)
    return ordered


def _private_ownership(row: dict[str, Any], tournaments: list[Any]) -> dict[str, str]:
    owned = {t.id: t.slug for t in tournaments}
    _require_private(len(owned) == len(tournaments))
    ordered = _private_inventory(row, owned)
    width = row["private_ready"]["users_per_tournament"]
    for tournament in tournaments:
        index = ordered.index(tournament.id)
        # Unscheduled creates start closed without dates. Opening and then
        # closing registration stamps the close time. The manual Ready action
        # assigns its own ten-minute window only after all creates finish.
        close = tournament.registration_closes_at
        start, end = tournament.ready_check_starts_at, tournament.ready_check_ends_at
        _require_private(
            tournament.organizer_user_id == row["user_ids"][index * width]
            and tournament.name == _private_name(row["marker"], index + 1)
            and tournament.description == f"Write burst profile {row['marker']} external_ready."
            and tournament.visibility == "invite_only" and tournament.format_slug == "solo"
            and tournament.max_participants == width and tournament.teams_count == 2
            and tournament.match_format == "bo3" and tournament.final_format == "bo5"
            and not tournament.admin_test_fixture
            and tournament.registration_starts_at is None and tournament.captain_selection_starts_at is None
            and tournament.status in ("registration_open", "registration_closed")
            and (close is None or tournament.status == "registration_closed")
            and (
                (start is None and end is None)
                or (
                    close is not None and start is not None and close <= start
                    and end == start + timedelta(minutes=10)
                    and len(row["tournament_ids"]) == row["private_ready"]["tournament_count"]
                )
            )
        )
    return {tid: owned[tid] for tid in ordered}


async def _inspect_private_scope(db: Any, row: dict[str, Any]) -> dict[str, str]:
    """Lock all candidate parents, then users, before authorizing any cleanup."""
    ids, marker = row["user_ids"], row["marker"]
    scoped = any_(bindparam(None, ids, type_=ARRAY(String)))
    candidate = or_(
        Tournament.id.in_(row["tournament_ids"]), Tournament.organizer_user_id == scoped,
        Tournament.description.like(f"Write burst profile {marker} %"),
    )
    await db.scalars(select(Tournament.id).where(candidate).order_by(Tournament.id).with_for_update())
    users = (await db.execute(select(
        User.id, User.email, User.status, User.tournament_banned_at,
        User.public_tournament_credits, User.private_tournament_credits,
    ).where(or_(User.id == scoped, func.lower(User.email).like(f"{marker}-%@example.com")))
        .order_by(User.id).with_for_update())).all()
    _require_private(_ordered_private_users(users, marker, len(ids)) == ids)
    _require_private(all(
        user.status == "active" and user.tournament_banned_at is None
        and user.public_tournament_credits == user.private_tournament_credits == 0
        for user in users
    ))
    # Keep tournament-before-user lock order. A lost POST can commit while
    # waiting for its organizer. Re-read under the organizer locks, which
    # also block any new FK reference from a later create.
    tournaments = (await db.scalars(select(Tournament).where(candidate)
                                    .order_by(Tournament.id).with_for_update())).all()
    owned = _private_ownership(row, tournaments)
    width = row["private_ready"]["users_per_tournament"]
    cohorts = {tid: set(ids[n * width:(n + 1) * width]) for n, tid in enumerate(owned)}
    owners = {t.id: t.organizer_user_id for t in tournaments}
    roles = await db.scalars(select(m.Role.slug).join(m.UserRole, m.UserRole.role_id == m.Role.id)
                             .where(m.UserRole.user_id == scoped))
    _require_private(all(role in ("authenticated_user", "player") for role in roles))
    sessions = await db.execute(select(UserSession.id, UserSession.user_agent)
                                .where(UserSession.user_id == scoped).order_by(UserSession.id).with_for_update())
    _require_private(all(s.user_agent == "platform-production-qa-scale" for s in sessions))
    for flow in (m.SteamAuthFlow, m.GoogleAuthFlow):
        sessions = select(UserSession.id).where(UserSession.user_id == scoped)
        _require_private(await db.scalar(select(flow.id).where(or_(
            flow.user_id == scoped, flow.session_id.in_(sessions),
        )).limit(1)) is None)
    # This fixture ends at Ready Check. Later workflow objects or a link
    # outside the exact cohort are never a permissible cascade.
    for link in (
        m.TournamentDeadlockCaptainEntry.user_id, m.AdminTournamentTestPlayer.user_id,
        User.tournament_banned_by_user_id, m.ExternalIdentity.user_id, m.SteamEmailLinkIntent.user_id,
        m.PasswordResetToken.user_id, m.EmailVerificationToken.user_id,
    ):
        _require_private(await db.scalar(select(link).where(link == scoped).limit(1)) is None)
    for model, fields in (
        (m.TournamentMatch, ("reported_by_user_id",)),
        (m.TournamentTeam, ("captain_user_id",)),
        (m.TournamentTeamMember, ("user_id",)),
        (PlayerTournamentCommitment, ("user_id",)),
        (m.TournamentDeadlockCaptainRound, ("initiated_by_user_id",)),
        (m.TournamentDeadlockAssignmentRun, ("created_by_user_id", "published_by_user_id", "locked_by_user_id")),
        (m.AdminTournamentTestFixture, ("creator_user_id",)),
        (m.MediaAsset, ("owner_user_id",)),
    ):
        _require_private(await db.scalar(select(model.id).where(or_(
            model.tournament_id.in_(owned), *(getattr(model, field) == scoped for field in fields),
        )).limit(1)) is None)
    invite = m.TournamentInvite
    invites = (await db.execute(select(
        invite.tournament_id, invite.created_by_user_id, invite.last_claimed_by_user_id,
        invite.max_uses, invite.use_count, invite.revoked_at, invite.expires_at, invite.note,
    ).where(or_(invite.tournament_id.in_(owned), invite.created_by_user_id == scoped,
                invite.last_claimed_by_user_id == scoped)).order_by(invite.id).with_for_update())).all()
    _require_private(len(invites) == len(owned) and {i.tournament_id for i in invites} == set(owned))
    for item in invites:
        _require_private(
            item.created_by_user_id == owners[item.tournament_id] and item.last_claimed_by_user_id is None
            and item.max_uses == width and item.use_count == 0 and item.revoked_at is None
            and item.expires_at is None and item.note == "Automatic invite code"
        )
    participant = TournamentParticipant
    joins = await db.execute(select(participant.tournament_id, participant.user_id, participant.moderated_by_user_id)
                             .where(or_(participant.tournament_id.in_(owned), participant.user_id == scoped,
                                        participant.moderated_by_user_id == scoped))
                             .order_by(participant.id).with_for_update())
    for join in joins:
        _require_private(join.user_id in cohorts.get(join.tournament_id, ()) and join.moderated_by_user_id is None)
    slot = m.TournamentParticipantSlot
    cross = select(slot.id).join(participant, participant.id == slot.participant_id).where(
        or_(slot.tournament_id.in_(owned), participant.tournament_id.in_(owned)),
        slot.tournament_id != participant.tournament_id,
    )
    _require_private(await db.scalar(cross.limit(1)) is None)
    ready = m.TournamentDeadlockReadyRound
    rounds = await db.execute(select(ready.tournament_id, ready.initiated_by_user_id, ready.eligible_user_ids)
                              .where(or_(ready.tournament_id.in_(owned), ready.initiated_by_user_id == scoped))
                              .order_by(ready.id).with_for_update())
    for item in rounds:
        _require_private(
            item.tournament_id in owned and item.initiated_by_user_id == owners[item.tournament_id]
            and set(item.eligible_user_ids) <= cohorts[item.tournament_id]
        )
    vote = m.TournamentDeadlockReadyVote
    votes = await db.execute(select(ready.tournament_id, vote.user_id).join(ready, ready.id == vote.round_id)
                             .where(or_(ready.tournament_id.in_(owned), vote.user_id == scoped)))
    _require_private(all(v.user_id in cohorts.get(v.tournament_id, ()) for v in votes))
    return owned


def _lifecycle_keys(user_ids: set[str], marker: str, owned: dict[str, int]) -> list[str]:
    return _account_and_slug_keys(user_ids, [
        lifecycle.cohort_name(marker, index).lower() for index in sorted(owned.values())
    ])


def _account_and_slug_keys(user_ids: set[str], slugs: list[str]) -> list[str]:
    from apps.platform_api.app.services.profile_read_models import profile_read_model_key
    from apps.platform_api.app.services.tournament_profile_access import (
        profile_access_key, profile_roster_key, profile_viewers_key,
    )
    from apps.platform_api.app.services.user_account_read_models import user_account_read_model_key

    keys = [key(uid) for uid in sorted(user_ids) for key in (profile_read_model_key, user_account_read_model_key)]
    for slug in slugs:
        keys.extend([profile_access_key(slug), profile_roster_key(slug), profile_viewers_key(slug)])
    lifecycle.require(len(keys) == 2 * len(user_ids) + 3 * len(slugs))
    return keys


async def _verify_lifecycle_deletion(db: Any, marker: str, owned: dict[str, int], users: set[str]) -> None:
    # A retry after a committed deletion must not clear the cache of a later
    # tournament that happens to have acquired the same unique slug.
    slugs = [lifecycle.cohort_name(marker, value).lower() for value in owned.values()]
    for query in (
        select(Tournament.id).where(Tournament.slug.in_(slugs)),
        select(UserSession.id).where(UserSession.user_id.in_(users)),
        select(TournamentParticipant.id).where(TournamentParticipant.tournament_id.in_(owned)),
        select(PlayerTournamentCommitment.id).where(PlayerTournamentCommitment.tournament_id.in_(owned)),
        select(AuditLog.id).where(AuditLog.actor_user_id.in_(users)),
    ):
        lifecycle.require(await db.scalar(query.limit(1)) is None)


async def _delete_and_verify_read_models(
    tournament_ids: set[str], extra_keys: list[str] | None = None, *, verify_only: bool = False,
) -> dict[str, int]:
    """Delete only this run's projections and fail closed if any survive.

    The ordinary application helper intentionally treats Redis as an optional
    cache and swallows outages. Retained-load cleanup has a stricter contract:
    once the exact database fixture is removed, no stale projection for that
    tournament may remain, and an unavailable Redis server must fail the
    cleanup gate instead of being reported as complete.
    """

    keys = [
        read_model_key(tournament_id, model)
        for tournament_id in sorted(tournament_ids)
        for model in READ_MODEL_KINDS
    ]
    keys.extend(extra_keys or [])
    if extra_keys:
        # Two keys per user, three per slug and four per tournament ID.
        # A full lifecycle has 20,140 distinct keys. Private Ready has
        # 2U + 7T keys (up to 40,280), including any lost POST response.
        lifecycle.require(len(set(keys)) == len(keys) == len(extra_keys) + 4 * len(tournament_ids))
    if not keys:
        return {"keys_expected": 0, "keys_deleted": 0, "keys_remaining": 0}
    client = redis_client(decode_responses=False, shared=True)
    deleted = remaining = 0
    if not verify_only:
        for offset in range(0, len(keys), 500):
            batch = keys[offset:offset + 500]
            removed = await client.delete(*batch)
            _require_private(type(removed) is int and 0 <= removed <= len(batch))
            deleted += removed
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset + 500]
        residual = await client.exists(*batch)
        _require_private(type(residual) is int and 0 <= residual <= len(batch))
        remaining += residual
    if remaining:
        raise RuntimeError(
            "retained matrix cleanup left Redis read-model projections behind"
        )
    return {
        "keys_expected": len(keys),
        "keys_deleted": deleted,
        "keys_remaining": remaining,
    }


def _bound_private_row(run: Any, row: dict[str, Any], manifest: dict[str, Any]) -> bool:
    identity = private_ready_identity(run.report)
    if identity is None:
        _require_private("private_ready" not in row and "private_ready_owned" not in (run.cleanup_state or {}))
        return False
    _require_private(
        manifest["mode"] == "write-burst" and len(manifest["rows"]) == 1
        and row.get("private_ready") == identity and row["visibility"] == "invite_only"
        and row["tournament_ids"] == run.report["tournament_ids"]
        and set(row["user_ids"]) == set(manifest["user_ids"])
        and set(row["tournament_ids"]) == set(manifest["tournament_ids"])
    )
    validate_private_inventory(run, identity, row["user_ids"])
    return True


async def _verify_private_deletion(db: Any, row: dict[str, Any], owned: dict[str, str]) -> None:
    """A missing row, reused ID or reused slug cannot authorize another Redis delete."""
    ids, marker = row["user_ids"], row["marker"]
    scoped = any_(bindparam(None, ids, type_=ARRAY(String)))
    for query in (
        select(Tournament.id).where(or_(
            Tournament.id.in_(owned), Tournament.slug.in_(list(owned.values())),
            Tournament.description.like(f"Write burst profile {marker} %"),
        )),
        select(User.id).where(or_(User.id == scoped, func.lower(User.email).like(f"{marker}-%@example.com"))),
        select(UserSession.id).where(UserSession.user_id == scoped),
        select(m.TournamentInvite.id).where(m.TournamentInvite.tournament_id.in_(owned)),
        select(TournamentParticipant.id).where(TournamentParticipant.tournament_id.in_(owned)),
        select(m.TournamentDeadlockReadyRound.id).where(m.TournamentDeadlockReadyRound.tournament_id.in_(owned)),
        select(PlayerTournamentCommitment.id).where(PlayerTournamentCommitment.tournament_id.in_(owned)),
        select(AuditLog.id).where(or_(
            AuditLog.actor_user_id == scoped, AuditLog.subject_id == scoped, AuditLog.subject_id.in_(owned),
        )),
    ):
        _require_private(await db.scalar(query.limit(1)) is None)


async def _already_cleaned_manifest_result(
    db_session: Any,
    manifest: dict[str, Any],
) -> dict[str, Any] | None:
    """Confirm that a leftover exact run root contains no live fixture data.

    A prior cleanup can commit its durable ``PreprodTestRun`` state and lose
    the final filesystem removal. In that narrow case the normal cleanup must
    still be able to remove only the exact, already-verified run root. Any
    mixed or incomplete durable state remains fail-closed.
    """

    markers = set(manifest["markers"])
    match = PreprodTestRun.marker.in_(markers)
    if "private_ready" in manifest["rows"][0]:
        match = or_(match, PreprodTestRun.report_path == manifest["rows"][0]["report_path"])
    runs = list(
        (
            await db_session.scalars(
                select(PreprodTestRun)
                .where(match).order_by(PreprodTestRun.marker).with_for_update()
            )
        ).all()
    )
    if {run.marker for run in runs} != markers:
        raise RuntimeError("database run markers do not exactly match the matrix manifest")

    cleaned_flags = [
        str(run.status or "").lower() == "cleaned" or bool(run.cleanup_state)
        for run in runs
    ]
    if not any(cleaned_flags):
        return None
    if not all(cleaned_flags):
        raise RuntimeError("database cleanup state is mixed for the matrix manifest")

    report_by_marker = {row["marker"]: row for row in manifest["rows"]}
    extra_keys = []
    verify_only = False
    tournament_ids = set(manifest["tournament_ids"])
    for run in runs:
        row = report_by_marker[run.marker]
        stored_report = dict(run.report or {})
        if (
            run.origin != EXPECTED_ORIGIN
            or run.report_path != row["report_path"]
            or stored_report.get("marker") != run.marker
            or stored_report.get("report_path") != row["report_path"]
        ):
            raise RuntimeError("database run provenance does not match the matrix report")
        cleanup_state = dict(run.cleanup_state or {})
        if _bound_private_row(run, row, manifest):
            owned = cleanup_state.get("private_ready_owned")
            tournament_ids = set(_private_inventory(row, owned))
            verify_only = True
            extra_keys = _account_and_slug_keys(set(row["user_ids"]), sorted(owned.values()))
            proof = cleanup_state.get("read_models")
            _require_private(
                stored_report["user_ids"] == row["user_ids"]
                and type(cleanup_state.get("users_deleted")) is int
                and cleanup_state["users_deleted"] == len(row["user_ids"])
                and type(cleanup_state.get("tournaments_deleted")) is int
                and cleanup_state["tournaments_deleted"] == len(tournament_ids)
                and isinstance(proof, dict) and set(proof) == READ_MODEL_RESULT_KEYS
                and all(type(value) is int for value in proof.values())
                and proof["keys_expected"] == 2 * len(row["user_ids"]) + 7 * len(owned)
                and 0 <= proof["keys_deleted"] <= proof["keys_expected"] and proof["keys_remaining"] == 0
            )
            await _verify_private_deletion(db_session, row, owned)
        elif "lifecycle" in stored_report or "lifecycle" in row:
            lifecycle.inventory(stored_report)
            owned = cleanup_state.get("lifecycle_owned")
            lifecycle.require(
                len(runs) == 1 and stored_report["lifecycle"] == row["lifecycle"]
                and stored_report["user_ids"] == row["user_ids"]
                and stored_report["tournament_ids"] == row["tournament_ids"]
                and isinstance(owned, dict) and len(owned) <= 20
                and len(set(owned.values())) == len(owned)
                and all(type(i) is int and 0 <= i < 20 for i in owned.values())
                and (not tournament_ids or set(owned) == tournament_ids)
            )
            tournament_ids = set(_uuid_list(list(owned), field="lifecycle_owned"))
            await _verify_lifecycle_deletion(db_session, run.marker, owned, set(row["user_ids"]))
            extra_keys = _lifecycle_keys(set(row["user_ids"]), run.marker, owned)
        if (
            str(run.status or "").lower() != "cleaned"
            or cleanup_state.get("ok") is not True
            or cleanup_state.get("cleaned_by")
            != "platform_cleanup_retained_matrix.py"
            or cleanup_state.get("control_account_preserved") is not True
        ):
            raise RuntimeError("database run cleanup state is not complete")
        read_models_state = cleanup_state.get("read_models")
        if (
            not isinstance(read_models_state, dict)
            or int(read_models_state.get("keys_remaining") or 0) != 0
        ):
            raise RuntimeError(
                "database cleanup state has no fail-closed Redis projection proof"
            )

    user_ids = set(manifest["user_ids"])
    remaining_users = await _count_ids(db_session, User, user_ids)
    remaining_tournaments = await _count_ids(db_session, Tournament, tournament_ids)
    control_remaining = int(
        await db_session.scalar(
            select(func.count())
            .select_from(User)
            .where(func.lower(User.email) == str(manifest["_control_email"]).lower())
        )
        or 0
    )
    if remaining_users or remaining_tournaments or control_remaining != 1:
        raise RuntimeError("database cleanup state does not match the empty fixture boundary")

    read_models = await _delete_and_verify_read_models(tournament_ids, extra_keys, verify_only=verify_only)

    result = {
        "ok": True,
        "already_cleaned": True,
        "markers": len(markers),
        "users_deleted": 0,
        "tournaments_deleted": 0,
        "control_account_preserved": True,
        "remaining_users": 0,
        "remaining_tournaments": 0,
        "remaining_sessions": 0,
        "remaining_audit_logs": 0,
        "read_models": read_models,
    }
    validate_cleanup_completion_result(result)
    return result


def _merge_recovered_marker_tournaments(
    row: dict[str, Any],
    candidate_rows: list[Any],
    *,
    user_ids: set[str],
    mode: str,
) -> set[str]:
    """Recover a create-before-timeout tournament without widening cleanup scope.

    A gateway timeout can arrive after the API has committed the tournament but
    before the load generator receives its response. In that case the durable
    report has no tournament ID. Only the exact marker description and a
    synthetic organizer from the same manifest may recover that identity.
    """
    marker = str(row["marker"])
    declared_ids = set(row["tournament_ids"])
    recovered_ids: set[str] = set()
    for candidate in candidate_rows:
        description = str(candidate.description or "")
        if not _tournament_description_matches(
            description,
            marker=marker,
            mode=mode,
        ):
            raise RuntimeError("retained-load cleanup found an invalid marker-owned tournament")
        if str(candidate.organizer_user_id) not in user_ids:
            raise RuntimeError("retained-load cleanup found a tournament owned outside the exact inventory")
        recovered_ids.add(str(candidate.id))
    max_tournaments = (
        64
        if mode == "write-burst"
        else 1
        if mode == "read-mix"
        else MAX_MATRIX_ROWS
    )
    merged_ids = declared_ids | recovered_ids
    if len(merged_ids) > max_tournaments:
        raise RuntimeError("retained-load cleanup found too many marker-owned tournaments")
    row["tournament_ids"] = sorted(merged_ids)
    return recovered_ids - declared_ids


async def cleanup_manifest(
    manifest: dict[str, Any],
    *,
    recovered_user_ids: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    validate_platform_settings(settings)
    if settings.platform_environment.strip().lower() != "production":
        raise RuntimeError("retained production cleanup is forbidden outside production")
    if settings.platform_web_origin.rstrip("/") != EXPECTED_ORIGIN:
        raise RuntimeError("retained production cleanup requires the canonical origin")

    markers = set(manifest["markers"])
    user_ids = set(manifest["user_ids"])
    tournament_ids = set(manifest["tournament_ids"])
    control_email = str(manifest["_control_email"])
    extra_keys = []
    async with session_factory()() as db_session, AsyncExitStack() as barriers:
        already_cleaned = await _already_cleaned_manifest_result(db_session, manifest)
        if already_cleaned is not None:
            validate_cleanup_completion_result(already_cleaned)
            return already_cleaned

        recovered_tournament_ids: dict[str, set[str]] = {}
        lifecycle_owned: dict[str, int] | None = None
        private_owned: dict[str, str] | None = None
        if manifest["mode"] in {"read-mix", "write-burst"}:
            for row in manifest["rows"]:
                if "private_ready" in row:
                    continue
                marker = row["marker"]
                description_filter = (
                    f"Large preprod QA tournament {marker}."
                    if manifest["mode"] == "read-mix"
                    else f"Write burst profile {marker} "
                )
                description_clause = (
                    Tournament.description == description_filter
                    if manifest["mode"] == "read-mix"
                    else Tournament.description.like(f"{description_filter}%")
                )
                candidates = list(
                    (
                        await db_session.execute(
                            select(
                                Tournament.id,
                                Tournament.description,
                                Tournament.organizer_user_id,
                            ).where(description_clause)
                        )
                    ).all()
                )
                if "lifecycle" in row:
                    # Durable ordered ownership is stricter than the legacy
                    # marker search; reconcile it below under the parent locks.
                    continue
                recovered = _merge_recovered_marker_tournaments(
                    row,
                    candidates,
                    user_ids=set(row["user_ids"]),
                    mode=manifest["mode"],
                )
                if recovered:
                    recovered_tournament_ids[row["marker"]] = recovered
            tournament_ids = {
                tournament_id
                for row in manifest["rows"]
                for tournament_id in row["tournament_ids"]
            }
        runs = list(
            (
                await db_session.scalars(
                    select(PreprodTestRun)
                    .where(PreprodTestRun.marker.in_(markers))
                    .with_for_update()
                )
            ).all()
        )
        if {run.marker for run in runs} != markers:
            raise RuntimeError("database run markers do not exactly match the matrix manifest")
        report_by_marker = {row["marker"]: row for row in manifest["rows"]}
        for run in runs:
            row = report_by_marker[run.marker]
            if (
                run.origin != EXPECTED_ORIGIN
                or run.report_path != row["report_path"]
            ):
                raise RuntimeError("database run provenance does not match the matrix report")
            stored_report = dict(run.report or {})
            if _bound_private_row(run, row, manifest):
                _require_private(run.status in ("running", "failed", "passed") and not run.cleanup_state)
                private_owned = await _inspect_private_scope(db_session, row)
                tournament_ids = set(private_owned)
                extra_keys = _account_and_slug_keys(user_ids, sorted(private_owned.values()))
                if tournament_ids:
                    await barriers.enter_async_context(lifecycle.worker_fence(
                        redis_client(decode_responses=False, shared=True), tournament_ids,
                    ))
                continue
            if "lifecycle" in stored_report or "lifecycle" in row:
                lifecycle.require(
                    len(runs) == 1 and row.get("lifecycle") == stored_report["lifecycle"]
                    and row["user_ids"] == stored_report["user_ids"]
                    and row["tournament_ids"] == stored_report["tournament_ids"]
                    and run.created_users == len(row["user_ids"])
                    and stored_report["report_path"] == run.report_path
                    and run.marker == stored_report["marker"]
                )
                lifecycle_owned, _ = await lifecycle.inspect_scope(db_session, stored_report, stage="cleanup")
                tournament_ids = set(lifecycle_owned)
                recovered_tournament_ids[run.marker] = tournament_ids - set(row["tournament_ids"])
                row["tournament_ids"] = sorted(tournament_ids)
                extra_keys = _lifecycle_keys(user_ids, run.marker, lifecycle_owned)
                await barriers.enter_async_context(lifecycle.worker_fence(
                    redis_client(decode_responses=False, shared=True), tournament_ids,
                ))
            stored_tournament_ids = set(stored_report.get("tournament_ids") or [])
            manifest_tournament_ids = set(row["tournament_ids"])
            stored_user_ids = stored_report.get("user_ids")
            user_identity_matches = (
                isinstance(stored_user_ids, list)
                and set(stored_user_ids) == set(row["user_ids"])
            )
            if not user_identity_matches and recovered_user_ids is not None:
                recovered_for_marker = recovered_user_ids.get(run.marker)
                user_identity_matches = (
                    isinstance(stored_user_ids, dict)
                    and stored_user_ids.get("complete_inventory_in_final_report") is True
                    and recovered_for_marker == set(row["user_ids"])
                )
            if (
                stored_report.get("marker") != run.marker
                or not user_identity_matches
                or (
                    stored_tournament_ids != manifest_tournament_ids
                    and not (
                        run.marker in recovered_tournament_ids
                        and stored_tournament_ids <= manifest_tournament_ids
                    )
                )
            ):
                raise RuntimeError("database run report identity does not match the matrix report")

        user_rows = [] if private_owned is not None else (
            await db_session.execute(
                select(User.id, User.email).where(User.id.in_(user_ids)).with_for_update()
            )
        ).all()
        if private_owned is None and {str(row.id) for row in user_rows} != user_ids:
            raise RuntimeError("some synthetic users are missing or outside the manifest")
        for row in user_rows:
            email = str(row.email or "").lower()
            match = EMAIL_PATTERN.fullmatch(email)
            if match is None or match.group("marker") not in markers:
                raise RuntimeError("a manifest user email is not a marked example.com fixture")

        control_rows = (
            await db_session.execute(
                select(User.id).where(func.lower(User.email) == control_email)
            )
        ).all()
        if len(control_rows) != 1 or str(control_rows[0].id) in user_ids:
            raise RuntimeError("control account is missing or overlaps the synthetic fixture")
        control_user_id = str(control_rows[0].id)

        tournament_rows = [] if private_owned is not None else (
            await db_session.execute(
                select(Tournament.id, Tournament.description, Tournament.organizer_user_id)
                .where(Tournament.id.in_(tournament_ids))
                .with_for_update()
            )
        ).all()
        if private_owned is None and {str(row.id) for row in tournament_rows} != tournament_ids:
            raise RuntimeError("some matrix tournaments are missing or outside the manifest")
        expected_tournament_ids: set[str] = set()
        for row in manifest["rows"]:
            if private_owned is not None:
                expected_tournament_ids.update(private_owned)
                continue
            for tournament_id in row["tournament_ids"]:
                tournament = next(item for item in tournament_rows if str(item.id) == tournament_id)
                description_ok = _tournament_description_matches(
                    tournament.description,
                    marker=row["marker"],
                    mode=manifest["mode"],
                )
                if (
                    not description_ok
                    or str(tournament.organizer_user_id) not in set(row["user_ids"])
                ):
                    raise RuntimeError("matrix tournament ownership or marker does not match")
                expected_tournament_ids.add(tournament_id)
        if expected_tournament_ids != tournament_ids:
            raise RuntimeError("matrix tournament manifest is not one-to-one with reports")

        outside_participants = await db_session.scalar(
            select(TournamentParticipant.tournament_id)
            .where(
                TournamentParticipant.user_id.in_(user_ids),
                TournamentParticipant.tournament_id.not_in(tournament_ids),
            )
            .limit(1)
        )
        outside_commitments = await db_session.scalar(
            select(PlayerTournamentCommitment.tournament_id)
            .where(
                PlayerTournamentCommitment.user_id.in_(user_ids),
                PlayerTournamentCommitment.tournament_id.not_in(tournament_ids),
            )
            .limit(1)
        )
        if outside_participants is not None or outside_commitments is not None:
            raise RuntimeError("synthetic users are linked to a tournament outside this run")

        await _validate_tournament_graph_boundary(db_session, tournament_ids)
        audit_subject_ids = await _audit_subject_ids_for_scope(
            db_session, user_ids, tournament_ids
        )
        await _validate_audit_scope(
            db_session,
            user_ids,
            audit_subject_ids,
            preserved_actor_ids={control_user_id} if lifecycle_owned is None and private_owned is None else set(),
        )

        media_deleted = await purge_deleted_media_metadata(
            db_session,
            owner_user_ids=user_ids,
            tournament_ids=tournament_ids,
        )
        audit_logs_deleted = 0
        for user_chunk in _audit_scope_chunks(user_ids):
            audit_result = await db_session.execute(
                delete(AuditLog).where(AuditLog.actor_user_id.in_(user_chunk))
            )
            audit_logs_deleted += int(audit_result.rowcount or 0)
        for subject_type, subject_ids in audit_subject_ids.items():
            for subject_chunk in _audit_scope_chunks(subject_ids):
                audit_result = await db_session.execute(
                    delete(AuditLog).where(
                        AuditLog.subject_type == subject_type,
                        AuditLog.subject_id.in_(subject_chunk),
                        AuditLog.actor_user_id.is_(None),
                    )
                )
                audit_logs_deleted += int(audit_result.rowcount or 0)
        tournament_result = (
            await db_session.execute(delete(Tournament).where(Tournament.id.in_(tournament_ids)))
            if tournament_ids
            else None
        )
        await db_session.flush()
        user_result = await db_session.execute(delete(User).where(User.id.in_(user_ids)))
        read_models = await _delete_and_verify_read_models(tournament_ids, extra_keys)
        deleted_at = datetime.now(UTC).isoformat()
        cleanup_state = {
            "ok": True,
            "cleaned_at": deleted_at,
            "cleaned_by": "platform_cleanup_retained_matrix.py",
            "control_account_preserved": True,
            "users_deleted": int(user_result.rowcount or 0),
            "tournaments_deleted": int(tournament_result.rowcount or 0) if tournament_result else 0,
            "audit_logs_deleted": audit_logs_deleted,
            "media_metadata_deleted": int(media_deleted),
            "read_models": read_models,
        }
        for run in runs:
            if private_owned is not None:
                _require_private(
                    cleanup_state["users_deleted"] == len(user_ids)
                    and cleanup_state["tournaments_deleted"] == len(private_owned)
                    and read_models["keys_expected"] == 2 * len(user_ids) + 7 * len(private_owned)
                )
                cleanup_state["private_ready_owned"] = private_owned
            if lifecycle_owned is not None:
                lifecycle.require(cleanup_state["users_deleted"] == len(user_ids))
                lifecycle.require(cleanup_state["tournaments_deleted"] == len(tournament_ids))
                cleanup_state["lifecycle_owned"] = lifecycle_owned
            run.cleanup_state = cleanup_state
            run.status = "cleaned"
        await db_session.commit()

    async with session_factory()() as verify_session:
        if private_owned is not None:
            if not user_ids:
                # The initial checkpoint committed before the first user batch.
                # Issue zero-credit evidence only through the durable replay gate.
                empty = await _already_cleaned_manifest_result(verify_session, manifest)
                if empty is None:
                    raise RuntimeError("empty private fixture lacks committed cleanup evidence")
                return empty
            await _verify_private_deletion(verify_session, manifest["rows"][0], private_owned)
        remaining_users = await _count_ids(verify_session, User, user_ids)
        remaining_tournaments = await _count_ids(verify_session, Tournament, tournament_ids)
        remaining_sessions = int(
            await verify_session.scalar(
                select(func.count()).select_from(UserSession).where(UserSession.user_id.in_(user_ids))
            )
            or 0
        )
        remaining_audit_ids: set[str] = set()
        for user_chunk in _audit_scope_chunks(user_ids):
            remaining_audit_ids.update(
                str(audit_id)
                for audit_id in (
                    await verify_session.scalars(
                        select(AuditLog.id).where(
                            AuditLog.actor_user_id.in_(user_chunk)
                        )
                    )
                ).all()
            )
        for subject_type, subject_ids in audit_subject_ids.items():
            for subject_chunk in _audit_scope_chunks(subject_ids):
                remaining_audit_ids.update(
                    str(audit_id)
                    for audit_id in (
                        await verify_session.scalars(
                            select(AuditLog.id).where(
                                AuditLog.subject_type == subject_type,
                                AuditLog.subject_id.in_(subject_chunk),
                                AuditLog.actor_user_id.is_(None),
                            )
                        )
                    ).all()
                )
        remaining_audit = len(remaining_audit_ids)
        control_remaining = int(
            await verify_session.scalar(
                select(func.count()).select_from(User).where(func.lower(User.email) == control_email)
            )
            or 0
        )
        if any((remaining_users, remaining_tournaments, remaining_sessions, remaining_audit)):
            raise RuntimeError("retained matrix cleanup left fixture rows behind")
        if control_remaining != 1:
            raise RuntimeError("retained matrix cleanup did not preserve the control account")
        if lifecycle_owned is not None:
            await _verify_lifecycle_deletion(verify_session, next(iter(markers)), lifecycle_owned, user_ids)

    # Re-check after the durable transaction as a final race-safe barrier. A
    # stale worker/cache writer that raced the DB delete cannot leave a green
    # cleanup result with projections behind.
    if private_owned is None:
        read_models = await _delete_and_verify_read_models(tournament_ids, extra_keys)
    else:
        await _delete_and_verify_read_models(tournament_ids, extra_keys, verify_only=True)

    result = {
        "ok": True,
        "markers": len(markers),
        "users_deleted": len(user_ids),
        "tournaments_deleted": len(tournament_ids),
        "control_account_preserved": True,
        "remaining_users": 0,
        "remaining_tournaments": 0,
        "remaining_sessions": 0,
        "remaining_audit_logs": 0,
        "read_models": read_models,
    }
    validate_cleanup_completion_result(result)
    return result


async def async_main() -> int:
    parser = argparse.ArgumentParser(description="Cleanup one exact production retained load matrix.")
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--app-target-sha")
    parser.add_argument("--run-root", type=Path, required=True)
    add_control_email_argument(parser)
    parser.add_argument("--confirm", required=True)
    parser.add_argument("--result-path", type=Path, required=True)
    args = parser.parse_args()
    control_email = resolve_control_email(args)
    if os.geteuid() != 0:
        raise RuntimeError("retained matrix cleanup must run as root")
    if args.confirm != CONFIRMATION:
        raise RuntimeError(f"cleanup requires --confirm {CONFIRMATION}")
    manifest = load_matrix_manifest(
        args.summary,
        run_root=args.run_root,
        expected_control_email=control_email,
        repair_permissions=True,
    )
    for row in manifest.get("rows", []):
        if "lifecycle" in row:
            lifecycle.require(row["lifecycle"]["app_target_sha"] == args.app_target_sha)
        if "private_ready" in row:
            _require_private(row["private_ready"]["app_target_sha"] == args.app_target_sha)
    result = await cleanup_manifest(manifest)
    validate_cleanup_completion_result(result)
    args.result_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    emit_cleanup_completion_result(result)
    return 0


async def _main() -> int:
    try:
        return await async_main()
    finally:
        await dispose_engine()
        await dispose_redis_clients()


def main() -> int:
    return asyncio.run(_main())


if __name__ == "__main__":
    raise SystemExit(main())
