from __future__ import annotations

import copy
import ast
import base64
from datetime import datetime, timezone
import importlib
import inspect
import json
import os
import re
import sys
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

import yaml


TOOLS = Path(__file__).resolve().parents[1] / "tools"
WORKFLOW_DIR = Path(__file__).resolve().parents[2] / ".github" / "workflows"
STATUS_FINALIZER_WORKFLOW = WORKFLOW_DIR / "platform-security-status-finalizer.yml"
sys.path.insert(0, str(TOOLS))

from tools.platform_workflow_provenance import (  # noqa: E402
    AUTODEPLOY_DISPATCH_JOB_NAME,
    AUTODEPLOY_DISPATCH_STEP_NAME,
    AUTODEPLOY_JOB_NAME,
    AUTODEPLOY_WORKFLOW_NAME,
    AUTODEPLOY_WORKFLOW_PATH,
    DEPLOY_WORKFLOW_NAME,
    DEPLOY_WORKFLOW_PATH,
    DEPLOY_STATUS_CONTEXT,
    SECURITY_STATUS_CONTEXT,
    SECURITY_SUCCESS_DESCRIPTION,
    FROZEN_REQUIRED_SECURITY_JOBS,
    FROZEN_SECURITY_ATTEMPTS,
    RECOVERY_REQUIRED_SECURITY_JOBS,
    RECOVERY_SKIPPED_SECURITY_JOBS,
    ProvenanceError,
    decode_classifier_manifest_base64_output,
    _payload_rows,
    deployment_snapshot_digest,
    latest_context_status,
    parse_status_timestamp,
    validate_deployment_event,
    collect_github_api_pages,
    validate_deployment_marker,
    validate_active_deployment_run,
    validate_failed_report_deployment,
    validate_report_only_remote_diagnostic,
    validate_recovery_source_security_gates,
    validate_autodeploy_dispatch,
    SECURITY_WORKFLOW_NAME,
    SECURITY_WORKFLOW_PATH,
)
from tools.platform_deploy_baseline import (  # noqa: E402
    BASELINE_RUNTIME_GATE_NAMES,
    BASELINE_RUNTIME_REUSED_SOURCE_GATE_NAMES,
    REPORT_ONLY_RECOVERY_CONFIRMATION,
    active_deployment_status_identity,
    classify_cumulative_baseline,
    validate_active_baseline,
    validate_baseline_runtime_proof,
    validate_cumulative_reconcile_route,
    validate_report_only_recovery_baseline,
    wait_for_autodeploy_completion,
)
from tools.platform_ci_classifier import (  # noqa: E402
    CANDIDATE_PACKAGING_FILES,
    CANDIDATE_PACKAGING_REASON,
    HOST_TOOLS_PROVISIONING_FILES,
    DOCS_ONLY_GATE_IDS,
    FULL_GATE_IDS,
    RECOVERY_BOOTSTRAP_FILES,
    RECOVERY_BOOTSTRAP_REASON,
    RUNTIME_SENSITIVE_FILES,
    STORAGE_OPERATIONS_REASON,
    classify,
    manifest_digest,
)


