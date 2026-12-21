#!/usr/bin/env python3
"""Read-only branch integration audit based on local Git and closed evidence."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any


SHA = re.compile(r"^[0-9a-f]{40,64}$")
BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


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


def _evidence(value: dict[str, Any] | None) -> tuple[str, str | None]:
    if value is None:
        return "unavailable", None
    if set(value) != {"source", "pull_request_state", "merged_commit"}:
        raise BranchAuditError("evidence must match the closed source/pull_request_state/merged_commit schema")
    if value["source"] != "verified-github-report":
        raise BranchAuditError("evidence source is not verified")
    state = value["pull_request_state"]
    merge = value["merged_commit"]
    if state not in {"merged", "closed-unmerged", "open", "unavailable"}:
        raise BranchAuditError("pull request state is invalid")
    if merge is not None and (not isinstance(merge, str) or not SHA.fullmatch(merge)):
        raise BranchAuditError("merged commit must be a full lowercase commit SHA")
    if (state == "merged") != (merge is not None):
        raise BranchAuditError("merged state and merged commit evidence disagree")
    return state, merge


def audit_branch(repo: Path, branch: str, base: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    repo = repo.resolve(strict=True)
    head = _resolve(repo, branch)
    base_head = _resolve(repo, base)
    _git(repo, "merge-base", head, base_head)
    ancestor_rc, _ = _git(repo, "merge-base", "--is-ancestor", head, base_head, check=False)
    state, merged_commit = _evidence(evidence)
    dirty_rc, dirty = _git(repo, "status", "--porcelain=v1", "--untracked-files=no", check=False)
    if dirty_rc:
        raise BranchAuditError("local worktree status is unavailable")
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
    if dirty:
        disposition = "retain"
        reason = "worktree has tracked local changes"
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
        "base_head": base_head,
        "classification": classification,
        "github_evidence": state,
        "evidence_complete": state != "unavailable",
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
