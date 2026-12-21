#!/usr/bin/env python3
"""Read-only branch integration audit based on local Git and closed evidence."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any


SHA = re.compile(r"^[0-9a-f]{40,64}$")
BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
REPOSITORY = "StrayForest/old_sparky"
EVIDENCE_MAX_AGE_SECONDS = 300
TASK_REGISTRY_RELATIVE = Path("codex-agent-tasks/registry.json")


class BranchAuditError(ValueError):
    """The local repository or supplied evidence cannot be safely audited."""


def _git(repo: Path, *args: str, check: bool = True) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
        )
    except (OSError, UnicodeError) as exc:
        raise BranchAuditError("git read unavailable") from exc
    output = result.stdout.strip()
    if check and result.returncode:
        raise BranchAuditError("requested local ref or commit is unavailable")
    return result.returncode, output


def _resolve(repo: Path, ref: str) -> str:
    if not BRANCH.fullmatch(ref) or ref.startswith("-") or ".." in ref:
        raise BranchAuditError("branch name is invalid")
    code, value = _git(repo, "rev-parse", "--verify", f"refs/heads/{ref}^{{commit}}", check=False)
    if code or not SHA.fullmatch(value):
        raise BranchAuditError("local branch ref is unavailable")
    return value


def _resolve_base(repo: Path, base: str) -> tuple[str, str]:
    """Resolve an exact local base branch or fetched origin/<branch> ref."""
    if base.startswith("origin/"):
        branch = base.removeprefix("origin/")
        if not BRANCH.fullmatch(branch) or branch.startswith("-") or ".." in branch:
            raise BranchAuditError("fetched origin base branch name is invalid")
        if _repository_slug(repo) != REPOSITORY:
            raise BranchAuditError("fetched origin base requires the supported GitHub origin")
        ref = f"refs/remotes/origin/{branch}"
        code, value = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
        if code or not SHA.fullmatch(value):
            raise BranchAuditError("fetched origin base ref is unavailable; fetch origin explicitly first")
        return branch, value
    return base, _resolve(repo, base)


def _evidence(value: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str]:
    if value is None:
        return None, "unavailable"
    if not isinstance(value, dict):
        raise BranchAuditError("evidence must be a structured JSON object")
    required = {
        "schema", "source", "repository", "observed_at", "current_base_ref", "pull_request",
        "dependent_open_pull_requests", "dependencies_complete",
    }
    if set(value) != required or value.get("schema") != 2:
        raise BranchAuditError("evidence does not match the structured GitHub snapshot schema")
    if value.get("source") != "gh-api-read-only-snapshot":
        raise BranchAuditError("evidence source marker is invalid; source text alone is not proof")
    if value.get("repository") != REPOSITORY:
        raise BranchAuditError("evidence repository does not match the supported repository")
    observed_at = _parse_timestamp(value.get("observed_at"), "observed_at")
    age = (datetime.now(timezone.utc) - observed_at).total_seconds()
    current_base_ref = value["current_base_ref"]
    if (
        not isinstance(current_base_ref, dict)
        or set(current_base_ref) != {"repository", "ref", "sha"}
        or current_base_ref.get("repository") != REPOSITORY
        or not isinstance(current_base_ref.get("ref"), str)
        or not BRANCH.fullmatch(current_base_ref["ref"])
        or not isinstance(current_base_ref.get("sha"), str)
        or not SHA.fullmatch(current_base_ref["sha"])
    ):
        raise BranchAuditError("current base ref evidence is incomplete or malformed")
    pr = value.get("pull_request")
    pr_fields = {
        "number", "url", "state", "merged_at", "merge_commit_sha",
        "base_repository", "base_ref", "base_sha", "head_repository", "head_ref", "head_sha",
        "updated_at",
    }
    if not isinstance(pr, dict) or set(pr) != pr_fields:
        raise BranchAuditError("pull_request evidence is incomplete or has unsupported fields")
    if type(pr["number"]) is not int or pr["number"] <= 0:
        raise BranchAuditError("pull request number is invalid")
    expected_url = f"https://github.com/{REPOSITORY}/pull/{pr['number']}"
    if pr["url"] != expected_url:
        raise BranchAuditError("pull request URL does not bind to this repository")
    if pr["state"] not in {"open", "closed"}:
        raise BranchAuditError("pull request state is invalid")
    if not isinstance(pr["base_repository"], str) or not isinstance(pr["head_repository"], str):
        raise BranchAuditError("pull request repository identity is incomplete")
    if not isinstance(pr["base_ref"], str) or not isinstance(pr["head_ref"], str):
        raise BranchAuditError("pull request refs are incomplete")
    if any(not isinstance(pr[key], str) or not SHA.fullmatch(pr[key]) for key in ("base_sha", "head_sha")):
        raise BranchAuditError("pull request base/head SHA is incomplete")
    if pr["merge_commit_sha"] is not None and (
        not isinstance(pr["merge_commit_sha"], str) or not SHA.fullmatch(pr["merge_commit_sha"])
    ):
        raise BranchAuditError("merged commit SHA is malformed")
    if (pr["merged_at"] is None) != (pr["merge_commit_sha"] is None):
        raise BranchAuditError("merged timestamp and merge commit evidence disagree")
    if pr["merged_at"] is not None:
        if pr["state"] != "closed":
            raise BranchAuditError("merged pull request must be closed")
        merged_at = _parse_timestamp(pr["merged_at"], "merged_at")
        if merged_at > observed_at + timedelta(seconds=30):
            raise BranchAuditError("pull request merge timestamp is newer than the evidence capture")
    updated_at = _parse_timestamp(pr["updated_at"], "updated_at")
    if updated_at > observed_at + timedelta(seconds=30):
        raise BranchAuditError("pull request update timestamp is newer than the evidence capture")
    dependents = value["dependent_open_pull_requests"]
    if not isinstance(dependents, list) or type(value["dependencies_complete"]) is not bool:
        raise BranchAuditError("dependent pull request evidence is incomplete")
    for dependent in dependents:
        if (
            not isinstance(dependent, dict)
            or set(dependent) != {
                "number", "url", "base_repository", "base_ref", "base_sha",
                "head_repository", "head_ref", "head_sha",
            }
            or type(dependent["number"]) is not int
            or dependent["number"] <= 0
            or dependent["url"] != f"https://github.com/{REPOSITORY}/pull/{dependent['number']}"
            or not isinstance(dependent["base_repository"], str)
            or not isinstance(dependent["head_repository"], str)
            or not isinstance(dependent["base_ref"], str)
            or not isinstance(dependent["head_ref"], str)
            or not isinstance(dependent["base_sha"], str)
            or not SHA.fullmatch(dependent["base_sha"])
            or not isinstance(dependent["head_sha"], str)
            or not SHA.fullmatch(dependent["head_sha"])
        ):
            raise BranchAuditError("dependent pull request record is malformed")
    if age < -30 or age > EVIDENCE_MAX_AGE_SECONDS:
        return value, "stale"
    return value, "fresh"


def _parse_timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise BranchAuditError(f"{label} must be a UTC timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BranchAuditError(f"{label} is malformed") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise BranchAuditError(f"{label} must include UTC timezone")
    return parsed.astimezone(timezone.utc)


def _worktrees(repo: Path, branch: str) -> tuple[list[dict[str, Any]], bool]:
    _, raw = _git(repo, "worktree", "list", "--porcelain")
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in raw.splitlines() + [""]:
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key in {"worktree", "branch", "HEAD", "locked", "prunable"}:
            current[key] = value
    selected: list[dict[str, Any]] = []
    for item in records:
        if item.get("branch") != f"refs/heads/{branch}":
            continue
        path = Path(item["worktree"])
        if not path.exists():
            raise BranchAuditError("a linked worktree for the branch is missing")
        status_rc, status = _git(path, "status", "--porcelain=v1", "--untracked-files=all", check=False)
        if status_rc:
            raise BranchAuditError("linked worktree status is unavailable")
        selected.append({
            "path": str(path.resolve(strict=True)),
            "head": item.get("HEAD"),
            "dirty": bool(status),
            "locked": "locked" in item,
            "prunable": "prunable" in item,
        })
    return selected, bool(selected)


def _repository_slug(repo: Path) -> str | None:
    code, remote = _git(repo, "remote", "get-url", "origin", check=False)
    if code:
        return None
    match = re.fullmatch(
        r"(?:https?://github\.com/|git@github\.com:|ssh://git@github\.com/)"
        r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?",
        remote,
    )
    return match.group(1) if match else None


def _active_claim_count(repo: Path, branch: str) -> tuple[int | None, str]:
    _, common_raw = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    registry_dir = Path(common_raw) / TASK_REGISTRY_RELATIVE.parent
    try:
        directory_info = registry_dir.lstat()
    except FileNotFoundError:
        return 0, "absent"
    if (not stat.S_ISDIR(directory_info.st_mode) or directory_info.st_uid != os.geteuid()
            or stat.S_IMODE(directory_info.st_mode) & 0o077):
        raise BranchAuditError("task registry directory metadata is unsafe")
    registry = Path(common_raw) / TASK_REGISTRY_RELATIVE
    lock = registry.with_suffix(".lock")
    try:
        registry_info = registry.lstat()
    except FileNotFoundError:
        return 0, "absent"
    if (not stat.S_ISREG(registry_info.st_mode) or registry_info.st_uid != os.geteuid()
            or stat.S_IMODE(registry_info.st_mode) & 0o077):
        raise BranchAuditError("task registry metadata is unsafe")
    try:
        lock_fd = os.open(lock, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise BranchAuditError("task registry lock is unavailable") from exc
    try:
        lock_info = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(lock_info.st_mode)
            or lock_info.st_uid != os.geteuid()
            or stat.S_IMODE(lock_info.st_mode) & 0o077
        ):
            raise BranchAuditError("task registry lock metadata is unsafe")
        fcntl.flock(lock_fd, fcntl.LOCK_SH)
        try:
            registry_fd = os.open(registry, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                current = os.fstat(registry_fd)
                if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.geteuid()
                        or stat.S_IMODE(current.st_mode) & 0o077
                        or (current.st_dev, current.st_ino) != (registry_info.st_dev, registry_info.st_ino)):
                    raise BranchAuditError("task registry changed or has unsafe metadata")
                with os.fdopen(registry_fd, "r", encoding="utf-8") as stream:
                    registry_fd = -1
                    data = json.load(stream)
            finally:
                if registry_fd >= 0:
                    os.close(registry_fd)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BranchAuditError("task registry is unreadable or malformed") from exc
    finally:
        os.close(lock_fd)
    if (
        not isinstance(data, dict)
        or data.get("schema") != 1
        or not isinstance(data.get("claims"), dict)
    ):
        raise BranchAuditError("task registry schema is incomplete")
    matching = [claim for claim in data["claims"].values()
                if isinstance(claim, dict) and claim.get("branch") == branch]
    if any(not isinstance(claim, dict) or not isinstance(claim.get("branch"), str)
           for claim in data["claims"].values()):
        raise BranchAuditError("task registry contains an ambiguous claim")
    return len(matching), "available"


def _bound_evidence(
    evidence: dict[str, Any] | None, *, repo: Path, branch: str, base: str,
    head: str, base_head: str,
) -> tuple[str, str | None, dict[str, Any] | None, str]:
    value, freshness = _evidence(evidence)
    if value is None:
        return "unavailable", None, None, freshness
    pr = value["pull_request"]
    current_base_ref = value["current_base_ref"]
    if (
        _repository_slug(repo) != REPOSITORY
        or value["repository"] != _repository_slug(repo)
        or pr["base_repository"] != REPOSITORY
        or pr["base_ref"] != base
        or pr["head_ref"] != branch
        or current_base_ref["repository"] != REPOSITORY
        or current_base_ref["ref"] != base
        or current_base_ref["sha"] != base_head
        or pr["head_sha"] != head
    ):
        return "mismatch", None, value, "stale_or_mismatched"
    historical_base_is_ancestor = _git(
        repo,
        "merge-base",
        "--is-ancestor",
        pr["base_sha"],
        current_base_ref["sha"],
        check=False,
    )[0] == 0
    if not historical_base_is_ancestor:
        return "mismatch", None, value, "stale_or_mismatched"
    if pr["merge_commit_sha"] is not None and _git(
        repo,
        "merge-base",
        "--is-ancestor",
        pr["base_sha"],
        pr["merge_commit_sha"],
        check=False,
    )[0] != 0:
        return "mismatch", None, value, "stale_or_mismatched"
    if pr["merge_commit_sha"] is not None and _git(
        repo,
        "merge-base",
        "--is-ancestor",
        pr["merge_commit_sha"],
        current_base_ref["sha"],
        check=False,
    )[0] != 0:
        return "mismatch", None, value, "stale_or_mismatched"
    if not value["dependencies_complete"]:
        return "incomplete_dependencies", None, value, "incomplete"
    if value["dependent_open_pull_requests"]:
        return "open_dependencies", None, value, "dependent_prs_open"
    if pr["merged_at"] is not None:
        return "merged", pr["merge_commit_sha"], value, freshness
    if pr["state"] == "closed":
        return "closed-unmerged", None, value, freshness
    return "open", None, value, freshness


def audit_branch(repo: Path, branch: str, base: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    repo = repo.resolve(strict=True)
    head = _resolve(repo, branch)
    base_ref, base_head = _resolve_base(repo, base)
    _git(repo, "merge-base", head, base_head)
    ancestor_rc, _ = _git(repo, "merge-base", "--is-ancestor", head, base_head, check=False)
    state, merged_commit, evidence_value, evidence_status = _bound_evidence(
        evidence, repo=repo, branch=branch, base=base_ref, head=head, base_head=base_head
    )
    target_worktrees, branch_active = _worktrees(repo, branch)
    active_claims, claims_status = _active_claim_count(repo, branch)
    if ancestor_rc == 0:
        classification = "merged-ordinary-or-ancestor"
        integrated = True
    else:
        _, cherry = _git(repo, "cherry", base_head, head, check=False)
        rows = [line.split() for line in cherry.splitlines() if line.strip()]
        if rows and all(len(row) == 2 and row[0] == "-" for row in rows):
            classification = "integrated-squash-or-rebase"
            integrated = True
        elif state == "closed-unmerged":
            classification = "closed-without-merge"
            integrated = False
        elif state == "merged" and merged_commit:
            contains_merge = _git(repo, "merge-base", "--is-ancestor", merged_commit, base_head, check=False)[0] == 0
            classification = "reported-merge-present-in-base" if contains_merge else "reported-merge-not-in-base"
            integrated = contains_merge
        elif any(len(row) == 2 and row[0] == "+" for row in rows):
            classification = "new-or-unintegrated-commits"
            integrated = False
        else:
            classification = "integration-uncertain"
            integrated = False
    if branch in {"main", "master", "dev"}:
        disposition = "retain"
        reason = "protected branch is not a cleanup candidate"
    elif target_worktrees:
        disposition = "retain"
        reason = "branch is checked out in a linked worktree"
    elif active_claims:
        disposition = "retain"
        reason = "branch has an active registered task claim"
    elif claims_status != "available" and claims_status != "absent":
        disposition = "review"
        reason = "task claim state is unavailable or ambiguous"
    elif evidence_status != "fresh":
        disposition = "retain" if state in {"open", "closed-unmerged", "open_dependencies"} else "review"
        reason = f"GitHub evidence is {evidence_status}; refresh and bind exact refs before review"
    elif state in {"open", "closed-unmerged", "open_dependencies"}:
        disposition = "retain"
        reason = "the pull request is open, closed unmerged, or has dependent open pull requests"
    elif evidence_status == "unavailable":
        disposition = "review"
        reason = "GitHub state and dependent pull request inventory are unavailable"
    elif evidence_value is None:
        disposition = "review"
        reason = "GitHub evidence is missing"
    elif evidence_value["pull_request"]["head_repository"] != REPOSITORY:
        disposition = "review"
        reason = "pull request head is from a fork and requires owner review"
    elif state == "incomplete_dependencies":
        disposition = "review"
        reason = "dependent pull request inventory is incomplete"
    elif any(item["dirty"] for item in target_worktrees):
        disposition = "retain"
        reason = "linked worktree has tracked or untracked changes"
    elif not integrated:
        disposition = "retain" if state in {"closed-unmerged", "open"} else "review"
        reason = "local evidence does not prove all branch work is integrated"
    elif classification == "merged-ordinary-or-ancestor":
        disposition = "owner_decision_required"
        reason = "branch history is integrated; deletion remains outside this tool"
    else:
        disposition = "review"
        reason = "patch-equivalent integration does not prove branch has no later work"
    return {
        "schema": 1,
        "branch": branch,
        "head": head,
        "base": base,
        "base_ref": base_ref,
        "base_head": base_head,
        "classification": classification,
        "github_evidence": state,
        "evidence_status": evidence_status,
        "evidence_complete": evidence_status == "fresh",
        "github_historical_base_sha": evidence_value["pull_request"]["base_sha"]
        if evidence_value else None,
        "github_current_base_sha": evidence_value["current_base_ref"]["sha"]
        if evidence_value else None,
        "pull_request_number": evidence_value["pull_request"]["number"] if evidence_value else None,
        "dependent_open_pull_request_count": len(evidence_value["dependent_open_pull_requests"])
        if evidence_value else None,
        "branch_active": branch_active,
        "linked_worktrees": target_worktrees,
        "active_registered_claims": active_claims,
        "claim_registry_status": claims_status,
        "disposition": disposition,
        "reason": reason,
        "actions": [],
    }


def check_contracts(repo_root: Path) -> list[str]:
    """Expose the read-only branch-audit contract to the CI aggregator."""
    issues: list[str] = []
    expected = {"audit_branch", "check_contracts"}
    if not expected.issubset(globals()):
        issues.append("orchestrator branch helper is missing a public API")
    if not (repo_root / "platform/tools/platform_orchestrator_branches.py").is_file():
        issues.append("orchestrator branch helper is missing from the repository")
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--branch", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    try:
        evidence = None
        if args.evidence:
            try:
                evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise BranchAuditError("evidence file is unreadable or malformed") from exc
            if not isinstance(evidence, dict):
                raise BranchAuditError("evidence must be a JSON object")
        print(json.dumps(audit_branch(args.repo, args.branch, args.base, evidence), sort_keys=True))
        return 0
    except BranchAuditError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