class WorkflowProvenanceTests(unittest.TestCase):
    def test_bounded_github_pagination_accepts_arrays_and_complete_objects_only(self) -> None:
        statuses = [{"id": 1}, {"id": 2}]
        self.assertEqual(
            collect_github_api_pages(
                lambda page: statuses if page == 1 else [],
                collection_key="statuses",
            ),
            statuses,
        )

        jobs = [{"id": index} for index in range(100)]
        self.assertEqual(
            collect_github_api_pages(
                lambda page: {"total_count": 101, "jobs": jobs}
                if page == 1
                else {"total_count": 101, "jobs": [{"id": 100}]},
                collection_key="jobs",
            ),
            jobs + [{"id": 100}],
        )
        artifacts = [{"id": 7}]
        self.assertEqual(
            collect_github_api_pages(
                lambda _page: {"total_count": 1, "artifacts": artifacts},
                collection_key="artifacts",
            ),
            artifacts,
        )

        invalid_pages = (
            lambda page: {"total_count": 2, "jobs": [{"id": 1}]} if page == 1 else {"total_count": 2, "jobs": []},
            lambda page: {"total_count": 101, "jobs": jobs}
            if page == 1
            else {"total_count": 102, "jobs": [{"id": 100}]},
            lambda _page: {"jobs": []},
            lambda _page: {"total_count": 1, "jobs": [None]},
            lambda _page: {"total_count": 1, "jobs": []},
        )
        for fetch_page in invalid_pages:
            with self.subTest(fetch_page=fetch_page), self.assertRaises(ProvenanceError):
                collect_github_api_pages(fetch_page, collection_key="jobs")

        with self.assertRaises(ProvenanceError):
            collect_github_api_pages(
                lambda _page: {"total_count": 0, "jobs": []},
                collection_key="jobs",
                page_limit=0,
            )

    SHA = "a" * 40
    # Status fixtures use a fixed timestamp; bounded authorization tests must
    # inject the matching clock instead of aging with wall time.
    STATUS_FIXTURE_NOW = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)

    def _run_finalizer_dispatch_wait(
        self,
        *,
        attempt_state: str,
        latest_attempt: int = 1,
        timeout_probe: bool = False,
        job_rows: list[dict[str, str]] | None = None,
        jobs_api_fail: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
        workflow = yaml.safe_load(STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8"))
        shell = workflow["jobs"]["finalize-status"]["steps"][0]["run"]
        finalizer_shell = shell
        if timeout_probe:
            finalizer_shell = finalizer_shell.replace("SECONDS + 180", "SECONDS + 1")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    output = Path(args[args.index("--output") + 1])
                    url = next(value for value in args if value.startswith("https://"))
                    with open(os.environ["REQUEST_LOG"], "a", encoding="utf-8") as log:
                        log.write(url + "\\n")
                    if "/attempts/" in url:
                        counter = Path(os.environ["ATTEMPT_COUNTER"])
                        calls = int(counter.read_text() or "0") if counter.exists() else 0
                        counter.write_text(str(calls + 1), encoding="ascii")
                        if os.environ["ATTEMPT_STATE"] == "timeout":
                            result = {"status": "in_progress", "conclusion": None}
                        elif os.environ["ATTEMPT_STATE"] == "failed":
                            result = dict(json.loads(Path(os.environ["ATTEMPT_RUN"]).read_text()))
                            result.update({"status": "completed", "conclusion": "failure"})
                        elif calls == 0:
                            result = {"status": "in_progress", "conclusion": None}
                        else:
                            result = dict(json.loads(Path(os.environ["ATTEMPT_RUN"]).read_text()))
                    elif url.endswith("/actions/runs/12345"):
                        result = json.loads(Path(os.environ["LATEST_RUN"]).read_text())
                    elif url.endswith("/actions/workflows/77"):
                        result = {
                            "id": 77,
                            "path": ".github/workflows/platform-security.yml",
                            "name": "Platform security and build",
                        }
                    else:
                        raise SystemExit("unexpected API endpoint")
                    output.write_text(json.dumps(result), encoding="utf-8")
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            fake_sleep = fake_bin / "sleep"
            fake_sleep.write_text("#!/bin/sh\n/bin/sleep 0.05\n", encoding="utf-8")
            fake_sleep.chmod(0o755)
            marker = f"platform-baseline-runtime-v1:{self.SHA}:s111.1:a222.1:d333.1:r12345.1"
            attempt_metadata = {
                "id": 12345,
                "workflow_id": 77,
                "name": marker,
                "display_title": marker,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
                "head_sha": self.SHA,
                "head_branch": "dev",
                "event": "workflow_dispatch",
                "path": ".github/workflows/platform-security.yml",
                "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/12345",
                "repository": {"full_name": "StrayForest/old_sparky"},
                "actor": {"login": "github-actions[bot]"},
            }
            attempt_path = root / "attempt.json"
            attempt_path.write_text(json.dumps(attempt_metadata), encoding="utf-8")
            latest_path = root / "latest.json"
            latest_run = dict(attempt_metadata)
            latest_run["run_attempt"] = latest_attempt
            latest_path.write_text(json.dumps(latest_run), encoding="utf-8")
            log_path = root / "requests.txt"
            counter_path = root / "attempt-count.txt"
            runner_temp = root / "runner"
            runner_temp.mkdir()
            output_path = root / "github-output"
            output_path.touch()
            required_success_jobs = [
                "CI route classifier",
                "Authenticate internal baseline runtime proof",
                "Exact-source host-tools pin preflight",
                "Conditional release runtime fixture",
                "Trusted dev immutable release runtime",
                "status-start",
                "status-final",
                "Dispatch exact baseline proof finalizer",
            ]
            required_skipped_jobs = [
                "Backend DB-free contours",
                "Backend PostgreSQL and Redis integration",
                "Backend aggregate",
                "Python quality",
                "Security gates",
                "web-quality",
                "Web hermetic",
                "Documentation consistency",
                "Migration scenarios",
                "Verification contract",
                "Web hermetic build",
                "Web hermetic core",
            ]
            if job_rows is None:
                job_rows = [
                    {"name": name, "status": "completed", "conclusion": "success"}
                    for name in required_success_jobs
                ] + [
                    {"name": name, "status": "completed", "conclusion": "skipped"}
                    for name in required_skipped_jobs
                ] + [
                    {
                        "name": "Backend privileged ephemeral contour (${{ matrix.shard }})",
                        "status": "completed",
                        "conclusion": "skipped",
                        "steps": [],
                    },
                    {
                        "name": "Web hermetic smoke (${{ matrix.shard }})",
                        "status": "completed",
                        "conclusion": "skipped",
                        "steps": [],
                    }
                ]
            jobs_path = root / "jobs.json"
            jobs_path.write_text(
                json.dumps(
                    {
                        "total_count": len(job_rows),
                        "jobs": job_rows,
                    }
                ),
                encoding="utf-8",
            )
            (root / "sitecustomize.py").write_text(
                textwrap.dedent(
                    """\
                    import os
                    from pathlib import Path
                    import urllib.request

                    class Response:
                        def __init__(self, url, body):
                            self.url = url
                            self.body = body
                        def __enter__(self):
                            return self
                        def __exit__(self, *args):
                            return False
                        def read(self, size=-1):
                            return self.body if size < 0 else self.body[:size]
                        def geturl(self):
                            return self.url

                    class Opener:
                        def open(self, request, timeout=20):
                            url = request.full_url
                            if not url.endswith("/jobs?per_page=100"):
                                raise RuntimeError("unexpected API endpoint")
                            if os.environ.get("JOBS_API_FAIL") == "1":
                                raise OSError("simulated jobs API failure")
                            return Response(url, Path(os.environ["JOBS_PAYLOAD"]).read_bytes())

                    urllib.request.build_opener = lambda *args: Opener()
                    """
                ),
                encoding="utf-8",
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_OUTPUT": str(output_path),
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REF": "refs/heads/dev",
                    "GH_TOKEN": "test-token",
                    "FINALIZER_EVENT_NAME": "workflow_dispatch",
                    "FINALIZER_ACTOR": "github-actions[bot]",
                    "SOURCE_RUN_ID": "12345",
                    "SOURCE_RUN_ATTEMPT": "1",
                    "SOURCE_WORKFLOW_ID": "",
                    "ATTEMPT_STATE": attempt_state,
                    "ATTEMPT_COUNTER": str(counter_path),
                    "ATTEMPT_RUN": str(attempt_path),
                    "LATEST_RUN": str(latest_path),
                    "REQUEST_LOG": str(log_path),
                    "JOBS_PAYLOAD": str(jobs_path),
                    "JOBS_API_FAIL": "1" if jobs_api_fail else "0",
                    "PYTHONPATH": str(root),
                }
            )
            environment.pop("BASH_ENV", None)
            environment.pop("ENV", None)
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", finalizer_shell],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                timeout=5,
            )
            requests = log_path.read_text(encoding="utf-8").splitlines() if log_path.exists() else []
            return result, requests, output_path.read_text(encoding="utf-8")

    def test_baseline_finalizer_waits_for_exact_attempt_and_rejects_failure_drift_or_timeout(self) -> None:
        succeeded, requests, output = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
        )
        self.assertEqual(succeeded.returncode, 0, succeeded.stderr)
        self.assertEqual(
            requests,
            [
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/workflows/77",
            ],
        )
        self.assertIn("context=platform-baseline-runtime", output)
        self.assertIn(f"target_sha={self.SHA}", output)
        self.assertIn("publish=true", output)
        self.assertIn("https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/1", output)
        self.assertIn("failure_context=platform-baseline-runtime", output)
        self.assertIn(f"failure_target_sha={self.SHA}", output)
        self.assertIn("failure_run_id=12345", output)
        self.assertIn("failure_run_attempt=1", output)
        self.assertIn("failure_workflow_id=77", output)

        required_success_jobs = {
            "CI route classifier",
            "Authenticate internal baseline runtime proof",
            "Exact-source host-tools pin preflight",
            "Conditional release runtime fixture",
            "Trusted dev immutable release runtime",
            "status-start",
            "status-final",
            "Dispatch exact baseline proof finalizer",
        }
        valid_rows = [
            {"name": name, "status": "completed", "conclusion": "success"}
            for name in sorted(required_success_jobs)
        ] + [
            {"name": name, "status": "completed", "conclusion": "skipped"}
            for name in (
                "Backend DB-free contours",
                "Backend PostgreSQL and Redis integration",
                "Backend aggregate",
                "Python quality",
                "Security gates",
                "web-quality",
                "Web hermetic",
                "Documentation consistency",
                "Migration scenarios",
                "Verification contract",
                "Web hermetic build",
                "Web hermetic core",
            )
        ] + [
            {
                "name": "Backend privileged ephemeral contour (${{ matrix.shard }})",
                "status": "completed",
                "conclusion": "skipped",
                "steps": [],
            },
            {
                "name": "Web hermetic smoke (${{ matrix.shard }})",
                "status": "completed",
                "conclusion": "skipped",
                "steps": [],
            },
        ]
        invalid_rows = {
            "proof-job-missing": [row for row in valid_rows if row["name"] != "Trusted dev immutable release runtime"],
            "proof-job-duplicate": [*valid_rows, dict(next(row for row in valid_rows if row["name"] == "status-final"))],
            "classifier-job-missing": [row for row in valid_rows if row["name"] != "CI route classifier"],
            "classifier-job-duplicate": [*valid_rows, dict(next(row for row in valid_rows if row["name"] == "CI route classifier"))],
            "classifier-job-unsuccessful": [
                {**row, "conclusion": "failure"} if row["name"] == "CI route classifier" else row
                for row in valid_rows
            ],
            "proof-job-unsuccessful": [
                {**row, "conclusion": "skipped"} if row["name"] == "Conditional release runtime fixture" else row
                for row in valid_rows
            ],
            "skipped-gate-missing": [row for row in valid_rows if row["name"] != "Backend DB-free contours"],
            "web-build-gate-missing": [row for row in valid_rows if row["name"] != "Web hermetic build"],
            "web-core-gate-missing": [row for row in valid_rows if row["name"] != "Web hermetic core"],
            "web-aggregate-gate-missing": [row for row in valid_rows if row["name"] != "Web hermetic"],
            "skipped-gate-duplicate": [*valid_rows, dict(next(row for row in valid_rows if row["name"] == "Security gates"))],
            "skipped-gate-unexpected-success": [
                {**row, "conclusion": "success"} if row["name"] == "Backend PostgreSQL and Redis integration" else row
                for row in valid_rows
            ],
            "privileged-shard-duplicate": [
                *valid_rows,
                dict(next(row for row in valid_rows if row["name"] == "Backend privileged ephemeral contour (${{ matrix.shard }})")),
            ],
            "privileged-shard-partial-expansion": [
                row for row in valid_rows
                if row["name"] != "Backend privileged ephemeral contour (${{ matrix.shard }})"
            ] + [
                {
                    "name": "Backend privileged ephemeral contour (recovery-first)",
                    "status": "completed",
                    "conclusion": "skipped",
                }
            ],
            "privileged-shard-expanded": [
                row for row in valid_rows
                if row["name"] != "Backend privileged ephemeral contour (${{ matrix.shard }})"
            ] + [
                {
                    "name": name,
                    "status": "completed",
                    "conclusion": "skipped",
                }
                for name in (
                    "Backend privileged ephemeral contour (recovery-first)",
                    "Backend privileged ephemeral contour (recovery-second)",
                    "Backend privileged ephemeral contour (rollback-restore)",
                    "Backend privileged ephemeral contour (remaining)",
                )
            ],
            "legacy-privileged-alongside-disabled": [
                *valid_rows,
                {"name": "Backend privileged ephemeral contour (recovery-boundaries)", "status": "completed", "conclusion": "success"},
            ],
            "privileged-placeholder-has-steps": [
                {**row, "steps": [{}]} if row["name"].startswith("Backend privileged ephemeral contour (") else row
                for row in valid_rows
            ],
            "privileged-shard-wrong-conclusion": [
                {**row, "conclusion": "success"}
                if row["name"] == "Backend privileged ephemeral contour (${{ matrix.shard }})"
                else row
                for row in valid_rows
            ],
            "web-smoke-shard-duplicate": [
                *valid_rows,
                dict(next(row for row in valid_rows if row["name"] == "Web hermetic smoke (${{ matrix.shard }})")),
            ],
            "web-smoke-expanded-shards": [
                row for row in valid_rows
                if row["name"] != "Web hermetic smoke (${{ matrix.shard }})"
            ] + [
                {
                    "name": name,
                    "status": "completed",
                    "conclusion": "skipped",
                }
                for name in (
                    "Web hermetic smoke (desktop-mobile)",
                    "Web hermetic smoke (wide-tablet)",
                )
            ],
            "web-smoke-shard-wrong-conclusion": [
                {**row, "conclusion": "success"}
                if row["name"] == "Web hermetic smoke (${{ matrix.shard }})"
                else row
                for row in valid_rows
            ],
        }
        for case, rows in invalid_rows.items():
            with self.subTest(case=case):
                rejected, _, _ = self._run_finalizer_dispatch_wait(
                    attempt_state="pending-then-success",
                    job_rows=rows,
                )
                self.assertNotEqual(rejected.returncode, 0)
                self.assertIn("internal baseline", rejected.stderr)


        failed, failure_requests, _ = self._run_finalizer_dispatch_wait(
            attempt_state="failed",
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("did not complete successfully", failed.stderr)
        self.assertEqual(len(failure_requests), 1)

        drifted, drift_requests, _ = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
            latest_attempt=2,
        )
        self.assertNotEqual(drifted.returncode, 0)
        self.assertIn("not the latest successful exact attempt", drifted.stderr)
        self.assertEqual(
            drift_requests,
            [
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345",
                "https://api.github.com/repos/StrayForest/old_sparky/actions/workflows/77",
            ],
        )
        timeout, timeout_requests, timeout_output = self._run_finalizer_dispatch_wait(
            attempt_state="timeout",
            timeout_probe=True,
        )
        self.assertNotEqual(timeout.returncode, 0)
        self.assertIn("Timed out waiting for the exact baseline proof attempt", timeout.stderr)
        self.assertGreaterEqual(len(timeout_requests), 1)
        self.assertTrue(all("/attempts/1" in request for request in timeout_requests))
        self.assertNotIn("failure_context=platform-baseline-runtime", timeout_output)

    def _run_finalizer_terminal_post(self, *, latest_attempt: int) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        workflow = yaml.safe_load(STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8"))
        shell = workflow["jobs"]["finalize-status"]["steps"][2]["run"]
        marker = f"platform-baseline-runtime-v1:{self.SHA}:s111.1:a222.1:d333.1:r12345.1"
        latest_run = {
            "id": 12345,
            "run_attempt": latest_attempt,
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "head_sha": self.SHA,
            "path": ".github/workflows/platform-security.yml",
            "actor": {"login": "github-actions[bot]"},
            "display_title": marker,
            "name": marker,
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            request_log = root / "requests.txt"
            latest_path = root / "latest.json"
            latest_path.write_text(json.dumps(latest_run), encoding="utf-8")
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    url = next(value for value in args if value.startswith("https://"))
                    method = args[args.index("--request") + 1] if "--request" in args else "GET"
                    with open(os.environ["REQUEST_LOG"], "a", encoding="utf-8") as log:
                        log.write(method + " " + url + "\\n")
                    if url.endswith("/actions/runs/12345") and "--output" in args:
                        Path(args[args.index("--output") + 1]).write_text(
                            Path(os.environ["LATEST_RUN"]).read_text(), encoding="utf-8"
                        )
                    elif method == "POST" and "/statuses/" in url:
                        print("{}")
                    else:
                        raise SystemExit("unexpected endpoint or method")
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GH_TOKEN": "test-token",
                    "FINALIZER_EVENT_NAME": "workflow_dispatch",
                    "PROOF_RUN_ID": "12345",
                    "PROOF_RUN_ATTEMPT": "1",
                    "PROOF_TARGET_SHA": self.SHA,
                    "TARGET_SHA": self.SHA,
                    "STATUS_CONTEXT": "platform-baseline-runtime",
                    "STATUS_PAYLOAD": json.dumps(
                        {
                            "state": "success",
                            "description": "Platform security and build passed",
                            "target_url": (
                                "https://github.com/StrayForest/old_sparky/actions/runs/"
                                "12345/attempts/1"
                            ),
                        }
                    ),
                    "LATEST_RUN": str(latest_path),
                    "REQUEST_LOG": str(request_log),
                }
            )
            environment.pop("BASH_ENV", None)
            environment.pop("ENV", None)
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", shell],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                timeout=5,
            )
            requests = request_log.read_text(encoding="utf-8").splitlines() if request_log.exists() else []
            return result, requests

    def _run_finalizer_failure_post(
        self,
        *,
        latest_attempt: int = 1,
        latest_sha: str | None = None,
        latest_run_id: int = 12345,
        latest_actor: str = "github-actions[bot]",
        latest_repository: str = "StrayForest/old_sparky",
        post_fail: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, str]]]:
        workflow = yaml.safe_load(STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8"))
        shell = workflow["jobs"]["finalize-status"]["steps"][1]["run"]
        marker = f"platform-baseline-runtime-v1:{self.SHA}:s111.1:a222.1:d333.1:r12345.1"
        latest = {
            "id": latest_run_id,
            "run_attempt": latest_attempt,
            "workflow_id": 77,
            "status": "completed",
            "conclusion": "success",
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "head_sha": latest_sha or self.SHA,
            "html_url": "https://github.com/StrayForest/old_sparky/actions/runs/12345",
            "path": ".github/workflows/platform-security.yml",
            "actor": {"login": latest_actor},
            "repository": {"full_name": latest_repository},
            "display_title": marker,
            "name": marker,
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    method = args[args.index("--request") + 1] if "--request" in args else "GET"
                    url = next(value for value in args if value.startswith("https://"))
                    if method == "GET":
                        Path(args[args.index("--output") + 1]).write_text(
                            Path(os.environ["LATEST_RUN"]).read_text(), encoding="utf-8"
                        )
                    elif method == "POST":
                        with open(os.environ["REQUEST_LOG"], "a", encoding="utf-8") as log:
                            log.write(json.dumps({"method": method, "url": url, "payload": args[args.index("--data") + 1]}) + "\\n")
                        if os.environ.get("POST_FAIL") == "1":
                            raise SystemExit("simulated status API failure")
                        print("{}")
                    else:
                        raise SystemExit("unexpected request method")
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)
            runner_temp = root / "runner"
            runner_temp.mkdir()
            latest_path = root / "latest.json"
            latest_path.write_text(json.dumps(latest), encoding="utf-8")
            request_log = root / "requests.jsonl"
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GH_TOKEN": "test-token",
                    "FINALIZER_EVENT_NAME": "workflow_dispatch",
                    "FAILURE_CONTEXT": "platform-baseline-runtime",
                    "TARGET_SHA": self.SHA,
                    "TARGET_URL": "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                    "PROOF_RUN_ID": "12345",
                    "PROOF_RUN_ATTEMPT": "1",
                    "PROOF_WORKFLOW_ID": "77",
                    "LATEST_RUN": str(latest_path),
                    "REQUEST_LOG": str(request_log),
                    "POST_FAIL": "1" if post_fail else "0",
                }
            )
            environment.pop("BASH_ENV", None)
            environment.pop("ENV", None)
            result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", shell],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                timeout=5,
            )
            requests = [json.loads(line) for line in request_log.read_text(encoding="utf-8").splitlines()] if request_log.exists() else []
            return result, requests

    def test_baseline_finalizer_authenticated_failure_is_attempt_bound_and_fail_fast(self) -> None:
        invalid_jobs = [
            row for row in (
                [
                    {"name": name, "status": "completed", "conclusion": "success"}
                    for name in (
                        "CI route classifier",
                        "Authenticate internal baseline runtime proof",
                        "Exact-source host-tools pin preflight",
                        "Conditional release runtime fixture",
                        "Trusted dev immutable release runtime",
                        "status-start",
                        "status-final",
                        "Dispatch exact baseline proof finalizer",
                    )
                ]
                + [
                    {"name": name, "status": "completed", "conclusion": "skipped"}
                    for name in (
                        "Backend DB-free contours",
                        "Backend PostgreSQL and Redis integration",
                        "Backend aggregate",
                        "Python quality",
                        "Security gates",
                        "web-quality",
                        "Web hermetic",
                        "Documentation consistency",
                        "Migration scenarios",
                        "Verification contract",
                        "Web hermetic build",
                        "Web hermetic core",
                    )
                ]
                + [
                    {"name": name, "status": "completed", "conclusion": "skipped"}
                    for name in (
                        "Backend privileged ephemeral contour (${{ matrix.shard }})",
                        "Web hermetic smoke (${{ matrix.shard }})",
                    )
                ]
            )
            if row["name"] != "Backend DB-free contours"
        ]
        rejected, _, output = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
            job_rows=invalid_jobs,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("internal baseline job inventory is invalid", rejected.stderr)
        self.assertIn("failure_context=platform-baseline-runtime", output)
        self.assertIn("failure_run_id=12345", output)
        self.assertIn("failure_run_attempt=1", output)

        malformed, _, malformed_output = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
            job_rows=[{"name": 7, "status": "completed", "conclusion": "success"}],
        )
        self.assertNotEqual(malformed.returncode, 0)
        self.assertIn("job identity is malformed", malformed.stderr)
        self.assertIn("failure_context=platform-baseline-runtime", malformed_output)

        api_failed, _, api_failed_output = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
            jobs_api_fail=True,
        )
        self.assertNotEqual(api_failed.returncode, 0)
        self.assertIn("failure_context=platform-baseline-runtime", api_failed_output)

        failure, requests = self._run_finalizer_failure_post()
        workflow = yaml.safe_load(STATUS_FINALIZER_WORKFLOW.read_text(encoding="utf-8"))
        failure_step = workflow["jobs"]["finalize-status"]["steps"][1]
        self.assertIn("failure()", failure_step["if"])
        self.assertIn("steps.status.outputs.failure_context", failure_step["if"])
        self.assertEqual(failure.returncode, 0, failure.stderr)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["method"], "POST")
        self.assertEqual(
            requests[0]["url"],
            f"https://api.github.com/repos/StrayForest/old_sparky/statuses/{self.SHA}",
        )
        self.assertEqual(
            json.loads(requests[0]["payload"]),
            {
                "state": "failure",
                "description": "Platform security or build failed",
                "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/1",
                "context": "platform-baseline-runtime",
            },
        )

        proof_source = (TOOLS / "platform_baseline_runtime_proof.py").read_text(encoding="utf-8")
        self.assertIn("terminal_deadline = time.monotonic() + 10 * 60", proof_source)
        self.assertIn("timed out waiting for the exact baseline runtime terminal marker", proof_source)
        filter_start = proof_source.index("exact_attempt_statuses = [")
        latest_select = proof_source.index("marker = latest_context_status(", filter_start)
        exact_filter = proof_source[filter_start:latest_select]
        self.assertIn('status.get("context") == BASELINE_RUNTIME_STATUS_CONTEXT', exact_filter)
        self.assertIn('status.get("target_url") == terminal_url', exact_filter)
        now = datetime(2026, 10, 5, 12, tzinfo=timezone.utc)
        current_url = "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/2"
        old_attempt_failure = {
            "id": 1,
            "context": "platform-baseline-runtime",
            "state": "failure",
            "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/12345/attempts/1",
            "updated_at": "2026-10-05T11:59:00Z",
        }
        current_attempt_success = {
            **old_attempt_failure,
            "id": 2,
            "state": "success",
            "target_url": current_url,
            "updated_at": "2026-10-05T11:58:00Z",
        }
        exact_attempt_rows = [
            row
            for row in (old_attempt_failure, current_attempt_success)
            if row.get("context") == "platform-baseline-runtime"
            and row.get("target_url") == current_url
        ]
        selected = latest_context_status(
            exact_attempt_rows,
            context="platform-baseline-runtime",
            now=now,
            max_age=None,
        )
        self.assertEqual(selected["state"], "success")
        self.assertEqual(selected["target_url"], current_url)

        for kwargs in (
            {"latest_attempt": 2},
            {"latest_sha": "b" * 40},
            {"latest_run_id": 98765},
            {"latest_actor": "untrusted-user"},
            {"latest_repository": "fork/old_sparky"},
        ):
            with self.subTest(latest=kwargs):
                stale, stale_requests = self._run_finalizer_failure_post(**kwargs)
                self.assertNotEqual(stale.returncode, 0)
                self.assertIn("no longer the exact latest successful attempt", stale.stderr)
                self.assertEqual(stale_requests, [])

        unavailable, unavailable_requests = self._run_finalizer_failure_post(post_fail=True)
        self.assertNotEqual(unavailable.returncode, 0)
        self.assertEqual(len(unavailable_requests), 1)
        self.assertEqual(unavailable_requests[0]["method"], "POST")

        _, preauth_output, _ = self._run_finalizer_dispatch_wait(
            attempt_state="pending-then-success",
            latest_attempt=2,
        )
        self.assertNotIn("failure_context=platform-baseline-runtime", preauth_output)

    def test_baseline_finalizer_late_recheck_blocks_post_when_attempt_changes(self) -> None:
        success, success_requests = self._run_finalizer_terminal_post(latest_attempt=1)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertEqual(
            success_requests,
            [
                "GET https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345",
                f"POST https://api.github.com/repos/StrayForest/old_sparky/statuses/{self.SHA}",
            ],
        )

        changed, changed_requests = self._run_finalizer_terminal_post(latest_attempt=2)
        self.assertNotEqual(changed.returncode, 0)
        self.assertIn("no longer the exact latest successful attempt", changed.stderr)
        self.assertEqual(
            changed_requests,
            ["GET https://api.github.com/repos/StrayForest/old_sparky/actions/runs/12345"],
        )

    def _payload(self) -> tuple[dict[str, object], dict[str, object], list[dict[str, object]], list[dict[str, object]]]:
        run_id = 1234
        attempt = 2
        base = f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}"
        workflow = {
            "id": 77,
            "path": DEPLOY_WORKFLOW_PATH,
            "name": DEPLOY_WORKFLOW_NAME,
        }
        run = {
            "id": run_id,
            "workflow_id": 77,
            "name": DEPLOY_WORKFLOW_NAME,
            "path": DEPLOY_WORKFLOW_PATH,
            "run_attempt": attempt,
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "head_sha": self.SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": base,
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
        }
        jobs = [
            {
                "id": 9001,
                "name": "Deploy production",
                "status": "completed",
                "conclusion": "success",
            }
        ]
        statuses = [
            {
                "id": 9100,
                "context": DEPLOY_STATUS_CONTEXT,
                "state": "success",
                "description": "Production deployment and live smoke passed",
                "target_url": f"{base}/attempts/{attempt}",
                "updated_at": "2026-09-19T10:00:00Z",
                "creator": {
                    "login": "github-actions[bot]",
                    "type": "Bot",
                    "id": 41898282,
                },
            }
        ]
        return workflow, run, jobs, statuses

    def _baseline(self, source_sha: str | None = None) -> dict[str, object]:
        return {
            "schema": 1,
            "source_sha": source_sha or self.SHA,
            "release_slug": "gha-35511236041-1-20260920T123932Z",
            "release_json_sha256": "b" * 64,
            "current_link_dev": 253,
            "current_link_ino": 910001,
            "release_dev": 253,
            "release_ino": 910002,
            "pending_operation": False,
        }

    def _baseline_runtime_payload(self):
        run_id, attempt = 1234, 2
        source_id, source_attempt = 567, 1
        auto_id, auto_attempt = 678, 1
        parent_id, parent_attempt = 789, 3
        workflow = {
            "id": 77,
            "path": SECURITY_WORKFLOW_PATH,
            "name": SECURITY_WORKFLOW_NAME,
        }
        base = f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}"
        title = (
            f"platform-baseline-runtime-v1:{self.SHA}:"
            f"s{source_id}.{source_attempt}:a{auto_id}.{auto_attempt}:"
            f"d{parent_id}.{parent_attempt}:r{run_id}.{attempt}"
        )
        run = {
            "id": run_id,
            "workflow_id": 77,
            "name": title,
            "path": SECURITY_WORKFLOW_PATH,
            "display_title": title,
            "run_attempt": attempt,
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "head_sha": self.SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": base,
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
        }
        jobs = [
            {
                "id": 10000 + index,
                "name": name,
                "status": "completed",
                "steps": [],
                "conclusion": (
                    "skipped"
                    if name in BASELINE_RUNTIME_REUSED_SOURCE_GATE_NAMES
                    else "success"
                ),
            }
            for index, name in enumerate(sorted(BASELINE_RUNTIME_GATE_NAMES))
        ]
        jobs.extend(
            [
                {"id": 10100, "name": "Classifier", "status": "completed", "conclusion": "success"},
                {"id": 10101, "name": "Baseline runtime guard", "status": "completed", "conclusion": "success"},
            ]
        )
        statuses = [
            {
                "id": 20001,
                "context": "platform-baseline-runtime",
                "state": "success",
                "description": "Platform security and build passed",
                "target_url": f"{base}/attempts/{attempt}",
                "updated_at": "2026-10-02T12:00:00Z",
                "created_at": "2026-10-02T12:00:00Z",
                "creator": {
                    "login": "github-actions[bot]",
                    "type": "Bot",
                    "id": 41898282,
                },
            }
        ]
        receipt = {
            "schema": 1,
            "proof_mode": "baseline-runtime",
            "target_sha": self.SHA,
            "source_security_run_id": str(source_id),
            "source_security_run_attempt": str(source_attempt),
            "autodeploy_run_id": str(auto_id),
            "autodeploy_run_attempt": str(auto_attempt),
            "production_deploy_run_id": str(parent_id),
            "production_deploy_run_attempt": str(parent_attempt),
            "proof_run_id": str(run_id),
            "proof_run_attempt": str(attempt),
            "required_gates": [
                "backend", "python-quality", "security", "migration", "docs",
                "web-quality", "web-hermetic", "verification-contract",
                "release-runtime", "release-runtime-real",
            ],
        }
        correlation = {
            "source_security_run_id": source_id,
            "source_security_attempt": source_attempt,
            "autodeploy_run_id": auto_id,
            "autodeploy_attempt": auto_attempt,
            "production_deploy_run_id": parent_id,
            "production_deploy_attempt": parent_attempt,
        }
        return workflow, run, jobs, statuses, receipt, correlation

    def _validate_baseline_runtime_payload(self, payload):
        workflow, run, jobs, statuses, receipt, correlation = payload
        return validate_baseline_runtime_proof(
            workflow,
            run,
            jobs,
            statuses,
            receipt,
            expected_target_sha=self.SHA,
            **correlation,
            jobs_complete=True,
            statuses_complete=True,
            now=datetime(2026, 10, 3, tzinfo=timezone.utc),
        )

    def test_cumulative_baseline_classification_rederives_runtime_sensitivity(self) -> None:
        incremental = classify(
            [".github/workflows/platform-production-deploy.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertTrue(incremental["runtime_sensitive"])
        self.assertFalse(incremental["deployable"])

        cumulative = classify_cumulative_baseline(
            incremental,
            [
                ".github/workflows/platform-production-deploy.yml",
                "platform/tools/platform_build_release.sh",
            ],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(cumulative["no_op"])
        manifest = cumulative["manifest"]
        self.assertTrue(manifest["runtime_sensitive"])
        self.assertTrue(manifest["deployable"])
        self.assertEqual(manifest["class"], "full")
        self.assertFalse(manifest["fallback"])
        self.assertEqual(
            validate_cumulative_reconcile_route(cumulative),
            {"no_op": False, "runtime_required": True},
        )

        bootstrap = classify(
            [".github/workflows/platform-production-deploy.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        no_op = classify_cumulative_baseline(
            bootstrap,
            [".github/workflows/platform-production-deploy.yml"],
            expected_target_sha=self.SHA,
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(no_op),
            {"no_op": True, "runtime_required": False},
        )

        exact_recovery_incremental_paths = [
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            "platform/docs/deployment-runbook.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_production_classifier_artifact.py",
        ]
        exact_recovery_incremental = classify(
            exact_recovery_incremental_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(exact_recovery_incremental["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertFalse(exact_recovery_incremental["fallback"])
        self.assertFalse(exact_recovery_incremental["deployable"])
        exact_cumulative = classify_cumulative_baseline(
            exact_recovery_incremental,
            exact_recovery_incremental_paths,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(exact_cumulative["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(exact_cumulative),
            {"no_op": True, "runtime_required": False},
        )

        baseline_validator_alone = classify(
            ["platform/tools/platform_deploy_baseline.py"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(
            baseline_validator_alone["reason"], CANDIDATE_PACKAGING_REASON
        )
        self.assertFalse(baseline_validator_alone["fallback"])

        actual_cumulative_paths = [
            ".agents/skills/platform-storage-retention/SKILL.md",
            ".github/workflows/platform-production-recovery-bootstrap-abort.yml",
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/README.md",
            "platform/docs/adr/maintenance-failure-capture-and-reset.md",
            "platform/docs/adr/maintenance-failure-evidence-encryption.md",
            "platform/docs/adr/maintenance-failure-host-local-evidence.md",
            "platform/docs/adr/recovery-bootstrap-retained-abort.md",
            "platform/docs/deployment-runbook.md",
            "platform/docs/operations-runbook.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_recovery_bootstrap.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_maintenance_failure_evidence.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_test_catalog.py",
        ]
        actual_cumulative = classify_cumulative_baseline(
            exact_recovery_incremental,
            actual_cumulative_paths,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(actual_cumulative["no_op"])
        self.assertEqual(
            actual_cumulative["manifest"]["files"],
            sorted(actual_cumulative_paths),
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(actual_cumulative),
            {"no_op": True, "runtime_required": True},
        )

        exact_recovery_with_unknown = classify(
            [*actual_cumulative_paths, "unknown-root-config.toml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertTrue(exact_recovery_with_unknown["fallback"])
        self.assertNotEqual(exact_recovery_with_unknown["reason"], RECOVERY_BOOTSTRAP_REASON)
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                exact_recovery_incremental,
                exact_recovery_with_unknown["files"],
                expected_target_sha=self.SHA,
            )

        bootstrap_paths_with_guide = [
            ".github/workflows/platform-production-deploy.yml",
            "AGENTS.md",
        ]
        bootstrap_with_guide = classify(
            bootstrap_paths_with_guide,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        bootstrap_no_op_with_guide = classify_cumulative_baseline(
            bootstrap_with_guide,
            bootstrap_paths_with_guide,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(bootstrap_no_op_with_guide["no_op"])
        self.assertEqual(
            bootstrap_no_op_with_guide["manifest"]["files"],
            sorted(bootstrap_paths_with_guide),
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(bootstrap_no_op_with_guide),
            {"no_op": True, "runtime_required": False},
        )

        docs_path = "platform/docs/operations-runbook.md"
        docs_incremental = classify(
            [docs_path], event="push", branch="dev", target_sha=self.SHA
        )
        docs_no_op = classify_cumulative_baseline(
            docs_incremental, [docs_path], expected_target_sha=self.SHA
        )
        self.assertEqual(docs_incremental["class"], "docs-only")
        self.assertEqual(docs_incremental["expected_gates"], list(DOCS_ONLY_GATE_IDS))
        self.assertFalse(docs_incremental["runtime_sensitive"])
        self.assertFalse(docs_incremental["deployable"])
        self.assertTrue(docs_no_op["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(docs_no_op),
            {"no_op": True, "runtime_required": False},
        )

        docs_paths_with_guide = [docs_path, "AGENTS.md"]
        docs_with_guide = classify(
            docs_paths_with_guide,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        docs_no_op_with_guide = classify_cumulative_baseline(
            docs_with_guide,
            docs_paths_with_guide,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(docs_no_op_with_guide["no_op"])
        self.assertEqual(
            docs_no_op_with_guide["manifest"]["files"],
            sorted(docs_paths_with_guide),
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(docs_no_op_with_guide),
            {"no_op": True, "runtime_required": False},
        )

        with self.assertRaisesRegex(ProvenanceError, "cumulative docs-only route"):
            classify_cumulative_baseline(
                docs_incremental,
                [docs_path, "platform/tools/platform_release_deploy.sh"],
                expected_target_sha=self.SHA,
            )

        mixed_incremental = classify(
            [docs_path, ".github/workflows/platform-production-storage-maintenance.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        with self.assertRaisesRegex(ProvenanceError, "one exact reconcile source family"):
            classify_cumulative_baseline(
                mixed_incremental,
                [docs_path, ".github/workflows/platform-production-storage-maintenance.yml"],
                expected_target_sha=self.SHA,
            )

        with self.assertRaisesRegex(ProvenanceError, "cannot authorize an application release"):
            validate_cumulative_reconcile_route(
                {"manifest": docs_incremental, "no_op": False}
            )

        incremental_path = "platform/tests/test_platform_live_qa_wrappers.py"
        incremental = classify(
            [incremental_path], event="push", branch="dev", target_sha=self.SHA
        )
        cumulative_paths = [
            ".github/workflows/platform-production-external-load.yml",
            ".github/workflows/platform-production-retained-load-abort.yml",
            ".github/workflows/platform-production-retained-load-cleanup.yml",
            "platform/apps/platform_web/package-lock.json",
            "platform/docs/operations-runbook.md",
            "platform/tests/test_platform_external_load_workflow_contract.py",
            incremental_path,
        ]
        nonruntime = classify_cumulative_baseline(
            incremental, cumulative_paths, expected_target_sha=self.SHA
        )
        self.assertFalse(nonruntime["no_op"])
        self.assertFalse(nonruntime["manifest"]["runtime_sensitive"])
        self.assertTrue(nonruntime["manifest"]["deployable"])
        self.assertEqual(
            validate_cumulative_reconcile_route(nonruntime),
            {"no_op": False, "runtime_required": False},
        )

        # The exact active-X to prospective-D range includes one known root
        # guide alongside the previously unshipped app/runtime and rollback
        # changes. The guide remains in the manifest, while the recognized
        # route and its runtime-sensitive classification come from the other
        # paths.
        x_to_c_paths = [
            ".github/workflows/platform-draft-cloudflare.yml",
            "AGENTS.md",
            "platform/apps/platform_web/package-lock.json",
            "platform/apps/platform_web/package.json",
            "platform/docs/README.md",
            "platform/docs/adr/public-draft-edge-boundary.md",
            "platform/docs/agent-token-efficiency.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_live_qa_runtime_install.py",
            "platform/tests/test_platform_release_recovery_boundaries.py",
            "platform/tests/test_platform_secret_artifact_boundary.py",
            "platform/tools/platform_live_qa_runtime_install.py",
            "platform/tools/platform_release_deploy.sh",
            "platform/tools/platform_release_rollback.sh",
            "platform/tools/platform_test_catalog.py",
        ]
        d_incremental_paths = [
            "platform/docs/agent-token-efficiency.md",
            "platform/tests/test_platform_workflow_provenance.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
        ]
        runtime_source = "platform/tools/platform_live_qa_runtime_install.py"
        self.assertIn(runtime_source, RUNTIME_SENSITIVE_FILES)
        self.assertNotIn(runtime_source, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn("platform/tools/platform_release_rollback.sh", RECOVERY_BOOTSTRAP_FILES)

        d_incremental = classify(
            d_incremental_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertFalse(d_incremental["fallback"])
        self.assertFalse(d_incremental["deployable"])
        self.assertEqual(d_incremental["reason"], CANDIDATE_PACKAGING_REASON)

        x_to_prospective_d_paths = [*x_to_c_paths, *d_incremental_paths]
        direct_event_route = classify(
            x_to_prospective_d_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertFalse(direct_event_route["fallback"])
        self.assertTrue(direct_event_route["deployable"])
        self.assertTrue(direct_event_route["runtime_sensitive"])

        without_root_guide = [
            path for path in x_to_prospective_d_paths if path != "AGENTS.md"
        ]
        recognized_app_route = classify(
            without_root_guide,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(recognized_app_route["class"], "full")
        self.assertFalse(recognized_app_route["fallback"])
        self.assertTrue(recognized_app_route["deployable"])
        self.assertTrue(recognized_app_route["runtime_sensitive"])

        prospective_d = classify_cumulative_baseline(
            d_incremental,
            x_to_prospective_d_paths,
            expected_target_sha=self.SHA,
        )
        prospective_d_manifest = prospective_d["manifest"]
        self.assertFalse(prospective_d["no_op"])
        self.assertEqual(prospective_d_manifest["files"], sorted(set(x_to_prospective_d_paths)))
        self.assertIn("AGENTS.md", prospective_d_manifest["files"])
        self.assertFalse(prospective_d_manifest["fallback"])
        self.assertTrue(prospective_d_manifest["deployable"])
        self.assertTrue(prospective_d_manifest["runtime_sensitive"])
        self.assertEqual(
            validate_cumulative_reconcile_route(prospective_d),
            {"no_op": False, "runtime_required": True},
        )

        unknown_mixed = [*x_to_prospective_d_paths, "unowned/private-source.txt"]
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                d_incremental,
                unknown_mixed,
                expected_target_sha=self.SHA,
            )
        recovery_with_guide = classify_cumulative_baseline(
            classify(
                ["platform/tools/platform_recovery_bootstrap.py"],
                event="push",
                branch="dev",
                target_sha=self.SHA,
            ),
            ["AGENTS.md", "platform/tools/platform_recovery_bootstrap.py"],
            expected_target_sha=self.SHA,
        )
        self.assertTrue(recovery_with_guide["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(recovery_with_guide),
            {"no_op": True, "runtime_required": False},
        )

        tampered_deployable = dict(prospective_d_manifest)
        tampered_deployable["files"] = sorted(
            [*prospective_d_manifest["files"], "unowned/private-source.txt"]
        )
        tampered_deployable["digest"] = manifest_digest(tampered_deployable)
        with self.assertRaises(ProvenanceError):
            validate_cumulative_reconcile_route(
                {"manifest": tampered_deployable, "no_op": False}
            )

    def test_report_only_recovery_baseline_binds_exact_failed_release_and_closed_route(self) -> None:
        failed_sha = "a" * 40
        target_sha = "b" * 40
        baseline = {
            "schema": 1,
            "source_sha": failed_sha,
            "release_slug": f"gha-1234-2-{failed_sha[:12]}",
            "release_json_sha256": "c" * 64,
            "current_link_dev": 253,
            "current_link_ino": 910001,
            "release_dev": 253,
            "release_ino": 910002,
            "pending_operation": False,
        }
        changed_paths = [
            ".github/workflows/platform-production-deploy.yml",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_workflow_provenance.py",
            "platform/docs/deployment-runbook.md",
        ]
        incremental = classify(
            changed_paths,
            event="push",
            branch="dev",
            target_sha=target_sha,
        )
        manifest = classify_cumulative_baseline(
            incremental,
            changed_paths,
            expected_target_sha=target_sha,
        )["manifest"]
        self.assertEqual(manifest["class"], "full")
        self.assertTrue(manifest["runtime_sensitive"])
        self.assertFalse(manifest["deployable"])
        args = {
            "failed_run_id": 1234,
            "failed_run_attempt": 2,
            "failed_source_sha": failed_sha,
            "failed_release_json_sha256": "c" * 64,
            "target_sha": target_sha,
            "current_dev_sha": target_sha,
            "first_parent_shas": [target_sha, failed_sha],
            "confirmation": REPORT_ONLY_RECOVERY_CONFIRMATION,
        }
        result = validate_report_only_recovery_baseline(baseline, manifest, **args)
        self.assertEqual(result["failed_run_id"], 1234)

        invalid_baselines = (
            {**baseline, "source_sha": "d" * 40},
            {**baseline, "release_slug": "gha-1234-2-dddddddddddd"},
            {**baseline, "release_json_sha256": "d" * 64},
            {**baseline, "pending_operation": True},
        )
        for invalid in invalid_baselines:
            with self.subTest(baseline=invalid), self.assertRaises(ProvenanceError):
                validate_report_only_recovery_baseline(invalid, manifest, **args)

        bad_cases = (
            {**args, "confirmation": "operator says so"},
            {**args, "current_dev_sha": "e" * 40},
            {**args, "target_sha": failed_sha, "current_dev_sha": failed_sha},
            {**args, "first_parent_shas": [target_sha, "d" * 40]},
            {**args, "first_parent_shas": [target_sha, failed_sha, failed_sha]},
        )
        for invalid in bad_cases:
            with self.subTest(arguments=invalid), self.assertRaises(ProvenanceError):
                validate_report_only_recovery_baseline(baseline, manifest, **invalid)

        for field, value in (
            ("schema", 99),
            ("target_sha", "d" * 40),
            ("runtime_sensitive", False),
            ("deployable", True),
            ("fallback", True),
            ("class", "docs-only"),
            ("reason", "another route"),
        ):
            invalid_manifest = {**manifest, field: value}
            with self.subTest(manifest_field=field), self.assertRaises(ProvenanceError):
                validate_report_only_recovery_baseline(baseline, invalid_manifest, **args)
        invalid_manifest = {
            **manifest,
            "files": manifest["files"] + ["platform/apps/platform_api/main.py"],
        }
        with self.assertRaises(ProvenanceError):
            validate_report_only_recovery_baseline(baseline, invalid_manifest, **args)

        hidden_app_incremental = classify(
            [".github/workflows/platform-production-deploy.yml"],
            event="push",
            branch="dev",
            target_sha=target_sha,
        )
        hidden_app_route = classify_cumulative_baseline(
            hidden_app_incremental,
            [
                ".github/workflows/platform-production-deploy.yml",
                "platform/apps/platform_api/main.py",
            ],
            expected_target_sha=target_sha,
        )["manifest"]
        with self.assertRaises(ProvenanceError):
            validate_report_only_recovery_baseline(baseline, hidden_app_route, **args)

    def test_cumulative_baseline_rejects_incomplete_or_non_deployable_paths(self) -> None:
        incremental_path = ".github/workflows/platform-production-deploy.yml"
        incremental = classify(
            [incremental_path], event="push", branch="dev", target_sha=self.SHA
        )
        cases = (
            ([], "missing path list"),
            (["platform/tools/platform_build_release.sh"], "omitted incremental path"),
        )
        for paths, label in cases:
            with self.subTest(label=label), self.assertRaises(ProvenanceError):
                classify_cumulative_baseline(
                    incremental, paths, expected_target_sha=self.SHA
                )

        bootstrap_no_op = classify_cumulative_baseline(
            incremental, [incremental_path], expected_target_sha=self.SHA
        )
        self.assertTrue(bootstrap_no_op["no_op"])
        self.assertFalse(bootstrap_no_op["manifest"]["deployable"])
        self.assertTrue(bootstrap_no_op["manifest"]["runtime_sensitive"])

        runtime_overlap_path = "platform/tools/platform_live_qa_guard.py"
        runtime_overlap_incremental = classify(
            [runtime_overlap_path],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertTrue(runtime_overlap_incremental["runtime_sensitive"])
        self.assertTrue(runtime_overlap_incremental["deployable"])
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                runtime_overlap_incremental,
                [runtime_overlap_path],
                expected_target_sha=self.SHA,
            )

        runtime_overlap_promotion = classify_cumulative_baseline(
            incremental,
            [incremental_path, runtime_overlap_path],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(runtime_overlap_promotion["no_op"])
        self.assertTrue(runtime_overlap_promotion["manifest"]["deployable"])
        self.assertTrue(runtime_overlap_promotion["manifest"]["runtime_sensitive"])

        candidate_installer = "platform/tools/platform_live_qa_runtime_install.py"
        installer_route = classify_cumulative_baseline(
            incremental,
            [incremental_path, candidate_installer],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(installer_route["no_op"])
        self.assertTrue(installer_route["manifest"]["deployable"])
        self.assertTrue(installer_route["manifest"]["runtime_sensitive"])

        for unsafe_paths in (
            [incremental_path, "unowned/private-secret.txt"],
        ):
            with self.subTest(paths=unsafe_paths), self.assertRaises(ProvenanceError):
                classify_cumulative_baseline(
                    incremental, unsafe_paths, expected_target_sha=self.SHA
                )

        ordinary_incremental = classify(
            ["platform/tools/platform_build_release.sh"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                ordinary_incremental,
                ["platform/tools/platform_build_release.sh"],
                expected_target_sha=self.SHA,
            )

        tampered = dict(incremental)
        tampered["runtime_sensitive"] = False
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                tampered,
                [incremental_path, "platform/tools/platform_build_release.sh"],
                expected_target_sha=self.SHA,
            )

        valid_runtime = classify_cumulative_baseline(
            incremental,
            [incremental_path, "platform/tools/platform_build_release.sh"],
            expected_target_sha=self.SHA,
        )
        valid_manifest = valid_runtime["manifest"]
        invalid_routes = (
            {"manifest": {**valid_manifest, "deployable": False}, "no_op": False},
            {"manifest": {**valid_manifest, "fallback": True}, "no_op": False},
            {
                "manifest": {
                    **valid_manifest,
                    "expected_gates": valid_manifest["expected_gates"][:-1],
                },
                "no_op": False,
            },
            {"manifest": {**valid_manifest, "runtime_sensitive": False}, "no_op": True},
        )
        for route in invalid_routes:
            with self.subTest(route=route), self.assertRaises(ProvenanceError):
                validate_cumulative_reconcile_route(route)

    def test_cumulative_storage_recovery_family_is_a_separate_noop_decision(self) -> None:
        historical_storage_paths = [
            ".agents/skills/platform-storage-retention/SKILL.md",
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            ".github/workflows/platform-production-storage-diagnostics.yml",
            ".github/workflows/platform-production-storage-maintenance.yml",
            "platform/docs/CURRENT.md",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/operations-runbook.md",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tests/test_platform_release_audit_hardening.py",
            "platform/tests/test_platform_storage_maintenance.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_test_catalog.py",
        ]
        historical_incremental = classify(
            [".github/workflows/platform-production-recovery-bootstrap-publish.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(historical_incremental["reason"], RECOVERY_BOOTSTRAP_REASON)

        actual16_manifest = classify(
            historical_storage_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(actual16_manifest["reason"], STORAGE_OPERATIONS_REASON)
        self.assertTrue(actual16_manifest["runtime_sensitive"])
        self.assertFalse(actual16_manifest["deployable"])
        self.assertFalse(actual16_manifest["fallback"])
        actual16 = classify_cumulative_baseline(
            historical_incremental,
            historical_storage_paths,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(actual16["no_op"])
        self.assertEqual(actual16["manifest"], actual16_manifest)
        self.assertEqual(
            validate_cumulative_reconcile_route(actual16),
            {"no_op": True, "runtime_required": False},
        )

        actual16_paths_with_guide = [*historical_storage_paths, "AGENTS.md"]
        actual16_with_guide = classify_cumulative_baseline(
            historical_incremental,
            actual16_paths_with_guide,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(actual16_with_guide["no_op"])
        self.assertEqual(
            actual16_with_guide["manifest"]["files"],
            sorted(actual16_paths_with_guide),
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(actual16_with_guide),
            {"no_op": True, "runtime_required": False},
        )

        source_fix_incremental = classify(
            [
                "platform/tests/test_platform_workflow_provenance.py",
                "platform/tools/platform_deploy_baseline.py",
            ],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(source_fix_incremental["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(source_fix_incremental["fallback"])
        self.assertFalse(source_fix_incremental["deployable"])
        future18_paths = [
            *historical_storage_paths,
            "platform/tests/test_platform_workflow_provenance.py",
            "platform/tools/platform_deploy_baseline.py",
        ]
        future19_paths = [*future18_paths, "platform/docs/deployment-runbook.md"]
        for label, paths in (("future18", future18_paths), ("future19", future19_paths)):
            with self.subTest(label=label):
                canonical = classify(
                    paths,
                    event="push",
                    branch="dev",
                    target_sha=self.SHA,
                )
                self.assertEqual(canonical["class"], "full")
                self.assertTrue(canonical["runtime_sensitive"])
                self.assertTrue(canonical["deployable"])
                self.assertFalse(canonical["fallback"])
                result = classify_cumulative_baseline(
                    historical_incremental,
                    paths,
                    expected_target_sha=self.SHA,
                )
                self.assertTrue(result["no_op"])
                self.assertEqual(result["manifest"], canonical)
                self.assertTrue(result["manifest"]["runtime_sensitive"])
                self.assertTrue(result["manifest"]["deployable"])
                self.assertFalse(result["manifest"]["fallback"])
                self.assertEqual(
                    validate_cumulative_reconcile_route(result),
                    {"no_op": True, "runtime_required": False},
                )

        # Removing every storage trigger leaves a valid historical recovery
        # no-op. It must retain its recovery manifest identity; the new
        # storage-specific path is only available for trigger-bearing ranges.
        triggerless_recovery_paths = [
            "platform/tools/platform_deploy_baseline.py",
            "platform/tests/test_platform_workflow_provenance.py",
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
        ]
        triggerless = classify_cumulative_baseline(
            historical_incremental,
            triggerless_recovery_paths,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(triggerless["no_op"])
        self.assertEqual(triggerless["manifest"]["reason"], RECOVERY_BOOTSTRAP_REASON)

        app_mixed = classify_cumulative_baseline(
            historical_incremental,
            [*future18_paths, "platform/apps/platform_api/app/main.py"],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(app_mixed["no_op"])
        self.assertTrue(app_mixed["manifest"]["runtime_sensitive"])
        self.assertTrue(app_mixed["manifest"]["deployable"])
        self.assertFalse(app_mixed["manifest"]["fallback"])

        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                historical_incremental,
                [*future18_paths, "unowned/private-source.txt"],
                expected_target_sha=self.SHA,
            )

        storage_incremental = classify(
            [".github/workflows/platform-production-storage-diagnostics.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                storage_incremental,
                future18_paths,
                expected_target_sha=self.SHA,
            )

        candidate_incremental = classify(
            [".github/workflows/platform-host-tools-candidate.yml"],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        mixed_candidate = classify_cumulative_baseline(
            candidate_incremental,
            [*future18_paths, ".github/workflows/platform-host-tools-candidate.yml"],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(mixed_candidate["no_op"])
        self.assertTrue(mixed_candidate["manifest"]["deployable"])

    def test_runtime_guidance_and_release_tooling_cumulative_union_is_a_runtime_noop(self) -> None:
        incremental_paths = [
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            "platform/docs/test-suite-governance.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_test_catalog.py",
        ]
        incremental = classify(
            incremental_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(incremental["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertTrue(incremental["runtime_sensitive"])
        self.assertFalse(incremental["deployable"])

        # Exact `git diff --name-only -z --no-renames` first-parent path set
        # from production baseline 7fd08091 to reviewed target 5d9f2e08.
        cumulative_paths = [
            ".agents/skills/deadlock-backend-production/SKILL.md",
            ".agents/skills/platform-code-change-verification/SKILL.md",
            ".agents/skills/platform-implementation-strategy/SKILL.md",
            ".agents/skills/platform-storage-retention/SKILL.md",
            ".github/workflows/platform-production-autodeploy.yml",
            ".github/workflows/platform-production-recovery-bootstrap-build.yml",
            ".github/workflows/platform-production-recovery-bootstrap-publish.yml",
            "AGENTS.md",
            "platform/docs/CURRENT.md",
            "platform/docs/README.md",
            "platform/docs/admin-console-information-architecture.md",
            "platform/docs/adr/production-host-tools-provisioning.md",
            "platform/docs/archive/performance-authenticated-html-ttfb-root-component-tree-2026-09-08.md",
            "platform/docs/archive/performance-stage-2026-09-06.md",
            "platform/docs/archive/performance-stage-request-2026-09-06.md",
            "platform/docs/backup-restore-runbook.md",
            "platform/docs/platform-roadmap.md",
            "platform/docs/platform-visual-theme.md",
            "platform/docs/release-state-machine.md",
            "platform/docs/test-suite-governance.md",
            "platform/performance/README.md",
            "platform/performance/active-authenticated-html-ttfb-root-render-flush-2026-09-09.md",
            "platform/performance/active-stage-request-2026-09-06.md",
            "platform/performance/proposed-authenticated-html-ttfb-root-render-flush-2026-09-09.md",
            "platform/tests/test_platform_ci_classifier.py",
            "platform/tools/platform_ci_classifier.py",
            "platform/tools/platform_deploy_baseline.py",
            "platform/tools/platform_production_classifier_artifact.py",
            "platform/tools/platform_test_catalog.py",
        ]
        self.assertEqual(len(cumulative_paths), 29)
        cumulative = classify_cumulative_baseline(
            incremental,
            cumulative_paths,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(cumulative["no_op"])
        self.assertEqual(cumulative["manifest"]["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertEqual(
            cumulative["manifest"]["expected_gates"], list(FULL_GATE_IDS)
        )
        self.assertTrue(cumulative["manifest"]["runtime_sensitive"])
        self.assertFalse(cumulative["manifest"]["deployable"])
        self.assertFalse(cumulative["manifest"]["fallback"])
        self.assertEqual(
            validate_cumulative_reconcile_route(cumulative),
            {"no_op": True, "runtime_required": True},
        )

        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                incremental,
                [*cumulative_paths, "platform/performance/unowned-evidence.md"],
                expected_target_sha=self.SHA,
            )

    def test_candidate_packaging_reconcile_source_is_closed_and_cumulative(self) -> None:
        candidate_path = ".github/workflows/platform-host-tools-candidate.yml"
        shared_path = ".github/workflows/platform-production-autodeploy.yml"
        recovery_only_path = "platform/tools/platform_recovery_bootstrap.py"
        recovery_evidence_path = "platform/tools/platform_maintenance_failure_evidence.py"
        docs_path = "platform/docs/candidate-route.md"
        app_path = "platform/tools/platform_build_release.sh"
        self.assertIn(candidate_path, CANDIDATE_PACKAGING_FILES)
        self.assertIn(shared_path, CANDIDATE_PACKAGING_FILES)
        self.assertIn(shared_path, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(recovery_only_path, RECOVERY_BOOTSTRAP_FILES)
        self.assertIn(recovery_evidence_path, RECOVERY_BOOTSTRAP_FILES)

        candidate_paths = [candidate_path, shared_path, docs_path]
        incremental = classify(
            candidate_paths,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertEqual(incremental["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertEqual(incremental["class"], "full")
        self.assertFalse(incremental["deployable"])
        self.assertFalse(incremental["runtime_sensitive"])

        pure_candidate = classify_cumulative_baseline(
            incremental, candidate_paths, expected_target_sha=self.SHA
        )
        self.assertTrue(pure_candidate["no_op"])
        self.assertEqual(
            pure_candidate["manifest"]["reason"], CANDIDATE_PACKAGING_REASON
        )
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                incremental, [candidate_path], expected_target_sha=self.SHA
            )

        candidate_paths_with_guide = [*candidate_paths, "AGENTS.md"]
        candidate_with_guide = classify(
            candidate_paths_with_guide,
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        candidate_no_op_with_guide = classify_cumulative_baseline(
            candidate_with_guide,
            candidate_paths_with_guide,
            expected_target_sha=self.SHA,
        )
        self.assertTrue(candidate_no_op_with_guide["no_op"])
        self.assertEqual(
            candidate_no_op_with_guide["manifest"]["files"],
            sorted(candidate_paths_with_guide),
        )
        self.assertEqual(
            validate_cumulative_reconcile_route(candidate_no_op_with_guide),
            {"no_op": True, "runtime_required": False},
        )

        mixed_candidate_and_application = classify_cumulative_baseline(
            incremental,
            [*candidate_paths, app_path],
            expected_target_sha=self.SHA,
        )
        self.assertFalse(mixed_candidate_and_application["no_op"])
        self.assertTrue(mixed_candidate_and_application["manifest"]["deployable"])
        self.assertTrue(
            mixed_candidate_and_application["manifest"]["runtime_sensitive"]
        )

        # A path present in both closed source families follows the canonical
        # recovery reason precedence when it appears alone. Adding a
        # candidate-exclusive path makes the incremental family unambiguous.
        shared_only = classify(
            [shared_path], event="push", branch="dev", target_sha=self.SHA
        )
        self.assertEqual(shared_only["reason"], RECOVERY_BOOTSTRAP_REASON)
        self.assertTrue(
            classify_cumulative_baseline(
                shared_only, [shared_path], expected_target_sha=self.SHA
            )["no_op"]
        )
        candidate_and_recovery = classify(
            [candidate_path, recovery_only_path],
            event="push",
            branch="dev",
            target_sha=self.SHA,
        )
        self.assertTrue(candidate_and_recovery["deployable"])
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                candidate_and_recovery,
                [candidate_path, recovery_only_path],
                expected_target_sha=self.SHA,
            )

        bad_candidate_runtime = dict(incremental)
        bad_candidate_runtime["runtime_sensitive"] = True
        bad_candidate_runtime["digest"] = manifest_digest(bad_candidate_runtime)
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                bad_candidate_runtime, candidate_paths, expected_target_sha=self.SHA
            )

        bad_candidate_reason = dict(incremental)
        bad_candidate_reason["reason"] = RECOVERY_BOOTSTRAP_REASON
        bad_candidate_reason["digest"] = manifest_digest(bad_candidate_reason)
        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                bad_candidate_reason, candidate_paths, expected_target_sha=self.SHA
            )

        with self.assertRaises(ProvenanceError):
            classify_cumulative_baseline(
                incremental,
                [candidate_path, shared_path, "unowned/private-secret.txt"],
                expected_target_sha=self.SHA,
            )

    def test_host_tools_c_source_is_cumulative_non_runtime_noop_and_p_activation_is_not(self) -> None:
        docs_path = "platform/docs/deployment-runbook.md"
        host_paths = sorted(HOST_TOOLS_PROVISIONING_FILES | {docs_path})
        incremental = classify(
            host_paths, event="push", branch="dev", target_sha=self.SHA
        )
        self.assertEqual(incremental["reason"], CANDIDATE_PACKAGING_REASON)
        self.assertFalse(incremental["deployable"])
        self.assertFalse(incremental["runtime_sensitive"])
        reconcile = classify_cumulative_baseline(
            incremental, host_paths, expected_target_sha=self.SHA
        )
        self.assertTrue(reconcile["no_op"])
        self.assertEqual(
            validate_cumulative_reconcile_route(reconcile),
            {"no_op": True, "runtime_required": False},
        )

        p_paths = [*host_paths, ".github/workflows/platform-host-tools-candidate.yml"]
        activated = classify(
            p_paths, event="push", branch="dev", target_sha=self.SHA
        )
        self.assertTrue(activated["runtime_sensitive"])
        self.assertTrue(activated["deployable"])

    def test_exact_baseline_runtime_proof_is_accepted(self) -> None:
        result = self._validate_baseline_runtime_payload(self._baseline_runtime_payload())
        self.assertEqual(result["target_sha"], self.SHA)
        self.assertEqual(
            result["attempt_url"],
            "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
        )

    def test_baseline_runtime_proof_requires_exact_parent_run_correlation(self) -> None:
        baseline = self._baseline_runtime_payload()
        for field, value in (
            ("target_sha", "b" * 40),
            ("source_security_run_id", "999"),
            ("source_security_run_attempt", "9"),
            ("autodeploy_run_id", "999"),
            ("autodeploy_run_attempt", "9"),
            ("production_deploy_run_id", "999"),
            ("production_deploy_run_attempt", "9"),
            ("proof_run_attempt", "9"),
        ):
            candidate = copy.deepcopy(baseline)
            candidate[4][field] = value
            with self.subTest(field=field), self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[1]["display_title"] += ":stale"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[1]["path"] = f"{SECURITY_WORKFLOW_PATH}@refs/heads/dev"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        title_mutations = (
            ("source_security_run_id", "s568.1"),
            ("autodeploy_run_id", "a679.1"),
            ("production_deploy_run_id", "d790.3"),
        )
        for label, replacement in title_mutations:
            candidate = copy.deepcopy(baseline)
            candidate[1]["display_title"] = candidate[1]["display_title"].replace(
                {"source_security_run_id": "s567.1", "autodeploy_run_id": "a678.1", "production_deploy_run_id": "d789.3"}[label],
                replacement,
            )
            with self.subTest(parent=label), self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(candidate)

    def test_baseline_runtime_proof_rejects_wrong_workflow_ref_or_target(self) -> None:
        baseline = self._baseline_runtime_payload()
        mutations = (
            (0, "path", ".github/workflows/other.yml"),
            (0, "name", "Other workflow"),
            (1, "event", "push"),
            (1, "name", SECURITY_WORKFLOW_NAME),
            (1, "path", f"{SECURITY_WORKFLOW_PATH}@refs/heads/feature"),
            (1, "head_branch", "feature/other"),
            (1, "head_sha", "b" * 40),
            (1, "status", "in_progress"),
            (1, "conclusion", "failure"),
            (1, "run_attempt", 3),
        )
        for index, field, value in mutations:
            candidate = copy.deepcopy(baseline)
            candidate[index][field] = value
            with self.subTest(index=index, field=field), self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(candidate)

    def test_baseline_runtime_proof_requires_complete_exact_success_gates(self) -> None:
        baseline = self._baseline_runtime_payload()
        candidate = list(copy.deepcopy(baseline))
        candidate[2] = [job for job in candidate[2] if job["name"] != "Trusted dev immutable release runtime"]
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        next(job for job in candidate[2] if job["name"] == "Conditional release runtime fixture")["conclusion"] = "skipped"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[2].append(dict(candidate[2][0], id=30000))
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        reused = copy.deepcopy(baseline)
        for job in reused[2]:
            if job["name"] in BASELINE_RUNTIME_REUSED_SOURCE_GATE_NAMES:
                job["conclusion"] = "skipped"
        self._validate_baseline_runtime_payload(reused)

        missing_guard = list(copy.deepcopy(reused))
        missing_guard[2] = [
            job for job in missing_guard[2]
            if job["name"] != "Authenticate internal baseline runtime proof"
        ]
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(missing_guard)

        privileged_job_name = "Backend privileged ephemeral contour (${{ matrix.shard }})"
        for steps in (None, [{}]):
            malformed = copy.deepcopy(reused)
            next(job for job in malformed[2] if job["name"] == privileged_job_name)["steps"] = steps
            with self.subTest(steps=steps), self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(malformed)
        failed_source_gate = copy.deepcopy(reused)
        next(
            job for job in failed_source_gate[2]
            if job["name"] == privileged_job_name
        )["conclusion"] = "failure"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(failed_source_gate)

        successful_literal_matrix = copy.deepcopy(reused)
        next(
            job for job in successful_literal_matrix[2]
            if job["name"] == privileged_job_name
        )["conclusion"] = "success"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(successful_literal_matrix)

        missing_privileged_gate = list(copy.deepcopy(reused))
        missing_privileged_gate[2] = [
            job for job in missing_privileged_gate[2]
            if job["name"] != privileged_job_name
        ]
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(missing_privileged_gate)

        expanded_privileged_gates = list(copy.deepcopy(reused))
        expanded_privileged_gates[2] = [
            job for job in expanded_privileged_gates[2]
            if job["name"] != privileged_job_name
        ]
        expanded_privileged_gates[2].extend(
            {
                "id": 30001 + index,
                "name": name,
                "status": "completed",
                "conclusion": "skipped",
            }
            for index, name in enumerate(
                (
                    "Backend privileged ephemeral contour (recovery-first)",
                    "Backend privileged ephemeral contour (recovery-second)",
                    "Backend privileged ephemeral contour (rollback-restore)",
                    "Backend privileged ephemeral contour (remaining)",
                )
            )
        )
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(expanded_privileged_gates)

        for shard in ("recovery-first", "recovery-boundaries", "unknown"):
            mixed = copy.deepcopy(reused)
            mixed[2].append({
                "id": 31001, "status": "completed", "conclusion": "success",
                "name": f"Backend privileged ephemeral contour ({shard})",
            })
            with self.subTest(shard=shard), self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(mixed)

        skipped_runtime_gate = copy.deepcopy(reused)
        next(
            job for job in skipped_runtime_gate[2]
            if job["name"] == "Trusted dev immutable release runtime"
        )["conclusion"] = "skipped"
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(skipped_runtime_gate)

        for complete_flag, jobs_complete, statuses_complete in (
            ("jobs", False, True),
            ("statuses", True, False),
        ):
            candidate = copy.deepcopy(baseline)
            with self.subTest(incomplete=complete_flag), self.assertRaises(ProvenanceError):
                validate_baseline_runtime_proof(
                    candidate[0], candidate[1], candidate[2], candidate[3], candidate[4],
                    expected_target_sha=self.SHA, **candidate[5],
                    jobs_complete=jobs_complete, statuses_complete=statuses_complete,
                )

    def test_baseline_runtime_proof_requires_exact_latest_bot_status_and_receipt(self) -> None:
        baseline = self._baseline_runtime_payload()
        for mutation in (
            lambda payload: payload[3][0].update({"target_url": "https://github.com/attacker"}),
            lambda payload: payload[3][0].update({"state": "failure"}),
            lambda payload: payload[3][0].update({"creator": {"login": "attacker", "type": "User", "id": 1}}),
            lambda payload: payload[4].update({"proof_mode": "standard"}),
            lambda payload: payload[4].update({"required_gates": ["backend"]}),
            lambda payload: payload[4].update({"unexpected": True}),
        ):
            candidate = copy.deepcopy(baseline)
            mutation(candidate)
            with self.assertRaises(ProvenanceError):
                self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[3].append({
            **candidate[3][0],
            "id": 20002,
            "updated_at": "2026-10-02T12:00:00Z",
        })
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[3][0]["id"] = candidate[3][1]["id"] if len(candidate[3]) > 1 else 20001
        candidate[3].append({**candidate[3][0], "updated_at": "2026-10-02T13:00:00Z"})
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

        candidate = copy.deepcopy(baseline)
        candidate[3].clear()
        with self.assertRaises(ProvenanceError):
            self._validate_baseline_runtime_payload(candidate)

    def _autodeploy_payload(
        self,
    ) -> tuple[dict[str, object], dict[str, object], list[dict[str, object]]]:
        run_id = 5678
        attempt = 3
        workflow = {
            "id": 88,
            "path": AUTODEPLOY_WORKFLOW_PATH,
            "name": AUTODEPLOY_WORKFLOW_NAME,
        }
        run = {
            "id": run_id,
            "workflow_id": 88,
            "name": AUTODEPLOY_WORKFLOW_NAME,
            "path": AUTODEPLOY_WORKFLOW_PATH,
            "display_title": AUTODEPLOY_WORKFLOW_NAME,
            "run_attempt": attempt,
            "event": "workflow_run",
            "head_branch": "dev",
            "head_sha": self.SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}",
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
        }
        jobs = [
            {
                # Safe job/step projection from an AutoDeploy run with
                # preparation, parallel backup proof, host readiness, and the
                # final POST represented as distinct jobs.
                "id": 117783514919,
                "name": AUTODEPLOY_JOB_NAME,
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Auto-deploy preflight summary",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
            {
                "id": 117783514920,
                "name": "Verify exact source-bound restore-verified backup",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Verify exact source-bound restore-verified backup",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
            {
                "id": 117784140013,
                "name": "Wait for exact host-tools generation readiness",
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Verify exact installed generation with shared read-only verifier",
                        "status": "completed",
                        "conclusion": "success",
                    }
                ],
            },
            {
                "id": 117784562698,
                "name": AUTODEPLOY_DISPATCH_JOB_NAME,
                "status": "completed",
                "conclusion": "success",
                "steps": [
                    {
                        "name": "Revalidate exact successful source-bound backup",
                        "status": "completed",
                        "conclusion": "success",
                    },
                    {
                        "name": AUTODEPLOY_DISPATCH_STEP_NAME,
                        "status": "completed",
                        "conclusion": "success",
                    },
                ],
            },
        ]
        return workflow, run, jobs

    def test_exact_autodeploy_dispatch_attempt_is_accepted(self) -> None:
        workflow, run, jobs = self._autodeploy_payload()
        source = yaml.safe_load(
            (WORKFLOW_DIR / "platform-production-autodeploy.yml").read_text(
                encoding="utf-8"
            )
        )
        self.assertIn("dispatch", source["jobs"])
        self.assertEqual(
            source["jobs"]["dispatch"].get("name", "dispatch"),
            AUTODEPLOY_JOB_NAME,
        )
        preparation_jobs = [
            job for job in jobs if job.get("name") == AUTODEPLOY_JOB_NAME
        ]
        self.assertEqual(len(preparation_jobs), 1)
        # The previous validator selected this preparation job, which has no
        # final child-POST step in the captured three-job API shape.
        self.assertNotIn(
            AUTODEPLOY_DISPATCH_STEP_NAME,
            [step.get("name") for step in preparation_jobs[0]["steps"]],
        )
        dispatch_job = source["jobs"]["dispatch-production"]
        self.assertEqual(dispatch_job["name"], AUTODEPLOY_DISPATCH_JOB_NAME)
        self.assertIn(
            AUTODEPLOY_DISPATCH_STEP_NAME,
            [step.get("name") for step in dispatch_job["steps"]],
        )
        self.assertEqual(
            validate_autodeploy_dispatch(
                workflow,
                run,
                jobs,
                expected_run_id=5678,
                expected_attempt=3,
                expected_target_sha=self.SHA,
            ),
            "https://github.com/StrayForest/old_sparky/actions/runs/5678/attempts/3",
        )

    def test_autodeploy_completion_wait_accepts_pending_then_exact_success(self) -> None:
        _, completed, _ = self._autodeploy_payload()
        pending = copy.deepcopy(completed)
        pending["status"] = "in_progress"
        pending["conclusion"] = None
        snapshots = iter((pending, completed))
        result = wait_for_autodeploy_completion(
            lambda: next(snapshots),
            expected_workflow_id=88,
            expected_run_id=5678,
            expected_attempt=3,
            expected_target_sha=self.SHA,
            timeout_seconds=1,
            poll_interval_seconds=0.001,
        )
        self.assertIs(result, completed)

    def test_autodeploy_completion_wait_rejects_wrong_path_and_terminal_failure(self) -> None:
        _, completed, _ = self._autodeploy_payload()
        for field, value in (
            ("path", ".github/workflows/platform-production-autodeploy.yml@refs/heads/dev"),
            ("head_sha", "b" * 40),
            ("event", "push"),
            ("run_attempt", 2),
        ):
            with self.subTest(field=field):
                candidate = copy.deepcopy(completed)
                candidate[field] = value
                with self.assertRaises(ProvenanceError):
                    wait_for_autodeploy_completion(
                        lambda: candidate,
                        expected_workflow_id=88,
                        expected_run_id=5678,
                        expected_attempt=3,
                        expected_target_sha=self.SHA,
                        timeout_seconds=0.01,
                        poll_interval_seconds=0.001,
                    )

        failed = copy.deepcopy(completed)
        failed["conclusion"] = "failure"
        with self.assertRaises(ProvenanceError):
            wait_for_autodeploy_completion(
                lambda: failed,
                expected_workflow_id=88,
                expected_run_id=5678,
                expected_attempt=3,
                expected_target_sha=self.SHA,
                timeout_seconds=0.01,
                poll_interval_seconds=0.001,
            )

    def test_autodeploy_completion_wait_times_out_on_pending_attempt(self) -> None:
        _, pending, _ = self._autodeploy_payload()
        pending["status"] = "in_progress"
        pending["conclusion"] = None
        with patch(
            "tools.platform_deploy_baseline.time.monotonic",
            side_effect=(10.0, 11.0),
        ):
            with self.assertRaisesRegex(ProvenanceError, "timed out"):
                wait_for_autodeploy_completion(
                    lambda: pending,
                    expected_workflow_id=88,
                    expected_run_id=5678,
                    expected_attempt=3,
                    expected_target_sha=self.SHA,
                    timeout_seconds=0.5,
                    poll_interval_seconds=0.1,
                )

    def test_new_baseline_inline_imports_resolve_and_match_helper_signatures(self) -> None:
        module_by_name = {
            "tools.platform_deploy_baseline": importlib.import_module(
                "tools.platform_deploy_baseline"
            ),
            "tools.platform_workflow_provenance": importlib.import_module(
                "tools.platform_workflow_provenance"
            ),
        }
        workflow_steps = (
            (
                WORKFLOW_DIR / "platform-production-deploy.yml",
                "Authenticate automatic reconciliation caller",
            ),
            (
                WORKFLOW_DIR / "platform-security.yml",
                "Validate exact current target and correlated source runs",
            ),
        )
        imports: dict[str, object] = {}
        call_nodes: list[ast.Call] = []
        for workflow_path, step_name in workflow_steps:
            document = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
            steps = [
                step
                for job in document["jobs"].values()
                for step in job.get("steps", [])
                if isinstance(step, dict) and step.get("name") == step_name
            ]
            self.assertEqual(len(steps), 1, f"expected one step {step_name!r}")
            script = steps[0].get("run")
            self.assertIsInstance(script, str)
            heredocs = re.findall(
                r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
                script,
                flags=re.MULTILINE | re.DOTALL,
            )
            self.assertTrue(heredocs, f"no Python heredoc in {step_name!r}")
            trees = [ast.parse(textwrap.dedent(block)) for block in heredocs]
            for tree in trees:
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module in module_by_name:
                        module = module_by_name[node.module]
                        for alias in node.names:
                            with self.subTest(step=step_name, symbol=alias.name):
                                self.assertTrue(hasattr(module, alias.name))
                            imports[alias.asname or alias.name] = getattr(module, alias.name)
                    elif isinstance(node, ast.Call):
                        call_nodes.append(node)

        runtime_proof_tree = ast.parse(
            (TOOLS / "platform_baseline_runtime_proof.py").read_text(encoding="utf-8")
        )
        runtime_imports = []
        for node in ast.walk(runtime_proof_tree):
            if isinstance(node, ast.ImportFrom) and node.module in module_by_name:
                module = module_by_name[node.module]
                for alias in node.names:
                    with self.subTest(runtime_proof_import=alias.name):
                        self.assertTrue(hasattr(module, alias.name))
                runtime_imports.append(node)
        self.assertTrue(runtime_imports)
        namespace: dict[str, object] = {}
        exec(
            compile(
                ast.Module(body=runtime_imports, type_ignores=[]),
                "baseline-runtime-imports",
                "exec",
            ),
            namespace,
        )
        self.assertIs(
            namespace["BASELINE_RUNTIME_STATUS_CONTEXT"],
            module_by_name["tools.platform_deploy_baseline"].BASELINE_RUNTIME_STATUS_CONTEXT,
        )

        self.assertIn("wait_for_autodeploy_completion", imports)
        for node in call_nodes:
            if isinstance(node.func, ast.Name) and node.func.id in imports:
                helper = imports[node.func.id]
                if not callable(helper) or not inspect.isfunction(helper):
                    continue
                self.assertFalse(any(keyword.arg is None for keyword in node.keywords))
                inspect.signature(helper).bind(
                    *([object()] * len(node.args)),
                    **{keyword.arg: object() for keyword in node.keywords},
                )

    def test_baseline_source_conditional_runtime_jobs_match_one_closed_route(self) -> None:
        workflow = yaml.safe_load(
            (WORKFLOW_DIR / "platform-security.yml").read_text(encoding="utf-8")
        )
        guard = workflow["jobs"]["baseline-runtime-guard"]
        steps = [
            step for step in guard.get("steps", [])
            if isinstance(step, dict)
            and step.get("name") == "Validate exact current target and correlated source runs"
        ]
        self.assertEqual(len(steps), 1)
        script = steps[0].get("run")
        self.assertIsInstance(script, str)
        heredocs = re.findall(
            r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
            script,
            flags=re.MULTILINE | re.DOTALL,
        )
        tree = ast.parse(textwrap.dedent(heredocs[-1]))
        validator_node = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "validate_source_security_jobs"
        )
        module = ast.Module(
            body=[
                ast.Import(names=[ast.alias(name="sys")]),
                validator_node,
            ],
            type_ignores=[],
        )
        namespace: dict[str, object] = {}
        exec(compile(ast.fix_missing_locations(module), "baseline-source-jobs", "exec"), namespace)
        validate = namespace["validate_source_security_jobs"]

        def rows(
            runtime_conclusion: str,
            *,
            fixture_conclusion: str | None = None,
            trusted_conclusion: str | None = None,
        ) -> list[dict[str, object]]:
            required = (
                "CI route classifier", "status-start", "Exact-source host-tools pin preflight",
                "Backend DB-free contours", "Backend PostgreSQL and Redis integration",
                "Backend privileged ephemeral contour (recovery-first)",
                "Backend privileged ephemeral contour (recovery-second)",
                "Backend privileged ephemeral contour (rollback-restore)",
                "Backend privileged ephemeral contour (remaining)", "Backend aggregate", "Python quality",
                "Security gates", "web-quality", "Web hermetic", "Documentation consistency",
                "Migration scenarios", "Verification contract", "status-final",
                "Web hermetic build", "Web hermetic core",
                "Web hermetic smoke (desktop-mobile)", "Web hermetic smoke (wide-tablet)",
            )
            result = [
                {"name": name, "status": "completed", "conclusion": "success"}
                for name in required
            ]
            result.extend(
                {"name": name, "status": "completed", "conclusion": "skipped"}
                for name in RECOVERY_SKIPPED_SECURITY_JOBS
            )
            runtime_conclusions = {
                "Conditional release runtime fixture": fixture_conclusion or runtime_conclusion,
                "Trusted dev immutable release runtime": trusted_conclusion or runtime_conclusion,
            }
            result.extend(
                {"name": name, "status": "completed", "conclusion": conclusion}
                for name, conclusion in runtime_conclusions.items()
            )
            return result

        validate(rows("success"))
        validate(rows("skipped"))
        validate(rows("success", trusted_conclusion="skipped"))
        for fixture_conclusion, trusted_conclusion in (
            ("skipped", "success"),
            ("success", "failure"),
            ("success", "cancelled"),
            ("failure", "skipped"),
        ):
            with self.subTest(
                fixture_conclusion=fixture_conclusion,
                trusted_conclusion=trusted_conclusion,
            ), self.assertRaises(SystemExit):
                validate(rows(
                    "success",
                    fixture_conclusion=fixture_conclusion,
                    trusted_conclusion=trusted_conclusion,
                ))
        missing_runtime = rows("success")
        missing_runtime = [
            item for item in missing_runtime
            if item["name"] != "Trusted dev immutable release runtime"
        ]
        with self.assertRaises(SystemExit):
            validate(missing_runtime)
        collapsed_source_matrix = rows("success")
        collapsed_source_matrix = [
            item for item in collapsed_source_matrix
            if item["name"] not in {
                "Backend privileged ephemeral contour (recovery-first)",
                "Backend privileged ephemeral contour (recovery-second)",
                "Backend privileged ephemeral contour (rollback-restore)",
                "Backend privileged ephemeral contour (remaining)",
            }
        ]
        collapsed_source_matrix.append(
            {
                "name": "Backend privileged ephemeral contour (${{ matrix.shard }})",
                "status": "completed",
                "conclusion": "success",
            }
        )
        with self.assertRaises(SystemExit):
            validate(collapsed_source_matrix)

        proof_workflow = yaml.safe_load(
            (WORKFLOW_DIR / "platform-security.yml").read_text(encoding="utf-8")
        )
        for job_id in (
            "backend-static",
            "backend-integration",
            "backend-privileged",
            "backend",
            "python-quality",
            "security",
            "web-quality",
            "web-hermetic",
            "docs",
            "migration",
            "verification-contract",
        ):
            condition = proof_workflow["jobs"][job_id]["if"]
            with self.subTest(baseline_proof_skips=job_id):
                self.assertIn("inputs.proof_mode != 'baseline-runtime'", condition)
        self.assertIn(
            "inputs.proof_mode == 'baseline-runtime'",
            proof_workflow["jobs"]["release-runtime"]["if"],
        )
        self.assertIn(
            "inputs.proof_mode == 'baseline-runtime'",
            proof_workflow["jobs"]["release-runtime-real"]["if"],
        )

        finalizer = proof_workflow["jobs"]["status-final"]
        finalizer_steps = [
            step for step in finalizer["steps"]
            if isinstance(step, dict)
            and step.get("name") == "Report platform security build result"
        ]
        self.assertEqual(len(finalizer_steps), 1)
        finalizer_blocks = re.findall(
            r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
            finalizer_steps[0]["run"],
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertTrue(finalizer_blocks)
        expected_gates = [
            "backend", "python-quality", "security", "migration", "docs",
            "web-quality", "web-hermetic", "verification-contract",
        ]

        def finalizer_result(*, guard: str, runtime: str, real_runtime: str) -> tuple[str, dict[str, object]]:
            with tempfile.TemporaryDirectory() as temporary:
                summary_path = Path(temporary) / "summary.json"
                environment = os.environ.copy()
                environment.update(
                    {
                        "SUMMARY_PATH": str(summary_path),
                        "EVENT_NAME": "workflow_dispatch",
                        "ROUTE_CLASS": "full",
                        "ROUTE_EVENT": "workflow_dispatch",
                        "PROOF_MODE": "baseline-runtime",
                        "BASELINE_GUARD_RESULT": guard,
                        "CLASSIFIER_RESULT": "success",
                        "HOST_TOOLS_PIN_PREFLIGHT_RESULT": "success",
                        "TARGET_SHA_INPUT": self.SHA,
                        "TESTED_SHA": self.SHA,
                        "ROUTE_RUNTIME_SENSITIVE": "true",
                        "ROUTE_TARGET_SHA": self.SHA,
                        "ROUTE_DIGEST": "a" * 64,
                        "ROUTE_REASON": "baseline runtime proof test",
                        "ROUTE_DEPLOYABLE": "false",
                        "ROUTE_FALLBACK": "true",
                        "EXPECTED_GATES": json.dumps(expected_gates),
                        "STATUS_START_RESULT": "success",
                        "BACKEND_RESULT": "skipped",
                        "PYTHON_QUALITY_RESULT": "skipped",
                        "SECURITY_RESULT": "skipped",
                        "WEB_QUALITY_RESULT": "skipped",
                        "WEB_HERMETIC_RESULT": "skipped",
                        "DOCS_RESULT": "skipped",
                        "MIGRATION_RESULT": "skipped",
                        "VERIFICATION_CONTRACT_RESULT": "skipped",
                        "RELEASE_RUNTIME_RESULT": runtime,
                        "RELEASE_RUNTIME_REAL_RESULT": real_runtime,
                        "WORKFLOW_REF": "refs/heads/dev",
                        "REPOSITORY": "StrayForest/old_sparky",
                        "SOURCE_SECURITY_RUN_ID": "567",
                        "SOURCE_SECURITY_RUN_ATTEMPT": "1",
                    }
                )
                result = subprocess.run(
                    [sys.executable, "-c", textwrap.dedent(finalizer_blocks[0])],
                    check=False,
                    capture_output=True,
                    text=True,
                    env=environment,
                    timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip(), json.loads(summary_path.read_text(encoding="utf-8"))

        passed, summary = finalizer_result(guard="success", runtime="success", real_runtime="success")
        self.assertEqual(passed, "true")
        self.assertEqual(summary["reused_source_security"]["run_id"], "567")
        self.assertTrue(summary["reused_source_security"]["validated_by_baseline_guard"])
        self.assertEqual(summary["reused_source_security"]["gates"], expected_gates)
        self.assertEqual(summary["expected_gates"], expected_gates)
        self.assertEqual(summary["gate_results"]["backend"], "skipped")
        for guard, runtime, real_runtime in (
            ("failure", "success", "success"),
            ("success", "skipped", "success"),
            ("success", "success", "skipped"),
        ):
            with self.subTest(guard=guard, runtime=runtime, real_runtime=real_runtime):
                rejected, _ = finalizer_result(
                    guard=guard, runtime=runtime, real_runtime=real_runtime
                )
                self.assertEqual(rejected, "false")

        # Exercise the exact nested baseline-proof job/step selection against
        # the producer's three-job AutoDeploy graph. The final POST belongs to
        # dispatch-production, not the earlier preparation job named
        # "dispatch".
        autodeploy_source = yaml.safe_load(
            (WORKFLOW_DIR / "platform-production-autodeploy.yml").read_text(
                encoding="utf-8"
            )
        )
        producer_job = autodeploy_source["jobs"]["dispatch-production"]
        expected_job_name = "Revalidate exact source and dispatch normal production child"
        self.assertEqual(producer_job["name"], expected_job_name)
        self.assertEqual(
            set(producer_job["needs"]),
            {"dispatch", "backup-proof", "host-readiness"},
        )
        producer_dispatch_steps = [
            step for step in producer_job["steps"]
            if isinstance(step, dict)
            and step.get("name") == AUTODEPLOY_DISPATCH_STEP_NAME
        ]
        self.assertEqual(len(producer_dispatch_steps), 1)
        producer_step = producer_dispatch_steps[0]
        self.assertIn("actions/workflows/platform-production-deploy.yml/dispatches", producer_step["run"])
        self.assertIn('"classifier_run_id": sys.argv[1]', producer_step["run"])
        self.assertIn('"autodeploy_run_id": sys.argv[4]', producer_step["run"])
        self.assertIn('"autodeploy_run_attempt": sys.argv[5]', producer_step["run"])

        auth_script = steps[0].get("run")
        auth_heredocs = re.findall(
            r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
            auth_script,
            flags=re.MULTILINE | re.DOTALL,
        )
        auth_source = textwrap.dedent(auth_heredocs[-1])
        start = auth_source.index('auto_jobs = jobs("autodeploy-jobs.json")')
        end = auth_source.index('source_jobs = jobs("security-jobs.json")', start)
        selection_source = auth_source[start:end]
        selection_source = selection_source.replace(
            'auto_jobs = jobs("autodeploy-jobs.json")\n', "", 1
        )
        selection_namespace: dict[str, object] = {}
        exec(
            "def validate_autodeploy_final_dispatch(auto_jobs):\n"
            + textwrap.indent(selection_source, "    ")
            + "    return auto_dispatch\n",
            selection_namespace,
        )
        validate_auto_dispatch = selection_namespace["validate_autodeploy_final_dispatch"]

        def api_job(
            job_id: int,
            name: str,
            step_names: tuple[str, ...],
            *,
            status: str = "completed",
            conclusion: str = "success",
        ) -> dict[str, object]:
            return {
                "id": job_id,
                "run_id": 39166084690,
                "run_attempt": 1,
                "head_sha": "1da23ad07f8f5cfc626b168d07f6d560944e6846",
                "name": name,
                "status": status,
                "conclusion": conclusion,
                "steps": [
                    {"name": step_name, "status": "completed", "conclusion": "success"}
                    for step_name in step_names
                ],
            }

        actual_shape = [
            # Safe row identity projection from the correlated AutoDeploy
            # run; the shape and row ordering include common preparation,
            # parallel backup proof, host readiness, and the final POST job.
            api_job(117789198283, "dispatch", ("Auto-deploy preflight summary",)),
            api_job(117789198284, "Verify exact source-bound restore-verified backup", ("Verify exact source-bound restore-verified backup",)),
            api_job(117789835258, "Wait for exact host-tools generation readiness", ("Verify exact installed generation with shared read-only verifier",)),
            api_job(
                117790141063,
                producer_job["name"],
                ("Revalidate exact successful source-bound backup", AUTODEPLOY_DISPATCH_STEP_NAME),
            ),
        ]
        selected = validate_auto_dispatch(actual_shape)
        self.assertEqual(len(selected), 1)
        self.assertEqual(selected[0]["name"], producer_job["name"])

        rejected_shapes = [
            actual_shape[:1],  # the historical preflight-only selector shape
            [*actual_shape, copy.deepcopy(actual_shape[3])],
            [*actual_shape[:3], api_job(117790141063, "unexpected final job", (AUTODEPLOY_DISPATCH_STEP_NAME,))],
            [*actual_shape[:3], api_job(117790141063, producer_job["name"], (AUTODEPLOY_DISPATCH_STEP_NAME,), conclusion="failure")],
            [*actual_shape[:3], api_job(117790141063, producer_job["name"], (AUTODEPLOY_DISPATCH_STEP_NAME,), status="in_progress", conclusion="success")],
            [*actual_shape[:3], api_job(117790141063, producer_job["name"], ("Revalidate exact successful source-bound backup",))],
            [*actual_shape[:3], api_job(117790141063, producer_job["name"], (AUTODEPLOY_DISPATCH_STEP_NAME, AUTODEPLOY_DISPATCH_STEP_NAME))],
            [*actual_shape[:3], api_job(117790141063, producer_job["name"], (AUTODEPLOY_DISPATCH_STEP_NAME,), status="completed", conclusion="skipped")],
        ]
        failed_step_shapes = []
        for step_status, step_conclusion in (
            ("completed", "failure"),
            ("completed", "skipped"),
            ("in_progress", None),
        ):
            candidate = copy.deepcopy(actual_shape)
            candidate[3]["steps"][1].update(
                {"status": step_status, "conclusion": step_conclusion}
            )
            failed_step_shapes.append(candidate)
        for candidate in failed_step_shapes:
            rejected_shapes.append(candidate)
        for rejected in rejected_shapes:
            with self.subTest(auto_deploy_jobs=rejected), self.assertRaises(SystemExit):
                validate_auto_dispatch(rejected)

        # Execute both producer payload builders with the safe correlated IDs
        # used by the exact-proof validator fixture, then feed the emitted
        # baseline proof correlation through the real validator.
        auto_payload_blocks = re.findall(
            r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
            producer_step["run"],
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertEqual(len(auto_payload_blocks), 1)
        auto_payload_result = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(auto_payload_blocks[0]), "567", "1", "baseline-reconcile", "678", "1", "false"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(auto_payload_result.returncode, 0, auto_payload_result.stderr)
        auto_payload = json.loads(auto_payload_result.stdout)
        self.assertEqual(auto_payload["ref"], "dev")
        self.assertEqual(
            auto_payload["inputs"],
            {
                "mode": "baseline-reconcile",
                "runtime_profile": "authenticated-read-admission-24x8",
                "web_compression": "enabled",
                "classifier_run_id": "567",
                "classifier_run_attempt": "1",
                "autodeploy_run_id": "678",
                "autodeploy_run_attempt": "1",
                "no_backup_noop_only": "false",
            },
        )

        deploy_workflow = yaml.safe_load(
            (WORKFLOW_DIR / "platform-production-deploy.yml").read_text(
                encoding="utf-8"
            )
        )
        proof_producer = deploy_workflow["jobs"]["dispatch-baseline-runtime"]
        proof_steps = [
            step for step in proof_producer["steps"]
            if isinstance(step, dict)
            and step.get("name") == "Dispatch exact-target baseline runtime proof"
        ]
        self.assertEqual(len(proof_steps), 1)
        proof_step = proof_steps[0]
        self.assertIn("actions/workflows/platform-security.yml/dispatches", proof_step["run"])
        self.assertEqual(proof_producer["env"]["SOURCE_SECURITY_RUN_ID"], "${{ inputs.classifier_run_id }}")
        self.assertEqual(proof_producer["env"]["AUTODEPLOY_RUN_ID"], "${{ inputs.autodeploy_run_id }}")
        proof_payload_blocks = re.findall(
            r"<<['\"]PY['\"]\s*\n(.*?)^\s*PY\s*$",
            proof_step["run"],
            flags=re.MULTILINE | re.DOTALL,
        )
        self.assertEqual(len(proof_payload_blocks), 1)
        with tempfile.TemporaryDirectory() as temporary:
            output_path = Path(temporary) / "baseline-runtime-dispatch.json"
            payload_env = os.environ.copy()
            payload_env.update(
                {
                    "TARGET_SHA": self.SHA,
                    "SOURCE_SECURITY_RUN_ID": auto_payload["inputs"]["classifier_run_id"],
                    "SOURCE_SECURITY_RUN_ATTEMPT": auto_payload["inputs"]["classifier_run_attempt"],
                    "AUTODEPLOY_RUN_ID": auto_payload["inputs"]["autodeploy_run_id"],
                    "AUTODEPLOY_RUN_ATTEMPT": auto_payload["inputs"]["autodeploy_run_attempt"],
                    "GITHUB_RUN_ID": "789",
                    "GITHUB_RUN_ATTEMPT": "3",
                }
            )
            proof_payload_result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    textwrap.dedent(proof_payload_blocks[0]),
                    str(output_path),
                ],
                check=False,
                capture_output=True,
                text=True,
                env=payload_env,
                timeout=5,
            )
            self.assertEqual(proof_payload_result.returncode, 0, proof_payload_result.stderr)
            self.assertEqual(output_path.stat().st_mode & 0o777, 0o600)
            proof_payload = json.loads(output_path.read_text(encoding="ascii"))
        security_workflow = yaml.safe_load(
            (WORKFLOW_DIR / "platform-security.yml").read_text(encoding="utf-8")
        )
        workflow_triggers = security_workflow.get("on", security_workflow.get(True))
        self.assertIsInstance(workflow_triggers, dict)
        declared_inputs = workflow_triggers["workflow_dispatch"]["inputs"]
        self.assertTrue(set(proof_payload["inputs"]) <= set(declared_inputs))
        self.assertEqual(proof_payload["ref"], "dev")
        self.assertEqual(
            proof_payload["inputs"],
            {
                "proof_mode": "baseline-runtime",
                "target_sha": self.SHA,
                "source_security_run_id": "567",
                "source_security_run_attempt": "1",
                "autodeploy_run_id": "678",
                "autodeploy_run_attempt": "1",
                "production_deploy_run_id": "789",
                "production_deploy_run_attempt": "3",
            },
        )
        baseline_payload = self._baseline_runtime_payload()
        self.assertEqual(
            proof_payload["inputs"]["source_security_run_id"],
            str(baseline_payload[5]["source_security_run_id"]),
        )
        self.assertEqual(
            proof_payload["inputs"]["autodeploy_run_id"],
            str(baseline_payload[5]["autodeploy_run_id"]),
        )
        self.assertEqual(
            self._validate_baseline_runtime_payload(baseline_payload)["target_sha"],
            proof_payload["inputs"]["target_sha"],
        )

        # Run the complete inline guard step, including every strict API fetch,
        # against a closed fake API. This makes the cross-run/attempt/status
        # plumbing executable and ensures the final-job selector is tested in
        # the same context as its surrounding source-authentication checks.
        fixture_dir = Path(tempfile.mkdtemp())
        try:
            fake_bin = fixture_dir / "bin"
            fake_bin.mkdir()
            runner_temp = fixture_dir / "runner"
            runner_temp.mkdir()
            api_dir = fixture_dir / "api"
            api_dir.mkdir()
            fake_curl = fake_bin / "curl"
            fake_curl.write_text(
                textwrap.dedent(
                    """\
                    #!/usr/bin/python3
                    import json
                    import os
                    from pathlib import Path
                    import sys

                    args = sys.argv[1:]
                    if "--request" in args:
                        raise SystemExit("unexpected write request")
                    url = next((arg for arg in args if arg.startswith("https://")), None)
                    if url is None or "--output" not in args:
                        raise SystemExit("unexpected fake API invocation")
                    headers = [args[i + 1] for i, value in enumerate(args[:-1]) if value == "--header"]
                    required = {
                        "Authorization: Bearer fixture-token",
                        "Accept: application/vnd.github+json",
                        "X-GitHub-Api-Version: 2022-11-28",
                    }
                    if set(headers) != required:
                        raise SystemExit("baseline guard API headers differ from the fixture contract")
                    mapping = json.loads(Path(os.environ["API_FIXTURE_MAP"]).read_text())
                    source = mapping.get(url)
                    if source is None:
                        raise SystemExit("unexpected baseline guard API endpoint")
                    output = Path(args[args.index("--output") + 1])
                    output.write_bytes(Path(source).read_bytes())
                    with Path(os.environ["API_REQUEST_LOG"]).open("a", encoding="utf-8") as stream:
                        stream.write(url + "\\n")
                    """
                ),
                encoding="utf-8",
            )
            fake_curl.chmod(0o755)

            expected_parent_title = (
                f"Platform production deploy mode=baseline-reconcile target={self.SHA} "
                "source=567.1 auto=678.1"
            )
            api_base = "https://api.github.com/repos/StrayForest/old_sparky"
            fixtures: dict[str, object] = {
                f"{api_base}/branches/dev": {
                    "name": "dev",
                    "commit": {"sha": self.SHA},
                },
                f"{api_base}/actions/workflows/platform-security.yml": {
                    "id": 77,
                    "path": ".github/workflows/platform-security.yml",
                    "name": "Platform security and build",
                },
                f"{api_base}/actions/workflows/platform-production-autodeploy.yml": {
                    "id": 88,
                    "path": ".github/workflows/platform-production-autodeploy.yml",
                    "name": "Platform production auto-deploy",
                },
                f"{api_base}/actions/workflows/platform-production-deploy.yml": {
                    "id": 99,
                    "path": ".github/workflows/platform-production-deploy.yml",
                    "name": "Platform production deploy",
                },
                f"{api_base}/actions/runs/567": {
                    "id": 567,
                    "workflow_id": 77,
                    "run_attempt": 1,
                    "event": "push",
                    "head_branch": "dev",
                    "head_sha": self.SHA,
                    "path": ".github/workflows/platform-security.yml",
                    "status": "completed",
                    "conclusion": "success",
                    "repository": {"full_name": "StrayForest/old_sparky"},
                },
                f"{api_base}/actions/runs/678": {
                    "id": 678,
                    "workflow_id": 88,
                    "run_attempt": 1,
                    "event": "workflow_run",
                    "head_branch": "dev",
                    "head_sha": self.SHA,
                    "path": ".github/workflows/platform-production-autodeploy.yml",
                    "status": "completed",
                    "conclusion": "success",
                    "repository": {"full_name": "StrayForest/old_sparky"},
                },
                f"{api_base}/actions/runs/789": {
                    "id": 789,
                    "workflow_id": 99,
                    "run_attempt": 3,
                    "event": "workflow_dispatch",
                    "head_branch": "dev",
                    "head_sha": self.SHA,
                    "path": ".github/workflows/platform-production-deploy.yml",
                    "name": expected_parent_title,
                    "display_title": expected_parent_title,
                    "status": "in_progress",
                    "conclusion": None,
                    "actor": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
                    "repository": {"full_name": "StrayForest/old_sparky"},
                },
                f"{api_base}/actions/runs/789/attempts/3/jobs?per_page=100": {
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 7001,
                            "run_id": 789,
                            "run_attempt": 3,
                            "head_sha": self.SHA,
                            "name": "Dispatch exact-target baseline runtime proof",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{
                                "name": "Dispatch exact-target baseline runtime proof",
                                "number": 2,
                                "status": "completed",
                                "conclusion": "success",
                            }],
                        }
                    ],
                },
                f"{api_base}/actions/runs/567/attempts/1/jobs?per_page=100": {
                    "total_count": 26,
                    "jobs": [
                        {"name": name, "status": "completed", "conclusion": "success"}
                        for name in sorted(RECOVERY_REQUIRED_SECURITY_JOBS)
                    ] + [
                        {"name": name, "status": "completed", "conclusion": "skipped"}
                        for name in sorted(RECOVERY_SKIPPED_SECURITY_JOBS)
                    ],
                },
                f"{api_base}/actions/runs/678/attempts/1/jobs?per_page=100": {
                    "total_count": 3,
                    "jobs": [
                        {
                            "id": 7101,
                            "run_id": 678,
                            "run_attempt": 1,
                            "head_sha": self.SHA,
                            "name": "dispatch",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{
                                "name": "Verify exact source-bound restore-verified backup",
                                "status": "completed",
                                "conclusion": "success",
                            }],
                        },
                        {
                            "id": 7102,
                            "run_id": 678,
                            "run_attempt": 1,
                            "head_sha": self.SHA,
                            "name": "Wait for exact host-tools generation readiness",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [{
                                "name": "Verify exact installed generation with shared read-only verifier",
                                "status": "completed",
                                "conclusion": "success",
                            }],
                        },
                        {
                            "id": 7103,
                            "run_id": 678,
                            "run_attempt": 1,
                            "head_sha": self.SHA,
                            "name": expected_job_name,
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [
                                {
                                    "name": "Revalidate exact successful source-bound backup",
                                    "status": "completed",
                                    "conclusion": "success",
                                },
                                {
                                    "name": AUTODEPLOY_DISPATCH_STEP_NAME,
                                    "status": "completed",
                                    "conclusion": "success",
                                },
                            ],
                        },
                    ],
                },
                f"{api_base}/commits/{self.SHA}/statuses?per_page=100&page=1": [
                    {
                        "id": 7201,
                        "context": "platform-security-build",
                        "state": "success",
                        "description": "Platform security and build passed",
                        "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/567/attempts/1",
                        "created_at": "2026-10-01T12:00:00Z",
                        "updated_at": "2026-10-01T12:00:00Z",
                        "creator": {
                            "login": "github-actions[bot]",
                            "type": "Bot",
                            "id": 41898282,
                        },
                    }
                ],
            }
            fixture_map: dict[str, str] = {}
            for index, (url, value) in enumerate(fixtures.items()):
                response_path = api_dir / f"response-{index}.json"
                response_path.write_text(json.dumps(value), encoding="utf-8")
                fixture_map[url] = str(response_path)
            fixture_map_path = fixture_dir / "api-map.json"
            fixture_map_path.write_text(json.dumps(fixture_map), encoding="utf-8")
            request_log = fixture_dir / "requests.txt"
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GITHUB_SERVER_URL": "https://github.com",
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REF": "refs/heads/dev",
                    "GITHUB_SHA": self.SHA,
                    "GH_TOKEN": "fixture-token",
                    "TARGET_SHA": self.SHA,
                    "SOURCE_SECURITY_RUN_ID": "567",
                    "SOURCE_SECURITY_RUN_ATTEMPT": "1",
                    "AUTODEPLOY_RUN_ID": "678",
                    "AUTODEPLOY_RUN_ATTEMPT": "1",
                    "PRODUCTION_DEPLOY_RUN_ID": "789",
                    "PRODUCTION_DEPLOY_RUN_ATTEMPT": "3",
                    "PROOF_RUN_ID": "9876",
                    "PROOF_RUN_ATTEMPT": "1",
                    "API_FIXTURE_MAP": str(fixture_map_path),
                    "API_REQUEST_LOG": str(request_log),
                }
            )
            environment.pop("BASH_ENV", None)
            environment.pop("ENV", None)
            inline_result = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", auth_script],
                check=False,
                capture_output=True,
                text=True,
                env=environment,
                timeout=10,
            )
            self.assertEqual(inline_result.returncode, 0, inline_result.stderr)
            self.assertIn(
                "Authenticated exact current dev target and correlated source, auto-deploy, and parent dispatch attempts.",
                inline_result.stdout,
            )
            self.assertEqual(
                set(request_log.read_text(encoding="utf-8").splitlines()),
                set(fixtures),
            )
        finally:
            import shutil

            shutil.rmtree(fixture_dir)
        duplicate = rows("skipped")
        duplicate.append(dict(next(item for item in duplicate if item["name"] == "Conditional release runtime fixture")))
        with self.assertRaises(SystemExit):
            validate(duplicate)

    def test_autodeploy_dispatch_requires_exact_run_job_and_step_success(self) -> None:
        for field, value in (
            ("path", ".github/workflows/other.yml"),
            ("name", "Other workflow"),
        ):
            workflow, run, jobs = self._autodeploy_payload()
            workflow[field] = value
            with self.subTest(field=field):
                with self.assertRaises(ProvenanceError):
                    validate_autodeploy_dispatch(
                        workflow,
                        run,
                        jobs,
                        expected_run_id=5678,
                        expected_attempt=3,
                        expected_target_sha=self.SHA,
                    )

        for field, value in (
            ("id", 5679),
            ("run_attempt", 2),
            ("event", "workflow_dispatch"),
            ("head_branch", "feature/test"),
            ("head_sha", "b" * 40),
            ("path", f"{AUTODEPLOY_WORKFLOW_PATH}@refs/heads/dev"),
            ("status", "in_progress"),
            ("conclusion", "failure"),
        ):
            workflow, run, jobs = self._autodeploy_payload()
            run[field] = value
            with self.subTest(run_field=field):
                with self.assertRaises(ProvenanceError):
                    validate_autodeploy_dispatch(
                        workflow,
                        run,
                        jobs,
                        expected_run_id=5678,
                        expected_attempt=3,
                        expected_target_sha=self.SHA,
                    )

        workflow, run, jobs = self._autodeploy_payload()
        dispatch_job = jobs[3]
        for candidate_jobs in (
            [],
            jobs + [{**dispatch_job, "id": 9904}],
            [*jobs[:3], {**dispatch_job, "conclusion": "failure"}],
            [*jobs[:3], {**dispatch_job, "steps": []}],
            [
                *jobs[:3],
                {
                    **dispatch_job,
                    "steps": dispatch_job["steps"]
                    + [dict(dispatch_job["steps"][1], number=3)],
                },
            ],
            [
                *jobs[:3],
                {
                    **dispatch_job,
                    "steps": [
                        dispatch_job["steps"][0],
                        {**dispatch_job["steps"][1], "conclusion": "failure"},
                    ],
                },
            ],
            [
                {
                    **jobs[0],
                    "steps": [
                        *jobs[0]["steps"],
                        {
                            "name": AUTODEPLOY_DISPATCH_STEP_NAME,
                            "status": "completed",
                            "conclusion": "success",
                        },
                    ],
                },
                jobs[1],
                jobs[2],
                {**dispatch_job, "steps": []},
            ],
            [
                *jobs[:3],
                {
                    **dispatch_job,
                    "name": "unexpected job containing dispatch step",
                },
            ],
        ):
            with self.subTest(jobs=candidate_jobs):
                with self.assertRaises(ProvenanceError):
                    validate_autodeploy_dispatch(
                        workflow,
                        run,
                        candidate_jobs,
                        expected_run_id=5678,
                        expected_attempt=3,
                        expected_target_sha=self.SHA,
                    )

    def test_active_baseline_accepts_old_exact_deployment_proof(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        result = validate_active_baseline(
            self._baseline(),
            workflow,
            run,
            jobs,
            statuses,
            expected_target_sha=self.SHA,
            current_dev_sha=self.SHA,
            first_parent_shas=[self.SHA],
            statuses_complete=True,
            jobs_complete=True,
            now=datetime(2026, 10, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(
            result["deployment_attempt_url"],
            "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
        )

    def test_active_baseline_accepts_root_slug_bound_legacy_attempt_one_url(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        run["run_attempt"] = 1
        statuses[0]["target_url"] = run["html_url"]
        baseline = self._baseline()
        baseline["release_slug"] = "gha-1234-1-20260920T123932Z"

        result = validate_active_baseline(
            baseline,
            workflow,
            run,
            jobs,
            statuses,
            expected_target_sha=self.SHA,
            current_dev_sha=self.SHA,
            first_parent_shas=[self.SHA],
            statuses_complete=True,
            jobs_complete=True,
            latest_run=run,
            now=datetime(2026, 10, 20, tzinfo=timezone.utc),
        )

        self.assertEqual(
            result["deployment_attempt_url"],
            "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/1",
        )
        self.assertEqual(
            statuses[0]["target_url"],
            "https://github.com/StrayForest/old_sparky/actions/runs/1234",
        )

    def test_active_baseline_legacy_url_rejects_run_level_rerun(self) -> None:
        workflow, attempt_one, jobs, statuses = self._payload()
        attempt_one["run_attempt"] = 1
        statuses[0]["target_url"] = attempt_one["html_url"]
        baseline = self._baseline()
        baseline["release_slug"] = "gha-1234-1-20260920T123932Z"
        latest_run = {**attempt_one, "run_attempt": 2}

        with self.assertRaises(ProvenanceError):
            validate_active_baseline(
                baseline,
                workflow,
                attempt_one,
                jobs,
                statuses,
                expected_target_sha=self.SHA,
                current_dev_sha=self.SHA,
                first_parent_shas=[self.SHA],
                statuses_complete=True,
                jobs_complete=True,
                latest_run=latest_run,
                now=datetime(2026, 10, 20, tzinfo=timezone.utc),
            )

    def test_active_baseline_legacy_url_rejects_attempt_two_and_identity_mismatch(self) -> None:
        common = {
            "expected_target_sha": self.SHA,
            "current_dev_sha": self.SHA,
            "first_parent_shas": [self.SHA],
            "statuses_complete": True,
            "jobs_complete": True,
        }
        cases = []

        workflow, run, jobs, statuses = self._payload()
        run["run_attempt"] = 2
        statuses[0]["target_url"] = run["html_url"]
        baseline = self._baseline()
        baseline["release_slug"] = "gha-1234-1-20260920T123932Z"
        cases.append((workflow, run, jobs, statuses, baseline))

        workflow, run, jobs, statuses = self._payload()
        run["run_attempt"] = 1
        statuses[0]["target_url"] = run["html_url"]
        baseline = self._baseline()
        baseline["release_slug"] = "gha-9999-1-20260920T123932Z"
        cases.append((workflow, run, jobs, statuses, baseline))

        workflow, run, jobs, statuses = self._payload()
        run["run_attempt"] = 1
        statuses[0]["target_url"] = "https://github.com/StrayForest/old_sparky/actions/runs/9999"
        baseline = self._baseline()
        baseline["release_slug"] = "gha-9999-1-20260920T123932Z"
        cases.append((workflow, run, jobs, statuses, baseline))

        for workflow, run, jobs, statuses, baseline in cases:
            with self.subTest(attempt=run["run_attempt"], slug=baseline["release_slug"]):
                with self.assertRaises(ProvenanceError):
                    validate_active_baseline(
                        baseline,
                        workflow,
                        run,
                        jobs,
                        statuses,
                        **common,
                    )

    def test_legacy_status_identity_is_closed_and_exact_attempt_urls_stay_strict(self) -> None:
        self.assertEqual(
            active_deployment_status_identity(
                "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
                "gha-35511236041-1-20260920T123932Z",
            ),
            (1234, 2, False),
        )
        for target_url, release_slug in (
            (
                "https://github.com/StrayForest/old_sparky/actions/runs/1234?extra=1",
                "gha-1234-1-20260920T123932Z",
            ),
            (
                "https://github.com/StrayForest/old_sparky/actions/runs/1234",
                "gha-1234-1-20260230T123932Z",
            ),
            (
                "https://github.com/StrayForest/old_sparky/actions/runs/1234",
                "gha-1234-2-20260920T123932Z",
            ),
        ):
            with self.subTest(target_url=target_url, release_slug=release_slug):
                with self.assertRaises(ProvenanceError):
                    active_deployment_status_identity(target_url, release_slug)

    def test_active_baseline_may_be_older_first_parent_ancestor(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        target_sha = "c" * 40
        result = validate_active_baseline(
            self._baseline(),
            workflow,
            run,
            jobs,
            statuses,
            expected_target_sha=target_sha,
            current_dev_sha=target_sha,
            first_parent_shas=[target_sha, self.SHA],
            statuses_complete=True,
            jobs_complete=True,
            now=datetime(2026, 10, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(result["target_sha"], target_sha)

    def test_active_baseline_requires_current_target_and_first_parent_ancestry(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        common = {
            "expected_target_sha": self.SHA,
            "current_dev_sha": self.SHA,
            "statuses_complete": True,
            "jobs_complete": True,
        }
        for baseline, current_dev, parents in (
            (self._baseline("b" * 40), self.SHA, [self.SHA]),
            (self._baseline(), "c" * 40, [self.SHA]),
            (self._baseline(), self.SHA, ["c" * 40, "d" * 40]),
            (self._baseline(), self.SHA, [self.SHA, self.SHA]),
            (self._baseline(), self.SHA, []),
        ):
            with self.subTest(baseline_sha=baseline["source_sha"], parents=parents):
                with self.assertRaises(ProvenanceError):
                    validate_active_baseline(
                        baseline,
                        workflow,
                        run,
                        jobs,
                        statuses,
                        **{
                            **common,
                            "current_dev_sha": current_dev,
                            "first_parent_shas": parents,
                        },
                    )

    def test_active_baseline_rejects_pending_or_malformed_host_tuple(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        for key, value in (
            ("pending_operation", True),
            ("pending_operation", None),
            ("current_link_ino", True),
            ("release_dev", -1),
            ("release_json_sha256", "g" * 64),
            ("release_slug", "../current"),
        ):
            baseline = self._baseline()
            baseline[key] = value
            with self.subTest(key=key, value=value):
                with self.assertRaises(ProvenanceError):
                    validate_active_baseline(
                        baseline,
                        workflow,
                        run,
                        jobs,
                        statuses,
                        expected_target_sha=self.SHA,
                        current_dev_sha=self.SHA,
                        first_parent_shas=[self.SHA],
                        statuses_complete=True,
                        jobs_complete=True,
                    )
        extra = self._baseline()
        extra["unexpected"] = "ignored fields must not be accepted"
        with self.assertRaises(ProvenanceError):
            validate_active_baseline(
                extra,
                workflow,
                run,
                jobs,
                statuses,
                expected_target_sha=self.SHA,
                current_dev_sha=self.SHA,
                first_parent_shas=[self.SHA],
                statuses_complete=True,
                jobs_complete=True,
            )

    def test_active_baseline_rejects_incomplete_or_ambiguous_status_proof(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        common = {
            "expected_target_sha": self.SHA,
            "current_dev_sha": self.SHA,
            "first_parent_shas": [self.SHA],
            "jobs_complete": True,
            "now": self.STATUS_FIXTURE_NOW,
        }
        for candidate_statuses, complete in (
            (statuses, False),
            ([], True),
            (
                statuses
                + [
                    {
                        **statuses[0],
                        "id": 9101,
                        "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/1",
                    }
                ],
                True,
            ),
            (
                statuses
                + [
                    {
                        **statuses[0],
                        "id": 9101,
                        "state": "failure",
                        "description": "Production deployment failed",
                    }
                ],
                True,
            ),
        ):
            with self.subTest(complete=complete, rows=len(candidate_statuses)):
                with self.assertRaises(ProvenanceError):
                    validate_active_baseline(
                        self._baseline(),
                        workflow,
                        run,
                        jobs,
                        candidate_statuses,
                        **{**common, "statuses_complete": complete},
                    )

        with self.assertRaises(ProvenanceError):
            validate_active_baseline(
                self._baseline(),
                workflow,
                run,
                jobs,
                statuses,
                **{**common, "statuses_complete": True, "jobs_complete": False},
            )

    def test_no_age_status_timestamp_still_rejects_future_values(self) -> None:
        now = datetime(2026, 10, 20, tzinfo=timezone.utc)
        self.assertEqual(
            parse_status_timestamp(
                "2026-09-19T10:00:00Z", now=now, max_age=None
            ),
            datetime(2026, 9, 19, 10, tzinfo=timezone.utc),
        )
        with self.assertRaises(ProvenanceError):
            parse_status_timestamp(
                "2026-10-21T10:00:00Z", now=now, max_age=None
            )

    def test_exact_deploy_attempt_is_accepted(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        self.assertEqual(
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                expected_run_url=run["html_url"],
                now=self.STATUS_FIXTURE_NOW,
            ),
            "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
        )
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                expected_run_url=f"{run['html_url']}/wrong",
                now=self.STATUS_FIXTURE_NOW,
            )

        for active_status in ("queued", "in_progress", "waiting", "pending", "requested"):
            active_run = copy.deepcopy(run)
            active_run.update(status=active_status, conclusion=None)
            self.assertEqual(
                validate_active_deployment_run(
                    workflow,
                    active_run,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                ),
                "https://github.com/StrayForest/old_sparky/actions/runs/1234/attempts/2",
            )

        invalid_active_runs = (
            {"id": 1235},
            {"run_attempt": 3},
            {"workflow_id": 78},
            {"head_sha": "b" * 40},
            {"event": "push"},
            {"head_branch": "main"},
            {"path": ".github/workflows/other.yml"},
            {"name": "Other workflow"},
            {"status": "completed", "conclusion": "success"},
            {"status": "in_progress", "conclusion": "failure"},
        )
        for mutation in invalid_active_runs:
            active_run = copy.deepcopy(run)
            active_run.update(status="in_progress", conclusion=None)
            active_run.update(mutation)
            with self.subTest(active_deployment_mutation=mutation), self.assertRaises(ProvenanceError):
                validate_active_deployment_run(
                    workflow,
                    active_run,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                )
        with self.assertRaises(ProvenanceError):
            validate_active_deployment_run(
                {**workflow, "path": ".github/workflows/other.yml"},
                {**run, "status": "in_progress", "conclusion": None},
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )

    def test_exact_failed_report_deployment_requires_failed_run_job_and_bot_marker(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        run["conclusion"] = "failure"
        jobs[0]["conclusion"] = "failure"
        jobs[0].update(run_id=1234, run_attempt=2, head_sha=self.SHA)
        statuses[0].update(
            state="failure",
            description="Production deployment failed",
        )
        expected_url = f"{run['html_url']}/attempts/{run['run_attempt']}"
        self.assertEqual(
            validate_failed_report_deployment(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                expected_run_url=run["html_url"],
            ),
            expected_url,
        )
        documented_job_shape = [
            {key: value for key, value in job.items() if key != "run_attempt"}
            for job in jobs
        ]
        self.assertEqual(
            validate_failed_report_deployment(
                workflow,
                run,
                documented_job_shape,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                expected_run_url=run["html_url"],
            ),
            expected_url,
        )

        for field, value in (
            ("id", 1235),
            ("run_attempt", 3),
            ("head_sha", "b" * 40),
            ("head_branch", "topic"),
            ("event", "push"),
            ("status", "in_progress"),
            ("conclusion", "success"),
            ("path", ".github/workflows/other.yml"),
        ):
            candidate = copy.deepcopy((workflow, run, jobs, statuses))
            candidate[1][field] = value
            with self.subTest(run_field=field), self.assertRaises(ProvenanceError):
                validate_failed_report_deployment(
                    *candidate,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                )
        for field, value in (
            ("run_id", 1235),
            ("run_attempt", 3),
            ("head_sha", "b" * 40),
        ):
            candidate = copy.deepcopy((workflow, run, jobs, statuses))
            candidate[2][0][field] = value
            with self.subTest(job_field=field), self.assertRaises(ProvenanceError):
                validate_failed_report_deployment(
                    *candidate,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                )

    def test_classifier_manifest_base64_line_accepts_exact_cli_newline(self) -> None:
        payload = b'{"schema":1,"target_sha":"' + (b"a" * 40) + b'"}'
        emitted_by_cli = base64.b64encode(payload) + b"\n"
        self.assertEqual(
            decode_classifier_manifest_base64_output(emitted_by_cli), payload
        )
        self.assertEqual(decode_classifier_manifest_base64_output(emitted_by_cli[:-1]), payload)
        for invalid in (
            emitted_by_cli + b"\n",
            emitted_by_cli.replace(b"\n", b"\r\n"),
            b" " + emitted_by_cli,
            emitted_by_cli[:-1] + b" \n",
            emitted_by_cli[:-1] + b" !\n",
            emitted_by_cli[:-1] + b"=\n",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ProvenanceError):
                decode_classifier_manifest_base64_output(invalid)

    def _assert_frozen_security_inventories(self, workflow, run, marker):
        def validate(sha, run_id, attempt, names, *, real_runtime="skipped"):
            route = classify(
                ["platform/apps/platform_web/src/main.py"],
                event="push", branch="dev", target_sha=sha,
            )
            base = f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}"
            source = dict(run, id=run_id, run_attempt=attempt, head_sha=sha, html_url=base)
            rows = [
                {
                    "id": index, "name": name, "status": "completed",
                    "conclusion": "skipped" if name in RECOVERY_SKIPPED_SECURITY_JOBS else "success",
                    "head_sha": sha, "run_id": run_id, "run_attempt": attempt,
                }
                for index, name in enumerate(sorted(names | RECOVERY_SKIPPED_SECURITY_JOBS), 1)
            ]
            next(row for row in rows if row["name"] == "Trusted dev immutable release runtime")["conclusion"] = real_runtime
            return validate_recovery_source_security_gates(
                workflow, source, rows, [dict(marker, target_url=f"{base}/attempts/{attempt}")],
                expected_run_id=run_id, expected_attempt=attempt, expected_target_sha=sha, route_manifest=route,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            )

        for sha, run_id, attempt in FROZEN_SECURITY_ATTEMPTS:
            with self.subTest(source=sha):
                validate(sha, run_id, attempt, FROZEN_REQUIRED_SECURITY_JOBS)
                with self.assertRaises(ProvenanceError):
                    validate(sha, run_id, attempt, RECOVERY_REQUIRED_SECURITY_JOBS)
                with self.assertRaises(ProvenanceError):
                    validate(sha, run_id, attempt, FROZEN_REQUIRED_SECURITY_JOBS, real_runtime="success")
                for other in (("0" * 40, run_id, attempt), (sha, run_id + 1, attempt), (sha, run_id, attempt + 1)):
                    with self.assertRaises(ProvenanceError):
                        validate(*other, FROZEN_REQUIRED_SECURITY_JOBS)

    def test_recovery_security_requires_all_full_gates_and_both_real_runtime_jobs(self) -> None:
        run_id, attempt = 808, 3
        base = f"https://github.com/StrayForest/old_sparky/actions/runs/{run_id}"
        workflow = {
            "id": 91,
            "path": SECURITY_WORKFLOW_PATH,
            "name": SECURITY_WORKFLOW_NAME,
        }
        run = {
            "id": run_id,
            "workflow_id": 91,
            "path": SECURITY_WORKFLOW_PATH,
            "name": SECURITY_WORKFLOW_NAME,
            "display_title": SECURITY_WORKFLOW_NAME,
            "run_attempt": attempt,
            "event": "push",
            "head_branch": "dev",
            "head_sha": self.SHA,
            "status": "completed",
            "conclusion": "success",
            "html_url": base,
            "repository": {
                "full_name": "StrayForest/old_sparky",
                "name": "old_sparky",
                "owner": {"login": "StrayForest"},
            },
        }
        jobs = [
            {
                "id": index,
                "name": name,
                "status": "completed",
                "conclusion": "skipped" if name in RECOVERY_SKIPPED_SECURITY_JOBS else "success",
                "run_id": run_id,
                "run_attempt": attempt,
                "head_sha": self.SHA,
            }
            for index, name in enumerate(sorted(RECOVERY_REQUIRED_SECURITY_JOBS | RECOVERY_SKIPPED_SECURITY_JOBS), 1)
        ]
        statuses = [
            {
                "id": 999,
                "context": SECURITY_STATUS_CONTEXT,
                "state": "success",
                "description": SECURITY_SUCCESS_DESCRIPTION,
                "target_url": f"{base}/attempts/{attempt}",
                "updated_at": "2026-10-05T10:00:00Z",
                "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            }
        ]
        self.assertEqual(len(jobs), 26)
        self._assert_frozen_security_inventories(workflow, run, statuses[0])
        emitted_route = classify(
            [".github/workflows/platform-production-retained-load-abort.yml"],
            event="push",
            target_sha=self.SHA,
            branch="dev",
        )
        temporary = tempfile.TemporaryDirectory(prefix="classifier-route-roundtrip-")
        self.addCleanup(temporary.cleanup)
        archive_path = Path(temporary.name) / "classifier-route.zip"
        emitted_path = archive_path.with_suffix(".b64")
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            member = zipfile.ZipInfo("classifier-manifest.json")
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(
                member,
                json.dumps(emitted_route, sort_keys=True, separators=(",", ":")).encode("utf-8"),
            )
        emitted = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(TOOLS / "platform_production_classifier_artifact.py"),
                "manifest",
                str(archive_path),
                "--target-sha",
                self.SHA,
                "--require-recovery-bootstrap",
                "--emit-manifest-base64",
            ],
            check=False,
            capture_output=True,
        )
        self.assertEqual(emitted.returncode, 0, emitted.stderr.decode("utf-8", errors="replace"))
        emitted_path.write_bytes(emitted.stdout)
        decoded_route = json.loads(
            decode_classifier_manifest_base64_output(emitted_path.read_bytes())
        )
        self.assertEqual(
            validate_recovery_source_security_gates(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                route_manifest=decoded_route,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            ),
            f"{base}/attempts/{attempt}",
        )
        self.assertEqual(
            validate_recovery_source_security_gates(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            ),
            f"{base}/attempts/{attempt}",
        )
        documented_job_shape = [
            {key: value for key, value in job.items() if key != "run_attempt"}
            for job in jobs
        ]
        self.assertEqual(
            validate_recovery_source_security_gates(
                workflow,
                run,
                documented_job_shape,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            ),
            f"{base}/attempts/{attempt}",
        )
        privileged = next(job for job in jobs if job["name"].endswith("(recovery-second)"))
        for rejected in (
            [job for job in jobs if job != privileged],
            [*jobs, dict(privileged, id=12345)],
            [dict(job, conclusion="skipped") if job == privileged else job for job in jobs],
            [dict(job, name="Backend privileged ephemeral contour (recovery-boundaries)") if job == privileged else job for job in jobs],
            [{**job, "conclusion": "skipped"} if job["name"] == "Trusted dev immutable release runtime" else job for job in jobs],
            [job for job in jobs if job["name"] != "Conditional release runtime fixture"],
            [{**job, "run_attempt": 2} if job["name"] == "Backend aggregate" else job for job in jobs],
            [{**job, "head_sha": "b" * 40} if job["name"] == "Python quality" else job for job in jobs],
        ):
            with self.subTest(jobs=rejected), self.assertRaises(ProvenanceError):
                validate_recovery_source_security_gates(
                    workflow,
                    run,
                    rejected,
                    statuses,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=self.SHA,
                )

        recovery_route = {
            "schema": 1,
            "version": 1,
            "target_sha": self.SHA,
            "event": "push",
            "class": "full",
            "expected_gates": [
                "backend",
                "python-quality",
                "security",
                "migration",
                "docs",
                "web-quality",
                "web-hermetic",
                "verification-contract",
            ],
            "runtime_sensitive": False,
            "deployable": False,
            "fallback": False,
            "reason": RECOVERY_BOOTSTRAP_REASON,
            "files": sorted(
                {
                    ".github/workflows/platform-production-retained-load-abort.yml",
                    "platform/tools/platform_abort_retained_load.py",
                }
            ),
            "digest": "",
        }
        recovery_route["digest"] = manifest_digest(recovery_route)
        recovery_jobs = [
            {
                **job,
                "status": "completed",
                "conclusion": (
                    "skipped"
                    if job["name"] in {
                        "Conditional release runtime fixture",
                        "Trusted dev immutable release runtime",
                    }
                    else job["conclusion"]
                ),
            }
            for job in jobs
        ]
        self.assertEqual(
            validate_recovery_source_security_gates(
                workflow,
                run,
                recovery_jobs,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                route_manifest=recovery_route,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            ),
            f"{base}/attempts/{attempt}",
        )
        bad_routes = []
        for changes in (
            {"deployable": True},
            {"runtime_sensitive": True},
            {"reason": "ordinary deployable source"},
            {"target_sha": "b" * 40},
            {
                "files": sorted(
                    [*recovery_route["files"], "platform/unauthorized.py"]
                ),
            },
        ):
            bad_route = {**recovery_route, **changes}
            bad_route["digest"] = manifest_digest(bad_route)
            bad_routes.append(bad_route)
        bad_routes.append({**recovery_route, "digest": "0" * 64})
        for bad_route in bad_routes:
            with self.subTest(route=bad_route), self.assertRaises(ProvenanceError):
                validate_recovery_source_security_gates(
                    workflow,
                    run,
                    recovery_jobs,
                    statuses,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=self.SHA,
                    route_manifest=bad_route,
                )

        deployable_nonruntime_route = classify(
            ["platform/tools/platform_production_qa.py"],
            event="push",
            target_sha=self.SHA,
            branch="dev",
        )
        self.assertTrue(deployable_nonruntime_route["deployable"])
        self.assertFalse(deployable_nonruntime_route["runtime_sensitive"])
        runtime_skipped = [
            {
                **job,
                "status": "completed",
                "conclusion": (
                    "skipped"
                    if job["name"] == "Trusted dev immutable release runtime"
                    else job["conclusion"]
                ),
            }
            for job in jobs
        ]
        self.assertEqual(
            validate_recovery_source_security_gates(
                workflow,
                run,
                runtime_skipped,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                route_manifest=deployable_nonruntime_route,
                now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
            ),
            f"{base}/attempts/{attempt}",
        )
        invalid_skip_routes = []
        for changes in (
            {"target_sha": "b" * 40},
            {"event": "workflow_dispatch"},
            {"class": "docs-only"},
            {"runtime_sensitive": True},
            {"deployable": False},
            {"fallback": True},
        ):
            invalid_route = {**deployable_nonruntime_route, **changes}
            invalid_route["digest"] = manifest_digest(invalid_route)
            invalid_skip_routes.append(invalid_route)
        for invalid_route in invalid_skip_routes:
            with self.subTest(route=invalid_route), self.assertRaises(ProvenanceError):
                validate_recovery_source_security_gates(
                    workflow,
                    run,
                    runtime_skipped,
                    statuses,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=self.SHA,
                    route_manifest=invalid_route,
                    now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
                )
        invalid_skipped_jobs = []
        for name, changes in (
            ("Trusted dev immutable release runtime", {"run_id": run_id + 1}),
            ("Trusted dev immutable release runtime", {"run_attempt": attempt + 1}),
            ("Trusted dev immutable release runtime", {"head_sha": "b" * 40}),
            ("Trusted dev immutable release runtime", {"status": "in_progress"}),
            ("Trusted dev immutable release runtime", {"conclusion": "failure"}),
            ("Trusted dev immutable release runtime", {"conclusion": "cancelled"}),
            ("Conditional release runtime fixture", {"conclusion": "skipped"}),
        ):
            invalid_jobs = [
                {**job, **changes} if job["name"] == name else job
                for job in runtime_skipped
            ]
            invalid_skipped_jobs.append((name, changes, invalid_jobs))
        missing_runtime = [
            job for job in runtime_skipped
            if job["name"] != "Trusted dev immutable release runtime"
        ]
        duplicate_runtime = [
            *runtime_skipped,
            next(job for job in runtime_skipped if job["name"] == "Trusted dev immutable release runtime"),
        ]
        conditional_runtime_skipped = [
            {
                **job,
                "conclusion": (
                    "skipped"
                    if job["name"] == "Conditional release runtime fixture"
                    else job["conclusion"]
                ),
            }
            for job in jobs
        ]
        malformed_runtime = [
            {**job, "run_attempt": "3"}
            if job["name"] == "Trusted dev immutable release runtime"
            else job
            for job in runtime_skipped
        ]
        invalid_skipped_jobs.extend(
            (
                ("missing-runtime", {}, missing_runtime),
                ("duplicate-runtime", {}, duplicate_runtime),
                ("conditional-runtime-skipped", {}, conditional_runtime_skipped),
                ("malformed-runtime", {}, malformed_runtime),
            )
        )
        for name, changes, invalid_jobs in invalid_skipped_jobs:
            with self.subTest(job=name, changes=changes), self.assertRaises(ProvenanceError):
                validate_recovery_source_security_gates(
                    workflow,
                    run,
                    invalid_jobs,
                    statuses,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=self.SHA,
                    route_manifest=deployable_nonruntime_route,
                    now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
                )
        conditional_names = (
            "Conditional release runtime fixture",
            "Trusted dev immutable release runtime",
        )
        for conditional_name in conditional_names:
            for bad_conclusion in ("failure", "cancelled"):
                bad_jobs = [
                    {
                        **job,
                        "status": "completed",
                        "conclusion": bad_conclusion,
                    }
                    if job["name"] == conditional_name
                    else job
                    for job in recovery_jobs
                ]
                with self.subTest(job=conditional_name, conclusion=bad_conclusion):
                    with self.assertRaises(ProvenanceError):
                        validate_recovery_source_security_gates(
                            workflow,
                            run,
                            bad_jobs,
                            statuses,
                            expected_run_id=run_id,
                            expected_attempt=attempt,
                            expected_target_sha=self.SHA,
                            route_manifest=recovery_route,
                        )
            for bad_identity in (
                {"run_attempt": attempt + 1},
                {"head_sha": "b" * 40},
            ):
                bad_jobs = [
                    {**job, **bad_identity}
                    if job["name"] == conditional_name
                    else job
                    for job in recovery_jobs
                ]
                with self.subTest(job=conditional_name, identity=bad_identity):
                    with self.assertRaises(ProvenanceError):
                        validate_recovery_source_security_gates(
                            workflow,
                            run,
                            bad_jobs,
                            statuses,
                            expected_run_id=run_id,
                            expected_attempt=attempt,
                            expected_target_sha=self.SHA,
                            route_manifest=recovery_route,
                        )
        rejected_core_skip = [
            {**job, "status": "completed", "conclusion": "skipped"}
            if job["name"] == "Security gates"
            else job
            for job in recovery_jobs
        ]
        with self.assertRaises(ProvenanceError):
            validate_recovery_source_security_gates(
                workflow,
                run,
                rejected_core_skip,
                statuses,
                expected_run_id=run_id,
                expected_attempt=attempt,
                expected_target_sha=self.SHA,
                route_manifest=recovery_route,
            )

        deploy_workflow = (WORKFLOW_DIR / "platform-production-deploy.yml").read_text(
            encoding="utf-8"
        )
        self.assertRegex(
            deploy_workflow,
            re.compile(
                r"validate_recovery_source_security_gates\(\s*"
                r"security_workflow, security_run, security_jobs, security_statuses,\s*"
                r"expected_run_id=int\(security_id\), expected_attempt=int\(security_attempt\),\s*"
                r"expected_target_sha=target, route_manifest=incremental,\s*\)"
            ),
        )

        for changed_run in (
            {**run, "run_attempt": attempt + 1},
            {**run, "head_sha": "b" * 40},
            {**run, "event": "workflow_dispatch"},
            {**run, "head_branch": "feature"},
            {**run, "conclusion": "failure"},
            {**run, "path": ".github/workflows/other.yml"},
        ):
            with self.subTest(run=changed_run), self.assertRaises(ProvenanceError):
                validate_recovery_source_security_gates(
                    workflow,
                    changed_run,
                    jobs,
                    statuses,
                    expected_run_id=run_id,
                    expected_attempt=attempt,
                    expected_target_sha=self.SHA,
                    now=datetime(2026, 10, 5, 12, tzinfo=timezone.utc),
                )

        for changed_jobs, changed_statuses in (
            ([], statuses),
            ([{**jobs[0], "conclusion": "success"}], statuses),
            (jobs + [dict(jobs[0])], statuses),
            (jobs, [{**statuses[0], "state": "success"}]),
            (jobs, [{**statuses[0], "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/1234"}]),
            (jobs, [{**statuses[0], "creator": {"login": "operator", "type": "User", "id": 1}}]),
            (jobs, [{**statuses[0], "description": "another failure"}]),
        ):
            with self.subTest(jobs=changed_jobs, statuses=changed_statuses), self.assertRaises(ProvenanceError):
                validate_failed_report_deployment(
                    workflow,
                    run,
                    changed_jobs,
                    changed_statuses,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                )

    def test_report_only_remote_diagnostic_accepts_only_closed_plain_text_marker(self) -> None:
        valid = (
            "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
            "reason=invalid_marker child_exit=0 observed_bytes=223 dispatcher_exit=2\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            log_path = Path(temporary) / "job-logs.txt"

            def write_log(body: str | bytes, *, symlink: bool = False) -> None:
                log_path.write_bytes(body.encode("utf-8") if isinstance(body, str) else body)
                if symlink:
                    log_path.unlink()
                    log_path.symlink_to(Path(__file__))

            write_log(valid)
            self.assertEqual(
                validate_report_only_remote_diagnostic(log_path),
                {
                    "reason": "invalid_marker",
                    "child_exit": 0,
                    "observed_bytes": 223,
                    "dispatcher_exit": 2,
                },
            )
            write_log("2026-10-05T12:34:56.1234567Z " + valid.rstrip("\n") + "\n")
            self.assertEqual(
                validate_report_only_remote_diagnostic(log_path)["observed_bytes"],
                223,
            )

            invalid_markers = (
                valid.replace("child_exit=0", "child_exit=1"),
                valid.replace("dispatcher_exit=2", "dispatcher_exit=0"),
                valid.replace("reason=invalid_marker", "reason=ssh_failure"),
                valid.replace("observed_bytes=223", "observed_bytes=0"),
                valid.replace("observed_bytes=223", "observed_bytes=513"),
                valid.replace("observed_bytes=223", "observed_bytes=not-a-number"),
                valid + "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed reason=other\n",
                valid + valid,
            )
            for body in invalid_markers:
                write_log(body)
                with self.subTest(body=body), self.assertRaises(ProvenanceError):
                    validate_report_only_remote_diagnostic(log_path)

            write_log("ordinary output\n" + valid)
            self.assertEqual(
                validate_report_only_remote_diagnostic(log_path)["dispatcher_exit"],
                2,
            )
            write_log(b"ordinary output\n\xff")
            with self.assertRaises(ProvenanceError):
                validate_report_only_remote_diagnostic(log_path)
            write_log(valid, symlink=True)
            with self.assertRaises(ProvenanceError):
                validate_report_only_remote_diagnostic(log_path)

        # A failed report proof never changes the strict successful marker
        # contract used by normal baseline reconciliation.
        workflow, run, jobs, statuses = self._payload()
        run["conclusion"] = "failure"
        jobs[0]["conclusion"] = "failure"
        statuses[0].update(
            state="failure",
            description="Production deployment failed",
        )
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )

        run["conclusion"] = "success"
        jobs[0]["conclusion"] = "success"
        statuses[0].update(
            state="success",
            description="Production deployment and live smoke passed",
        )
        reconcile_title = (
            f"Platform production deploy mode=baseline-reconcile target={self.SHA} "
            "source=567.1 auto=678.2"
        )
        reconcile_run = copy.deepcopy(run)
        reconcile_run["name"] = reconcile_title
        reconcile_run["display_title"] = reconcile_title
        validate_deployment_marker(
            workflow,
            reconcile_run,
            jobs,
            statuses,
            expected_run_id=1234,
            expected_attempt=2,
            expected_target_sha=self.SHA,
            now=self.STATUS_FIXTURE_NOW,
        )
        self.assertTrue(
            validate_deployment_event(
                workflow,
                reconcile_run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                now=self.STATUS_FIXTURE_NOW,
            )
        )
        for bad_name in (
            reconcile_title.replace(self.SHA, "b" * 40),
            reconcile_title + " extra",
            reconcile_title.replace("source=567.1", "source=0.1"),
        ):
            invalid_reconcile = copy.deepcopy(reconcile_run)
            invalid_reconcile["name"] = bad_name
            invalid_reconcile["display_title"] = bad_name
            with self.subTest(run_name=bad_name), self.assertRaises(ProvenanceError):
                validate_deployment_marker(
                    workflow,
                    invalid_reconcile,
                    jobs,
                    statuses,
                    expected_run_id=1234,
                    expected_attempt=2,
                    expected_target_sha=self.SHA,
                )
        mismatched_run_name = copy.deepcopy(reconcile_run)
        mismatched_run_name["name"] = "Platform production deploy"
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                mismatched_run_name,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )
        mismatched_title = copy.deepcopy(reconcile_run)
        mismatched_title["display_title"] = "Platform production deploy"
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                mismatched_title,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )

    def test_old_attempt_cannot_authorize_mutation(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        run["run_attempt"] = 1
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )

    def test_run_and_attempt_ids_are_bounded_positive_decimals(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        for field in ("run", "run_attempt"):
            for value in (0, 10**32):
                with self.subTest(field=field, value=value):
                    candidate_run = copy.deepcopy(run)
                    expected_run_id = 1234
                    expected_attempt = 2
                    if field == "run":
                        candidate_run["id"] = value
                        expected_run_id = value
                    else:
                        candidate_run["run_attempt"] = value
                        expected_attempt = value
                    with self.assertRaises(ProvenanceError):
                        validate_deployment_marker(
                            workflow,
                            candidate_run,
                            jobs,
                            statuses,
                            expected_run_id=expected_run_id,
                            expected_attempt=expected_attempt,
                            expected_target_sha=self.SHA,
                        )

    def test_spoofed_status_cannot_authorize_mutation(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        spoof = copy.deepcopy(statuses[0])
        spoof["id"] = 5678
        spoof["creator"] = {"login": "attacker", "type": "User", "id": 1}
        statuses.append(spoof)
        statuses[0]["updated_at"] = "2026-09-19T09:00:00Z"
        with self.assertRaisesRegex(
            ProvenanceError, "status creator is not the GitHub Actions bot"
        ):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                now=self.STATUS_FIXTURE_NOW,
            )
        for label, creator in (
            ("missing", "__missing__"),
            ("null", None),
            ("wrong", {"login": "attacker", "type": "User", "id": 1}),
        ):
            candidate_statuses = copy.deepcopy(self._payload()[3])
            if creator == "__missing__":
                candidate_statuses[0].pop("creator")
            else:
                candidate_statuses[0]["creator"] = creator
            with self.subTest(creator=label):
                expected_error = (
                    "status creator is missing"
                    if label in {"missing", "null"}
                    else "status creator is not the GitHub Actions bot"
                )
                with self.assertRaisesRegex(
                    ProvenanceError, expected_error
                ):
                    validate_deployment_marker(
                        workflow,
                        run,
                        jobs,
                        candidate_statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                        now=self.STATUS_FIXTURE_NOW,
                    )

    def test_wrong_repository_or_workflow_cannot_authorize_mutation(self) -> None:
        for field, value in (
            ("repository", {"full_name": "attacker/repo", "name": "repo", "owner": {"login": "attacker"}}),
            ("workflow", {"id": 77, "path": ".github/workflows/other.yml", "name": DEPLOY_WORKFLOW_NAME}),
        ):
            with self.subTest(field=field):
                workflow, run, jobs, statuses = self._payload()
                if field == "repository":
                    run["repository"] = value
                else:
                    workflow = value
                with self.assertRaises(ProvenanceError):
                    validate_deployment_marker(
                        workflow,
                        run,
                        jobs,
                        statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                    )

    def test_preflight_or_api_failure_is_not_a_deploy_marker(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        run["name"] = "Production preflight"
        jobs[0]["name"] = "Production preflight"
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )
        for malformed_jobs, malformed_statuses in (
            (None, "valid"),
            ("valid", None),
            ([None], "valid"),
            ("valid", [None]),
        ):
            with self.subTest(jobs=malformed_jobs, statuses=malformed_statuses):
                workflow, run, valid_jobs, valid_statuses = self._payload()
                jobs_value = (
                    valid_jobs if malformed_jobs == "valid" else malformed_jobs
                )
                statuses_value = (
                    valid_statuses
                    if malformed_statuses == "valid"
                    else malformed_statuses
                )
                with self.assertRaises(ProvenanceError):
                    validate_deployment_marker(
                        workflow,
                        run,
                        jobs_value,
                        statuses_value,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                    )
        with self.assertRaises(ProvenanceError):
            validate_deployment_marker(
                workflow,
                run,
                [],
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )

    def test_status_timestamp_is_strict_bounded_and_ties_fail_closed(self) -> None:
        now = datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc)
        base = {
            "id": 9100,
            "context": DEPLOY_STATUS_CONTEXT,
            "state": "success",
            "target_url": "https://github.com/StrayForest/old_sparky/actions/runs/1/attempts/1",
            "creator": {
                "login": "github-actions[bot]",
                "type": "Bot",
                "id": 41898282,
            },
        }
        for timestamp in (
            "2026-09-19T11:00:00zzzz",
            "2026-09-19T13:00:00Z",
            "2020-01-01T00:00:00Z",
        ):
            with self.subTest(timestamp=timestamp):
                with self.assertRaises(ProvenanceError):
                    latest_context_status(
                        [{**base, "updated_at": timestamp}],
                        context=DEPLOY_STATUS_CONTEXT,
                        now=now,
                    )
        with self.assertRaisesRegex(ProvenanceError, "ambiguous"):
            latest_context_status(
                [
                    {**base, "updated_at": "2026-09-19T11:00:00Z"},
                    {**base, "updated_at": "2026-09-19T11:00:00Z"},
                ],
                context=DEPLOY_STATUS_CONTEXT,
                now=now,
            )

    def test_status_description_and_target_are_bound_to_the_exact_attempt(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        statuses[0]["description"] = "spoofed description"
        with self.assertRaisesRegex(
            ProvenanceError, "status description is not canonical"
        ):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                now=self.STATUS_FIXTURE_NOW,
            )
        statuses[0]["description"] = "Production deployment and live smoke passed"
        statuses[0]["target_url"] = statuses[0]["target_url"].replace(
            "/attempts/2", "/attempts/1"
        )
        with self.assertRaisesRegex(
            ProvenanceError, "status target URL is not the exact attempt"
        ):
            validate_deployment_marker(
                workflow,
                run,
                jobs,
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                now=self.STATUS_FIXTURE_NOW,
            )
        for field, value in (
            ("context", "another-context"),
            ("state", "failure"),
        ):
            candidate_statuses = copy.deepcopy(self._payload()[3])
            candidate_statuses[0][field] = value
            with self.subTest(field=field):
                expected_error = (
                    "status is missing"
                    if field == "context"
                    else "status state is not canonical"
                )
                with self.assertRaisesRegex(ProvenanceError, expected_error):
                    validate_deployment_marker(
                        workflow,
                        run,
                        jobs,
                        candidate_statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                        now=self.STATUS_FIXTURE_NOW,
                    )

    def test_complete_paginated_status_payload_rejects_truncation(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        self.assertEqual(_payload_rows(statuses, "statuses", "status"), statuses)
        payload = {"total_count": len(statuses), "statuses": statuses}
        self.assertEqual(_payload_rows(payload, "statuses", "status"), statuses)
        with self.assertRaisesRegex(ProvenanceError, "incomplete"):
            _payload_rows(
                {"total_count": len(statuses) + 1, "statuses": statuses},
                "statuses",
                "status",
            )
        for invalid_statuses in (payload, None):
            with self.subTest(statuses=invalid_statuses):
                with self.assertRaises(ProvenanceError):
                    validate_deployment_marker(
                        workflow,
                        run,
                        jobs,
                        invalid_statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                    )
        with self.assertRaises(ProvenanceError):
            _payload_rows(
                {"total_count": True, "statuses": statuses},
                "statuses",
                "status",
            )

    def test_preflight_is_the_only_authenticated_noop(self) -> None:
        workflow, run, jobs, _statuses = self._payload()
        jobs = [
            {
                "id": 9001,
                "name": "Deploy production",
                "status": "completed",
                "conclusion": "skipped",
            },
            {
                "id": 9002,
                "name": "Production preflight",
                "status": "completed",
                "conclusion": "success",
            },
        ]
        self.assertFalse(
            validate_deployment_event(
                workflow,
                run,
                jobs,
                [],
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
                expected_run_url=run["html_url"],
            )
        )

    def test_job_row_ambiguity_and_malformed_api_ids_fail_closed(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        with self.assertRaisesRegex(ProvenanceError, "ambiguous"):
            validate_deployment_marker(
                workflow,
                run,
                [*jobs, {**jobs[0], "id": 9002}],
                statuses,
                expected_run_id=1234,
                expected_attempt=2,
                expected_target_sha=self.SHA,
            )
        for field, value in (
            ("workflow", {**workflow, "id": True}),
            ("run", {**run, "id": "1234"}),
            ("run_attempt", {**run, "run_attempt": "2"}),
            ("workflow_id", {**run, "workflow_id": "77"}),
            ("job", [{**jobs[0], "id": "9001"}]),
            ("status", [{**statuses[0], "id": "9100"}]),
        ):
            with self.subTest(field=field):
                candidate_workflow = workflow
                candidate_run = run
                candidate_jobs = jobs
                candidate_statuses = statuses
                if field == "workflow":
                    candidate_workflow = value
                elif field == "job":
                    candidate_jobs = value
                elif field == "status":
                    candidate_statuses = value
                else:
                    candidate_run = value
                with self.assertRaises(ProvenanceError):
                    validate_deployment_marker(
                        candidate_workflow,
                        candidate_run,
                        candidate_jobs,
                        candidate_statuses if field == "status" else statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                    )

    def test_snapshot_digest_detects_a_status_race(self) -> None:
        workflow, run, jobs, statuses = self._payload()
        first = deployment_snapshot_digest(workflow, run, jobs, statuses)
        changed = copy.deepcopy(statuses)
        changed[0]["description"] = "changed after first snapshot"
        second = deployment_snapshot_digest(workflow, run, jobs, changed)
        self.assertNotEqual(first, second)

    def test_consumers_paginate_and_require_adjacent_equal_snapshots(self) -> None:
        for workflow_name in (
            "platform-production-autodeploy.yml",
            "platform-production-deploy.yml",
            "platform-production-content-diagnostics.yml",
            "platform-patch-translation-qa.yml",
        ):
            source = (WORKFLOW_DIR / workflow_name).read_text(encoding="utf-8")
            with self.subTest(workflow=workflow_name):
                self.assertIn("?per_page=100&page=${page}", source)
                self.assertIn("for snapshot in first second", source)
                self.assertIn("if first != second:", source)
                self.assertIn("pagination exceeded its bound", source)
                if workflow_name == "platform-production-autodeploy.yml":
                    self.assertIn(
                        "/commits/${TARGET_SHA}/statuses?per_page=100&page=${page}",
                        source,
                    )
                    self.assertNotIn(
                        "/commits/${TARGET_SHA}/status?per_page=100&page=${page}",
                        source,
                    )
                    self.assertNotIn(
                        "/commits/${TARGET_SHA}/status\"",
                        source,
                    )
                    self.assertIn("status rows contain duplicate or malformed IDs", source)

    def test_preflight_rejects_future_or_tied_deployment_markers(self) -> None:
        workflow, run, _jobs, _statuses = self._payload()
        jobs = [
            {
                "id": 9001,
                "name": "Deploy production",
                "status": "completed",
                "conclusion": "skipped",
            },
            {
                "id": 9002,
                "name": "Production preflight",
                "status": "completed",
                "conclusion": "success",
            },
        ]
        marker = {
            "id": 9100,
            "context": DEPLOY_STATUS_CONTEXT,
            "updated_at": "2026-09-19T13:00:00Z",
        }
        for statuses in (
            [marker],
            [
                {**marker, "updated_at": "2026-09-19T11:00:00Z"},
                {**marker, "id": 9101, "updated_at": "2026-09-19T11:00:00Z"},
            ],
        ):
            with self.subTest(statuses=statuses):
                with self.assertRaises(ProvenanceError):
                    validate_deployment_event(
                        workflow,
                        run,
                        jobs,
                        statuses,
                        expected_run_id=1234,
                        expected_attempt=2,
                        expected_target_sha=self.SHA,
                        expected_run_url=run["html_url"],
                        now=datetime(2026, 9, 19, 12, 0, tzinfo=timezone.utc),
                    )

if __name__ == "__main__":
    unittest.main()
