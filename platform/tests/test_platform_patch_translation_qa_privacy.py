"""Adversarial public-channel checks for translation QA workflows."""

from __future__ import annotations

import json
from pathlib import Path
import re
import unittest

from tools.platform_translation_qa_summary import (
    charge_translation_cache_miss,
    public_summary,
    serialize_public_summary,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_ROOT = REPO_ROOT / ".github/workflows"
FORBIDDEN = (
    "alice@example.test",
    "Authorization: Bearer secret-token",
    "Cookie=session=secret-session",
    "198.51.100.42",
    "2001:db8::42",
    "https://private.invalid/invite?token=secret-token",
    "SELECT email FROM users WHERE password='secret-password'",
    "/home/operator/private-report.json",
    "/root/.ssh/id_ed25519",
    "".join(("-----BEGIN ", "OPENSSH ", "PRIVATE ", "KEY-----")),
    "ssh -i /root/.ssh/id_ed25519 operator@example.test",
)


class PlatformPatchTranslationQAPrivacyTests(unittest.TestCase):
    def test_adversarial_metrics_are_bounded_to_closed_schema(self) -> None:
        report = public_summary(
            status="failed",
            error_class="unexpected private exception",
            metrics={
                "patches_checked": "alice@example.test",
                "segments_checked": -4,
                "watched_segments": 10**30,
                "translation_calls": True,
                "max_source_length": "https://private.invalid/?token=secret-token",
                "max_translation_length": 12,
                "raw": "SELECT email FROM users WHERE password='secret-password'",
            },
        )
        serialized = json.dumps(report, sort_keys=True, ensure_ascii=True)
        self.assertEqual(
            set(report),
            {
                "schema",
                "kind",
                "status",
                "error_class",
                "patches_checked",
                "segments_checked",
                "watched_segments",
                "translation_calls",
                "translations_completed",
                "translation_noops",
                "translation_failures",
                "records_registered",
                "records_enqueued",
                "max_source_length",
                "max_translation_length",
            },
        )
        self.assertEqual(report["error_class"], "internal")
        self.assertEqual(report["patches_checked"], 0)
        self.assertEqual(report["watched_segments"], 1_000_000)
        for value in FORBIDDEN:
            self.assertNotIn(value.lower(), serialized.lower())

    def test_failed_cache_miss_consumes_budget_before_next_patch(self) -> None:
        metrics: dict[str, object] = {"translation_calls": 0}
        self.assertTrue(charge_translation_cache_miss(metrics, 1))
        # A provider failure does not refund the charged patch-level attempt.
        metrics["translation_failures"] = 1
        self.assertFalse(charge_translation_cache_miss(metrics, 1))
        self.assertEqual(metrics["translation_calls"], 1)

    def test_workflow_accepts_actual_compact_summary_producer_output(self) -> None:
        warmup = (WORKFLOW_ROOT / "platform-patch-translation-qa.yml").read_text(
            encoding="utf-8"
        )
        producer_start = warmup.index('"$runtime/shared/venv/bin/python" - >"$public_report"')
        producer_end = warmup.index("          PY", producer_start)
        producer = warmup[producer_start:producer_end]
        self.assertEqual(producer.count("serialize_public_summary("), 3)

        acceptance_line = next(
            line
            for line in warmup.splitlines()
            if "grep -E" in line and '"$public_report"' in line
        )
        acceptance_pattern = re.search(r"grep -E '([^']+)'", acceptance_line)
        self.assertIsNotNone(acceptance_pattern)

        metrics = {
            "patches_checked": 4,
            "segments_checked": 12,
            "watched_segments": 3,
            "translation_calls": 2,
            "translations_completed": 1,
            "translation_noops": 1,
            "translation_failures": 1,
            "records_registered": 4,
            "records_enqueued": 0,
            "max_source_length": 321,
            "max_translation_length": 456,
        }
        for status, error_class in (
            ("passed", "none"),
            ("failed", "source_missing"),
            ("failed", "internal"),
        ):
            with self.subTest(status=status, error_class=error_class):
                report = public_summary(
                    status=status, error_class=error_class, metrics=metrics
                )
                serialized = serialize_public_summary(report)
                self.assertIsNotNone(
                    re.fullmatch(acceptance_pattern.group(1), serialized)
                )
                decoded = json.loads(serialized)
                self.assertEqual(decoded, report)
                self.assertEqual(decoded["records_registered"], 4)
                self.assertEqual(decoded["translation_calls"], 2)
                self.assertEqual(decoded["max_translation_length"], 456)

    def test_workflows_keep_raw_translation_and_journal_private(self) -> None:
        warmup = (WORKFLOW_ROOT / "platform-patch-translation-qa.yml").read_text(
            encoding="utf-8"
        )
        diagnostics = (
            WORKFLOW_ROOT / "platform-production-diagnostics.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("translation-qa-private", warmup)
        self.assertIn("translation-qa-public", warmup)
        self.assertNotIn("PATCH_TRANSLATION_SAMPLE", warmup)
        self.assertNotIn("PATCH_TRANSLATION_LONGEST", warmup)
        self.assertNotIn("journalctl -u", warmup)
        self.assertNotIn('cat \"$remote_log\"', warmup)
        self.assertNotIn('cat \"$remote_log\"', diagnostics)
        self.assertIn('kind": "translation_qa"', warmup)
        self.assertIn('kind": "translation_qa"', diagnostics)

    def test_patch_warmup_uses_bounded_exact_sources_and_register_only(self) -> None:
        warmup = (WORKFLOW_ROOT / "platform-patch-translation-qa.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("repair_patch_ids", warmup)
        self.assertIn("reparse_cached_patch_details(PATCH_IDS)", warmup)
        self.assertIn("home_content.HOME_CONTENT_KEY", warmup)
        self.assertIn('registration.get("enqueued") != 0', warmup)
        self.assertIn("charge_translation_cache_miss", warmup)
        self.assertIn('source_provenance.get("source_namespace") not in {"v19", "v20"}', warmup)
        self.assertIn('source_provenance.get("source_hash") != translation_source_hash(source)', warmup)
        self.assertNotIn('RIFT_SUBJECT_PATCH_ID', warmup)
        self.assertNotIn('"1840944183775204"', warmup)

        runbook = (REPO_ROOT / "platform/docs/patch-translation-repair-runbook.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("## Manual exact-ID repair", runbook)
        self.assertIn("enqueue=False", runbook)
        self.assertIn("does not fetch Steam", runbook)


if __name__ == "__main__":
    unittest.main()
