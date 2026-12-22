"""Hermetic common-Git-directory measurements, review and launch bindings."""

import argparse
import json
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

from tests import test_platform_orchestrator_tasks as fixtures
from tools import platform_orchestrator_metrics as metrics
from tools import platform_orchestrator_tasks as tasks


PROFILE = {
    "kind": "docs", "complexity": "simple", "components": 1, "risk": "low",
    "regression": "low", "uncertainty": "low", "architecture": False,
}
PAIR = {"model": "gpt-6-luna", "effort": "high"}
INVENTORY = {"gpt-6-luna": ["high"], "gpt-6.2-sol": ["medium"]}
MEASURED = {"receipt_sha256": "a" * 64, "tokens": 100, "work_cost": 8, "checks_cost": 5,
            "review_cost": 3, "findings": 0, "errors": 0}


class AgentMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = fixtures.OrchestratorTasksTests()
        self.repo.setUp()
        self.addCleanup(self.repo.tearDown)
        self.identity = self.repo.identity
        self.path = tasks.registry_path(self.identity)
        self.file = self.path.with_name(metrics.NAME)
        self.request = {
            "task_id": "private-id", "profile": PROFILE, "inventory": INVENTORY, "available_slots": 1,
            "available_agents": [{"id": "private-owner", "role": "executor", **PAIR}],
        }

    def claim(self) -> None:
        plan = tasks._plan_task_request(self.identity, self.request)
        job, = plan["admitted"]
        self.task = job["task_id"]
        self.owner = job["owner"]
        self.token, self.reviewer = tasks.claim_planned_task(
            self.identity, self.task, self.owner, job["role"], job["effort"],
            plan["plan_id"], job["id"], "/root", ["README.md"], [],
        )

    def report(self, status: str = "completed") -> None:
        tasks.report_task(self.identity, self.task, self.owner, self.token,
                          self.repo.report("private report content", status))

    def review(self, decision: str, measurements=None) -> None:
        tasks.review_task(self.identity, self.task, "/root", decision, self.identity["head"],
                          "private reviewer feedback", self.reviewer, measurements=measurements)

    def release(self) -> None:
        tasks.release_task(self.identity, self.task, self.owner, self.token, "/root", self.reviewer)

    def test_exact_session_match_and_no_stale_assignment(self) -> None:
        preflight = self.repo.cli("tasks", "recommend", input_value={"profile": PROFILE, "inventory": INVENTORY})
        self.assertEqual(preflight.returncode, 0, preflight.stderr)
        self.assertEqual(json.loads(preflight.stdout)["model"], PAIR["model"])
        initial = tasks._plan_task_request(self.identity, self.request)
        self.assertEqual(initial["admitted"][0]["effort"], "high")
        for inventory in ({}, {"gpt-6-luna": ["persistent"]}, {"gpt-6.2-sol": ["medium"]}):
            stale = tasks._plan_task_request(self.identity, {**self.request, "inventory": inventory})
            self.assertFalse(stale["admitted"])
            with self.assertRaises(tasks.OrchestratorError):
                tasks.claim_planned_task(self.identity, "private-id:primary", "private-owner", "executor",
                                         "high", "private-id", "primary", "/root", ["README.md"], [])

    def test_handoff_includes_checks_review_and_all_attempt_costs(self) -> None:
        self.claim()
        self.report("failed")
        self.review("reassign", {**MEASURED, "cause": "model", "findings": 2})
        self.release()
        stale = tasks._plan_task_request(self.identity, self.request)
        self.assertFalse(stale["admitted"])
        self.request["available_agents"] = [
            {"id": "private-replacement", "role": "executor", "model": "gpt-6.2-sol", "effort": "medium"},
        ]
        self.claim()
        self.report()
        self.review("accept", MEASURED)
        self.release()
        row, = metrics.read(self.path)["outcomes"]
        self.assertEqual([a["decision"] for a in row["attempts"]], ["reassign", "accept"])
        self.assertTrue(row["accepted"])
        self.assertFalse(row["first_pass"])
        self.assertEqual(row["measured_cost"], 32)
        self.assertEqual(row["findings"], 2)
        self.assertEqual(row["checks_failed"], 1)
        self.assertEqual(row["total_tokens"], 200)
        self.assertEqual(row["model"], PAIR["model"])
        self.assertEqual(row["attempts"][0]["model_source"], "session")
        self.assertEqual(row["attempts"][-1]["model"], "gpt-6.2-sol")
        self.assertGreaterEqual(row["elapsed_seconds"], 0)
        for secret in ("private", self.token, self.reviewer, self.identity["head"], "focused_test.py"):
            self.assertNotIn(secret, self.file.read_text())
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertIsNone(row["regression"])
        for result, code in (("no", 0), ("yes", 0), ("yes", 0), ("no", 2)):
            before = self.file.stat().st_ino
            updated = self.repo.cli("tasks", "metrics-followup", "--outcome-id", row["id"],
                                    "--regression", result, "--receipt-sha256", "d" * 64)
            self.assertEqual(updated.returncode, code, updated.stderr)
            if code == 0:
                self.assertEqual(json.loads(updated.stdout)["changed"], before != self.file.stat().st_ino)
        self.assertTrue(metrics.read(self.path)["outcomes"][0]["regression"])
        self.assertEqual(len(metrics.read(self.path)["outcomes"][0]["followups"]), 2)

        self.request.update(task_id="high-floor", planning_effort="high", required_effort="low",
                            available_agents=[{"id": "worker", "role": "executor", **PAIR}])
        self.claim()
        self.report("failed")
        self.review("reassign", {**MEASURED, "cause": "model"})
        previous = tasks.task_status(self.identity, self.task)["outcome_id"]
        self.release()
        for role, minimum in (("executor", "low"), ("orchestrator", "high")):
            result = self.repo.cli("tasks", "recommend", input_value={
                "profile": PROFILE, "inventory": INVENTORY, "role": role, "planning_effort": minimum,
                "previous_outcome_id": previous,
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["action"], "owner_review")
        replan = self.repo.cli("tasks", "plan", input_value={
            **self.request, "planning_effort": "low",
            "available_agents": [{"id": "replacement", "role": "executor", "model": "gpt-6.2-sol", "effort": "medium"}],
        })
        self.assertEqual(replan.returncode, 0, replan.stderr)
        self.assertEqual(json.loads(replan.stdout)["admitted"], [])
        self.assertEqual(json.loads(replan.stdout)["routes"]["primary"]["action"], "owner_review")

    def test_unknowns_and_unverified_inputs_do_not_turn_into_measurements(self) -> None:
        self.claim()
        self.report()
        for invalid in ({"prompt": "private"}, {"tokens": True}, {"tokens": -1},
                        {"model": "private"}, {"receipt_sha256": "not a receipt"}):
            with self.assertRaises(ValueError):
                self.review("accept", {**MEASURED, **invalid})
        self.review("revise")
        self.report()
        self.review("accept", MEASURED)
        self.release()
        row, = metrics.read(self.path)["outcomes"]
        self.assertIsNone(row["measured_cost"])
        self.assertIsNone(row["total_tokens"])
        self.assertEqual(row["revisions"], 1)
        self.assertFalse(row["first_pass"])

    def test_bad_ledger_preserves_review_and_replays_after_repair(self) -> None:
        self.claim()
        self.report("failed")
        target = self.repo.root / "README.md"
        self.file.symlink_to(target)
        with patch("sys.stderr") as warning:
            self.review("stop")
            self.assertTrue(warning.write.called)
        self.assertEqual(target.read_text(), "fixture\n")
        self.file.unlink()
        self.release()
        data = metrics.read(self.path)
        row, = data["outcomes"]
        self.assertFalse(row["accepted"])
        metrics.merge(data, [row])
        self.assertEqual(len(data["outcomes"]), 1)
        registry = tasks._load_registry(self.path, self.identity)
        registry["plans"]["private-id"]["expires_at"] = tasks._timestamp(tasks._utcnow() - timedelta(days=1))
        tasks._write_registry(self.path, registry)
        tasks._plan_task_request(self.identity, {**self.request, "task_id": "after-stop"})
        self.assertNotIn("private-id", tasks._load_registry(self.path, self.identity)["plans"])
        self.assertFalse(metrics.read(self.path)["outcomes"][0]["accepted"])
        os.chmod(self.file, 0o644)
        with self.assertRaises(ValueError):
            metrics.read(self.path)

    def test_repair_required_after_dependency_failure(self) -> None:
        self.claim()
        self.report("blocked")
        self.review("reassign", {**MEASURED, "cause": "dependency"})
        self.release()
        blocked = tasks._plan_task_request(self.identity, self.request)
        self.assertFalse(blocked["admitted"])
        self.request["repairs"] = {"primary": "c" * 64}
        missing = tasks._plan_task_request(self.identity, {
            **self.request, "inventory": {"gpt-6.2-sol": ["medium"]},
            "available_agents": [{"id": "other", "role": "executor", "model": "gpt-6.2-sol", "effort": "medium"}],
        })
        self.assertFalse(missing["admitted"])
        self.claim()
        self.report()
        self.review("reassign", {**MEASURED, "cause": "dependency"})
        self.release()
        exhausted = tasks._plan_task_request(self.identity, self.request)
        self.assertFalse(exhausted["admitted"])
        self.assertEqual(exhausted["routes"]["primary"]["action"], "owner_review")
        tasks.forget_task(self.identity, self.task, self.owner)
        self.assertFalse(tasks._plan_task_request(self.identity, self.request)["admitted"])
        status = self.repo.cli("tasks", "metrics-status")
        self.assertEqual(status.returncode, 0, status.stderr)
        summary, = json.loads(status.stdout)["assessments"]
        self.assertEqual(summary["measured_cost"], 32)
        self.assertEqual(summary["accepted"], 0)
        row, = metrics.read(self.path)["outcomes"]
        self.assertEqual(row["cause"], "dependency")
        self.assertEqual(row["measured_cost"], 32)

    def test_planner_persists_promotion_once_and_uses_manual_rollback(self) -> None:
        self.request.update(inventory={"gpt-6-luna": ["high", "medium"]},
                            challenger={"receipt_sha256": "f" * 64, "max_cost": 100})
        for index in range(37):
            trial = index >= 8 and index % 4 == 0
            self.request["task_id"] = f"work-{index}"
            self.request["available_agents"][0]["effort"] = "medium" if trial else "high"
            self.claim()
            if index == 8:
                concurrent = tasks._plan_task_request(self.identity, {**self.request, "task_id": "other"})
                self.assertFalse(concurrent["admitted"])
                self.assertNotIn("challenger", concurrent["routes"]["primary"])
            self.report()
            self.review("accept", {**MEASURED, "work_cost": 50 if trial else 100})
            outcome = tasks.task_status(self.identity, self.task)["outcome_id"]
            self.release()
            tasks._metrics_command(self.identity, argparse.Namespace(
                command="metrics-followup", outcome_id=outcome, regression="no", receipt_sha256="d" * 64,
            ))
        self.request["task_id"] = "after-trials"
        self.request["available_agents"][0]["effort"] = "high"
        for _ in range(2):
            stale = tasks._plan_task_request(self.identity, self.request)
            self.assertFalse(stale["admitted"])
            self.assertEqual(stale["routes"]["primary"]["effort"], "medium")
        status = self.repo.cli("tasks", "metrics-status")
        self.assertEqual(status.returncode, 0, status.stderr)
        data = json.loads(status.stdout)
        decision, = data["decisions"]
        self.assertEqual(decision["kind"], "promote")
        self.assertEqual(sorted(row["cost_per_accepted"] for row in data["assessments"]), [58, 108])
        self.assertEqual(sum(bool(row.get("challenger")) for row in data["outcomes"]), 8)
        self._check_late_regression_eviction(metrics.read(self.path))
        self.request["available_agents"][0]["effort"] = "medium"
        assignment, = tasks._plan_task_request(self.identity, self.request)["admitted"]
        undo = self.repo.cli("tasks", "metrics-rollback", "--decision-id", decision["id"])
        self.assertEqual(undo.returncode, 0, undo.stderr)
        with self.assertRaisesRegex(tasks.OrchestratorError, "recommendation changed"):
            tasks.claim_planned_task(self.identity, assignment["task_id"], assignment["owner"], "executor",
                                     "medium", "after-trials", "primary", "/root", ["README.md"], [])
        self.request["available_agents"][0]["effort"] = "high"
        plan = tasks._plan_task_request(self.identity, self.request)
        self.assertEqual(plan["admitted"][0]["effort"], "high")
        self.assertEqual([row["kind"] for row in metrics.read(self.path)["decisions"]], ["promote", "rollback"])

    def _check_late_regression_eviction(self, ledger) -> None:
        # Exercise the automatic reversal independently of manual rollback.
        repo = fixtures.OrchestratorTasksTests()
        repo.setUp()
        self.addCleanup(repo.tearDown)
        path = tasks.registry_path(repo.identity)
        rows = ledger["outcomes"]
        promotion, = ledger["decisions"]
        flagged = next(row for row in rows if row["challenger"])
        self.assertIn(flagged["id"], promotion["observation_ids"])
        other = {**rows[0], "cohort": None, "profile": None}
        count = metrics.MAX_OUTCOMES - len(rows) + rows.index(flagged)
        metrics.merge(ledger, [{**other, "id": f"{index:032x}"} for index in range(count)])
        self.assertEqual(rows[0]["id"], flagged["id"])
        tasks._save_metrics(path, ledger)
        update = repo.cli("tasks", "metrics-followup", "--outcome-id", flagged["id"],
                          "--regression", "yes", "--receipt-sha256", "e" * 64)
        self.assertEqual(update.returncode, 0, update.stderr)
        ledger = metrics.read(path)
        original, reversal = ledger["decisions"]
        self.assertEqual(original, promotion)
        self.assertEqual(reversal["id"], json.loads(update.stdout)["rollback_id"])
        self.assertEqual(reversal["observation_ids"], [flagged["id"]])
        self.assertEqual(reversal["stats"]["receipt_sha256"], "e" * 64)
        metrics.merge(ledger, [{**other, "id": "f" * 32}])
        self.assertNotIn(flagged["id"], [row["id"] for row in ledger["outcomes"]])
        tasks._save_metrics(path, ledger)
        for efforts, action in ((["high", "medium"], "assign"), (["medium"], "queue")):
            result = repo.cli("tasks", "recommend", input_value={
                "profile": PROFILE, "inventory": {"gpt-6-luna": efforts},
            })
            self.assertEqual(result.returncode, 0, result.stderr)
            choice = json.loads(result.stdout)
            self.assertEqual(choice["action"], action)
            self.assertEqual(choice["effort"], "high" if action == "assign" else None)
        self.assertEqual(metrics.read(path)["decisions"], [promotion, reversal])

    def test_legacy_release_retains_unreviewed_failure_without_inventing_a_model(self) -> None:
        self.task = "private-legacy"
        self.owner = "private-owner"
        self.token = tasks.claim_task(self.identity, self.task, self.owner, ["README.md"], [])
        self.report("failed")
        tasks.release_task(self.identity, self.task, self.owner, self.token)
        tasks.forget_task(self.identity, self.task, self.owner)
        row, = metrics.read(self.path)["outcomes"]
        self.assertFalse(row["accepted"])
        self.assertEqual(row["checks_failed"], 1)
        self.assertIsNone(row["model"])
        self.assertIsNone(row["effort"])
        self.assertIsNone(row["regression"])
        self.assertIsNone(row["measured_cost"])
        self.claim()
        self.report("failed")
        self.release()
        plan = tasks._plan_task_request(self.identity, {**self.request, "repairs": {"primary": "b" * 64}})
        self.assertEqual(plan["routes"]["primary"]["action"], "owner_review")
        self.assertFalse(plan["admitted"])

    def test_exact_outcome_for_review_and_no_mixed_attestation(self) -> None:
        self.claim()
        outcome = tasks.task_status(self.identity, self.task)["outcome_id"]
        self.report()
        with self.assertRaises(tasks.OrchestratorError):
            tasks.review_task(self.identity, self.task, "/root", "accept", self.identity["head"],
                              "wrong credentials cannot submit", self.token, measurements=MEASURED)
        self.assertFalse(self.file.exists())
        self.review("accept", {**MEASURED, "model": "gpt-6.2-sol"})
        self.release()
        row, = metrics.read(self.path)["outcomes"]
        self.assertEqual(row["id"], outcome)
        self.assertEqual(row["attempts"][0]["model_source"], "reviewer")
        self.assertIsNone(row["effort"])
        status = self.repo.cli("tasks", "metrics-status")
        self.assertEqual(status.returncode, 0, status.stderr)
        summary, = json.loads(status.stdout)["assessments"]
        self.assertEqual(summary["unattributed"], 1)
        self.assertEqual(summary["measured_cost"], 16)
        self.assertIsNone(summary["model"])
        self.assertIsNone(summary["effort"])

    def test_bounded_history_does_not_evict_decisions_or_late_regressions_on_replay(self) -> None:
        ledger = {"outcomes": [], "decisions": [{"id": "retained"}]}
        events = [{"id": str(i), "cohort": None, "attempts": [{"decision": "accept"}],
                   "accepted": True, "regression": None} for i in range(metrics.MAX_OUTCOMES + 1)]
        metrics.merge(ledger, events)
        self.assertEqual(len(ledger["outcomes"]), metrics.MAX_OUTCOMES)
        self.assertEqual(ledger["outcomes"][0]["id"], "1")
        pending = dict(events[-1])
        metrics.followup(ledger, pending["id"], True, "e" * 64)
        metrics.merge(ledger, [pending])
        self.assertTrue(ledger["outcomes"][-1]["regression"])
        self.assertEqual(ledger["decisions"][0]["id"], "retained")
        now = tasks._utcnow()
        cohort = metrics.policy.cohort_key(PROFILE)
        proof = {"receipt_sha256": "a" * 64, "max_cost": 12}
        ledger = {"outcomes": [], "decisions": []}
        for index in range(9):
            task, claim, data = {}, {"reports": [self.repo.report()]}, {}
            metrics.start(task, claim, {"profile": PROFILE, "cohort": cohort, "launch": PAIR}, now)
            metrics.finish(data, task, claim, "accept" if index else "stop", now, MEASURED)
            metrics.merge(ledger, data["metrics_pending"])
            if index:
                metrics.followup(ledger, task["measurement"]["id"], False, "d" * 64)
        metrics.merge(ledger, events[:metrics.MAX_OUTCOMES - 8])
        inventory = {"gpt-6-luna": ["high", "medium"]}
        self.assertEqual(ledger["evicted_at"], {cohort: now.isoformat()})
        blocked = metrics.recommend(ledger, PROFILE, inventory, now, challenger=proof)
        self.assertNotIn("challenger", blocked)
        self.assertIn("comparison_blocker", blocked)
        ledger["evicted_at"][cohort] = (now - timedelta(days=31)).isoformat()
        self.assertIn("challenger", metrics.recommend(ledger, PROFILE, inventory, now, challenger=proof))
        metrics.merge(ledger, [{**event, "id": "overflow-" + event["id"], "created_at": now.isoformat(),
                                "cohort": event["id"]} for event in events])
        metrics.merge(ledger, [{**event, "id": "extra-" + event["id"]} for event in events])
        self.assertEqual(len(ledger["evicted_at"]), metrics.MAX_OUTCOMES)
        self.assertEqual(ledger["overflow_at"], now.isoformat())

    def test_explicit_and_persisted_floors_override_missing_role_pins_only_for_live_routes(self) -> None:
        (self.repo.root / ".codex/agents/executor.toml").write_text('name = "executor"\n')
        (self.repo.root / ".codex/config.toml").write_text(
            '[agents]\nenabled = true\n[agents.executor]\nconfig_file = "agents/executor.toml"\n'
        )
        data = tasks._load_registry(self.path, self.identity)
        data["policy"]["decisions"].append({"value": "medium"})
        tasks._write_registry(self.path, data)
        inventory = {"gpt-6-luna": ["low"], "gpt-6.2-sol": ["medium", "high"]}
        for floor, expected in (("low", "medium"), ("high", "high"), ("xhigh", None)):
            inputs = {"profile": PROFILE, "inventory": inventory, "required_effort": floor}
            result = self.repo.cli("tasks", "recommend", input_value=inputs)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["effort"], expected)
            plan = tasks._plan_task_request(self.identity, {
                **inputs, "task_id": "floor-" + floor, "available_slots": 1,
                "available_agents": [{"id": "worker", "role": "executor",
                                      "model": "gpt-6.2-sol", "effort": expected or "high"}],
            })
            self.assertEqual([job["effort"] for job in plan["admitted"]], [expected] if expected else [])
        self.assertFalse(tasks.plan_tasks({
            "task_id": "legacy", "available_slots": 1, "available_agents": [{"id": "worker", "role": "executor"}],
            "required_effort": "medium",
        })["admitted"])

    def test_nested_lead_requires_approved_pair_and_available_executor(self) -> None:
        lead = {"id": "lead", "role": "orchestrator", "model": "gpt-6.3-astra", "effort": "high"}
        leaf = {"id": "worker", "role": "executor", **PAIR}
        request = {
            "task_id": "team", "complexity": "complex", "available_slots": 2, "nested_delegation": True,
            "directions": [{"id": "leaf", "profile": PROFILE, "required_effort": "medium"}],
            "lead_profile": {**PROFILE, "complexity": "complex"},
            "inventory": {**INVENTORY, "gpt-6.3-astra": ["high"]},
        }
        for agents, mode, count in (
            ([lead, leaf], "lead-with-executor", 1),
            ([{**lead, **PAIR}, leaf], "root-coordinated", 1),
            ([{**lead, "effort": "medium"}, leaf], "root-coordinated", 1),
            ([lead, {**leaf, "effort": "medium"}], "root-coordinated", 0),
        ):
            result = tasks._plan_task_request(self.identity, {**request, "available_agents": agents})
            self.assertEqual(result["delegation_mode"], mode)
            self.assertEqual(len(result["admitted"]), count)
            if result["lead"]:
                self.assertEqual(result["lead"]["model"], lead["model"])
                self.assertEqual(result["lead"]["effort"], lead["effort"])

    def test_pre_upgrade_claim_does_not_invent_complete_history(self) -> None:
        self.claim()
        self.report()
        data = tasks._load_registry(self.path, self.identity)
        del data["tasks"][self.task]["measurement"]
        del data["claims"][self.task]["attempt_started"]
        tasks._write_registry(self.path, data)
        self.review("accept", MEASURED)
        self.release()
        row, = metrics.read(self.path)["outcomes"]
        self.assertTrue(row["partial"])
        self.assertIsNone(row["elapsed_seconds"])
        self.assertIsNone(row["measured_cost"])
        self.assertIsNone(row["first_pass"])

    def test_elapsed_includes_repair_and_handoff_wait(self) -> None:
        task, claim, data = {}, {"reports": [self.repo.report()]}, {}
        start = tasks._utcnow()
        metrics.start(task, claim, {}, start)
        metrics.finish(data, task, claim, "reassign", start + timedelta(seconds=2), MEASURED)
        metrics.start(task, claim, {}, start + timedelta(seconds=10))
        metrics.finish(data, task, claim, "accept", start + timedelta(seconds=15), MEASURED)
        row, = data["metrics_pending"]
        self.assertEqual(row["elapsed_seconds"], 15)
        self.assertEqual([item["elapsed_seconds"] for item in row["attempts"]], [2, 5])
        self.assertEqual(row["measured_cost"], 32)

    def test_native_worker_only_with_explicit_fallback_and_bound_executor_contract(self) -> None:
        worker = {"id": "/root/actual_worker", "role": "worker", **PAIR}
        self.request.update(available_agents=[worker])
        for invalid in ({}, {"native_worker_fallback": "yes"},
                        {"native_worker_fallback": True, "available_agents": [{"id": "w", "role": "worker"}]},
                        {"native_worker_fallback": True, "available_slots": 2,
                         "available_agents": [worker, {"id": "already-live", "role": "executor", **PAIR}]}):
            with self.assertRaises(tasks.OrchestratorError):
                tasks._plan_task_request(self.identity, {**self.request, **invalid})
        self.request["native_worker_fallback"] = True
        lead_job = tasks._plan_task_request(self.identity, {
            **self.request, "task_id": "lead-only", "complexity": "complex",
            "directions": [{"id": "coordination", "role": "orchestrator"}],
        })
        self.assertFalse(lead_job["admitted"])
        self.claim()
        status = tasks.task_status(self.identity, self.task)
        self.assertEqual(status["owner"], worker["id"])
        self.assertEqual(status["owner_role"], "executor")
        self.assertEqual(status["session_role"], "worker")
        self.report()
        visible = tasks.show_report_task(self.identity, self.task, "/root", self.reviewer)
        self.assertEqual(visible["session_role"], "worker")
        self.review("accept")
        self.release()

    def test_self_review_rejected_but_legacy_dual_credential_release_allowed(self) -> None:
        self.request["available_agents"][0]["id"] = "/root"
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot review"):
            self.claim()
        self.token = tasks.claim_task(self.identity, "legacy", "/root", ["README.md"], [])
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot review"):
            tasks.bind_reviewer(self.identity, "legacy", "/root", self.token, "/root")
        reviewer = tasks.bind_reviewer(self.identity, "legacy", "/root", self.token, "orchestrator")
        tasks.report_task(self.identity, "legacy", "/root", self.token, self.repo.report())
        data = tasks._load_registry(self.path, self.identity)
        data["claims"]["legacy"]["reviewer"] = "/root"
        tasks._write_registry(self.path, data)
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot review"):
            tasks.show_report_task(self.identity, "legacy", "/root", reviewer)
        with self.assertRaisesRegex(tasks.OrchestratorError, "cannot review"):
            tasks.review_task(self.identity, "legacy", "/root", "accept", self.identity["head"],
                              "this self-review should fail", reviewer)
        tasks.release_task(self.identity, "legacy", "/root", self.token, "/root", reviewer)
