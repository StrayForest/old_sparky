from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tools import platform_orchestrator_state as state


SOURCE = "a" * 40
OTHER = "b" * 40
PIN_DAY = "2026-01-02"
LATER = "2026-01-03"
MARKDOWN = f"""# Platform current state

## Release observations

| State | Observed on (UTC) | Source SHA | Exact reference | Result |
| --- | --- | --- | --- | --- |
| Observed dev head | {PIN_DAY} | `{SOURCE}` | `refs/heads/dev` | `observed` |
| Installed release | {PIN_DAY} | `{SOURCE}` | `gha-20-1-{SOURCE[:12]}` | `opened_release_verified` |
| Production deploy | {PIN_DAY} | `{SOURCE}` | `20/1` | `failure/failure` |
| Automatic post-deploy LiveQA | {PIN_DAY} | `{SOURCE}` | `20/1` | `skipped` |

## Owner references
"""


class OrchestratorStateTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="orchestrator-state-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.current = self.root / state.CURRENT
        self.current.parent.mkdir(parents=True)
        self.current.write_text(MARKDOWN, encoding="utf-8")
        self.instructions = self.root / "AGENTS.md"
        self.instructions.write_text("Stable policy\n", encoding="utf-8")
        self.evidence = self.root / "state-evidence.json"

    def observe(self, **records: dict[str, str]) -> None:
        self.evidence.write_text(
            json.dumps({"schema": 1, "repository": state.REPOSITORY, **records}), encoding="ascii",
        )
        self.evidence.chmod(0o600)

    def cli(self, *args: str, cached_sha: str = SOURCE) -> tuple[int, str]:
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=cached_sha.encode("ascii") + b"\n")
        output = io.StringIO()
        with (
            patch("sys.argv", ["state", "--repo-root", str(self.root), *args]),
            patch.object(state.subprocess, "run", return_value=completed) as git,
            redirect_stdout(output),
        ):
            code = state.main()
        if git.called:
            git.assert_called_once()
            self.assertEqual(git.call_args.args[0], [
                "git", "rev-parse", "--verify", "--quiet", "--end-of-options", "refs/remotes/origin/dev",
            ])
        return code, output.getvalue()

    def test_startup_is_local_and_keeps_three_state_signals_distinct(self) -> None:
        code, output = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("matches recorded dev head (cached origin/dev only)", output)
        self.assertIn(f"recorded installed source: {SOURCE[:12]}", output)
        self.assertIn("deploy workflow/job: failure/failure", output)
        self.assertIn("automatic post-deploy LiveQA: skipped", output)
        self.assertIn("remote and production state unchecked", output)
        code, output = self.cli(cached_sha=OTHER)
        self.assertEqual(code, 0)
        self.assertIn("review needed (cached origin/dev differs", output)
        self.assertIn("remote and production state unchecked", output)
        with patch.object(state.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 5)):
            self.assertIn("unknown (cached origin/dev unavailable)", state.current_state_summary(self.root)[0])

    def test_new_deploy_evidence_never_writes_or_changes_the_installed_pin(self) -> None:
        self.observe(deploy={
            "observed_on": LATER, "source_sha": OTHER, "reference": "22/1", "result": "success/success",
        })
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.root.rglob("*") if path.is_file()}
        args = ("--evidence", str(self.evidence))
        code, output = self.cli(*args)
        self.assertEqual(code, 0)
        self.assertIn("Production deploy: differs from recorded observation (review needed)", output)
        self.assertIn(f"recorded installed source: {SOURCE[:12]}", output)
        self.assertIn("automatic post-deploy LiveQA: skipped", output)
        self.assertEqual((code, output), self.cli(*args))
        self.assertEqual(before, {
            path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.root.rglob("*") if path.is_file()
        })

    def test_old_unknown_wrong_attempt_and_conflicting_qa_evidence(self) -> None:
        self.observe(
            installed={
                "observed_on": "2026-01-01", "source_sha": OTHER,
                "reference": f"gha-18-1-{OTHER[:12]}", "result": "opened_release_verified",
            },
            deploy={"observed_on": LATER, "source_sha": SOURCE, "reference": "20/1", "result": "unknown/unknown"},
            qa={"observed_on": LATER, "source_sha": SOURCE, "reference": "20/2 + 23/1", "result": "success"},
        )
        _, output = self.cli("--evidence", str(self.evidence))
        self.assertIn("Installed release: stale observation", output)
        self.assertIn("Production deploy: incomplete observation", output)
        self.assertIn("Automatic post-deploy LiveQA: unbound QA observation", output)
        self.observe(qa={"observed_on": LATER, "source_sha": SOURCE, "reference": "20/1 + 23/1", "result": "success"})
        _, output = self.cli("--evidence", str(self.evidence))
        self.assertIn("Automatic post-deploy LiveQA: unbound QA observation", output)

    def test_same_day_disagreement_and_matching_evidence_have_explicit_provenance(self) -> None:
        self.observe(
            dev={"observed_on": PIN_DAY, "source_sha": OTHER, "reference": "refs/heads/dev", "result": "observed"},
            qa={"observed_on": PIN_DAY, "source_sha": SOURCE, "reference": "20/1", "result": "skipped"},
        )
        _, output = self.cli("--evidence", str(self.evidence))
        self.assertIn("differs on the same UTC day (order unproven) (operator-supplied evidence)", output)
        self.assertIn("matches recorded observation (operator-supplied evidence)", output)

    def test_invalid_or_unsafe_inputs_are_unknown_without_echoing_content(self) -> None:
        self.observe(dev={"observed_on": LATER, "source_sha": OTHER, "reference": "refs/heads/dev", "result": "observed"})
        payload = self.evidence.read_text(encoding="ascii")
        for invalid in (
            payload.replace('"schema": 1', '"schema": 2'),
            payload.replace('"schema": 1', '"schema": 1, "schema": 1'),
            payload.replace(state.REPOSITORY, "wrong/repository"),
            payload.replace("refs/heads/dev", "private-value"),
            payload.replace(LATER, "9999-12-31"),
        ):
            with self.subTest(invalid=invalid):
                self.evidence.write_text(invalid, encoding="ascii")
                code, output = self.cli("--evidence", str(self.evidence))
                self.assertEqual(code, 2)
                self.assertIn("Supplied evidence: unknown", output)
                self.assertNotIn("private-value", output)
        self.evidence.write_text(payload, encoding="ascii")
        self.evidence.chmod(0o644)
        self.assertEqual(self.cli("--evidence", str(self.evidence))[0], 2)
        self.current.write_text(MARKDOWN.replace("## Release observations", "## Old checkpoint"), encoding="utf-8")
        self.assertEqual(self.cli(), (2, "CURRENT.md: unknown (release observations unavailable or invalid)\n"))
