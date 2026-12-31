#!/usr/bin/env python3
"""Deterministic task planning and local, shared-worktree ownership registry."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any
import tomllib

if __package__:
    from . import platform_orchestrator_metrics as metrics
else:
    import platform_orchestrator_metrics as metrics


SCHEMA = 1
MAX_REVISIONS = 3
MAX_ASSIGNMENTS = 5
MAX_TASK_RECORDS = 64
MAX_REPORTS_PER_CLAIM = 4
MAX_REPORT_ITEMS = 16
MAX_REPORT_TEXT = 1000
MAX_EVIDENCE_TEXT = 500
MAX_PLAN_RECORDS = 64
PLAN_TTL = timedelta(days=30)
# Budget one full registry turnover per day throughout the replay window.
MAX_PLAN_TOMBSTONES = MAX_PLAN_RECORDS * PLAN_TTL.days
MAX_POLICY_OBSERVATIONS = 64
MAX_POLICY_DECISIONS = 32
PLAN_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
POLICY_COOLDOWN = timedelta(days=7)
MAX_SCOPE_ENTRIES = 10000
MAX_SCOPE_BYTES = 100 * 1024 * 1024
REGISTRY_DIR = "codex-agent-tasks"
REGISTRY_NAME = "registry.json"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
SAFE_AGENT_PATH = re.compile(r"^/root(?:/[A-Za-z0-9][A-Za-z0-9._:-]*){0,2}$")
HEX_SHA = re.compile(r"^[0-9a-f]{40,64}$")


class OrchestratorError(ValueError):
    """An invalid request or unsafe task-state transition."""


def _git(cwd: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
    except (OSError, subprocess.CalledProcessError, UnicodeError) as exc:
        raise OrchestratorError("git identity unavailable") from exc
    return result.stdout.strip()


def repository_identity(cwd: Path | None = None) -> dict[str, str]:
    """Return verified physical worktree, branch, head, root and common git dir."""
    location = (cwd or Path.cwd()).resolve(strict=True)
    root = Path(_git(location, "rev-parse", "--show-toplevel")).resolve(strict=True)
    if not location.is_relative_to(root):
        raise OrchestratorError("cwd is outside the worktree root")
    branch = _git(location, "symbolic-ref", "--quiet", "--short", "HEAD")
    head = _git(location, "rev-parse", "--verify", "HEAD^{commit}")
    common = Path(_git(location, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve(strict=True)
    if not branch or not HEX_SHA.fullmatch(head):
        raise OrchestratorError("branch or HEAD identity is invalid")
    return {"root": str(root), "common_git_dir": str(common), "branch": branch, "head": head}


def registry_path(identity: dict[str, str]) -> Path:
    common = Path(identity["common_git_dir"])
    directory = common / REGISTRY_DIR
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
    except OSError as exc:
        raise OrchestratorError("shared registry directory unavailable") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise OrchestratorError("shared registry directory has unsafe identity or mode")
    return directory / REGISTRY_NAME


def _normalize_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise OrchestratorError("owned paths must be nonempty repository-relative paths")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise OrchestratorError("owned path escapes or is not normalized")
    normalized = path.as_posix().rstrip("/")
    if not normalized:
        raise OrchestratorError("repository root cannot be claimed")
    return normalized


def _overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(right + "/") or right.startswith(left + "/")


def _configured_roles(repo_root: Path) -> set[str]:
    """Return only role names linked to regular project role files."""
    if (repo_root / ".codex").is_symlink() or (repo_root / ".codex" / "agents").is_symlink():
        raise OrchestratorError("project role directories must not be symlinks")
    config_path = repo_root / ".codex" / "config.toml"
    if config_path.is_symlink() or not config_path.is_file():
        raise OrchestratorError("project role configuration is unavailable or unsafe")
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise OrchestratorError("project role configuration is unreadable") from exc
    agents = config.get("agents") if isinstance(config, dict) else None
    if not isinstance(agents, dict) or agents.get("enabled") is not True:
        raise OrchestratorError("project roles are not enabled")
    roles: set[str] = set()
    for name, value in agents.items():
        if name in {"enabled", "default_subagent_model", "default_subagent_reasoning_effort", "max_depth"}:
            continue
        if not isinstance(name, str) or not SAFE_ID.fullmatch(name) or not isinstance(value, dict):
            continue
        expected = f"agents/{name.replace('_', '-')}.toml"
        if value.get("config_file") != expected:
            continue
        role_path = repo_root / ".codex" / expected
        if role_path.is_symlink() or not role_path.is_file():
            continue
        try:
            role_data = tomllib.loads(role_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            continue
        if role_data.get("name") == name:
            roles.add(name)
    return roles


def _configured_efforts(repo_root: Path) -> dict[str, str]:
    config_path = repo_root / ".codex" / "config.toml"
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise OrchestratorError("project role configuration is unreadable") from exc
    agents = config.get("agents", {})
    default = agents.get("default_subagent_reasoning_effort", "low") if isinstance(agents, dict) else "low"
    result: dict[str, str] = {}
    for role in _configured_roles(repo_root):
        path = repo_root / ".codex" / "agents" / f"{role.replace('_', '-')}.toml"
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            raise OrchestratorError("configured role effort is unreadable") from exc
        effort = data.get("model_reasoning_effort", default)
        if effort not in {"minimal", "low", "medium", "high", "xhigh"}:
            raise OrchestratorError("configured role effort is unsupported")
        result[role] = effort
    return result


def _valid_agent_id(value: object) -> bool:
    """Accept configured aliases or canonical Codex task-tree IDs only."""
    if not isinstance(value, str) or len(value) > 128:
        return False
    if SAFE_ID.fullmatch(value):
        return True
    if not SAFE_AGENT_PATH.fullmatch(value):
        return False
    return all(segment not in {".", ".."} for segment in value.split("/")[1:])


def _effort_floor(*values: str) -> str:
    if any(value not in PLAN_EFFORTS for value in values):
        raise OrchestratorError("invalid planning or required effort")
    return max(values, key=PLAN_EFFORTS.index)


def plan_tasks(
    request: dict[str, Any], allowed_roles: set[str] | None = None,
    role_efforts: dict[str, str] | None = None,
    *, routes: dict[str, dict[str, Any]] | None = None,
    lead_route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a bounded plan from real slots and durable accepted dependencies."""
    task_id = request.get("task_id")
    available = request.get("available_slots")
    agents = request.get("available_agents", [])
    completed = request.get("completed_directions", [])
    held = request.get("held_directions", [])
    directions = request.get("directions", [])
    nested = request.get("nested_delegation", False)
    if not isinstance(task_id, str) or not SAFE_ID.fullmatch(task_id):
        raise OrchestratorError("task_id is invalid")
    if type(available) is not int or available < 0:
        raise OrchestratorError("available_slots must be a nonnegative integer")
    if not isinstance(directions, list) or type(nested) is not bool:
        raise OrchestratorError("directions or nested_delegation is invalid")
    if not isinstance(agents, list) or not isinstance(completed, list) or not isinstance(held, list):
        raise OrchestratorError("available_agents or dependency state is invalid")
    if type(available) is not int or available != len(agents):
        raise OrchestratorError("available_slots must match the supplied live agent slots")
    if len({item.get("id") for item in agents if isinstance(item, dict)}) != len(agents):
        raise OrchestratorError("available agent IDs must be unique")
    for agent in agents:
        if (not isinstance(agent, dict) or set(agent) not in ({"id", "role"}, {"id", "role", "model", "effort"})
                or ("model" in agent and not metrics.policy.supported_pair(agent["model"], agent["effort"]))
                or not _valid_agent_id(agent["id"])
                or not isinstance(agent["role"], str) or not SAFE_ID.fullmatch(agent["role"])):
            raise OrchestratorError("available agent slots need exact id and role values")
    if (any(not isinstance(item, str) for item in (*completed, *held))
            or len(set(completed)) != len(completed) or len(set(held)) != len(held)
            or set(completed) & set(held)):
        raise OrchestratorError("completed or held direction IDs are invalid or duplicated")
    roles = allowed_roles if allowed_roles is not None else {"executor", "orchestrator"}
    if not isinstance(roles, set) or any(not isinstance(role, str) for role in roles):
        raise OrchestratorError("allowed project roles are invalid")
    fallback = request.get("native_worker_fallback", False)
    workers = [slot for slot in agents if slot["role"] == "worker"]
    if (type(fallback) is not bool or bool(workers) != fallback
            or fallback and ("executor" not in roles or "inventory" not in request
                             or any("model" not in worker for worker in workers)
                             or any(slot["role"] == "executor" for slot in agents))):
        raise OrchestratorError("native worker fallback needs explicit live settings and no executor session")

    def project_role(slot: dict[str, Any]) -> str:
        return "executor" if fallback and slot["role"] == "worker" else slot["role"]

    if any(project_role(agent) not in roles for agent in agents):
        raise OrchestratorError("available agent role is not declared by project configuration")
    efforts = role_efforts if role_efforts is not None else {"executor": "low", "orchestrator": "medium"}
    if any(role not in efforts or effort not in {"minimal", "low", "medium", "high", "xhigh"}
           for role, effort in efforts.items()):
        raise OrchestratorError("configured role effort map is invalid")
    planning_effort = request.get("planning_effort", "low")
    effort_order = {name: index for index, name in enumerate(PLAN_EFFORTS)}
    if planning_effort not in effort_order:
        raise OrchestratorError("planning_effort is invalid")
    complexity = request.get("complexity", "simple")
    if complexity not in {"simple", "complex"}:
        raise OrchestratorError("complexity must be simple or complex")
    if complexity == "simple":
        directions = [{"id": "primary", "depends_on": [], "required_effort": request.get("required_effort", "low")}]
    if not directions:
        raise OrchestratorError("complex plans require at least one direction")
    seen: set[str] = set()
    jobs = []
    for item in directions:
        if not isinstance(item, dict):
            raise OrchestratorError("each direction must be an object")
        job_id = item.get("id")
        deps = item.get("depends_on", [])
        if not isinstance(job_id, str) or not SAFE_ID.fullmatch(job_id) or job_id in seen:
            raise OrchestratorError("direction id is invalid or duplicated")
        if not isinstance(deps, list) or any(not isinstance(dep, str) for dep in deps):
            raise OrchestratorError("dependencies must be a list of direction ids")
        owner_role = item.get("role", "executor")
        if not isinstance(owner_role, str) or owner_role not in roles:
            raise OrchestratorError("direction owner role is not declared by project configuration")
        required_effort = item.get("required_effort", "low")
        if required_effort not in effort_order:
            raise OrchestratorError("direction required_effort is invalid")
        direction_task_id = _direction_task_id(task_id, job_id)
        seen.add(job_id)
        jobs.append({"id": job_id, "depends_on": list(dict.fromkeys(deps)), "role": owner_role,
                     "required_effort": required_effort,
                     "task_id": direction_task_id, "depth": 2 if complexity == "complex" else 1})
    if any(dep not in seen for job in jobs for dep in job["depends_on"]):
        raise OrchestratorError("dependency references an unknown direction")
    if any(item not in seen for item in (*completed, *held)):
        raise OrchestratorError("completed or held direction is not part of this plan")
    original_order = {job["id"]: index for index, job in enumerate(jobs)}
    pending = {job["id"]: set(job["depends_on"]) for job in jobs}
    topological: list[str] = []
    while pending:
        ready_ids = sorted(
            (job_id for job_id, deps in pending.items() if not deps),
            key=original_order.__getitem__,
        )
        if not ready_ids:
            return {
                "schema": SCHEMA, "task_id": task_id, "coordinator": "root",
                "complexity": complexity, "nested_delegation": nested,
                "delegation_mode": "root-coordinated", "max_depth": 3,
                "available_slots": available, "admitted": [], "queued": jobs,
                "blocker": "dependency cycle detected; no task was assigned",
            }
        for job_id in ready_ids:
            topological.append(job_id)
            del pending[job_id]
            for deps in pending.values():
                deps.discard(job_id)
    by_id = {job["id"]: job for job in jobs}
    jobs = [by_id[job_id] for job_id in topological]
    routes = routes or {}
    profiled = ("profile" in request or "inventory" in request or "lead_profile" in request
                or any("profile" in item for item in directions) or bool(routes))
    agent_slots = list(agents)
    if complexity == "simple" and not profiled:
        agent_slots = agent_slots[:1]
    completed_set = set(completed)
    held_set = set(held)
    ready = [job for job in jobs if job["id"] not in completed_set | held_set
             and all(dep in completed_set for dep in job["depends_on"])]
    assigned: list[dict[str, Any]] = []
    remaining = list(ready)

    def live_match(slot: dict[str, Any], route: dict[str, Any] | None, floor: str) -> bool:
        return bool(route and route["action"] in ("assign", "escalate")
                    and slot.get("model") == route["model"] and slot.get("effort") == route["effort"]
                    and effort_order[floor] <= effort_order[route["effort"]])

    def matches(slot: dict[str, Any], job: dict[str, Any]) -> bool:
        if job["role"] != project_role(slot):
            return False
        floor = _effort_floor(job["required_effort"], planning_effort)
        route = routes.get(job["id"])
        if route is None and not profiled:
            return effort_order[floor] <= effort_order[efforts[slot["role"]]]
        return live_match(slot, route, floor)

    lead = None
    if complexity == "complex" and nested and available >= 2 and "orchestrator" in roles:
        for slot in agent_slots:
            if slot["role"] != "orchestrator":
                continue
            if profiled and not live_match(slot, lead_route, _effort_floor("medium", planning_effort)):
                continue
            if not any(project_role(other) == "executor" and matches(other, job)
                       for other in agent_slots for job in ready):
                break
            lead = {"owner": slot["id"], "role": "orchestrator"}
            if profiled:
                lead.update(model=slot["model"], effort=slot["effort"])
            agent_slots.remove(slot)
            break

    for slot in agent_slots:
        matching_index = next((index for index, job in enumerate(remaining) if matches(slot, job)), None)
        if matching_index is None:
            continue
        job = remaining.pop(matching_index)
        effective_effort = _effort_floor(job["required_effort"], planning_effort)
        assignment = {**job, "owner": slot["id"], "owner_role": job["role"], "effort": effective_effort}
        if job["id"] in routes:
            assignment.update(model=slot["model"], effort=slot["effort"], session_role=slot["role"])
        assigned.append(assignment)
    admitted_ids = {job["id"] for job in assigned}
    queued = []
    for job in jobs:
        if job["id"] in completed_set or job["id"] in admitted_ids:
            continue
        if job["id"] in held_set:
            reason = "direction already active or stopped"
        elif not all(dep in completed_set for dep in job["depends_on"]):
            reason = "dependency not accepted"
        elif job["id"] in routes:
            route = routes[job["id"]]
            reason = route["reason"] if route["model"] is None else "no matching live model and effort"
        elif any(item["role"] == job["role"] for item in agent_slots):
            reason = "no role slot meets required effort"
        else:
            reason = "no matching live agent slot"
        queued.append({**job, "queue_reason": reason})
    blocker = None
    if available == 0:
        blocker = "no agent slots available; no task was assigned"
    elif not assigned:
        blocker = "no ready direction has a matching live agent slot"
    return {
        "schema": SCHEMA,
        "task_id": task_id,
        "coordinator": "root",
        "complexity": complexity,
        "nested_delegation": nested,
        "delegation_mode": "lead-with-executor" if lead else "root-coordinated",
        "max_depth": 3,
        "available_slots": available,
        "planning_effort": planning_effort,
        "lead": lead,
        "admitted": assigned,
        "queued": queued,
        "blocker": blocker,
    }


