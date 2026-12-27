"""Fail-closed DAG contracts for the production external-load workflow.

These tests intentionally inspect the workflow as source.  The production
workflow has several ``always()`` branches so cleanup can run after a fault;
the final passing artifact is therefore guarded by an explicit truth table
instead of relying on GitHub's implicit job conclusion propagation.
"""

from __future__ import annotations

import ast
import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import stat
import tempfile
import textwrap
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

import yaml
from tools import platform_workflow_remote_dispatch


REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-external-load.yml"
CANARY_WORKFLOW = REPO_ROOT / ".github/workflows/platform-load-containment-canary.yml"
OBSERVER_SHUTDOWN_HELPER = (
    REPO_ROOT / "platform/tools/platform_external_fixture_observer_shutdown.sh"
)


def _jobs(source: str) -> dict[str, str]:
    matches = re.finditer(
        r"^  (?P<name>[A-Za-z0-9_-]+):\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
        source,
        re.MULTILINE | re.DOTALL,
    )
    return {match.group("name"): match.group("body") for match in matches}


def _pass_truth_table(state: dict[str, object]) -> bool:
    """Model the final gate's authoritative status inputs."""

    return all(
        (
            state["validate_result"] == "success",
            state["setup_result"] == "success",
            state["setup_status"] == "0",
            state["setup_ssh_cleanup_status"] == "0",
            state["load_result"] == "success",
            state["load_status"] == "0",
            state["candidate_state"] in {"produced", "pending_origin", "timeout_diagnostics"},
            state["report_ready"] == "1",
            state["namespace_barrier_result"] == "success",
            state["namespace_closed_status"] == "0",
            state["manual_barrier_result"] == "success",
            state["manual_required"] == "0",
            state["finalize_result"] == "success",
            state["remote_status"] == "0",
            state["observer_ready"] == "1",
            state["finalize_status"] == "0",
            state["cleanup_status"] == "0",
            state["cleanup_remote_diagnostic_status"] == "0",
            state["cleanup_remote_dispatch_exit_code"] == "0",
            state["cleanup_remote_stage"] == "complete",
            state["cleanup_remote_child_state"] == "exited",
            state["cleanup_remote_child_exit"] == "0",
            state["cleanup_remote_stdout_eof"] == "true",
            state["cleanup_remote_timed_out"] == "false",
            state["cleanup_exports_status"] == "0",
            state["ssh_cleanup_status"] == "0",
            state["cleanup_identity_status"] == "0",
            state["handoff_status"] == "0",
            state["candidate_artifact_status"] == "0",
            state["origin_artifact_status"] == "0",
            state["evaluation_status"] == "0",
            state["acceptance_status"] in {"accepted", "diagnostic_complete"},
            state["sanitizer_status"] == "0",
        )
    )


def _evidence_publish_truth_table(state: dict[str, object]) -> bool:
    common = all(
        (
            state["validate_result"] == "success",
            state["setup_result"] == "success",
            state["setup_status"] == "0",
            state["setup_ssh_cleanup_status"] == "0",
            state["load_result"] == "success",
            state["load_status"] == "0",
            state["candidate_state"] in {"produced", "pending_origin", "failed"},
            state["report_ready"] == "1",
            state["namespace_barrier_result"] == "success",
            state["namespace_closed_status"] == "0",
            state["manual_barrier_result"] == "success",
            state["manual_required"] == "0",
            state["finalize_result"] == "success",
            state["remote_status"] == "0",
            state["observer_ready"] == "1",
            state["finalize_status"] == "0",
            state["cleanup_status"] == "0",
            state["cleanup_remote_diagnostic_status"] == "0",
            state["cleanup_remote_dispatch_exit_code"] == "0",
            state["cleanup_remote_stage"] == "complete",
            state["cleanup_remote_child_state"] == "exited",
            state["cleanup_remote_child_exit"] == "0",
            state["cleanup_remote_stdout_eof"] == "true",
            state["cleanup_remote_timed_out"] == "false",
            state["cleanup_exports_status"] == "0",
            state["ssh_cleanup_status"] == "0",
            state["cleanup_identity_status"] == "0",
            state["handoff_status"] == "0",
            state["candidate_artifact_status"] == "0",
            state["origin_artifact_status"] == "0",
            state["sanitizer_status"] == "0",
        )
    )
    normal_candidate = (
        state["evaluation_status"] == "0"
        and state["acceptance_status"] in {"accepted", "slo_failed"}
    )
    closed_worker_failure = (
        state["candidate_state"] == "failed"
        and state["evaluation_status"] != "0"
        and state.get("failed_worker_report_ready") == "1"
    )
    return common and (normal_candidate or closed_worker_failure)


def _fixture_descriptor(
    *, run_id: str, attempt: str, runner_sha: str, app_sha: str,
    binding: dict[str, object] | None = None,
) -> dict[str, object]:
    binding_digest = (
        hashlib.sha256(
            json.dumps(binding, ensure_ascii=True, allow_nan=False, sort_keys=True,
                        separators=(",", ":")).encode("ascii")
        ).hexdigest()
        if binding is not None else None
    )
    public_input: dict[str, object] = {
        "schema": 2 if binding is not None else 1,
        "target_sha": runner_sha,
        "setup_concurrency": "8",
        "run_id": run_id,
        "profile": "external-vote",
        "tournament_count": "1",
        "users_per_tournament": "14",
        "timeout_diagnostics": "false",
        "fixture_kind": "external_load",
    }
    if binding is not None:
        public_input["source_binding"] = binding
    return {
        "schema": 1,
        "run_id": run_id,
        "run_attempt": attempt,
        "runner_sha": runner_sha,
        "app_target_sha": app_sha,
        "input": public_input,
        "manifest": {
            "sha256": "d" * 64,
            "size_bytes": 1024,
            "schema": 2,
            "purpose": "external_ready_vote",
            "origin": "https://old-sparky.com",
            "runner_sha": runner_sha,
            "app_target_sha": app_sha,
            "source_binding": binding,
            "source_binding_sha256": binding_digest,
            "tournament_count": 1,
            "user_count": 14,
            "users_per_tournament": [14],
        },
    }


def _step_script(job: str, name: str) -> str:
    marker = f"      - name: {name}\n"
    start = job.index(marker)
    rest = job[start + len(marker) :]
    end = rest.find("\n      - name: ")
    block = rest if end < 0 else rest[:end]
    lines = block.splitlines()
    run_line = lines.index("        run: |")
    body: list[str] = []
    for line in lines[run_line + 1 :]:
        if line.startswith("          "):
            body.append(line[10:])
        elif line == "":
            body.append("")
        else:
            break
    return textwrap.dedent("\n".join(body))


