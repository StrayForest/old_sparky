"""Private, bounded task outcome history. Callers hold the common registry lock."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
from datetime import datetime, timezone
from typing import Any

if __package__:
    from . import platform_orchestrator_policy as policy
else:
    import platform_orchestrator_policy as policy

NAME = "metrics.json"
MAX_OUTCOMES = 128
MAX_DECISIONS = 128
MAX_BYTES = 4 * 1024 * 1024
COUNTERS = ("work_cost", "checks_cost", "review_cost", "tokens", "findings", "errors")
CAUSES = ("model", "context", "scope", "infrastructure", "dependency", "unknown")
Row = dict[str, Any]


def _digest(value: Row) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read(registry: Path) -> Row:
    """Reject unsafe or damaged history before using it as policy evidence."""
    try:
        fd = os.open(registry.with_name(NAME), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {"schema": 1, "outcomes": [], "decisions": []}
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or info.st_size > MAX_BYTES):
            raise ValueError("unsafe metrics file")
        try:
            data = json.loads(stream.read(MAX_BYTES + 1))
        except (ValueError, RecursionError) as exc:
            raise ValueError("unreadable metrics file") from exc
    if (not isinstance(data, dict) or data.pop("sha256", None) != _digest(data)
            or data.get("schema") != 1 or not isinstance(data.get("outcomes"), list)
            or len(data["outcomes"]) > MAX_OUTCOMES or not isinstance(data.get("decisions"), list)
            or len(data["decisions"]) > MAX_DECISIONS or not isinstance(data.get("evicted_at", {}), dict)
            or len(data.get("evicted_at", {})) > MAX_OUTCOMES):
        raise ValueError("invalid metrics file")
    return data


def sealed(data: Row) -> Row:
    result = {**data, "sha256": _digest(data)}
    if len(json.dumps(result, separators=(",", ":"))) >= MAX_BYTES:
        raise ValueError("metrics file limit reached, owner review required")
    return result


def merge(data: Row, pending: list[Row]) -> None:
    """Idempotent replay after either atomic rename, preserving late feedback."""
    outcomes = data["outcomes"]
    for event in pending:
        previous = next((item for item in outcomes if item["id"] == event["id"]), None)
        if previous is not None:
            if previous["attempts"] == event["attempts"]:
                continue
            if (previous["accepted"] or previous["attempts"] != event["attempts"][:len(previous["attempts"])]):
                raise ValueError("conflicting outcome history")
            outcomes.remove(previous)
        outcomes.append(event)
    # A busy repository can evict a failed trial before the comparison window
    # ends. Retain the newest lost timestamp per cohort, conservatively folding
    # overflow into a single watermark shared by all cohorts.
    for row in outcomes[:-MAX_OUTCOMES]:
        cohort = row.get("cohort")
        if not cohort:
            continue
        lost = data.setdefault("evicted_at", {})
        lost[cohort] = max(lost.get(cohort, ""), row["created_at"])
        if len(lost) > MAX_OUTCOMES:
            oldest = min(lost, key=lost.get)
            data["overflow_at"] = max(data.get("overflow_at", ""), lost.pop(oldest))
    del outcomes[:-MAX_OUTCOMES]


def receipt(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("a verified measurement receipt SHA-256 is required")
    return value


def _measurements(values: Row | None) -> Row:
    if values is None:
        return {}
    if not isinstance(values, dict) or set(values) - {*COUNTERS, "receipt_sha256", "cause", "model", "effort"}:
        raise ValueError("unexpected reviewer measurements")
    receipt(values.get("receipt_sha256"))
    for key in COUNTERS:
        value = values.get(key)
        if value is not None and (type(value) is not int or not 0 <= value <= 10**12):
            raise ValueError("verified counters must be bounded unsigned integers or null")
    model, effort = values.get("model"), values.get("effort")
    if ((model is not None and (not isinstance(model, str) or model not in policy.MODELS))
            or (effort is not None and effort not in policy.EFFORTS)
            or (model and effort and not policy.supported_pair(model, effort))
            or values.get("cause", "unknown") not in CAUSES):
        raise ValueError("unknown measurement model, effort or failure cause")
    return values


def start(task: Row, claim: Row, direction: Row, now: datetime) -> None:
    """Carry one opaque binding across revisions and owner handoffs."""
    if "measurement" not in task:
        task["measurement"] = {
            "id": secrets.token_hex(16), "profile": direction.get("profile"),
            "cohort": direction.get("cohort"), "attempts": [], "started_at": now.isoformat(),
            "challenger": direction.get("launch", {}).get("challenger"),
            "role": direction.get("role"), "floor": direction.get("launch", {}).get("floor"),
            "partial": task.get("assignment_count", 1) > 1 or bool(task.get("revision_count")),
        }
    claim["attempt_started"] = now.isoformat()
    claim["launch"] = direction.get("launch", {})


def _total(attempts: list[Row], *keys: str) -> int | None:
    values = [item[key] for item in attempts for key in keys]
    return None if None in values else sum(values)


def finish(data: Row, task: Row, claim: Row, decision: str, now: datetime, values: Row | None = None) -> None:
    """Use only the authenticated review and closed counters, never report text."""
    supplied = _measurements(values)
    started = claim.pop("attempt_started", None)
    if "measurement" not in task:  # Pre-upgrade claim
        start(task, claim, {}, now)
        claim.pop("attempt_started")
        task["measurement"]["partial"] = True
    row = task["measurement"]
    elapsed = (now - datetime.fromisoformat(started)).total_seconds() if started else None
    reported = decision != "release" or task.get("status") == "reported"
    report = claim["reports"][-1] if claim.get("reports") and reported else {}
    launch = claim.get("launch", {})
    checks = [item["status"] for item in report.get("checks", [])
              if isinstance(item, dict) and item.get("status") in ("passed", "failed", "skipped")]
    status = report.get("status")
    verified = {key: supplied[key] for key in ("model", "effort") if supplied.get(key)}
    # Never splice a verified override together with a contradictory launch.
    actual = verified if any(launch.get(k) != v for k, v in verified.items()) else launch
    attempt = {
        **{key: supplied.get(key) for key in COUNTERS},
        "receipt_sha256": supplied.get("receipt_sha256"),
        "repair_sha256": launch.get("repair_sha256"),
        "cause": supplied.get("cause", "unknown"),
        "model": actual.get("model"), "effort": actual.get("effort"),
        "model_source": "reviewer" if "model" in verified else "session" if actual.get("model") else None,
        "effort_source": "reviewer" if "effort" in verified else "session" if actual.get("effort") else None,
        "decision": decision, "checks": checks,
        "status": status if status in ("completed", "failed", "blocked") else None,
        "elapsed_seconds": elapsed if elapsed is not None and elapsed >= 0 else None,
        "created_at": now.isoformat(),
    }
    attempts = row["attempts"]
    attempts.append(attempt)
    if decision == "revise":
        claim["attempt_started"] = now.isoformat()
    complete = not row["partial"]
    # A later infrastructure or context failure invalidates model attribution.
    failed = [item["cause"] for item in attempts if item["decision"] != "accept"]
    cause = next((value for value in failed if value != "model"), attempts[0]["cause"])
    costs = ("work_cost", "review_cost", "checks_cost")
    # Wall time includes gaps between a failed handoff and the next claim.
    wall = (now - datetime.fromisoformat(row["started_at"])).total_seconds() if row.get("started_at") else None
    complete_time = (complete and wall is not None and wall >= 0
                     and all(item["elapsed_seconds"] is not None for item in attempts))
    outcome = {
        **row,
        "task_id": row["id"], "accepted": decision == "accept",
        "first_pass": decision == "accept" and len(attempts) == 1 if complete else None,
        "model": attempts[0]["model"], "effort": attempts[0]["effort"],
        "created_at": now.isoformat(), "revisions": len(attempts) - 1,
        "regression": None, "cause": cause,
        "checks_failed": sum(item["checks"].count("failed") for item in attempts),
        "findings": _total(attempts, "findings") if complete else None,
        "errors": _total(attempts, "errors") if complete else None,
        "measured_cost": _total(attempts, *costs) if complete else None,
        "total_tokens": _total(attempts, "tokens") if complete else None,
        "elapsed_seconds": wall if complete_time else None,
    }
    pending = data.setdefault("metrics_pending", [])
    pending[:] = [item for item in pending if item["id"] != row["id"]]
    if len(pending) >= 64:
        raise ValueError("pending metrics limit reached, repair the metrics file first")
    pending.append(outcome)


def _append_decision(decisions: list[Row], decision: Row) -> None:
    if len(decisions) >= MAX_DECISIONS:
        raise ValueError("policy ledger full, owner review required")
    decisions.append(decision)


def followup(data: Row, outcome_id: str, regression: bool, receipt_sha256: str) -> Row:
    item = next((row for row in data["outcomes"] if row["id"] == outcome_id), None)
    if not item or not item["accepted"]:
        raise ValueError("follow-up requires an exact accepted outcome")
    event = {"regression": regression, "receipt_sha256": receipt(receipt_sha256)}
    if item["regression"] is regression:
        return {"id": outcome_id, "regression": regression, "changed": False}
    if item["regression"] is True:
        raise ValueError("a regression cannot be withdrawn")
    result = {"id": outcome_id, "regression": regression, "changed": True}
    if regression and item.get("cohort"):
        # Record the reversal with the follow-up under the same lock, before
        # any later outcome can evict the regression from the bounded sample.
        decisions = data["decisions"]
        latest = next((row for row in reversed(decisions) if row["cohort"] == item["cohort"]), None)
        rollback = policy.evaluate_rollback(
            latest, [{**item, "regression": True}], datetime.now(timezone.utc), receipt_sha256=receipt_sha256,
        )
        if rollback:
            _append_decision(decisions, rollback)
            result["rollback_id"] = rollback["id"]
    item.setdefault("followups", []).append(event)
    item["regression"] = regression
    return result


def observations(data: Row) -> list[Row]:
    return [row for row in data["outcomes"] if row["cohort"] and not row["partial"]]


def approved_pairs(inventory: Row, floor: str = "low") -> Row:
    if not isinstance(inventory, dict) or len(inventory) > 64:
        raise ValueError("expected a bounded live model inventory")
    approved = {}
    for model, efforts in inventory.items():
        if (not isinstance(efforts, list) or len(efforts) > 32
                or not all(isinstance(effort, str) for effort in efforts)):
            raise ValueError("invalid live effort inventory")
        eligible = [
            effort for effort in efforts if policy.supported_pair(model, effort)
            and (floor == "minimal" or policy.EFFORTS.index(effort) >= policy.EFFORTS.index(floor))
        ]
        if eligible:
            approved[model] = list(dict.fromkeys(eligible))
    return approved


def recommend(
    data: Row, profile: Row, inventory: Row, now: datetime, *,
    previous: Row | None = None, repair: str | None = None, floor: str = "low",
    role: str = "executor", challenger: Row | None = None,
) -> Row:
    """Choose from capabilities attested by the coordinator, never task text."""
    approved = approved_pairs(inventory, floor)
    cohort = policy.cohort_key(profile, role=role, floor=floor)
    failure = None
    if previous:
        attempts = previous["attempts"]
        last = attempts[-1]
        if previous["profile"] != profile or last["decision"] not in ("reassign", "release"):
            raise ValueError("previous attempt is not available for a matching handoff")
        if previous.get("cohort") != cohort:
            return {"cohort": cohort, "action": "owner_review", "model": None, "effort": None,
                    "reason": "retry requires the original project role and effort floor",
                    "decision": None, "decision_id": None}
        failure = {key: last[key] for key in ("cause", "model", "effort")}
        failure["retries"] = len(attempts) - 1
        if failure["retries"] >= 1 or failure["cause"] == "unknown":
            # The pure policy stops on unresolved causes, including repeated
            # dependency failures. A receipt cannot reset that retry limit.
            failure["cause"] = "unknown"
        elif repair is not None:
            receipt(repair)
            if failure["cause"] == "model":
                raise ValueError("a repair receipt cannot suppress a model failure")
            model, effort = failure["model"], failure["effort"]
            approved = {model: [effort]} if effort in approved.get(model, []) else {}
            failure = None
    elif repair is not None:
        raise ValueError("unexpected repair receipt")
    decisions = data["decisions"]
    lost = max(data.get("overflow_at", ""), data.get("evicted_at", {}).get(cohort, ""))
    incomplete = bool(lost and datetime.fromisoformat(lost) >= now - policy.HORIZON)
    sample = [item for item in observations(data) if item["cohort"] == cohort]
    terminal = [item for item in sample if item["attempts"][-1]["decision"] in ("accept", "stop")]
    unresolved = any(item["attempts"][-1]["decision"] not in ("accept", "stop")
                     and datetime.fromisoformat(item["created_at"]) >= now - policy.HORIZON for item in sample)
    result = policy.choose_policy(
        profile, approved, terminal, decisions, now=now, failure=failure,
        role=role, floor=floor, challenger=challenger if previous is None else None,
        allow_promotion=not incomplete and not unresolved and len(decisions) < MAX_DECISIONS // 2,
    )
    if incomplete:
        result["comparison_blocker"] = "evicted history within the comparison window"
    if result["decision"]:
        _append_decision(decisions, result["decision"])
    result["decision_id"] = next((row["id"] for row in reversed(decisions) if row["cohort"] == cohort), None)
    return result
