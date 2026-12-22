"""Pure task routing over reviewed project defaults and measured, terminal tasks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import tomllib
from typing import Any


EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")
TIERS = ("economy", "balanced", "complex", "critical")
WINDOW = 4
COOLDOWN = timedelta(days=7)
HORIZON = timedelta(days=30)
Pair = tuple[str, str]
Record = dict[str, Any]


def _read_policy() -> tuple[dict[str, str], dict[str, list[Pair]], dict[str, Pair]]:
    path = Path(__file__).resolve().parents[2] / ".codex/orchestrator-policy.toml"
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("project model policy unavailable or unsafe")
    policy = tomllib.loads(path.read_text(encoding="utf-8"))
    if set(policy) != {"models", "routes", "comparison"} or set(policy["routes"]) != set(TIERS):
        raise ValueError("unexpected project model policy structure")
    models = policy["models"]
    if not isinstance(models, dict) or any(limit not in EFFORTS for limit in models.values()):
        raise ValueError("invalid reviewed model capabilities")
    routes: dict[str, list[Pair]] = {}
    seen = set()
    for tier in TIERS:
        pairs = policy["routes"][tier]
        if not isinstance(pairs, list) or not pairs:
            raise ValueError("missing reviewed route")
        routes[tier] = []
        for model, effort in pairs:
            if (model not in models or effort not in EFFORTS[:4] or (model, effort) in seen
                    or EFFORTS.index(effort) > EFFORTS.index(models[model])):
                raise ValueError("invalid or duplicate reviewed model and effort")
            routes[tier].append((model, effort))
            seen.add((model, effort))
    comparison = {tier: tuple(pair) for tier, pair in policy["comparison"].items()}
    if set(comparison) != {"economy", "balanced"}:
        raise ValueError("invalid comparison policy")
    for tier, challenger in comparison.items():
        if (challenger not in routes[tier][1:]
                or EFFORTS.index(challenger[1]) > EFFORTS.index(routes[tier][0][1])):
            raise ValueError("comparison requires a reviewed same-tier alternative at no higher effort")
    return models, routes, comparison


MODELS, ROUTES, COMPARISON = _read_policy()


def supported_pair(model: object, effort: object) -> bool:
    return (isinstance(model, str) and model in MODELS and effort in EFFORTS
            and EFFORTS.index(effort) <= EFFORTS.index(MODELS[model]))


def validate_profile(profile: Record) -> Record:
    kinds = ("search", "docs", "local_bug", "feature", "refactor", "architecture",
             "database", "security", "production")
    levels = ("low", "medium", "high")
    if (not isinstance(profile, dict) or set(profile) != {
            "kind", "complexity", "components", "risk", "uncertainty", "regression", "architecture",
    } or profile["kind"] not in kinds or profile["complexity"] not in ("simple", "complex")
            or type(profile["components"]) is not int or not 1 <= profile["components"] <= 64
            or profile["risk"] not in (*levels, "critical") or profile["uncertainty"] not in levels
            or profile["regression"] not in levels or type(profile["architecture"]) is not bool):
        raise ValueError("invalid task routing profile")
    return dict(profile)


def cohort_key(profile: Record, *, role: str = "executor", floor: str = "low") -> str:
    p = validate_profile(profile)
    if (not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", role)
            or floor not in ("minimal", *EFFORTS)):
        raise ValueError("invalid routing role or effort floor")
    return (f'{role}:{floor}:{p["kind"]}:{p["complexity"]}:{p["components"]}:{p["risk"]}:'
            f'{p["uncertainty"]}:{p["regression"]}:{int(p["architecture"])}')


def _floor(p: Record) -> int:
    if p["kind"] in ("database", "security", "production") or p["risk"] == "critical":
        return 3
    levels = (p["risk"], p["uncertainty"], p["regression"])
    if (p["kind"] in ("architecture", "refactor") or p["architecture"] or p["complexity"] == "complex"
            or "high" in levels or p["components"] >= 3):
        return 2
    if p["kind"] == "feature" or "medium" in levels or p["components"] > 1:
        return 1
    return 0


def _available(inventory: dict[str, list[str]], tier_floor: int, floor: str) -> list[Pair]:
    if (not isinstance(inventory, dict) or len(inventory) > 128
            or any(not isinstance(model, str) or not isinstance(efforts, list) or len(efforts) > 32
                   or any(not isinstance(effort, str) for effort in efforts)
                   for model, efforts in inventory.items())):
        raise ValueError("invalid model inventory")
    minimum = 0 if floor == "minimal" else EFFORTS.index(floor)
    return [pair for tier in TIERS[tier_floor:] for pair in ROUTES[tier]
            if EFFORTS.index(pair[1]) >= minimum and pair[1] in inventory.get(pair[0], [])]


def _pair(row: Record) -> Pair:
    return row["model"], row["effort"]


def _retry(failure: Record, floor: int, available: list[Pair]) -> tuple[str, Pair | None, str]:
    if (not isinstance(failure, dict) or set(failure) != {"cause", "retries", "model", "effort"}
            or type(failure["retries"]) is not int or failure["retries"] < 0):
        raise ValueError("invalid retry state")
    cause = failure["cause"]
    if failure["retries"] >= 1 or cause == "unknown":
        return "owner_review", None, "retry limit or unresolved cause"
    if cause == "dependency":
        return "resolve_dependency", None, "wait for dependency evidence"
    if cause == "infrastructure":
        return "repair_infrastructure", None, "repair environment before retry"
    if cause == "scope":
        return "split_scope", None, "isolate independent work before retry"
    if cause == "context":
        return "repair_context", None, "restore missing context before retry"
    if cause != "model":
        raise ValueError("unknown failure cause")
    prior = next((i for i, t in enumerate(TIERS) if _pair(failure) in ROUTES[t]), None)
    if prior is not None and floor <= prior and prior + 1 < len(TIERS):
        for pair in ROUTES[TIERS[prior + 1]]:
            if pair in available:
                return "escalate", pair, "one stronger route after attributed model failure"
    return "owner_review", None, "no stronger reviewed route"


def _timestamp(row: Record) -> datetime:
    stamp = datetime.fromisoformat(row["created_at"])
    if stamp.tzinfo is None:
        raise ValueError("policy records require timezone-aware timestamps")
    return stamp


def _decision(kind: str, cohort: str, before: Pair, after: Pair, reason: str,
              ids: list[str], stats: Record, now: datetime) -> Record:
    row = {
        "kind": kind, "cohort": cohort, "created_at": now.astimezone(timezone.utc).isoformat(),
        "model": after[0], "effort": after[1], "previous_model": before[0], "previous_effort": before[1],
        "reason": reason, "observation_ids": ids, "stats": stats,
        "expected_effect": ("preserve quality and reduce cost per acceptance or time at equal cost"
                            if kind == "promote" else "restore previous route"),
        "rollback_condition": ("any regression or four new outcomes with worse quality or >15% cost growth"
                               if kind == "promote" else None),
    }
    digest = hashlib.sha256(json.dumps(row, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return {**row, "id": digest[:20]}


def rollback_decision(decisions: list[Record], decision_id: str, *, now: datetime) -> Record:
    """Only reverse the current promotion for its own cohort."""
    row = next((item for item in decisions if item["id"] == decision_id), None)
    if (not row or row["kind"] != "promote" or _timestamp(row) > now
            or row != next(d for d in reversed(decisions) if d["cohort"] == row["cohort"])):
        raise ValueError("rollback requires the current promotion")
    return _decision("rollback", row["cohort"], _pair(row), (row["previous_model"], row["previous_effort"]),
                     "reviewed rollback", [], {"reversed": decision_id}, now)


def _total(rows: list[Record], field: str) -> int | float | None:
    values = [row.get(field) for row in rows]
    allowed = (float, int) if field == "elapsed_seconds" else (int,)
    if any(type(v) not in allowed or v < 0 or not math.isfinite(v) for v in values):
        return None
    return sum(values)


def _attributed(row: Record) -> bool:
    return supported_pair(*_pair(row)) and all(
        supported_pair(attempt.get("model"), attempt.get("effort")) for attempt in row.get("attempts", [])
    )


def _summary(rows: list[Record]) -> Record:
    accepted = sum(r["accepted"] for r in rows)
    cost = _total(rows, "measured_cost")
    elapsed = _total(rows, "elapsed_seconds")
    return {
        "tasks": len(rows), "accepted": accepted,
        "unattributed": sum(not _attributed(row) for row in rows),
        "first_pass": sum(r["first_pass"] and r["accepted"] for r in rows),
        "regressions": sum(r.get("regression") is True for r in rows),
        "pending_followups": sum(r["accepted"] and r.get("regression") is None for r in rows),
        **{key: _total(rows, key) for key in ("errors", "checks_failed", "findings", "revisions", "total_tokens")},
        "measured_cost": cost, "elapsed_seconds": elapsed,
        "cost_per_accepted": cost / accepted if cost is not None and accepted else None,
        "seconds_per_accepted": elapsed / accepted if elapsed is not None and accepted else None,
    }


def assessments(observations: list[Record], decisions: list[Record]) -> list[Record]:
    grouped: dict[tuple[str, Pair], list[Record]] = {}
    for row in observations:
        if row.get("cohort"):
            pair = _pair(row) if supported_pair(*_pair(row)) else ("", "")
            grouped.setdefault((row["cohort"], pair), []).append(row)
    latest = {item["cohort"]: item for item in decisions}
    return [
        {"cohort": cohort, "model": model or None, "effort": effort or None, **_summary(rows),
         "decision_id": latest[cohort]["id"] if cohort in latest and _pair(latest[cohort]) == (model, effort) else None}
        for (cohort, (model, effort)), rows in sorted(grouped.items())
    ]


def _confounded(row: Record) -> bool:
    return (row.get("cause") in ("context", "scope", "infrastructure", "dependency")
            or not row["first_pass"] and row.get("cause") != "model"
            or any(a.get("cause") != "model" for a in row.get("attempts", [])[:-1]))


def _stats(rows: list[Record]) -> Record | None:
    # Unknown or confounded outcomes cannot justify changing a model. Never drop
    # stopped tasks, retries or missing-cost rows to manufacture cheaper samples.
    for row in rows:
        if (type(row.get("accepted")) is not bool or type(row.get("first_pass")) is not bool
                or row["accepted"] and type(row.get("regression")) is not bool
                or _confounded(row)):
            return None
    summary = _summary(rows)
    return None if any(summary[k] is None for k in ("errors", "checks_failed", "findings", "revisions")) else summary


def _worse(a: Record, b: Record) -> bool:
    """Any decline in a quality rate vetoes a saving, regardless of magnitude."""
    return (any(a[key] * b["tasks"] < b[key] * a["tasks"] for key in ("accepted", "first_pass"))
            or any(a[key] is not None and a[key] * b["tasks"] > b[key] * a["tasks"]
                   for key in ("errors", "checks_failed", "findings", "revisions", "regressions")))


def _wins(a: Record | None, b: Record | None) -> bool:
    if (not a or not b or not a["accepted"] or not b["accepted"] or a["regressions"] or _worse(a, b)
            or a["measured_cost"] is None or b["measured_cost"] is None):
        return False
    cost = a["measured_cost"] * b["accepted"]
    baseline = b["measured_cost"] * a["accepted"]
    # Integer cross products preserve exact micro-USD per accepted task.
    return (cost < baseline and cost * 100 <= baseline * 85
            or cost == baseline and a["elapsed_seconds"] is not None and b["elapsed_seconds"] is not None
            and b["elapsed_seconds"] > 0
            and a["elapsed_seconds"] * b["accepted"] <= b["elapsed_seconds"] * a["accepted"] * 0.8)


def validate_challenger(challenger: Record | None) -> Record | None:
    """The receipt attests an existing cap and billing visibility, never a new allowance."""
    if challenger is None:
        return None
    if (not isinstance(challenger, dict) or set(challenger) != {"receipt_sha256", "max_cost"}
            or not isinstance(challenger["receipt_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", challenger["receipt_sha256"])
            or type(challenger["max_cost"]) is not int or not 0 < challenger["max_cost"] <= 10**12):
        raise ValueError("invalid challenger cap evidence")
    return dict(challenger)


def _trial_safe(row: Record) -> bool:
    proof = row.get("challenger")
    return bool(proof and row["accepted"] and row["first_pass"] and row.get("regression") is False
                and all(row.get(field) == 0 for field in ("errors", "checks_failed", "findings", "revisions"))
                and type(row.get("measured_cost")) is int and 0 <= row["measured_cost"] <= proof["max_cost"]
                and not _confounded(row))


def _trial_blocker(rows: list[Record], proof: Record, incumbent: Pair, alternative: Pair) -> str | None:
    baseline = [r for r in rows if _pair(r) == incumbent][-2 * WINDOW:]
    control = _stats(baseline)
    if (len(baseline) < 2 * WINDOW or not control or not control["accepted"] or control["regressions"]
            or control["measured_cost"] is None):
        return "hold comparison until eight comparable incumbent outcomes have measured cost and quality"
    if proof["max_cost"] * control["accepted"] > control["measured_cost"]:
        return "verified cap exceeds measured incumbent cost per acceptance"
    trials = [r for r in rows if r.get("challenger")]
    if any(_pair(r) != alternative or r["challenger"] != proof or not _trial_safe(r) for r in trials):
        return "hold comparison after incomplete, changed or adverse trial evidence"
    if len(trials) >= 2 * WINDOW:
        return "comparison sample limit reached"
    if any(_pair(r) != incumbent for r in rows[-(WINDOW - 1):]):
        return "await three intervening incumbent outcomes"
    return None


def _promote(cohort: str, incumbent: Pair, available: list[Pair], rows: list[Record],
             now: datetime) -> Record | None:
    # Two consecutive disjoint windows guard against one good batch. This is
    # conservative hysteresis for a bounded ledger, not a significance claim.
    samples = {pair: [r for r in rows if _pair(r) == pair][-2 * WINDOW:] for pair in available}
    control = samples[incumbent]
    baseline = _stats(control)
    if len(control) < 2 * WINDOW or not baseline:
        return None
    winners = []
    for pair, trial in samples.items():
        if pair == incumbent or len(trial) < 2 * WINDOW:
            continue
        proofs = [r["challenger"] for r in trial if r.get("challenger")]
        if proofs and (len(proofs) != len(trial) or any(p != proofs[0] for p in proofs)
                       or not all(_trial_safe(r) for r in trial)):
            continue
        candidate = _stats(trial)
        if (candidate and _wins(candidate, baseline)
                and all(_wins(_stats(trial[i:i + WINDOW]), _stats(control[i:i + WINDOW]))
                        for i in (0, WINDOW))):
            seconds = candidate["elapsed_seconds"]
            rank = (-candidate["accepted"], -candidate["first_pass"], candidate["errors"],
                    candidate["checks_failed"], candidate["findings"], candidate["revisions"],
                    candidate["measured_cost"], seconds if seconds is not None else math.inf)
            winners.append((rank, pair, candidate))
    if not winners:
        return None
    _, pair, candidate = min(winners)
    return _decision("promote", cohort, incumbent, pair, "two windows with preserved quality and measured gain",
                     [r["id"] for r in control + samples[pair]],
                     {"baseline": baseline, "candidate": candidate}, now)


def _deteriorated(rows: list[Record], baseline: Record) -> bool:
    if len(rows) < WINDOW:
        return False
    if any(_confounded(row) for row in rows[-WINDOW:]):
        return False
    observed = _summary(rows[-WINDOW:])
    return (_worse(observed, baseline)
            or observed["measured_cost"] is not None
            and observed["measured_cost"] * baseline["accepted"] * 100
            > baseline["measured_cost"] * observed["accepted"] * 115)


def evaluate_rollback(latest: Record | None, rows: list[Record], now: datetime,
                      *, receipt_sha256: str | None = None) -> Record | None:
    # A late regression on retained evidence is actionable even when the
    # originating task has aged out of the promotion window.
    if not latest or latest["kind"] != "promote":
        return None
    since = _timestamp(latest)
    current = _pair(latest)
    followup = [r for r in rows if _pair(r) == current and _timestamp(r) > since]
    regressions = [r for r in rows if _pair(r) == current and r.get("regression") is True
                   and (_timestamp(r) > since or r["id"] in latest["observation_ids"])]
    if not regressions and not _deteriorated(followup, latest["stats"]["baseline"]):
        return None
    evidence = (regressions or followup)[-WINDOW:]
    stats = {"reversed": latest["id"], "observed": _summary(evidence)}
    if receipt_sha256 is not None:
        stats["receipt_sha256"] = receipt_sha256
    return _decision("rollback", latest["cohort"], current,
                     (latest["previous_model"], latest["previous_effort"]),
                     "observed regression" if regressions else "quality or cost deterioration",
                     [r["id"] for r in evidence], stats, now)


def choose_policy(profile: Record, inventory: dict[str, list[str]], observations: list[Record],
                  decisions: list[Record], *, now: datetime, failure: Record | None = None,
                  allow_promotion: bool = True, role: str = "executor", floor: str = "low",
                  challenger: Record | None = None) -> Record:
    """Return a plan and an optional event to append atomically with the plan."""
    if now.tzinfo is None:
        raise ValueError("routing requires a timezone-aware clock")
    cohort = cohort_key(profile, role=role, floor=floor)
    proof = validate_challenger(challenger)
    tier = _floor(profile)
    available = _available(inventory, tier, floor)

    def result(action: str, pair: Pair | None, reason: str, event: Record | None = None) -> Record:
        return {"cohort": cohort, "action": action, "model": pair[0] if pair else None,
                "effort": pair[1] if pair else None, "reason": reason, "decision": event}

    history = [d for d in decisions if d.get("cohort") == cohort]
    latest = history[-1] if history else None
    rows = sorted((r for r in observations if r.get("cohort") == cohort and _timestamp(r) <= now), key=_timestamp)
    if len({r["task_id"] for r in rows}) != len(rows) or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("policy history requires one aggregate per distinct task")
    rollback = evaluate_rollback(latest, rows, now)
    latest = rollback or latest
    if rollback:
        history.append(rollback)
    rejected = {(d["previous_model"], d["previous_effort"]) for d in history if d["kind"] == "rollback"}
    safe = [pair for pair in available if pair not in rejected]
    if failure is not None:
        return result(*_retry(failure, tier, safe), event=rollback)
    if not safe:
        return result("queue", None, "no reviewed live route meets the risk floor", rollback)
    current = _pair(latest) if latest else safe[0]
    if current not in safe:
        return result("assign", safe[0], "reviewed live fallback", rollback)
    if rollback:
        return result("assign", current, rollback["reason"], rollback)
    rows = [r for r in rows if _timestamp(r) >= now - HORIZON]
    if latest:
        since = _timestamp(latest)
        if now - since < COOLDOWN:
            return result("assign", current, "cohort cooldown")
        rows = [r for r in rows if _timestamp(r) > since]
    if any(not _attributed(row) for row in rows):
        return result("assign", current, "hold comparison until all attempts have attributable settings")
    event = _promote(cohort, current, safe, rows, now) if allow_promotion else None
    if event:
        return result("assign", _pair(event), event["reason"], event)
    alternative = COMPARISON.get(TIERS[tier])
    if (allow_promotion and proof and role == "executor" and alternative in safe
            and current == ROUTES[TIERS[tier]][0] and profile["components"] == 1
            and all(profile[field] == "low" for field in ("risk", "uncertainty", "regression"))):
        blocker = _trial_blocker(rows, proof, current, alternative)
        if blocker:
            return result("assign", current, blocker)
        return {**result("assign", alternative, "one budget-bound comparison on an ordinary assignment"),
                "challenger": proof}
    return result("assign", current, "retained reviewed policy")
