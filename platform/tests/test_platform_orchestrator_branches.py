from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import tempfile
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from tools import platform_orchestrator_branches as branches
from tools import platform_orchestrator_tasks as tasks


class OrchestratorBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="orchestrator-branches-")
        self.repo = Path(self.temporary.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("remote", "add", "origin", f"https://github.com/{branches.REPOSITORY}.git")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.commit("base")
        self.initial_base_sha = self.git("rev-parse", "refs/heads/main")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def git(self, *args: str, check: bool = True) -> str:
        result = subprocess.run(["git", "-C", str(self.repo), *args], check=check, text=True, capture_output=True)
        return result.stdout.strip()

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-m", message)

    def start_feature(self) -> None:
        self.git("switch", "-c", "feature")
        (self.repo / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.commit("feature")
        self.git("switch", "main")

    def evidence(
        self,
        state: str,
        merge: str | None = None,
        *,
        dependents: list[dict[str, object]] | None = None,
        dependencies_complete: bool = True,
        observed_at: datetime | None = None,
        head_ref: str = "feature",
    ) -> dict[str, object]:
        merged = state == "merged"
        captured_at = observed_at or datetime.now(timezone.utc)
        return {
            "schema": 2,
            "source": "gh-api-read-only-snapshot",
            "repository": branches.REPOSITORY,
            "observed_at": captured_at.isoformat().replace("+00:00", "Z"),
            "current_base_ref": {
                "repository": branches.REPOSITORY,
                "ref": "main",
                "sha": self.git("rev-parse", "refs/heads/main"),
            },
            "pull_request": {
                "number": 42,
                "url": f"https://github.com/{branches.REPOSITORY}/pull/42",
                "state": "closed" if state in {"merged", "closed-unmerged"} else "open",
                "merged_at": (captured_at - timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
                if merged else None,
                "merge_commit_sha": merge if merged else None,
                "base_repository": branches.REPOSITORY,
                "base_ref": "main",
                "base_sha": self.initial_base_sha,
                "head_repository": branches.REPOSITORY,
                "head_ref": head_ref,
                "head_sha": self.git("rev-parse", f"refs/heads/{head_ref}"),
                "updated_at": (captured_at - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
            },
            "dependent_open_pull_requests": dependents or [],
            "dependencies_complete": dependencies_complete,
        }

    def test_ordinary_merge_is_owner_decision_only(self) -> None:
        self.start_feature()
        self.git("merge", "--no-ff", "feature", "-m", "merge feature")
        self.git("switch", "main")
        (self.repo / "dev-advanced.txt").write_text("later base commit\n", encoding="utf-8")
        self.commit("advance base after PR merge")
        result = branches.audit_branch(
            self.repo, "feature", "main",
            self.evidence("merged", self.git("rev-parse", "refs/heads/main")),
        )
        self.assertEqual(result["classification"], "merged-ordinary-or-ancestor")
        self.assertEqual(result["disposition"], "owner_decision_required")
        self.assertEqual(result["github_historical_base_sha"], self.initial_base_sha)
        self.assertEqual(result["github_current_base_sha"], self.git("rev-parse", "main"))
        self.assertEqual(result["actions"], [])

    def test_exact_fetched_origin_base_ref_is_bound_without_fetching(self) -> None:
        self.start_feature()
        self.git("merge", "--no-ff", "feature", "-m", "merge feature")
        fetched_sha = self.git("rev-parse", "refs/heads/main")
        self.git("update-ref", "refs/remotes/origin/main", fetched_sha)
        result = branches.audit_branch(
            self.repo, "feature", "origin/main",
            self.evidence("merged", fetched_sha),
        )
        self.assertEqual(result["base"], "origin/main")
        self.assertEqual(result["base_ref"], "main")
        self.assertEqual(result["base_head"], fetched_sha)
        self.assertEqual(result["disposition"], "owner_decision_required")

    def test_unavailable_or_expression_like_fetched_base_is_rejected(self) -> None:
        self.start_feature()
        with self.assertRaisesRegex(branches.BranchAuditError, "fetched origin base ref is unavailable"):
            branches.audit_branch(self.repo, "feature", "origin/missing")
        with self.assertRaisesRegex(branches.BranchAuditError, "fetched origin base branch name is invalid"):
            branches.audit_branch(self.repo, "feature", "origin/main~1")

    def test_squash_and_rebase_are_detected_as_patch_equivalent(self) -> None:
        self.start_feature()
        self.git("merge", "--squash", "feature")
        self.commit("squash feature")
        result = branches.audit_branch(
            self.repo,
            "feature",
            "main",
            self.evidence("merged", self.git("rev-parse", "refs/heads/main")),
        )
        self.assertEqual(result["classification"], "integrated-squash-or-rebase")
        self.assertEqual(result["disposition"], "review")

    def test_rebase_merge_with_stale_local_branch_is_patch_equivalent(self) -> None:
        self.start_feature()
        self.git("branch", "feature-stale", "feature")
        (self.repo / "main-next.txt").write_text("base advanced\n", encoding="utf-8")
        self.commit("advance main")
        self.git("switch", "feature")
        self.git("rebase", "main")
        self.git("switch", "main")
        self.git("merge", "--ff-only", "feature")
        result = branches.audit_branch(
            self.repo,
            "feature-stale",
            "main",
            self.evidence(
                "merged",
                self.git("rev-parse", "refs/heads/main"),
                head_ref="feature-stale",
            ),
        )
        self.assertEqual(result["classification"], "integrated-squash-or-rebase")
        self.assertEqual(result["disposition"], "review")

    def test_closed_unmerged_and_network_unavailable_are_not_deleted(self) -> None:
        self.start_feature()
        closed = branches.audit_branch(self.repo, "feature", "main", self.evidence("closed-unmerged"))
        self.assertEqual(closed["classification"], "closed-without-merge")
        self.assertEqual(closed["disposition"], "retain")
        unavailable = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(unavailable["github_evidence"], "unavailable")
        self.assertEqual(unavailable["disposition"], "review")

    def test_open_dependency_pr_remains_retained(self) -> None:
        self.start_feature()
        dependent = {
            "number": 43,
            "url": f"https://github.com/{branches.REPOSITORY}/pull/43",
            "base_repository": branches.REPOSITORY,
            "base_ref": "feature",
            "base_sha": self.git("rev-parse", "refs/heads/feature"),
            "head_repository": branches.REPOSITORY,
            "head_ref": "next-feature",
            "head_sha": "a" * 40,
        }
        result = branches.audit_branch(
            self.repo, "feature", "main",
            self.evidence("open", dependents=[dependent]),
        )
        self.assertEqual(result["classification"], "new-or-unintegrated-commits")
        self.assertEqual(result["disposition"], "retain")
        self.assertEqual(result["dependent_open_pull_request_count"], 1)

    def test_merged_base_ref_is_visible_from_another_linked_worktree(self) -> None:
        self.start_feature()
        feature_worktree = Path(self.temporary.name) / "feature-worktree"
        self.git("worktree", "add", str(feature_worktree), "feature")
        self.git("merge", "--no-ff", "feature", "-m", "merge after worktree open")
        result = branches.audit_branch(feature_worktree, "feature", "main")
        self.assertEqual(result["classification"], "merged-ordinary-or-ancestor")
        self.assertEqual(result["base_head"], self.git("rev-parse", "main"))
        self.assertEqual(result["disposition"], "retain")
        self.assertTrue(result["branch_active"])

    def test_untracked_data_in_linked_worktree_is_retained(self) -> None:
        self.start_feature()
        feature_worktree = Path(self.temporary.name) / "feature-worktree"
        self.git("worktree", "add", str(feature_worktree), "feature")
        (feature_worktree / "untracked-operator-note.txt").write_text("keep\n", encoding="utf-8")
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["disposition"], "retain")
        self.assertTrue(result["linked_worktrees"][0]["dirty"])

    def test_active_registered_claim_retains_branch_without_exposing_other_paths(self) -> None:
        self.start_feature()
        identity = tasks.repository_identity(self.repo)
        identity["branch"] = "feature"
        identity["head"] = self.git("rev-parse", "refs/heads/feature")
        token = tasks.claim_task(identity, "branch-owned", "executor", ["private/owned/path.py"], [])
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["disposition"], "retain")
        self.assertEqual(result["active_registered_claims"], 1)
        self.assertNotIn("private/owned/path.py", json.dumps(result))
        tasks.release_task(identity, "branch-owned", "executor", token)

    def test_stale_mismatched_and_incomplete_github_evidence_cannot_claim_integration(self) -> None:
        self.start_feature()
        self.git("merge", "--no-ff", "feature", "-m", "merge feature")
        merged_head = self.git("rev-parse", "refs/heads/main")
        stale = self.evidence(
            "merged", merged_head,
            observed_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        stale_result = branches.audit_branch(self.repo, "feature", "main", stale)
        self.assertEqual(stale_result["evidence_status"], "stale")
        self.assertNotEqual(stale_result["disposition"], "owner_decision_required")

        mismatch = self.evidence("merged", merged_head)
        mismatch["pull_request"]["head_sha"] = "b" * 40
        mismatch_result = branches.audit_branch(self.repo, "feature", "main", mismatch)
        self.assertEqual(mismatch_result["evidence_status"], "stale_or_mismatched")
        self.assertNotEqual(mismatch_result["disposition"], "owner_decision_required")

        wrong_current_ref = self.evidence("merged", merged_head)
        wrong_current_ref["current_base_ref"]["sha"] = "c" * 40
        wrong_current_result = branches.audit_branch(
            self.repo, "feature", "main", wrong_current_ref
        )
        self.assertEqual(wrong_current_result["evidence_status"], "stale_or_mismatched")
        self.assertNotEqual(wrong_current_result["disposition"], "owner_decision_required")

        wrong_current_ref_name = self.evidence(
            "merged", merged_head
        )
        wrong_current_ref_name["current_base_ref"]["ref"] = "release"
        wrong_current_name_result = branches.audit_branch(
            self.repo, "feature", "main", wrong_current_ref_name
        )
        self.assertEqual(wrong_current_name_result["evidence_status"], "stale_or_mismatched")
        self.assertNotEqual(wrong_current_name_result["disposition"], "owner_decision_required")

        unrelated_base = self.git(
            "commit-tree", self.git("rev-parse", "main^{tree}"), "-m", "unrelated base"
        )
        unrelated_historical_base = self.evidence(
            "merged", merged_head
        )
        unrelated_historical_base["pull_request"]["base_sha"] = unrelated_base
        unrelated_result = branches.audit_branch(
            self.repo, "feature", "main", unrelated_historical_base
        )
        self.assertEqual(unrelated_result["evidence_status"], "stale_or_mismatched")
        self.assertNotEqual(unrelated_result["disposition"], "owner_decision_required")

        missing_current_ref = self.evidence(
            "merged", merged_head
        )
        del missing_current_ref["current_base_ref"]
        with self.assertRaisesRegex(branches.BranchAuditError, "structured GitHub snapshot"):
            branches.audit_branch(self.repo, "feature", "main", missing_current_ref)

        incomplete = self.evidence(
            "merged", merged_head, dependencies_complete=False
        )
        incomplete_result = branches.audit_branch(self.repo, "feature", "main", incomplete)
        self.assertEqual(incomplete_result["evidence_status"], "incomplete")
        self.assertNotEqual(incomplete_result["disposition"], "owner_decision_required")

    def test_source_marker_alone_is_not_accepted_as_github_evidence(self) -> None:
        self.start_feature()
        with self.assertRaisesRegex(branches.BranchAuditError, "structured GitHub snapshot"):
            branches.audit_branch(
                self.repo, "feature", "main",
                {"source": "gh-api-read-only-snapshot"},
            )

    def test_protected_branch_is_always_retained(self) -> None:
        self.assertEqual(
            branches.audit_branch(self.repo, "main", "main")["disposition"],
            "retain",
        )

    def test_new_commit_after_integrated_commit_is_retained(self) -> None:
        self.start_feature()
        feature_head = self.git("rev-parse", "refs/heads/feature")
        self.git("switch", "main")
        self.git("cherry-pick", feature_head)
        self.git("switch", "feature")
        (self.repo / "later.txt").write_text("later\n", encoding="utf-8")
        self.commit("later feature work")
        self.git("switch", "main")
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["classification"], "new-or-unintegrated-commits")
        self.assertEqual(result["disposition"], "review")

    def test_verified_merge_commit_must_exist_in_base(self) -> None:
        self.start_feature()
        merge = self.git("rev-parse", "refs/heads/feature")
        result = branches.audit_branch(self.repo, "feature", "main", self.evidence("merged", merge))
        self.assertEqual(result["evidence_status"], "stale_or_mismatched")
        self.assertNotEqual(result["disposition"], "owner_decision_required")

    def test_contract_hook_is_available(self) -> None:
        self.assertEqual(branches.check_contracts(Path(__file__).resolve().parents[2]), [])

    def _inventory_fixture(self, *, open_page: list[dict[str, object]] | None = None):
        self.start_feature()
        self.git("merge", "--no-ff", "feature", "-m", "merge feature")
        base_sha = self.git("rev-parse", "refs/heads/main")
        head_sha = self.git("rev-parse", "refs/heads/feature")
        self.git("update-ref", "refs/remotes/origin/main", base_sha)
        self.git("update-ref", "refs/remotes/origin/feature", head_sha)
        now = datetime.now(timezone.utc)
        pr = {
            "number": 42,
            "state": "closed",
            "merged_at": (now - timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
            "updated_at": (now - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
            "merge_commit_sha": base_sha,
            "base": {"repo": {"full_name": branches.REPOSITORY}, "ref": "main", "sha": self.initial_base_sha},
            "head": {"repo": {"full_name": branches.REPOSITORY}, "ref": "feature", "sha": head_sha},
        }
        def gh(endpoint: str, *, deadline: float | None = None):
            if endpoint == f"repos/{branches.REPOSITORY}":
                return {"default_branch": "main"}
            if "/git/ref/heads/main" in endpoint:
                return {"object": {"type": "commit", "sha": base_sha}}
            if "/branches?per_page=100" in endpoint:
                return [{"name": "feature", "protected": False, "commit": {"sha": head_sha}}]
            if "state=closed" in endpoint:
                return [pr]
            if "state=open" in endpoint:
                return open_page or []
            raise AssertionError("unexpected GitHub endpoint")
        return gh

    def test_inventory_lists_only_assessor_accepted_merged_pr_without_fetch(self) -> None:
        gh = self._inventory_fixture()
        with mock.patch.object(branches, "_github_json", side_effect=gh) as api, \
             mock.patch.object(branches, "_git", wraps=branches._git) as git:
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["candidates"][0]["pull_request_number"], 42)
        self.assertEqual(result["candidates"][0]["disposition"], "owner_decision_required")
        self.assertFalse(any("fetch" in call.args for call in git.call_args_list))
        self.assertEqual(api.call_count, 5)

    def test_inventory_open_dependency_retains_candidate(self) -> None:
        dependency = {
            "number": 43,
            "base": {"repo": {"full_name": branches.REPOSITORY}, "ref": "feature", "sha": "a" * 40},
            "head": {"repo": {"full_name": branches.REPOSITORY}, "ref": "next", "sha": "b" * 40},
        }
        gh = self._inventory_fixture(open_page=[dependency])
        with mock.patch.object(branches, "_github_json", side_effect=gh):
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["excluded_count"], 1)

    def test_inventory_incomplete_open_page_has_no_candidates(self) -> None:
        gh = self._inventory_fixture()
        original = gh
        def incomplete(endpoint: str, *, deadline: float | None = None):
            if "state=open" in endpoint:
                return [{"malformed": True}] * 100
            return original(endpoint, deadline=deadline)
        with mock.patch.object(branches, "_github_json", side_effect=incomplete):
            result = branches._inventory(self.repo, "main", 30, 1)
        self.assertIn(result["status"], {"partial", "blocked"})
        self.assertEqual(result["candidates"], [])

    def test_inventory_base_ref_mismatch_is_blocked_without_fetch(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", self.initial_base_sha)
        def gh(endpoint: str, *, deadline: float | None = None):
            if endpoint == f"repos/{branches.REPOSITORY}":
                return {"default_branch": "main"}
            return {"object": {"type": "commit", "sha": "f" * 40}}
        with mock.patch.object(
            branches, "_github_json",
            side_effect=gh,
        ):
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["candidates"], [])
        self.assertIn("fetch origin explicitly", result["reason"])

    def test_inventory_protected_branch_is_not_candidate(self) -> None:
        gh = self._inventory_fixture()
        def protected(endpoint: str, *, deadline: float | None = None):
            value = gh(endpoint, deadline=deadline)
            if "/branches?per_page=100" in endpoint:
                value[0]["protected"] = True
            return value
        with mock.patch.object(branches, "_github_json", side_effect=protected):
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["excluded_count"], 1)

    def test_inventory_live_head_mismatch_is_not_candidate(self) -> None:
        gh = self._inventory_fixture()
        def changed_remote_head(endpoint: str, *, deadline: float | None = None):
            value = gh(endpoint, deadline=deadline)
            if "/branches?per_page=100" in endpoint:
                value[0]["commit"]["sha"] = "c" * 40
            return value
        with mock.patch.object(branches, "_github_json", side_effect=changed_remote_head):
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["blocked_count"], 1)

    def test_inventory_unavailable_live_branch_is_blocked(self) -> None:
        gh = self._inventory_fixture()
        def unavailable(endpoint: str, *, deadline: float | None = None):
            if "/branches?per_page=100" in endpoint:
                raise branches.BranchAuditError("GitHub read unavailable")
            return gh(endpoint, deadline=deadline)
        with mock.patch.object(branches, "_github_json", side_effect=unavailable):
            result = branches._inventory(self.repo, "main", 30, 3)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["blocked_count"], 1)

    def test_inventory_rejects_unsafe_base_and_bounds(self) -> None:
        with self.assertRaisesRegex(branches.BranchAuditError, "base branch name is invalid"):
            branches._inventory(self.repo, "main;touch", 30, 3)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            result = branches.main(["--inventory", "--base", "main", "--limit", "101"])
        self.assertEqual(result, 2)
        self.assertIn("limit must be", errors.getvalue())

    def test_github_reads_pin_host_hide_stderr_and_set_timeout(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"default_branch":"main"}', stderr="private diagnostic",
        )
        with mock.patch.object(branches.subprocess, "run", return_value=completed) as run:
            self.assertEqual(branches._github_json("repos/StrayForest/old_sparky"), {"default_branch": "main"})
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["gh", "api", "--hostname", "github.com", "repos/StrayForest/old_sparky"])
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertAlmostEqual(kwargs["timeout"], branches.GH_TIMEOUT_SECONDS, places=4)


if __name__ == "__main__":
    unittest.main()
