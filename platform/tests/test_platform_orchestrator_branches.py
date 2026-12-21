from __future__ import annotations

import tempfile
from pathlib import Path
import subprocess
import unittest

from tools import platform_orchestrator_branches as branches


class OrchestratorBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="orchestrator-branches-")
        self.repo = Path(self.temporary.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.repo / "base.txt").write_text("base\n", encoding="utf-8")
        self.commit("base")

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

    def evidence(self, state: str, merge: str | None = None) -> dict[str, object]:
        return {"source": "verified-github-report", "pull_request_state": state, "merged_commit": merge}

    def test_ordinary_merge_is_owner_decision_only(self) -> None:
        self.start_feature()
        self.git("switch", "main")
        self.git("merge", "--no-ff", "feature", "-m", "merge feature")
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["classification"], "merged-ordinary-or-ancestor")
        self.assertEqual(result["disposition"], "owner_decision_required")
        self.assertEqual(result["actions"], [])

    def test_squash_and_rebase_are_detected_as_patch_equivalent(self) -> None:
        self.start_feature()
        self.git("switch", "main")
        self.git("merge", "--squash", "feature")
        self.commit("squash feature")
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["classification"], "integrated-squash-or-rebase")
        self.assertEqual(result["disposition"], "review")

    def test_rebase_merge_with_stale_local_branch_is_patch_equivalent(self) -> None:
        self.start_feature()
        self.git("branch", "feature-stale", "feature")
        self.git("switch", "main")
        (self.repo / "main-next.txt").write_text("base advanced\n", encoding="utf-8")
        self.commit("advance main")
        self.git("switch", "feature")
        self.git("rebase", "main")
        self.git("switch", "main")
        self.git("merge", "--ff-only", "feature")
        result = branches.audit_branch(self.repo, "feature-stale", "main")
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
        result = branches.audit_branch(self.repo, "feature", "main", self.evidence("open"))
        self.assertEqual(result["classification"], "new-or-unintegrated-commits")
        self.assertEqual(result["disposition"], "retain")

    def test_merged_base_ref_is_visible_from_another_linked_worktree(self) -> None:
        self.start_feature()
        self.git("switch", "main")
        feature_worktree = Path(self.temporary.name) / "feature-worktree"
        self.git("worktree", "add", str(feature_worktree), "feature")
        self.git("merge", "--no-ff", "feature", "-m", "merge after worktree open")
        result = branches.audit_branch(feature_worktree, "feature", "main")
        self.assertEqual(result["classification"], "merged-ordinary-or-ancestor")
        self.assertEqual(result["base_head"], self.git("rev-parse", "main"))

    def test_new_commit_after_integrated_commit_is_retained(self) -> None:
        self.start_feature()
        feature_head = self.git("rev-parse", "HEAD")
        self.git("switch", "main")
        self.git("cherry-pick", feature_head)
        self.git("switch", "feature")
        (self.repo / "later.txt").write_text("later\n", encoding="utf-8")
        self.commit("later feature work")
        result = branches.audit_branch(self.repo, "feature", "main")
        self.assertEqual(result["classification"], "new-or-unintegrated-commits")
        self.assertEqual(result["disposition"], "review")

    def test_verified_merge_commit_must_exist_in_base(self) -> None:
        self.start_feature()
        merge = self.git("rev-parse", "HEAD")
        result = branches.audit_branch(self.repo, "feature", "main", self.evidence("merged", merge))
        self.assertEqual(result["classification"], "reported-merge-not-in-base")
        self.assertEqual(result["disposition"], "review")

    def test_contract_hook_is_available(self) -> None:
        self.assertEqual(branches.check_contracts(Path(__file__).resolve().parents[2]), [])


if __name__ == "__main__":
    unittest.main()
