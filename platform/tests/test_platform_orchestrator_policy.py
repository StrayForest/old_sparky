from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from tools import platform_orchestrator_policy as policy


NOW = datetime(2026, 12, 21, tzinfo=timezone.utc)
PROFILE = {
    "kind": "docs", "components": 1, "complexity": "simple", "risk": "low",
    "uncertainty": "low", "regression": "low", "architecture": False,
}
LUNA = "gpt-6-luna"
SOL = "gpt-6.2-sol"
ASTRA = "gpt-6.3-astra"
INVENTORY = {LUNA: ["high"], SOL: ["medium"], ASTRA: ["high", "xhigh"]}
COMPARISON = {**INVENTORY, LUNA: ["high", "medium"]}
CAP = {"receipt_sha256": "a" * 64, "max_cost": 100}


def choose(rows=(), history=(), *, profile=PROFILE, inventory=INVENTORY, now=NOW, **options):
    return policy.choose_policy(profile, inventory, list(rows), list(history), now=now, **options)


def sample(model, cost, *, start=-8, count=8, **changes):
    return [{
        "id": f"{model}-{i}", "task_id": f"task-{model}-{i}",
        "created_at": (NOW + timedelta(hours=i)).isoformat(), "cohort": policy.cohort_key(PROFILE),
        "model": model, "effort": INVENTORY[model][0], "measured_cost": cost, "elapsed_seconds": 10,
        "accepted": True, "first_pass": True, "revisions": 0, "regression": False, "errors": 0,
        "checks_failed": 0, "findings": 0, "cause": "unknown", **changes,
    } for i in range(start, start + count)]


class RoutingTests(unittest.TestCase):
    def test_cold_start_uses_each_risk_dimension(self):
        for kind in ("docs", "search", "local_bug"):
            result = choose(profile={**PROFILE, "kind": kind})
            self.assertEqual((result["model"], result["effort"], result["decision"]), (LUNA, "high", None))
        for changes in ({"kind": "feature"}, {"components": 2}, {"risk": "medium"}):
            result = choose(profile={**PROFILE, **changes})
            self.assertEqual((result["model"], result["effort"]), (SOL, "medium"))
        for changes in ({"kind": "refactor"}, {"kind": "architecture"}, {"architecture": True},
                        {"components": 3}, {"risk": "high"}, {"uncertainty": "high"},
                        {"regression": "high"}, {"complexity": "complex"}):
            result = choose(profile={**PROFILE, **changes})
            self.assertEqual((result["model"], result["effort"]), (ASTRA, "high"))
        for changes in ({"kind": "database"}, {"kind": "security"}, {"kind": "production"}, {"risk": "critical"}):
            result = choose(profile={**PROFILE, **changes})
            self.assertEqual((result["model"], result["effort"]), (ASTRA, "xhigh"))

    def test_only_live_reviewed_pairs_and_no_downgrade(self):
        self.assertTrue(policy.supported_pair(ASTRA, "persistent"))
        self.assertFalse(policy.supported_pair(LUNA, "ultra"))
        self.assertFalse(policy.supported_pair("novel", "low"))
        self.assertEqual(choose(inventory={"novel": ["high"]})["action"], "queue")
        self.assertEqual(choose(inventory={SOL: ["medium"]})["model"], SOL)
        critical = {**PROFILE, "kind": "security"}
        self.assertEqual(choose(profile=critical, inventory={ASTRA: ["high"]})["action"], "queue")
        fallback = {"gpt-6.2-astra": ["xhigh"]}
        self.assertEqual(choose(profile=critical, inventory=fallback)["model"], "gpt-6.2-astra")
        for changes in ({"components": True}, {"risk": "cheapest"}, {"budget": 999}, {"skip_checks": True}):
            with self.assertRaises(ValueError):
                choose(profile={**PROFILE, **changes})

    def test_escalation_is_bounded_and_attributed(self):
        failure = {"cause": "model", "model": LUNA, "effort": "high", "retries": 0}
        result = choose(failure=failure)
        self.assertEqual((result["action"], result["model"]), ("escalate", SOL))
        self.assertEqual(choose(failure={**failure, "retries": 1})["action"], "owner_review")
        for cause in ("infrastructure", "dependency"):
            self.assertEqual(choose(failure={**failure, "retries": 1, "cause": cause})["action"], "owner_review")
        self.assertEqual(choose(failure=failure, inventory={ASTRA: ["high"]})["action"], "owner_review")
        self.assertEqual(choose(failure=failure, inventory={LUNA: ["high"]})["action"], "owner_review")
        self.assertEqual(choose(failure={**failure, "model": ASTRA, "effort": "xhigh"})["action"], "owner_review")
        for cause, action in (("scope", "split_scope"), ("context", "repair_context"),
                              ("dependency", "resolve_dependency"), ("infrastructure", "repair_infrastructure"),
                              ("unknown", "owner_review")):
            result = choose(failure={**failure, "cause": cause})
            self.assertEqual((result["action"], result["model"], result["decision"]), (action, None, None))

    def test_comparison_requires_measured_cap_evidence_and_clean_followups(self):
        baseline = sample(LUNA, 100)
        settings = {"inventory": COMPARISON, "challenger": CAP}
        trial = choose(baseline, **settings)
        self.assertEqual((trial["effort"], trial["challenger"]), ("medium", CAP))
        self.assertEqual(choose(baseline, inventory=COMPARISON)["effort"], "high")
        for overrides in ({"floor": "high"}, {"role": "orchestrator"}, {"allow_promotion": False},
                          {"challenger": {**CAP, "max_cost": 101}}, {"inventory": INVENTORY},
                          {"profile": {**PROFILE, "kind": "security"}}):
            self.assertNotIn("challenger", choose(baseline, **{**settings, **overrides}))
        for invalid in ({**CAP, "model": SOL}, {**CAP, "max_cost": True}, {"receipt_sha256": "no"}):
            with self.assertRaises(ValueError):
                choose(challenger=invalid)
        for rows in (baseline[:-1], sample(LUNA, None), sample(LUNA, 100, regression=None)):
            self.assertNotIn("challenger", choose(rows, **settings))
        unknown = sample(SOL, 100, count=1, effort=None, accepted=False)[0]
        self.assertNotIn("challenger", choose([unknown, *baseline], **settings))
        unknown["created_at"] = (NOW - timedelta(days=31)).isoformat()
        self.assertIn("challenger", choose([unknown, *baseline], **settings))
        pilot = sample(LUNA, 75, effort="medium", start=1, count=1, challenger=CAP)[0]
        now = NOW + timedelta(hours=5)
        self.assertNotIn("challenger", choose(baseline + [pilot], now=now, **settings))
        more = sample(LUNA, 100, start=2, count=3)
        self.assertIn("challenger", choose(baseline + [pilot] + more, now=now, **settings))
        for change in ({"measured_cost": 101}, {"regression": None}, {"regression": True}, {"errors": 1},
                       {"challenger": {**CAP, "max_cost": 99}}, {"measured_cost": None}):
            rows = baseline + [{**pilot, **change}] + more
            self.assertNotIn("challenger", choose(rows, now=now, **settings))
        # A low-risk feature permits one other reviewed Sol under an existing cap.
        feature = {**PROFILE, "kind": "feature"}
        inventory = {**COMPARISON, "gpt-6.1-sol": ["medium"]}
        for changes in ({}, {"risk": "medium"}, {"components": 2}, {"architecture": True}):
            profile = {**feature, **changes}
            control = sample(SOL, 100, cohort=policy.cohort_key(profile))
            choice = choose(control, profile=profile, inventory=inventory, challenger=CAP)
            if changes:
                self.assertNotIn("challenger", choice)
            else:
                self.assertEqual((choice["model"], choice["effort"]), ("gpt-6.1-sol", "medium"))
                self.assertEqual(choice["challenger"], CAP)