class ExternalLoadWorkflowContractTests(unittest.TestCase):
    def test_isolated_capacity_worker_callers_bind_explicit_app_sha(self) -> None:
        from tools import platform_ssr_capacity_diagnostic as capacity_diagnostic
        from tests.test_platform_noop_source_binding import (
            APP_SHA,
            RUNNER_SHA,
            _validated_source_binding_handoff,
        )

        source_sha = RUNNER_SHA
        app_target_sha = APP_SHA
        canary_source = Path(capacity_diagnostic.__file__).with_name(
            "platform_ssr_capacity_worker_canary.py",
        ).read_text(encoding="utf-8")
        canary_tree = ast.parse(canary_source)
        canary_calls = [
            node for node in ast.walk(canary_tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run_isolated_capacity_worker"
        ]
        self.assertEqual(len(canary_calls), 1)
        app_sha_arguments = [
            keyword.value for keyword in canary_calls[0].keywords
            if keyword.arg == "app_target_sha"
        ]
        self.assertEqual(len(app_sha_arguments), 1)
        self.assertEqual(ast.unparse(app_sha_arguments[0]), "source_sha")
        canonical_binding = json.dumps(
            _validated_source_binding_handoff(),
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        binding_base64 = base64.b64encode(canonical_binding).decode("ascii")
        binding_sha256 = hashlib.sha256(canonical_binding).hexdigest()
        captured: dict[str, object] = {}

        class StopBeforeNamespace(Exception):
            pass

        def capture_supervisor(**kwargs: object) -> None:
            captured.update(kwargs)
            raise StopBeforeNamespace

        now_ms = time.time_ns() // 1_000_000
        with (
            patch.dict(os.environ, {
                "SOURCE_GIT_SHA": source_sha,
                "APP_TARGET_SHA": app_target_sha,
                "SOURCE_BINDING_BASE64": binding_base64,
                "SOURCE_BINDING_SHA256": binding_sha256,
            }, clear=True),
            patch.object(capacity_diagnostic.external_load, "RunnerCgroupSampler"),
            patch.object(
                capacity_diagnostic.load_runtime,
                "run_supervised",
                side_effect=capture_supervisor,
            ),
            self.assertRaises(StopBeforeNamespace),
        ):
            capacity_diagnostic.run_isolated_capacity_worker(
                stage_state={},
                capacity_config={"workload": capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD},
                worker_binding={},
                worker_report_path=Path("worker-report.json"),
                supervisor_report_path=Path("supervisor-report.json"),
                source_sha=source_sha,
                app_target_sha=app_target_sha,
                watcher=SimpleNamespace(worker_deadline_unix_ms=None),
                hide_ssh_material=lambda: None,
                restore_ssh_material=lambda: None,
                maximum_runtime_seconds=capacity_diagnostic.WORKER_RUNTIME_SECONDS_BY_WORKLOAD[
                    capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
                ],
                on_start_ms=now_ms + 1_000,
                on_end_ms=now_ms + 121_000,
            )

        self.assertTrue(captured["clear_worker_environment"])
        self.assertEqual(captured["env"], {
            "SOURCE_GIT_SHA": source_sha,
            "APP_TARGET_SHA": app_target_sha,
            "SOURCE_BINDING_BASE64": binding_base64,
            "SOURCE_BINDING_SHA256": binding_sha256,
        })

    def test_supervisor_stops_observer_session_before_terminal_exit_receipt(self) -> None:
        supervisor_source = (
            REPO_ROOT / "platform/tools/platform_production_external_fixture_qa.sh"
        ).read_text(encoding="utf-8")
        exit_trap = supervisor_source.split("write_supervisor_exit() {", 1)[1].split(
            "trap write_supervisor_exit EXIT", 1
        )[0]
        self.assertLess(
            exit_trap.index("platform_external_fixture_stop_observer_group"),
            exit_trap.index('record_progress "supervisor_exit"'),
        )
        self.assertIn('trap \'handle_supervisor_signal 143\' TERM', supervisor_source)
        self.assertIn('trap \'handle_supervisor_signal 130\' INT', supervisor_source)
        self.assertIn('"$SETSID" timeout --signal=TERM --kill-after=30s', supervisor_source)
        self.assertIn('observer_launch_in_progress=1', supervisor_source)
        self.assertIn('pending_supervisor_exit_status="$requested_status"', supervisor_source)
        self.assertIn('"$observer_stopped" == "1"', exit_trap)

        helper = str(OBSERVER_SHUTDOWN_HELPER)
        with tempfile.TemporaryDirectory() as temp_dir:
            script = textwrap.dedent(
                r"""
                set -euo pipefail
                source "$OBSERVER_SHUTDOWN_HELPER"
                event_path="$EVENT_PATH"
                observer_pid=""
                on_exit() {
                  trap '' INT TERM
                  if platform_external_fixture_stop_observer_group "$observer_pid" 1 1; then
                    observer_pid=""
                    printf 'terminal\n' >> "$event_path"
                  else
                    printf 'not_quiesced\n' >> "$event_path"
                  fi
                }
                trap on_exit EXIT
                trap 'exit 143' TERM
                setsid timeout --signal=TERM --kill-after=1s 60s bash -c '
                  event_path="$EVENT_PATH"
                  on_term() {
                    # Ignore a second TERM forwarded by timeout while recording the first.
                    trap "" TERM
                    printf "observer_stopped\n" >> "$event_path"
                    exit 0
                  }
                  if [[ "$IGNORE_TERM" == "1" ]]; then
                    trap "" TERM
                  else
                    trap on_term TERM
                  fi
                  : > "$READY_PATH"
                  while :; do sleep 0.05; done
                ' &
                observer_pid="$!"
                printf '%s\n' "$observer_pid" > "$PID_PATH"
                for _ in {1..100}; do
                  [[ -e "$READY_PATH" ]] && break
                  sleep 0.01
                done
                if [[ ! -e "$READY_PATH" ]]; then
                  printf 'observer did not install its TERM trap\n' >&2
                  exit 1
                fi
                kill -TERM "$$"
                """
            )
            for ignore_term in ("0", "1"):
                with self.subTest(observer_ignores_term=ignore_term == "1"):
                    case = Path(temp_dir) / ignore_term
                    case.mkdir()
                    event_path = case / "events"
                    pid_path = case / "observer-pid"
                    completed = subprocess.run(
                        ["/bin/bash", "-c", script],
                        env={
                            **os.environ,
                            "OBSERVER_SHUTDOWN_HELPER": helper,
                            "EVENT_PATH": str(event_path),
                            "PID_PATH": str(pid_path),
                            "READY_PATH": str(case / "observer-ready"),
                            "IGNORE_TERM": ignore_term,
                        },
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=8,
                    )
                    self.assertEqual(completed.returncode, 143, completed.stderr)
                    events = event_path.read_text(encoding="ascii").splitlines()
                    if ignore_term == "0":
                        # TERM reaches timeout and its child as a process-group
                        # signal; timeout may forward it to the child again.
                        # Check shutdown ordering, not callback multiplicity.
                        self.assertEqual(events[-1], "terminal")
                        self.assertGreaterEqual(events.count("observer_stopped"), 1)
                        self.assertTrue(all(event == "observer_stopped" for event in events[:-1]))
                    else:
                        self.assertEqual(events, ["terminal"])
                    observer_pid = pid_path.read_text(encoding="ascii").strip()
                    group_check = subprocess.run(
                        ["/bin/kill", "-0", "--", f"-{observer_pid}"],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=2,
                    )
                    self.assertNotEqual(group_check.returncode, 0)

        # The production timeout owns the ordinary TERM-ignoring observer
        # fallback (`--kill-after=30s`). Exercise the shutdown helper's own
        # fallback separately: a real session leader exits while a descendant
        # stays in its process group and ignores TERM.
        with tempfile.TemporaryDirectory() as temp_dir:
            event_path = Path(temp_dir) / "events"
            ready_path = Path(temp_dir) / "descendant-ready"
            script = textwrap.dedent(
                r"""
                set -euo pipefail
                source "$OBSERVER_SHUTDOWN_HELPER"
                setsid bash -c '
                  bash -c '\''trap "" TERM; : > "$READY_PATH"; while :; do sleep 0.05; done'\'' &
                  while [[ ! -e "$READY_PATH" ]]; do sleep 0.01; done
                  exit 0
                ' &
                observer_pid="$!"
                for _ in {1..100}; do
                  [[ -e "$READY_PATH" ]] && break
                  sleep 0.01
                done
                [[ -e "$READY_PATH" ]]
                kill -0 -- "-$observer_pid"
                printf 'group_live_before\n' >> "$EVENT_PATH"
                if platform_external_fixture_stop_observer_group "$observer_pid" 1 1; then
                  printf 'terminal\n' >> "$EVENT_PATH"
                else
                  printf 'not_quiesced\n' >> "$EVENT_PATH"
                fi
                """
            )
            completed = subprocess.run(
                ["/bin/bash", "-c", script],
                env={
                    **os.environ,
                    "OBSERVER_SHUTDOWN_HELPER": helper,
                    "EVENT_PATH": str(event_path),
                    "READY_PATH": str(ready_path),
                },
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                event_path.read_text(encoding="ascii").splitlines(),
                ["group_live_before", "terminal"],
            )

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = WORKFLOW.read_text(encoding="utf-8")
        cls.jobs = _jobs(cls.source)
        cls.canary_source = CANARY_WORKFLOW.read_text(encoding="utf-8")

    def test_tournament_lifecycle_requires_exact_dispatch_and_terminal_proofs(self) -> None:
        from tools.platform_workflow_input_guard import validate_external_payload
        from tools.platform_tournament_lifecycle_contract import validate_lifecycle_receipts

        profile = "tournament-lifecycle-10k-v1"
        validator = self.jobs["validate-external-inputs"]
        dispatch = _step_script(validator, "Reject invalid external-load dispatch before checkout")
        for key, value in {
            "cpu_diagnostic_pair": "false", "ssr_capacity_diagnostic_only": "false",
            "ssr_capacity_concurrency": "8", "ssr_capacity_workload": "authenticated_workspace_read_capacity_v1",
        }.items():
            dispatch = dispatch.replace("${{ inputs." + key + " }}", value)
        serialize = _step_script(validator, "Serialize the private external-load input")
        setup = _step_script(self.jobs["fixture-setup"], "Revalidate external handoff and exact target SHA")
        finalizer = self.jobs["fixture-finalize"]
        finalize = _step_script(finalizer, "Signal fixture completion and collect origin evidence")
        cleanup = _step_script(finalizer, "Exact cleanup of external fixture")
        self.assertIn('external-finalize --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT"', finalize)
        self.assertIn("env.LIFECYCLE_CLIENT_SKIPPED == 'true'", finalizer)
        self.assertNotIn("actions/checkout", finalizer)
        self.assertNotIn("actions/checkout", self.jobs["fixture-setup"])
        self.assertIn("FIXTURE_MANIFEST_SHA256=", self.jobs["load-client"])
        self.assertIn("validate_lifecycle_receipts(", self.jobs["evaluate-load"])
        manifest_sha = "b" * 64
        source = "a" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            private = root / "external-input"
            private.mkdir()
            payload_path = root / "platform-production-external-load-input.json"
            control = root / "platform-production-control-email"
            control.write_text("fixture-control@example.invalid\n", encoding="ascii")
            control.chmod(0o600)
            env = {
                "PATH": "/usr/bin:/bin", "RUNNER_TEMP": temporary,
                "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/dev",
                "GITHUB_RUN_ID": "123456", "GITHUB_RUN_ATTEMPT": "3", "RUN_ID": "123456",
                "PROFILE_ID": profile, "EXPECTED_PROFILE_ID": profile, "TARGET_SHA": source, "APP_TARGET_SHA": source,
                "QA_CONFIRMATION": "RUN-PRODUCTION-TOURNAMENT-LIFECYCLE-10K",
                "TIMEOUT_DIAGNOSTICS": "false", "CPU_DIAGNOSTIC_ONLY": "false",
                "SSR_CAPACITY_DIAGNOSTIC_ONLY": "false", "SSR_CAPACITY_CONCURRENCY": "8",
                "SSR_CAPACITY_WORKLOAD": "authenticated_workspace_read_capacity_v1",
                "PROFILE_SETUP_CONCURRENCY": "20", "PROFILE_TOURNAMENT_COUNT": "20", "PROFILE_USERS_PER_TOURNAMENT": "500",
                "SOURCE_BINDING_BASE64": "", "SOURCE_BINDING_SHA256": "", "LIFECYCLE_MANIFEST_SHA256": manifest_sha,
            }

            def execute(script, *, accepted=True, **changes):
                result = subprocess.run(
                    ["/bin/bash", "-euo", "pipefail", "-c", script], env={**env, **changes},
                    check=False, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
                self.assertNotIn("fixture-control", result.stdout + result.stderr)

            execute(dispatch)
            execute(dispatch, accepted=False, QA_CONFIRMATION="RUN-PRODUCTION-EXTERNAL-LOAD")
            execute(dispatch, accepted=False, PROFILE_ID="ready-vote-slo-v2")
            execute(dispatch, accepted=False, TIMEOUT_DIAGNOSTICS="true")
            execute(serialize, accepted=False, PROFILE_TOURNAMENT_COUNT="19")
            execute(serialize, accepted=False, GITHUB_RUN_ATTEMPT="0")
            execute(serialize)
            payload = json.loads(payload_path.read_bytes())
            self.assertEqual(validate_external_payload(payload), payload)
            self.assertNotIn("fixture_schedule", payload)
            self.assertEqual(payload["run_attempt"], "3")
            payload_path = payload_path.rename(private / payload_path.name)
            execute(setup)
            execute(setup, accepted=False, GITHUB_RUN_ATTEMPT="4")
            execute(setup, accepted=False, EXPECTED_PROFILE_ID="ready-vote-slo-v2")

            exit_check = finalize[finalize.index('exit_path="$artifact_dir/supervisor.exit"'):].split("break", 1)[0]
            for raw in (b"0\n", b"255\n", b"0", b"0\n\n", b"0\0\n", b"00\n", b"256\n"):
                (root / "supervisor.exit").write_bytes(raw)
                expected_status = {b"0\n": "0", b"255\n": "255"}.get(raw)
                execute(
                    'observer_ready=0; remote_status=1\n' + exit_check
                    + '\n[[ "$observer_ready" == "$EXPECTED_READY" && "$remote_status" == "$EXPECTED_STATUS" ]]',
                    artifact_dir=temporary, EXPECTED_STATUS=expected_status or "1",
                    EXPECTED_READY="0" if expected_status is None else "1",
                )

            binding = {
                "external_run_id": "123456", "external_run_attempt": "3", "source_git_sha": source,
                "app_target_sha": source, "source_binding_sha256": None, "fixture_manifest_sha256": manifest_sha,
            }
            counts = {
                "users": 10000, "sessions": 10000, "tournaments": 20, "min_revision": 64, "max_revision": 64,
                "completed": 20, "joins": 10000, "votes": 10000, "yes_votes": 10000, "teams": 1280,
                "members": 8960, "commitments": 8960, "active_commitments": 0, "matches": 1260, "decided": 1260,
            }
            matrix = root / "matrix-summary.json"
            matrix.write_text(json.dumps({"schema": 1, "passed": True, "lifecycle": {
                **binding, "fixture_kind": payload["fixture_kind"], "counts": counts,
            }}), encoding="ascii")
            proof = finalize.split("<<'PY' || finalize_status=1\n", 1)[1].split("\nPY", 1)[0]
            check = f"/usr/bin/python3 -I - {matrix} {payload_path} <<'PY'\n{proof}\nPY"
            execute(check)
            execute(check, accepted=False, GITHUB_RUN_ATTEMPT="2")
            execute(check, accepted=False, LIFECYCLE_MANIFEST_SHA256="f" * 64)
            clean = {
                "ok": True, "control_account_preserved": True, "markers": 1, "users_deleted": 10000,
                "tournaments_deleted": 20, "remaining_users": 0, "remaining_tournaments": 0,
                "remaining_sessions": 0, "remaining_audit_logs": 0,
                "read_models": {"keys_expected": 20_140, "keys_deleted": 72, "keys_remaining": 0},
            }
            cleanup_path = root / "cleanup-summary.json"
            raw = root / "source"
            project = cleanup.split("project_cleanup_summary() {", 1)[1].split("\nPY\n}", 1)[0]
            command = f"project_cleanup_summary() {{{project}\nPY\n}}\nproject_cleanup_summary {raw} {cleanup_path}"
            for change in (
                {"remaining_users": False}, {"users_deleted": 9999}, {"extra": "private"},
                {"read_models": {**clean["read_models"], "keys_expected": 80}},
                {"read_models": {**clean["read_models"], "keys_expected": 20_141}},
                {},
            ):
                raw.write_text(json.dumps({**clean, **change}), encoding="ascii")
                execute(command, accepted=not change)
            self.assertEqual(validate_lifecycle_receipts(matrix, cleanup_path, **binding), counts)

    def test_dag_has_explicit_result_barriers_and_always_cleanup(self) -> None:
        self.assertIn("needs.fixture-setup.result == 'success'", self.jobs["load-client"])
        self.assertIn("needs.validate-external-inputs.result == 'success'", self.jobs["load-client"])
        self.assertIn("if: ${{ always() }}", self.jobs["fixture-finalize"])
        self.assertIn("if: ${{ always() }}", self.jobs["evaluate-load"])
        self.assertIn("needs.fixture-setup.result", self.jobs["evaluate-load"])
        self.assertIn("needs.load-client.result", self.jobs["evaluate-load"])
        self.assertIn("needs.fixture-finalize.result", self.jobs["evaluate-load"])
        self.assertIn("needs.namespace-containment-barrier.outputs.namespace_closed_status", self.jobs["fixture-finalize"])
        pair = self.jobs["cpu-diagnostic-pair"]
        self.assertIn("needs.fixture-setup.result == 'success'", pair)
        self.assertIn("needs.load-client.result", pair)
        self.assertIn("Require closed matrix worker before the optional CPU pair", pair)
        self.assertNotIn("needs.namespace-containment-barrier", pair)
        self.assertIn("needs['cpu-diagnostic-pair']", self.jobs["namespace-containment-barrier"])
        pair_env = yaml.safe_load(self.source)["jobs"]["cpu-diagnostic-pair"]["env"]
        self.assertEqual(pair_env["SOURCE_GIT_SHA"], "${{ github.sha }}")
        self.assertEqual(pair_env["TARGET_SHA"], "${{ github.sha }}")
        self.assertEqual(
            pair_env["APP_TARGET_SHA"],
            "${{ needs.validate-external-inputs.outputs.app_target_sha }}",
        )
        dispatch_validation = self.jobs["validate-external-inputs"]
        self.assertIn(
            "false:authenticated-page-load-v1:RUN-PRODUCTION-EXTERNAL-LOAD:true",
            dispatch_validation,
        )
        self.assertNotIn(
            "false:*:RUN-PRODUCTION-EXTERNAL-LOAD:true", dispatch_validation
        )
        finalize_job = yaml.safe_load(self.source)["jobs"]["fixture-finalize"]
        self.assertIn("cpu-diagnostic-pair", finalize_job["needs"])
        self.assertIn("platform_cpu_diagnostic_pair.py parent", pair)
        self.assertIn("inputs.cpu_diagnostic_only != true", self.jobs["load-client"])
        self.assertIn("cpu_diagnostic_only:", self.source)
        self.assertIn("Evaluate typed CPU-only diagnostic without matrix credit", self.jobs["evaluate-load"])
        self.assertIn("Enforce CPU-only diagnostic and exact cleanup gates", self.jobs["evaluate-load"])
        self.assertRegex(
            self.jobs["evaluate-load"],
            r'cleanup\.get\("users_deleted"\)\s*!=\s*manifest\["user_count"\]',
        )
        self.assertRegex(
            self.jobs["evaluate-load"],
            r'cleanup\.get\("tournaments_deleted"\)\s*!=\s*manifest\["tournament_count"\]',
        )
        self.assertIn("inputs.cpu_diagnostic_only == true", self.jobs["namespace-containment-barrier"])
        self.assertIn("/external-client/external-load.json", self.jobs["namespace-containment-barrier"])
        self.assertIn("/cpu-diagnostic-report/cpu-diagnostic.json", self.jobs["namespace-containment-barrier"])
        self.assertNotIn('candidate_state', self.jobs["cpu-diagnostic-pair"].split("Project the CPU diagnostic report through its closed schema", 1)[1])
        self.assertIn("emergency/manual", self.jobs["namespace-containment-manual-barrier"])
        for name in ("Exact cleanup of external fixture", "Remove finalizer SSH material"):
            self.assertIn(f"- name: {name}", self.jobs["fixture-finalize"])
            step = self.jobs["fixture-finalize"].split(f"- name: {name}", 1)[1]
            self.assertIn("if: ${{ always() }}", step)

    def test_namespace_barrier_accepts_only_closed_typed_reports(self) -> None:
        """Run the workflow's actual barrier script against representative reports."""
        script = _step_script(
            self.jobs["namespace-containment-barrier"],
            "Enforce mandatory namespace closure before finalizer",
        )

        matrix_report = {
            "worker_report_schema": 2,
            "report_complete": True,
            "namespace_closed": True,
            "runtime_supervisor": {
                "isolation": "pid_namespace",
                "namespace_closed": True,
            },
        }
        cpu_report = {
            "fixture_kind": "cpu_diagnostic_only_v1",
            "namespace_closed": True,
            "capacity_slo_credit": False,
            "diagnostic_credit": False,
        }
        capacity_report = {
            "schema": 1,
            "workload": "authenticated_workspace_read_capacity_v1",
            "fixture_kind": "ssr_capacity_diagnostic_v1",
            "source_sha": "a" * 40,
            "app_target_sha": "b" * 40,
            "external_run_id": "12345",
            "external_run_attempt": "1",
            "report_complete": True,
            "namespace_closed": True,
            "matrix_credit": False,
            "slo_credit": False,
            "diagnostic_credit": False,
            "server_capacity_claim": None,
        }

        def evaluate(
            payload: dict[str, object], *, cpu_only: bool = False,
            capacity_only: bool = False,
            capacity_workload: str = "authenticated_workspace_read_capacity_v1",
        ) -> dict[str, str]:
            with tempfile.TemporaryDirectory() as temp_dir:
                temp = Path(temp_dir)
                report_dir_name = (
                    "cpu-diagnostic-report" if cpu_only else
                    "ssr-capacity-report" if capacity_only else "external-client"
                )
                report_dir = temp / report_dir_name
                report_dir.mkdir()
                report_name = (
                    "cpu-diagnostic.json" if cpu_only else
                    "ssr-capacity.json" if capacity_only else "external-load.json"
                )
                (report_dir / report_name).write_text(json.dumps(payload), encoding="utf-8")
                output_file = temp / "github-output"
                env = {
                    **os.environ,
                    "RUNNER_TEMP": str(temp),
                    "GITHUB_OUTPUT": str(output_file),
                    "EXPECTED_SSR_WORKLOAD": capacity_workload,
                    "EXPECTED_SOURCE_SHA": "a" * 40,
                    "EXPECTED_APP_TARGET_SHA": "b" * 40,
                    "EXPECTED_EXTERNAL_RUN_ID": "12345",
                    "EXPECTED_EXTERNAL_RUN_ATTEMPT": "1",
                }
                result = subprocess.run(
                    [
                        "/bin/bash",
                        "-euo",
                        "pipefail",
                        "-c",
                        script.replace(
                            "${{ inputs.cpu_diagnostic_only }}",
                            "true" if cpu_only else "false",
                        ).replace(
                            "${{ inputs.ssr_capacity_diagnostic_only }}",
                            "true" if capacity_only else "false",
                        ),
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return dict(
                    line.split("=", 1)
                    for line in output_file.read_text(encoding="utf-8").splitlines()
                )

        self.assertEqual(evaluate(matrix_report)["namespace_closed_status"], "0")
        self.assertEqual(
            evaluate({**matrix_report, "namespace_closed": False})["namespace_closed_status"],
            "1",
        )
        self.assertEqual(
            evaluate(
                {
                    **matrix_report,
                    "runtime_supervisor": {"isolation": "process_group", "namespace_closed": True},
                }
            )["namespace_closed_status"],
            "1",
        )
        self.assertEqual(evaluate(cpu_report, cpu_only=True)["namespace_closed_status"], "0")
        self.assertEqual(
            evaluate({**cpu_report, "capacity_slo_credit": True}, cpu_only=True)[
                "namespace_closed_status"
            ],
            "1",
        )
        self.assertEqual(
            evaluate(capacity_report, capacity_only=True)["namespace_closed_status"],
            "0",
        )
        self.assertEqual(
            evaluate({**capacity_report, "matrix_credit": True}, capacity_only=True)[
                "namespace_closed_status"
            ],
            "1",
        )
        html_capacity_report = {
            **capacity_report,
            "workload": "authenticated_html_ssr_capacity_v1",
            "fixture_kind": "ssr_html_capacity_diagnostic_v1",
        }
        self.assertEqual(
            evaluate(
                html_capacity_report,
                capacity_only=True,
                capacity_workload="authenticated_html_ssr_capacity_v1",
            )["namespace_closed_status"],
            "0",
        )
        self.assertEqual(
            evaluate(
                {**html_capacity_report, "source_sha": "c" * 40},
                capacity_only=True,
                capacity_workload="authenticated_html_ssr_capacity_v1",
            )["namespace_closed_status"],
            "1",
        )
        self.assertEqual(
            evaluate(
                html_capacity_report,
                capacity_only=True,
                capacity_workload="authenticated_workspace_read_capacity_v1",
            )["namespace_closed_status"],
            "1",
        )
        self.assertEqual(
            evaluate({
                "schema": 1,
                "event": "ssr_capacity_parent_fingerprint",
                "diagnostic_only": True,
                "status": "incomplete",
                "passed": False,
                "matrix_credit": False,
                "slo_credit": False,
                "diagnostic_credit": False,
            }, capacity_only=True)["namespace_closed_status"],
            "1",
        )

    def test_capacity_dispatch_runs_only_the_typed_client_and_14_user_fixture(self) -> None:
        validate = self.jobs["validate-external-inputs"]
        pair = self.jobs["cpu-diagnostic-pair"]
        load = self.jobs["load-client"]
        jobs = yaml.safe_load(self.source)["jobs"]
        evaluator = jobs["evaluate-load"]
        self.assertIn("cpu-diagnostic-pair", evaluator["needs"])
        self.assertEqual(evaluator["if"], "${{ always() }}")
        self.assertIn(
            "false:authenticated-page-load-v1:RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC:false:false:true",
            validate,
        )
        self.assertIn("inputs.ssr_capacity_diagnostic_only != true", load)
        self.assertIn("inputs.ssr_capacity_diagnostic_only == true", pair)
        self.assertIn("Run only the guarded SSR capacity diagnostic", pair)
        capacity_step = _step_script(pair, "Run only the guarded SSR capacity diagnostic")
        self.assertIn("--workload '${{ inputs.ssr_capacity_workload }}'", capacity_step)
        self.assertIn("--failure-report \"$RUNNER_TEMP/ssr-capacity-report/failure-fingerprint.json\"", capacity_step)
        self.assertIn("Publish the bound SSR capacity diagnostic fingerprint", pair)
        self.assertIn("platform-production-ssr-capacity-fingerprint-${{ github.run_id }}-${{ github.run_attempt }}", pair)
        self.assertIn("steps.ssr-capacity.outputs.capacity_status != '0'", pair)
        self.assertIn("steps.sanitize-ssr-capacity.outcome == 'failure'", pair)
        self.assertIn("if-no-files-found: ignore", pair)
        barrier = self.jobs["namespace-containment-barrier"]
        self.assertNotIn("ssr-capacity-fingerprint", barrier)
        self.assertIn("inputs.ssr_capacity_diagnostic_only != true", pair.split(
            "Run the fixed authenticated workspace CPU pair", 1
        )[1])
        self.assertIn("ssr_capacity_concurrency:", self.source)
        self.assertIn("ssr_capacity_workload:", self.source)
        self.assertIn("authenticated_html_ssr_capacity_v1", self.source)
        handoff_revalidation_steps = yaml.safe_load(self.source)["jobs"]["fixture-setup"]["steps"]
        revalidation_step = next(
            step for step in handoff_revalidation_steps
            if step.get("name") == "Revalidate external handoff and exact target SHA"
        )
        handoff_revalidation = revalidation_step["run"]
        self.assertEqual(
            revalidation_step["env"]["EXPECTED_SSR_WORKLOAD"],
            "$" + "{{ inputs.ssr_capacity_workload }}",
        )
        self.assertEqual(
            revalidation_step["env"]["EXPECTED_SSR_CONCURRENCY"],
            "$" + "{{ inputs.ssr_capacity_concurrency }}",
        )
        self.assertEqual(
            revalidation_step["env"]["EXPECTED_CPU_DIAGNOSTIC_ONLY"],
            "$" + "{{ inputs.cpu_diagnostic_only }}",
        )
        self.assertEqual(
            revalidation_step["env"]["EXPECTED_SSR_CAPACITY_DIAGNOSTIC_ONLY"],
            "$" + "{{ inputs.ssr_capacity_diagnostic_only }}",
        )
        finalizer_handoff = _step_script(
            self.jobs["fixture-finalize"], "Revalidate finalizer handoffs",
        )
        finalizer_env = yaml.safe_load(self.source)["jobs"]["fixture-finalize"]["env"]
        self.assertEqual(
            finalizer_env["SSR_CAPACITY_CONCURRENCY"],
            "${{ inputs.ssr_capacity_concurrency }}",
        )
        self.assertEqual(
            finalizer_env["SSR_CAPACITY_WORKLOAD"],
            "${{ inputs.ssr_capacity_workload }}",
        )
        command_prefix = (
            '/usr/bin/python3 - "$input_path" "$TARGET_SHA" "$APP_TARGET_SHA" '
            '"$GITHUB_RUN_ID" "$RUNNER_TEMP/external-client/timeout-diagnostic-ids.json" '
            '"$RUNNER_TEMP/external-client/timeout-diagnostic-ids.remote.json" <<\'PY\'\n'
        )
        self.assertIn(command_prefix, finalizer_handoff)
        finalizer_python = finalizer_handoff.split(command_prefix, 1)[1].split("\nPY", 1)[0]
        target_sha = "a" * 40

        def run_finalizer_handoff(payload: dict[str, object], *, workload: str, concurrency: str) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory(prefix="ssr-finalizer-handoff-") as temp_dir:
                root = Path(temp_dir)
                handoff_path = root / "handoff.json"
                handoff_path.write_text(json.dumps(payload), encoding="utf-8")
                ids_path = root / "ids.json"
                remote_ids_path = root / "ids.remote.json"
                return subprocess.run(
                    [sys.executable, "-", str(handoff_path), target_sha, target_sha,
                     "12345", str(ids_path), str(remote_ids_path)],
                    input=finalizer_python, text=True, capture_output=True, check=False,
                    env={
                        **os.environ,
                        "SSR_CAPACITY_DIAGNOSTIC_ONLY": "true",
                        "SSR_CAPACITY_WORKLOAD": workload,
                        "SSR_CAPACITY_CONCURRENCY": concurrency,
                    },
                )

        html_handoff: dict[str, object] = {
            "schema": "1", "confirmation": "RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
            "target_sha": target_sha, "control_email": "operator@example.test",
            "setup_concurrency": "8", "run_id": "12345", "profile": "external-vote",
            "tournament_count": "1", "users_per_tournament": "14",
            "timeout_diagnostics": "false", "fixture_kind": "ssr_html_capacity_diagnostic_v1",
            "ssr_capacity_concurrency": "8",
            "ssr_capacity_workload": "authenticated_html_ssr_capacity_v1",
        }
        revalidation_command = (
            '/usr/bin/python3 - "$RUNNER_TEMP/external-input/platform-production-external-load-input.json" '
            '"$TARGET_SHA" "$RUN_ID" "$APP_TARGET_SHA" <<\'PY\'\n'
        )
        self.assertIn(revalidation_command, handoff_revalidation)
        revalidation_python = handoff_revalidation.split(
            revalidation_command, 1,
        )[1].split("\nPY", 1)[0]

        def run_input_handoff(
            payload: dict[str, object], *, workload: str, concurrency: str,
            ssr_selected: bool = True,
        ) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory(prefix="ssr-input-handoff-") as temp_dir:
                handoff_path = Path(temp_dir) / "handoff.json"
                handoff_path.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-", str(handoff_path), target_sha, "12345", target_sha],
                    input=revalidation_python, text=True, capture_output=True, check=False,
                    env={
                        **os.environ,
                        "EXPECTED_CPU_DIAGNOSTIC_ONLY": "false",
                        "EXPECTED_SSR_CAPACITY_DIAGNOSTIC_ONLY": str(ssr_selected).lower(),
                        "EXPECTED_SSR_WORKLOAD": workload,
                        "EXPECTED_SSR_CONCURRENCY": concurrency,
                    },
                )

        self.assertEqual(
            run_input_handoff(
                html_handoff, workload="authenticated_html_ssr_capacity_v1", concurrency="8",
            ).returncode,
            0,
        )
        self.assertNotEqual(
            run_input_handoff(
                html_handoff, workload="authenticated_workspace_read_capacity_v1", concurrency="8",
            ).returncode,
            0,
        )
        mismatched_workload = dict(html_handoff)
        mismatched_workload["ssr_capacity_workload"] = "authenticated_workspace_read_capacity_v1"
        self.assertNotEqual(
            run_input_handoff(
                mismatched_workload,
                workload="authenticated_html_ssr_capacity_v1", concurrency="8",
            ).returncode,
            0,
        )
        wrong_concurrency = dict(html_handoff)
        wrong_concurrency["ssr_capacity_concurrency"] = "16"
        self.assertNotEqual(
            run_input_handoff(
                wrong_concurrency, workload="authenticated_html_ssr_capacity_v1", concurrency="8",
            ).returncode,
            0,
        )
        valid_external_handoff = {
            key: value for key, value in html_handoff.items()
            if key not in {"ssr_capacity_concurrency", "ssr_capacity_workload"}
        }
        valid_external_handoff["fixture_kind"] = "external_load"
        self.assertNotEqual(
            run_input_handoff(
                valid_external_handoff,
                workload="authenticated_html_ssr_capacity_v1", concurrency="8",
            ).returncode,
            0,
        )
        self.assertNotEqual(
            run_input_handoff(
                html_handoff,
                workload="authenticated_html_ssr_capacity_v1", concurrency="8",
                ssr_selected=False,
            ).returncode,
            0,
        )
        accepted_html = run_finalizer_handoff(
            html_handoff, workload="authenticated_html_ssr_capacity_v1", concurrency="8",
        )
        self.assertEqual(accepted_html.returncode, 0, accepted_html.stderr)
        mismatched_finalizer_concurrency = dict(html_handoff)
        mismatched_finalizer_concurrency["ssr_capacity_concurrency"] = "16"
        rejected_finalizer_concurrency = run_finalizer_handoff(
            mismatched_finalizer_concurrency,
            workload="authenticated_html_ssr_capacity_v1", concurrency="8",
        )
        self.assertNotEqual(rejected_finalizer_concurrency.returncode, 0)
        mismatched_finalizer_fixture = dict(html_handoff)
        mismatched_finalizer_fixture["fixture_kind"] = "ssr_capacity_diagnostic_v1"
        mismatched_finalizer_fixture.pop("ssr_capacity_workload")
        rejected_finalizer_fixture = run_finalizer_handoff(
            mismatched_finalizer_fixture,
            workload="authenticated_html_ssr_capacity_v1", concurrency="8",
        )
        self.assertNotEqual(rejected_finalizer_fixture.returncode, 0)
        missing_html_binding = dict(html_handoff)
        missing_html_binding.pop("ssr_capacity_workload")
        rejected_missing_html_binding = run_finalizer_handoff(
            missing_html_binding, workload="authenticated_html_ssr_capacity_v1", concurrency="8",
        )
        self.assertNotEqual(rejected_missing_html_binding.returncode, 0)
        mismatched_html_binding = dict(html_handoff)
        mismatched_html_binding["ssr_capacity_workload"] = "authenticated_workspace_read_capacity_v1"
        rejected_mismatched_html_binding = run_finalizer_handoff(
            mismatched_html_binding, workload="authenticated_html_ssr_capacity_v1", concurrency="8",
        )
        self.assertNotEqual(rejected_mismatched_html_binding.returncode, 0)
        self.assertIn('default: "8"', self.source)
        self.assertIn('options:\n          - "8"\n          - "16"\n          - "32"\n          - "64"', self.source)
        self.assertIn("--concurrency '${{ inputs.ssr_capacity_concurrency }}'", pair)
        serialize = _step_script(
            validate, "Serialize the private external-load input"
        )
        self.assertIn('payload["ssr_capacity_concurrency"] = ssr_concurrency', serialize)
        self.assertIn('payload["ssr_capacity_workload"] = ssr_workload', serialize)
        barrier = self.jobs["namespace-containment-barrier"]
        self.assertIn('EXPECTED_SSR_WORKLOAD: ${{ inputs.ssr_capacity_workload }}', barrier)
        self.assertIn('EXPECTED_SOURCE_SHA: ${{ github.sha }}', barrier)
        self.assertIn('EXPECTED_APP_TARGET_SHA: ${{ needs.validate-external-inputs.outputs.app_target_sha }}', barrier)
        self.assertIn('payload.get("workload") != expected_workload', barrier)
        self.assertIn('payload.get("fixture_kind") != expected_fixture', barrier)
        self.assertIn('payload.get("source_sha") != os.environ.get("EXPECTED_SOURCE_SHA")', barrier)
        self.assertNotIn("platform_external_load.py", pair)
        self.assertIn('if diagnostic and timeout != "false":', validate)
        self.assertIn('fixture_tournaments = "1" if diagnostic else tournaments', validate)
        self.assertIn('fixture_users = "14" if diagnostic else users', validate)
        self.assertIn('"tournament_count": fixture_tournaments', validate)
        self.assertIn('"users_per_tournament": fixture_users', validate)
        self.assertIn('"ssr_html_capacity_composite_diagnostic_v1" if ssr_only == "true"', validate)

        guard_script = _step_script(
            validate, "Reject invalid external-load dispatch before checkout"
        ).replace("${{ inputs.cpu_diagnostic_pair }}", "false").replace(
            "${{ inputs.ssr_capacity_diagnostic_only }}", "true"
        ).replace(
            "${{ inputs.ssr_capacity_concurrency }}", "8"
        ).replace(
            "${{ inputs.ssr_capacity_workload }}", "authenticated_workspace_read_capacity_v1"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            env = {
                **os.environ,
                "GITHUB_EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF": "refs/heads/dev",
                "TARGET_SHA": "a" * 40,
                "TIMEOUT_DIAGNOSTICS": "false",
                "PROFILE_ID": "authenticated-page-load-v1",
                "QA_CONFIRMATION": "RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
                "CPU_DIAGNOSTIC_ONLY": "false",
                "RUNNER_TEMP": temp_dir,
            }
            accepted = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", guard_script],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            accepted_16_script = guard_script.replace("SSR_CAPACITY_CONCURRENCY='8'", "SSR_CAPACITY_CONCURRENCY='16'")
            accepted_16 = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", accepted_16_script],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(accepted_16.returncode, 0, accepted_16.stderr)
            html_32_script = guard_script.replace(
                "SSR_CAPACITY_WORKLOAD='authenticated_workspace_read_capacity_v1'",
                "SSR_CAPACITY_WORKLOAD='authenticated_html_ssr_capacity_v1'",
            ).replace("SSR_CAPACITY_CONCURRENCY='8'", "SSR_CAPACITY_CONCURRENCY='32'")
            html_32 = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", html_32_script],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(html_32.returncode, 0, html_32.stderr)
            workspace_32 = guard_script.replace(
                "SSR_CAPACITY_CONCURRENCY='8'", "SSR_CAPACITY_CONCURRENCY='32'"
            )
            rejected_workspace_32 = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", workspace_32],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(rejected_workspace_32.returncode, 0)
            non_ssr_16_script = accepted_16_script.replace(
                "SSR_CAPACITY_DIAGNOSTIC_ONLY='true'", "SSR_CAPACITY_DIAGNOSTIC_ONLY='false'"
            )
            non_ssr_16 = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", non_ssr_16_script],
                env={**env, "QA_CONFIRMATION": "RUN-PRODUCTION-EXTERNAL-LOAD"},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(non_ssr_16.returncode, 0)
            rejected = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", guard_script],
                env={**env, "QA_CONFIRMATION": "RUN-PRODUCTION-EXTERNAL-LOAD"},
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(rejected.returncode, 0)
        self._assert_load_manifest_consumer_contract()

    def test_ssr_concurrency_survives_checked_out_validator_environment(self) -> None:
        """The SSR input must cross the validator's explicit env -i boundary."""
        workflow = yaml.safe_load(self.source)
        job_env = workflow["jobs"]["validate-external-inputs"]["env"]
        self.assertEqual(
            job_env["SSR_CAPACITY_CONCURRENCY"],
            "${{ inputs.ssr_capacity_concurrency }}",
        )
        self.assertEqual(
            job_env["SSR_CAPACITY_WORKLOAD"],
            "${{ inputs.ssr_capacity_workload }}",
        )

        validate_step = _step_script(
            self.jobs["resolve-load-source-and-profile"],
            "Validate and export the exact load profile",
        )
        self.assertIn('SSR_CAPACITY_CONCURRENCY="$SSR_CAPACITY_CONCURRENCY"', validate_step)
        self.assertIn('SSR_CAPACITY_WORKLOAD="$SSR_CAPACITY_WORKLOAD"', validate_step)
        self.assertIn("platform_load.py validate --profile", validate_step)
        serialize_step = _step_script(
            self.jobs["validate-external-inputs"],
            "Serialize the private external-load input",
        )
        self.assertIn('payload["ssr_capacity_concurrency"] = ssr_concurrency', serialize_step)
        self.assertIn('payload["ssr_capacity_workload"] = ssr_workload', serialize_step)

        with tempfile.TemporaryDirectory(prefix="external-load-ssr-env-") as temp_dir:
            probe = subprocess.run(
                [
                    "/bin/bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    'env -i PATH=/usr/bin:/bin SSR_CAPACITY_CONCURRENCY="$SSR_CAPACITY_CONCURRENCY" '
                    'SSR_CAPACITY_WORKLOAD="$SSR_CAPACITY_WORKLOAD" /usr/bin/python3 -c '
                    + "'import os; print(os.environ[\"SSR_CAPACITY_CONCURRENCY\"])'",
                ],
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "RUNNER_TEMP": temp_dir,
                    "TARGET_SHA": "a" * 40,
                    "APP_TARGET_SHA": "a" * 40,
                    "GITHUB_RUN_ID": "40118074720",
                    "SSR_CAPACITY_CONCURRENCY": "8",
                    "SSR_CAPACITY_WORKLOAD": "authenticated_workspace_read_capacity_v1",
                },
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(probe.stdout.strip(), "8")

    def _assert_load_manifest_consumer_contract(self) -> None:
        step = _step_script(
            self.jobs["load-client"], "Validate exact fixture descriptor and decrypted manifest"
        )
        self.assertIn("platform_fixture_credential_transport.py validate-descriptor", step)
        self.assertIn('"$GITHUB_RUN_ID" --attempt "$GITHUB_RUN_ATTEMPT"', step)
        self.assertIn('"$TARGET_SHA" --app-sha "$APP_TARGET_SHA"', step)
        self.assertIn("platform_load.py export-source-binding-env", step)
        self.assertIn('--input-handoff "$descriptor" --manifest "$manifest"', step)
        self.assertIn('--runner-sha "$TARGET_SHA" --app-target-sha "$APP_TARGET_SHA"', step)
        self.assertLess(
            step.index("validate-descriptor"), step.index("export-source-binding-env")
        )

    def test_every_authoritative_status_is_consumed_by_the_gate(self) -> None:
        gate = self.jobs["evaluate-load"].split("- name: Enforce external load", 1)[1]
        statuses = (
            "needs.validate-external-inputs.result",
            "needs.fixture-setup.result",
            "needs.fixture-setup.outputs.setup_status",
            "needs.fixture-setup.outputs.ssh_cleanup_status",
            "needs.load-client.result",
            "needs.load-client.outputs.load_status",
            "needs.load-client.outputs.candidate_state",
            "needs.load-client.outputs.report_ready",
            "needs.namespace-containment-barrier.result",
            "needs.namespace-containment-barrier.outputs.namespace_closed_status",
            "needs.namespace-containment-manual-barrier.result",
            "needs.namespace-containment-manual-barrier.outputs.manual_required",
            "needs.fixture-finalize.result",
            "needs.fixture-finalize.outputs.remote_status",
            "needs.fixture-finalize.outputs.observer_ready",
            "needs.fixture-finalize.outputs.finalize_status",
            "needs.fixture-finalize.outputs.cleanup_status",
            "needs.fixture-finalize.outputs.cleanup_remote_diagnostic_status",
            "needs.fixture-finalize.outputs.cleanup_remote_dispatch_exit_code",
            "needs.fixture-finalize.outputs.cleanup_remote_stage",
            "needs.fixture-finalize.outputs.cleanup_remote_child_state",
            "needs.fixture-finalize.outputs.cleanup_remote_child_exit",
            "needs.fixture-finalize.outputs.cleanup_remote_stdout_eof",
            "needs.fixture-finalize.outputs.cleanup_remote_timed_out",
            "needs.fixture-finalize.outputs.cleanup_exports_status",
            "needs.fixture-finalize.outputs.ssh_cleanup_status",
            "needs.fixture-finalize.outputs.cleanup_identity_status",
            "needs.fixture-finalize.outputs.handoff_status",
            "needs.fixture-finalize.outputs.candidate_artifact_status",
            "steps.verify-evaluator-artifacts.outputs.candidate_artifact_status",
            "steps.verify-evaluator-artifacts.outputs.origin_artifact_status",
            "steps.evaluate-load.outputs.evaluation_status",
            "steps.evaluate-load.outputs.acceptance_status",
            "steps.sanitize.outputs.sanitizer_status",
        )
        for status in statuses:
            with self.subTest(status=status):
                self.assertIn(status, gate)

    def test_fixture_commit_without_any_candidate_job_allows_exact_finalizer_cleanup(self) -> None:
        workflow = yaml.safe_load(self.source)
        finalizer = workflow["jobs"]["fixture-finalize"]
        cleanup_route = (
            "needs.fixture-setup.outputs.setup_status == '0'",
            "needs.fixture-setup.outputs.manifest_ready == '1'",
            "needs.load-client.result == 'skipped'",
            "needs['cpu-diagnostic-pair'].result == 'skipped'",
        )
        for step_name in (
            "Stage the fixture-only finalizer identity",
            "Revalidate finalizer handoffs",
            "Exact cleanup of external fixture",
        ):
            step = next(step for step in finalizer["steps"] if step.get("name") == step_name)
            condition = step.get("if", "")
            for fragment in cleanup_route:
                with self.subTest(step=step_name, condition=fragment):
                    self.assertIn(fragment, condition)
            self.assertIn("inputs.cpu_diagnostic_only == true", condition)
            self.assertIn("inputs.ssr_capacity_diagnostic_only == true", condition)

        ssh_step = next(
            step for step in finalizer["steps"]
            if step.get("name") == "Configure finalizer SSH"
        )
        self.assertIn(
            "steps.revalidate-finalizer.outputs.cleanup_identity_status == '0'",
            ssh_step.get("if", ""),
        )

        def may_cleanup(*, diagnostic, setup, manifest, load, pair, namespace_closed):
            return namespace_closed or (
                diagnostic and setup == "0" and manifest == "1"
                and load == "skipped" and pair == "skipped"
            )

        self.assertTrue(may_cleanup(
            diagnostic=True, setup="0", manifest="1", load="skipped",
            pair="skipped", namespace_closed=False,
        ))
        self.assertTrue(may_cleanup(
            diagnostic=False, setup="0", manifest="1", load="failure",
            pair="skipped", namespace_closed=True,
        ))
        for update in (
            {"diagnostic": False},
            {"setup": "1"},
            {"manifest": "0"},
            {"load": "success"},
            {"load": "failure"},
            {"pair": "success"},
            {"pair": "failure"},
        ):
            state = {
                "diagnostic": True, "setup": "0", "manifest": "1",
                "load": "skipped", "pair": "skipped", "namespace_closed": False,
            }
            state.update(update)
            with self.subTest(disallowed=update):
                self.assertFalse(may_cleanup(**state))

        def may_configure_ssh(*, cleanup_identity_status):
            return may_cleanup(
                diagnostic=True,
                setup="0",
                manifest="1",
                load="skipped",
                pair="skipped",
                namespace_closed=False,
            ) and cleanup_identity_status == "0"

        self.assertTrue(may_configure_ssh(cleanup_identity_status="0"))
        self.assertFalse(may_configure_ssh(cleanup_identity_status="1"))
        self.assertFalse(may_configure_ssh(cleanup_identity_status=""))
        self._check_private_ready_stop()

    def _check_private_ready_stop(self) -> None:
        finalizer = self.jobs["fixture-finalize"]
        signal = _step_script(finalizer, "Signal fixture completion and collect origin evidence")
        cleanup = _step_script(finalizer, "Exact cleanup of external fixture")
        gate = cleanup.split('if [[ "$CLEANUP_IDENTITY_STATUS" == 0', 1)[1].split("; then", 1)[0]
        self.assertIn("SUPERVISOR_STOPPED: ${{ steps.external-finalize.outputs.recovery_stopped }}", finalizer)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            inputs = root / "external-input"
            inputs.mkdir()
            payload = inputs / "platform-production-external-load-input.json"
            payload.write_text("{}")
            for name in ("config", "id_ed25519"):
                (root / name).write_text("synthetic")
            output = root / "output"
            env = dict(
                PATH="/usr/bin:/bin", RUNNER_TEMP=temporary, GITHUB_RUN_ID="123456", GITHUB_RUN_ATTEMPT="1",
                PROFILE_ID="ready-vote-slo-v2", PRIVATE_RECOVERY="ready", HOST_TOOLS_SHA="a" * 40,
                SSH_DIR=temporary, GITHUB_OUTPUT=str(output), HANDOFF_STATUS="0", TIMEOUT_DIAGNOSTICS="false",
                PROD_SSH_HOST="test.invalid", PROD_SSH_USER="synthetic", CLEANUP_IDENTITY_STATUS="0",
                input_path=str(payload), ssh_dir=temporary,
            )
            stubs = """
                ssh() { [[ "${!#}" == external-finalize ]] || exit 81; return "$SIGNAL_EXIT"; }
                scp() { [[ "${!#}" == */supervisor.exit ]] || exit 82; printf '%s\\n' "$MARKER" > "${!#}"; }
            """
            for status, marker, stopped in (("0", "0", "1"), ("0", "2", "1"), ("0", "02", "0"), ("1", "0", "0")):
                output.write_text("")
                result = subprocess.run(
                    ["/bin/bash", "-c", stubs + signal], check=False, capture_output=True, timeout=5,
                    env=dict(env, SIGNAL_EXIT=status, MARKER=marker),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("recovery_stopped=" + stopped, output.read_text())
                self.assertIn("observer_ready=0", output.read_text())
                self.assertIn("finalize_status=1", output.read_text())
                allowed = subprocess.run(
                    ["/bin/bash", "-c", '[[ "$CLEANUP_IDENTITY_STATUS" == 0' + gate],
                    env=dict(env, SUPERVISOR_STOPPED=stopped), check=False, capture_output=True, timeout=5,
                )
                self.assertEqual(allowed.returncode == 0, stopped == "1", allowed.stderr)

    def test_fault_injection_truth_table_rejects_each_phase_failure(self) -> None:
        passing = {
            "validate_result": "success",
            "setup_result": "success",
            "setup_status": "0",
            "setup_ssh_cleanup_status": "0",
            "load_result": "success",
            "load_status": "0",
            "candidate_state": "produced",
            "report_ready": "1",
            "namespace_barrier_result": "success",
            "namespace_closed_status": "0",
            "manual_barrier_result": "success",
            "manual_required": "0",
            "finalize_result": "success",
            "remote_status": "0",
            "observer_ready": "1",
            "finalize_status": "0",
            "cleanup_status": "0",
            "cleanup_remote_diagnostic_status": "0",
            "cleanup_remote_dispatch_exit_code": "0",
            "cleanup_remote_stage": "complete",
            "cleanup_remote_child_state": "exited",
            "cleanup_remote_child_exit": "0",
            "cleanup_remote_stdout_eof": "true",
            "cleanup_remote_timed_out": "false",
            "cleanup_exports_status": "0",
            "ssh_cleanup_status": "0",
            "cleanup_identity_status": "0",
            "handoff_status": "0",
            "candidate_artifact_status": "0",
            "origin_artifact_status": "0",
            "evaluation_status": "0",
            "acceptance_status": "accepted",
            "sanitizer_status": "0",
        }
        self.assertTrue(_pass_truth_table(passing))
        for key in passing:
            with self.subTest(fault=key):
                faulted = dict(passing)
                faulted[key] = (
                    "failure"
                    if key.endswith("result")
                    else ("0" if passing[key] == "1" else "1")
                )
                self.assertFalse(_pass_truth_table(faulted))
        missing_finalizer_cleanup = dict(passing)
        missing_finalizer_cleanup["ssh_cleanup_status"] = ""
        self.assertFalse(_pass_truth_table(missing_finalizer_cleanup))

    def test_failed_handoff_still_requires_cleanup_and_cleanup_failure_dominates(self) -> None:
        passing = {
            "validate_result": "success",
            "setup_result": "success",
            "setup_status": "0",
            "setup_ssh_cleanup_status": "0",
            "load_result": "success",
            "load_status": "0",
            "candidate_state": "produced",
            "report_ready": "1",
            "namespace_barrier_result": "success",
            "namespace_closed_status": "0",
            "manual_barrier_result": "success",
            "manual_required": "0",
            "finalize_result": "success",
            "remote_status": "0",
            "observer_ready": "1",
            "finalize_status": "0",
            "cleanup_status": "0",
            "cleanup_remote_diagnostic_status": "0",
            "cleanup_remote_dispatch_exit_code": "0",
            "cleanup_remote_stage": "complete",
            "cleanup_remote_child_state": "exited",
            "cleanup_remote_child_exit": "0",
            "cleanup_remote_stdout_eof": "true",
            "cleanup_remote_timed_out": "false",
            "cleanup_exports_status": "0",
            "ssh_cleanup_status": "0",
            "cleanup_identity_status": "0",
            "handoff_status": "0",
            "candidate_artifact_status": "0",
            "origin_artifact_status": "0",
            "evaluation_status": "0",
            "acceptance_status": "accepted",
            "sanitizer_status": "0",
        }
        failed_handoff = dict(passing)
        failed_handoff["handoff_status"] = "1"
        self.assertFalse(_pass_truth_table(failed_handoff))
        failed_cleanup = dict(failed_handoff)
        failed_cleanup["cleanup_status"] = "1"
        self.assertFalse(_pass_truth_table(failed_cleanup))

        finalizer = self.jobs["fixture-finalize"]
        cleanup = finalizer.split("- name: Exact cleanup of external fixture", 1)[1].split(
            "- name: Remove untrusted origin transport logs", 1
        )[0]
        self.assertIn("cleanup_identity_status", cleanup)
        self.assertNotIn('HANDOFF_STATUS" == 0', cleanup)
        self.assertIn('external-cleanup --run-attempt "$GITHUB_RUN_ATTEMPT"', cleanup)
        self.assertIn("external-cleanup --run-attempt", cleanup)
        self.assertIn("--profile-id \"$PROFILE_ID\"", cleanup)
        self.assertIn("external-cleanup-exports <", cleanup)
        self.assertIn("cleanup_status=1", cleanup)
        self.assertIn("cleanup_remote_diagnostic_status", cleanup)

    def _check_private_ready_receipt(self, workflow, projection, sanitizer) -> None:
        jobs = workflow["jobs"]
        revalidate = next(step for step in jobs["fixture-setup"]["steps"] if step.get("id") == "validate-setup")
        self.assertEqual(
            revalidate["env"]["PRIVATE_READY_ELIGIBLE"],
            "${{ github.run_attempt == '1' && inputs.confirmation == 'RUN-PRODUCTION-EXTERNAL-LOAD' && "
            "!inputs.timeout_diagnostics && (!inputs.cpu_diagnostic_pair || inputs.profile_id == 'authenticated-page-load-v1') "
            "&& !inputs.cpu_diagnostic_only && !inputs.ssr_capacity_diagnostic_only }}",
        )
        client_guard = jobs["load-client"]["if"]
        self.assertIn("needs.fixture-setup.result == 'success' &&", client_guard)
        self.assertIn("needs.fixture-setup.outputs.private_ready_descriptor != ''", client_guard)
        self.assertEqual(
            jobs["fixture-setup"]["outputs"]["private_ready_descriptor"],
            "${{ steps.describe-fixture.outputs.private_ready_descriptor }}",
        )
        for job in ("fixture-finalize", "evaluate-load"):
            self.assertEqual(
                jobs[job]["env"]["PRIVATE_READY_DESCRIPTOR"],
                "${{ needs.fixture-setup.outputs.private_ready_descriptor }}",
            )
        setup = next(step for step in jobs["fixture-setup"]["steps"] if step.get("id") == "describe-fixture")
        describe = setup["run"].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        project = projection.split("project_cleanup_summary() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        runner, app = "a" * 40, "b" * 40
        noop = {
            "schema": 1, "binding_mode": "verified-noop", "runner_sha": runner, "app_target_sha": app,
            "baseline_identity": {
                "schema": 1, "source_sha": app, "release_slug": "gha-123456-1-" + app[:12],
                "release_json_sha256": "c" * 64, "current_link_dev": 100, "current_link_ino": 101,
                "release_dev": 100, "release_ino": 102, "pending_operation": False,
            },
            "receipt_document_sha256": "e" * 64, "receipt_artifact_id": "456789",
            "receipt_artifact_name": "platform-production-noop-source-receipt-123456-2",
            "receipt_artifact_digest": "sha256:" + "d" * 64, "receipt_archive_sha256": "d" * 64,
            "cumulative_manifest_sha256": "f" * 64,
            "source_security_run_id": "234567", "source_security_run_attempt": "1",
            "autodeploy_run_id": "345678", "autodeploy_run_attempt": "3",
            "production_deploy_run_id": "123456", "production_deploy_run_attempt": "2",
        }
        for count, profile, source in (
            (1, "ready-vote-slo-v2", None), (40, "ready-vote-saturation-ramp-v4", noop),
        ):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                inputs = root / "external-input"
                inputs.mkdir(mode=0o700)
                payload = inputs / "platform-production-external-load-input.json"
                descriptor = inputs / "fixture-descriptor.json"
                manifest, output = root / "manifest", root / "output"
                raw, projected, matrix = root / "raw", root / "cleanup", root / "matrix"
                matrix.write_text('{"passed":true}')
                target = app if source else runner
                env = {
                    "RUNNER_TEMP": temporary, "GITHUB_OUTPUT": str(output), "PROFILE_ID": profile,
                    "GITHUB_RUN_ID": "123456", "GITHUB_RUN_ATTEMPT": "3", "SOURCE_GIT_SHA": runner,
                    "TARGET_SHA": runner, "APP_TARGET_SHA": target, "TIMEOUT_DIAGNOSTICS": "false",
                    "CPU_DIAGNOSTIC_ONLY": "false", "SSR_CAPACITY_DIAGNOSTIC_ONLY": "false",
                }

                def check(code, *paths, valid=True, **changes):
                    result = subprocess.run(
                        [sys.executable, "-I", "-B", "-c", code, *paths], cwd=REPO_ROOT, env=env | changes,
                        capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode == 0, valid, result.stderr)
                    self.assertNotIn("fixture-control", result.stdout + result.stderr)

                sample = _fixture_descriptor(
                    run_id="123456", attempt="3", runner_sha=runner, app_sha=target, binding=source,
                )
                handoff = {
                    **sample["input"], "control_email": "fixture-control@example.invalid",
                    "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD", "setup_concurrency": "20",
                    "tournament_count": str(count), "users_per_tournament": "500",
                }
                population = {
                    **sample["manifest"], "tournaments": [{"user_count": 500}] * count, "users": [{}] * (count * 500),
                }
                args = payload, manifest, descriptor, "123456", "3", runner, target
                for bad_input, bad_manifest in (
                    (handoff, dict(population, users=population["users"][:-1])),
                    (dict(handoff, confirmation="RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS"), population),
                ):
                    payload.write_text(json.dumps(bad_input))
                    manifest.write_text(json.dumps(bad_manifest))
                    check(describe, *args, valid=False)
                    self.assertFalse(output.exists())
                    self.assertFalse(descriptor.exists())
                payload.write_text(json.dumps(handoff))
                manifest.write_text(json.dumps(population))
                check(describe, *args)
                proof = output.read_text().strip()
                self.assertRegex(proof, r"^private_ready_descriptor=[0-9a-f]{64}:[0-9a-f]{64}$")
                env["PRIVATE_READY_DESCRIPTOR"] = proof.split("=", 1)[1]
                keys = 1_007 * count
                cache = {"keys_expected": keys, "keys_deleted": 73, "keys_remaining": 0}
                clean = {
                    "ok": True, "control_account_preserved": True, "markers": 1,
                    "users_deleted": count * 500, "tournaments_deleted": count, "read_models": cache,
                    "remaining_users": 0, "remaining_tournaments": 0, "remaining_sessions": 0, "remaining_audit_logs": 0,
                }
                raw.write_text(json.dumps(clean))
                check(project, raw, projected)
                self.assertEqual(json.loads(projected.read_text()), clean)
                check(sanitizer, matrix, projected)
                if count == 1:
                    continue
                self.assertEqual(keys, 40_280)
                for change in (
                    {"markers": True}, {"users_deleted": 0}, {"tournaments_deleted": 39},
                    {"remaining_sessions": False}, {"remaining_audit_logs": 1}, {"remaining_tournaments": 1},
                    {"remaining_users": 0.0}, {"partial_run_root_removed": True}, {"already_cleaned": True},
                    {"extra": "fixture-control"}, {"control_account_preserved": 1},
                    {"read_models": {**cache, "keys_expected": 20_140}},
                    {"read_models": {**cache, "keys_deleted": keys + 1}},
                    {"read_models": {**cache, "keys_remaining": False}},
                    {"read_models": {**cache, "keys_remaining": 1}},
                    {"read_models": {**cache, "extra": 0}},
                ):
                    raw.write_text(json.dumps(clean | change))
                    check(project, raw, projected, valid=False)
                    self.assertFalse(json.loads(projected.read_text())["ok"])
                    self.assertNotIn("fixture-control", projected.read_text())
                    check(sanitizer, matrix, raw, valid=False)
                raw.write_text('{"ok":false,' + json.dumps(clean)[1:])
                check(project, raw, projected, valid=False)
                check(sanitizer, matrix, raw, valid=False)
                raw.write_text(json.dumps(clean))
                for drift in (
                    dict(GITHUB_RUN_ATTEMPT="4"), dict(APP_TARGET_SHA=runner), dict(PROFILE_ID="ready-vote-slo-v2"),
                    dict(PRIVATE_READY_DESCRIPTOR=""), dict(TIMEOUT_DIAGNOSTICS="true"),
                    dict(CPU_DIAGNOSTIC_ONLY="true"), dict(SSR_CAPACITY_DIAGNOSTIC_ONLY="true"),
                    dict(PROFILE_ID="read-mix-concurrency-ramp-v1"),
                ):
                    check(project, raw, projected, valid=False, **drift)
                    check(sanitizer, matrix, raw, valid=False, **drift)
                for change in (
                    dict(confirmation="RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS"), dict(tournament_count="1"),
                    dict(fixture_schedule="read-mix-concurrency-ramp-v1"), dict(timeout_diagnostics="true"),
                ):
                    payload.write_text(json.dumps(handoff | change))
                    check(project, raw, projected, valid=False)
                mutated = json.loads(descriptor.read_text())
                mutated["manifest"]["sha256"] = "0" * 64
                descriptor.write_text(json.dumps(mutated))
                check(sanitizer, matrix, raw, valid=False)
                # The trusted setup scope precedes seeding and the descriptor.
                setup_check = _step_script(self.jobs["fixture-setup"], "Revalidate external handoff and exact target SHA")
                setup_code = setup_check.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
                recovery = dict(
                    GITHUB_RUN_ATTEMPT="1", EXPECTED_PROFILE_ID=profile, PRIVATE_READY_ELIGIBLE="true",
                    PRIVATE_READY_DESCRIPTOR="", GITHUB_STEP_SUMMARY=str(root / "summary"),
                )
                output.unlink()
                payload.write_text(json.dumps(handoff))
                check(setup_code, payload, runner, "123456", target, **recovery)
                self.assertRegex(output.read_text().strip(), r"^private_ready_handoff=[0-9a-f]{64}$")
                recovery["PRIVATE_READY_HANDOFF"] = output.read_text().strip().split("=", 1)[1]
                partial = dict(recovery, PRIVATE_RECOVERY="partial")
                ready = dict(recovery, PRIVATE_RECOVERY="ready")
                revalidate = _step_script(self.jobs["fixture-finalize"], "Revalidate finalizer handoffs")
                identity = revalidate.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
                control = root / "platform-production-control-email"
                control.write_text(handoff["control_email"] + "\n")
                control.chmod(0o600)
                reduced = root / "cleanup-identity"
                check(identity, reduced, payload, runner, target, "123456", **partial)
                self.assertEqual(json.loads(reduced.read_bytes())["load_run_id"], "123456")
                reduced.unlink()
                for change in (
                    dict(tournament_count="1"), dict(profile="other"), dict(control_email="other@example.invalid"),
                    dict(timeout_diagnostics="true"), dict(confirmation="RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS"),
                    dict(fixture_schedule="read-mix-concurrency-ramp-v1"),
                ):
                    payload.write_text(json.dumps(handoff | change))
                    check(identity, reduced, payload, runner, target, "123456", valid=False, **ready)
                    self.assertFalse(reduced.exists())
                payload.write_text(json.dumps(handoff))
                check(identity, reduced, payload, runner, target, "123456", **ready)
                raw.write_text(json.dumps(clean))
                check(project, raw, projected, **ready)
                check(sanitizer, matrix, projected, valid=False, **ready)
                partial_clean = dict(clean, users_deleted=500, tournaments_deleted=0,
                                     read_models=dict(cache, keys_expected=1_000))
                raw.write_text(json.dumps(partial_clean))
                check(project, raw, projected, valid=False, **ready)
                check(project, raw, projected, **partial)
                check(sanitizer, matrix, projected, valid=False, **partial)
                for drift in (dict(users_deleted=499), dict(tournaments_deleted=1), dict(read_models=cache)):
                    raw.write_text(json.dumps(partial_clean | drift))
                    check(project, raw, projected, valid=False, **partial)
                empty = dict(clean, users_deleted=0, tournaments_deleted=0,
                             read_models=dict(cache, keys_expected=0, keys_deleted=0))
                raw.write_text(json.dumps(empty))
                check(project, raw, projected, valid=False, **partial)
                raw.write_text(json.dumps(dict(empty, already_cleaned=True)))
                check(project, raw, projected, **partial)
                root_only = dict(ok=True, markers=0, users_deleted=0, tournaments_deleted=0,
                                 control_account_preserved=True, partial_run_root_removed=True)
                raw.write_text(json.dumps(root_only))
                check(project, raw, projected, **partial)
                self.assertEqual(json.loads(projected.read_text()), root_only)
                check(sanitizer, matrix, projected, valid=False, **partial)
                check(project, raw, projected, valid=False, **ready)
                check(project, raw, projected, valid=False)
                for change in (
                    dict(PRIVATE_READY_HANDOFF="f" * 64), dict(GITHUB_RUN_ATTEMPT="2"),
                    dict(PRIVATE_READY_DESCRIPTOR=env["PRIVATE_READY_DESCRIPTOR"]),
                    dict(CPU_DIAGNOSTIC_ONLY="true"), dict(TIMEOUT_DIAGNOSTICS="true"),
                ):
                    check(project, raw, projected, valid=False, **(partial | change))
                for change in (
                    dict(markers=1), dict(markers=False), dict(users_deleted=500), dict(tournaments_deleted=1),
                    dict(partial_run_root_removed=False), dict(already_cleaned=True), dict(read_models=empty["read_models"]),
                    dict(control_account_preserved=False), dict(ok=False), dict(remaining_users=0),
                ):
                    raw.write_text(json.dumps(root_only | change))
                    check(project, raw, projected, valid=False, **partial)
                summary = (root / "summary").read_text()
                self.assertIn("500 users, 0 tournaments and 1000 keys", summary)
                self.assertIn("Partial run root removed. Zero markers and no data deleted.", summary)
                self.assertIn("No load credit", summary)
                self.assertNotIn("fixture-control", summary)

    def test_cleanup_evidence_flows_through_origin_archive_and_sanitizer(self) -> None:
        workflow = yaml.safe_load(self.source)
        finalizer = workflow["jobs"]["fixture-finalize"]
        cleanup_step = next(
            step for step in finalizer["steps"]
            if step.get("name") == "Exact cleanup of external fixture"
        )
        publish_step = next(
            step for step in finalizer["steps"]
            if step.get("name") == "Publish origin evidence"
        )
        evaluator = workflow["jobs"]["evaluate-load"]
        sanitize_step = next(
            step for step in evaluator["steps"]
            if step.get("name") == "Sanitize external evidence"
        )
        enforce_step = next(
            step for step in evaluator["steps"]
            if step.get("name") == "Enforce external load and exact cleanup gates"
        )
        self.assertIn('cleanup.get("control_account_preserved") is not True', sanitize_step["run"])

        import re

        sanitizer_match = re.search(
            r'/usr/bin/python3 - "\$RUNNER_TEMP/external-evidence/matrix-summary\.json" '
            r'"\$RUNNER_TEMP/external-evidence/cleanup-summary\.json" <<\'PY\'\n(.*?)\n\s*PY',
            sanitize_step["run"],
            flags=re.DOTALL,
        )
        self.assertIsNotNone(sanitizer_match)
        self._check_private_ready_receipt(workflow, cleanup_step["run"], sanitizer_match.group(1))
        scheduled = {
            "PROFILE_ID": "read-mix-concurrency-ramp-v1", "TIMEOUT_DIAGNOSTICS": "false",
            "CPU_DIAGNOSTIC_ONLY": "false", "SSR_CAPACITY_DIAGNOSTIC_ONLY": "false",
        }
        with tempfile.TemporaryDirectory(prefix="external-load-final-cleanup-guard-") as temporary:
            root = Path(temporary)
            matrix_path = root / "matrix.json"
            cleanup_path = root / "cleanup.json"
            matrix_path.write_text('{"passed":true}\n', encoding="utf-8")
            script = sanitizer_match.group(1)  # type: ignore[union-attr]
            accepted = {
                "ok": True,
                "control_account_preserved": True,
            }
            cleanup_path.write_text(json.dumps(accepted), encoding="utf-8")
            self.assertEqual(
                subprocess.run(
                    [sys.executable, "-c", script, str(matrix_path), str(cleanup_path)],
                    env={**os.environ, **scheduled},
                    capture_output=True,
                    check=False,
                ).returncode,
                0,
            )
            for invalid_cleanup in (
                {"ok": True, "control_account_preserved": False},
                {"ok": True, "control_account_preserved": None},
                {"ok": True},
            ):
                cleanup_path.write_text(json.dumps(invalid_cleanup), encoding="utf-8")
                with self.subTest(cleanup=invalid_cleanup):
                    self.assertNotEqual(
                        subprocess.run(
                            [sys.executable, "-c", script, str(matrix_path), str(cleanup_path)],
                            env={**os.environ, **scheduled},
                            capture_output=True,
                            check=False,
                        ).returncode,
                        0,
                    )

        with tempfile.TemporaryDirectory(prefix="external-load-cleanup-evidence-") as temporary:
            root = Path(temporary)
            runner_temp = root / "runner"
            evidence = runner_temp / "external-evidence"
            client = runner_temp / "external-client"
            external_input = runner_temp / "external-input"
            ssh_dir = runner_temp / "ssh"
            fake_bin = root / "bin"
            for directory in (evidence, client, external_input, ssh_dir, fake_bin):
                directory.mkdir(parents=True, exist_ok=True)
            (external_input / "platform-production-external-load-cleanup.json").write_text(
                "{}\n", encoding="utf-8"
            )
            (ssh_dir / "config").write_text("Host fixture\n", encoding="ascii")
            (ssh_dir / "id_ed25519").write_text("synthetic key placeholder\n", encoding="ascii")
            for name, payload in {
                "matrix-summary.json": {"schema": 1, "passed": True},
                "server-observability.json": {"schema": 1},
                "timeout-diagnostics.json": {"schema": 1},
            }.items():
                (evidence / name).write_text(json.dumps(payload) + "\n", encoding="utf-8")
            (evidence / "canonical.log").write_text(
                "ORIGIN_FINALIZE status=success\n", encoding="utf-8"
            )

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/python3\n"
                "import os, sys\n"
                "if any('external-cleanup-exports' in arg for arg in sys.argv):\n"
                "    raise SystemExit(0)\n"
                "if any('external-cleanup' in arg for arg in sys.argv):\n"
                "    print('RETAINED_CLEANUP_DIAGNOSTIC schema=2 stage=complete dispatcher_exit=0 child_state=exited child_exit=0 stdout_eof=true timed_out=false source_sha=' + os.environ['TARGET_SHA'] + ' app_sha=' + os.environ['APP_TARGET_SHA'] + ' run_id=' + os.environ['GITHUB_RUN_ID'] + ' run_attempt=' + os.environ['GITHUB_RUN_ATTEMPT'] + ' load_run_id=' + os.environ['GITHUB_RUN_ID'] + ' profile=' + os.environ['PROFILE_ID'])\n"
                "    raise SystemExit(0)\n"
                "raise SystemExit(91)\n",
                encoding="ascii",
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/python3\n"
                "import json, os, sys\n"
                "from pathlib import Path\n"
                "source, destination = sys.argv[-2:]\n"
                "target = Path(destination)\n"
                "if source.endswith('/cleanup-summary.json'):\n"
                "    target.write_text(json.dumps({'schema':1,'ok':True,'markers':1,'users_deleted':2,'tournaments_deleted':1,'control_account_preserved':True}) + '\\n')\n"
                "elif source.endswith('/canonical.log') and os.environ.get('OMIT_CLEANUP_LOG') != '1':\n"
                "    target.write_text('EXTERNAL_CLEANUP status=success\\n')\n"
                "else:\n"
                "    raise SystemExit(1)\n",
                encoding="ascii",
            )
            (fake_bin / "ssh").chmod(0o755)
            (fake_bin / "scp").chmod(0o755)
            cleanup_output = root / "cleanup-output"
            cleanup_output.touch()
            summary = root / "step-summary"
            summary.touch()
            cleanup_env = {
                **os.environ,
                "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(cleanup_output),
                "GITHUB_STEP_SUMMARY": str(summary),
                "GITHUB_RUN_ID": "123456789",
                "GITHUB_RUN_ATTEMPT": "1",
                "TARGET_SHA": "a" * 40,
                "APP_TARGET_SHA": "b" * 40,
                **scheduled,
                "HOST_TOOLS_SHA": "a" * 40,
                "CLEANUP_IDENTITY_STATUS": "0",
                "PROD_SSH_USER": "fixture-user",
                "PROD_SSH_HOST": "fixture-host",
                "SSH_DIR": str(ssh_dir),
            }
            cleanup_result = subprocess.run(
                ["/bin/bash", "-e", "-o", "pipefail", "-c", cleanup_step["run"]],
                cwd=REPO_ROOT,
                env=cleanup_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cleanup_result.returncode, 0, cleanup_result.stderr)
            cleanup_outputs = cleanup_output.read_text(encoding="utf-8")
            self.assertIn("cleanup_status=0", cleanup_outputs)
            self.assertIn("cleanup_exports_status=0", cleanup_outputs)
            self.assertIn("cleanup_remote_child_state=exited", cleanup_outputs)
            self.assertIn("cleanup_remote_stdout_eof=true", cleanup_outputs)
            self.assertIn("cleanup_remote_diagnostic_status=0", cleanup_outputs)
            self.assertTrue((evidence / "cleanup-canonical.log").is_file())
            self.assertFalse((evidence / "cleanup-canonical.raw").exists())

            # Build a synthetic origin ZIP from the exact paths declared by the
            # upload step, then consume that transport as the evaluator does.
            upload_paths = publish_step["with"]["path"].splitlines()
            artifact_names = [
                Path(path.replace("${{ runner.temp }}/external-evidence/", "")).as_posix()
                for path in upload_paths
            ]
            self.assertIn("cleanup-canonical.log", artifact_names)
            for name in artifact_names:
                self.assertTrue((evidence / name).is_file(), name)
            self.assertEqual(publish_step["with"]["if-no-files-found"], "error")
            origin_zip = root / "origin.zip"
            with zipfile.ZipFile(origin_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for name in artifact_names:
                    archive.write(evidence / name, name)

            def run_evaluator(evaluator_root: Path, *, omit_cleanup: bool) -> tuple[int, str]:
                evaluator_temp = evaluator_root / "runner"
                evaluator_evidence = evaluator_temp / "external-evidence"
                evaluator_client = evaluator_temp / "external-client"
                evaluator_evidence.mkdir(parents=True)
                evaluator_client.mkdir(parents=True)
                with zipfile.ZipFile(origin_zip) as archive:
                    archive.extractall(evaluator_evidence)
                (evaluator_client / "external-load.json").write_text("{}\n", encoding="utf-8")
                (evaluator_client / "client-raw.log").write_text(
                    "CLIENT_RESULT status=success\n", encoding="utf-8"
                )
                if omit_cleanup:
                    (evaluator_evidence / "cleanup-canonical.log").unlink()
                github_output = evaluator_root / "github-output"
                github_output.touch()
                result = subprocess.run(
                    ["/bin/bash", "-e", "-o", "pipefail", "-c", sanitize_step["run"]],
                    cwd=REPO_ROOT,
                    env={
                        **os.environ,
                        "RUNNER_TEMP": str(evaluator_temp),
                        "GITHUB_OUTPUT": str(github_output),
                        **scheduled,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                output = github_output.read_text(encoding="utf-8")
                status_match = re.findall(r"(?m)^sanitizer_status=(\d+)$", output)
                self.assertTrue(status_match, output)
                return int(status_match[-1]), output

            success_root = root / "success-evaluator"
            success_root.mkdir()
            sanitizer_status, _ = run_evaluator(success_root, omit_cleanup=False)
            self.assertEqual(sanitizer_status, 0)
            public_cleanup = success_root / "runner/external-evidence/cleanup-canonical.log"
            self.assertTrue(public_cleanup.is_file())
            self.assertNotIn("EXTERNAL_CLEANUP", public_cleanup.read_text(encoding="utf-8"))

            def enforce_with_sanitizer_status(status: int, cwd: Path) -> subprocess.CompletedProcess[str]:
                script = re.sub(
                    r"\$\{\{\s*(.*?)\s*\}\}",
                    lambda match: (
                        "accepted"
                        if match.group(1).endswith("acceptance_status")
                        else "pending_origin"
                        if match.group(1).endswith("candidate_state")
                        else "complete"
                        if match.group(1).endswith("cleanup_remote_stage")
                        else "exited"
                        if match.group(1).endswith("cleanup_remote_child_state")
                        else "true"
                        if match.group(1).endswith("cleanup_remote_stdout_eof")
                        else "false"
                        if match.group(1).endswith("cleanup_remote_timed_out")
                        else "1"
                        if match.group(1).endswith(("report_ready", "observer_ready"))
                        else "success"
                        if match.group(1).endswith(".result")
                        else str(status)
                        if match.group(1).endswith("sanitizer_status")
                        else "0"
                    ),
                    enforce_step["run"],
                )
                return subprocess.run(
                    ["/bin/bash", "-euo", "pipefail", "-c", script],
                    cwd=cwd,
                    env={**os.environ, "BASH_ENV": "/dev/null"},
                    capture_output=True,
                    text=True,
                    check=False,
                )

            passing_gate = enforce_with_sanitizer_status(0, REPO_ROOT)
            self.assertEqual(passing_gate.returncode, 0, passing_gate.stderr)

            missing_root = root / "missing-evaluator"
            missing_root.mkdir()
            missing_status, _ = run_evaluator(missing_root, omit_cleanup=True)
            self.assertEqual(missing_status, 1)
            failed_gate = enforce_with_sanitizer_status(1, REPO_ROOT)
            self.assertNotEqual(failed_gate.returncode, 0)
            self.assertIn("External evidence projection/sanitizer failed.", failed_gate.stderr)

    def test_handoffs_bind_run_attempt_sha_and_archive_digest(self) -> None:
        self.assertIn("GITHUB_RUN_ATTEMPT", self.source)
        self.assertIn('workflow_run.get("id") != int(run_id)', self.source)
        self.assertIn('workflow_run.get("head_sha") != target_sha', self.source)
        for artifact in (
            "platform-production-external-load-private-input-${{ github.run_id }}-${{ github.run_attempt }}",
            "platform-production-external-load-encrypted-manifest-${{ github.run_id }}-${{ github.run_attempt }}",
            "platform-production-external-load-client-${{ github.run_id }}-${{ github.run_attempt }}",
            "platform-production-external-load-origin-${{ github.run_id }}-${{ github.run_attempt }}",
        ):
            self.assertIn(artifact, self.source)
        self.assertNotIn("platform-production-external-load-input-${{ github.run_id }}", self.source)
        self.assertNotIn("platform-production-external-load-manifest-${{ github.run_id }}", self.source)
        self.assertNotIn("ARTIFACT_DIGEST", self.source)
        self.assertNotIn("artifact-digest", self.source)
        self.assertNotIn("needs.fixture-setup.outputs.manifest_artifact_digest", self.source)
        self.assertEqual(self.source.count('expected_digest = payload.get("digest")'), 4)
        self.assertIn('re.fullmatch(r"sha256:[0-9a-f]{64}", expected_digest)', self.source)
        self.assertIn('actual_digest != expected_digest.removeprefix("sha256:")', self.source)
        self.assertIn("if-no-files-found: error", self.source)

    def test_metadata_digest_verifiers_accept_producer_metadata_and_reject_mismatches(self) -> None:
        blocks = re.findall(
            r"(?m)^[ \t]+import hashlib\n(?P<script>.*?)(?=^[ \t]+PY$)",
            self.source,
            re.DOTALL,
        )
        scripts = [
            "import hashlib\n" + textwrap.dedent(block)
            for block in blocks
            if "metadata_path, archive_path, artifact_id, artifact_name, run_id, target_sha = sys.argv[1:]" in block
        ]
        self.assertEqual(len(scripts), 4)

        archive_bytes = b"synthetic artifact bytes bound to the API metadata"
        expected_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
        metadata = {
            "id": 4815162342,
            "name": "platform-production-external-load-manifest-123456789-3",
            "expired": False,
            "digest": expected_digest,
            "workflow_run": {"id": 123456789, "head_sha": "a" * 40},
        }

        with tempfile.TemporaryDirectory() as temporary_dir:
            metadata_path = Path(temporary_dir) / "metadata.json"
            archive_path = Path(temporary_dir) / "artifact.zip"

            for index, script in enumerate(scripts):
                with self.subTest(verifier_index=index):
                    def run(payload: dict[str, object], archive: bytes = archive_bytes) -> subprocess.CompletedProcess[str]:
                        metadata_path.write_text(json.dumps(payload), encoding="utf-8")
                        archive_path.write_bytes(archive)
                        return subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                script,
                                str(metadata_path),
                                str(archive_path),
                                "4815162342",
                                "platform-production-external-load-manifest-123456789-3",
                                "123456789",
                                "a" * 40,
                            ],
                            capture_output=True,
                            text=True,
                            check=False,
                        )

                    self.assertEqual(run(metadata).returncode, 0)
                    mutations = (
                        {"id": 4815162343},
                        {"name": "platform-production-external-load-manifest-123456789-2"},
                        {"expired": True},
                        {"digest": "sha256:" + "A" * 64},
                        {"digest": None},
                        {"workflow_run": {"id": 123456788, "head_sha": "a" * 40}},
                        {"workflow_run": {"id": 123456789, "head_sha": "b" * 40}},
                    )
                    for mutation in mutations:
                        altered = copy.deepcopy(metadata)
                        altered.update(mutation)
                        self.assertNotEqual(run(altered).returncode, 0)
                    self.assertNotEqual(run(metadata, archive_bytes + b"tampered").returncode, 0)

    def test_fixture_setup_handoff_verifier_executes_archive_digest_check(self) -> None:
        step = _step_script(
            self.jobs["fixture-setup"],
            "Verify exact external-load handoff artifact",
        )
        match = re.search(
            r'/usr/bin/python3 - .*?<<\'PY\'\n(?P<script>.*?)\nPY(?:\n|$)',
            step,
            re.DOTALL,
        )
        self.assertIsNotNone(match, "fixture setup has no exact artifact verifier")
        script = textwrap.dedent(match.group("script"))
        archive_bytes = b"synthetic exact external-load handoff archive"
        digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
        metadata = {
            "id": 4815162342,
            "name": "platform-production-external-load-input-123456789-3",
            "expired": False,
            "digest": digest,
            "workflow_run": {"id": 123456789, "head_sha": "a" * 40},
        }

        with tempfile.TemporaryDirectory(prefix="external-load-input-digest-") as temporary:
            root = Path(temporary)
            metadata_path = root / "metadata.json"
            archive_path = root / "handoff.zip"
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            archive_path.write_bytes(archive_bytes)

            def verify() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        script,
                        str(metadata_path),
                        str(archive_path),
                        "4815162342",
                        "platform-production-external-load-input-123456789-3",
                        "123456789",
                        "a" * 40,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            self.assertEqual(verify().returncode, 0)
            archive_path.write_bytes(archive_bytes + b"tampered")
            self.assertNotEqual(verify().returncode, 0)

    def test_fixture_setup_transports_attempt_and_fails_closed_after_launch_error(self) -> None:
        """Run the extracted workflow SSH command through the real dispatcher CLI."""
        script = _step_script(
            self.jobs["fixture-setup"], "Prepare external fixture with ephemeral SSH"
        )
        script = script.replace("'${{ inputs.cpu_diagnostic_only }}'", "true")
        script = script.replace("'${{ inputs.ssr_capacity_diagnostic_only }}'", "false")
        self.assertIn(
            'external-fixture --run-id "$GITHUB_RUN_ID" --run-attempt "$GITHUB_RUN_ATTEMPT"',
            script,
        )

        ssh_program = textwrap.dedent(
            '''\
            #!/usr/bin/python3
            import json, os, sys
            from pathlib import Path
            sys.path.insert(0, os.environ["PLATFORM_ROOT"])
            from tools import platform_workflow_remote_dispatch as dispatcher
            args = sys.argv[1:]
            host_index = next(i for i, value in enumerate(args) if value == "fixture-user@fixture-host")
            remote = args[host_index + 1:]
            if remote[:3] != ["/usr/bin/python3.12", "-I", "-B"]:
                raise SystemExit(97)
            os.environ.pop("GITHUB_RUN_ATTEMPT", None)
            helper_dir = Path(os.environ["HELPER_DIR"])
            dispatcher.ACTIVE_TOOLS_DIR = helper_dir
            dispatcher.EXTERNAL_HELPER = helper_dir / "platform_production_external_fixture_qa.sh"
            dispatcher.SUDO = "/usr/bin/sudo"
            class Pipe:
                def write(self, data):
                    if os.environ.get("MOCK_BROKEN_PIPE") == "1":
                        raise BrokenPipeError
                    return len(data)
                def flush(self): pass
                def close(self): pass
            class Process:
                pid = 4567
                stdin = Pipe()
            def popen(command, **kwargs):
                Path(os.environ["POpen_MARKER"]).write_text("yes", encoding="ascii")
                attempt_index = command.index("--run-attempt")
                Path(os.environ["HELPER_ATTEMPT"]).write_text(command[attempt_index + 1], encoding="ascii")
                fixture_index = command.index("--fixture-kind") if "--fixture-kind" in command else None
                fixture_value = command[fixture_index + 1] if fixture_index is not None else "external_load"
                Path(os.environ["HELPER_FIXTURE_KIND"]).write_text(fixture_value, encoding="ascii")
                Path(os.environ["HELPER_FIXTURE_KIND_OPTION"]).write_text(
                    "present" if fixture_index is not None else "absent", encoding="ascii"
                )
                return Process()
            dispatcher.subprocess.Popen = popen
            dispatcher._terminate_process_group = lambda process: None
            rc = dispatcher.main(remote[4:])
            payload = json.loads(Path(os.environ["INPUT_PATH"]).read_text(encoding="utf-8"))
            capture = {
                "mode": remote[4],
                "run_id": remote[6] if len(remote) > 6 else None,
                "run_attempt": remote[8] if len(remote) > 8 else None,
                "payload_run_id_matches": payload.get("run_id") == (remote[6] if len(remote) > 6 else None),
                "helper_fixture_kind": Path(os.environ["HELPER_FIXTURE_KIND"]).read_text(encoding="ascii") if Path(os.environ["HELPER_FIXTURE_KIND"]).exists() else None,
                "helper_fixture_kind_option": Path(os.environ["HELPER_FIXTURE_KIND_OPTION"]).read_text(encoding="ascii") if Path(os.environ["HELPER_FIXTURE_KIND_OPTION"]).exists() else None,
                "rc": rc,
                "popen_called": Path(os.environ["POpen_MARKER"]).exists(),
            }
            Path(os.environ["SSH_CAPTURE"]).write_text(json.dumps(capture), encoding="ascii")
            raise SystemExit(rc)
            '''
        )
        scp_program = textwrap.dedent(
            '''\
            #!/usr/bin/python3
            import os, sys
            from pathlib import Path
            source, destination = sys.argv[-2:]
            with Path(os.environ["SCP_REQUESTS"]).open("a", encoding="ascii") as stream:
                stream.write(source.rsplit("/", 1)[-1] + "\\n")
            if source.endswith("/supervisor.exit"):
                marker = os.environ.get("MOCK_MARKER", "missing")
                if marker == "missing": raise SystemExit(1)
                Path(destination).write_bytes({"nonzero": b"2\\n", "stale": b"2\\n", "zero": b"0\\n", "invalid": b"02\\n"}[marker])
                raise SystemExit(0)
            if os.environ.get("MOCK_MARKER") == "stale": raise SystemExit(1)
            Path(destination).write_bytes(b"ready")
            raise SystemExit(0)
            '''
        )
        payload = {
            "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD", "schema": "1",
            "target_sha": "a" * 40, "control_email": "control@example.invalid",
            "setup_concurrency": "8", "run_id": "123456", "profile": "external-vote",
            "tournament_count": "1", "users_per_tournament": "14",
            "timeout_diagnostics": "false",
            "fixture_kind": "external_load",
        }

        with tempfile.TemporaryDirectory(prefix="external-fixture-transport-") as temporary:
            root = Path(temporary)
            helper_dir = root / "helpers"
            helper_dir.mkdir(mode=0o700)
            helper = helper_dir / "platform_production_external_fixture_qa.sh"
            helper.write_text("#!/bin/sh\\n", encoding="ascii")
            helper.chmod(0o700)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name, source in (("ssh", ssh_program), ("scp", scp_program)):
                path = bin_dir / name
                path.write_text(source, encoding="utf-8")
                path.chmod(0o700)
            sleep = bin_dir / "sleep"
            sleep.write_text("#!/bin/sh\\nexit 0\\n", encoding="ascii")
            sleep.chmod(0o700)
            ssh_dir = root / "ssh"
            ssh_dir.mkdir(mode=0o700)
            (ssh_dir / "config").write_text("Host fixture-host\\n", encoding="ascii")
            (ssh_dir / "id_ed25519").write_text("test key material\\n", encoding="ascii")
            input_dir = root / "external-input"
            input_dir.mkdir(mode=0o700)
            input_path = input_dir / "platform-production-external-load-input.json"
            input_path.write_text(json.dumps(payload), encoding="ascii")

            def run_case(attempt: str, pipe: bool, marker: str = "missing", *, private=False):
                case = root / f"case-{attempt}-{pipe}-{marker}-{private}"
                case.mkdir(mode=0o700)
                env = {
                    **os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin",
                    "PLATFORM_ROOT": str(REPO_ROOT / "platform"),
                    "HELPER_DIR": str(helper_dir), "INPUT_PATH": str(input_path),
                    "RUNNER_TEMP": str(root), "SSH_DIR": str(ssh_dir),
                    "PROD_SSH_USER": "fixture-user", "PROD_SSH_HOST": "fixture-host",
                    "GITHUB_RUN_ID": "123456", "GITHUB_RUN_ATTEMPT": attempt,
                    "GITHUB_OUTPUT": str(case / "github-output"),
                    "MOCK_BROKEN_PIPE": "1" if pipe else "0", "MOCK_MARKER": marker,
                    "POpen_MARKER": str(case / "popen-called"),
                    "HELPER_ATTEMPT": str(case / "helper-attempt"),
                    "HELPER_FIXTURE_KIND": str(case / "helper-fixture-kind"),
                    "HELPER_FIXTURE_KIND_OPTION": str(case / "helper-fixture-kind-option"),
                    "SSH_CAPTURE": str(case / "ssh-capture.json"),
                    "SCP_REQUESTS": str(case / "scp-requests"),
                }
                command = script
                if private:
                    env["PRIVATE_READY_HANDOFF"] = "b" * 64
                    command = script.replace("( true == true || false == true", "( false == true || false == true")
                    self.assertNotEqual(command, script)
                result = subprocess.run(
                    ["/bin/bash", "-c", command], env=env, capture_output=True,
                    text=True, check=False, timeout=5,
                )
                capture_path = case / "ssh-capture.json"
                capture = json.loads(capture_path.read_text(encoding="ascii")) if capture_path.exists() else {}
                request_path = case / "scp-requests"
                requests = request_path.read_text(encoding="ascii").splitlines() if request_path.exists() else []
                output = (case / "github-output").read_text(encoding="ascii") if (case / "github-output").exists() else ""
                return result, capture, requests, output

            success, capture, requests, output = run_case("1", False)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(capture["mode"], "external-fixture")
            self.assertEqual(capture["run_id"], "123456")
            self.assertEqual(capture["run_attempt"], "1")
            self.assertEqual(capture["helper_fixture_kind"], "external_load")
            self.assertEqual(capture["helper_fixture_kind_option"], "absent")
            self.assertTrue(capture["payload_run_id_matches"])
            self.assertEqual(capture["rc"], 0)
            self.assertTrue(capture["popen_called"])
            self.assertEqual(requests[:2], ["ready", "manifest.json"])
            self.assertIn("manifest_ready=1", output)
            self.assertIn("setup_status=0", output)

            failed, capture, requests, output = run_case("1", True, "nonzero")
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(capture["rc"], 2)
            self.assertTrue(capture["popen_called"])
            self.assertEqual(requests, ["supervisor.exit"])
            self.assertIn("supervisor_exit_status=2", output)
            self.assertIn("pre_candidate_cleanup_allowed=1", output)

            for marker in ("missing", "zero", "invalid"):
                closed, capture, requests, output = run_case("1", True, marker)
                self.assertEqual(closed.returncode, 1)
                self.assertTrue(capture["popen_called"])
                self.assertEqual(
                    requests,
                    ["supervisor.exit"] * (5 if marker == "missing" else 1),
                )
                self.assertNotIn("pre_candidate_cleanup_allowed=1", output)
                self.assertNotIn("ready", requests)
                self.assertNotIn("manifest.json", requests)

            rerun, capture, requests, output = run_case("2", True, "nonzero")
            self.assertEqual(rerun.returncode, 1)
            self.assertTrue(capture["popen_called"])
            self.assertEqual(requests, ["supervisor.exit"])
            self.assertIn("supervisor_exit_status=2", output)
            self.assertNotIn("pre_candidate_cleanup_allowed=1", output)

            # A successful SSH handoff can still find a stale export from an
            # earlier attempt. The same run-id marker must not authorize cleanup.
            stale_rerun, capture, requests, output = run_case("2", False, "stale")
            self.assertEqual(stale_rerun.returncode, 1)
            self.assertEqual(capture["rc"], 0)
            self.assertEqual(requests, ["ready", "supervisor.exit"])
            self.assertIn("supervisor_exit_status=2", output)
            self.assertNotIn("pre_candidate_cleanup_allowed=1", output)

            for attempt, pipe, marker, allowed in (
                ("1", True, "nonzero", True), ("1", False, "stale", True),
                ("1", True, "invalid", False), ("2", True, "nonzero", False),
            ):
                failed, _, _, output = run_case(attempt, pipe, marker, private=True)
                self.assertEqual(failed.returncode, 1)
                self.assertIn(f"pre_candidate_cleanup_allowed={int(allowed)}", output)

    def test_evaluator_uses_declared_source_sha_for_artifact_and_candidate_binding(self) -> None:
        workflow = yaml.safe_load(self.source)
        evaluator_job = workflow["jobs"]["evaluate-load"]
        job_env = evaluator_job["env"]
        self.assertEqual(job_env["SOURCE_GIT_SHA"], "${{ github.sha }}")
        self.assertNotIn("TARGET_SHA", job_env)
        verifier_sha_envs = {
            "fixture-setup": "TARGET_SHA",
            "load-client": "TARGET_SHA",
            "fixture-finalize": "TARGET_SHA",
            "evaluate-load": "SOURCE_GIT_SHA",
        }
        for job_name, sha_env in verifier_sha_envs.items():
            with self.subTest(job=job_name):
                job = workflow["jobs"][job_name]
                self.assertEqual(job["env"][sha_env], "${{ github.sha }}")
                calls = [
                    match.group(1)
                    for step in job["steps"]
                    for match in re.finditer(
                        r'/usr/bin/python3 - "\$metadata" "\$archive" .*? "\$GITHUB_RUN_ID" "\$(\w+)" <<\'PY\'',
                        step.get("run", ""),
                    )
                ]
                self.assertTrue(calls, f"{job_name} has no metadata verifier")
                self.assertEqual(set(calls), {sha_env})

        target_sha = "a" * 40
        run_id = "123456789"
        attempt = "3"
        candidate_id = "4815162342"
        origin_id = "4815162343"
        archive_bytes = b"evaluator artifact bytes bound to authenticated metadata"
        archive_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
        artifacts = {
            candidate_id: {
                "id": int(candidate_id),
                "name": f"platform-production-external-load-client-{run_id}-{attempt}",
                "size_in_bytes": len(archive_bytes),
                "expired": False,
                "digest": archive_digest,
                "workflow_run": {"id": int(run_id), "head_sha": target_sha},
            },
            origin_id: {
                "id": int(origin_id),
                "name": f"platform-production-external-load-origin-{run_id}-{attempt}",
                "size_in_bytes": len(archive_bytes),
                "expired": False,
                "digest": archive_digest,
                "workflow_run": {"id": int(run_id), "head_sha": target_sha},
            },
        }
        verifier_step = next(
            step
            for step in evaluator_job["steps"]
            if step.get("name") == "Verify evaluator artifact identity and digest"
        )
        with tempfile.TemporaryDirectory(prefix="external-load-evaluator-sha-") as temporary:
            root = Path(temporary)
            metadata_root = root / "metadata"
            metadata_root.mkdir()
            archive_root = root / "archives"
            archive_root.mkdir()
            for artifact_id, payload in artifacts.items():
                (metadata_root / f"{artifact_id}.json").write_text(
                    json.dumps(payload), encoding="utf-8"
                )
                (archive_root / f"{artifact_id}.zip").write_bytes(archive_bytes)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            curl_stub = bin_dir / "curl"
            curl_stub.write_text(
                "#!/usr/bin/python3\n"
                "import os, shutil, sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "output = Path(args[args.index('--output') + 1])\n"
                "url = next(arg for arg in args if arg.startswith('https://'))\n"
                "artifact_id = url.rsplit('/', 1)[-1] if not url.endswith('/zip') else url.rsplit('/', 2)[-2]\n"
                "root = Path(os.environ['TEST_ARTIFACT_ROOT'])\n"
                "source = root / ('archives' if url.endswith('/zip') else 'metadata') / (artifact_id + ('.zip' if url.endswith('/zip') else '.json'))\n"
                "shutil.copyfile(source, output)\n",
                encoding="ascii",
            )
            curl_stub.chmod(0o755)
            github_output = root / "github-output"
            github_output.touch()

            def evaluator_env(source_sha: str = target_sha) -> dict[str, str]:
                resolved = {
                    "SOURCE_GIT_SHA": source_sha,
                    "APP_TARGET_SHA": source_sha,
                    "PROFILE_ID": "ready-vote-slo-v2",
                    "TIMEOUT_DIAGNOSTICS": "false",
                    "INPUT_ARTIFACT_ID": "4815162341",
                    "CANDIDATE_ARTIFACT_ID": candidate_id,
                    "ORIGIN_ARTIFACT_ID": origin_id,
                }
                self.assertNotIn("TARGET_SHA", resolved)
                return {
                    "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                    "HOME": str(root),
                    "RUNNER_TEMP": str(root),
                    "GITHUB_OUTPUT": str(github_output),
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REPOSITORY": "StrayForest/old_sparky",
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": attempt,
                    "GH_TOKEN": "synthetic-read-token",
                    "TEST_ARTIFACT_ROOT": str(root),
                    **resolved,
                }

            result = subprocess.run(
                ["/bin/bash", "-e", "-o", "pipefail", "-c", verifier_step["run"]],
                env=evaluator_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "candidate_artifact_status=0",
                github_output.read_text(),
                result.stdout + result.stderr,
            )
            self.assertIn(
                "origin_artifact_status=0",
                github_output.read_text(),
                result.stdout + result.stderr,
            )

            github_output.write_text("", encoding="ascii")
            result = subprocess.run(
                ["/bin/bash", "-e", "-o", "pipefail", "-c", verifier_step["run"]],
                env=evaluator_env("b" * 40),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("candidate_artifact_status=1", github_output.read_text())
            self.assertIn("origin_artifact_status=1", github_output.read_text())

            evaluate_step = next(
                step
                for step in evaluator_job["steps"]
                if step.get("name") == "Evaluate checked-out load report"
            )
            status_match = re.search(
                r'validation_kind="\$\(/usr/bin/python3 - "\$load_status_file" "\$report" "\$RUNNER_TEMP/external-input/fixture-descriptor.json" "\$(?P<sha_env>[A-Z_]+)" "\$APP_TARGET_SHA" '
                r'"\$GITHUB_RUN_ID" "\$GITHUB_RUN_ATTEMPT" "\$PROFILE_ID" "\$TIMEOUT_DIAGNOSTICS" <<\'PY\'\n'
                r"(?P<script>.*?)\nPY",
                evaluate_step["run"],
                re.DOTALL,
            )
            self.assertIsNotNone(status_match)
            assert status_match is not None
            sha_env = status_match.group("sha_env")
            env = evaluator_env()
            self.assertIn(sha_env, env)
            self.assertEqual(sha_env, "SOURCE_GIT_SHA")
            report_path = root / "candidate-report.json"
            report_bytes = json.dumps(
                {
                    "source_git_sha": target_sha,
                    "app_target_sha": target_sha,
                    "source_binding": None,
                    "source_binding_sha256": None,
                },
                sort_keys=True,
            ).encode("ascii") + b"\n"
            report_path.write_bytes(report_bytes)
            source_input_path = root / "platform-production-external-load-input.json"
            source_input_path.write_text(
                json.dumps(
                    _fixture_descriptor(
                        run_id=run_id, attempt=attempt,
                        runner_sha=target_sha, app_sha=target_sha,
                    )
                ),
                encoding="ascii",
            )
            source_input_path.chmod(0o600)
            status_path = root / "load-status.json"
            receipt = {
                "schema": 3,
                "status": 0,
                "client_exit_status": 3,
                "candidate_state": "pending_origin",
                "report_ready": True,
                "target_sha": target_sha,
                "runner_sha": target_sha,
                "app_target_sha": target_sha,
                "source_binding": None,
                "source_binding_sha256": None,
                "run_id": run_id,
                "run_attempt": attempt,
                "profile_id": "ready-vote-slo-v2",
                "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
            }
            status_path.write_text(json.dumps(receipt), encoding="utf-8")

            def validate_status(payload: dict[str, object]) -> subprocess.CompletedProcess[str]:
                status_path.write_text(json.dumps(payload), encoding="utf-8")
                return subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        textwrap.dedent(status_match.group("script")),
                        str(status_path),
                        str(report_path),
                        str(source_input_path),
                        env[sha_env],
                        env["APP_TARGET_SHA"],
                        run_id,
                        attempt,
                        "ready-vote-slo-v2",
                        "false",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            self.assertEqual(validate_status(receipt).returncode, 0)
            wrong_sha_receipt = dict(receipt)
            wrong_sha_receipt["target_sha"] = "b" * 40
            self.assertNotEqual(validate_status(wrong_sha_receipt).returncode, 0)

    def test_control_identity_is_masked_before_consuming_steps_and_never_becomes_env_or_argv(self) -> None:
        self.assertNotIn("${{ inputs.control_email }}", self.source)
        self.assertNotIn("CONTROL_EMAIL:", self.source)
        self.assertNotIn("$CONTROL_EMAIL", self.source)
        self.assertNotIn("--control-email", self.source)
        serializer = _step_script(
            self.jobs["validate-external-inputs"],
            "Serialize the private external-load input",
        )
        self.assertIn("metadata = os.lstat(email_path)", serializer)
        self.assertIn("stat.S_IMODE(metadata.st_mode) != 0o600", serializer)
        self.assertIn('open(email_path, "rb").read(257)', serializer)
        self.assertIn('"control_email": email.lower()', serializer)
        self.assertIn("os.unlink(email_path)", serializer)
        profile_validation = _step_script(
            self.jobs["resolve-load-source-and-profile"],
            "Validate and export the exact load profile",
        )
        self.assertIn("platform_load.py validate --profile", profile_validation)
        self.assertIn("env -i", profile_validation)

        mask_steps = {
            "resolve-host-tools-pin": "Mask and remove control identity before host-tools resolution",
            "resolve-load-source-and-profile": "Mask and remove control identity before candidate checkout",
            "validate-external-inputs": "Mask and remove control identity from the event file",
            "fixture-setup": "Mask and remove control identity before setup",
            "load-client": "Mask and remove control identity from the runner event file",
            "derive-diagnostic-source-binding": "Remove control identity from the runner event file",
            "cpu-diagnostic-pair": "Remove control identity from the runner event file",
            "fixture-finalize": "Mask and stage the control identity from the event file",
            "evaluate-load": "Remove control identity from the runner event file",
        }
        for job_name, step_name in mask_steps.items():
            with self.subTest(job=job_name):
                job = self.jobs[job_name]
                step_names = re.findall(r"^      - name: (.+)$", job, re.MULTILINE)
                self.assertTrue(step_names)
                self.assertIn(step_name, step_names)
                prior_steps = job.split(f"- name: {step_name}", 1)[0]
                self.assertNotIn("GITHUB_EVENT_PATH", prior_steps)
                self.assertNotIn("control_email_path", prior_steps)
                self.assertNotIn("CONTROL_EMAIL", prior_steps)
                script = _step_script(job, step_name)
                self.assertLess(script.index("os.open("), script.index("::add-mask::"))
                if "os.open(destination" in script:
                    self.assertLess(
                        script.index("sys.stdout.flush()"),
                        script.index("os.open(destination"),
                    )

        pair_steps = yaml.safe_load(self.source)["jobs"]["cpu-diagnostic-pair"]["steps"]
        configure_index = next(
            index for index, step in enumerate(pair_steps)
            if step.get("name") == "Configure pinned production SSH for the trusted parent"
        )
        for step in pair_steps[:configure_index]:
            if step.get("id") not in {"verify-diagnostic-artifacts"}:
                self.assertNotRegex(
                    step.get("run", ""),
                    r"platform/tools/[A-Za-z0-9_-]+\.py",
                    f"checked-out tool executes before SSH material: {step.get('name')}",
                )

        valid_inputs = {
            "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
            "control_email": "Control%qa@example.invalid",
            "profile_id": "ready-vote-slo-v2",
            "timeout_diagnostics": False,
            "cpu_diagnostic_pair": False,
            "cpu_diagnostic_only": False,
            "ssr_capacity_diagnostic_only": False,
            "ssr_capacity_concurrency": "8",
            "ssr_capacity_workload": "authenticated_workspace_read_capacity_v1",
        }
        invalid_payloads = (
            (
                '{"inputs":{"confirmation":"RUN-PRODUCTION-EXTERNAL-LOAD",'
                '"control_email":"control@example.invalid",'
                '"control_email":"other@example.invalid",'
                '"profile_id":"ready-vote-slo-v2","timeout_diagnostics":false}}'
            ),
        )
        for job_name, step_name in mask_steps.items():
            script = _step_script(self.jobs[job_name], step_name)
            with self.subTest(job=job_name, event="closed-valid"):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    event_path.write_text(
                        json.dumps({
                            "inputs": valid_inputs,
                            "repository": {"description": "metadata mentions control_email"},
                        }), encoding="utf-8"
                    )
                    event_path.chmod(0o600)
                    result = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", script],
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_EVENT_PATH": str(event_path),
                            "RUNNER_TEMP": str(root),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    self.assertIn("::add-mask::", result.stdout)
                    self.assertNotIn("::warning::", result.stdout)
                    sanitized_event = json.loads(event_path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        sanitized_event["repository"]["description"],
                        "metadata mentions control_email",
                    )
                    if job_name != "fixture-finalize":
                        self.assertNotIn("control_email", sanitized_event["inputs"])
                        self.assertNotIn(valid_inputs["control_email"].casefold(), json.dumps(sanitized_event).casefold())

            for invalid_payload in invalid_payloads:
                with self.subTest(job=job_name, event="invalid-closed-inputs"):
                    with tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        event_path = root / "event.json"
                        event_path.write_text(invalid_payload, encoding="utf-8")
                        event_path.chmod(0o600)
                        result = subprocess.run(
                            ["/bin/bash", "-euo", "pipefail", "-c", script],
                            env={
                                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                "GITHUB_EVENT_PATH": str(event_path),
                                "RUNNER_TEMP": str(root),
                            },
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("control@example.invalid", result.stderr)

        # The postcondition parses the event: benign metadata may mention the
        # input field name, while the credential itself must be absent even if
        # a duplicate is JSON-escaped in an unrelated field.
        credential = valid_inputs["control_email"]
        credential_leak_payloads = (
            json.dumps({
                "inputs": valid_inputs,
                "repository": {"description": f"copied {credential}"},
            }),
            (
                '{"inputs":' + json.dumps(valid_inputs, separators=(",", ":"))
                + ',"repository":{"description":"copied Control%qa\\u0040example.invalid"}}'
            ),
        )
        for job_name, step_name in mask_steps.items():
            if job_name == "fixture-finalize":
                continue
            script = _step_script(self.jobs[job_name], step_name)
            for leak_payload in credential_leak_payloads:
                with self.subTest(job=job_name, event="credential-copied-to-metadata"):
                    with tempfile.TemporaryDirectory() as temporary:
                        root = Path(temporary)
                        event_path = root / "event.json"
                        event_path.write_text(leak_payload, encoding="utf-8")
                        event_path.chmod(0o600)
                        result = subprocess.run(
                            ["/bin/bash", "-euo", "pipefail", "-c", script],
                            env={
                                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                                "GITHUB_EVENT_PATH": str(event_path),
                                "RUNNER_TEMP": str(root),
                            },
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("EVENT_SCRUB reason=event_payload_invalid", result.stderr)
                        self.assertNotIn(credential, result.stderr)
                        self.assertNotIn(credential.lower(), result.stderr.lower())

        validator_script = _step_script(
            self.jobs["validate-external-inputs"], mask_steps["validate-external-inputs"]
        )
        malformed_files = ("group-world-writable", "oversized", "symlink", "wrong-owner")
        for case in malformed_files:
            if case == "wrong-owner" and os.geteuid() != 0:
                continue
            with self.subTest(event_file=case):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    event_bytes = json.dumps({"inputs": valid_inputs}).encode("utf-8")
                    if case == "symlink":
                        target = root / "event-target.json"
                        target.write_bytes(event_bytes)
                        event_path.symlink_to(target)
                    elif case == "oversized":
                        event_path.write_bytes(event_bytes + b" " * 65537)
                    else:
                        event_path.write_bytes(event_bytes)
                        if case == "group-world-writable":
                            event_path.chmod(0o666)
                        elif case == "wrong-owner":
                            os.chown(event_path, os.geteuid() + 1, -1)
                    result = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", validator_script],
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_EVENT_PATH": str(event_path),
                            "RUNNER_TEMP": str(root),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertNotIn("control@example.invalid", result.stderr)

        # The two jobs that need a private local cleanup value stage it only
        # after the runner has received the masking command.
        for job_name, step_name in (
            ("validate-external-inputs", mask_steps["validate-external-inputs"]),
            ("fixture-finalize", mask_steps["fixture-finalize"]),
        ):
            script = _step_script(self.jobs[job_name], step_name)
            if job_name == "validate-external-inputs":
                stage = "email_fd = os.open(email_path"
                self.assertLess(script.index("::add-mask::"), script.index(stage))
            else:
                self.assertLess(
                    script.index("::add-mask::"),
                    script.index("destination = Path(os.environ[\"RUNNER_TEMP\"])")
                )

        finalizer = self.jobs["fixture-finalize"]
        self.assertIn(
            '"$cleanup_input_path" "$input_path" "$TARGET_SHA" "$APP_TARGET_SHA" "$GITHUB_RUN_ID"',
            finalizer,
        )
        self.assertIn('control_email_path.read_text(encoding="ascii")', finalizer)
        self.assertNotRegex(finalizer, r'python3\s+-[^\n]*\$\{?CONTROL_EMAIL')
        self.assertIn('"$RUNNER_TEMP/platform-production-control-email"', self.jobs["validate-external-inputs"])
        self.assertIn('"$RUNNER_TEMP/platform-production-control-email"', finalizer)
        for job_name, step_name in (
            ("validate-external-inputs", "Remove external-load validator handoff"),
            ("fixture-finalize", "Remove finalizer SSH material"),
        ):
            with self.subTest(cleanup_job=job_name):
                cleanup = self.jobs[job_name].split(f"- name: {step_name}", 1)[1]
                self.assertIn("if: ${{ always() }}", cleanup)
                self.assertIn('"$RUNNER_TEMP/platform-production-control-email"', cleanup)
                self.assertIn("test ! -e", cleanup)

    def test_event_scrub_steps_seal_owner_readable_event_files_and_reject_unsafe_metadata(self) -> None:
        mask_steps = {
            "resolve-host-tools-pin": "Mask and remove control identity before host-tools resolution",
            "resolve-load-source-and-profile": "Mask and remove control identity before candidate checkout",
            "validate-external-inputs": "Mask and remove control identity from the event file",
            "fixture-setup": "Mask and remove control identity before setup",
            "load-client": "Mask and remove control identity from the runner event file",
            "derive-diagnostic-source-binding": "Remove control identity from the runner event file",
            "cpu-diagnostic-pair": "Remove control identity from the runner event file",
            "fixture-finalize": "Mask and stage the control identity from the event file",
            "evaluate-load": "Remove control identity from the runner event file",
        }
        valid_inputs = {
            "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
            "control_email": "Control%qa@example.invalid",
            "profile_id": "ready-vote-slo-v2",
            "timeout_diagnostics": False,
            "cpu_diagnostic_pair": False,
            "cpu_diagnostic_only": False,
            "ssr_capacity_diagnostic_only": False,
            "ssr_capacity_concurrency": "8",
            "ssr_capacity_workload": "authenticated_workspace_read_capacity_v1",
        }
        for job_name, step_name in mask_steps.items():
            script = _step_script(self.jobs[job_name], step_name)
            for event_mode in (0o600, 0o644):
                with self.subTest(job=job_name, event_mode=oct(event_mode)), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    event_path.write_text(
                        json.dumps({
                            "inputs": valid_inputs,
                            "repository": {"description": "metadata mentions control_email"},
                        }),
                        encoding="utf-8",
                    )
                    event_path.chmod(event_mode)
                    result = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", script],
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_EVENT_PATH": str(event_path),
                            "RUNNER_TEMP": str(root),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(stat.S_IMODE(event_path.stat().st_mode), 0o600)
                    self.assertNotIn(valid_inputs["control_email"], result.stdout)
                    self.assertNotIn(valid_inputs["control_email"], result.stderr)
                    self.assertIn("::add-mask::", result.stdout)

            for unsafe_case in ("group-other-write", "special-bits", "oversized", "symlink", "wrong-owner"):
                if unsafe_case == "wrong-owner" and os.geteuid() != 0:
                    continue
                with self.subTest(job=job_name, unsafe_case=unsafe_case), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    event_bytes = json.dumps({"inputs": valid_inputs}).encode("utf-8")
                    if unsafe_case == "symlink":
                        target_path = root / "target.json"
                        target_path.write_bytes(event_bytes)
                        event_path.symlink_to(target_path)
                    elif unsafe_case == "oversized":
                        event_path.write_bytes(event_bytes + b" " * 65537)
                    else:
                        event_path.write_bytes(event_bytes)
                        if unsafe_case == "group-other-write":
                            event_path.chmod(0o666)
                        elif unsafe_case == "special-bits":
                            event_path.chmod(0o4600)
                        else:
                            os.chown(event_path, os.geteuid() + 1, -1)
                    result = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", script],
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_EVENT_PATH": str(event_path),
                            "RUNNER_TEMP": str(root),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("EVENT_SCRUB reason=", result.stderr)
                    self.assertNotIn(valid_inputs["control_email"], result.stdout)
                    self.assertNotIn(valid_inputs["control_email"], result.stderr)

    def _check_manual_cleanup_receipts(self, dispatch, steps) -> None:
        project = dispatch.split("project_cleanup_summary() {", 1)[1].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        summary = next(step["run"] for step in steps if step.get("name") == "Write cleanup summary")
        render = summary.split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
        empty = dict(ok=True, markers=0, users_deleted=0, tournaments_deleted=0, control_account_preserved=True)
        never = empty | dict(never_started=True, load_run_id="567890", load_run_attempt="2", load_source_sha="d" * 40)
        proof = dict(remaining_users=0, remaining_tournaments=0, remaining_sessions=0, remaining_audit_logs=0)

        def inventory(users, tournaments, expected, deleted=0):
            return empty | proof | dict(
                markers=1, users_deleted=users, tournaments_deleted=tournaments,
                read_models=dict(keys_expected=expected, keys_deleted=deleted, keys_remaining=0),
            )

        full = inventory(20_000, 40, 40_280, 73)
        replay = inventory(0, 0, 40_280) | dict(already_cleaned=True)
        with tempfile.TemporaryDirectory() as temporary:
            raw, public = Path(temporary) / "raw", Path(temporary) / "public"

            def project_receipt(receipt, *, valid=True):
                raw.write_text(receipt if isinstance(receipt, str) else json.dumps(receipt))
                public.unlink(missing_ok=True)
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", project, str(raw), str(public), "567890", "2", "d" * 40],
                    capture_output=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0 if valid else 1)
                self.assertEqual(result.stdout + result.stderr, b"")
                projected = json.loads(public.read_text())
                if valid:
                    self.assertEqual(projected, {"schema": 1} | receipt)
                else:
                    self.assertEqual(projected, empty | dict(
                        schema=1, ok=False, control_account_preserved=False, error_class="cleanup_summary_invalid",
                    ))

            for receipt in (
                inventory(500, 0, 1000), inventory(20_000, 39, 40_273),
                inventory(0, 0, 0) | dict(already_cleaned=True),
                inventory(10_000, 20, 20_140), inventory(500, 16, 64),
                inventory(0, 0, 20_140, 3) | dict(already_cleaned=True),
                never, inventory(0, 0, 0) | never, empty | dict(partial_run_root_removed=True),
                empty | dict(schema=1, markers=1, users_deleted=2, tournaments_deleted=3),
            ):
                project_receipt(receipt)
            for receipt, keys in ((full, "40280/73/0"), (replay, "40280/0/0")):
                project_receipt(receipt)
                rendered = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", render, str(public)],
                    capture_output=True, text=True, timeout=5, check=True,
                ).stdout
                self.assertIn("0/0/0/0", rendered)
                self.assertIn(keys, rendered)
                self.assertEqual("Prior cleanup revalidated" in rendered, receipt is replay)
                self.assertIn("No load-completion credit", rendered)

            for receipt in (
                full | dict(markers=False), full | dict(markers=0), full | dict(control_account_preserved=1),
                full | dict(remaining_users=False), full | dict(remaining_audit_logs=0.0),
                full | dict(remaining_tournaments=1), full | dict(remaining_sessions=1),
                full | dict(private={"id": "redacted"}), full | dict(already_cleaned=False),
                {key: value for key, value in full.items() if key != "remaining_users"},
                {key: value for key, value in full.items() if key != "read_models"},
                inventory(500, 1, 1006), inventory(20_000, 40, 40_281),
                replay | dict(users_deleted=1), replay | dict(tournaments_deleted=1),
                replay | dict(read_models=replay["read_models"] | dict(keys_deleted=1)),
                never | dict(load_source_sha="e" * 40), never | dict(partial_run_root_removed=True),
                json.dumps(full).replace('"markers":', '"markers": 1, "markers":'),
                json.dumps(full).replace('"keys_deleted":', '"keys_deleted": 73, "keys_deleted":'),
                json.dumps(full) + " " * 65536,
            ):
                project_receipt(receipt, valid=False)
            for change in (
                dict(keys_deleted=40_281), dict(keys_remaining=1), dict(keys_deleted=True),
                dict(keys_remaining=0.0), dict(url="https://invalid.example"), dict(keys_expected=-1),
            ):
                project_receipt(full | dict(read_models=full["read_models"] | change), valid=False)

    def test_retained_cleanup_identity_uses_event_file_and_private_stdin_handoff(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-cleanup.yml"
        ).read_text(encoding="utf-8")
        self.assertNotIn("CONTROL_EMAIL:", workflow)
        self.assertNotIn("${{ inputs.control_email }}", workflow)
        self.assertNotIn("$CONTROL_EMAIL", workflow)
        self.assertIn('os.environ["GITHUB_EVENT_PATH"]', workflow)
        self.assertIn('retained-cleanup-sanitized-event.json', workflow)
        self.assertIn("os.O_NOFOLLOW", workflow)
        self.assertIn('os.fstat(fd)', workflow)
        self.assertIn('"control_email": canonical_email', workflow)
        self.assertIn('"$input_path"', workflow)
        normalized_workflow = re.sub(r"\\\n\s*", "", workflow)
        self.assertIn(
            'retained-cleanup --run-attempt "$GITHUB_RUN_ATTEMPT" '
            '--load-run-id "$LOAD_RUN_ID" < "$input_path"',
            normalized_workflow,
        )
        self.assertIn('retained-cleanup-exports < "$input_path"', workflow)
        cleanup_step = _jobs(workflow)["cleanup"]
        parsed_workflow = yaml.safe_load(workflow)
        cleanup_job = parsed_workflow["jobs"]["cleanup"]
        self.assertIn("resolve-host-tools-pin", cleanup_job["needs"])
        self.assertEqual(
            cleanup_job["env"]["HOST_TOOLS_SHA"],
            "${{ needs.resolve-host-tools-pin.outputs.host_tools_sha }}",
        )
        cleanup_dispatch = next(
            step
            for step in cleanup_job["steps"]
            if step.get("name") == "Clean the exact retained load run on production"
        )
        self.assertNotIn("HOST_TOOLS_SHA", cleanup_dispatch.get("env", {}))
        self._check_manual_cleanup_receipts(cleanup_dispatch["run"], cleanup_job["steps"])
        self.assertNotIn("steps.resolve_retained_load_host_tools", workflow)
        external_workflow = yaml.safe_load(self.source)
        finalize_job = external_workflow["jobs"]["fixture-finalize"]
        self.assertIn("resolve-host-tools-pin", finalize_job["needs"])
        self.assertEqual(
            finalize_job["env"]["HOST_TOOLS_SHA"],
            "${{ needs.resolve-host-tools-pin.outputs.host_tools_sha }}",
        )
        for step_name in (
            "Signal fixture completion and collect origin evidence",
            "Exact cleanup of external fixture",
        ):
            step = next(
                step for step in finalize_job["steps"] if step.get("name") == step_name
            )
            with self.subTest(step=step_name):
                self.assertNotIn("HOST_TOOLS_SHA", step.get("env", {}))
        self.assertNotIn("steps.resolve_retained_load_host_tools", self.source)
        self.assertNotRegex(
            cleanup_step,
            r"python3\s+-[^\n]*\$\{?inputs\.control_email|"
            r"python3\s+-[^\n]*\$CONTROL_EMAIL",
        )

        valid_event = {
            "inputs": {"control_email": "Control%qa@example.invalid"},
            "repository": {"description": "metadata mentions control_email"},
        }
        invalid_event = {
            "inputs": {"control_email": "private@example.invalid\r\n::warning::injected"}
        }
        valid_event["inputs"].update(
            {
                "confirmation": "DELETE-PRODUCTION-RETAINED-LOAD",
                "load_run_id": "123456",
            }
        )
        invalid_event["inputs"].update(
            {
                "confirmation": "DELETE-PRODUCTION-RETAINED-LOAD",
                "load_run_id": "123456",
            }
        )
        cleanup_validation = _step_script(
            cleanup_step, "Validate explicit cleanup confirmation"
        )
        cleanup_event_scrub = _step_script(
            cleanup_step, "Mask and remove control identity before cleanup processing"
        )
        self.assertIn(
            'test "$QA_CONFIRMATION" = "DELETE-PRODUCTION-RETAINED-LOAD"',
            cleanup_validation,
        )
        duplicate_event = (
            '{"inputs":{"confirmation":"DELETE-PRODUCTION-RETAINED-LOAD",'
            '"control_email":"first@example.invalid",'
            '"control_email":"second@example.invalid","load_run_id":"123456"}}'
        )
        unknown_event = {
            "inputs": {
                **valid_event["inputs"],
                "unexpected": "value",
            }
        }
        event_cases = (
            ("valid", valid_event, True),
            ("invalid", invalid_event, True),
            ("duplicate", duplicate_event, False),
            ("unknown", unknown_event, True),
        )
        for event_name, event, serialize_event in event_cases:
            with self.subTest(event=event_name):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    output_path = root / "platform-retained-cleanup-input.json"
                    github_output_path = root / "github-output"
                    github_output_path.touch()
                    binding_dir = root / "retained-cleanup-source-binding"
                    binding_dir.mkdir(mode=0o700)
                    binding_path = binding_dir / "source-binding.json"
                    binding_path.write_text(
                        json.dumps(
                            {
                                "schema": 1,
                                "runner_sha": "a" * 40,
                                "app_target_sha": "a" * 40,
                                "source_binding": None,
                            },
                            separators=(",", ":"),
                        ),
                        encoding="ascii",
                    )
                    event_contents = json.dumps(event) if serialize_event else event
                    event_path.write_text(event_contents, encoding="utf-8")
                    env = {
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_REF": "refs/heads/dev",
                            "GITHUB_EVENT_PATH": str(event_path),
                            "GITHUB_RUN_ID": "234567",
                            "QA_CONFIRMATION": "DELETE-PRODUCTION-RETAINED-LOAD",
                            "LOAD_RUN_ID": "123456",
                            "TARGET_SHA": "a" * 40,
                            "APP_TARGET_SHA": "a" * 40,
                            "SOURCE_BINDING_ARTIFACT_ID": "654321",
                            "SOURCE_BINDING_ARTIFACT_DIGEST": "sha256:" + "c" * 64,
                            "RUNNER_TEMP": str(root),
                            "GITHUB_OUTPUT": str(github_output_path),
                        }
                    scrub = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", cleanup_event_scrub],
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotIn("private@example.invalid", scrub.stderr)
                    if event_name == "valid":
                        self.assertEqual(scrub.returncode, 0, scrub.stderr)
                        self.assertEqual(
                            scrub.stdout.splitlines(),
                            [
                                "::add-mask::Control%25qa@example.invalid",
                                "::add-mask::control%25qa@example.invalid",
                            ],
                        )
                        self.assertEqual(scrub.stderr, "")
                        self.assertNotIn("Control%qa@example.invalid", scrub.stdout)
                        email_path = root / "retained-cleanup-control-email"
                        self.assertEqual(email_path.stat().st_mode & 0o777, 0o600)
                        email = email_path.read_text(encoding="ascii").removesuffix("\n")
                        self.assertEqual(email, "control%qa@example.invalid")
                        cleanup_payload = {
                            "schema": 1,
                            "target_sha": "a" * 40,
                            "control_email": email,
                            "load_run_id": "123456",
                            "cleanup_run_id": "234567",
                        }
                        self.assertEqual(
                            cleanup_payload,
                            {
                                "schema": 1,
                                "target_sha": "a" * 40,
                                "control_email": "control%qa@example.invalid",
                                "load_run_id": "123456",
                                "cleanup_run_id": "234567",
                            },
                        )
                        self.assertEqual(
                            set(cleanup_payload),
                            {
                                "schema",
                                "target_sha",
                                "control_email",
                                "load_run_id",
                                "cleanup_run_id",
                            },
                        )
                        self.assertEqual(
                            platform_workflow_remote_dispatch._control_email_stdin(email),
                            b'{"schema":1,"control_email":"control%qa@example.invalid"}\n',
                        )
                        # The raw GitHub event file remains owned by the
                        # runner. The scrub step publishes a stable private
                        # handoff for later actions instead of replacing it.
                        self.assertIn("control_email", json.loads(event_path.read_text(encoding="utf-8"))["inputs"])
                        sanitized_path = root / "retained-cleanup-sanitized-event.json"
                        self.assertEqual(stat.S_IMODE(sanitized_path.stat().st_mode), 0o600)
                        sanitized_payload = json.loads(sanitized_path.read_text(encoding="utf-8"))
                        self.assertNotIn("control_email", sanitized_payload["inputs"])
                        self.assertEqual(
                            sanitized_payload["repository"]["description"],
                            "metadata mentions control_email",
                        )
                        self.assertFalse(output_path.exists())
                    elif event_name == "invalid":
                        self.assertEqual(scrub.returncode, 0, scrub.stderr)
                        self.assertEqual(len(scrub.stdout.splitlines()), 1)
                        self.assertIn("private@example.invalid%0D%0A::warning::injected", scrub.stdout)
                        self.assertNotIn("private@example.invalid\r", scrub.stdout)
                        email_path = root / "retained-cleanup-control-email"
                        self.assertEqual(email_path.stat().st_mode & 0o777, 0o600)
                        email = email_path.read_text(encoding="ascii").removesuffix("\n")
                        self.assertEqual(
                            platform_workflow_remote_dispatch._control_email_stdin(email),
                            b'{"schema":1,"control_email":"private@example.invalid\\n::warning::injected"}\n',
                        )
                        self.assertFalse(output_path.exists())
                    else:
                        self.assertNotEqual(scrub.returncode, 0)
                        self.assertEqual(scrub.stdout, "")
                        self.assertFalse(output_path.exists())

        cleanup_secret = "Control%qa@example.invalid"
        cleanup_leak_payloads = (
            json.dumps({
                "inputs": valid_event["inputs"],
                "repository": {"description": f"copied {cleanup_secret}"},
            }),
            (
                '{"inputs":' + json.dumps(valid_event["inputs"], separators=(",", ":"))
                + ',"repository":{"description":"copied Control%qa\\u0040example.invalid"}}'
            ),
        )
        for leak_payload in cleanup_leak_payloads:
            with self.subTest(event="cleanup-credential-copied-to-metadata"):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    github_output_path = root / "github-output"
                    github_output_path.touch()
                    binding_dir = root / "retained-cleanup-source-binding"
                    binding_dir.mkdir(mode=0o700)
                    (binding_dir / "source-binding.json").write_text(
                        json.dumps({
                            "schema": 1,
                            "runner_sha": "a" * 40,
                            "app_target_sha": "a" * 40,
                            "source_binding": None,
                        }, separators=(",", ":")),
                        encoding="ascii",
                    )
                    event_path.write_text(leak_payload, encoding="utf-8")
                    env = {
                        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                        "GITHUB_REF": "refs/heads/dev",
                        "GITHUB_EVENT_PATH": str(event_path),
                        "GITHUB_RUN_ID": "234567",
                        "QA_CONFIRMATION": "DELETE-PRODUCTION-RETAINED-LOAD",
                        "LOAD_RUN_ID": "123456",
                        "TARGET_SHA": "a" * 40,
                        "APP_TARGET_SHA": "a" * 40,
                        "SOURCE_BINDING_ARTIFACT_ID": "654321",
                        "SOURCE_BINDING_ARTIFACT_DIGEST": "sha256:" + "c" * 64,
                        "RUNNER_TEMP": str(root),
                        "GITHUB_OUTPUT": str(github_output_path),
                    }
                    scrub = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", cleanup_event_scrub],
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(scrub.returncode, 0)
                    self.assertIn("EVENT_SCRUB reason=control_identity_retained", scrub.stderr)
                    self.assertNotIn(cleanup_secret.lower(), scrub.stderr.lower())
                    self.assertFalse((root / "platform-retained-cleanup-input.json").exists())

        # Exercise the later no-secret consumer as well as the scrub step. A
        # benign field-name mention passes its parsed event postcondition; a
        # staged credential copied into metadata fails before API lookup or
        # cleanup handoff creation.
        staged_email = "control%qa@example.invalid"
        sanitized_inputs = {
            "confirmation": valid_event["inputs"]["confirmation"],
            "load_run_id": valid_event["inputs"]["load_run_id"],
        }
        revalidation_event_cases = (
            (
                "benign-field-name",
                json.dumps({
                    "inputs": sanitized_inputs,
                    "repository": {"description": "metadata mentions control_email"},
                }),
                True,
            ),
            (
                "credential-copy",
                json.dumps({
                    "inputs": sanitized_inputs,
                    "repository": {"description": f"copied {staged_email}"},
                }),
                False,
            ),
            (
                "json-escaped-credential-copy",
                (
                    '{"inputs":' + json.dumps(sanitized_inputs, separators=(",", ":"))
                    + ',"repository":{"details":{"note":"copied control%qa\\u0040example.invalid"}}}'
                ),
                False,
            ),
        )
        for event_name, event_contents, should_pass in revalidation_event_cases:
            with self.subTest(revalidation_event=event_name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                event_path = root / "event.json"
                event_path.write_text(event_contents, encoding="utf-8")
                event_path.chmod(0o600)
                sanitized_path = root / "retained-cleanup-sanitized-event.json"
                sanitized_path.write_text(event_contents, encoding="utf-8")
                sanitized_path.chmod(0o600)
                (root / "retained-cleanup-control-email").write_text(
                    staged_email + "\n", encoding="ascii"
                )
                (root / "retained-cleanup-control-email").chmod(0o600)
                binding_dir = root / "retained-cleanup-source-binding"
                binding_dir.mkdir(mode=0o700)
                binding_path = binding_dir / "source-binding.json"
                binding_path.write_text(
                    json.dumps({
                        "schema": 1,
                        "runner_sha": "a" * 40,
                        "app_target_sha": "a" * 40,
                        "source_binding": None,
                    }, separators=(",", ":")),
                    encoding="ascii",
                )
                binding_path.chmod(0o600)
                github_output_path = root / "github-output"
                github_output_path.touch(mode=0o600)
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "GITHUB_API_URL": "http://127.0.0.1:1",
                    "GITHUB_EVENT_PATH": str(event_path),
                    "GITHUB_OUTPUT": str(github_output_path),
                    "GITHUB_REF": "refs/heads/dev",
                    "GITHUB_RUN_ID": "234567",
                    "GH_TOKEN": "synthetic-test-token",
                    "LOAD_RUN_ID": "123456",
                    "QA_CONFIRMATION": "DELETE-PRODUCTION-RETAINED-LOAD",
                    "RUNNER_TEMP": str(root),
                    "SOURCE_BINDING_ARTIFACT_ID": "654321",
                    "TARGET_SHA": "a" * 40,
                    "APP_TARGET_SHA": "a" * 40,
                }
                result = subprocess.run(
                    ["/bin/bash", "-euo", "pipefail", "-c", cleanup_validation],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                handoff_path = root / "platform-retained-cleanup-input.json"
                if should_pass:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(handoff_path.exists())
                    handoff = json.loads(handoff_path.read_text(encoding="ascii"))
                    self.assertEqual(handoff["control_email"], staged_email)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("CLEANUP_PREFLIGHT reason=control_identity_retained", result.stderr)
                    self.assertNotIn(staged_email.lower(), result.stderr.lower())
                    self.assertFalse(handoff_path.exists())

        # Run the actual scrub, source-artifact staging contract and cleanup
        # validator in sequence. GitHub may restore GITHUB_EVENT_PATH between
        # steps, so deliberately put the original 0644 event back before step
        # five; validation must consume only the stable private handoff.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            event_path = root / "event.json"
            original_event = json.dumps(valid_event, separators=(",", ":")).encode("utf-8")
            event_path.write_bytes(original_event)
            event_path.chmod(0o644)
            github_output_path = root / "github-output"
            github_output_path.touch(mode=0o600)
            binding_dir = root / "retained-cleanup-source-binding"
            binding_dir.mkdir(mode=0o700)
            binding_path = binding_dir / "source-binding.json"
            binding_path.write_text(
                json.dumps({
                    "schema": 1,
                    "runner_sha": "a" * 40,
                    "app_target_sha": "a" * 40,
                    "source_binding": None,
                }, separators=(",", ":")),
                encoding="ascii",
            )
            binding_path.chmod(0o600)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "GITHUB_API_URL": "http://127.0.0.1:1",
                "GITHUB_EVENT_PATH": str(event_path),
                "GITHUB_OUTPUT": str(github_output_path),
                "GITHUB_REF": "refs/heads/dev",
                "GITHUB_RUN_ID": "234567",
                "GH_TOKEN": "synthetic-test-token",
                "LOAD_RUN_ID": "123456",
                "QA_CONFIRMATION": "DELETE-PRODUCTION-RETAINED-LOAD",
                "RUNNER_TEMP": str(root),
                "SOURCE_BINDING_ARTIFACT_ID": "654321",
                "TARGET_SHA": "a" * 40,
                "APP_TARGET_SHA": "a" * 40,
            }
            scrub = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", cleanup_event_scrub],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(scrub.returncode, 0, scrub.stderr)
            stable_event = root / "retained-cleanup-sanitized-event.json"
            self.assertEqual(stat.S_IMODE(stable_event.stat().st_mode), 0o600)
            self.assertNotIn("control_email", json.loads(stable_event.read_text(encoding="utf-8"))["inputs"])
            # Model the later action seeing an independently restored original
            # event file, rather than the inode rewritten by the scrub step.
            event_path.write_bytes(original_event)
            event_path.chmod(0o644)
            self.assertIn("control_email", json.loads(event_path.read_text(encoding="utf-8"))["inputs"])
            validated = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", cleanup_validation],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn("CLEANUP_PREFLIGHT status=validated", validated.stdout)
            self.assertNotIn("control%qa@example.invalid", validated.stderr.lower())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            event_path = root / "event.json"
            output_path = root / "platform-retained-cleanup-input.json"
            github_output_path = root / "github-output"
            github_output_path.touch()
            event_path.write_text(json.dumps(valid_event), encoding="utf-8")
            env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "GITHUB_REF": "refs/heads/dev",
                    "GITHUB_EVENT_PATH": str(event_path),
                    "GITHUB_RUN_ID": "234567",
                    "QA_CONFIRMATION": "WRONG-CONFIRMATION",
                    "LOAD_RUN_ID": "123456",
                    "TARGET_SHA": "a" * 40,
                    "APP_TARGET_SHA": "a" * 40,
                    "SOURCE_BINDING_ARTIFACT_ID": "654321",
                    "SOURCE_BINDING_ARTIFACT_DIGEST": "sha256:" + "c" * 64,
                    "RUNNER_TEMP": str(root),
                    "GITHUB_OUTPUT": str(github_output_path),
                }
            scrub = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", cleanup_event_scrub],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(scrub.returncode, 0, scrub.stderr)
            result = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", cleanup_validation],
                env={**env, "QA_CONFIRMATION": "WRONG-CONFIRMATION"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(output_path.exists())

        for event_file_case in (
            "group-world-writable",
            "oversized",
            "symlink",
            "wrong-owner",
        ):
            if event_file_case == "wrong-owner" and os.geteuid() != 0:
                continue
            with self.subTest(event_file=event_file_case):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    event_path = root / "event.json"
                    valid_bytes = json.dumps(valid_event).encode("utf-8")
                    if event_file_case == "symlink":
                        event_target = root / "event-target.json"
                        event_target.write_bytes(valid_bytes)
                        event_path.symlink_to(event_target)
                    else:
                        extra = b" " * 65537 if event_file_case == "oversized" else b""
                        event_path.write_bytes(valid_bytes + extra)
                        if event_file_case == "group-world-writable":
                            event_path.chmod(0o666)
                        elif event_file_case == "wrong-owner":
                            os.chown(event_path, os.geteuid() + 1, -1)
                    result = subprocess.run(
                        ["/bin/bash", "-euo", "pipefail", "-c", cleanup_event_scrub],
                        env={
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "GITHUB_REF": "refs/heads/dev",
                            "GITHUB_EVENT_PATH": str(event_path),
                            "GITHUB_RUN_ID": "234567",
                            "QA_CONFIRMATION": "DELETE-PRODUCTION-RETAINED-LOAD",
                            "LOAD_RUN_ID": "123456",
                            "TARGET_SHA": "a" * 40,
                            "APP_TARGET_SHA": "a" * 40,
                            "SOURCE_BINDING_ARTIFACT_ID": "654321",
                            "SOURCE_BINDING_ARTIFACT_DIGEST": "sha256:" + "c" * 64,
                            "RUNNER_TEMP": str(root),
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, "")
                    self.assertFalse(
                        (root / "platform-retained-cleanup-input.json").exists()
                    )

    def test_load_runner_is_pinned_and_has_containment_probe_margin(self) -> None:
        self.assertNotIn("runs-on: ubuntu-latest", self.source)
        for job_id in (
            "validate-external-inputs",
            "fixture-setup",
            "load-client",
            "fixture-finalize",
            "evaluate-load",
        ):
            with self.subTest(job=job_id):
                self.assertIn("runs-on: ubuntu-24.04", self.jobs[job_id])
        load_client = self.jobs["load-client"]
        self.assertIn("timeout-minutes: 270", load_client)
        self.assertNotIn("\n    container:", load_client)
        self.assertIn("Probe mandatory load PID-namespace containment", load_client)
        self.assertIn("probe_pid_namespace_capability", load_client)
        profile_resolver = self.jobs["resolve-load-source-and-profile"]
        self.assertIn("Probe mandatory load PID-namespace containment", profile_resolver)
        self.assertIn("probe_pid_namespace_capability", profile_resolver)
        self.assertIn(
            "needs.resolve-load-source-and-profile",
            self.jobs["validate-external-inputs"],
        )
        jobs = yaml.safe_load(self.source)["jobs"]
        setup = jobs["fixture-setup"]
        self.assertEqual(setup["needs"], ["validate-external-inputs", "resolve-host-tools-pin"])
        self.assertEqual(
            setup["if"].strip(),
            "needs.validate-external-inputs.result == 'success' && "
            "needs.resolve-host-tools-pin.result == 'success' && "
            "needs.resolve-host-tools-pin.outputs.host_tools_sha != ''",
        )
        resolver = jobs["resolve-host-tools-pin"]
        self.assertEqual(resolver["needs"], "validate-external-inputs")
        self.assertEqual(resolver["permissions"], {"contents": "read"})
        self.assertNotIn("environment", resolver)
        self.assertNotIn("secrets.", self.jobs["resolve-host-tools-pin"])
        self.assertEqual(resolver["env"]["TARGET_SHA"], "${{ github.sha }}")
        self.assertEqual(
            resolver["env"]["APP_TARGET_SHA"],
            "${{ needs.validate-external-inputs.outputs.app_target_sha }}",
        )
        checkout = next(step for step in resolver["steps"] if step.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertFalse(checkout["with"]["persist-credentials"])
        script = next(step["run"] for step in resolver["steps"] if step.get("id") == "resolve")
        self.assertLess(script.index("platform_host_tools_pin.py resolve"), script.index("git ls-tree"))
        self._assert_fixture_pin_resolution(script)

    def _assert_fixture_pin_resolution(self, script: str) -> None:
        """Exercise the actual resolver shell with synthetic tree rows and no Git writes."""
        git_stub = r"""
git() {
  case "$1" in
    rev-parse) printf '%s\n' "$TARGET_SHA" ;;
    status) return 0 ;;
    ls-tree)
      [[ "$2" == '--format=%(objectmode) %(objecttype) %(objectname)' &&
         "$4" == -- && "$5" == platform/contracts/host_tools_pin.json ]] || return 2
      case "$3" in
        "$TARGET_SHA") printf '%s\n' "$RUNNER_ENTRY" ;;
        "$APP_TARGET_SHA") printf '%s\n' "$APP_ENTRY" ;;
        *) return 2 ;;
      esac ;;
    *) return 2 ;;
  esac
}
"""
        target, app = "a" * 40, "b" * 40
        entry = "100644 blob " + "c" * 40
        symlink = "120000 blob " + "c" * 40
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tool = root / "platform/tools/platform_host_tools_pin.py"
            tool.parent.mkdir(parents=True)
            tool.write_text(
                'import os, sys\nprint("d" * 40)\nsys.exit(int(os.environ["RESOLVE_STATUS"]))\n',
                encoding="ascii",
            )
            output = root / "output"
            for case, source, runner_entry, app_entry, status, allowed in (
                ("same commit", target, entry, entry, 0, True),
                ("verified no-op", app, entry, entry, 0, True),
                ("different blob", app, entry, "100644 blob " + "e" * 40, 0, False),
                ("changed mode", app, entry, "100755 blob " + "c" * 40, 0, False),
                ("missing app pin", app, entry, "", 0, False),
                ("both missing", app, "", "", 0, False),
                ("app symlink", app, entry, symlink, 0, False),
                ("identical symlinks", app, symlink, symlink, 0, False),
                ("invalid app source", "dev", entry, entry, 0, False),
                ("strict resolution failed", app, entry, entry, 1, False),
            ):
                with self.subTest(case=case):
                    output.write_bytes(b"")
                    result = subprocess.run(
                        ["/bin/bash", "-c", git_stub + script], cwd=root,
                        env={
                            "PATH": "/usr/bin:/bin", "LC_ALL": "C", "RUNNER_TEMP": temporary,
                            "GITHUB_WORKSPACE": temporary, "GITHUB_OUTPUT": str(output),
                            "GITHUB_REF": "refs/heads/dev", "EXPECTED_REPOSITORY": "StrayForest/old_sparky",
                            "TARGET_SHA": target, "APP_TARGET_SHA": source, "RESOLVE_STATUS": str(status),
                            "RUNNER_ENTRY": runner_entry, "APP_ENTRY": app_entry,
                        },
                        capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(result.returncode == 0, allowed, result.stderr)
                    self.assertEqual(
                        output.read_text(encoding="ascii"),
                        "host_tools_sha=" + "d" * 40 + "\n" if allowed else "",
                    )
                    self.assertFalse((root / "retained-load-host-tools-pin").exists())

    def test_runner_environment_context_is_scoped_to_sampler_steps(self) -> None:
        jobs = yaml.safe_load(self.source)["jobs"]
        load_job = jobs["load-client"]
        self.assertNotIn("PLATFORM_RUNNER_ENVIRONMENT", load_job.get("env", {}))
        load_step = next(
            step for step in load_job["steps"] if step.get("id") == "external-evaluate"
        )
        self.assertEqual(
            load_step["env"]["PLATFORM_RUNNER_ENVIRONMENT"],
            "${{ runner.environment }}",
        )
        self.assertIn(
            'PLATFORM_RUNNER_ENVIRONMENT="$PLATFORM_RUNNER_ENVIRONMENT"',
            load_step["run"],
        )

        capacity_job = jobs["cpu-diagnostic-pair"]
        self.assertNotIn("PLATFORM_RUNNER_ENVIRONMENT", capacity_job.get("env", {}))
        capacity_step = next(
            step for step in capacity_job["steps"] if step.get("id") == "ssr-capacity"
        )
        self.assertEqual(
            capacity_step["env"]["PLATFORM_RUNNER_ENVIRONMENT"],
            "${{ runner.environment }}",
        )

    def test_containment_canary_is_safe_and_pinned(self) -> None:
        self.assertIn("runs-on: ubuntu-24.04", self.canary_source)
        self.assertIn("probe_pid_namespace_capability", self.canary_source)
        self.assertIn("run_supervised", self.canary_source)
        self.assertIn("namespace_closed", self.canary_source)
        self.assertIn("os.setsid", self.canary_source)
        self.assertIn("os.fork()", self.canary_source)
        self.assertIn("PLATFORM_RUNNER_ENVIRONMENT: ${{ runner.environment }}", self.canary_source)
        self.assertIn('PLATFORM_RUNNER_ENVIRONMENT="$PLATFORM_RUNNER_ENVIRONMENT"', self.canary_source)
        self.assertIn("nested-descendant", self.canary_source)
        self.assertIn("double-fork-grandchild", self.canary_source)
        self.assertIn("starttime", self.canary_source)
        self.assertIn("heartbeat", self.canary_source)
        self.assertIn("descendants_reaped", self.canary_source)
        self.assertIn("runtime_supervisor", self.canary_source)
        self.assertIn("max_duration_seconds=8.0", self.canary_source)
        self.assertNotIn("secrets.", self.canary_source)
        self.assertNotIn("platform_load.py run", self.canary_source)
        self.assertNotIn("manifest", self.canary_source)
        self.assertNotIn("fixture", self.canary_source)

    def test_evaluator_cannot_hide_upstream_failure_or_publish_success(self) -> None:
        evaluator = self.jobs["evaluate-load"]
        self.assertIn("upstream_ready=0", evaluator)
        self.assertIn('needs.load-client.outputs.report_ready }}\" == 1', evaluator)
        self.assertIn('payload.get("status") != 0', evaluator)
        self.assertIn('payload.get("schema") != 3', evaluator)
        self.assertIn('state == "pending_origin" and raw_status == 3 and timeout_diagnostics == "false"', evaluator)
        self.assertIn('state == "produced" and raw_status == 0', evaluator)
        self.assertIn('TIMEOUT_DIAGNOSTICS" != true && "$load_status" == 3', self.jobs["load-client"])
        self.assertIn('hashlib.sha256(report_file.read_bytes()).hexdigest()', evaluator)
        self.assertIn("--defer-completed-slo-failure", evaluator)
        self.assertIn('status == 3', evaluator)
        self.assertIn('needs.fixture-finalize.outputs.cleanup_exports_status }}\" == 0', evaluator)
        publish = evaluator.split("- name: Publish external load evidence", 1)[1]
        self.assertIn("needs.load-client.result == 'success'", publish)
        self.assertIn("steps.evaluate-load.outputs.evaluation_status == '0'", publish)
        self.assertIn("steps.evaluate-load.outputs.acceptance_status == 'slo_failed'", publish)
        self.assertIn("steps.evaluate-load.outputs.failed_worker_report_ready == '1'", publish)
        self.assertIn('echo "failed_worker_report_ready=$failed_worker_report_ready"', evaluator)
        self.assertIn("steps.sanitize.outputs.sanitizer_status == '0'", publish)
        final_gate = evaluator.split(
            "- name: Enforce external load and exact cleanup gates", 1
        )[1]
        self.assertIn('if [[ "$acceptance_status" == slo_failed ]]', final_gate)
        self.assertIn("sanitized evidence was published", final_gate)

        completed_slo_miss = {
            "validate_result": "success",
            "setup_result": "success",
            "setup_status": "0",
            "setup_ssh_cleanup_status": "0",
            "load_result": "success",
            "load_status": "0",
            "candidate_state": "pending_origin",
            "report_ready": "1",
            "namespace_barrier_result": "success",
            "namespace_closed_status": "0",
            "manual_barrier_result": "success",
            "manual_required": "0",
            "finalize_result": "success",
            "remote_status": "0",
            "observer_ready": "1",
            "finalize_status": "0",
            "cleanup_status": "0",
            "cleanup_remote_diagnostic_status": "0",
            "cleanup_remote_dispatch_exit_code": "0",
            "cleanup_remote_stage": "complete",
            "cleanup_remote_child_state": "exited",
            "cleanup_remote_child_exit": "0",
            "cleanup_remote_stdout_eof": "true",
            "cleanup_remote_timed_out": "false",
            "cleanup_exports_status": "0",
            "ssh_cleanup_status": "0",
            "cleanup_identity_status": "0",
            "handoff_status": "0",
            "candidate_artifact_status": "0",
            "origin_artifact_status": "0",
            "evaluation_status": "0",
            "acceptance_status": "slo_failed",
            "sanitizer_status": "0",
        }
        # A completed budget miss is publishable evidence, but the final
        # enforcement truth table remains red after publication.
        self.assertFalse(_pass_truth_table(completed_slo_miss))
        self.assertTrue(_evidence_publish_truth_table(completed_slo_miss))
        self.assertEqual(completed_slo_miss["acceptance_status"], "slo_failed")
        failed_cleanup = dict(completed_slo_miss)
        failed_cleanup["cleanup_status"] = "1"
        self.assertFalse(_evidence_publish_truth_table(failed_cleanup))

        failed_worker_diagnostic = {
            **completed_slo_miss,
            "candidate_state": "failed",
            "evaluation_status": "1",
            "acceptance_status": "invalid",
            "failed_worker_report_ready": "1",
        }
        self.assertFalse(_pass_truth_table(failed_worker_diagnostic))
        self.assertTrue(_evidence_publish_truth_table(failed_worker_diagnostic))
        failed_worker_diagnostic["cleanup_exports_status"] = "1"
        self.assertFalse(_evidence_publish_truth_table(failed_worker_diagnostic))

        evaluate_script = _step_script(
            self.jobs["evaluate-load"], "Evaluate checked-out load report"
        )
        receipt_verifier = re.search(
            r'validation_kind="\$\(/usr/bin/python3 - "\$load_status_file" "\$report" "\$RUNNER_TEMP/external-input/fixture-descriptor.json" "\$SOURCE_GIT_SHA" "\$APP_TARGET_SHA" "\$GITHUB_RUN_ID" "\$GITHUB_RUN_ATTEMPT" "\$PROFILE_ID" "\$TIMEOUT_DIAGNOSTICS" <<\'PY\'\n'
            r"(?P<script>.*?)\nPY",
            evaluate_script,
            re.DOTALL,
        )
        self.assertIsNotNone(receipt_verifier)
        assert receipt_verifier is not None
        with tempfile.TemporaryDirectory(prefix="load-receipt-contract-") as temp:
            root = Path(temp)
            report = root / "report.json"
            receipt = root / "load-status.json"
            source_input = root / "source-input.json"
            target_sha = "a" * 40
            report_bytes = json.dumps(
                {
                    "source_git_sha": target_sha,
                    "app_target_sha": target_sha,
                    "source_binding": None,
                    "source_binding_sha256": None,
                },
                sort_keys=True,
            ).encode("ascii") + b"\n"
            report.write_bytes(report_bytes)
            source_input.write_text(
                json.dumps(
                    _fixture_descriptor(
                        run_id="12345", attempt="1",
                        runner_sha=target_sha, app_sha=target_sha,
                    )
                ),
                encoding="ascii",
            )
            source_input.chmod(0o600)
            payload = {
                "schema": 3,
                "status": 0,
                "client_exit_status": 3,
                "candidate_state": "pending_origin",
                "report_ready": True,
                "target_sha": target_sha,
                "runner_sha": target_sha,
                "app_target_sha": target_sha,
                "source_binding": None,
                "source_binding_sha256": None,
                "run_id": "12345",
                "run_attempt": "1",
                "profile_id": "authenticated-page-load-v1",
                "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
            }

            def verify(*, timeout: str = "false", text: str | None = None) -> subprocess.CompletedProcess[str]:
                receipt.write_text(
                    text if text is not None else json.dumps(payload),
                    encoding="utf-8",
                )
                return subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        receipt_verifier.group("script"),
                        str(receipt),
                        str(report),
                        str(source_input),
                        payload["target_sha"],
                        payload["app_target_sha"],
                        payload["run_id"],
                        payload["run_attempt"],
                        payload["profile_id"],
                        timeout,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )

            self.assertEqual(verify().returncode, 0)
            self.assertNotEqual(verify(timeout="true").returncode, 0)
            self.assertNotEqual(
                verify(text=json.dumps({**payload, "client_exit_status": 1})).returncode,
                0,
            )
            self.assertNotEqual(
                verify(text=json.dumps(payload)[:-1] + ',"schema":3}').returncode,
                0,
            )
            report.write_bytes(report_bytes + b"tampered")
            self.assertNotEqual(verify().returncode, 0)

            report_payload = {
                "source_git_sha": target_sha,
                "app_target_sha": target_sha,
                "source_binding": None,
                "source_binding_sha256": None,
                "worker_report_schema": 2,
                "report_complete": True,
                "passed": False,
                "authoritative": False,
                "dispatchable": False,
                "namespace_closed": True,
                "isolation": "pid_namespace",
                "partial_work": True,
                "inflight_unknown": True,
                "acceptance": {
                    "passed": False,
                    "decision": "LOAD RUN FAILED",
                    "contract_ok": False,
                },
                "runtime_supervisor": {
                    "protocol": 1,
                    "isolation": "pid_namespace",
                    "reason": "none",
                    "signal": None,
                    "namespace_closed": True,
                    "descendants_reaped": True,
                    "returncode": 1,
                    "partial_work": True,
                    "inflight_unknown": True,
                    "report_error": None,
                },
                "worker_failure": {
                    "schema": 1,
                    "stage": "worker_callback",
                    "exception_class": "value_error",
                    "module": "load",
                    "line": 123,
                    "traceback_truncated": False,
                },
            }
            report_bytes = json.dumps(report_payload, sort_keys=True).encode("ascii") + b"\n"
            report.write_bytes(report_bytes)
            payload.update(
                {
                    "client_exit_status": 1,
                    "candidate_state": "failed",
                    "report_sha256": hashlib.sha256(report_bytes).hexdigest(),
                }
            )
            failed_diagnostic = verify()
            self.assertEqual(failed_diagnostic.returncode, 0, failed_diagnostic.stderr)
            self.assertEqual(failed_diagnostic.stdout.strip(), "worker_failure")
            wrong_supervisor = {
                **report_payload,
                "runtime_supervisor": {
                    **report_payload["runtime_supervisor"],
                    "signal": 9,
                },
            }
            report_bytes = json.dumps(wrong_supervisor, sort_keys=True).encode("ascii") + b"\n"
            report.write_bytes(report_bytes)
            payload["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()
            self.assertNotEqual(verify().returncode, 0)
            unknown_failure = {
                **report_payload,
                "worker_failure": {
                    **report_payload["worker_failure"],
                    "raw_error": "must be rejected",
                },
            }
            report_bytes = json.dumps(unknown_failure, sort_keys=True).encode("ascii") + b"\n"
            report.write_bytes(report_bytes)
            payload["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()
            self.assertNotEqual(verify().returncode, 0)

    def test_cleanup_exports_and_projection_are_failure_bearing(self) -> None:
        finalizer = self.jobs["fixture-finalize"]
        self.assertIn("external-cleanup-exports", finalizer)
        self.assertNotIn("actions/checkout@", finalizer)
        self.assertIn(
            "HOST_TOOLS_SHA: ${{ needs.resolve-host-tools-pin.outputs.host_tools_sha }}",
            finalizer,
        )
        self.assertIn('"$retained_load_dispatcher" external-finalize', finalizer)
        self.assertIn('"$retained_load_dispatcher" \\\n              external-cleanup-exports', finalizer)
        # Fixture setup and DB cleanup retain their current-release helpers;
        # only completion-marker creation and exact export deletion use C6.
        fixture_setup = self.jobs["fixture-setup"]
        cpu_job = self.jobs["cpu-diagnostic-pair"]
        self.assertIn(
            "/opt/oldsparky/platform/current/tools/platform_workflow_remote_dispatch.py external-fixture",
            fixture_setup,
        )
        self.assertIn('external-cleanup --run-attempt "$GITHUB_RUN_ATTEMPT"', finalizer)
        self.assertIn("cleanup_exports_status=", finalizer)
        self.assertIn("cleanup_status\" != 0 || \"$cleanup_exports_status\" != 0", finalizer)
        self.assertIn("cleanup summary projection input is invalid", finalizer)
        self.assertIn("cleanup_export_marker_cleanup_status", finalizer)
        self.assertIn("cleanup_export_error_class", finalizer)
        fixture_cleanup = _step_script(
            fixture_setup, "Remove fixture-setup SSH material"
        )
        finalizer_cleanup = _step_script(finalizer, "Remove finalizer SSH material")
        cpu_steps = yaml.safe_load(self.source)["jobs"]["cpu-diagnostic-pair"]["steps"]
        cpu_step_indexes = {
            step.get("name"): index for index, step in enumerate(cpu_steps)
        }
        cleanup_step = next(
            step for step in cpu_steps if step.get("name") == "Remove diagnostic SSH material"
        )
        upload_step = next(
            step for step in cpu_steps if step.get("name") == "Publish only the bounded diagnostic summary"
        )
        sanitize_step = next(
            step
            for step in cpu_steps
            if step.get("name") == "Project the CPU diagnostic report through its closed schema"
        )
        capacity_fingerprint_upload = next(
            step
            for step in cpu_steps
            if step.get("name") == "Publish the bound SSR capacity diagnostic fingerprint"
        )
        capacity_ssh_cleanup = next(
            step
            for step in cpu_steps
            if step.get("name") == "Remove SSR capacity SSH material"
        )
        capacity_sanitize = next(
            step
            for step in cpu_steps
            if step.get("name") == "Project the SSR capacity report through its closed schema"
        )
        capacity_sanitizer_rejection_upload = next(
            step
            for step in cpu_steps
            if step.get("name") == "Publish bounded SSR sanitizer rejection details"
        )
        self.assertLess(
            cpu_step_indexes["Run the fixed authenticated workspace CPU pair"],
            cpu_step_indexes["Remove diagnostic SSH material"],
        )
        self.assertLess(
            cpu_step_indexes["Remove diagnostic SSH material"],
            cpu_step_indexes["Publish only the bounded diagnostic summary"],
        )
        self.assertEqual(cleanup_step.get("id"), "remove-diagnostic-ssh-material")
        self.assertEqual(cleanup_step.get("if"), "${{ always() }}")
        self.assertEqual(
            sum(step.get("id") == cleanup_step["id"] for step in cpu_steps), 1
        )
        self.assertEqual(
            upload_step.get("if"),
            "${{ always() && steps.sanitize-cpu-report.outcome == 'success' }}",
        )
        self.assertEqual(
            upload_step["with"]["path"],
            "${{ runner.temp }}/cpu-diagnostic-report/cpu-diagnostic.json",
        )
        self.assertNotIn("report.json", upload_step["with"]["path"])
        self.assertEqual(
            sanitize_step.get("if"),
            "${{ always() && inputs.ssr_capacity_diagnostic_only != true && steps.cpu-pair.outputs.pair_status != '' && steps.remove-diagnostic-ssh-material.outcome == 'success' }}",
        )
        self.assertIn(
            "steps.remove-diagnostic-ssh-material.outcome == 'success'",
            sanitize_step["if"],
        )
        sanitizer_condition = sanitize_step["if"][len("${{"):-len("}}")].strip()
        for cleanup_outcome, expected in (("success", True), ("failure", False)):
            expression = sanitizer_condition
            for original, replacement in (
                ("always()", "always_true"),
                ("inputs.ssr_capacity_diagnostic_only != true", "not ssr_only"),
                ("steps.cpu-pair.outputs.pair_status != ''", "pair_status_present"),
                (
                    "steps.remove-diagnostic-ssh-material.outcome == 'success'",
                    "ssh_cleanup_success",
                ),
            ):
                expression = expression.replace(original, replacement)
            expression = expression.replace("&&", "and")
            self.assertEqual(
                bool(
                    eval(
                        expression,
                        {"__builtins__": {}},
                        {
                            "always_true": True,
                            "ssr_only": False,
                            "pair_status_present": True,
                            "ssh_cleanup_success": cleanup_outcome == "success",
                        },
                    )
                ),
                expected,
            )
        # Candidate sanitization must not execute if private SSH material may
        # remain on this runner; the raw report stays private in that case.
        self.assertNotIn("steps.cpu-pair.outcome", upload_step["if"])
        self.assertIn("steps.sanitize-cpu-report.outcome == 'success'", upload_step["if"])
        upload_condition = upload_step["if"][len("${{"):-len("}}")].strip()
        upload_condition = upload_condition.replace("always()", "always_true")
        upload_condition = upload_condition.replace(
            "steps.sanitize-cpu-report.outcome == 'success'", "sanitizer_success"
        ).replace("&&", "and")
        for sanitizer_outcome, expected in (
            ("success", True), ("failure", False), ("skipped", False),
        ):
            with self.subTest(cpu_sanitizer_outcome=sanitizer_outcome):
                self.assertEqual(
                    bool(
                        eval(
                            upload_condition,
                            {"__builtins__": {}},
                            {
                                "always_true": True,
                                "sanitizer_success": sanitizer_outcome == "success",
                            },
                        )
                    ),
                    expected,
                )
        self.assertEqual(capacity_ssh_cleanup.get("id"), "remove-ssr-capacity-ssh")
        self.assertIn(
            "steps.remove-ssr-capacity-ssh.outcome == 'success'",
            capacity_sanitize["if"],
        )
        self.assertIn(
            '--diagnostic-output "$RUNNER_TEMP/ssr-capacity-report/sanitizer-failure.json"',
            capacity_sanitize["run"],
        )
        self.assertIn("always()", capacity_sanitizer_rejection_upload["if"])
        self.assertIn(
            "steps.remove-diagnostic-ssh-material.outcome == 'success'",
            capacity_sanitizer_rejection_upload["if"],
        )
        self.assertIn(
            "steps.remove-ssr-capacity-ssh.outcome == 'success'",
            capacity_sanitizer_rejection_upload["if"],
        )
        self.assertIn("steps.sanitize-ssr-capacity.outcome == 'failure'", capacity_sanitizer_rejection_upload["if"])
        self.assertEqual(
            capacity_sanitizer_rejection_upload["with"]["path"],
            "${{ runner.temp }}/ssr-capacity-report/sanitizer-failure.json",
        )
        self.assertEqual(capacity_sanitizer_rejection_upload["with"]["if-no-files-found"], "ignore")
        self.assertEqual(capacity_sanitizer_rejection_upload["with"]["retention-days"], 1)
        self.assertNotIn("report.json", capacity_sanitizer_rejection_upload["with"]["path"])
        self.assertNotIn("failure-fingerprint.json", capacity_sanitizer_rejection_upload["with"]["path"])
        self.assertIn("always()", capacity_fingerprint_upload["if"])
        self.assertIn(
            "inputs.ssr_capacity_diagnostic_only == true",
            capacity_fingerprint_upload["if"],
        )
        self.assertIn(
            "steps.remove-diagnostic-ssh-material.outcome == 'success'",
            capacity_fingerprint_upload["if"],
        )
        self.assertIn(
            "steps.remove-ssr-capacity-ssh.outcome == 'success'",
            capacity_fingerprint_upload["if"],
        )
        self.assertIn(
            "steps.ssr-capacity.outputs.capacity_status != '0'",
            capacity_fingerprint_upload["if"],
        )
        cpu_configure = _step_script(
            cpu_job, "Configure pinned production SSH for the trusted parent"
        )
        cpu_cleanup = _step_script(cpu_job, "Remove diagnostic SSH material")

        for job, configure_name, directory_name in (
            (fixture_setup, "Configure production SSH", "production-external-load-ssh-setup"),
            (finalizer, "Configure finalizer SSH", "production-external-load-ssh-finalize"),
            (cpu_job, "Configure pinned production SSH for the trusted parent", "external-ssh"),
        ):
            configure = _step_script(job, configure_name)
            with tempfile.TemporaryDirectory(prefix="external-load-ssh-config-") as temp:
                runner_temp = Path(temp)
                fake_bin = runner_temp / "fake-bin"
                fake_bin.mkdir()
                (fake_bin / "timeout").write_text(
                    "#!/bin/bash\nshift 2\nexec \"$@\"\n", encoding="ascii"
                )
                (fake_bin / "ssh-keyscan").write_text(
                    "#!/bin/bash\nprintf '%s ssh-ed25519 AAAA\\n' \"${!#}\"\n",
                    encoding="ascii",
                )
                (fake_bin / "ssh-keygen").write_text(
                    "#!/bin/bash\nprintf '%s\\n' '256 SHA256:1SvoVPU2QXAxj3TlwX3DO/7wGPdl3WcKXPIM87xSQ+Y fixture-host (ED25519)'\n",
                    encoding="ascii",
                )
                for executable in fake_bin.iterdir():
                    executable.chmod(0o755)
                env_file = runner_temp / "github-env"
                env_file.touch()
                configure_env = {
                    **os.environ,
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_RUN_ID": f"codex-config-{os.getpid()}",
                    "GITHUB_ENV": str(env_file),
                    "PROD_SSH_HOST": "fixture-host",
                    "PROD_SSH_KEY": "fixture-only-key-material",
                    "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                }
                completed = subprocess.run(
                    ["/bin/bash", "-c", configure],
                    capture_output=True,
                    text=True,
                    env=configure_env,
                    timeout=10,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                ssh_dir = runner_temp / directory_name
                resolved = subprocess.run(
                    ["/usr/bin/ssh", "-G", "-F", str(ssh_dir / "config"), "fixture-user@fixture-host"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(resolved.returncode, 0, resolved.stderr)
                self.assertRegex(resolved.stdout, r"(?m)^controlmaster false$")
                self.assertNotRegex(resolved.stdout, r"(?m)^controlpath ")
                self.assertRegex(resolved.stdout, r"(?m)^controlpersist no$")
                self.assertIn("ControlPath none", configure)
                self.assertNotIn("control_path=", configure)
                self.assertNotIn("ControlMaster auto", configure)
                self.assertNotIn("ControlPersist 15m", configure)

        for cleanup in (fixture_cleanup, finalizer_cleanup, cpu_cleanup):
            self.assertNotIn('"$control_path"', cleanup)
            self.assertNotIn("-O exit", cleanup)

        self.assertNotIn("control_path=", cpu_configure)
        self.assertIn("ControlMaster no", cpu_configure)
        self.assertIn("ControlPersist no", cpu_configure)
        self.assertIn("ControlPath none", cpu_configure)
        self.assertNotIn("ControlMaster auto", cpu_configure)
        self.assertNotIn("ControlPersist 15m", cpu_configure)
        self.assertNotIn("old-sparky-external-load-ssh-cpudiag-", cpu_configure)
        self.assertNotIn("old-sparky-external-load-ssh-cpudiag-", cpu_cleanup)

        source_sha = "a" * 40
        run_id = "123456789"
        attempt = "1"

        def run_cpu_cleanup(runner_temp: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["/bin/bash", "-c", cpu_cleanup],
                capture_output=True,
                text=True,
                env={
                    "RUNNER_TEMP": str(runner_temp),
                    "TARGET_SHA": source_sha,
                    "GITHUB_RUN_ID": run_id,
                    "GITHUB_RUN_ATTEMPT": attempt,
                },
                timeout=10,
            )

        def make_cpu_ssh_dir(runner_temp: Path) -> tuple[Path, dict[str, object]]:
            ssh_dir = runner_temp / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            for name, value in {
                "id_ed25519": "fixture key",
                "known_hosts": "fixture host key",
                "config": "Host *\n  ControlMaster no\n  ControlPersist no\n  ControlPath none\n",
            }.items():
                path = ssh_dir / name
                path.write_text(value, encoding="ascii")
                path.chmod(0o600)
            metadata = ssh_dir.stat(follow_symlinks=False)
            binding: dict[str, object] = {
                "source_sha": source_sha,
                "run_id": run_id,
                "attempt": attempt,
                "config_dir_dev": metadata.st_dev,
                "config_dir_ino": metadata.st_ino,
            }
            return ssh_dir, binding

        def write_cpu_report(
            runner_temp: Path,
            binding: dict[str, object],
            *,
            safe: object = True,
            material_hidden: object = True,
            report_binding: dict[str, object] | None = None,
        ) -> Path:
            report_dir = runner_temp / "cpu-diagnostic-report"
            report_dir.mkdir(mode=0o700)
            report_path = report_dir / "report.json"
            payload = {
                "schema": 1,
                "source_sha": source_sha,
                "external_run_id": run_id,
                "external_run_attempt": attempt,
                "ssh_material_safe_to_remove": safe,
                "ssh_material_binding": binding if report_binding is None else report_binding,
            }
            report_path.write_text(
                json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
                + "\n",
                encoding="ascii",
            )
            report_path.chmod(0o600)
            lifecycle_path = report_dir / "ssh-lifecycle.json"
            lifecycle_payload = {
                "schema": 1,
                "event": "cpu_diagnostic_ssh_lifecycle",
                "source_sha": source_sha,
                "run_id": run_id,
                "attempt": attempt,
                "config_dir_dev": binding["config_dir_dev"],
                "config_dir_ino": binding["config_dir_ino"],
                "material_hidden": material_hidden,
            }
            lifecycle_path.write_text(
                json.dumps(
                    lifecycle_payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")
                ) + "\n",
                encoding="ascii",
            )
            lifecycle_path.chmod(0o600)
            return report_path

        # The exact positive report binds the expected source, run, attempt,
        # and inode before removing only this run's private SSH material.
        with tempfile.TemporaryDirectory(prefix="external-load-cpudiag-cleanup-") as temp:
            runner_temp = Path(temp)
            ssh_dir, binding = make_cpu_ssh_dir(runner_temp)
            write_cpu_report(runner_temp, binding)
            unrelated_socket = runner_temp / "old-sparky-external-load-ssh-cpudiag-other"
            unrelated_socket.write_text("unrelated run marker", encoding="ascii")
            # The exact report proves the SSH lifecycle is safe to clean up.
            # The helper may restore the directory after its child is reaped,
            # so this finalizer binds and removes that exact directory.
            self.assertTrue(ssh_dir.is_dir())
            completed = run_cpu_cleanup(runner_temp)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(ssh_dir.exists())
            self.assertEqual(unrelated_socket.read_text(encoding="ascii"), "unrelated run marker")

        # A typed false hidden-state marker is valid when the report separately
        # proves safe removal and the exact run/source/directory inventory binds.
        with tempfile.TemporaryDirectory(prefix="external-load-cpudiag-cleanup-unhidden-") as temp:
            runner_temp = Path(temp)
            ssh_dir, binding = make_cpu_ssh_dir(runner_temp)
            write_cpu_report(runner_temp, binding, material_hidden=False)
            completed = run_cpu_cleanup(runner_temp)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(ssh_dir.exists())

        # Missing, incorrectly typed, unsafe, stale, replaced, or symlink reports
        # fail closed and leave the exact SSH material available for diagnosis.
        for report_case in (
            "missing", "false", "string_true", "stale", "replaced", "symlink", "duplicate",
            "early_missing", "early_stale", "early_string", "early_false_unsafe", "early_symlink",
        ):
            with self.subTest(report_case=report_case), tempfile.TemporaryDirectory(
                prefix="external-load-cpudiag-cleanup-reject-"
            ) as temp:
                runner_temp = Path(temp)
                ssh_dir, binding = make_cpu_ssh_dir(runner_temp)
                report_dir = runner_temp / "cpu-diagnostic-report"
                report_dir.mkdir(mode=0o700)
                report_path = report_dir / "report.json"
                lifecycle_path = report_dir / "ssh-lifecycle.json"
                lifecycle_payload = {
                    "schema": 1,
                    "event": "cpu_diagnostic_ssh_lifecycle",
                    "source_sha": source_sha,
                    "run_id": run_id,
                    "attempt": attempt,
                    "config_dir_dev": binding["config_dir_dev"],
                    "config_dir_ino": binding["config_dir_ino"],
                    "material_hidden": True,
                }
                if report_case != "early_missing":
                    if report_case == "early_stale":
                        lifecycle_payload["run_id"] = "123456788"
                    if report_case == "early_string":
                        lifecycle_payload["material_hidden"] = "true"
                    if report_case == "early_false_unsafe":
                        lifecycle_payload["material_hidden"] = False
                    lifecycle_bytes = json.dumps(
                        lifecycle_payload,
                        ensure_ascii=True,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ) + "\n"
                    if report_case == "early_symlink":
                        target = report_dir / "lifecycle-target.json"
                        target.write_text(lifecycle_bytes, encoding="ascii")
                        target.chmod(0o600)
                        lifecycle_path.symlink_to(target.name)
                    else:
                        lifecycle_path.write_text(lifecycle_bytes, encoding="ascii")
                        lifecycle_path.chmod(0o600)
                if report_case != "missing":
                    stale_binding = dict(binding)
                    if report_case == "stale":
                        stale_binding["run_id"] = "123456788"
                    if report_case == "replaced":
                        stale_binding["config_dir_ino"] = int(binding["config_dir_ino"]) + 1
                    payload = {
                        "schema": 1,
                        "ssh_material_safe_to_remove": (
                            "true"
                            if report_case == "string_true"
                            else False
                            if report_case in {"false", "early_false_unsafe"}
                            else True
                        ),
                        "ssh_material_binding": stale_binding,
                    }
                    if report_case == "symlink":
                        target = report_dir / "target.json"
                        target.write_text(json.dumps(payload), encoding="ascii")
                        target.chmod(0o600)
                        report_path.symlink_to(target.name)
                    elif report_case == "duplicate":
                        report_path.write_text(
                            '{"schema":1,"schema":1,"source_sha":"'
                            + source_sha
                            + '","external_run_id":"'
                            + run_id
                            + '","external_run_attempt":"'
                            + attempt
                            + '","ssh_material_safe_to_remove":true,"ssh_material_binding":'
                            + json.dumps(stale_binding)
                            + "}\n",
                            encoding="ascii",
                        )
                        report_path.chmod(0o600)
                    else:
                        report_path.write_text(json.dumps(payload), encoding="ascii")
                        report_path.chmod(0o600)
                completed = run_cpu_cleanup(runner_temp)
                self.assertNotEqual(completed.returncode, 0)
                self.assertTrue((ssh_dir / "id_ed25519").is_file())

        with tempfile.TemporaryDirectory(prefix="external-load-ssh-cleanup-") as temp:
            runner_temp = Path(temp)
            ssh_dir = runner_temp / "production-external-load-ssh-setup"
            ssh_dir.mkdir()
            (ssh_dir / "id_ed25519").write_text("test key material", encoding="ascii")
            (ssh_dir / "config").write_text("test config", encoding="ascii")
            output_path = runner_temp / "github-output"
            output_path.touch()
            env_file = runner_temp / "github-env"
            env_file.touch()
            fixture_env = {
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_RUN_ID": f"codex-test-{os.getpid()}",
                "GITHUB_OUTPUT": str(output_path),
                "GITHUB_ENV": str(env_file),
            }
            completed = subprocess.run(
                ["/bin/bash", "-c", fixture_cleanup],
                capture_output=True,
                text=True,
                env=fixture_env,
                timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(output_path.read_text(encoding="ascii"), "ssh_cleanup_status=0\n")
            self.assertFalse(ssh_dir.exists())

        with tempfile.TemporaryDirectory(prefix="external-load-ssh-cleanup-fail-") as temp:
            runner_temp = Path(temp)
            target = runner_temp / "unexpected-target"
            target.mkdir()
            ssh_dir = runner_temp / "production-external-load-ssh-setup"
            ssh_dir.symlink_to(target, target_is_directory=True)
            output_path = runner_temp / "github-output"
            output_path.touch()
            env_file = runner_temp / "github-env"
            env_file.touch()
            completed = subprocess.run(
                ["/bin/bash", "-c", fixture_cleanup],
                capture_output=True,
                text=True,
                env={
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_RUN_ID": f"codex-test-fail-{os.getpid()}",
                    "GITHUB_OUTPUT": str(output_path),
                    "GITHUB_ENV": str(env_file),
                },
                timeout=10,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(output_path.read_text(encoding="ascii"), "")

        self.assertLess(
            finalizer_cleanup.index('test -z "${SSH_DIR:-}"'),
            finalizer_cleanup.index("ssh_cleanup_status=0"),
        )
        with tempfile.TemporaryDirectory(prefix="external-load-finalizer-ssh-cleanup-") as temp:
            runner_temp = Path(temp)
            ssh_dir = runner_temp / "production-external-load-ssh-finalize"
            ssh_dir.mkdir()
            (ssh_dir / "id_ed25519").write_text("test key material", encoding="ascii")
            (ssh_dir / "config").write_text("test config", encoding="ascii")
            output_path = runner_temp / "github-output"
            output_path.touch()
            env_file = runner_temp / "github-env"
            env_file.touch()
            finalizer_env = {
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_RUN_ID": f"codex-finalizer-test-{os.getpid()}",
                "GITHUB_OUTPUT": str(output_path),
                "GITHUB_ENV": str(env_file),
            }
            completed = subprocess.run(
                ["/bin/bash", "-c", finalizer_cleanup],
                capture_output=True,
                text=True,
                env=finalizer_env,
                timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertFalse(ssh_dir.exists())
            self.assertEqual(output_path.read_text(encoding="ascii"), "ssh_cleanup_status=0\n")

        with tempfile.TemporaryDirectory(prefix="external-load-finalizer-ssh-cleanup-fail-") as temp:
            runner_temp = Path(temp)
            target = runner_temp / "unexpected-target"
            target.mkdir()
            ssh_dir = runner_temp / "production-external-load-ssh-finalize"
            ssh_dir.symlink_to(target, target_is_directory=True)
            output_path = runner_temp / "github-output"
            output_path.touch()
            env_file = runner_temp / "github-env"
            env_file.touch()
            completed = subprocess.run(
                ["/bin/bash", "-c", finalizer_cleanup],
                capture_output=True,
                text=True,
                env={
                    "RUNNER_TEMP": str(runner_temp),
                    "GITHUB_RUN_ID": f"codex-finalizer-fail-{os.getpid()}",
                    "GITHUB_OUTPUT": str(output_path),
                    "GITHUB_ENV": str(env_file),
                },
                timeout=10,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertEqual(output_path.read_text(encoding="ascii"), "")

        pin_job = self.jobs["resolve-host-tools-pin"]
        self.assertIn("Checkout exact target as untrusted source data", pin_job)
        self.assertIn("platform_host_tools_pin.py resolve", pin_job)
        self.assertIn('--target-sha "$TARGET_SHA"', pin_job)
        self.assertNotIn("secrets.PROD_SSH_", pin_job)
        diagnostic = finalizer.split(
            "- name: Diagnose origin evidence publication gate", 1
        )[1].split("- name: Publish origin evidence", 1)[0]
        diagnostic_script = _step_script(
            finalizer, "Diagnose origin evidence publication gate"
        )
        self.assertIn("if: ${{ always() }}", diagnostic)
        self.assertIn("ORIGIN_PUBLISH_GATE", diagnostic_script)
        diagnostic_yaml = yaml.safe_load(self.source)["jobs"]["fixture-finalize"]["steps"]
        diagnostic_upload = next(
            step
            for step in diagnostic_yaml
            if step.get("name") == "Publish closed cleanup failure diagnostic"
        )
        self.assertIn("always()", diagnostic_upload["if"])
        self.assertIn("steps.cleanup_ssh.outcome == 'success'", diagnostic_upload["if"])
        self.assertIn("explicit_conditions_met == 'no'", diagnostic_upload["if"])
        self.assertIn("cleanup-diagnostic.json", diagnostic_upload["with"]["path"])
        self.assertIn("retention-days: 1", self.source)
        self.assertNotIn("${{", diagnostic_script)
        self.assertNotIn("secrets.", diagnostic)
        workflow = yaml.safe_load(self.source)
        diagnostic_step = next(
            step
            for step in workflow["jobs"]["fixture-finalize"]["steps"]
            if step.get("name") == "Diagnose origin evidence publication gate"
        )
        diagnostic_env = diagnostic_step["env"]
        self.assertNotIn("ORIGIN_PRIOR_STEPS_SUCCESS", diagnostic_env)
        for value in diagnostic_env.values():
            with self.subTest(env_expression=value):
                self.assertNotRegex(
                    value,
                    r"\b(?:success|failure|cancelled|always)\s*\(",
                    "GitHub status functions are allowed in steps.if, not steps.env",
                )
        for category in (
            '"missing"',
            '"invalid"',
            '"cancelled"',
            '"skipped"',
            "explicit_conditions_met=",
        ):
            with self.subTest(category=category):
                self.assertIn(category, diagnostic_script)
        allowed_environment = {
            "ORIGIN_NAMESPACE_CLOSED": "0",
            "ORIGIN_MANUAL_REQUIRED": "0",
            "ORIGIN_CLEANUP_SSH_OUTCOME": "success",
            "ORIGIN_REMOTE_STATUS": "0",
            "ORIGIN_OBSERVER_READY": "1",
            "ORIGIN_FINALIZE_STATUS": "0",
            "ORIGIN_CLEANUP_STATUS": "0",
            "ORIGIN_CLEANUP_EXPORTS_STATUS": "0",
            "ORIGIN_CLEANUP_EXPORT_ERROR_CLASS": "none",
            "ORIGIN_SSH_CLEANUP_STATUS": "0",
            "ORIGIN_CLEANUP_IDENTITY_STATUS": "0",
            "ORIGIN_CLEANUP_REMOTE_SSH_EXIT": "0",
            "ORIGIN_CLEANUP_REMOTE_STAGE": "complete",
            "ORIGIN_CLEANUP_REMOTE_DISPATCH_EXIT": "0",
            "ORIGIN_CLEANUP_REMOTE_CHILD_STATE": "exited",
            "ORIGIN_CLEANUP_REMOTE_CHILD_EXIT": "0",
            "ORIGIN_CLEANUP_REMOTE_STDOUT_EOF": "true",
            "ORIGIN_CLEANUP_REMOTE_TIMED_OUT": "false",
            "ORIGIN_CLEANUP_REMOTE_DIAGNOSTIC_STATUS": "0",
            "ORIGIN_SOURCE_SHA": "a" * 40,
            "GITHUB_SHA": "a" * 40,
            "ORIGIN_APP_SHA": "b" * 40,
            "ORIGIN_RUN_ID": "123456",
            "ORIGIN_RUN_ATTEMPT": "2",
            "ORIGIN_PROFILE_ID": "ready-vote-slo-v2",
        }
        with tempfile.TemporaryDirectory(prefix="external-load-origin-diagnostic-") as temp:
            evidence_root = Path(temp) / "external-evidence"
            evidence_root.mkdir(mode=0o700)
            output_path = Path(temp) / "github-output"
            output_path.touch()
            valid_summary = subprocess.run(
                ["/bin/bash", "-c", diagnostic_script],
                check=True,
                capture_output=True,
                text=True,
                env={
                    **allowed_environment,
                    "RUNNER_TEMP": temp,
                    "GITHUB_OUTPUT": str(output_path),
                },
                timeout=10,
            ).stdout
            self.assertIn("explicit_conditions_met=yes", valid_summary)
            diagnostic_path = evidence_root / "cleanup-diagnostic.json"
            diagnostic = json.loads(diagnostic_path.read_text(encoding="ascii"))
            self.assertEqual(
                set(diagnostic),
                {
                    "schema", "source_sha", "app_sha", "run_id", "run_attempt",
                    "profile_id", "conditions", "explicit_conditions_met",
                },
            )
            self.assertEqual(diagnostic["schema"], 2)
            self.assertEqual(diagnostic["source_sha"], "a" * 40)
            self.assertEqual(diagnostic["app_sha"], "b" * 40)
            self.assertEqual(diagnostic["run_id"], "123456")
            self.assertEqual(diagnostic["run_attempt"], "2")
            self.assertEqual(diagnostic["profile_id"], "ready-vote-slo-v2")
            self.assertEqual(diagnostic["explicit_conditions_met"], "yes")
            self.assertEqual(diagnostic["conditions"]["cleanup_stage"], "complete")
            self.assertEqual(output_path.read_text(encoding="ascii"), "explicit_conditions_met=yes\n")
            self.assertEqual(diagnostic_path.stat().st_mode & 0o777, 0o600)

        invalid_environment = dict(allowed_environment)
        invalid_environment["ORIGIN_REMOTE_STATUS"] = "0\nraw-path-or-secret"
        invalid_environment["ORIGIN_CLEANUP_SSH_OUTCOME"] = "skipped"
        invalid_environment.pop("ORIGIN_FINALIZE_STATUS")
        invalid_summary = subprocess.run(
            ["/bin/bash", "-c", diagnostic_script],
            check=True,
            capture_output=True,
            text=True,
            env=invalid_environment,
            timeout=10,
        ).stdout
        self.assertIn("remote=invalid", invalid_summary)
        self.assertIn("ssh_step=skipped", invalid_summary)
        self.assertIn("finalize=missing", invalid_summary)
        self.assertIn("explicit_conditions_met=no", invalid_summary)
        self.assertNotIn("raw-path-or-secret", invalid_summary)
        with tempfile.TemporaryDirectory(prefix="external-load-origin-failure-") as temp:
            evidence_root = Path(temp) / "external-evidence"
            evidence_root.mkdir(mode=0o700)
            output_path = Path(temp) / "github-output"
            output_path.touch()
            failure_environment = {
                **allowed_environment,
                "ORIGIN_REMOTE_STATUS": "0\nsecret-path-marker",
                "ORIGIN_CLEANUP_REMOTE_STAGE": "untrusted-stage",
                "ORIGIN_CLEANUP_REMOTE_CHILD_EXIT": "7",
                "RUNNER_TEMP": temp,
                "GITHUB_OUTPUT": str(output_path),
            }
            subprocess.run(
                ["/bin/bash", "-c", diagnostic_script],
                check=True,
                capture_output=True,
                text=True,
                env=failure_environment,
                timeout=10,
            )
            failure_path = evidence_root / "cleanup-diagnostic.json"
            failure_diagnostic = json.loads(failure_path.read_text(encoding="ascii"))
            self.assertEqual(failure_diagnostic["explicit_conditions_met"], "no")
            self.assertEqual(failure_diagnostic["conditions"]["remote"], "invalid")
            self.assertEqual(failure_diagnostic["conditions"]["cleanup_stage"], "invalid")
            self.assertEqual(failure_diagnostic["conditions"]["cleanup_child_exit"], "7")
            self.assertNotIn("secret-path-marker", failure_path.read_text(encoding="ascii"))
            self.assertEqual(output_path.read_text(encoding="ascii"), "explicit_conditions_met=no\n")
        with tempfile.TemporaryDirectory(prefix="external-load-origin-missing-stage-") as temp:
            evidence_root = Path(temp) / "external-evidence"
            evidence_root.mkdir(mode=0o700)
            output_path = Path(temp) / "github-output"
            output_path.touch()
            missing_environment = dict(allowed_environment)
            missing_environment.pop("ORIGIN_CLEANUP_REMOTE_CHILD_EXIT")
            missing_environment.update(
                {"RUNNER_TEMP": temp, "GITHUB_OUTPUT": str(output_path)}
            )
            subprocess.run(
                ["/bin/bash", "-c", diagnostic_script],
                check=True,
                capture_output=True,
                text=True,
                env=missing_environment,
                timeout=10,
            )
            missing_diagnostic = json.loads(
                (evidence_root / "cleanup-diagnostic.json").read_text(encoding="ascii")
            )
            self.assertEqual(missing_diagnostic["explicit_conditions_met"], "no")
            self.assertEqual(missing_diagnostic["conditions"]["cleanup_child_exit"], "missing")

        publish = finalizer.split("- name: Publish origin evidence", 1)[1].split(
            "\n      - name:", 1
        )[0]
        for gate_input in (
            "always()",
            "needs.namespace-containment-barrier.outputs.namespace_closed_status == '0'",
            "needs.namespace-containment-manual-barrier.outputs.manual_required == '0'",
            "steps.cleanup_ssh.outcome == 'success'",
            "steps.external-finalize.outputs.remote_status == '0'",
            "steps.external-finalize.outputs.observer_ready == '1'",
            "steps.external-finalize.outputs.finalize_status == '0'",
            "steps.cleanup.outputs.cleanup_status == '0'",
            "steps.cleanup.outputs.cleanup_remote_ssh_exit_code == '0'",
            "steps.cleanup.outputs.cleanup_remote_diagnostic_status == '0'",
            "steps.cleanup.outputs.cleanup_remote_dispatch_exit_code == '0'",
            "steps.cleanup.outputs.cleanup_remote_stage == 'complete'",
            "steps.cleanup.outputs.cleanup_remote_child_state == 'exited'",
            "steps.cleanup.outputs.cleanup_remote_child_exit == '0'",
            "steps.cleanup.outputs.cleanup_remote_stdout_eof == 'true'",
            "steps.cleanup.outputs.cleanup_remote_timed_out == 'false'",
            "steps.cleanup.outputs.cleanup_exports_status == '0'",
            "steps.cleanup_ssh.outputs.ssh_cleanup_status != ''",
            "steps.cleanup_ssh.outputs.ssh_cleanup_status == '0'",
            "steps.revalidate-finalizer.outputs.cleanup_identity_status == '0'",
        ):
            with self.subTest(gate_input=gate_input):
                self.assertIn(gate_input, publish)
        self.assertNotIn("success()", publish)

        evaluator_steps = yaml.safe_load(self.source)["jobs"]["evaluate-load"]["steps"]
        evidence_upload = next(
            step for step in evaluator_steps if step.get("name") == "Publish external load evidence"
        )
        self.assertIn(
            "needs.fixture-finalize.outputs.ssh_cleanup_status != ''",
            evidence_upload["if"],
        )
        self.assertIn(
            "needs.fixture-finalize.outputs.ssh_cleanup_status == '0'",
            evidence_upload["if"],
        )
        self.assertIn(
            "needs.fixture-setup.outputs.ssh_cleanup_status != ''",
            evidence_upload["if"],
        )
        self.assertIn(
            "needs.fixture-setup.outputs.ssh_cleanup_status == '0'",
            evidence_upload["if"],
        )

        evaluator = self.jobs["evaluate-load"]
        self.assertIn("sanitizer_status=0", evaluator)
        self.assertIn("External evidence projection/sanitizer failed.", evaluator)

    def test_export_status_marker_is_bounded_and_reaches_public_diagnostics(self) -> None:
        workflows = (
            REPO_ROOT / ".github/workflows/platform-production-external-load.yml",
            REPO_ROOT / ".github/workflows/platform-production-retained-load-cleanup.yml",
        )
        marker = b"ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=export_entry_unlink_failed\n"
        oversized = b"x" * 129
        for workflow_path in workflows:
            source = workflow_path.read_text(encoding="utf-8")
            parser_match = re.search(
                r'cleanup_export_error_class="\$\(/usr/bin/python3 -I - "\$export_marker_path" '
                r'"\$cleanup_export_status" <<\'PY\'\n(?P<body>.*?)^\s*PY\n\s*\)"',
                source,
                re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(parser_match, workflow_path.name)
            parser = textwrap.dedent(parser_match.group("body"))
            removal_match = re.search(
                r'(?P<body>rm -f -- "\$export_marker_path"\n'
                r'\s*if \[\[ ! -e "\$export_marker_path" && ! -L "\$export_marker_path" \]\]; then\n'
                r'.*?^\s*fi)$',
                source,
                re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(removal_match, workflow_path.name)
            removal = textwrap.dedent(removal_match.group("body"))
            document = yaml.safe_load(source)
            if workflow_path.name == "platform-production-external-load.yml":
                job = document["jobs"]["fixture-finalize"]
                diagnostic_step = next(
                    step for step in job["steps"]
                    if step.get("name") == "Diagnose origin evidence publication gate"
                )
                output_path = "external-evidence/cleanup-diagnostic.json"
                env = {
                    "GITHUB_SHA": "a" * 40,
                    "ORIGIN_NAMESPACE_CLOSED": "0", "ORIGIN_MANUAL_REQUIRED": "0",
                    "ORIGIN_CLEANUP_SSH_OUTCOME": "success", "ORIGIN_REMOTE_STATUS": "0",
                    "ORIGIN_OBSERVER_READY": "1", "ORIGIN_FINALIZE_STATUS": "0",
                    "ORIGIN_CLEANUP_STATUS": "1", "ORIGIN_CLEANUP_REMOTE_SSH_EXIT": "0",
                    "ORIGIN_CLEANUP_REMOTE_STAGE": "complete", "ORIGIN_CLEANUP_REMOTE_DISPATCH_EXIT": "0",
                    "ORIGIN_CLEANUP_REMOTE_CHILD_STATE": "exited", "ORIGIN_CLEANUP_REMOTE_CHILD_EXIT": "0",
                    "ORIGIN_CLEANUP_REMOTE_STDOUT_EOF": "true", "ORIGIN_CLEANUP_REMOTE_TIMED_OUT": "false",
                    "ORIGIN_CLEANUP_REMOTE_DIAGNOSTIC_STATUS": "0", "ORIGIN_CLEANUP_EXPORTS_STATUS": "1",
                    "ORIGIN_SSH_CLEANUP_STATUS": "0", "ORIGIN_CLEANUP_IDENTITY_STATUS": "0",
                    "ORIGIN_SOURCE_SHA": "a" * 40, "ORIGIN_APP_SHA": "b" * 40,
                    "ORIGIN_RUN_ID": "123", "ORIGIN_RUN_ATTEMPT": "1", "ORIGIN_PROFILE_ID": "retained-test",
                }
            else:
                job = document["jobs"]["cleanup"]
                diagnostic_step = next(
                    step for step in job["steps"]
                    if step.get("name") == "Diagnose cleanup evidence inputs"
                )
                output_path = "production-retained-cleanup-artifacts/cleanup-diagnostic.json"
                env = {
                    "GITHUB_SHA": "a" * 40,
                    "CLEANUP_REMOTE_EXIT": "1", "CLEANUP_SSH_EXIT_CODE": "0",
                    "CLEANUP_REMOTE_STAGE": "export_cleanup", "CLEANUP_REMOTE_DISPATCH_EXIT": "1",
                    "CLEANUP_REMOTE_CHILD_STATE": "exited", "CLEANUP_REMOTE_CHILD_EXIT": "0",
                    "CLEANUP_REMOTE_STDOUT_EOF": "true", "CLEANUP_REMOTE_TIMED_OUT": "false",
                    "CLEANUP_REMOTE_DIAGNOSTIC_STATUS": "0", "CLEANUP_ARTIFACT_STATUS": "0",
                    "CLEANUP_EXPORT_STATUS": "1", "CLEANUP_SSH_STEP": "success",
                    "CLEANUP_SOURCE_SHA": "a" * 40, "CLEANUP_APP_SHA": "b" * 40,
                    "CLEANUP_RUN_ID": "124", "CLEANUP_RUN_ATTEMPT": "1", "CLEANUP_LOAD_RUN_ID": "123",
                }
            diagnostic_match = re.search(
                r"/usr/bin/python3 - <<'PY'\n(?P<body>.*?)^\s*PY\n",
                diagnostic_step["run"], re.MULTILINE | re.DOTALL,
            )
            self.assertIsNotNone(diagnostic_match, workflow_path.name)
            diagnostic = textwrap.dedent(diagnostic_match.group("body"))
            self.assertIn("export_error_class", diagnostic)

            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                marker_path = root / "marker"

                def parse(raw: bytes | None, status: str) -> str:
                    marker_path.unlink(missing_ok=True)
                    if raw is not None:
                        marker_path.write_bytes(raw)
                        marker_path.chmod(0o600)
                    result = subprocess.run(
                        [sys.executable, "-I", "-", str(marker_path), status],
                        input=parser, text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("ARTIFACT_EXPORT_REMOVE", result.stdout)
                    return result.stdout.strip()

                for raw, status, expected in (
                    (marker, "1", "export_entry_unlink_failed"),
                    (b"ARTIFACT_EXPORT_REMOVE schema=1 status=passed removed_roots=1\n", "0", "none"),
                    (b"untrusted detail\n", "1", "unavailable"),
                    (oversized, "1", "unavailable"),
                    (marker, "0", "unavailable"),
                    (None, "1", "unavailable"),
                ):
                    with self.subTest(workflow=workflow_path.name, expected=expected):
                        parsed = parse(raw, status)
                        self.assertEqual(parsed, expected)
                        case_env = {
                            **os.environ, **env,
                            "RUNNER_TEMP": temp_dir,
                            "GITHUB_OUTPUT": str(root / "github-output"),
                        }
                        (root / "github-output").write_text("", encoding="utf-8")
                        case_env[
                            "ORIGIN_CLEANUP_EXPORT_ERROR_CLASS"
                            if workflow_path.name == "platform-production-external-load.yml"
                            else "CLEANUP_EXPORT_ERROR_CLASS"
                        ] = parsed
                        if workflow_path.name == "platform-production-retained-load-cleanup.yml":
                            case_env["CLEANUP_EXPORT_MARKER_CLEANUP_STATUS"] = "0"
                        diagnostic_path = root / output_path
                        diagnostic_path.unlink(missing_ok=True)
                        projected = subprocess.run(
                            [sys.executable, "-",],
                            input=diagnostic, text=True, capture_output=True,
                            env=case_env, check=False,
                        )
                        self.assertEqual(projected.returncode, 0, projected.stderr)
                        public = json.loads((root / output_path).read_text(encoding="utf-8"))
                        self.assertEqual(public["conditions"]["export_error_class"], parsed)
                        self.assertNotIn("untrusted detail", json.dumps(public))

                for marker_type, cleanup_status, expected_class in (
                    ("regular", "0", "export_entry_unlink_failed"),
                    ("directory", "1", "unavailable"),
                ):
                    marker_path.unlink(missing_ok=True)
                    if marker_type == "regular":
                        marker_path.write_bytes(marker)
                    else:
                        marker_path.mkdir()
                    script = (
                        f'export_marker_path={str(marker_path)!r}\n'
                        'cleanup_export_error_class="export_entry_unlink_failed"\n'
                        'cleanup_export_marker_cleanup_status=1\n'
                        + removal
                        + '\nprintf "%s %s\\n" "$cleanup_export_marker_cleanup_status" "$cleanup_export_error_class"\n'
                    )
                    result = subprocess.run(
                        ["/bin/bash", "-c", script],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        result.stdout.strip(), f"{cleanup_status} {expected_class}"
                    )
                    self.assertEqual(marker_path.exists(), marker_type == "directory")

    def test_pair_job_source_binding_reaches_parent_worker_and_sanitizer(self) -> None:
        """Run the no-secret descriptor outputs through actual source-bound readers."""

        from tools import (
            platform_load,
            platform_ssr_capacity_diagnostic as capacity_diagnostic,
            platform_workflow_input_guard,
        )
        from tests.test_platform_external_load import manifest_payload
        from tests.test_platform_noop_source_binding import (
            APP_SHA,
            RUNNER_SHA,
            _validated_source_binding_handoff,
        )

        pair_job = self.jobs["cpu-diagnostic-pair"]
        binding_job = self.jobs["derive-diagnostic-source-binding"]
        binding_steps = yaml.safe_load(self.source)["jobs"]["derive-diagnostic-source-binding"]["steps"]
        source_step_definition = next(
            step for step in binding_steps
            if step.get("name") == "Validate descriptor and derive safe binding outputs"
        )
        source_step = source_step_definition["run"]
        self.assertIn("platform/tools/platform_fixture_credential_transport.py validate-descriptor", source_step)
        self.assertIn('value["manifest"]["source_binding"]', source_step)
        self.assertIn('"$GITHUB_OUTPUT"', source_step)
        self.assertIn('binding.get("runner_sha")!=runner', source_step)
        self.assertIn('binding.get("app_target_sha")!=app', source_step)
        self.assertIn("      - validate-external-inputs\n", binding_job)
        self.assertIn("      - fixture-setup\n", binding_job)
        self.assertNotIn("load-client", binding_job)
        self.assertIn(
            "inputs.cpu_diagnostic_pair == true || inputs.cpu_diagnostic_only == true || inputs.ssr_capacity_diagnostic_only == true",
            binding_job,
        )
        self.assertNotIn("environment: production", binding_job)
        self.assertNotIn("secrets.", binding_job)
        self.assertNotIn("platform_load.py", pair_job)
        self.assertIn("needs.derive-diagnostic-source-binding.result == 'success'", pair_job)
        self.assertIn("needs.load-client.result == 'skipped'", pair_job)
        self.assertIn("needs.load-client.result == 'success' || needs.load-client.result == 'failure'", pair_job)
        self.assertIn("inputs.cpu_diagnostic_pair == true", pair_job)
        self.assertIn("inputs.cpu_diagnostic_only == true", pair_job)
        self.assertIn("inputs.ssr_capacity_diagnostic_only == true", pair_job)
        pair_steps = yaml.safe_load(self.source)["jobs"]["cpu-diagnostic-pair"]["steps"]
        expected_binding_env = {
            "SOURCE_BINDING_BASE64": (
                "${{ needs.derive-diagnostic-source-binding.outputs.source_binding_base64 }}"
            ),
            "SOURCE_BINDING_SHA256": (
                "${{ needs.derive-diagnostic-source-binding.outputs.source_binding_sha256 }}"
            ),
        }
        for step_name in (
            "Run the fixed authenticated workspace CPU pair",
            "Run only the guarded SSR capacity diagnostic",
            "Project the CPU diagnostic report through its closed schema",
            "Project the SSR capacity report through its closed schema",
        ):
            step = next(item for item in pair_steps if item.get("name") == step_name)
            self.assertEqual(
                {key: step["env"].get(key) for key in expected_binding_env},
                expected_binding_env,
            )
        for step in pair_steps:
            if step.get("name", "").startswith(("Configure", "Remove")):
                self.assertFalse(set(step.get("env", {})) & set(expected_binding_env))
        load_steps = yaml.safe_load(self.source)["jobs"]["load-client"]["steps"]
        load_step_definition = next(
            step for step in load_steps
            if step.get("name") == "Run checked-out external HTTP load client"
        )
        load_source = load_step_definition["run"]
        self.assertIn("platform/tools/platform_load.py export-source-binding-env", load_source)
        self.assertNotIn('>> "$GITHUB_ENV"', load_source)
        load_handoff_prefix = load_source[:load_source.index("\nload_status=1")]
        source = Path(capacity_diagnostic.__file__).read_text(encoding="utf-8")
        self.assertIn("env=_worker_source_binding_environment(", source)
        for key in (
            '"SOURCE_GIT_SHA": source_sha',
            '"APP_TARGET_SHA": app_target_sha',
            '"SOURCE_BINDING_BASE64": encoded',
            '"SOURCE_BINDING_SHA256": digest',
        ):
            self.assertIn(key, source)

        source_binding = _validated_source_binding_handoff()
        canonical_binding = json.dumps(
            source_binding, ensure_ascii=True, allow_nan=False, sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        source_bound_manifest = manifest_payload()
        source_bound_manifest.update({
            "schema": 2,
            "created_at": "2026-11-01T00:00:00Z",
            "runner_sha": RUNNER_SHA,
            "app_target_sha": APP_SHA,
            "source_binding": source_binding,
            "source_binding_sha256": hashlib.sha256(canonical_binding).hexdigest(),
        })
        same_source_manifest = manifest_payload()
        same_source_manifest.update({
            "schema": 2,
            "created_at": "2026-11-01T00:00:00Z",
            "runner_sha": RUNNER_SHA,
            "app_target_sha": RUNNER_SHA,
            "source_binding": None,
            "source_binding_sha256": None,
        })
        for payload in (source_bound_manifest, same_source_manifest):
            payload["tournaments"][0]["user_count"] = 14
            payload["users"] = [
                {
                    "user_id": f"user-{index:08d}",
                    "tournament_slug": "qa-tournament",
                    "session_token": chr(ord("a") + index) * 64,
                    "csrf_token": chr(ord("A") + index) * 64,
                }
                for index in range(14)
            ]

        input_payload = {
            "schema": 2,
            "confirmation": platform_workflow_input_guard.SSR_CAPACITY_CONFIRMATION,
            "target_sha": RUNNER_SHA,
            "control_email": "diagnostic@example.invalid",
            "setup_concurrency": "1",
            "run_id": "123456",
            "profile": "external-vote",
            "tournament_count": "1",
            "users_per_tournament": "14",
            "timeout_diagnostics": "false",
            "fixture_kind": "ssr_html_capacity_composite_diagnostic_v1",
            "ssr_capacity_concurrency": "32",
            "ssr_capacity_workload": capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            "source_binding": source_binding,
        }
        validated_input = platform_workflow_input_guard.validate_external_payload(input_payload)

        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            input_dir = root / "diagnostic-binding-input"
            manifest_dir = root / "diagnostic-binding-manifest"
            descriptor_dir = root / "diagnostic-descriptor"
            input_dir.mkdir(mode=0o700)
            manifest_dir.mkdir(mode=0o700)
            descriptor_dir.mkdir(mode=0o700)
            input_path = input_dir / "platform-production-external-load-input.json"
            manifest_path = manifest_dir / "manifest.json"
            input_path.write_text(json.dumps(validated_input), encoding="ascii")
            manifest_raw = json.dumps(source_bound_manifest).encode("ascii")
            manifest_path.write_bytes(manifest_raw)
            input_path.chmod(0o600)
            manifest_path.chmod(0o600)
            descriptor_path = descriptor_dir / "fixture-descriptor.json"
            descriptor_input = {
                key: value for key, value in validated_input.items()
                if key in {
                    "schema", "target_sha", "setup_concurrency", "run_id", "profile",
                    "tournament_count", "users_per_tournament", "timeout_diagnostics",
                    "fixture_kind", "source_binding", "ssr_capacity_concurrency",
                    "ssr_capacity_workload",
                }
            }
            descriptor = {
                "schema": 1,
                "run_id": "123456",
                "run_attempt": "1",
                "runner_sha": RUNNER_SHA,
                "app_target_sha": APP_SHA,
                "input": descriptor_input,
                "manifest": {
                    "sha256": hashlib.sha256(manifest_raw).hexdigest(),
                    "size_bytes": len(manifest_raw),
                    "schema": 2,
                    "purpose": source_bound_manifest["purpose"],
                    "origin": source_bound_manifest["origin"],
                    "runner_sha": RUNNER_SHA,
                    "app_target_sha": APP_SHA,
                    "source_binding": source_binding,
                    "source_binding_sha256": source_bound_manifest["source_binding_sha256"],
                    "tournament_count": 1,
                    "user_count": 14,
                    "users_per_tournament": [14],
                },
            }
            descriptor_path.write_text(json.dumps(descriptor), encoding="ascii")
            descriptor_path.chmod(0o600)
            github_output_path = root / "github-output"
            github_output_path.write_text("", encoding="ascii")
            github_output_path.chmod(0o600)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "RUNNER_TEMP": str(root),
                "GITHUB_OUTPUT": str(github_output_path),
                "GITHUB_RUN_ID": "123456",
                "GITHUB_RUN_ATTEMPT": "1",
                "SOURCE_GIT_SHA": RUNNER_SHA,
                "APP_TARGET_SHA": APP_SHA,
            }
            workflow_step = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", source_step_definition["run"]],
                cwd=REPO_ROOT,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(workflow_step.returncode, 0, workflow_step.stderr)
            binding_outputs = dict(
                line.split("=", 1)
                for line in github_output_path.read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(
                set(binding_outputs), {"source_binding_base64", "source_binding_sha256"}
            )
            exported = {
                "SOURCE_BINDING_BASE64": binding_outputs["source_binding_base64"],
                "SOURCE_BINDING_SHA256": binding_outputs["source_binding_sha256"],
            }
            self.assertEqual(
                exported["SOURCE_BINDING_SHA256"],
                hashlib.sha256(canonical_binding).hexdigest(),
            )

            wrong_run_descriptor = {**descriptor, "run_id": "654321"}
            descriptor_path.write_text(json.dumps(wrong_run_descriptor), encoding="ascii")
            descriptor_path.chmod(0o600)
            wrong_run_output = root / "wrong-run-github-output"
            wrong_run_output.write_text("", encoding="ascii")
            wrong_run_output.chmod(0o600)
            wrong_run_env = {**env, "GITHUB_OUTPUT": str(wrong_run_output)}
            wrong_run_step = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", source_step_definition["run"]],
                cwd=REPO_ROOT,
                env=wrong_run_env,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(wrong_run_step.returncode, 0)
            self.assertEqual(wrong_run_output.read_text(encoding="ascii"), "")
            descriptor_path.write_text(json.dumps(descriptor), encoding="ascii")
            descriptor_path.chmod(0o600)

            load_temp = root / "load-runner-temp"
            load_input_dir = load_temp / "external-input"
            load_manifest_dir = load_temp / "external-manifest"
            load_input_dir.mkdir(parents=True, mode=0o700)
            load_manifest_dir.mkdir(mode=0o700)
            load_input_path = load_input_dir / "fixture-descriptor.json"
            load_manifest_path = load_manifest_dir / "manifest.json"
            load_input_path.write_bytes(descriptor_path.read_bytes())
            load_manifest_path.write_bytes(manifest_path.read_bytes())
            load_input_path.chmod(0o600)
            load_manifest_path.chmod(0o600)
            load_client_script = (
                load_handoff_prefix
                + "\nrun_checked_out_client /usr/bin/python3 -c "
                + shlex.quote(
                    "import json, os; print(json.dumps({key: os.environ[key] for key in "
                    "('SOURCE_GIT_SHA', 'APP_TARGET_SHA', 'SOURCE_BINDING_BASE64', "
                    "'SOURCE_BINDING_SHA256')}))"
                )
            )
            load_client_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "RUNNER_TEMP": str(load_temp),
                "SOURCE_GIT_SHA": RUNNER_SHA,
                "APP_TARGET_SHA": APP_SHA,
                "PROFILE_ID": "external-vote",
                "GITHUB_RUN_ID": "123456",
                "GITHUB_RUN_ATTEMPT": "1",
                "PLATFORM_RUNNER_ENVIRONMENT": "github-hosted",
            }
            load_client_step = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", load_client_script],
                cwd=REPO_ROOT,
                env=load_client_env,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(load_client_step.returncode, 0, load_client_step.stderr)
            load_exported = json.loads(load_client_step.stdout)
            self.assertEqual(load_exported["SOURCE_GIT_SHA"], RUNNER_SHA)
            self.assertEqual(load_exported["APP_TARGET_SHA"], APP_SHA)
            self.assertEqual(load_exported["SOURCE_BINDING_BASE64"], exported["SOURCE_BINDING_BASE64"])
            self.assertEqual(load_exported["SOURCE_BINDING_SHA256"], exported["SOURCE_BINDING_SHA256"])

            parent_environment = {
                "SOURCE_GIT_SHA": RUNNER_SHA,
                "APP_TARGET_SHA": APP_SHA,
                **exported,
            }
            with patch.dict(os.environ, parent_environment, clear=True):
                loaded_raw, loaded_manifest, actors = capacity_diagnostic._read_composite_parent_manifest(
                    manifest_path,
                    source_sha=RUNNER_SHA,
                    app_target_sha=APP_SHA,
                    concurrency=32,
                )
                self.assertEqual(len(actors), 14)
                self.assertEqual(loaded_manifest["runner_sha"], RUNNER_SHA)
                self.assertEqual(loaded_manifest["app_target_sha"], APP_SHA)
                worker_environment = capacity_diagnostic._worker_source_binding_environment(
                    source_sha=RUNNER_SHA,
                    app_target_sha=APP_SHA,
                )

            worker_capacity = {
                "manifest_path": str(manifest_path),
                "manifest_sha256": hashlib.sha256(loaded_raw).hexdigest(),
            }
            worker_binding = {"source_sha": RUNNER_SHA, "app_target_sha": APP_SHA}
            with patch.dict(os.environ, worker_environment, clear=True):
                worker_raw, worker_manifest, worker_actors = capacity_diagnostic._read_worker_manifest(
                    worker_capacity, worker_binding,
                )
            self.assertEqual(worker_raw, loaded_raw)
            self.assertEqual(len(worker_actors), 14)
            self.assertEqual(worker_manifest["app_target_sha"], APP_SHA)

            with patch.dict(os.environ, parent_environment, clear=True):
                with self.assertRaises(capacity_diagnostic._CapacitySanitizationError) as sanitizer_error:
                    capacity_diagnostic.sanitize_capacity_report(
                        input_path=root / "missing-report.json",
                        output_path=root / "sanitized.json",
                        manifest_path=manifest_path,
                        source_sha=RUNNER_SHA,
                        app_target_sha=APP_SHA,
                        run_id="123456",
                        attempt="1",
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
            self.assertEqual(sanitizer_error.exception.payload["stage"], "report_read")

            mismatched_manifest = dict(source_bound_manifest)
            mismatched_manifest["source_binding_sha256"] = "0" * 64
            mismatched_manifest_path = root / "mismatched-manifest-binding.json"
            mismatched_manifest_path.write_text(
                json.dumps(mismatched_manifest), encoding="ascii",
            )
            mismatched_manifest_path.chmod(0o600)
            failed_manifest_helper = subprocess.run(
                [
                    sys.executable, str(Path(platform_load.__file__)),
                    "export-source-binding-env",
                    "--input-handoff", str(input_path),
                    "--manifest", str(mismatched_manifest_path),
                    "--runner-sha", RUNNER_SHA,
                    "--app-target-sha", APP_SHA,
                ],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(failed_manifest_helper.returncode, 0)
            self.assertEqual(failed_manifest_helper.stdout, "")
            with patch.dict(os.environ, parent_environment, clear=True):
                with self.assertRaises(capacity_diagnostic.external_load.ExternalLoadError):
                    capacity_diagnostic._read_composite_parent_manifest(
                        mismatched_manifest_path,
                        source_sha=RUNNER_SHA,
                        app_target_sha=APP_SHA,
                        concurrency=32,
                    )
            with patch.dict(os.environ, parent_environment, clear=True):
                with self.assertRaises(capacity_diagnostic._CapacitySanitizationError) as mismatch_error:
                    capacity_diagnostic.sanitize_capacity_report(
                        input_path=root / "missing-report.json",
                        output_path=root / "mismatch-sanitized.json",
                        manifest_path=mismatched_manifest_path,
                        source_sha=RUNNER_SHA,
                        app_target_sha=APP_SHA,
                        run_id="123456",
                        attempt="1",
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
            self.assertEqual(mismatch_error.exception.payload["stage"], "manifest_read")

            for missing_or_mismatched in (
                {"SOURCE_GIT_SHA": RUNNER_SHA, "APP_TARGET_SHA": APP_SHA},
                {**parent_environment, "SOURCE_BINDING_SHA256": "0" * 64},
            ):
                with patch.dict(os.environ, missing_or_mismatched, clear=True):
                    with self.assertRaises(capacity_diagnostic.external_load.ExternalLoadError):
                        capacity_diagnostic._read_composite_parent_manifest(
                            manifest_path,
                            source_sha=RUNNER_SHA,
                            app_target_sha=APP_SHA,
                            concurrency=32,
                        )

            with patch.dict(
                os.environ,
                {"SOURCE_GIT_SHA": RUNNER_SHA, "APP_TARGET_SHA": APP_SHA},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    capacity_diagnostic._worker_source_binding_environment(
                        source_sha=RUNNER_SHA,
                        app_target_sha=APP_SHA,
                    )

            missing_binding_input = dict(validated_input)
            missing_binding_input["schema"] = 1
            missing_binding_input.pop("source_binding")
            missing_input_path = root / "missing-binding-input.json"
            missing_input_path.write_text(json.dumps(missing_binding_input), encoding="ascii")
            missing_input_path.chmod(0o600)
            failed_helper = subprocess.run(
                [
                    sys.executable, str(Path(platform_load.__file__)),
                    "export-source-binding-env",
                    "--input-handoff", str(missing_input_path),
                    "--manifest", str(manifest_path),
                    "--runner-sha", RUNNER_SHA,
                    "--app-target-sha", APP_SHA,
                ],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(failed_helper.returncode, 0)
            self.assertEqual(failed_helper.stdout, "")

            failed_helper = subprocess.run(
                [
                    sys.executable, str(Path(platform_load.__file__)),
                    "export-source-binding-env",
                    "--input-handoff", str(input_path),
                    "--manifest", str(manifest_path),
                    "--runner-sha", RUNNER_SHA,
                    "--app-target-sha", "c" * 40,
                ],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(failed_helper.returncode, 0)
            self.assertEqual(failed_helper.stdout, "")

            same_source_input = dict(validated_input)
            same_source_input["schema"] = 1
            same_source_input["target_sha"] = RUNNER_SHA
            same_source_input.pop("source_binding")
            same_input_path = root / "same-source-input.json"
            same_input_path.write_text(json.dumps(same_source_input), encoding="ascii")
            same_input_path.chmod(0o600)
            same_manifest_path = root / "same-source-manifest.json"
            same_manifest_raw = json.dumps(same_source_manifest).encode("ascii")
            same_manifest_path.write_bytes(same_manifest_raw)
            same_manifest_path.chmod(0o600)
            same_public_input = {
                key: value for key, value in same_source_input.items()
                if key in {
                    "schema", "target_sha", "setup_concurrency", "run_id", "profile",
                    "tournament_count", "users_per_tournament", "timeout_diagnostics",
                    "fixture_kind", "source_binding", "ssr_capacity_concurrency",
                    "ssr_capacity_workload",
                }
            }
            same_descriptor = {
                "schema": 1,
                "run_id": "123456",
                "run_attempt": "1",
                "runner_sha": RUNNER_SHA,
                "app_target_sha": RUNNER_SHA,
                "input": same_public_input,
                "manifest": {
                    "sha256": hashlib.sha256(same_manifest_raw).hexdigest(),
                    "size_bytes": len(same_manifest_raw),
                    "schema": 2,
                    "purpose": same_source_manifest["purpose"],
                    "origin": same_source_manifest["origin"],
                    "runner_sha": RUNNER_SHA,
                    "app_target_sha": RUNNER_SHA,
                    "source_binding": None,
                    "source_binding_sha256": None,
                    "tournament_count": 1,
                    "user_count": 14,
                    "users_per_tournament": [14],
                },
            }
            same_helper = subprocess.run(
                [
                    sys.executable, str(Path(platform_load.__file__)),
                    "export-source-binding-env",
                    "--input-handoff", str(same_input_path),
                    "--manifest", str(same_manifest_path),
                    "--runner-sha", RUNNER_SHA,
                    "--app-target-sha", RUNNER_SHA,
                ],
                cwd=REPO_ROOT,
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(same_helper.returncode, 0, same_helper.stderr)
            same_exported = dict(line.split("=", 1) for line in same_helper.stdout.splitlines())
            self.assertEqual(same_exported, {
                "SOURCE_BINDING_BASE64": "",
                "SOURCE_BINDING_SHA256": "",
            })
            descriptor_path.write_text(json.dumps(same_descriptor), encoding="ascii")
            descriptor_path.chmod(0o600)
            same_output_path = root / "same-source-github-output"
            same_output_path.write_text("", encoding="ascii")
            same_output_path.chmod(0o600)
            same_step = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", source_step_definition["run"]],
                cwd=REPO_ROOT,
                env={
                    **env,
                    "APP_TARGET_SHA": RUNNER_SHA,
                    "GITHUB_OUTPUT": str(same_output_path),
                },
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(same_step.returncode, 0, same_step.stderr)
            same_outputs = dict(
                line.split("=", 1)
                for line in same_output_path.read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(same_outputs, {
                "source_binding_base64": "",
                "source_binding_sha256": "",
            })
            with patch.dict(
                os.environ,
                {
                    "SOURCE_GIT_SHA": RUNNER_SHA,
                    "APP_TARGET_SHA": RUNNER_SHA,
                    **same_exported,
                },
                clear=True,
            ):
                same_raw, _same_manifest, same_actors = capacity_diagnostic._read_composite_parent_manifest(
                    same_manifest_path,
                    source_sha=RUNNER_SHA,
                    app_target_sha=RUNNER_SHA,
                    concurrency=32,
                )
                same_worker_environment = capacity_diagnostic._worker_source_binding_environment(
                    source_sha=RUNNER_SHA,
                    app_target_sha=RUNNER_SHA,
                )
            same_worker_capacity = {
                "manifest_path": str(same_manifest_path),
                "manifest_sha256": hashlib.sha256(same_raw).hexdigest(),
            }
            with patch.dict(os.environ, same_worker_environment, clear=True):
                same_worker_raw, _same_worker_manifest, same_worker_actors = (
                    capacity_diagnostic._read_worker_manifest(
                        same_worker_capacity,
                        {"source_sha": RUNNER_SHA, "app_target_sha": RUNNER_SHA},
                    )
                )
            self.assertEqual(len(same_actors), 14)
            self.assertEqual(len(same_worker_actors), 14)
            self.assertEqual(same_worker_raw, same_raw)
            self.assertTrue(same_raw)


if __name__ == "__main__":
    unittest.main()