def _empty_registry(identity: dict[str, str]) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "repository_root": identity["root"], "claims": {}, "tasks": {},
        "plans": {}, "plan_tombstones": {}, "policy": {"observations": [], "decisions": []},
    }


def _registry_sections(data: dict[str, Any]) -> dict[str, Any]:
    """Add optional v1 sections in memory; old active v1 claims remain readable."""
    if "plans" not in data:
        data["plans"] = {}
    if "plan_tombstones" not in data:
        data["plan_tombstones"] = {}
    if "policy" not in data:
        data["policy"] = {"observations": [], "decisions": []}
    policy = data.get("policy")
    if (not isinstance(data["plans"], dict) or not isinstance(data["plan_tombstones"], dict)
            or not isinstance(policy, dict)
            or not isinstance(policy.get("observations"), list)
            or not isinstance(policy.get("decisions"), list)):
        raise OrchestratorError("registry plan or policy section is malformed")
    return data


def _load_registry(path: Path, identity: dict[str, str]) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return _empty_registry(identity)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise OrchestratorError("registry is not a private regular file owned by this user")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise OrchestratorError("registry is unreadable or malformed; no ownership was changed") from exc
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA
            or not isinstance(data.get("repository_root"), str)
            or not Path(data["repository_root"]).is_absolute()
            or not isinstance(data.get("claims"), dict) or not isinstance(data.get("tasks"), dict)):
        raise OrchestratorError("registry identity or schema mismatch")
    expected_directory = Path(identity["common_git_dir"]) / REGISTRY_DIR
    if path.parent != expected_directory:
        raise OrchestratorError("registry identity or schema mismatch")
    if data["repository_root"] != identity["root"]:
        current_root = Path(identity["root"]).resolve(strict=True)
        listed_roots: set[Path] = set()
        worktree_list = _git(current_root, "worktree", "list", "--porcelain", "-z")
        for field in worktree_list.split("\0"):
            if not field.startswith("worktree "):
                continue
            worktree = Path(field.removeprefix("worktree "))
            if not worktree.is_absolute():
                raise OrchestratorError("linked worktree identity is invalid")
            try:
                listed_roots.add(worktree.resolve(strict=True))
            except OSError:
                # Git can retain a prunable worktree record; it grants no access.
                continue
        if current_root not in listed_roots:
            raise OrchestratorError("registry is unavailable from an unregistered worktree")
    return _registry_sections(data)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime | None = None) -> str:
    return (value or _utcnow()).isoformat(timespec="seconds")


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str):
        raise OrchestratorError("registry timestamp is malformed")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise OrchestratorError("registry timestamp is malformed") from exc
    if parsed.tzinfo is None:
        raise OrchestratorError("registry timestamp has no timezone")
    return parsed.astimezone(timezone.utc)


def _direction_task_id(plan_id: str, direction_id: str) -> str:
    result = f"{plan_id}:{direction_id}"
    if ":" in plan_id or ":" in direction_id or not SAFE_ID.fullmatch(result):
        raise OrchestratorError("plan and direction IDs cannot form a safe task ID")
    return result


def _plan_definition(request: dict[str, Any]) -> dict[str, Any]:
    complexity = request.get("complexity", "simple")
    directions = request.get("directions", [])
    if complexity == "simple":
        directions = [{"id": "primary", "required_effort": request.get("required_effort", "low")}]
    definition = {
        "complexity": complexity,
        "nested_delegation": request.get("nested_delegation", False),
        "directions": [
            {"id": item["id"], "depends_on": list(dict.fromkeys(item.get("depends_on", []))),
             "role": item.get("role", "executor"),
             "required_effort": item.get("required_effort", "low"),
             **({"profile": metrics.policy.validate_profile(item.get("profile", request.get("profile")))}
                if "profile" in item or "profile" in request else {})}
            for item in directions
        ],
    }
    profiled = ("inventory" in request or "lead_profile" in request
                or any("model" in slot for slot in request.get("available_agents", []))
                or any("profile" in job for job in definition["directions"]))
    if profiled and any("profile" not in job for job in definition["directions"]):
        raise OrchestratorError("live inventory requires a profile for each direction")
    if complexity == "complex" and definition["nested_delegation"]:
        if "lead_profile" in request or "profile" in request:
            definition["lead_profile"] = metrics.policy.validate_profile(
                request.get("lead_profile", request.get("profile"))
            )
    return definition


def _direction_binding_matches(data: dict[str, Any], plan_id: str, direction_id: str,
                               direction: dict[str, Any]) -> bool:
    # Legacy segments could contain colons. A composite key alone cannot
    # prove ownership, even for an inactive task.
    task_id = f"{plan_id}:{direction_id}"
    if direction.get("task_id") != task_id:
        return False
    for section in ("tasks", "claims"):
        if task_id in data[section]:
            record = data[section][task_id]
            if (not isinstance(record, dict) or record.get("plan_id") != plan_id
                    or record.get("direction_id") != direction_id):
                return False
    return True


