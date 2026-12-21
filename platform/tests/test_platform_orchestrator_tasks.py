from __future__ import annotations

import tempfile
from pathlib import Path
import subprocess
import json
import os
import sys
import unittest

from tools import platform_orchestrator_tasks as tasks


class OrchestratorTasksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="orchestrator-tasks-")
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "fixture")
        self.identity = tasks.repository_identity(self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(self.root), *args], check=True, text=True, capture_output=True)
        return result.stdout.strip()

    def cli(
        self, module: str, *args: str, input_value: dict[str, object] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(Path(__file__).resolve().parents[1] / "tools" / f"platform_orchestrator_{module}.py"), *args]
        return subprocess.run(
            command, cwd=cwd or self.root, input=json.dumps(input_value) if input_value is not None else None,
            text=True, capture_output=True, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )

    def test_plan_limits_depth_and_avoids_slot_deadlock(self) -> None:
        simple = tasks.plan_tasks({"task_id": "one", "available_slots": 1})
        self.assertEqual([job["id"] for job in simple["admitted"]], ["primary"])
        complex_plan = tasks.plan_tasks({
            "task_id": "many", "complexity": "complex", "available_slots": 1,
            "nested_delegation": True,
            "directions": [{"id": "a"}, {"id": "b"}],
        })
        self.assertEqual(len(complex_plan["admitted"]), 1)
        self.assertEqual(len(complex_plan["queued"]), 1)
        self.assertLessEqual(max(job["depth"] for job in complex_plan["admitted"]), 3)
        blocked = tasks.plan_tasks({"task_id": "wait", "complexity": "complex", "available_slots": 0, "directions": [{"id": "a"}]})
        self.assertEqual(blocked["blocker"], "no agent slots available; no task was assigned")
        cycle = tasks.plan_tasks({
            "task_id": "cycle", "complexity": "complex", "available_slots": 2,
            "directions": [{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}],
        })
        self.assertIn("dependency cycle", cycle["blocker"])
        forward = tasks.plan_tasks({
            "task_id": "order", "complexity": "complex", "available_slots": 2,
            "directions": [{"id": "second", "depends_on": ["first"]}, {"id": "first"}],
        })
        self.assertEqual([job["id"] for job in forward["admitted"]], ["first"])
        self.assertEqual([job["id"] for job in forward["queued"]], ["second"])

    def test_overlapping_paths_and_contracts_conflict_across_branch_identity(self) -> None:
        token = tasks.claim_task(self.identity, "task-a", "agent-a", ["platform/tools/one.py"], ["api-contract"])
        self.assertTrue(token)
        other_branch = {**self.identity, "branch": "other", "head": self.identity["head"]}
        with self.assertRaisesRegex(tasks.OrchestratorError, "ownership conflict"):
            tasks.claim_task(other_branch, "different-label", "agent-b", ["platform/tools/one.py/child"], [])
        with self.assertRaisesRegex(tasks.OrchestratorError, "ownership conflict"):
            tasks.claim_task(other_branch, "third-label", "agent-c", ["unrelated.txt"], ["api-contract"])
        with self.assertRaises(tasks.OrchestratorError):
            tasks.release_task(self.identity, "task-a", "agent-b", token)
        tasks.release_task(self.identity, "task-a", "agent-a", token)

    def test_concurrent_process_claims_for_overlapping_paths_have_one_winner(self) -> None:
        tool = Path(__file__).resolve().parents[1] / "tools/platform_orchestrator_tasks.py"
        environment = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        children = []
        secret_files = [Path(self.temporary.name) / "race-a.secret", Path(self.temporary.name) / "race-b.secret"]
        for owner, secret in zip(("agent-a", "agent-b"), secret_files, strict=True):
            children.append(subprocess.Popen(
                [sys.executable, str(tool), "claim", "--task-id", owner, "--owner", owner,
                 "--paths", "platform/tools/shared.py", "--secret-file", str(secret)],
                cwd=self.root, env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        results = [child.communicate(timeout=10) + (child.returncode,) for child in children]
        self.assertEqual(sorted(result[2] for result in results), [0, 2])
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(len(data["claims"]), 1)
        winning_id, claim = next(iter(data["claims"].items()))
        winning_secret = secret_files[0] if claim["owner"] == "agent-a" else secret_files[1]
        tasks.release_task(self.identity, winning_id, claim["owner"], winning_secret.read_text(encoding="ascii").strip())

    def test_report_review_revision_reuses_owner_then_accepts(self) -> None:
        token = tasks.claim_task(self.identity, "task-a", "same-agent", ["platform/tools/one.py"], [])
        report = {
            "status": "completed", "summary": "first attempt", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "focused-test-report.json"}],
            "checks": [{"name": "focused", "status": "passed", "command": "python -m unittest focused"}],
            "risks": [], "blocker": None, "next": "review",
        }
        self.assertEqual(tasks.report_task(self.identity, "task-a", "same-agent", token, report), "reported")
        self.assertEqual(tasks.review_task(self.identity, "task-a", "lead", "revise", self.identity["head"], "Please add evidence details."), "revise")
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(data["claims"]["task-a"]["owner"], "same-agent")
        report["summary"] = "corrected attempt"
        self.assertEqual(tasks.report_task(self.identity, "task-a", "same-agent", token, report), "reported")
        self.assertEqual(tasks.review_task(self.identity, "task-a", "lead", "accept", self.identity["head"], "Evidence and checks reviewed."), "accept")
        reopened = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(reopened["tasks"]["task-a"]["status"], "accepted")
        tasks.release_task(self.identity, "task-a", "same-agent", token)
        released = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertNotIn("task-a", released["claims"])
        self.assertNotIn("task-a", released["tasks"])

    def test_reassign_release_and_reopen_preserve_attempt_budget_and_history(self) -> None:
        token = tasks.claim_task(self.identity, "handoff", "first-agent", ["platform/tools/handoff.py"], [])
        report = {
            "status": "completed", "summary": "needs a revision", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "gate-report.json"}],
            "checks": [{"name": "gate", "status": "passed", "command": "python tools/platform_verify.py docs"}],
            "risks": [], "blocker": None, "next": "revise",
        }
        tasks.report_task(self.identity, "handoff", "first-agent", token, report)
        self.assertEqual(tasks.review_task(self.identity, "handoff", "lead", "revise", self.identity["head"], "Please attach a source receipt."), "revise")
        tasks.report_task(self.identity, "handoff", "first-agent", token, report)
        self.assertEqual(tasks.review_task(self.identity, "handoff", "lead", "reassign", self.identity["head"], "Previous owner unavailable."), "reassign")
        tasks.release_task(self.identity, "handoff", "first-agent", token)
        after_release = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(after_release["tasks"]["handoff"]["revision_count"], 1)
        self.assertEqual(after_release["tasks"]["handoff"]["status"], "queued_for_reassignment")
        next_token = tasks.claim_task(self.identity, "handoff", "second-agent", ["platform/tools/handoff.py"], [])
        resumed = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(resumed["tasks"]["handoff"]["revision_count"], 1)
        self.assertEqual(resumed["tasks"]["handoff"]["assignment_count"], 2)
        self.assertEqual(len(resumed["tasks"]["handoff"]["history"]), 2)
        with self.assertRaisesRegex(tasks.OrchestratorError, "ownership"):
            tasks.release_task(self.identity, "handoff", "first-agent", token)
        tasks.release_task(self.identity, "handoff", "second-agent", next_token)

    def test_failed_or_unregistered_reports_cannot_be_accepted(self) -> None:
        report = {
            "status": "completed", "summary": "done", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "result.json"}],
            "checks": [{"name": "gate", "status": "passed", "command": "python focused_test.py"}],
            "risks": [], "blocker": None, "next": "review",
        }
        with self.assertRaisesRegex(tasks.OrchestratorError, "ownership proof"):
            tasks.report_task(self.identity, "missing", "intruder", "not-a-token", report)
        token = tasks.claim_task(self.identity, "failed-task", "executor", ["platform/tools/failed.py"], [])
        report = {
            "status": "failed", "summary": "gate failed", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "failure-receipt.json"}],
            "checks": [{"name": "gate", "status": "failed", "command": "python tools/platform_verify.py docs"}],
            "risks": ["unresolved"], "blocker": "gate failed", "next": "fix",
        }
        tasks.report_task(self.identity, "failed-task", "executor", token, report)
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot be accepted"):
            tasks.review_task(self.identity, "failed-task", "lead", "accept", self.identity["head"], "Failure evidence reviewed in detail.")

    def test_completed_report_requires_concrete_checks_and_receipts(self) -> None:
        token = tasks.claim_task(self.identity, "evidence", "executor", ["platform/tools/evidence.py"], [])
        report = {
            "status": "completed", "summary": "done", "source_sha": self.identity["head"],
            "evidence": [], "checks": [], "risks": [], "blocker": None, "next": "review",
        }
        with self.assertRaisesRegex(tasks.OrchestratorError, "require checks and evidence"):
            tasks.report_task(self.identity, "evidence", "executor", token, report)
        report["evidence"] = [{"kind": "receipt", "value": "receipt.json"}]
        report["checks"] = [{"name": "unit", "status": "passed"}]
        with self.assertRaisesRegex(tasks.OrchestratorError, "concrete command"):
            tasks.report_task(self.identity, "evidence", "executor", token, report)

    def test_cli_process_restart_conflict_review_release_and_branch_audit(self) -> None:
        plan = self.cli("tasks", "plan", input_value={
            "task_id": "lead-flow", "complexity": "complex", "available_slots": 2,
            "nested_delegation": True, "directions": [{"id": "leaf-a"}, {"id": "leaf-b"}],
        })
        self.assertEqual(plan.returncode, 0, plan.stderr)
        self.assertEqual(json.loads(plan.stdout)["delegation_mode"], "lead-with-executor")
        secret = Path(self.temporary.name) / "owner.secret"
        claim_args = ("claim", "--task-id", "leaf-a", "--owner", "executor-a", "--paths", "platform/tools/task.py", "--secret-file", str(secret))
        claimed = self.cli("tasks", *claim_args)
        self.assertEqual(claimed.returncode, 0, claimed.stderr)
        keep_secret = Path(self.temporary.name) / "keep.secret"
        keep_claim = self.cli("tasks", "claim", "--task-id", "keep", "--owner", "executor-c", "--paths", "platform/tools/unrelated.py", "--secret-file", str(keep_secret))
        self.assertEqual(keep_claim.returncode, 0, keep_claim.stderr)
        first = self.cli("tasks", "claim", "--task-id", "different-name", "--owner", "executor-b", "--paths", "platform/tools/task.py/child", "--secret-file", str(Path(self.temporary.name) / "other.secret"))
        self.assertEqual(first.returncode, 2)
        wrong_report = {
            "status": "completed", "summary": "done", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "result.json"}],
            "checks": [{"name": "gate", "status": "passed", "command": "python focused_test.py"}],
            "risks": [], "blocker": None, "next": "review",
        }
        report_args = ("report", "--task-id", "leaf-a", "--owner", "executor-b", "--secret-file", str(secret))
        denied = self.cli("tasks", *report_args, input_value=wrong_report)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        failing = {**wrong_report, "status": "failed", "checks": [{"name": "gate", "status": "failed", "command": "python focused_test.py"}]}
        good_owner = self.cli("tasks", "report", "--task-id", "leaf-a", "--owner", "executor-a", "--secret-file", str(secret), input_value=failing)
        self.assertEqual(good_owner.returncode, 0, good_owner.stderr)
        denied_accept = self.cli("tasks", "review", "--task-id", "leaf-a", "--reviewer", "lead", "--decision", "accept", "--source-sha", self.identity["head"], "--feedback", "I reviewed this failed gate carefully.")
        self.assertEqual(denied_accept.returncode, 2)
        revised = self.cli("tasks", "review", "--task-id", "leaf-a", "--reviewer", "lead", "--decision", "revise", "--source-sha", self.identity["head"], "--feedback", "Please provide a successful test receipt.")
        self.assertEqual(revised.returncode, 0, revised.stderr)
        repaired = self.cli("tasks", "report", "--task-id", "leaf-a", "--owner", "executor-a", "--secret-file", str(secret), input_value=wrong_report)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        accepted = self.cli("tasks", "review", "--task-id", "leaf-a", "--reviewer", "lead", "--decision", "accept", "--source-sha", self.identity["head"], "--feedback", "I checked the exact source and receipt.")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        released = self.cli("tasks", "release", "--task-id", "leaf-a", "--owner", "executor-a", "--secret-file", str(secret))
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertFalse(secret.exists())
        after_release = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertNotIn("leaf-a", after_release["claims"])
        self.assertIn("keep", after_release["claims"])
        self.cli("tasks", "release", "--task-id", "keep", "--owner", "executor-c", "--secret-file", str(keep_secret))

        reopen_secret = Path(self.temporary.name) / "reopen.secret"
        reopened_claim = self.cli("tasks", "claim", "--task-id", "resume", "--owner", "same-agent", "--paths", "platform/tools/resume.py", "--secret-file", str(reopen_secret))
        self.assertEqual(reopened_claim.returncode, 0, reopened_claim.stderr)
        self.cli("tasks", "release", "--task-id", "resume", "--owner", "same-agent", "--secret-file", str(reopen_secret))
        reopened_secret = Path(self.temporary.name) / "reopen-again.secret"
        reopened_again = self.cli("tasks", "claim", "--task-id", "resume", "--owner", "same-agent", "--paths", "platform/tools/resume.py", "--secret-file", str(reopened_secret))
        self.assertEqual(reopened_again.returncode, 0, reopened_again.stderr)
        continuity = json.loads(reopened_again.stdout)["continuity"]
        self.assertEqual(continuity["assignment_count"], 2)
        self.cli("tasks", "release", "--task-id", "resume", "--owner", "same-agent", "--secret-file", str(reopened_secret))

        self.git("switch", "-c", "feature")
        (self.root / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git("add", "feature.txt")
        self.git("commit", "-m", "feature")
        branch_audit = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "tools/platform_orchestrator_branches.py"), "--repo", str(self.root), "--branch", "feature", "--base", "main"],
            cwd=self.root, text=True, capture_output=True,
        )
        self.assertEqual(branch_audit.returncode, 0, branch_audit.stderr)
        branch_result = json.loads(branch_audit.stdout)
        self.assertEqual(branch_result["github_evidence"], "unavailable")
        self.assertEqual(branch_result["actions"], [])

        other_worktree = Path(self.temporary.name) / "other-worktree"
        self.git("worktree", "add", "-b", "other-worktree", str(other_worktree), "main")
        private_dir = other_worktree / ".private"
        private_dir.mkdir(mode=0o700)
        secret_in_other_worktree = self.cli(
            "tasks", "claim", "--task-id", "foreign-secret", "--owner", "executor",
            "--paths", "some/file.py", "--secret-file", str(private_dir / "claim.secret"),
            cwd=other_worktree,
        )
        self.assertEqual(secret_in_other_worktree.returncode, 2)
        self.assertFalse((private_dir / "claim.secret").exists())

    def test_claim_secret_cleanup_preserves_replaced_or_foreign_file(self) -> None:
        secret = Path(self.temporary.name) / "claim.secret"
        secret.write_text("foreign\n", encoding="ascii")
        secret.chmod(0o600)
        self.assertFalse(tasks.remove_exact_secret(secret, "ours"))
        self.assertTrue(secret.exists())
        self.assertTrue(tasks.remove_exact_secret(secret, "foreign"))
        self.assertFalse(secret.exists())

    def test_forget_requires_exact_inactive_owner_and_bounds_stale_state(self) -> None:
        token = tasks.claim_task(self.identity, "stale", "owner-a", ["platform/tools/stale.py"], [])
        tasks.release_task(self.identity, "stale", "owner-a", token)
        with self.assertRaisesRegex(tasks.OrchestratorError, "exact owner's inactive"):
            tasks.forget_task(self.identity, "stale", "owner-b")
        tasks.forget_task(self.identity, "stale", "owner-a")
        self.assertNotIn("stale", tasks._load_registry(tasks.registry_path(self.identity), self.identity)["tasks"])

    def test_contract_hook_is_available(self) -> None:
        self.assertEqual(tasks.check_contracts(Path(__file__).resolve().parents[2]), [])


if __name__ == "__main__":
    unittest.main()
