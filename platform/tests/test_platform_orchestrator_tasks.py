from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import tempfile
from pathlib import Path
import subprocess
import json
import hashlib
import os
import sys
import unittest
from datetime import timedelta

from tools import platform_orchestrator_tasks as tasks


PROFILE = {
    "kind": "docs", "complexity": "simple", "components": 1, "risk": "low",
    "regression": "low", "uncertainty": "low", "architecture": False,
}
LIVE = {"model": "gpt-6-luna", "effort": "low"}
ROUTING = {"profile": PROFILE, "inventory": {"gpt-6-luna": ["low"]}}


class OrchestratorTasksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="orchestrator-tasks-")
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / ".codex/agents").mkdir(parents=True)
        (self.root / ".codex/config.toml").write_text(
            '[agents]\nenabled = true\ndefault_subagent_model = "gpt-6-luna"\n'
            'default_subagent_reasoning_effort = "low"\n\n'
            '[agents.orchestrator]\ndescription = "lead"\nconfig_file = "agents/orchestrator.toml"\n\n'
            '[agents.executor]\ndescription = "worker"\nconfig_file = "agents/executor.toml"\n',
            encoding="utf-8",
        )
        for role, effort in (("orchestrator", "medium"), ("executor", "low")):
            (self.root / f".codex/agents/{role}.toml").write_text(
                f'name = "{role}"\ndescription = "{role}"\nmodel = "gpt-6-luna"\n'
                f'model_reasoning_effort = "{effort}"\ndeveloper_instructions = "fixture"\n',
                encoding="utf-8",
            )
        (self.root / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", "README.md", ".codex")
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

    def report(self, summary: str = "done", status: str = "completed") -> dict[str, object]:
        check_status = "passed" if status == "completed" else "failed"
        return {
            "status": status, "summary": summary, "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "focused-test-report.json"}],
            "checks": [{"name": "focused", "status": check_status, "command": "python focused_test.py"}],
            "risks": [], "blocker": None if status == "completed" else "test failed", "next": "review",
        }

    def plan_request(self, plan_id: str, directions: list[dict[str, object]], agents: list[dict[str, str]]) -> dict[str, object]:
        return {
            **ROUTING, "task_id": plan_id, "complexity": "complex", "available_slots": len(agents),
            "available_agents": [{**LIVE, **agent} for agent in agents],
            "nested_delegation": False, "directions": directions,
        }

    def simple_request(self, plan_id: str, owner: str) -> dict[str, object]:
        return {
            **ROUTING, "task_id": plan_id, "available_slots": 1,
            "available_agents": [{"id": owner, "role": "executor", **LIVE}],
        }

    def test_plan_limits_depth_and_avoids_slot_deadlock(self) -> None:
        executor = [{"id": "worker-a", "role": "executor"}]
        configured = tasks._configured_roles(self.root)
        efforts = tasks._configured_efforts(self.root)
        simple = tasks.plan_tasks({
            "task_id": "one", "available_slots": 1, "available_agents": executor,
        }, configured, efforts)
        self.assertEqual([job["id"] for job in simple["admitted"]], ["primary"])
        self.assertEqual(simple["admitted"][0]["owner"], "worker-a")
        self.assertEqual(simple["admitted"][0]["owner_role"], "executor")
        complex_plan = tasks.plan_tasks({
            "task_id": "many", "complexity": "complex", "available_slots": 1, "available_agents": executor,
            "nested_delegation": True,
            "directions": [{"id": "a"}, {"id": "b"}],
        }, configured, efforts)
        self.assertEqual(len(complex_plan["admitted"]), 1)
        self.assertEqual(len(complex_plan["queued"]), 1)
        self.assertLessEqual(max(job["depth"] for job in complex_plan["admitted"]), 3)
        self.assertEqual(complex_plan["delegation_mode"], "root-coordinated")
        nested_plan = tasks.plan_tasks({
            "task_id": "nested", "complexity": "complex", "available_slots": 2,
            "available_agents": [{"id": "lead-a", "role": "orchestrator"}, *executor],
            "nested_delegation": True, "directions": [{"id": "a"}, {"id": "b"}],
        }, configured, efforts)
        self.assertEqual(nested_plan["lead"], {"owner": "lead-a", "role": "orchestrator"})
        self.assertEqual([item["owner"] for item in nested_plan["admitted"]], ["worker-a"])
        blocked = tasks.plan_tasks({"task_id": "wait", "complexity": "complex", "available_slots": 0,
                                    "available_agents": [], "directions": [{"id": "a"}]}, configured, efforts)
        self.assertEqual(blocked["blocker"], "no agent slots available; no task was assigned")
        cycle = tasks.plan_tasks({
            "task_id": "cycle", "complexity": "complex", "available_slots": 2,
            "available_agents": [{"id": "lead-a", "role": "orchestrator"}, *executor],
            "directions": [{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}],
        }, configured, efforts)
        self.assertIn("dependency cycle", cycle["blocker"])
        forward = tasks.plan_tasks({
            "task_id": "order", "complexity": "complex", "available_slots": 2,
            "available_agents": [{"id": "worker-a", "role": "executor"}, {"id": "worker-b", "role": "executor"}],
            "directions": [{"id": "second", "depends_on": ["first"]}, {"id": "first"}],
        }, configured, efforts)
        self.assertEqual([job["id"] for job in forward["admitted"]], ["first"])
        self.assertEqual([job["id"] for job in forward["queued"]], ["second"])
        resumed = tasks.plan_tasks({
            "task_id": "order", "complexity": "complex", "available_slots": 1,
            "available_agents": [{"id": "worker-b", "role": "executor"}],
            "directions": [{"id": "second", "depends_on": ["first"]}, {"id": "first"}],
            "completed_directions": ["first"],
        }, configured, efforts)
        self.assertEqual([job["id"] for job in resumed["admitted"]], ["second"])
        risky = tasks.plan_tasks({
            "task_id": "risk", "complexity": "complex", "available_slots": 1,
            "available_agents": executor, "directions": [{"id": "risk", "required_effort": "high"}],
        }, configured, efforts)
        self.assertFalse(risky["admitted"])
        self.assertIn("required effort", risky["queued"][0]["queue_reason"])

    def test_plan_accepts_canonical_live_agent_ids_without_widening_other_ids(self) -> None:
        configured = tasks._configured_roles(self.root)
        efforts = tasks._configured_efforts(self.root)
        planned = tasks.plan_tasks({
            "task_id": "canonical-live-ids", "complexity": "complex", "available_slots": 2,
            "available_agents": [
                {"id": "/root/review_lead/review", "role": "orchestrator"},
                {"id": "/root/baseline", "role": "executor"},
            ],
            "nested_delegation": True, "directions": [{"id": "docs"}, {"id": "routing"}],
        }, configured, efforts)
        self.assertEqual(planned["delegation_mode"], "lead-with-executor")
        self.assertEqual(planned["lead"]["owner"], "/root/review_lead/review")
        self.assertEqual(planned["admitted"][0]["owner"], "/root/baseline")

        for invalid in ("/root//worker", "/root/../worker", "/root/./worker",
                        "/root/a/b/c", "/other/worker", "/root/worker$", ""):
            with self.subTest(invalid=invalid):
                request = {
                    "task_id": "invalid-live-id", "available_slots": 1,
                    "available_agents": [{"id": invalid, "role": "executor"}],
                }
                with self.assertRaisesRegex(tasks.OrchestratorError, "exact id and role"):
                    tasks.plan_tasks(request, configured, efforts)

        with self.assertRaisesRegex(tasks.OrchestratorError, "task_id is invalid"):
            tasks.plan_tasks({
                "task_id": "/root/task", "available_slots": 1,
                "available_agents": [{"id": "/root/baseline", "role": "executor"}],
            }, configured, efforts)

    def test_cli_simple_plan_without_directions_admits_primary(self) -> None:
        request = self.simple_request("simple-cli", "worker-one")
        for invalid in ({"available_agents": [{"id": "worker-one", "role": "executor"}]},
                        {"profile": PROFILE}, {"profile": PROFILE, "inventory": {}}):
            rejected = self.cli("tasks", "plan", input_value={
                "task_id": "simple-cli", "available_slots": 1, "available_agents": request["available_agents"],
                **invalid,
            })
            self.assertEqual(rejected.returncode, 2, rejected.stdout)
        result = self.cli("tasks", "plan", input_value=request)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual(plan["plan_id"], "simple-cli")
        self.assertEqual([(item["id"], item["owner"]) for item in plan["admitted"]],
                         [("primary", "worker-one")])
        self.assertEqual(plan["queued"], [])
        self.assertEqual(plan["admitted"][0]["model"], LIVE["model"])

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
        secret_files = [(Path(self.temporary.name) / f"{owner}.secret",
                         Path(self.temporary.name) / f"{owner}.reviewer.secret")
                        for owner in ("agent-a", "agent-b")]
        for owner, secret in zip(("agent-a", "agent-b"), secret_files, strict=True):
            plan_id = f"race-{owner}"
            tasks._plan_task_request(self.identity, self.plan_request(
                plan_id, [{"id": "work"}], [{"id": owner, "role": "executor"}],
            ))
            children.append(subprocess.Popen(
                [sys.executable, str(tool), "claim", "--task-id", f"{plan_id}:work", "--plan-id", plan_id,
                 "--direction-id", "work", "--owner", owner, "--role", "executor", "--effort", "low",
                 "--reviewer", "orchestrator", "--paths", "platform/tools/shared.py",
                 "--secret-file", str(secret[0]), "--reviewer-secret-file", str(secret[1])],
                cwd=self.root, env=environment, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        results = [child.communicate(timeout=10) + (child.returncode,) for child in children]
        self.assertEqual(sorted(result[2] for result in results), [0, 2])
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(len(data["claims"]), 1)
        winning_id, claim = next(iter(data["claims"].items()))
        winning_secret = secret_files[0] if claim["owner"] == "agent-a" else secret_files[1]
        tasks.release_task(
            self.identity, winning_id, claim["owner"], winning_secret[0].read_text(encoding="ascii").strip(),
            "orchestrator", winning_secret[1].read_text(encoding="ascii").strip(),
        )

    def test_report_review_revision_reuses_owner_then_accepts(self) -> None:
        token = tasks.claim_task(self.identity, "task-a", "same-agent", ["platform/tools/one.py"], [])
        reviewer_token = tasks.bind_reviewer(self.identity, "task-a", "same-agent", token, "orchestrator")
        report = {
            "status": "completed", "summary": "first attempt", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "focused-test-report.json"}],
            "checks": [{"name": "focused", "status": "passed", "command": "python -m unittest focused"}],
            "risks": [], "blocker": None, "next": "review",
        }
        self.assertEqual(tasks.report_task(self.identity, "task-a", "same-agent", token, report), "reported")
        self.assertEqual(tasks.review_task(self.identity, "task-a", "orchestrator", "revise", self.identity["head"], "Please add evidence details.", reviewer_token), "revise")
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(data["claims"]["task-a"]["owner"], "same-agent")
        report["summary"] = "corrected attempt"
        self.assertEqual(tasks.report_task(self.identity, "task-a", "same-agent", token, report), "reported")
        self.assertEqual(tasks.review_task(self.identity, "task-a", "orchestrator", "accept", self.identity["head"], "Evidence and checks reviewed.", reviewer_token), "accept")
        reopened = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertEqual(reopened["tasks"]["task-a"]["status"], "accepted")
        tasks.release_task(self.identity, "task-a", "same-agent", token, "orchestrator", reviewer_token)
        released = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertNotIn("task-a", released["claims"])
        self.assertNotIn("task-a", released["tasks"])

    def test_accepted_dependency_remains_ready_after_claim_release(self) -> None:
        request = self.plan_request("dependency-flow", [
            {"id": "second", "depends_on": ["first"]}, {"id": "first"},
        ], [{"id": "worker-a", "role": "executor"}])
        first_plan = tasks._plan_task_request(self.identity, request)
        first = first_plan["admitted"][0]
        self.assertEqual(first["id"], "first")
        owner_token, reviewer_token = tasks.claim_planned_task(
            self.identity, first["task_id"], first["owner"], first["owner_role"], first["effort"],
            "dependency-flow", "first", "orchestrator", ["README.md"], [],
        )
        tasks.report_task(self.identity, first["task_id"], first["owner"], owner_token,
                          self.report("first direction complete"))
        self.assertEqual(tasks.review_task(
            self.identity, first["task_id"], "orchestrator", "accept", self.identity["head"],
            "Reviewed the completed dependency and its source receipt.", reviewer_token,
        ), "accept")
        tasks.release_task(self.identity, first["task_id"], first["owner"], owner_token,
                           "orchestrator", reviewer_token)

        resumed = tasks._plan_task_request(self.identity, {
            **request, "available_agents": [{"id": "worker-b", "role": "executor", **LIVE}],
        })
        self.assertEqual([item["id"] for item in resumed["admitted"]], ["second"])
        self.assertEqual(resumed["admitted"][0]["owner"], "worker-b")
        self.assertNotIn("first", [item["id"] for item in resumed["admitted"]])

    def test_review_rejects_source_scope_changed_after_report(self) -> None:
        token = tasks.claim_task(self.identity, "scope-change", "owner-a", ["README.md"], [])
        reviewer_token = tasks.bind_reviewer(self.identity, "scope-change", "owner-a", token, "orchestrator")
        tasks.report_task(self.identity, "scope-change", "owner-a", token, self.report("before change"))
        (self.root / "README.md").write_text("changed after report\n", encoding="utf-8")
        with self.assertRaisesRegex(tasks.OrchestratorError, "source files changed"):
            tasks.review_task(
                self.identity, "scope-change", "orchestrator", "accept", self.identity["head"],
                "Review source should remain bound to the report receipt.", reviewer_token,
            )

    def test_reassign_release_and_reopen_preserve_attempt_budget_and_history(self) -> None:
        token = tasks.claim_task(self.identity, "handoff", "first-agent", ["platform/tools/handoff.py"], [])
        reviewer_token = tasks.bind_reviewer(self.identity, "handoff", "first-agent", token, "orchestrator")
        report = {
            "status": "completed", "summary": "needs a revision", "source_sha": self.identity["head"],
            "evidence": [{"kind": "receipt", "value": "gate-report.json"}],
            "checks": [{"name": "gate", "status": "passed", "command": "python tools/platform_verify.py docs"}],
            "risks": [], "blocker": None, "next": "revise",
        }
        tasks.report_task(self.identity, "handoff", "first-agent", token, report)
        self.assertEqual(tasks.review_task(self.identity, "handoff", "orchestrator", "revise", self.identity["head"], "Please attach a source receipt.", reviewer_token), "revise")
        tasks.report_task(self.identity, "handoff", "first-agent", token, report)
        self.assertEqual(tasks.review_task(self.identity, "handoff", "orchestrator", "reassign", self.identity["head"], "Previous owner unavailable.", reviewer_token), "reassign")
        tasks.release_task(self.identity, "handoff", "first-agent", token, "orchestrator", reviewer_token)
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
        reviewer_token = tasks.bind_reviewer(self.identity, "failed-task", "executor", token, "orchestrator")
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot be accepted"):
            tasks.review_task(self.identity, "failed-task", "orchestrator", "accept", self.identity["head"], "Failure evidence reviewed in detail.", reviewer_token)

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
            "profile": PROFILE, "lead_profile": {**PROFILE, "complexity": "complex"},
            "inventory": {"gpt-6-luna": ["low"], "gpt-6.3-astra": ["high"]},
            "available_agents": [{"id": "/root/review_lead/review", "role": "orchestrator",
                                  "model": "gpt-6.3-astra", "effort": "high"},
                                 {"id": "/root/baseline", "role": "executor", **LIVE}],
            "nested_delegation": True, "directions": [{"id": "leaf-a"}, {"id": "leaf-b"}],
        })
        self.assertEqual(plan.returncode, 0, plan.stderr)
        planned = json.loads(plan.stdout)
        self.assertEqual(planned["delegation_mode"], "lead-with-executor")
        self.assertEqual(planned["lead"]["owner"], "/root/review_lead/review")
        assignment = planned["admitted"][0]
        self.assertEqual(assignment["owner"], "/root/baseline")
        task_id = assignment["task_id"]
        secret = Path(self.temporary.name) / "owner.secret"
        reviewer_secret = Path(self.temporary.name) / "reviewer.secret"
        claim_args = (
            "claim", "--task-id", task_id, "--plan-id", "lead-flow", "--direction-id", "leaf-a",
            "--owner", "/root/baseline", "--role", "executor", "--effort", "low",
            "--reviewer", "/root", "--paths", "platform/tools/task.py",
            "--secret-file", str(secret), "--reviewer-secret-file", str(reviewer_secret),
        )
        claimed = self.cli("tasks", *claim_args)
        self.assertEqual(claimed.returncode, 0, claimed.stderr)

        keep_plan = self.cli("tasks", "plan", input_value=self.simple_request("keep-flow", "executor-c"))
        self.assertEqual(keep_plan.returncode, 0, keep_plan.stderr)
        keep_secret = Path(self.temporary.name) / "keep.secret"
        keep_reviewer = Path(self.temporary.name) / "keep.reviewer.secret"
        keep_claim = self.cli("tasks", "claim", "--task-id", "keep-flow:primary", "--plan-id", "keep-flow",
                              "--direction-id", "primary", "--owner", "executor-c", "--role", "executor",
                              "--effort", "low", "--paths", "platform/tools/unrelated.py",
                              "--secret-file", str(keep_secret), "--reviewer-secret-file", str(keep_reviewer))
        self.assertEqual(keep_claim.returncode, 0, keep_claim.stderr)
        conflict_plan = self.cli("tasks", "plan", input_value=self.plan_request(
            "conflict-flow", [{"id": "child"}], [{"id": "executor-b", "role": "executor"}],
        ))
        self.assertEqual(conflict_plan.returncode, 0, conflict_plan.stderr)
        first = self.cli("tasks", "claim", "--task-id", "conflict-flow:child", "--plan-id", "conflict-flow",
                         "--direction-id", "child", "--owner", "executor-b", "--role", "executor", "--effort", "low",
                         "--paths", "platform/tools/task.py/child", "--secret-file", str(Path(self.temporary.name) / "other.secret"),
                         "--reviewer-secret-file", str(Path(self.temporary.name) / "other.reviewer.secret"))
        self.assertEqual(first.returncode, 2)
        failure = self.report("failed gate", "failed")
        wrong_report = self.report("done")
        denied = self.cli("tasks", "report", "--task-id", task_id, "--owner", "/root/other",
                          "--secret-file", str(secret), input_value=wrong_report)
        self.assertEqual(denied.returncode, 2, denied.stderr)
        good_owner = self.cli("tasks", "report", "--task-id", task_id, "--owner", "/root/baseline",
                              "--secret-file", str(secret), input_value=failure)
        self.assertEqual(good_owner.returncode, 0, good_owner.stderr)
        wrong_reviewer = Path(self.temporary.name) / "wrong.secret"
        wrong_reviewer.write_text("wrong\n", encoding="ascii")
        wrong_reviewer.chmod(0o600)
        denied_accept = self.cli("tasks", "review", "--task-id", task_id, "--reviewer", "/root",
                                 "--reviewer-secret-file", str(wrong_reviewer), "--decision", "accept",
                                 "--source-sha", self.identity["head"], "--feedback", "I reviewed this failed gate carefully.")
        self.assertEqual(denied_accept.returncode, 2)
        visible = self.cli("tasks", "show-report", "--task-id", task_id, "--reviewer", "/root",
                           "--reviewer-secret-file", str(reviewer_secret))
        self.assertEqual(visible.returncode, 0, visible.stderr)
        self.assertEqual(json.loads(visible.stdout)["report"]["status"], "failed")
        denied_failed = self.cli("tasks", "review", "--task-id", task_id, "--reviewer", "/root",
                                 "--reviewer-secret-file", str(reviewer_secret), "--decision", "accept",
                                 "--source-sha", self.identity["head"], "--feedback", "I reviewed this failed gate carefully.")
        self.assertEqual(denied_failed.returncode, 2)
        revised = self.cli("tasks", "review", "--task-id", task_id, "--reviewer", "/root",
                           "--reviewer-secret-file", str(reviewer_secret), "--decision", "revise",
                           "--source-sha", self.identity["head"], "--feedback", "Please provide a successful test receipt.")
        self.assertEqual(revised.returncode, 0, revised.stderr)
        repaired = self.cli("tasks", "report", "--task-id", task_id, "--owner", "/root/baseline",
                            "--secret-file", str(secret), input_value=wrong_report)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        accepted = self.cli("tasks", "review", "--task-id", task_id, "--reviewer", "/root",
                            "--reviewer-secret-file", str(reviewer_secret), "--decision", "accept",
                            "--source-sha", self.identity["head"], "--feedback", "I checked the exact source and receipt.")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        status = self.cli("tasks", "task-status", "--task-id", task_id)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["status"], "accepted")
        released = self.cli("tasks", "release", "--task-id", task_id, "--owner", "/root/baseline",
                            "--secret-file", str(secret), "--reviewer", "/root",
                            "--reviewer-secret-file", str(reviewer_secret))
        self.assertEqual(released.returncode, 0, released.stderr)
        self.assertFalse(secret.exists())
        self.assertFalse(reviewer_secret.exists())
        after_release = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertNotIn(task_id, after_release["claims"])
        self.assertIn("keep-flow:primary", after_release["claims"])
        self.cli("tasks", "release", "--task-id", "keep-flow:primary", "--owner", "executor-c",
                 "--secret-file", str(keep_secret), "--reviewer", "orchestrator",
                 "--reviewer-secret-file", str(keep_reviewer))

        reopen_plan = self.cli("tasks", "plan", input_value=self.simple_request("resume", "same-agent"))
        self.assertEqual(reopen_plan.returncode, 0, reopen_plan.stderr)
        reopen_secret = Path(self.temporary.name) / "reopen.secret"
        reopen_reviewer = Path(self.temporary.name) / "reopen.reviewer.secret"
        resume_args = ("claim", "--task-id", "resume:primary", "--plan-id", "resume", "--direction-id", "primary",
                       "--owner", "same-agent", "--role", "executor", "--effort", "low",
                       "--paths", "platform/tools/resume.py", "--secret-file", str(reopen_secret),
                       "--reviewer-secret-file", str(reopen_reviewer))
        reopened_claim = self.cli("tasks", *resume_args)
        self.assertEqual(reopened_claim.returncode, 0, reopened_claim.stderr)
        reported = self.cli("tasks", "report", "--task-id", "resume:primary", "--owner", "same-agent",
                            "--secret-file", str(reopen_secret), input_value=self.report("blocked", "blocked"))
        self.assertEqual(reported.returncode, 0, reported.stderr)
        reviewed = self.cli("tasks", "review", "--task-id", "resume:primary", "--reviewer", "orchestrator",
                            "--reviewer-secret-file", str(reopen_reviewer), "--decision", "reassign",
                            "--source-sha", self.identity["head"], "--feedback", "Resolve missing dependency first",
                            "--measurements", input_value={"cause": "dependency", "receipt_sha256": "c" * 64})
        self.assertEqual(reviewed.returncode, 0, reviewed.stderr)
        self.cli("tasks", "release", "--task-id", "resume:primary", "--owner", "same-agent",
                 "--secret-file", str(reopen_secret), "--reviewer-secret-file", str(reopen_reviewer))
        reopened_plan = self.cli("tasks", "plan", input_value={
            **self.simple_request("resume", "same-agent"), "repairs": {"primary": "e" * 64},
        })
        self.assertEqual(reopened_plan.returncode, 0, reopened_plan.stderr)
        reopened_secret = Path(self.temporary.name) / "reopen-again.secret"
        reopened_reviewer = Path(self.temporary.name) / "reopen-again.reviewer.secret"
        resume_args = (*resume_args[:resume_args.index("--secret-file")], "--secret-file", str(reopened_secret),
                       "--reviewer-secret-file", str(reopened_reviewer))
        reopened_again = self.cli("tasks", *resume_args)
        self.assertEqual(reopened_again.returncode, 0, reopened_again.stderr)
        continuity = json.loads(reopened_again.stdout)["continuity"]
        self.assertEqual(continuity["assignment_count"], 2)
        self.cli("tasks", "release", "--task-id", "resume:primary", "--owner", "same-agent",
                 "--secret-file", str(reopened_secret), "--reviewer-secret-file", str(reopened_reviewer))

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
        other_plan = self.cli("tasks", "plan", input_value=self.simple_request("foreign-secret", "executor"),
                              cwd=other_worktree)
        self.assertEqual(other_plan.returncode, 0, other_plan.stderr)
        foreign_owner_secret = Path(self.temporary.name) / "foreign-owner.secret"
        foreign_reviewer_secret = Path(self.temporary.name) / "foreign-reviewer.secret"
        independent_claim = self.cli(
            "tasks", "claim", "--task-id", "foreign-secret:primary", "--plan-id", "foreign-secret",
            "--direction-id", "primary", "--owner", "executor", "--role", "executor", "--effort", "low",
            "--paths", "platform/tools/shared-worktree.py", "--secret-file", str(foreign_owner_secret),
            "--reviewer-secret-file", str(foreign_reviewer_secret),
            cwd=other_worktree,
        )
        self.assertEqual(independent_claim.returncode, 0, independent_claim.stderr)
        self.assertTrue(foreign_owner_secret.exists())
        self.assertTrue(foreign_reviewer_secret.exists())

        conflict_plan = self.cli("tasks", "plan", input_value=self.simple_request("shared-path-conflict", "local-executor"))
        self.assertEqual(conflict_plan.returncode, 0, conflict_plan.stderr)
        shared_path_conflict = self.cli(
            "tasks", "claim", "--task-id", "shared-path-conflict:primary", "--plan-id", "shared-path-conflict",
            "--direction-id", "primary", "--owner", "local-executor", "--role", "executor", "--effort", "low",
            "--paths", "platform/tools/shared-worktree.py/child",
            "--secret-file", str(Path(self.temporary.name) / "conflict-owner.secret"),
            "--reviewer-secret-file", str(Path(self.temporary.name) / "conflict-reviewer.secret"),
        )
        self.assertEqual(shared_path_conflict.returncode, 2)
        self.assertIn("ownership conflict", shared_path_conflict.stderr)

        secret_path_plan = self.cli("tasks", "plan", input_value=self.simple_request("foreign-secret-path", "local-secret-owner"))
        self.assertEqual(secret_path_plan.returncode, 0, secret_path_plan.stderr)
        secret_in_linked_worktree = self.cli(
            "tasks", "claim", "--task-id", "foreign-secret-path:primary", "--plan-id", "foreign-secret-path",
            "--direction-id", "primary", "--owner", "local-secret-owner", "--role", "executor", "--effort", "low",
            "--paths", "platform/tools/secret-test.py", "--secret-file", str(private_dir / "claim.secret"),
            "--reviewer-secret-file", str(Path(self.temporary.name) / "foreign-path-reviewer.secret"),
        )
        self.assertEqual(secret_in_linked_worktree.returncode, 2)
        self.assertIn("outside every linked worktree", secret_in_linked_worktree.stderr)
        self.assertFalse((private_dir / "claim.secret").exists())

        released_foreign = self.cli(
            "tasks", "release", "--task-id", "foreign-secret:primary", "--owner", "executor",
            "--secret-file", str(foreign_owner_secret), "--reviewer", "orchestrator",
            "--reviewer-secret-file", str(foreign_reviewer_secret), cwd=other_worktree,
        )
        self.assertEqual(released_foreign.returncode, 0, released_foreign.stderr)
        self.assertFalse(foreign_owner_secret.exists())
        self.assertFalse(foreign_reviewer_secret.exists())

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

    def test_nested_lead_requires_executor_even_with_ready_reviewer_work(self) -> None:
        with (self.root / ".codex/config.toml").open("a", encoding="utf-8") as config:
            config.write('[agents.release_safety_reviewer]\nconfig_file = "agents/release-safety-reviewer.toml"\n')
        (self.root / ".codex/agents/release-safety-reviewer.toml").write_text(
            'name = "release_safety_reviewer"\n', encoding="utf-8",
        )
        lead = {"id": "lead", "role": "orchestrator", "model": "gpt-6.3-astra", "effort": "high"}
        reviewer = {"id": "reviewer", "role": "release_safety_reviewer"}
        request = self.plan_request(
            "review-team", [{"id": "review", "role": reviewer["role"]}, {"id": "work"}], [lead, reviewer],
        )
        request.update(nested_delegation=True, lead_profile={**PROFILE, "complexity": "complex"},
                       inventory={"gpt-6-luna": ["low"], "gpt-6.3-astra": ["high"]})
        review_only = tasks._plan_task_request(self.identity, request)
        self.assertIsNone(review_only["lead"])
        self.assertEqual(review_only["delegation_mode"], "root-coordinated")
        self.assertEqual([item["id"] for item in review_only["admitted"]], ["review"])
        request.update(available_slots=3, native_worker_fallback=True,
                       available_agents=[lead, {**reviewer, **LIVE}, {"id": "leaf", "role": "worker", **LIVE}])
        with_executor = tasks._plan_task_request(self.identity, request)
        self.assertEqual(with_executor["lead"]["owner"], "lead")
        self.assertEqual(with_executor["delegation_mode"], "lead-with-executor")
        self.assertEqual(with_executor["admitted"][1]["session_role"], "worker")
        self.assertEqual(with_executor["admitted"][1]["owner_role"], "executor")

    def test_plan_and_direction_cannot_share_the_task_separator(self) -> None:
        for plan_id, direction in (("a:b", "c"), ("a", "b:c")):
            with self.subTest(plan_id=plan_id, direction=direction):
                with self.assertRaisesRegex(tasks.OrchestratorError, "safe task ID"):
                    tasks._plan_task_request(self.identity, self.plan_request(plan_id, [{"id": direction}], []))
        self.assertEqual(tasks._direction_task_id("a-b", "c.d"), "a-b:c.d")

    def test_retirement_preserves_foreign_and_unbound_released_tasks(self) -> None:
        request = self.plan_request("legacy", [{"id": "leaf"}], [])
        tasks._plan_task_request(self.identity, request)
        path = tasks.registry_path(self.identity)
        data = tasks._load_registry(path, self.identity)
        # A legacy plan a:b with direction c shares a key with a and b:c.
        plan = data["plans"]["a:b"] = data["plans"].pop("legacy")
        plan["definition"]["directions"][0]["id"] = "c"
        direction = plan["directions"]["c"] = plan["directions"].pop("leaf")
        direction["task_id"] = "a:b:c"
        for binding in ({"plan_id": "a", "direction_id": "b:c"},
                        {"plan_id": "a:b", "direction_id": "foreign"}, {}):
            with self.subTest(binding=binding):
                data["tasks"]["a:b:c"] = {"status": "released", "owner": "other", **binding}
                tasks._write_registry(path, data)
                digest = tasks.task_status(self.identity, "a:b")["plan_sha256"]
                with self.assertRaisesRegex(tasks.OrchestratorError, "task binding"):
                    tasks.forget_plan(self.identity, "a:b", "root", digest)
                self.assertEqual(tasks._load_registry(path, self.identity), data)
        plan["expires_at"] = tasks._timestamp(tasks._utcnow() - timedelta(seconds=1))
        tasks._write_registry(path, data)
        tasks._plan_task_request(self.identity, self.simple_request("unrelated", "new-worker"))
        after = tasks._load_registry(path, self.identity)
        self.assertEqual(after["plans"]["a:b"], plan)
        self.assertEqual(after["tasks"], data["tasks"])

    def test_forget_plan_requires_exact_digest_and_no_active_or_unresolved_work(self) -> None:
        request = self.plan_request(
            "retire-plan", [{"id": "leaf"}], [{"id": "worker-a", "role": "executor"}],
        )
        planned = tasks._plan_task_request(self.identity, request)
        self.assertEqual(planned["admitted"][0]["owner"], "worker-a")
        retained = self.plan_request("retained-plan", [{"id": "leaf"}], [])
        tasks._plan_task_request(self.identity, retained)
        registry_path = tasks.registry_path(self.identity)
        data = tasks._load_registry(registry_path, self.identity)
        data["plans"]["retire-plan"].pop("coordinator")
        tasks._write_registry(registry_path, data)
        digest = tasks.task_status(self.identity, "retire-plan")["plan_sha256"]
        with self.assertRaisesRegex(tasks.OrchestratorError, "has an admitted direction"):
            tasks.forget_plan(self.identity, "retire-plan", "root", digest)

        direction = planned["admitted"][0]
        owner_token, reviewer_token = tasks.claim_planned_task(
            self.identity, direction["task_id"], direction["owner"], direction["owner_role"],
            direction["effort"], "retire-plan", "leaf", "orchestrator", ["README.md"], [],
        )
        digest = tasks.task_status(self.identity, "retire-plan")["plan_sha256"]
        with self.assertRaisesRegex(tasks.OrchestratorError, "active claim"):
            tasks.forget_plan(self.identity, "retire-plan", "root", digest)
        tasks.release_task(
            self.identity, direction["task_id"], direction["owner"], owner_token,
            "orchestrator", reviewer_token,
        )

        digest = tasks.task_status(self.identity, "retire-plan")["plan_sha256"]
        with self.assertRaisesRegex(tasks.OrchestratorError, "exact plan changed"):
            tasks.forget_plan(self.identity, "retire-plan", "root", "0" * 64)
        with self.assertRaisesRegex(tasks.OrchestratorError, "root coordinator"):
            tasks.forget_plan(self.identity, "retire-plan", "worker-a", digest)
        retired = tasks.forget_plan(self.identity, "retire-plan", "root", digest)
        self.assertEqual(retired, digest)
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        self.assertNotIn("retire-plan", data["plans"])
        self.assertNotIn("retire-plan:leaf", data["tasks"])
        self.assertIn("retained-plan", data["plans"])
        self.assertIn(hashlib.sha256(b"retire-plan").hexdigest(), data["plan_tombstones"])
        with self.assertRaisesRegex(tasks.OrchestratorError, "exact plan is unavailable"):
            tasks.forget_plan(self.identity, "retire-plan", "root", digest)
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot be reused"):
            tasks._plan_task_request(self.identity, request)

    def test_forget_plan_refuses_expired_unresolved_assignment(self) -> None:
        request = self.plan_request(
            "retire-expired", [{"id": "leaf"}], [{"id": "worker-a", "role": "executor"}],
        )
        tasks._plan_task_request(self.identity, request)
        data = tasks._load_registry(tasks.registry_path(self.identity), self.identity)
        data["plans"]["retire-expired"]["expires_at"] = tasks._timestamp(
            tasks._utcnow() - timedelta(seconds=1)
        )
        tasks._write_registry(tasks.registry_path(self.identity), data)
        digest = tasks.task_status(self.identity, "retire-expired")["plan_sha256"]
        with self.assertRaisesRegex(tasks.OrchestratorError, "expired plans"):
            tasks.forget_plan(self.identity, "retire-expired", "root", digest)
        new_request = self.plan_request(
            "after-expired", [{"id": "next"}], [{"id": "worker-a", "role": "executor"}],
        )
        admitted = tasks._plan_task_request(self.identity, new_request)["admitted"]
        self.assertEqual([item["id"] for item in admitted], ["next"])
        with self.assertRaisesRegex(tasks.OrchestratorError, "expired plan ID cannot be reused"):
            tasks._plan_task_request(self.identity, request)
        with self.assertRaisesRegex(tasks.OrchestratorError, "plan has expired"):
            tasks.claim_planned_task(
                self.identity, "retire-expired:leaf", "worker-a", "executor", "low",
                "retire-expired", "leaf", "orchestrator", ["README.md"], [],
            )
        for number in range(tasks.MAX_PLAN_RECORDS - 2):
            tasks._plan_task_request(self.identity, self.plan_request(f"queued-{number}", [{"id": "one"}], []))
        with self.assertRaisesRegex(tasks.OrchestratorError, "plan registry limit"):
            tasks._plan_task_request(self.identity, self.simple_request("over-limit", "another"))
        self.assertEqual(tasks.task_status(self.identity, "retire-expired")["plan_sha256"], digest)

    def test_expired_claim_keeps_ownership_until_review_and_release(self) -> None:
        request = self.simple_request("held", "worker-a")
        tasks._plan_task_request(self.identity, request)
        owner, reviewer = tasks.claim_planned_task(
            self.identity, "held:primary", "worker-a", "executor", "low",
            "held", "primary", "orchestrator", ["README.md"], [],
        )
        tasks._plan_task_request(self.identity, self.plan_request("clean", [{"id": "leaf"}], []))
        path = tasks.registry_path(self.identity)
        data = tasks._load_registry(path, self.identity)
        for plan in data["plans"].values():
            plan["expires_at"] = tasks._timestamp(tasks._utcnow() - timedelta(seconds=1))
        tasks._write_registry(path, data)
        other = self.simple_request("other", "worker-b")
        self.assertEqual(len(tasks._plan_task_request(self.identity, other)["admitted"]), 1)
        preserved = tasks._load_registry(path, self.identity)
        self.assertNotIn("clean", preserved["plans"])
        self.assertEqual(preserved["plans"]["held"], data["plans"]["held"])
        self.assertEqual(preserved["claims"], data["claims"])
        with self.assertRaisesRegex(tasks.OrchestratorError, "ownership conflict"):
            tasks.claim_planned_task(
                self.identity, "other:primary", "worker-b", "executor", "low",
                "other", "primary", "orchestrator", ["README.md"], [],
            )
        tasks.report_task(self.identity, "held:primary", "worker-a", owner, self.report())
        tasks.review_task(
            self.identity, "held:primary", "orchestrator", "accept", self.identity["head"],
            "Reviewed proof from the original owner after plan expiration.", reviewer,
        )
        tasks.release_task(self.identity, "held:primary", "worker-a", owner, "orchestrator", reviewer)
        tasks._plan_task_request(self.identity, other)
        after = tasks._load_registry(path, self.identity)
        self.assertNotIn("held", after["plans"])
        self.assertIn(hashlib.sha256(b"held").hexdigest(), after["plan_tombstones"])
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot be reused"):
            tasks._plan_task_request(self.identity, request)

    def _full_registry(self) -> tuple[Path, dict]:
        """Reproduce the v1 limits with queued plans and unexpired digests."""
        tasks._plan_task_request(self.identity, self.plan_request("queued", [{"id": "leaf"}], []))
        path = tasks.registry_path(self.identity)
        data = tasks._load_registry(path, self.identity)
        for index in range(tasks.MAX_PLAN_RECORDS - len(data["plans"])):
            plan_id = f"queued-{index}"
            plan = data["plans"][plan_id] = deepcopy(data["plans"]["queued"])
            plan["directions"]["leaf"]["task_id"] = f"{plan_id}:leaf"
        expiry = tasks._timestamp(tasks._utcnow() + timedelta(days=25))
        data["plan_tombstones"] = {
            hashlib.sha256(f"retired-{index}".encode()).hexdigest(): expiry for index in range(128)
        }
        return path, data

    def _check_oldest_terminal_plan_retirement(self) -> None:
        # A newer eligible plan sorts before this one by ID.
        request = self.simple_request("z-finished", "worker-a")
        tasks._plan_task_request(self.identity, request)
        owner, reviewer = tasks.claim_planned_task(
            self.identity, "z-finished:primary", "worker-a", "executor", "low",
            "z-finished", "primary", "orchestrator", ["README.md"], [],
        )
        tasks.report_task(self.identity, "z-finished:primary", "worker-a", owner, self.report())
        tasks.review_task(self.identity, "z-finished:primary", "orchestrator", "accept", self.identity["head"],
                          "Reviewed the completed work.", reviewer)
        tasks.release_task(self.identity, "z-finished:primary", "worker-a", owner, "orchestrator", reviewer)
        path, data = self._full_registry()
        data["plans"]["queued-0"]["directions"]["leaf"]["status"] = "stopped"
        data["plans"]["z-finished"]["created_at"] = tasks._timestamp(tasks._utcnow() - timedelta(days=1))
        tasks._write_registry(path, data)
        ledger = tasks.metrics.read(path)
        before = tasks._utcnow()
        tasks._plan_task_request(self.identity, request)  # Refresh must not evict another plan.
        self.assertEqual(tasks._load_registry(path, self.identity), data)
        new = self.simple_request("new", "worker-b")
        with self.assertRaisesRegex(tasks.OrchestratorError, "repair receipts"):
            tasks._plan_task_request(self.identity, {**new, "repairs": {"foreign": "invalid"}})
        self.assertEqual(tasks._load_registry(path, self.identity), data)
        self.assertEqual(len(tasks._plan_task_request(self.identity, new)["admitted"]), 1)
        after = tasks._load_registry(path, self.identity)
        self.assertEqual(set(after["plans"]), (set(data["plans"]) - {"z-finished"}) | {"new"})
        self.assertEqual(tasks.metrics.read(path)["outcomes"], ledger["outcomes"])
        expiry = after["plan_tombstones"].pop(hashlib.sha256(b"z-finished").hexdigest())
        self.assertGreaterEqual(tasks._parse_timestamp(expiry), before + tasks.PLAN_TTL)
        self.assertEqual(after["plan_tombstones"], data["plan_tombstones"])
        for replay in ("z-finished", "retired-0"):
            with self.assertRaisesRegex(tasks.OrchestratorError, "cannot be reused"):
                tasks._plan_task_request(self.identity, {**request, "task_id": replay})

    def _check_protected_plans(self) -> None:
        path, data = self._full_registry()
        plans = data["plans"]
        for index in range(8):
            plans[f"queued-{index}"]["directions"]["leaf"]["status"] = "stopped"
        plans["queued-0"]["coordinator"] = "foreign"
        plans["queued-1"]["directions"]["leaf"]["assigned_owner"] = "worker"
        plans["queued-2"]["directions"]["leaf"]["task_id"] = "foreign:leaf"
        plans["queued-3"]["definition"]["directions"].append({"id": "missing"})
        data["claims"]["queued-4:leaf"] = {"plan_id": "queued-4", "direction_id": "leaf"}
        for index, status in enumerate(("released", "queued_for_reassignment", "reported"), 5):
            data["tasks"][f"queued-{index}:leaf"] = {
                "status": status, "plan_id": f"queued-{index}", "direction_id": "leaf",
            }
        plans["queued-8"]["directions"]["leaf"].update(
            assigned_owner="worker", launch={"challenger": {"trial": True}},
        )
        mixed = plans["queued-9"]
        mixed["definition"]["directions"].append({"id": "done"})
        mixed["directions"]["done"] = {"task_id": "queued-9:done", "status": "accepted"}
        tasks._write_registry(path, data)
        with self.assertRaisesRegex(tasks.OrchestratorError, "plan registry limit"):
            tasks._plan_task_request(self.identity, self.simple_request("blocked", "worker-b"))
        self.assertEqual(tasks._load_registry(path, self.identity), data)

    def _check_concurrent_new_plans_share_one_terminal_slot(self) -> None:
        path, data = self._full_registry()
        data["plans"]["queued"]["directions"]["leaf"]["status"] = "stopped"
        tasks._write_registry(path, data)

        def create(name: str) -> subprocess.CompletedProcess[str]:
            return self.cli("tasks", "plan", input_value=self.simple_request(name, "worker"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, ("first", "second")))
        self.assertEqual(sorted(result.returncode for result in results), [0, 2])
        self.assertIn("plan registry limit", next(result.stderr for result in results if result.returncode))
        after = tasks._load_registry(path, self.identity)
        self.assertEqual(len(after["plans"]), tasks.MAX_PLAN_RECORDS)
        self.assertEqual(len({"first", "second"} & after["plans"].keys()), 1)
        self.assertIn(hashlib.sha256(b"queued").hexdigest(), after["plan_tombstones"])

    def _check_tombstone_saturation_and_expiry(self) -> None:
        path, data = self._full_registry()
        data["plans"]["queued"]["directions"]["leaf"]["status"] = "stopped"
        request = self.simple_request("replacement", "worker")
        expiry = tasks._timestamp(tasks._utcnow() + timedelta(days=1))
        marks = data["plan_tombstones"] = {
            hashlib.sha256(str(index).encode()).hexdigest(): expiry for index in range(tasks.MAX_PLAN_TOMBSTONES)
        }
        key = next(iter(marks))
        for value, error in ((expiry, "tombstone limit"), ("invalid", "timestamp")):
            marks[key] = value
            tasks._write_registry(path, data)
            with self.assertRaisesRegex(tasks.OrchestratorError, error):
                tasks._plan_task_request(self.identity, request)
            self.assertEqual(tasks._load_registry(path, self.identity), data)
        marks[key] = tasks._timestamp(tasks._utcnow() - timedelta(seconds=1))
        tasks._write_registry(path, data)
        tasks._plan_task_request(self.identity, request)
        after = tasks._load_registry(path, self.identity)
        self.assertNotIn(key, after["plan_tombstones"])
        self.assertEqual(len(after["plan_tombstones"]), tasks.MAX_PLAN_TOMBSTONES)
        self.assertIn("replacement", after["plans"])

    def test_forget_plan_prunes_expired_tombstones_and_fails_closed_at_live_limit(self) -> None:
        request = self.plan_request("retire-tombstone", [{"id": "leaf"}], [])
        tasks._plan_task_request(self.identity, request)
        path = tasks.registry_path(self.identity)
        data = tasks._load_registry(path, self.identity)
        now = tasks._utcnow()
        data["plan_tombstones"] = {
            hashlib.sha256(f"expired-{index}".encode()).hexdigest(): tasks._timestamp(
                now - timedelta(seconds=1)
            )
            for index in range(tasks.MAX_PLAN_TOMBSTONES - 1)
        }
        data["plan_tombstones"][hashlib.sha256(b"live-tombstone").hexdigest()] = tasks._timestamp(
            now + timedelta(days=1)
        )
        tasks._write_registry(path, data)
        digest = tasks.task_status(self.identity, "retire-tombstone")["plan_sha256"]
        tasks.forget_plan(self.identity, "retire-tombstone", "root", digest)
        data = tasks._load_registry(path, self.identity)
        self.assertEqual(len(data["plan_tombstones"]), 2)
        self.assertIn(hashlib.sha256(b"live-tombstone").hexdigest(), data["plan_tombstones"])

        request = self.plan_request("preserve-at-limit", [{"id": "leaf"}], [])
        tasks._plan_task_request(self.identity, request)
        data = tasks._load_registry(path, self.identity)
        data["plan_tombstones"] = {
            hashlib.sha256(f"live-{index}".encode()).hexdigest(): tasks._timestamp(
                tasks._utcnow() + timedelta(days=1)
            )
            for index in range(tasks.MAX_PLAN_TOMBSTONES)
        }
        tasks._write_registry(path, data)
        digest = tasks.task_status(self.identity, "preserve-at-limit")["plan_sha256"]
        with self.assertRaisesRegex(tasks.OrchestratorError, "tombstone limit"):
            tasks.forget_plan(self.identity, "preserve-at-limit", "root", digest)
        after = tasks._load_registry(path, self.identity)
        self.assertIn("preserve-at-limit", after["plans"])
        self.assertEqual(len(after["plan_tombstones"]), tasks.MAX_PLAN_TOMBSTONES)
        after["plans"]["preserve-at-limit"]["expires_at"] = tasks._timestamp(now - timedelta(seconds=1))
        tasks._write_registry(path, after)
        tasks._plan_task_request(self.identity, self.simple_request("free-slot", "worker-a"))
        retained = tasks._load_registry(path, self.identity)
        self.assertEqual(retained["plans"]["preserve-at-limit"], after["plans"]["preserve-at-limit"])
        self.assertEqual(retained["plan_tombstones"], after["plan_tombstones"])

        for scenario in (
            self._check_oldest_terminal_plan_retirement,
            self._check_protected_plans,
            self._check_concurrent_new_plans_share_one_terminal_slot,
            self._check_tombstone_saturation_and_expiry,
        ):
            with self.subTest(capacity=scenario.__name__):
                tasks._write_registry(path, tasks._empty_registry(self.identity))
                scenario()

    def test_contract_hook_is_available(self) -> None:
        self.assertEqual(tasks.check_contracts(Path(__file__).resolve().parents[2]), [])


if __name__ == "__main__":
    unittest.main()