def _plan_retirement_blocker(data: dict[str, Any], plan_id: str,
                             plan: dict[str, Any]) -> str | None:
    if plan.get("coordinator", "root") != "root":
        return "plan is not owned by the root coordinator"
    if any(not isinstance(claim, dict) or claim.get("plan_id") == plan_id for claim in data["claims"].values()):
        return "plan has an active claim; owner credentials are required"
    directions = plan.get("directions")
    definition = plan.get("definition")
    jobs = definition.get("directions") if isinstance(definition, dict) else None
    if (not isinstance(directions, dict) or not directions or not isinstance(jobs, list)
            or len(jobs) != len(directions)
            or any(not isinstance(job, dict) or not isinstance(job.get("id"), str) for job in jobs)
            or {job["id"] for job in jobs} != directions.keys()):
        return "plan directions are malformed"
    for direction_id, direction in directions.items():
        if not isinstance(direction, dict) or direction.get("status") not in ("pending", "accepted", "stopped"):
            return "plan has an active or unresolved direction"
        if direction.get("assigned_owner") is not None:
            return "plan has an admitted direction that has not been claimed or released"
        if not _direction_binding_matches(data, plan_id, direction_id, direction):
            return "task binding does not match the exact plan and direction"
        task = data["tasks"].get(direction["task_id"])
        if task is not None and task.get("status") != "released":
            return "plan has an active or unresolved task record"
    return None


def _prune_plan_tombstones(data: dict[str, Any], now: datetime) -> None:
    tombstones = data["plan_tombstones"]
    if len(tombstones) > MAX_PLAN_TOMBSTONES or any(
        re.fullmatch(r"[0-9a-f]{64}", key) is None for key in tombstones
    ):
        raise OrchestratorError("registry plan tombstones are malformed or over capacity")
    data["plan_tombstones"] = {
        key: expires for key, expires in tombstones.items() if _parse_timestamp(expires) > now
    }


def _remove_retired_plan(data: dict[str, Any], plan_id: str, plan: dict[str, Any],
                         now: datetime) -> None:
    tombstones = data["plan_tombstones"]
    if len(tombstones) >= MAX_PLAN_TOMBSTONES:
        raise OrchestratorError("plan retirement tombstone limit reached; owner review is required")
    plan_hash = hashlib.sha256(plan_id.encode("utf-8")).hexdigest()
    if plan_hash in tombstones:
        raise OrchestratorError("plan ID is already retired")
    tombstones[plan_hash] = (now + PLAN_TTL).isoformat()
    for direction in plan["directions"].values():
        data["tasks"].pop(direction["task_id"], None)
    del data["plans"][plan_id]


def _reserve_plan_slot(data: dict[str, Any], now: datetime) -> None:
    """Under the registry lock, reclaim only a fully closed plan for a new ID."""
    plans = data["plans"]
    if len(plans) < MAX_PLAN_RECORDS:
        return
    candidates = []
    for plan_id, plan in plans.items():
        if _plan_retirement_blocker(data, plan_id, plan) is not None:
            continue
        # A normal terminal release removes the task. Even a released row may
        # carry an unfinished attempt or trial, so leave it for exact review.
        if (any(item["status"] not in {"accepted", "stopped"} for item in plan["directions"].values())
                or any(not isinstance(task, dict) or task.get("plan_id") == plan_id for task in data["tasks"].values())):
            continue
        candidates.append((_parse_timestamp(plan.get("created_at")), plan_id))
    if not candidates:
        raise OrchestratorError(
            "plan registry limit reached; retire one exact inactive plan or request owner review"
        )
    _, oldest = min(candidates)
    _remove_retired_plan(data, oldest, plans[oldest], now)


