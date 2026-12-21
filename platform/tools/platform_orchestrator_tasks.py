#!/usr/bin/env python3
"""Deterministic task planning and local, shared-worktree ownership registry."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from typing import Any


SCHEMA = 1
MAX_REVISIONS = 3
MAX_ASSIGNMENTS = 5
MAX_TASK_RECORDS = 64
MAX_REPORTS_PER_CLAIM = 4
MAX_REPORT_ITEMS = 16
MAX_REPORT_TEXT = 1000
MAX_EVIDENCE_TEXT = 500
REGISTRY_DIR = "codex-agent-tasks"
REGISTRY_NAME = "registry.json"
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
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


def plan_tasks(request: dict[str, Any]) -> dict[str, Any]:
    """Build a stable bounded plan; root stays coordinator and leaves do work."""
    task_id = request.get("task_id")
    available = request.get("available_slots")
    directions = request.get("directions", [])
    nested = request.get("nested_delegation", False)
    if not isinstance(task_id, str) or not SAFE_ID.fullmatch(task_id):
        raise OrchestratorError("task_id is invalid")
    if type(available) is not int or available < 0:
        raise OrchestratorError("available_slots must be a nonnegative integer")
    if not isinstance(directions, list) or type(nested) is not bool:
        raise OrchestratorError("directions or nested_delegation is invalid")
    complexity = request.get("complexity", "simple")
    if complexity not in {"simple", "complex"}:
        raise OrchestratorError("complexity must be simple or complex")
    if complexity == "simple":
        directions = [{"id": "primary", "depends_on": []}]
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
        seen.add(job_id)
        jobs.append({"id": job_id, "depends_on": list(deps), "depth": 2 if complexity == "complex" else 1})
    if any(dep not in seen for job in jobs for dep in job["depends_on"]):
        raise OrchestratorError("dependency references an unknown direction")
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
    nested_lead = complexity == "complex" and nested and available >= 2
    limit = min(available - 1 if nested_lead else available, 1 if complexity == "simple" else available)
    ready = [job for job in jobs if not job["depends_on"]]
    admitted_ids = {job["id"] for job in ready[:limit]}
    admitted = [job for job in jobs if job["id"] in admitted_ids]
    queued = [job for job in jobs if job["id"] not in admitted_ids]
    blocker = None
    if available == 0:
        blocker = "no agent slots available; no task was assigned"
    elif not admitted:
        blocker = "no independent direction is currently runnable"
    return {
        "schema": SCHEMA,
        "task_id": task_id,
        "coordinator": "root",
        "complexity": complexity,
        "nested_delegation": nested,
        "delegation_mode": "lead-with-executor" if nested_lead else "root-coordinated",
        "max_depth": 3,
        "available_slots": available,
        "admitted": admitted,
        "queued": queued,
        "blocker": blocker,
    }


def _empty_registry(identity: dict[str, str]) -> dict[str, Any]:
    return {"schema": SCHEMA, "repository_root": identity["root"], "claims": {}, "tasks": {}}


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
            or data.get("repository_root") != identity["root"]
            or not isinstance(data.get("claims"), dict) or not isinstance(data.get("tasks"), dict)):
        raise OrchestratorError("registry identity or schema mismatch")
    return data


def _write_registry(path: Path, data: dict[str, Any]) -> None:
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
    if not SAFE_ID.fullmatch(task_id) or not SAFE_ID.fullmatch(owner):
        raise OrchestratorError("task_id or owner is invalid")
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
        token = secrets.token_urlsafe(32)
        data["claims"][task_id] = {
            "owner": owner, "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "paths": normalized, "contracts": contract_keys, "branch": identity["branch"],
            "head": identity["head"], "worktree": identity["root"], "reports": [], "revision_count": 0,
        }
        task = data["tasks"].get(task_id)
        if task is None:
            if len(data["tasks"]) >= MAX_TASK_RECORDS:
                raise OrchestratorError("task registry record limit reached; inspect or forget an exact released task")
            task = {"status": "assigned", "owner": owner, "revision_count": 0, "assignment_count": 1, "history": []}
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
        _write_registry(path, data)
        return token
    finally:
        os.close(fd)


def _authorized_claim(data: dict[str, Any], task_id: str, owner: str, token: str) -> dict[str, Any]:
    claim = data["claims"].get(task_id)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not claim or claim["owner"] != owner or not secrets.compare_digest(claim["token_sha256"], digest):
        raise OrchestratorError("claim ownership proof failed")
    return claim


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
        if data["tasks"].get(task_id, {}).get("status") != "assigned":
            raise OrchestratorError("task is not awaiting an executor report")
        if claim["worktree"] != identity["root"] or claim["branch"] != identity["branch"]:
            raise OrchestratorError("report came from a different worktree or branch")
        if report["source_sha"] != identity["head"]:
            raise OrchestratorError("report source SHA does not match the current worktree HEAD")
        if len(claim["reports"]) >= MAX_REPORTS_PER_CLAIM:
            raise OrchestratorError("claim report limit reached; lead must stop or reassign")
        safe_report = {key: report[key] for key in sorted(required)}
        claim["reports"].append(safe_report)
        data["tasks"][task_id]["status"] = "reported"
        _write_registry(path, data)
        return "reported"
    finally:
        os.close(fd)


def review_task(
    identity: dict[str, str], task_id: str, reviewer: str, decision: str,
    source_sha: str, feedback: str,
) -> str:
    if decision not in {"accept", "revise", "reassign", "stop"}:
        raise OrchestratorError("decision is invalid")
    if (not SAFE_ID.fullmatch(reviewer) or not HEX_SHA.fullmatch(source_sha)
            or len(feedback.strip()) < 20 or len(feedback) > MAX_REPORT_TEXT):
        raise OrchestratorError("review requires reviewer, exact source SHA and concrete feedback")
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        claim = data["claims"].get(task_id)
        task = data["tasks"].get(task_id)
        if not claim or not task or task["status"] != "reported" or not claim["reports"]:
            raise OrchestratorError("task has no report awaiting review")
        latest = claim["reports"][-1]
        if latest["source_sha"] != source_sha:
            raise OrchestratorError("review source SHA does not match the latest report")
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
        _write_registry(path, data)
        return decision
    finally:
        os.close(fd)


def release_task(identity: dict[str, str], task_id: str, owner: str, token: str) -> None:
    path, fd = _locked_registry(identity)
    try:
        data = _load_registry(path, identity)
        _authorized_claim(data, task_id, owner, token)
        task = data["tasks"][task_id]
        if task["status"] in {"accepted", "stopped"}:
            del data["tasks"][task_id]
        elif task["status"] not in {"queued_for_reassignment"}:
            task["status"] = "released"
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
        del data["tasks"][task_id]
        _write_registry(path, data)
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
    expected = {"plan_tasks", "claim_task", "report_task", "review_task", "release_task", "check_contracts"}
    if not expected.issubset(globals()):
        issues.append("orchestrator task helper is missing a public API")
    if (MAX_REVISIONS != 3 or MAX_ASSIGNMENTS != 5 or MAX_TASK_RECORDS != 64
            or MAX_REPORTS_PER_CLAIM != 4 or REGISTRY_DIR != "codex-agent-tasks"):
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--input", default="-")
    claim = commands.add_parser("claim")
    claim.add_argument("--task-id", required=True)
    claim.add_argument("--owner", required=True)
    claim.add_argument("--paths", nargs="*", default=[])
    claim.add_argument("--contracts", nargs="*", default=[])
    claim.add_argument("--secret-file", type=Path, required=True)
    for name in ("report", "release"):
        item = commands.add_parser(name)
        item.add_argument("--task-id", required=True)
        item.add_argument("--owner", required=True)
        item.add_argument("--secret-file", type=Path, required=True)
        if name == "report":
            item.add_argument("--input", default="-")
    forget = commands.add_parser("forget")
    forget.add_argument("--task-id", required=True)
    forget.add_argument("--owner", required=True)
    review = commands.add_parser("review")
    review.add_argument("--task-id", required=True)
    review.add_argument("--reviewer", required=True)
    review.add_argument("--decision", choices=("accept", "revise", "reassign", "stop"), required=True)
    review.add_argument("--source-sha", required=True)
    review.add_argument("--feedback", required=True)
    try:
        args = parser.parse_args(argv)
        if args.command == "plan":
            with (sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")) as stream:
                result = plan_tasks(_read_json(stream))
        elif args.command == "claim":
            identity = repository_identity()
            secret_path = _validate_secret_path(args.secret_file, identity)
            if secret_path.exists() or secret_path.is_symlink():
                raise OrchestratorError("secret file already exists; refusing to overwrite it")
            token = claim_task(identity, args.task_id, args.owner, args.paths, args.contracts)
            try:
                fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "w", encoding="ascii") as stream:
                    stream.write(token + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError:
                release_task(identity, args.task_id, args.owner, token)
                raise
            result = {
                "status": "claimed", "task_id": args.task_id, "owner": args.owner,
                "continuity": task_summary(identity, args.task_id),
            }
        elif args.command == "report":
            identity = repository_identity()
            token = _read_secret(args.secret_file, identity)
            with (sys.stdin if args.input == "-" else open(args.input, encoding="utf-8")) as stream:
                report_value = _read_json(stream)
            result = {
                "status": report_task(identity, args.task_id, args.owner, token, report_value),
                "report": report_value,
            }
        elif args.command == "review":
            result = {"status": review_task(
                repository_identity(), args.task_id, args.reviewer, args.decision,
                args.source_sha, args.feedback,
            )}
        elif args.command == "forget":
            forget_task(repository_identity(), args.task_id, args.owner)
            result = {"status": "forgotten", "task_id": args.task_id}
        else:
            identity = repository_identity()
            secret_path = _validate_secret_path(args.secret_file, identity)
            token = _read_secret(secret_path, identity)
            release_task(identity, args.task_id, args.owner, token)
            removed = remove_exact_secret(secret_path, token)
            result = {"status": "released", "task_id": args.task_id, "secret_removed": removed}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OrchestratorError, OSError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