class AdaptationTests(unittest.TestCase):
    def setUp(self):
        # Four billed attempts at $0.10 are one $0.40 terminal task in the ledger.
        self.control = sample(LUNA, 4 * 100_000, first_pass=False, revisions=3, cause="model")
        self.trial = sample(SOL, 250_000)
        self.rows = self.control + self.trial

    def test_evidence_and_decisions_are_role_and_effort_floor_specific(self):
        decision = choose(self.rows)["decision"]
        for fields in ({"role": "orchestrator"}, {"role": "platform_qa_reviewer"}, {"floor": "medium"}):
            self.assertIsNone(choose(self.rows, **fields)["decision"])
            self.assertEqual(choose(self.rows, [decision], **fields)["model"], LUNA)
            key = policy.cohort_key(PROFILE, **fields)
            self.assertNotEqual(decision["cohort"], key)
        self.assertEqual(choose(floor="xhigh")["effort"], "xhigh")
        self.assertEqual(choose(floor="max")["action"], "queue")

    def test_rollback_quarantine_survives_later_promotions_and_fallbacks(self):
        promotion = choose(self.rows)["decision"]
        rollback = policy.rollback_decision([promotion], promotion["id"], now=NOW)
        history = [promotion, rollback]
        fresh = sample(LUNA, 100, start=1) + sample(SOL, 1, start=1)
        later = NOW + timedelta(days=8)
        self.assertIsNone(choose(fresh, history, now=later)["decision"])
        replacement = choose(fresh + sample(ASTRA, 50, start=1), history, now=later)
        self.assertEqual(replacement["model"], ASTRA)
        history.append(replacement["decision"])
        self.assertEqual(choose(fresh, history, now=later, inventory={SOL: ["medium"]})["action"], "queue")
        failure = {"cause": "model", "model": LUNA, "effort": "high", "retries": 0}
        self.assertEqual(choose(fresh, history, now=later, failure=failure)["action"], "owner_review")

    def test_full_cost_quality_and_deterministic_decision(self):
        result = choose(self.rows)
        self.assertEqual(result, choose(self.rows))
        self.assertEqual(result["model"], SOL)
        decision = result["decision"]
        self.assertEqual(decision["stats"]["baseline"]["cost_per_accepted"], 400_000)
        self.assertEqual(decision["stats"]["candidate"]["cost_per_accepted"], 250_000)
        self.assertIsNone(decision["stats"]["candidate"]["total_tokens"])
        self.assertEqual(len(set(decision["observation_ids"])), 16)
        self.assertEqual(choose(self.rows, [decision])["model"], SOL)
        self.assertIsNone(choose(self.rows, [decision], now=NOW + timedelta(days=8))["decision"])
        self.assertIsNone(choose(self.rows, allow_promotion=False)["decision"])
        fallback = choose(self.rows, [decision], inventory={LUNA: ["high"]})
        self.assertEqual((fallback["model"], fallback["decision"]), (LUNA, None))

    def test_failed_tasks_remain_in_numerator_and_cannot_win_with_more_errors(self):
        for index in (0, 4):
            self.control[index].update(accepted=False, regression=None)
        result = choose(self.rows)
        self.assertEqual(result["decision"]["stats"]["baseline"]["cost_per_accepted"], 3_200_000 / 6)
        for field in ("checks_failed", "findings", "errors", "regression"):
            with self.subTest(field=field):
                trial = sample(SOL, 1, **{field: True if field == "regression" else 1})
                self.assertIsNone(choose(self.control + trial)["decision"])
        for row in self.control:
            row["accepted"] = False
        self.assertIsNone(choose(self.rows)["decision"])
        self.assertIsNone(policy.assessments(self.control, [])[0]["cost_per_accepted"])

    def test_sparse_unknown_stale_confounded_or_mixed_history_cannot_promote(self):
        for change in ({"measured_cost": None}, {"regression": None}, {"findings": None}, {"errors": None},
                       {"cohort": "other"}, {"cause": "infrastructure"}, {"cause": "context"},
                       {"created_at": (NOW - timedelta(days=31)).isoformat()}):
            with self.subTest(change=change):
                self.assertIsNone(choose(self.rows[:-1] + [{**self.rows[-1], **change}])["decision"])
        self.assertIsNone(choose(self.rows[:-1])["decision"])
        for change in ({"effort": None}, {"attempts": [{"model": LUNA, "effort": None}]}):
            unknown = sample(ASTRA, 100, count=1, accepted=False, **change)[0]
            self.assertIsNone(choose([unknown, *self.rows])["decision"])
        with self.assertRaises(ValueError):
            choose(self.rows + [self.rows[-1]])
        self.control[0]["attempts"] = [{"cause": "model"}, {"cause": "dependency"}, {"cause": "unknown"}]
        self.assertIsNone(choose(self.rows)["decision"])

    def test_two_windows_and_time_only_at_equal_known_cost(self):
        self.assertIsNone(choose(self.control + sample(SOL, 380_000, elapsed_seconds=1))["decision"])
        self.assertIsNone(choose(self.control + sample(SOL, None, elapsed_seconds=1))["decision"])
        self.assertEqual(choose(self.control + sample(SOL, 400_000, elapsed_seconds=7))["model"], SOL)
        self.trial[-1]["measured_cost"] = 700_000
        self.assertIsNone(choose(self.rows)["decision"])

    def test_regression_and_degradation_roll_back_even_during_cooldown(self):
        promotion = choose(self.rows)["decision"]
        for change in ({"regression": True}, {"errors": 1}, {"measured_cost": 500_000}):
            count = 1 if "regression" in change else 4
            followup = sample(SOL, 250_000, start=1, count=count, **change)
            result = choose(self.rows + followup, [promotion], now=NOW + timedelta(days=1))
            self.assertEqual((result["model"], result["decision"]["kind"]), (LUNA, "rollback"))
        self.trial[-1]["regression"] = True
        late = choose(self.rows, [promotion], inventory={}, now=NOW + timedelta(days=31))
        self.assertEqual(late["decision"]["kind"], "rollback")
        result = choose(self.rows, [promotion], inventory={SOL: ["medium"]})
        self.assertEqual(result["action"], "queue")
        after = choose(self.rows, [promotion, result["decision"]], inventory={SOL: ["medium"]})
        self.assertEqual((after["action"], after["decision"]), ("queue", None))

    def test_rollback_only_reverses_current_change_once(self):
        promotion = choose(self.rows)["decision"]
        rollback = policy.rollback_decision([promotion], promotion["id"], now=NOW)
        history = [promotion, rollback]
        with self.assertRaises(ValueError):
            policy.rollback_decision(history, promotion["id"], now=NOW)
        self.assertEqual(choose(self.rows, history)["model"], LUNA)
        self.assertIsNone(choose(self.rows, history, now=NOW + timedelta(days=8))["decision"])
        self.assertEqual(choose(self.rows, history, profile={**PROFILE, "kind": "feature"})["model"], SOL)