def _available_challenger(
    data: dict[str, Any], cohort: str, proof: dict[str, Any] | None, *, current: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Reserve at most one qualifying trial per cohort across live plans."""
    proof = metrics.policy.validate_challenger(proof)
    if proof is not None:
        for plan in data["plans"].values():
            for direction in plan["directions"].values():
                if (direction is not current and direction.get("cohort") == cohort
                        and direction.get("status") not in {"accepted", "stopped"}
                        and direction.get("assigned_owner") and direction.get("launch", {}).get("challenger")):
                    return None
    return proof


def _plan_task_request(identity: dict[str, str], request: dict[str, Any]) -> dict[str, Any]:
    """Persist a stable plan and refresh only its currently pending admissions."""
    allowed_roles = _configured_roles(Path(identity["root"]))
    role_efforts = _configured_efforts(Path(identity["root"]))
    plan_tasks(request, allowed_roles=allowed_roles, role_efforts=role_efforts)
    task_id = request.get("task_id")
    if not isinstance(task_id, str) or not SAFE_ID.fullmatch(task_id):
        raise OrchestratorError("task_id is invalid")
    definition = _plan_definition(request)
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        now = _utcnow()
        _prune_plan_tombstones(data, now)
        if len(data["plans"]) > MAX_PLAN_RECORDS:
            raise OrchestratorError("plan registry exceeds its bounded capacity")
        for old_id, old_plan in list(data["plans"].items()):
            if not SAFE_ID.fullmatch(old_id) or not isinstance(old_plan, dict):
                raise OrchestratorError("registry plan is malformed")
            if _parse_timestamp(old_plan.get("expires_at")) <= now:
                if old_id == task_id:
                    raise OrchestratorError("expired plan ID cannot be reused; request exact owner review")
                # Preserve unresolved ownership and count it against capacity.
                if (len(data["plan_tombstones"]) >= MAX_PLAN_TOMBSTONES
                        or _plan_retirement_blocker(data, old_id, old_plan) is not None):
                    continue
                _remove_retired_plan(data, old_id, old_plan, now)
        requested_hash = hashlib.sha256(task_id.encode("utf-8")).hexdigest()
        if requested_hash in data["plan_tombstones"]:
            raise OrchestratorError("expired plan ID cannot be reused during its bounded tombstone lifetime")
        record = data["plans"].get(task_id)
        if record is None:
            if (any("profile" not in job for job in definition["directions"])
                    or not any(metrics.approved_pairs(request.get("inventory", {})).values())):
                raise OrchestratorError("new plans require explicit profiles and a supported live inventory")
            _reserve_plan_slot(data, now)
            record = {
                "created_at": _timestamp(now), "expires_at": _timestamp(now + PLAN_TTL),
                "coordinator": "root",
                "definition": definition,
                "directions": {
                    item["id"]: {"task_id": _direction_task_id(task_id, item["id"]),
                                 "depends_on": item["depends_on"], "role": item["role"],
                                 "required_effort": item["required_effort"], "status": "pending"}
                    for item in definition["directions"]
                },
            }
            data["plans"][task_id] = record
        elif record.get("definition") != definition:
            raise OrchestratorError("plan ID is already bound to different directions; choose a new plan ID")
        accepted = [direction_id for direction_id, item in record["directions"].items()
                    if item.get("status") == "accepted"]
        held = [direction_id for direction_id, item in record["directions"].items()
                if item.get("status") not in {"pending", "accepted"}]
        decisions = data["policy"]["decisions"]
        planning_effort = _effort_floor(decisions[-1]["value"] if decisions else "low",
                                        request.get("planning_effort", "low"))
        routes = {}
        trials = set()
        offers = {"primary": request.get("challenger")}
        if definition["complexity"] == "complex":
            if "challenger" in request:
                raise OrchestratorError("supply challenger evidence on each complex direction")
            offers = {item["id"]: item.get("challenger") for item in request["directions"]}
        repairs = request.get("repairs", {})
        if not isinstance(repairs, dict) or set(repairs) - record["directions"].keys():
            raise OrchestratorError("invalid direction repair receipts")
        ledger = None
        for job in definition["directions"]:
            key = job["id"]
            direction = record["directions"][key]
            if not _direction_binding_matches(data, task_id, key, direction):
                raise OrchestratorError("task binding does not match the exact plan and direction")
            if direction["status"] != "pending" or "profile" not in job:
                continue
            # A refresh must revoke stale launch bindings even when nothing matches.
            direction.pop("assigned_owner", None)
            direction.pop("launch", None)
            if not all(dep in accepted for dep in job["depends_on"]):
                continue
            if ledger is None:
                ledger = _read_metrics(path, data)
                previous_count = len(ledger["decisions"])
            previous = data["tasks"].get(direction["task_id"], {}).get("measurement")
            floor = _effort_floor(planning_effort, job["required_effort"])
            cohort = metrics.policy.cohort_key(job["profile"], role=job["role"], floor=floor)
            proof = _available_challenger(data, cohort, offers[key], current=direction)
            routes[key] = metrics.recommend(
                ledger, job["profile"], request.get("inventory", {}), now,
                previous=previous, repair=repairs.get(key), floor=floor,
                role=job["role"], challenger=None if cohort in trials else proof,
            )
            if routes[key].get("challenger"):
                trials.add(cohort)
            direction.update(profile=job["profile"], cohort=routes[key]["cohort"])
        lead_route = None
        if ledger is not None and "lead_profile" in definition and request["available_slots"] >= 2:
            lead_route = metrics.recommend(
                ledger, definition["lead_profile"], request.get("inventory", {}), now,
                floor=_effort_floor("medium", planning_effort), role="orchestrator",
            )
        input_value = {**request, "planning_effort": planning_effort,
                       "completed_directions": accepted, "held_directions": held}
        plan = plan_tasks(input_value, allowed_roles=allowed_roles, role_efforts=role_efforts,
                          routes=routes, lead_route=lead_route)
        if ledger is not None:
            plan["routes"] = routes
            if lead_route is not None:
                plan["lead_route"] = lead_route
            if len(ledger["decisions"]) != previous_count:
                _save_metrics(path, ledger)
        for item in plan["admitted"]:
            direction = record["directions"][item["id"]]
            direction["assigned_owner"] = item["owner"]
            direction["role"] = item["owner_role"]
            direction["effort"] = item["effort"]
            direction["planning_effort"] = plan["planning_effort"]
            if "model" in item:
                direction["session_role"] = item["session_role"]
                route = routes[item["id"]]
                direction["launch"] = {
                    "model": item["model"], "effort": item["effort"], "decision_id": route["decision_id"],
                    "repair_sha256": repairs.get(item["id"]), "challenger": route.get("challenger"),
                    "floor": _effort_floor(planning_effort, item["required_effort"]),
                    "inventory": metrics.approved_pairs(request["inventory"]),
                }
        _write_registry(path, data)
        plan["plan_id"] = task_id
        plan["expires_at"] = record["expires_at"]
        return plan
    finally:
        os.close(fd)


def _read_metrics(path: Path, data: dict[str, Any]) -> dict[str, Any]:
    ledger = metrics.read(path)
    metrics.merge(ledger, data.get("metrics_pending", []))
    return ledger


def _save_metrics(path: Path, ledger: dict[str, Any]) -> None:
    _atomic_write(path.with_name(metrics.NAME), metrics.sealed(ledger))


def _write_registry(path: Path, data: dict[str, Any]) -> None:
    # Commit the authenticated transition and outbox together. Retrying a
    # rename after interruption cannot double-count or lose a review.
    _atomic_write(path, data)
    if data.get("metrics_pending"):
        try:
            _save_metrics(path, _read_metrics(path, data))
            del data["metrics_pending"]
            _atomic_write(path, data)
        except (ValueError, OSError):
            print("registry saved, metrics synchronization pending, inspect metrics-status", file=sys.stderr)


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".registry-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _locked_registry(identity: dict[str, str]):
    path = registry_path(identity)
    lock_path = path.with_suffix(".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise OrchestratorError("registry lock has unsafe identity or mode")
    fcntl.flock(fd, fcntl.LOCK_EX)
    return path, fd


def claim_task(identity: dict[str, str], task_id: str, owner: str, paths: list[str], contracts: list[str]) -> str:
    return _claim_task(identity, task_id, owner, paths, contracts)[0]


def claim_planned_task(
    identity: dict[str, str], task_id: str, owner: str, role: str, effort: str, plan_id: str,
    direction_id: str, reviewer: str, paths: list[str], contracts: list[str],
) -> tuple[str, str]:
    """Claim one admitted plan direction and assign its authenticated reviewer."""
    owner_token, reviewer_token = _claim_task(
        identity, task_id, owner, paths, contracts, role=role, plan_id=plan_id,
        direction_id=direction_id, reviewer=reviewer, effort=effort,
    )
    if reviewer_token is None:
        raise OrchestratorError("planned claim did not create its reviewer credential")
    return owner_token, reviewer_token


def _check_launch(
    path: Path, data: dict[str, Any], direction: dict[str, Any], current_roles: set[str],
) -> None:
    """Refuse an obsolete assignment after a policy change or a late regression."""
    launch = direction.get("launch")
    if not launch or direction["role"] not in current_roles:
        raise OrchestratorError("missing live launch binding, refresh the plan")
    ledger = _read_metrics(path, data)
    before = len(ledger["decisions"])
    hints = data["policy"]["decisions"]
    floor = _effort_floor(launch["floor"], hints[-1]["value"] if hints else "low")
    proof = _available_challenger(data, direction["cohort"], launch["challenger"], current=direction)
    result = metrics.recommend(
        ledger, direction["profile"], launch["inventory"], _utcnow(), role=direction["role"],
        previous=data["tasks"].get(direction["task_id"], {}).get("measurement"),
        floor=floor, challenger=proof, repair=launch["repair_sha256"],
    )
    if len(ledger["decisions"]) != before:
        _save_metrics(path, ledger)
    if (result["cohort"] != direction["cohort"]
            or any(result.get(key) != launch[key] for key in ("model", "effort", "decision_id", "challenger"))):
        raise OrchestratorError("launch recommendation changed, refresh the plan")


def _claim_task(
    identity: dict[str, str], task_id: str, owner: str, paths: list[str], contracts: list[str],
    *, role: str | None = None, plan_id: str | None = None,
    direction_id: str | None = None, reviewer: str | None = None, effort: str | None = None,
) -> tuple[str, str | None]:
    if not SAFE_ID.fullmatch(task_id) or not _valid_agent_id(owner):
        raise OrchestratorError("task_id or owner is invalid")
    if plan_id is not None:
        if reviewer == owner:
            raise OrchestratorError("claim owner cannot review delegated work")
        if (not SAFE_ID.fullmatch(plan_id) or not isinstance(direction_id, str)
                or not SAFE_ID.fullmatch(direction_id) or role is None or not SAFE_ID.fullmatch(role)
                or reviewer not in {"orchestrator", "/root"}
                or effort not in {"minimal", "low", "medium", "high", "xhigh"}):
            raise OrchestratorError("planned claim needs its exact role and assigned orchestrator reviewer")
    elif any(value is not None for value in (role, direction_id, reviewer, effort)):
        raise OrchestratorError("role and reviewer assignment require a persisted plan")
    normalized = sorted({_normalize_path(item) for item in paths})
    if len(normalized) > MAX_REPORT_ITEMS or any(len(item) > MAX_EVIDENCE_TEXT for item in normalized):
        raise OrchestratorError("claim contains too many or too-long paths")
    if any(not isinstance(key, str) or not SAFE_ID.fullmatch(key) for key in contracts):
        raise OrchestratorError("contract key is invalid")
    contract_keys = sorted({key.casefold() for key in contracts})
    if len(contract_keys) > MAX_REPORT_ITEMS:
        raise OrchestratorError("claim contains too many contract keys")
    if not normalized and not contract_keys:
        raise OrchestratorError("claim must include paths or shared contract keys")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        for existing_id, claim in data["claims"].items():
            if existing_id == task_id:
                raise OrchestratorError("task already has an active claim")
            collision = any(_overlap(left, right) for left in normalized for right in claim["paths"])
            collision = collision or bool(set(contract_keys) & set(claim["contracts"]))
            if collision:
                raise OrchestratorError(f"ownership conflict with task {existing_id}")
        if plan_id is not None:
            if task_id != _direction_task_id(plan_id, direction_id or ""):
                raise OrchestratorError("task ID does not match the plan direction")
            plan = data["plans"].get(plan_id)
            direction = plan.get("directions", {}).get(direction_id) if isinstance(plan, dict) else None
            if not isinstance(direction, dict) or direction.get("status") != "pending":
                raise OrchestratorError("plan direction is not pending and ready to claim")
            if not _direction_binding_matches(data, plan_id, direction_id, direction):
                raise OrchestratorError("task binding does not match the exact plan and direction")
            if (direction.get("assigned_owner") != owner or direction.get("role") != role
                    or direction.get("effort") != effort):
                raise OrchestratorError("claim owner and role do not match the latest admitted plan")
            if any(plan["directions"].get(dep, {}).get("status") != "accepted" for dep in direction["depends_on"]):
                raise OrchestratorError("plan dependencies are not accepted")
            if _parse_timestamp(plan.get("expires_at")) <= _utcnow():
                raise OrchestratorError("plan has expired; create a new plan ID")
            if direction.get("profile"):
                _check_launch(path, data, direction, _configured_roles(Path(identity["root"])))
        token = secrets.token_urlsafe(32)
        reviewer_token = secrets.token_urlsafe(32) if reviewer is not None else None
        claim_record = {
            "owner": owner, "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "paths": normalized, "contracts": contract_keys, "branch": identity["branch"],
            "head": identity["head"], "worktree": identity["root"], "reports": [], "revision_count": 0,
        }
        if plan_id is not None:
            claim_record.update({
                "plan_id": plan_id, "direction_id": direction_id, "owner_role": role,
                "session_role": direction.get("session_role", role),
                "reviewer": reviewer,
                "reviewer_token_sha256": hashlib.sha256((reviewer_token or "").encode()).hexdigest(),
                "report_scope_sha256": [],
            })
        data["claims"][task_id] = claim_record
        task = data["tasks"].get(task_id)
        if task is None:
            if len(data["tasks"]) >= MAX_TASK_RECORDS:
                raise OrchestratorError("task registry record limit reached; inspect or forget an exact released task")
            task = {"status": "assigned", "owner": owner, "revision_count": 0,
                    "assignment_count": 1, "history": []}
            data["tasks"][task_id] = task
        else:
            if task.get("status") not in {"released", "queued_for_reassignment"}:
                raise OrchestratorError("task is active or closed and cannot be claimed")
            if task["status"] == "released" and task.get("owner") != owner:
                raise OrchestratorError("released task can be reopened only by its previous owner")
            if task.get("assignment_count", 0) >= MAX_ASSIGNMENTS:
                raise OrchestratorError("task assignment limit reached")
            task["status"] = "assigned"
            task["owner"] = owner
            task["assignment_count"] += 1
        if plan_id is not None:
            task.update({"plan_id": plan_id, "direction_id": direction_id, "owner_role": role,
                         "reviewer": reviewer, "effort": effort,
                         "planning_effort": direction.get("planning_effort", "low")})
            direction["status"] = "assigned"
        metrics.start(task, claim_record, direction if plan_id is not None else {}, _utcnow())
        _write_registry(path, data)
        return token, reviewer_token
    finally:
        os.close(fd)


def bind_reviewer(
    identity: dict[str, str], task_id: str, owner: str, owner_token: str, reviewer: str,
) -> str:
    """Attach the project lead to a legacy active claim using owner proof."""
    if reviewer == owner:
        raise OrchestratorError("claim owner cannot review delegated work")
    if reviewer not in {"orchestrator", "/root"}:
        raise OrchestratorError("only the configured orchestrator role can review task claims")
    if reviewer == "orchestrator" and reviewer not in _configured_roles(Path(identity["root"])):
        raise OrchestratorError("assigned reviewer is not a configured project role")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = _authorized_claim(data, task_id, owner, owner_token)
        if claim.get("reviewer_token_sha256"):
            raise OrchestratorError("claim already has a reviewer; reassignment needs owner review")
        reviewer_token = secrets.token_urlsafe(32)
        claim["reviewer"] = reviewer
        claim["reviewer_token_sha256"] = hashlib.sha256(reviewer_token.encode()).hexdigest()
        claim.setdefault("report_scope_sha256", [])
        data["tasks"][task_id]["reviewer"] = reviewer
        _write_registry(path, data)
        return reviewer_token
    finally:
        os.close(fd)


def unbind_reviewer(identity: dict[str, str], task_id: str, owner: str, owner_token: str, reviewer_token: str) -> None:
    """Undo a just-created reviewer binding if its private file could not be written."""
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = _authorized_claim(data, task_id, owner, owner_token)
        reviewer = claim.get("reviewer", "orchestrator")
        _authorized_reviewer(claim, reviewer, reviewer_token)
        claim.pop("reviewer", None)
        claim.pop("reviewer_token_sha256", None)
        data["tasks"][task_id].pop("reviewer", None)
        _write_registry(path, data)
    finally:
        os.close(fd)


def _authorized_claim(data: dict[str, Any], task_id: str, owner: str, token: str) -> dict[str, Any]:
    claim = data["claims"].get(task_id)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not claim or claim["owner"] != owner or not secrets.compare_digest(claim["token_sha256"], digest):
        raise OrchestratorError("claim ownership proof failed")
    return claim


def _authorized_reviewer(claim: dict[str, Any], reviewer: str, token: str, *, releasing: bool = False) -> None:
    if not releasing and reviewer == claim.get("owner"):
        raise OrchestratorError("claim owner cannot review delegated work")
    expected = claim.get("reviewer_token_sha256")
    digest = hashlib.sha256(token.encode()).hexdigest()
    if (claim.get("reviewer") != reviewer or not isinstance(expected, str)
            or not secrets.compare_digest(expected, digest)):
        raise OrchestratorError("reviewer ownership proof failed")


def _scope_digest(identity: dict[str, str], paths: list[str]) -> str:
    """Hash only exact claimed paths; refuse symlinks, special files and races."""
    root = Path(identity["root"])
    entries: list[tuple[str, Path, str]] = []
    total_bytes = 0

    def add_path(relative: str, target: Path) -> None:
        nonlocal total_bytes
        if len(entries) >= MAX_SCOPE_ENTRIES:
            raise OrchestratorError("claimed source scope exceeds the bounded entry limit")
        current = root
        info: os.stat_result | None = None
        for part in PurePosixPath(relative).parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                entries.append((relative, target, "missing"))
                return
            if stat.S_ISLNK(info.st_mode):
                raise OrchestratorError("claimed path contains a symlink; scope binding refused")
        if info is None:
            raise OrchestratorError("claimed path is empty")
        if stat.S_ISREG(info.st_mode):
            total_bytes += info.st_size
            if total_bytes > MAX_SCOPE_BYTES:
                raise OrchestratorError("claimed source scope exceeds the bounded byte limit")
            entries.append((relative, target, "file"))
            return
        if not stat.S_ISDIR(info.st_mode):
            raise OrchestratorError("claimed source scope contains a special file")
        entries.append((relative, target, "directory"))
        try:
            with os.scandir(target) as iterator:
                children = sorted(iterator, key=lambda item: item.name)
            after_scan = target.lstat()
        except OSError as exc:
            raise OrchestratorError("claimed source scope cannot be enumerated") from exc
        if (info.st_dev, info.st_ino, info.st_mtime_ns) != (
            after_scan.st_dev, after_scan.st_ino, after_scan.st_mtime_ns,
        ):
            raise OrchestratorError("claimed directory changed while source scope was enumerated")
        for child in children:
            child_path = PurePosixPath(relative) / child.name
            if child.is_symlink():
                raise OrchestratorError("claimed path contains a symlink; scope binding refused")
            add_path(child_path.as_posix(), Path(child.path))

    for relative in sorted(set(paths)):
        add_path(relative, root / Path(*PurePosixPath(relative).parts))
    if len(entries) > MAX_SCOPE_ENTRIES:
        raise OrchestratorError("claimed source scope exceeds the bounded entry limit")
    digest = hashlib.sha256()
    for relative, target, kind in sorted(entries, key=lambda row: row[0]):
        digest.update(kind.encode("ascii") + b"\0" + relative.encode("utf-8") + b"\0")
        if kind != "file":
            continue
        try:
            before = target.lstat()
            fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                os.close(fd)
                raise OrchestratorError("claimed file changed while source scope was opened")
            content_hash = hashlib.sha256()
            size = 0
            with os.fdopen(fd, "rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_SCOPE_BYTES:
                        raise OrchestratorError("claimed source scope exceeds the bounded byte limit")
                    content_hash.update(chunk)
                after = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
            ) or size != opened.st_size:
                raise OrchestratorError("claimed file changed while source scope was hashed")
        except OSError as exc:
            raise OrchestratorError("claimed source scope could not be hashed") from exc
        digest.update(content_hash.digest())
    return digest.hexdigest()


def report_task(identity: dict[str, str], task_id: str, owner: str, token: str, report: dict[str, Any]) -> str:
    required = {"status", "summary", "source_sha", "evidence", "checks", "risks", "blocker", "next"}
    if set(report) != required or report["status"] not in {"completed", "blocked", "failed"}:
        raise OrchestratorError("report must match the closed report schema")
    if (not isinstance(report["summary"], str) or not report["summary"].strip()
            or not HEX_SHA.fullmatch(str(report["source_sha"]))
            or not isinstance(report["evidence"], list) or not isinstance(report["checks"], list)
            or not isinstance(report["risks"], list)
            or (report["blocker"] is not None and not isinstance(report["blocker"], str))
            or not isinstance(report["next"], str)):
        raise OrchestratorError("report summary, evidence or checks have invalid types")
    for item in report["evidence"]:
        if (not isinstance(item, dict) or set(item) != {"kind", "value"}
                or item["kind"] not in {"command", "receipt"}
                or not isinstance(item["value"], str) or not item["value"].strip()
                or len(item["value"]) > MAX_EVIDENCE_TEXT):
            raise OrchestratorError("evidence must identify a concrete command or receipt")
    if len(report["evidence"]) > MAX_REPORT_ITEMS or len(report["checks"]) > MAX_REPORT_ITEMS or len(report["risks"]) > MAX_REPORT_ITEMS:
        raise OrchestratorError("report contains too many evidence, check or risk items")
    if any(not isinstance(value, str) or len(value) > MAX_REPORT_TEXT for value in (
        report["summary"], report["next"], report["blocker"] or "", *report["risks"],
    )):
        raise OrchestratorError("report text exceeds its bounded length")
    for check in report["checks"]:
        if (not isinstance(check, dict) or check.get("status") not in {"passed", "failed", "skipped"}
                or not isinstance(check.get("name"), str) or not check["name"].strip()
                or set(check) not in ({"name", "status", "command"}, {"name", "status", "receipt"})):
            raise OrchestratorError("each check needs a concrete command or receipt binding")
        binding = check.get("command", check.get("receipt"))
        if not isinstance(binding, str) or not binding.strip() or len(binding) > MAX_EVIDENCE_TEXT:
            raise OrchestratorError("check command or receipt binding is empty")
    if report["status"] == "completed" and (not report["checks"] or not report["evidence"]):
        raise OrchestratorError("completed reports require checks and evidence")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = _authorized_claim(data, task_id, owner, token)
        task = data["tasks"].get(task_id, {})
        previous_scopes = claim.get("report_scope_sha256", [])
        legacy_report_refresh = (
            task.get("status") == "reported" and bool(claim.get("reviewer_token_sha256"))
            and len(previous_scopes) < len(claim.get("reports", []))
        )
        if task.get("status") != "assigned" and not legacy_report_refresh:
            raise OrchestratorError("task is not awaiting an executor report")
        if claim["worktree"] != identity["root"] or claim["branch"] != identity["branch"]:
            raise OrchestratorError("report came from a different worktree or branch")
        if report["source_sha"] != identity["head"] or claim["head"] != identity["head"]:
            raise OrchestratorError("report source SHA does not match the current worktree HEAD")
        scope_digest = _scope_digest(identity, claim["paths"])
        if not legacy_report_refresh and len(claim["reports"]) >= MAX_REPORTS_PER_CLAIM:
            raise OrchestratorError("claim report limit reached; lead must stop or reassign")
        safe_report = {key: report[key] for key in sorted(required)}
        if legacy_report_refresh:
            claim["reports"][-1] = safe_report
            claim.setdefault("report_scope_sha256", []).append(scope_digest)
        else:
            claim["reports"].append(safe_report)
            claim.setdefault("report_scope_sha256", []).append(scope_digest)
        task["status"] = "reported"
        if claim.get("plan_id"):
            data["plans"][claim["plan_id"]]["directions"][claim["direction_id"]]["status"] = "reported"
        _write_registry(path, data)
        return "reported"
    finally:
        os.close(fd)


def review_task(
    identity: dict[str, str], task_id: str, reviewer: str, decision: str,
    source_sha: str, feedback: str, reviewer_token: str,
    *, measurements: dict[str, Any] | None = None,
) -> str:
    if decision not in {"accept", "revise", "reassign", "stop"}:
        raise OrchestratorError("decision is invalid")
    if (not _valid_agent_id(reviewer) or not HEX_SHA.fullmatch(source_sha)
            or len(feedback.strip()) < 20 or len(feedback) > MAX_REPORT_TEXT):
        raise OrchestratorError("review requires reviewer, exact source SHA and concrete feedback")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = data["claims"].get(task_id)
        task = data["tasks"].get(task_id)
        if not claim or not task or task["status"] != "reported" or not claim["reports"]:
            raise OrchestratorError("task has no report awaiting review")
        _authorized_reviewer(claim, reviewer, reviewer_token)
        if (claim.get("worktree") != identity["root"] or claim.get("branch") != identity["branch"]
                or claim.get("head") != identity["head"]):
            raise OrchestratorError("review came from a different worktree or branch")
        latest = claim["reports"][-1]
        if latest["source_sha"] != source_sha:
            raise OrchestratorError("review source SHA does not match the latest report")
        if source_sha != identity["head"]:
            raise OrchestratorError("review HEAD does not match the reported source SHA")
        scope_digests = claim.get("report_scope_sha256", [])
        if len(scope_digests) != len(claim["reports"]):
            raise OrchestratorError("report has no source-scope binding; submit a fresh report")
        current_scope_digest = _scope_digest(identity, claim["paths"])
        if not secrets.compare_digest(scope_digests[-1], current_scope_digest):
            raise OrchestratorError("claimed source files changed after the report")
        if decision == "accept" and (
            latest["status"] != "completed"
            or any(item["status"] != "passed" for item in latest["checks"])
        ):
            raise OrchestratorError("failed, skipped or incomplete checks cannot be accepted")
        if decision == "revise":
            task["revision_count"] += 1
            claim["revision_count"] = task["revision_count"]
            if task["revision_count"] > MAX_REVISIONS:
                task["status"] = "stopped"
                decision = "stop"
            else:
                task["status"] = "assigned"
        elif decision == "accept":
            task["status"] = "accepted"
        elif decision == "reassign":
            task["status"] = "queued_for_reassignment"
        else:
            task["status"] = "stopped"
        claim["review"] = {"reviewer": reviewer, "decision": decision, "source_sha": source_sha, "feedback": feedback}
        report = claim["reports"][-1]
        task.setdefault("history", []).append({
            "owner": claim["owner"],
            "report_sha256": hashlib.sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "decision": decision,
            "revision_count": task["revision_count"],
        })
        if len(task["history"]) > MAX_ASSIGNMENTS:
            task["history"] = task["history"][-MAX_ASSIGNMENTS:]
        if claim.get("plan_id"):
            direction = data["plans"][claim["plan_id"]]["directions"][claim["direction_id"]]
            if decision == "accept":
                direction["status"] = "accepted"
            elif decision == "reassign":
                direction["status"] = "pending"
            elif decision == "stop":
                direction["status"] = "stopped"
            if decision == "accept":
                direction["accepted_at"] = _timestamp()
                direction.pop("assigned_owner", None)
            elif decision in {"reassign", "stop"}:
                direction.pop("assigned_owner", None)
        metrics.finish(data, task, claim, decision, _utcnow(), measurements)
        _write_registry(path, data)
        return decision
    finally:
        os.close(fd)


def release_task(
    identity: dict[str, str], task_id: str, owner: str, token: str,
    reviewer: str | None = None, reviewer_token: str | None = None,
) -> None:
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = _authorized_claim(data, task_id, owner, token)
        if claim.get("reviewer_token_sha256"):
            if reviewer is None or reviewer_token is None:
                raise OrchestratorError("release requires the assigned reviewer secret")
            _authorized_reviewer(claim, reviewer, reviewer_token, releasing=True)
        task = data["tasks"][task_id]
        if task["status"] in {"accepted", "stopped"}:
            del data["tasks"][task_id]
        elif task["status"] not in {"queued_for_reassignment"}:
            metrics.finish(data, task, claim, "release", _utcnow())
            task["status"] = "released"
        if claim.get("plan_id"):
            direction = data["plans"][claim["plan_id"]]["directions"][claim["direction_id"]]
            if direction.get("status") not in {"accepted", "stopped", "pending"}:
                direction["status"] = "pending"
                direction.pop("assigned_owner", None)
        del data["claims"][task_id]
        _write_registry(path, data)
    finally:
        os.close(fd)


def forget_task(identity: dict[str, str], task_id: str, owner: str) -> None:
    """Explicitly remove one exact inactive task continuity record."""
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        task = data["tasks"].get(task_id)
        if task is None or task.get("owner") != owner or task.get("status") not in {"released", "queued_for_reassignment"}:
            raise OrchestratorError("only the exact owner's inactive task record can be forgotten")
        if task_id in data["claims"]:
            raise OrchestratorError("active task ownership cannot be forgotten")
        if task.get("measurement", {}).get("profile"):
            direction = data["plans"][task["plan_id"]]["directions"][task["direction_id"]]
            if direction["status"] != "pending" or direction.get("assigned_owner") is not None:
                raise OrchestratorError("cannot forget an admitted or active direction")
            # Forgetting continuity must never reopen the same direction with
            # a fresh trial budget or erase its failed cost from assessments.
            direction["status"] = "stopped"
        del data["tasks"][task_id]
        _write_registry(path, data)
    finally:
        os.close(fd)


def forget_plan(identity: dict[str, str], plan_id: str, owner: str,
                expected_plan_sha256: str) -> str:
    """Retire one exact, unexpired, fully inactive plan and tombstone its ID."""
    if not SAFE_ID.fullmatch(plan_id) or owner != "root":
        raise OrchestratorError("plan retirement requires the exact root coordinator and plan ID")
    if re.fullmatch(r"[0-9a-f]{64}", expected_plan_sha256) is None:
        raise OrchestratorError("expected plan digest is invalid")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        plan = data["plans"].get(plan_id)
        if not isinstance(plan, dict):
            raise OrchestratorError("exact plan is unavailable")
        plan_digest = hashlib.sha256(
            json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if plan_digest != expected_plan_sha256:
            raise OrchestratorError("exact plan changed since status review")
        # Older plans predate the persisted coordinator field. The plan CLI has
        # always assigned root as the project coordinator, so that legacy value
        # is still exact and does not authorize removal of any task claim.
        if plan.get("coordinator", "root") != owner:
            raise OrchestratorError("exact plan is not owned by the root coordinator")
        now = _utcnow()
        if _parse_timestamp(plan.get("expires_at")) <= now:
            raise OrchestratorError("expired plans are retired only by the bounded expiry path")
        blocker = _plan_retirement_blocker(data, plan_id, plan)
        if blocker is not None:
            raise OrchestratorError(blocker)
        _prune_plan_tombstones(data, now)
        _remove_retired_plan(data, plan_id, plan, now)
        _write_registry(path, data)
        return plan_digest
    finally:
        os.close(fd)


def task_summary(identity: dict[str, str], task_id: str) -> dict[str, Any]:
    path, fd = _locked_registry(identity)
    try:
        task = _load_registry(path, identity)["tasks"].get(task_id)
        if task is None:
            raise OrchestratorError("task state is unavailable")
        return {key: task[key] for key in ("status", "owner", "revision_count", "assignment_count", "history") if key in task}
    finally:
        os.close(fd)


def task_status(identity: dict[str, str], task_id: str) -> dict[str, Any]:
    """Return a bounded inventory for one exact task or plan ID."""
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = data["claims"].get(task_id)
        task = data["tasks"].get(task_id)
        plan = data["plans"].get(task_id)
        if claim is None and task is None and plan is None:
            raise OrchestratorError("exact task or plan state is unavailable")
        if claim is not None:
            latest = claim["reports"][-1] if claim.get("reports") else None
            scopes = claim.get("report_scope_sha256", [])
            return {
                "task_id": task_id,
                "outcome_id": task.get("measurement", {}).get("id") if task else None,
                "status": task.get("status") if task else "claim-without-task-record",
                "owner": claim.get("owner"), "owner_role": claim.get("owner_role"),
                "session_role": claim.get("session_role", claim.get("owner_role")),
                "reviewer": claim.get("reviewer"), "branch": claim.get("branch"),
                "worktree": claim.get("worktree"), "head": claim.get("head"),
                "paths": claim.get("paths", []), "contracts": claim.get("contracts", []),
                "plan_id": claim.get("plan_id"), "direction_id": claim.get("direction_id"),
                "report_count": len(claim.get("reports", [])),
                "latest_report_sha256": hashlib.sha256(
                    json.dumps(latest, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest() if latest else None,
                "latest_scope_sha256": scopes[-1] if scopes else None,
            }
        if plan is not None:
            return {
                "plan_id": task_id, "created_at": plan.get("created_at"),
                "expires_at": plan.get("expires_at"),
                "plan_sha256": hashlib.sha256(
                    json.dumps(plan, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest(),
                "directions": [
                    {"id": direction_id, **{
                        key: value for key, value in item.items()
                        if key in {"task_id", "depends_on", "role", "required_effort", "status", "accepted_at"}
                    }}
                    for direction_id, item in sorted(plan.get("directions", {}).items())
                ],
            }
        return {key: task[key] for key in (
            "task_id", "status", "owner", "owner_role", "reviewer", "plan_id", "direction_id",
            "revision_count", "assignment_count", "history",
        ) if key in task}
    finally:
        os.close(fd)


def record_policy_observation(
    identity: dict[str, str], task_id: str, reviewer: str, reviewer_token: str,
    elapsed_seconds: float | None, measured_cost: float | None, receipt: str,
) -> dict[str, Any]:
    """Record one reviewed task observation; missing measurements remain null."""
    for label, value in (("elapsed_seconds", elapsed_seconds), ("measured_cost", measured_cost)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value) or value < 0):
            raise OrchestratorError(f"{label} must be a nonnegative measured value or null")
    if not isinstance(receipt, str) or not receipt.strip() or len(receipt) > MAX_EVIDENCE_TEXT:
        raise OrchestratorError("observation needs a bounded measurement receipt")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = data["claims"].get(task_id)
        task = data["tasks"].get(task_id)
        if not claim or not task or task.get("status") not in {"accepted", "stopped"}:
            raise OrchestratorError("observation requires a reviewed terminal task")
        _authorized_reviewer(claim, reviewer, reviewer_token)
        if (claim.get("worktree") != identity["root"] or claim.get("branch") != identity["branch"]
                or not claim.get("reports") or claim["reports"][-1].get("source_sha") != identity["head"]):
            raise OrchestratorError("observation source no longer matches the reviewed task")
        scopes = claim.get("report_scope_sha256", [])
        if len(scopes) != len(claim["reports"]) or not secrets.compare_digest(
            scopes[-1], _scope_digest(identity, claim["paths"]),
        ):
            raise OrchestratorError("observation source files changed after review")
        report = claim["reports"][-1] if claim.get("reports") else None
        if report is None:
            raise OrchestratorError("reviewed task has no source report")
        report_digest = hashlib.sha256(json.dumps(
            report, sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        observation_id = hashlib.sha256(
            f"{task_id}:{report_digest}:{receipt}".encode("utf-8")
        ).hexdigest()[:20]
        observations = data["policy"]["observations"]
        if any(item.get("id") == observation_id for item in observations):
            raise OrchestratorError("this task report already has a policy observation")
        plan = data["plans"].get(claim.get("plan_id"), {})
        observation = {
            "id": observation_id, "task_id": task_id, "task_class": plan.get("definition", {}).get("complexity", "unknown"),
            "setting": "planning_effort", "value": task.get("planning_effort", "low"),
            "outcome": report["status"], "first_pass": task.get("revision_count", 0) == 0,
            "revisions": task.get("revision_count", 0), "elapsed_seconds": elapsed_seconds,
            "measured_cost": measured_cost, "source_sha": report["source_sha"],
            "receipt": receipt, "created_at": _timestamp(),
        }
        observations.append(observation)
        del observations[:-MAX_POLICY_OBSERVATIONS]
        _write_registry(path, data)
        return {key: observation[key] for key in ("id", "setting", "value", "outcome", "first_pass", "revisions")}
    finally:
        os.close(fd)


def decide_policy(
    identity: dict[str, str], value: str, reason: str, observation_ids: list[str],
    rollback_value: str, rollback_condition: str,
) -> dict[str, Any]:
    """Record an explicit, evidence-backed planning hint with a manual rollback."""
    permitted = {"low", "medium"}
    if value not in permitted or rollback_value not in permitted:
        raise OrchestratorError("planning effort decision must stay within low/medium")
    if (not isinstance(reason, str) or len(reason.strip()) < 20 or len(reason) > MAX_REPORT_TEXT
            or not isinstance(rollback_condition, str) or len(rollback_condition.strip()) < 40
            or len(rollback_condition) > MAX_REPORT_TEXT):
        raise OrchestratorError("policy decision needs a reason and concrete manual rollback condition")
    if not isinstance(observation_ids, list) or len(set(observation_ids)) < 3:
        raise OrchestratorError("policy decision needs at least three distinct observations")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        policy = data["policy"]
        observations = {item.get("id"): item for item in policy["observations"]}
        selected = [observations.get(item) for item in observation_ids]
        if any(item is None for item in selected):
            raise OrchestratorError("policy decision references an unknown observation")
        if (any(item.get("setting") != "planning_effort" for item in selected)
                or len({item.get("task_id") for item in selected}) != len(selected)):
            raise OrchestratorError("policy observations have different settings")
        if len({item.get("task_class") for item in selected}) != 1:
            raise OrchestratorError("policy observations are not from comparable task classes")
        decisions = policy["decisions"]
        current = decisions[-1]["value"] if decisions else "low"
        if rollback_value != current:
            raise OrchestratorError("rollback value must equal the current planning recommendation")
        now = _utcnow()
        if decisions and now - _parse_timestamp(decisions[-1]["created_at"]) < POLICY_COOLDOWN:
            raise OrchestratorError("planning recommendation cooldown is still active")
        decision_id = hashlib.sha256(
            json.dumps([value, reason, observation_ids, _timestamp(now)], separators=(",", ":")).encode()
        ).hexdigest()[:20]
        decision = {
            "id": decision_id, "setting": "planning_effort", "previous_value": current,
            "value": value, "reason": reason, "observation_ids": observation_ids,
            "rollback_value": rollback_value, "rollback_condition": rollback_condition,
            "created_at": _timestamp(now),
        }
        decisions.append(decision)
        del decisions[:-MAX_POLICY_DECISIONS]
        _write_registry(path, data)
        return {
            key: decision[key] for key in ("id", "setting", "previous_value", "value", "created_at")
        } | {
            "rollback_command": (
                "python3 tools/platform_orchestrator_tasks.py policy-rollback --decision-id "
                f"{decision_id} --reason 'Reviewed regression; restore the previous planning effort.'"
            ),
        }
    finally:
        os.close(fd)


def rollback_policy(identity: dict[str, str], decision_id: str, reason: str) -> dict[str, Any]:
    """Explicitly restore the prior planner hint for one exact latest decision."""
    if not SAFE_ID.fullmatch(decision_id) or not isinstance(reason, str) or len(reason.strip()) < 20:
        raise OrchestratorError("policy rollback needs the exact decision ID and a concrete reason")
    if len(reason) > MAX_REPORT_TEXT:
        raise OrchestratorError("policy rollback reason is too long")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        decisions = data["policy"]["decisions"]
        if not decisions or decisions[-1].get("id") != decision_id:
            raise OrchestratorError("only the latest exact policy decision can be rolled back")
        current = decisions[-1]
        now = _timestamp()
        rollback_id = hashlib.sha256(f"rollback:{decision_id}:{reason}".encode()).hexdigest()[:20]
        rollback = {
            "id": rollback_id, "setting": "planning_effort", "previous_value": current["value"],
            "value": current["previous_value"], "reason": reason,
            "rollback_of": decision_id, "created_at": now,
        }
        decisions.append(rollback)
        del decisions[:-MAX_POLICY_DECISIONS]
        _write_registry(path, data)
        return {key: rollback[key] for key in ("id", "rollback_of", "previous_value", "value", "created_at")}
    finally:
        os.close(fd)


def show_report_task(identity: dict[str, str], task_id: str, reviewer: str, reviewer_token: str) -> dict[str, Any]:
    """Return the active latest report only to its assigned reviewer."""
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = data["claims"].get(task_id)
        task = data["tasks"].get(task_id)
        if not claim or not task or task.get("status") != "reported" or not claim.get("reports"):
            raise OrchestratorError("task has no active report awaiting review")
        _authorized_reviewer(claim, reviewer, reviewer_token)
        if claim.get("worktree") != identity["root"] or claim.get("branch") != identity["branch"]:
            raise OrchestratorError("report view came from a different worktree or branch")
        scope_digests = claim.get("report_scope_sha256", [])
        if len(scope_digests) != len(claim["reports"]):
            raise OrchestratorError("report has no source-scope binding; owner must submit a fresh report")
        current = _scope_digest(identity, claim["paths"])
        if not secrets.compare_digest(scope_digests[-1], current):
            raise OrchestratorError("claimed source files changed after the report")
        report = claim["reports"][-1]
        return {
            "task_id": task_id, "owner": claim["owner"], "reviewer": reviewer,
            "owner_role": claim.get("owner_role"), "branch": claim["branch"],
            "session_role": claim.get("session_role", claim.get("owner_role")),
            "worktree": claim["worktree"], "head": claim["head"],
            "paths": claim.get("paths", []), "contracts": claim.get("contracts", []),
            "plan_id": claim.get("plan_id"), "direction_id": claim.get("direction_id"),
            "report": report, "report_sha256": hashlib.sha256(
                json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(), "scope_sha256": scope_digests[-1],
        }
    finally:
        os.close(fd)


def remove_exact_secret(secret_file: Path, token: str) -> bool:
    """Remove only a private regular file that still contains this exact token."""
    try:
        fd = os.open(secret_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            os.close(fd)
            return False
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            content = stream.read(4096).strip()
        if not secrets.compare_digest(content, token):
            return False
        current = secret_file.lstat()
        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
            return False
        secret_file.unlink()
        return True
    except (OSError, UnicodeError):
        return False


def _validate_secret_path(secret_file: Path, identity: dict[str, str]) -> Path:
    target = secret_file.absolute()
    parent = target.parent
    try:
        parent_info = parent.lstat()
    except OSError as exc:
        raise OrchestratorError("secret file parent is unavailable") from exc
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o077):
        raise OrchestratorError("secret file parent must be a private owned directory")
    resolved_parent = parent.resolve(strict=True)
    root = Path(identity["root"])
    if resolved_parent == root or resolved_parent.is_relative_to(root):
        raise OrchestratorError("secret file must be outside the repository")
    worktree_text = _git(root, "worktree", "list", "--porcelain")
    for line in worktree_text.splitlines():
        if not line.startswith("worktree "):
            continue
        worktree = Path(line.removeprefix("worktree ")).resolve(strict=True)
        if resolved_parent == worktree or resolved_parent.is_relative_to(worktree):
            raise OrchestratorError("secret file must be outside every linked worktree")
    return resolved_parent / target.name


def _read_secret(secret_file: Path, identity: dict[str, str]) -> str:
    path = _validate_secret_path(secret_file, identity)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            os.close(fd)
            raise OrchestratorError("secret file has unsafe identity or mode")
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            token = stream.read(1024).strip()
    except (OSError, UnicodeError) as exc:
        raise OrchestratorError("secret file is unavailable") from exc
    if not token:
        raise OrchestratorError("secret file is empty")
    return token


def check_contracts(repo_root: Path) -> list[str]:
    """Expose the small deterministic contract required by the CI aggregator."""
    issues: list[str] = []
    expected = {
        "plan_tasks", "claim_task", "claim_planned_task", "bind_reviewer", "report_task",
        "show_report_task", "review_task", "release_task", "task_status",
        "record_policy_observation", "decide_policy", "rollback_policy", "forget_plan", "check_contracts",
    }
    if not expected.issubset(globals()):
        issues.append("orchestrator task helper is missing a public API")
    if (MAX_REVISIONS != 3 or MAX_ASSIGNMENTS != 5 or MAX_TASK_RECORDS != 64
            or MAX_REPORTS_PER_CLAIM != 4 or MAX_PLAN_RECORDS != 64
            or MAX_PLAN_TOMBSTONES != 1920
            or PLAN_TTL != timedelta(days=30) or MAX_POLICY_OBSERVATIONS != 64
            or MAX_POLICY_DECISIONS != 32 or POLICY_COOLDOWN != timedelta(days=7)
            or REGISTRY_DIR != "codex-agent-tasks"):
        issues.append("orchestrator task helper changed its bounded registry contract")
    if not (repo_root / "platform/tools/platform_orchestrator_tasks.py").is_file():
        issues.append("orchestrator task helper is missing from the repository")
    return issues


def _read_json(stream: Any) -> dict[str, Any]:
    try:
        value = json.load(stream)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise OrchestratorError("input is not valid JSON") from exc
    if not isinstance(value, dict):
        raise OrchestratorError("input must be a JSON object")
    return value


def _write_secret_file(path: Path, token: str) -> Path:
    if path.exists() or path.is_symlink():
        raise OrchestratorError("secret file already exists; refusing to overwrite it")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(token + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def _metrics_command(identity: dict[str, str], args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "recommend":
        with (sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")) as stream:
            request = _read_json(stream)
        if set(request) - {"profile", "inventory", "previous_outcome_id", "repair_sha256",
                           "required_effort", "planning_effort", "role", "challenger"}:
            raise OrchestratorError("invalid recommendation request")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        ledger = _read_metrics(path, data)
        decisions = ledger["decisions"]
        before = len(decisions)
        if args.command == "metrics-status":
            return {**ledger, "pending": len(data.get("metrics_pending", [])),
                    "assessments": metrics.policy.assessments(metrics.observations(ledger), decisions)}
        if args.command == "metrics-followup":
            result = metrics.followup(ledger, args.outcome_id, args.regression == "yes", args.receipt_sha256)
        elif args.command == "metrics-rollback":
            result = metrics.policy.rollback_decision(decisions, args.decision_id, now=_utcnow())
            decisions.append(result)
        else:
            previous = None
            if "previous_outcome_id" in request:
                previous = next((row for row in ledger["outcomes"]
                                 if row["id"] == request["previous_outcome_id"]), None)
                if previous is None:
                    raise OrchestratorError("unknown previous outcome")
            hints = data["policy"]["decisions"]
            floor = _effort_floor(hints[-1]["value"] if hints else "low",
                                  request.get("required_effort", "low"), request.get("planning_effort", "low"))
            role = request.get("role", "executor")
            if not isinstance(role, str) or role not in _configured_roles(Path(identity["root"])):
                raise OrchestratorError("recommendation requires a configured project role")
            cohort = metrics.policy.cohort_key(request.get("profile"), role=role, floor=floor)
            result = metrics.recommend(
                ledger, request.get("profile"), request.get("inventory", {}), _utcnow(),
                previous=previous, repair=request.get("repair_sha256"), floor=floor,
                role=role, challenger=_available_challenger(data, cohort, request.get("challenger")),
            )
        if len(decisions) != before or (args.command == "metrics-followup" and result["changed"]):
            _save_metrics(path, ledger)
        return result
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--input", default="-")
    commands.add_parser("recommend").add_argument("--input", default="-")
    commands.add_parser("metrics-status")
    commands.add_parser("metrics-rollback").add_argument("--decision-id", required=True)
    followup = commands.add_parser("metrics-followup")
    followup.add_argument("--outcome-id", required=True)
    followup.add_argument("--regression", choices=("yes", "no"), required=True)
    followup.add_argument("--receipt-sha256", required=True)
    claim = commands.add_parser("claim")
    claim.add_argument("--task-id", required=True)
    claim.add_argument("--plan-id", required=True)
    claim.add_argument("--direction-id", required=True)
    claim.add_argument("--owner", required=True)
    claim.add_argument("--role", required=True)
    claim.add_argument("--effort", required=True)
    claim.add_argument("--reviewer", default="orchestrator")
    claim.add_argument("--paths", nargs="*", default=[])
    claim.add_argument("--contracts", nargs="*", default=[])
    claim.add_argument("--secret-file", type=Path, required=True)
    claim.add_argument("--reviewer-secret-file", type=Path, required=True)
    report = commands.add_parser("report")
    report.add_argument("--task-id", required=True)
    report.add_argument("--owner", required=True)
    report.add_argument("--secret-file", type=Path, required=True)
    report.add_argument("--input", default="-")
    bind = commands.add_parser("bind-reviewer")
    bind.add_argument("--task-id", required=True)
    bind.add_argument("--owner", required=True)
    bind.add_argument("--secret-file", type=Path, required=True)
    bind.add_argument("--reviewer", default="orchestrator")
    bind.add_argument("--reviewer-secret-file", type=Path, required=True)
    show = commands.add_parser("show-report")
    show.add_argument("--task-id", required=True)
    show.add_argument("--reviewer", required=True)
    show.add_argument("--reviewer-secret-file", type=Path, required=True)
    status = commands.add_parser("task-status")
    status.add_argument("--task-id", required=True)
    forget = commands.add_parser("forget")
    forget.add_argument("--task-id", required=True)
    forget.add_argument("--owner", required=True)
    forget_plan_parser = commands.add_parser("forget-plan")
    forget_plan_parser.add_argument("--task-id", required=True)
    forget_plan_parser.add_argument("--owner", required=True)
    forget_plan_parser.add_argument("--expected-plan-sha256", required=True)
    release = commands.add_parser("release")
    release.add_argument("--task-id", required=True)
    release.add_argument("--owner", required=True)
    release.add_argument("--secret-file", type=Path, required=True)
    release.add_argument("--reviewer", default="orchestrator")
    release.add_argument("--reviewer-secret-file", type=Path)
    review = commands.add_parser("review")
    review.add_argument("--task-id", required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reviewer-secret-file", type=Path, required=True)
    review.add_argument("--decision", choices=("accept", "revise", "reassign", "stop"), required=True)
    review.add_argument("--source-sha", required=True)
    review.add_argument("--feedback", required=True)
    review.add_argument("--measurements", action="store_true", help="read verified reviewer counters from stdin")
    observe = commands.add_parser("policy-observe")
    observe.add_argument("--task-id", required=True)
    observe.add_argument("--reviewer", required=True)
    observe.add_argument("--reviewer-secret-file", type=Path, required=True)
    observe.add_argument("--elapsed-seconds", type=float)
    observe.add_argument("--measured-cost", type=float)
    observe.add_argument("--receipt", required=True)
    decide = commands.add_parser("policy-decide")
    decide.add_argument("--value", choices=("low", "medium"), required=True)
    decide.add_argument("--reason", required=True)
    decide.add_argument("--observation-ids", nargs="+", required=True)
    decide.add_argument("--rollback-value", choices=("low", "medium"), required=True)
    decide.add_argument("--rollback-condition", required=True)
    commands.add_parser("policy-status")
    rollback = commands.add_parser("policy-rollback")
    rollback.add_argument("--decision-id", required=True)
    rollback.add_argument("--reason", required=True)
    try:
        args = parser.parse_args(argv)
        if args.command == "recommend" or args.command.startswith("metrics-"):
            result = _metrics_command(repository_identity(), args)
        elif args.command == "plan":
            identity = repository_identity()
            with (sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")) as stream:
                result = _plan_task_request(identity, _read_json(stream))
        elif args.command == "claim":
            identity = repository_identity()
            secret_path = _validate_secret_path(args.secret_file, identity)
            reviewer_path = _validate_secret_path(args.reviewer_secret_file, identity)
            if secret_path == reviewer_path:
                raise OrchestratorError("owner and reviewer secrets must use separate files")
            owner_token, reviewer_token = claim_planned_task(
                identity, args.task_id, args.owner, args.role, args.effort, args.plan_id,
                args.direction_id, args.reviewer, args.paths, args.contracts,
            )
            written: list[tuple[Path, str]] = []
            try:
                _write_secret_file(secret_path, owner_token)
                written.append((secret_path, owner_token))
                _write_secret_file(reviewer_path, reviewer_token)
                written.append((reviewer_path, reviewer_token))
            except (OSError, OrchestratorError):
                release_task(identity, args.task_id, args.owner, owner_token, args.reviewer, reviewer_token)
                for written_path, written_token in written:
                    remove_exact_secret(written_path, written_token)
                raise
            result = {
                "status": "claimed", "task_id": args.task_id, "owner": args.owner,
                "owner_role": args.role, "reviewer": args.reviewer,
                "continuity": task_summary(identity, args.task_id),
            }
        elif args.command == "bind-reviewer":
            identity = repository_identity()
            owner_path = _validate_secret_path(args.secret_file, identity)
            reviewer_path = _validate_secret_path(args.reviewer_secret_file, identity)
            if owner_path == reviewer_path:
                raise OrchestratorError("owner and reviewer secrets must use separate files")
            owner_token = _read_secret(owner_path, identity)
            reviewer_token = bind_reviewer(identity, args.task_id, args.owner, owner_token, args.reviewer)
            try:
                _write_secret_file(reviewer_path, reviewer_token)
            except (OSError, OrchestratorError):
                unbind_reviewer(identity, args.task_id, args.owner, owner_token, reviewer_token)
                raise
            result = {"status": "reviewer-bound", "task_id": args.task_id, "reviewer": args.reviewer}
        elif args.command == "report":
            identity = repository_identity()
            token = _read_secret(args.secret_file, identity)
            with (sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")) as stream:
                report_value = _read_json(stream)
            result = {
                "status": report_task(identity, args.task_id, args.owner, token, report_value),
                "report": report_value,
            }
        elif args.command == "show-report":
            identity = repository_identity()
            reviewer_token = _read_secret(args.reviewer_secret_file, identity)
            result = show_report_task(identity, args.task_id, args.reviewer, reviewer_token)
        elif args.command == "review":
            identity = repository_identity()
            reviewer_token = _read_secret(args.reviewer_secret_file, identity)
            result = {"status": review_task(
                identity, args.task_id, args.reviewer, args.decision,
                args.source_sha, args.feedback, reviewer_token,
                measurements=_read_json(sys.stdin) if args.measurements else None,
            )}
        elif args.command == "task-status":
            result = task_status(repository_identity(), args.task_id)
        elif args.command == "policy-observe":
            identity = repository_identity()
            reviewer_token = _read_secret(args.reviewer_secret_file, identity)
            result = record_policy_observation(
                identity, args.task_id, args.reviewer, reviewer_token,
                args.elapsed_seconds, args.measured_cost, args.receipt,
            )
        elif args.command == "policy-decide":
            result = decide_policy(
                repository_identity(), args.value, args.reason, args.observation_ids,
                args.rollback_value, args.rollback_condition,
            )
        elif args.command == "policy-status":
            identity = repository_identity()
            data = _load_registry(registry_path(identity), identity)
            result = {
                "observations": [
                    {key: item[key] for key in (
                        "id", "task_id", "task_class", "setting", "value", "outcome",
                        "first_pass", "revisions", "elapsed_seconds", "measured_cost",
                        "source_sha", "created_at",
                    ) if key in item}
                    for item in data["policy"]["observations"]
                ],
                "decisions": data["policy"]["decisions"],
            }
        elif args.command == "policy-rollback":
            result = rollback_policy(repository_identity(), args.decision_id, args.reason)
        elif args.command == "forget":
            forget_task(repository_identity(), args.task_id, args.owner)
            result = {"status": "forgotten", "task_id": args.task_id}
        elif args.command == "forget-plan":
            retired_sha256 = forget_plan(
                repository_identity(), args.task_id, args.owner, args.expected_plan_sha256,
            )
            result = {"status": "forgotten", "task_id": args.task_id,
                      "retired_plan_sha256": retired_sha256}
        else:
            identity = repository_identity()
            secret_path = _validate_secret_path(args.secret_file, identity)
            token = _read_secret(secret_path, identity)
            reviewer_path = _validate_secret_path(args.reviewer_secret_file, identity) if args.reviewer_secret_file else None
            reviewer_token = _read_secret(reviewer_path, identity) if reviewer_path else None
            release_task(identity, args.task_id, args.owner, token, args.reviewer, reviewer_token)
            removed = remove_exact_secret(secret_path, token)
            reviewer_removed = remove_exact_secret(reviewer_path, reviewer_token) if reviewer_path and reviewer_token else None
            result = {"status": "released", "task_id": args.task_id,
                      "owner_secret_removed": removed, "reviewer_secret_removed": reviewer_removed}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (ValueError, OSError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
