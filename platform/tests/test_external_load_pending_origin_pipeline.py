"""End-to-end, hermetic tests for deferred external-load SLO decisions.

The test keeps the production report builder/evaluator and workflow snippets
real.  Only the supervised-worker boundary and HTTP transport are replaced;
no database, remote origin, credentials, or live workflow is used.
"""

from __future__ import annotations

from contextlib import ExitStack, nullcontext, redirect_stdout
from copy import deepcopy
import hashlib
import base64
import copy
import io
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
import unittest
import zipfile
from unittest.mock import patch

import yaml

from tools import (
    platform_external_load,
    platform_load,
    platform_load_runtime,
    platform_load_worker,
)
from tools.platform_external_load import RequestResult, VirtualUser
from tools.platform_load_runtime import PID_NAMESPACE_ISOLATION, WORKER_REPORT_SCHEMA
from tools.platform_load_acceptance import _acceptance_budget_evidence


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
REPOSITORY_ROOT = PLATFORM_ROOT.parent
WORKFLOW_PATH = REPOSITORY_ROOT / ".github/workflows/platform-production-external-load.yml"
SOURCE_SHA = "a" * 40
RUN_ID = "123456789"
READY_VOTE_TRANSPORT_PAIR_PROFILE_ID = "ready-vote-transport-pair-v1"


def _run_step(job: str, step_name: str) -> str:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    step = next(item for item in workflow["jobs"][job]["steps"] if item.get("name") == step_name)
    return str(step["run"])


def _python_block(script: str, command_marker: str) -> str:
    start = script.index(command_marker)
    heredoc = script.index("<<'PY'", start) + len("<<'PY'")
    end = script.index("\nPY", heredoc)
    return script[heredoc:end].lstrip("\n")


def _fixture_descriptor(
    *, runner_sha: str, app_sha: str, run_id: str, attempt: str,
    binding: dict[str, object] | None,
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


def _hermetic_profile(profile_id: str) -> dict[str, object]:
    """Keep the canonical mode/acceptance shape while shrinking fixture work."""

    profile = deepcopy(platform_load.get_profile(profile_id))
    fixture = profile["fixture"]
    fixture["tournament_count"] = 1
    fixture["users_per_tournament"] = 1
    fixture["max_total_users"] = 1
    profile["traffic"]["spread_seconds"] = 0
    if profile["mode"] == "read-mix":
        profile["traffic"]["manual_refresh_count"] = 0
    return profile


def _fake_manifest() -> tuple[dict[str, object], list[VirtualUser]]:
    manifest: dict[str, object] = {
        "origin": "https://old-sparky.com",
        "session_cookie_name": "deadlock_platform_session",
        "csrf_cookie_name": "deadlock_platform_session_csrf",
        "marker": "preprod26082900000000ab",
        "tournaments": [
            {"id": "tournament-1", "slug": "qa-tournament", "user_count": 1}
        ],
    }
    users = [
        VirtualUser(
            user_id="user-00000001",
            tournament_slug="qa-tournament",
            session_token="s" * 64,
            csrf_token="c" * 64,
        )
    ]
    return manifest, users


def _small_profile(profile: dict[str, object]) -> tuple[dict[str, object], dict[str, object], list[VirtualUser]]:
    scenario = deepcopy(profile)
    fixture = scenario["fixture"]
    traffic = scenario["traffic"]
    phases = traffic.get("phases") or []
    if phases:
        if profile["acceptance"]["kind"] == "capacity":
            phases = phases[:1]
            traffic["phases"] = phases
        for phase in phases:
            phase["logical_actions"] = 1
            phase["duration_seconds"] = 1
            phase["target_logical_actions_per_second"] = 1
        user_count = len(phases)
    else:
        user_count = 1
    fixture["tournament_count"] = 1
    fixture["users_per_tournament"] = user_count
    fixture["max_total_users"] = user_count
    traffic["spread_seconds"] = 0
    traffic["duplicate_count"] = 0
    traffic["manual_refresh_count"] = 0
    manifest = {
        "origin": "https://old-sparky.com",
        "session_cookie_name": "deadlock_platform_session",
        "csrf_cookie_name": "deadlock_platform_session_csrf",
        "marker": "preprod26082900000000ab",
        "tournaments": [
            {"id": "tournament-1", "slug": "qa-tournament", "user_count": user_count}
        ],
    }
    users = [
        VirtualUser(
            user_id=f"user-{index + 1:08d}",
            tournament_slug="qa-tournament",
            session_token="s" * 64,
            csrf_token="c" * 64,
        )
        for index in range(user_count)
    ]
    return scenario, manifest, users


def _observer(*, marker: str, run_id: str) -> dict[str, object]:
    return {
        "schema": 1,
        "stop_file_seen": True,
        "timed_out": False,
        "binding": {
            "complete": True,
            "fixture_marker": marker,
            "external_run_id": run_id,
        },
        "system": {
            "cpu_per_core": {"cpu0": {"max_percent": 0}},
            "postgres_backend_connections": {"max": 0},
            "postgres_waits": {
                "max_waiting_backends": 0,
                "max_lock_waiters": 0,
            },
        },
        "server_request_perf_logs": {
            "pool_checkout_wait_ms": {"p95_ms": 0, "p99_ms": 0}
        },
    }


def _false_paths(value: object, prefix: tuple[str, ...] = ()) -> list[str]:
    if isinstance(value, dict):
        return [
            path
            for key, child in value.items()
            for path in _false_paths(child, prefix + (str(key),))
        ]
    if isinstance(value, list):
        return [path for index, child in enumerate(value) for path in _false_paths(child, prefix + (str(index),))]
    if value is False:
        return [".".join(prefix)]
    return []


def _replace_status(value: object, old_status: str, new_status: str) -> None:
    if isinstance(value, dict):
        for key, child in tuple(value.items()):
            if key in {"status_counts", "final_status_counts"} and isinstance(child, dict):
                if old_status in child:
                    child[new_status] = child.pop(old_status)
            elif key == "status" and child == int(old_status):
                value[key] = int(new_status)
            else:
                _replace_status(child, old_status, new_status)
    elif isinstance(value, list):
        for child in value:
            _replace_status(child, old_status, new_status)


def _replace_error_class(value: object, old_class: str, new_class: str) -> None:
    if isinstance(value, dict):
        for key, child in tuple(value.items()):
            if key == "error_kinds" and isinstance(child, dict) and old_class in child:
                child[new_class] = child.pop(old_class)
            elif key == "error_class" and child == old_class:
                value[key] = new_class
            else:
                _replace_error_class(child, old_class, new_class)
    elif isinstance(value, list):
        for child in value:
            _replace_error_class(child, old_class, new_class)


def _mutate_first_failure_rate(value: object, replacement: object) -> bool:
    if isinstance(value, dict):
        if "final_failure_rate_percent" in value:
            value["final_failure_rate_percent"] = replacement
            return True
        return any(_mutate_first_failure_rate(child, replacement) for child in value.values())
    if isinstance(value, list):
        return any(_mutate_first_failure_rate(child, replacement) for child in value)
    return False


def _remove_first_timing_marker(value: object, marker: str) -> bool:
    if isinstance(value, dict):
        timing = value.get("timing")
        if isinstance(timing, dict) and marker in timing:
            timing.pop(marker)
            return True
        return any(_remove_first_timing_marker(child, marker) for child in value.values())
    if isinstance(value, list):
        return any(_remove_first_timing_marker(child, marker) for child in value)
    return False


def _add_explicit_child_to_first_raw_summary(value: object) -> bool:
    if isinstance(value, dict):
        if "requests" in value and "status_counts" in value:
            value["logical"] = {}
            return True
        return any(_add_explicit_child_to_first_raw_summary(child) for child in value.values())
    if isinstance(value, list):
        return any(_add_explicit_child_to_first_raw_summary(child) for child in value)
    return False


class ExternalLoadPendingOriginPipelineTests(unittest.TestCase):
    def test_tournament_lifecycle_replays_closed_measurements(self) -> None:
        from tools import platform_tournament_lifecycle_contract as contract
        from tests.test_platform_load_acceptance import canonical_logical, canonical_raw

        profile = platform_load.get_profile(contract.PROFILE)
        now = datetime(2026, 12, 12, tzinfo=UTC)
        polls = [1] * 19 + [2]
        phases, windows = {}, []
        started = now.isoformat()

        def summaries(statuses):
            count = sum(statuses.values())
            logical, raw = canonical_logical(count), canonical_raw(count)
            logical["final_status_counts"] = raw["status_counts"] = statuses
            logical["accepted_request_latency"] = raw["latency"] = raw["timing"]["service_latency"]
            return {"raw_http": raw, "logical": logical}

        for phase in profile["traffic"]["phases"]:
            name = phase["name"]
            count = sum(polls) if name == "assignment_poll" else phase["logical_actions"]
            rate = phase["target_logical_actions_per_second"]
            seconds = count / rate + 5
            end = now + timedelta(seconds=seconds)
            window = {"started_at": now.isoformat(), "finished_at": end.isoformat()}
            windows.append({"phase": name, **window})
            phases[name] = {
                **window, "duration_seconds": seconds, "target_logical_actions_per_second": rate,
                "completed_actions": count, "method": phase["method"], **summaries({str(phase["status"]): count}),
            }
            now = end
        measured = summaries({"200": 51520 + sum(polls), "201": 10040, "202": 20, "304": 140})
        measured.update({
            "overall": measured["raw_http"], "phases": phases, "phase_windows": windows,
            "started_at": started, "finished_at": now.isoformat(),
            "users": 10000, "assignment_polls": polls, "profile_reads": contract.PROFILE_READS,
            "origin_class": "production_origin", "client_transport": "http1-keepalive",
            "mode": contract.MODE, "scope": "full_population", "fixture_marker": "preprod202612120000abcd",
            "terminal_counts": {key: value for key, value in contract.TERMINAL_COUNTS.items()
                                if key not in {"sessions", "commitments", "active_commitments"}},
        })
        identity = {"external_run_attempt": "1", "fixture_manifest_sha256": "c" * 64}
        env = {
            "SOURCE_GIT_SHA": "a" * 40, "APP_TARGET_SHA": "a" * 40, "GITHUB_RUN_ID": "123",
            "SOURCE_BINDING_BASE64": "", "SOURCE_BINDING_SHA256": "",
            "GITHUB_RUN_ATTEMPT": "1", "FIXTURE_MANIFEST_SHA256": "c" * 64,
        }
        stamp = time.monotonic()
        runtime = {"binding": identity, "started_at_monotonic": stamp,
                   "scenario_deadline_monotonic": stamp + 3600, "runner_deadline_monotonic": stamp + 5400}
        with (
            tempfile.TemporaryDirectory() as work, patch.dict(os.environ, env), redirect_stdout(io.StringIO()),
            patch("tools.platform_external_load.load_lifecycle_manifest_bytes", return_value=({}, [])),
            patch("tools.platform_external_tournament_lifecycle.run_lifecycle", return_value=measured),
        ):
            path = Path(work) / "report.json"
            manifest = Path(work) / "manifest.json"
            manifest.write_bytes(b"{}")
            manifest.chmod(0o600)
            self.assertEqual(platform_load.run_profile_worker(profile, manifest, path, runtime_config=runtime), 1)
            child = json.loads(path.read_text())
            self.assertEqual(child["acceptance"]["decision"], "STRESS PENDING ORIGIN EVIDENCE")
            child.update({"worker_report_schema": WORKER_REPORT_SCHEMA, "worker_exit_code": 1,
                          "report_complete": True, "partial_work": False, "inflight_unknown": False})
            report = platform_load_runtime._close_reaped_worker_report(child, returncode=1)
            binding = platform_load._report_binding(profile, report)
            self.assertTrue(binding["complete"], binding)
            self.assertTrue(platform_load._closed_pending_report(profile, report, PID_NAMESPACE_ISOLATION))
            for invalid in (
                dict(report, lifecycle_failure={}),
                dict(report, external_run_attempt="2"), dict(report, fixture_manifest_sha256="e"*64),
                dict(report, namespace_closed=False), dict(report, assignment_polls=[0, 3] + [1]*18),
                dict(report, phase_windows=list(reversed(windows))), dict(report, phases=phases | {"unexpected": {}}),
            ):
                self.assertFalse(platform_load._closed_pending_report(profile, invalid, PID_NAMESPACE_ISOLATION))
            broken = deepcopy(report)
            broken["phases"]["ready_vote"]["logical"]["timing"]["expected_count"] = 9999
            self.assertFalse(platform_load._closed_pending_report(profile, broken, PID_NAMESPACE_ISOLATION))
            observer = {
                "started_at": started, "finished_at": now.isoformat(), "timed_out": False, "stop_file_seen": True,
                "binding": {"fixture_marker": measured["fixture_marker"], "external_run_id": "123", "complete": True},
                "server_request_perf_logs": {"pool_checkout_wait_ms": {"p95_ms": 50, "p99_ms": 100}},
                "system": {"postgres_backend_connections": {"max": 52}, "cpu_per_core": {"0": {"max_percent": 65}},
                           "postgres_waits": {"max_waiting_backends": 20, "max_lock_waiters": 20}},
            }
            observer_path = Path(work) / "server-observability.json"

            def evaluate():
                observer_path.write_text(json.dumps(observer))
                path.write_text(json.dumps(report))
                return platform_load.evaluate_report(profile, path, observer_path, defer_completed_slo_failure=True)

            self.assertEqual(evaluate(), 1)
            with patch.object(contract, "validate_lifecycle_receipts", return_value=contract.TERMINAL_COUNTS):
                self.assertEqual(evaluate(), 0)
                observer["system"]["postgres_backend_connections"]["max"] = 53
                self.assertEqual(evaluate(), 3)
                observer["binding"]["external_run_id"] = "124"
                self.assertEqual(evaluate(), 1)

            from tools.platform_evidence_sanitizer import project_public_artifact
            from tools.platform_external_tournament_lifecycle import LifecycleFailure

            failure = LifecycleFailure(SimpleNamespace(
                phases=dict(list(phases.items())[:4]), total=SimpleNamespace(raw=SimpleNamespace(requests=10_261)),
                dispatched=10_264, failure=(503, "ready_admission"),
            ))
            with patch("tools.platform_external_tournament_lifecycle.run_lifecycle", side_effect=failure):
                self.assertEqual(platform_load.run_profile_worker(profile, manifest, path, runtime_config=runtime), 1)
            child = json.loads(path.read_text())
            child.update({"worker_report_schema": WORKER_REPORT_SCHEMA, "worker_exit_code": 1, "report_complete": True})
            failed = platform_load_runtime._close_reaped_worker_report(child, returncode=1)
            self.assertEqual(failed["lifecycle_failure"], {
                "phase": "ready_vote", "reason": "ready_admission", "status": 503, "submitted": 10_264,
                "validated": 10_261, "phase_submitted": 204, "phase_validated": 201, "unobserved": 2,
            })
            for field in ("partial_work", "inflight_unknown"):
                self.assertIs(failed[field], True)
            for field in ("passed", "authoritative", "dispatchable"):
                self.assertIs(failed[field], False)
            self.assertFalse(platform_load._closed_pending_report(profile, failed, PID_NAMESPACE_ISOLATION))
            self.assertNotIn("lifecycle_failure", project_public_artifact("external_load", failed))
            for field, invalid in (("reason", "private"), ("status", True), ("index", -1), ("submitted", 65_001)):
                with patch.object(failure, field, invalid):
                    self.assertIsNone(failure.inventory(profile["traffic"]["phases"]))

    def test_all_authored_profiles_have_closed_budget_builder_contracts(self) -> None:
        profiles = platform_load.load_profiles()
        self.assertEqual(len(profiles), 13)
        lifecycle = profiles.pop("tournament-lifecycle-10k-v1")
        self.assertIs(_acceptance_budget_evidence(lifecycle["acceptance"], require_statuses=True)["complete"], True)
        diagnostic = profiles.pop(READY_VOTE_TRANSPORT_PAIR_PROFILE_ID)
        self.assertEqual(len(profiles), 11)
        self.assertEqual(diagnostic["portfolio"]["class"], "diagnostic")
        diagnostic_evidence = _acceptance_budget_evidence(
            diagnostic["acceptance"], require_statuses=True
        )
        self.assertIs(diagnostic_evidence["complete"], True)
        self.assertIsInstance(diagnostic_evidence["checks"], dict)
        self.assertTrue(diagnostic_evidence["checks"])
        self.assertTrue(
            all(type(value) is bool for value in diagnostic_evidence["checks"].values())
        )
        for profile_id, profile in profiles.items():
            with self.subTest(profile=profile_id):
                evidence = _acceptance_budget_evidence(
                    profile["acceptance"], require_statuses=True
                )
                self.assertIs(evidence["complete"], True)
                self.assertIsInstance(evidence["checks"], dict)
                self.assertTrue(evidence["checks"])
                self.assertTrue(
                    all(type(value) is bool for value in evidence["checks"].values())
                )
                scenario, manifest, users = _small_profile(profile)
                synthetic_ready_check_end = datetime.now(UTC) + timedelta(days=2)

                def request(origin: str, user: VirtualUser, phase: str | None = None, *_args: object, **kwargs: object) -> RequestResult:
                    del origin, user
                    effective_phase = kwargs.get("phase") or phase
                    started = time.monotonic()
                    path = str(kwargs.get("path") or "/")
                    ready_state = (
                        {
                            "ready_check_status": "active",
                            "ready_check_ends_at": synthetic_ready_check_end.isoformat(),
                            "server_time": datetime.now(UTC).isoformat(),
                        }
                        if profile_id == "read-mix-concurrency-ramp-v1"
                        and path.split("?", 1)[0].endswith("/workspace")
                        else None
                    )
                    response_json = (
                        {"active_round": {"ready_count": len(users)}}
                        if effective_phase == "read_external_vote_state"
                        else ready_state
                        if ready_state is not None
                        else {"changed": True}
                        if kwargs.get("method") == "POST"
                        else None
                    )
                    return RequestResult(
                        phase=str(kwargs.get("phase") or phase or "primary"),
                        method=str(kwargs.get("method") or "GET"),
                        path=path,
                        status=200,
                        elapsed_ms=10_000,
                        ok=True,
                        response_bytes=128,
                        response_etag='"fixture-etag"',
                        response_json=response_json,
                        started_at_monotonic=started,
                        finished_at_monotonic=started + 10,
                        started_at_utc=datetime.now(UTC).isoformat(),
                        finished_at_utc=(datetime.now(UTC) + timedelta(seconds=10)).isoformat(),
                    )

                with tempfile.TemporaryDirectory(prefix="pending-profile-builder-") as temporary:
                    report_path = Path(temporary) / "report.json"
                    with (
                        patch("tools.platform_external_load.load_manifest", return_value=(manifest, users)),
                        patch("tools.platform_external_load._trace", return_value={"status": "200", "ip": "192.0.2.10", "colo": "TEST"}),
                        patch("tools.platform_external_load._request", side_effect=request),
                        patch("tools.platform_external_load._page_request_http11_keepalive", side_effect=request),
                        patch(
                            "tools.platform_external_load._read_mix_ready_deadlines",
                            return_value={
                                "qa-tournament": synthetic_ready_check_end
                            },
                        )
                        if profile_id == "read-mix-concurrency-ramp-v1"
                        else nullcontext(),
                        patch("socket.socket.connect", side_effect=AssertionError("network access is forbidden in this test")),
                        patch.dict(os.environ, {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID}, clear=False),
                    ):
                        with redirect_stdout(io.StringIO()):
                            worker_exit = platform_load.run_profile_worker(
                                scenario, Path(temporary) / "manifest.json", report_path
                            )
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                self.assertEqual(worker_exit, 1)
                self.assertTrue(report["acceptance"]["pending_origin_evidence"])
                self.assertFalse(report["acceptance"]["passed"])
                self.assertTrue(report["acceptance"]["timing_evidence"]["complete"])
                report.update(
                    {
                        "worker_report_schema": WORKER_REPORT_SCHEMA,
                        "report_complete": True,
                        "namespace_closed": True,
                        "isolation": PID_NAMESPACE_ISOLATION,
                        "partial_work": False,
                        "inflight_unknown": False,
                        "worker_exit_code": 1,
                        "runtime_supervisor": {
                            "reason": "none",
                            "returncode": 1,
                            "isolation": PID_NAMESPACE_ISOLATION,
                            "namespace_closed": True,
                            "descendants_reaped": True,
                            "partial_work": False,
                            "inflight_unknown": False,
                            "report_error": None,
                        },
                    }
                )
                result = SimpleNamespace(
                    returncode=1, report=report, worker_started=True,
                    worker_exited=True, killed=False, signal=None, reason="none",
                    partial_work=False, inflight_unknown=False,
                    descendants_reaped=True, isolation=PID_NAMESPACE_ISOLATION,
                    namespace_closed=True,
                )
                false_budget_paths = [
                    path for path in _false_paths(report["acceptance"])
                    if "accepted_p95" in path or "accepted_p95_ms" in path or "logical_p95" in path
                ]
                self.assertTrue(false_budget_paths, false_budget_paths)
                with patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
                    clear=False,
                ):
                    self.assertTrue(
                        platform_load._is_closed_pending_origin_candidate(
                            scenario, result
                        ),
                        {
                            "profile": profile_id,
                            "decision": report["acceptance"].get("decision"),
                            "pending_origin_evidence": report["acceptance"].get(
                                "pending_origin_evidence"
                            ),
                            "false_budget_paths": false_budget_paths,
                            "budget_only": platform_load._acceptance_failure_is_budget_only(
                                report["acceptance"],
                                str(scenario["acceptance"]["kind"]),
                                allowed_ramp_budget_checks=platform_load._authored_ramp_budget_checks(
                                    scenario, report["acceptance"]
                                ) or frozenset(),
                                allow_no_budget_failure=True,
                                allow_pending_observer_binding=True,
                                allowed_phase_names=platform_load._profile_budget_phase_names(
                                    scenario
                                ),
                            ),
                            "observer_closed": platform_load._closed_missing_observer_binding(
                                report["acceptance"].get("observer_binding")
                            ),
                            "phase_evidence_equal": report["acceptance"].get(
                                "phase_plan_evidence", {}
                            ).get("phase_budgets") == report["acceptance"].get(
                                "phase_budget_evidence"
                            ),
                            "ramp_check": repr(
                                platform_load._authored_ramp_budget_checks(
                                    scenario, report["acceptance"]
                                )
                            ),
                            "report_binding_complete": platform_load._report_binding(
                                scenario, report
                            ).get("complete"),
                        },
                    )
                forged = deepcopy(result.report)
                forged["acceptance"]["unrelated_diagnostic"] = {
                    "checks": {"accepted_p95": False}
                }
                forged_result = SimpleNamespace(**vars(result))
                forged_result.report = forged
                with patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
                    clear=False,
                ):
                    self.assertFalse(
                        platform_load._is_closed_pending_origin_candidate(
                            scenario, forged_result
                        ),
                        "a budget-named false leaf outside the authored acceptance paths must be rejected",
                    )
                malformed = deepcopy(result.report)
                acceptance_checks = malformed["acceptance"].get("checks")
                if isinstance(acceptance_checks, dict):
                    acceptance_checks["contract_ok"] = False
                else:
                    malformed["acceptance"]["unrelated_diagnostic"] = {
                        "checks": {"contract": False}
                    }
                malformed_result = SimpleNamespace(**vars(result))
                malformed_result.report = malformed
                with patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
                    clear=False,
                ):
                    self.assertFalse(
                        platform_load._is_closed_pending_origin_candidate(
                            scenario, malformed_result
                        ),
                        "a non-budget acceptance failure must not be classified as pending-only",
                    )
                origin_attached = deepcopy(result.report)
                origin_attached["origin_observability"] = {"complete": False}
                origin_result = SimpleNamespace(**vars(result))
                origin_result.report = origin_attached
                with patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
                    clear=False,
                ):
                    self.assertFalse(
                        platform_load._is_closed_pending_origin_candidate(
                            scenario, origin_result
                        ),
                        "a report with present but invalid origin evidence is not pending-origin",
                    )
                # The actual authored profile and its scaled hermetic clone
                # retain the same acceptance kind and exact schema keys.
                self.assertEqual(
                    scenario["acceptance"]["kind"], profile["acceptance"]["kind"]
                )

        # The real scheduled-state guard must reject a scaled fixture before
        # HTTP work and leave a closed, non-authoritative failure report. This
        # keeps invalid schedule input from being mistaken for pending-origin
        # evidence by the tests that exercise valid state above.
        scheduled_profile = platform_load.get_profile(
            "read-mix-concurrency-ramp-v1"
        )
        invalid_scenario, invalid_manifest, invalid_users = _small_profile(
            scheduled_profile
        )
        with tempfile.TemporaryDirectory(prefix="invalid-read-mix-schedule-") as temporary:
            report_path = Path(temporary) / "report.json"
            with (
                patch(
                    "tools.platform_external_load.load_manifest",
                    return_value=(invalid_manifest, invalid_users),
                ),
                patch(
                    "tools.platform_external_load._trace",
                    return_value={"status": "200", "ip": "192.0.2.10", "colo": "TEST"},
                ),
                patch(
                    "tools.platform_external_load._request",
                    side_effect=AssertionError("invalid schedule must fail before HTTP"),
                ) as request_mock,
                patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
                    clear=False,
                ),
            ):
                with redirect_stdout(io.StringIO()):
                    worker_exit = platform_load.run_profile_worker(
                        invalid_scenario,
                        Path(temporary) / "manifest.json",
                        report_path,
                    )
            failed_report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(worker_exit, 1)
        request_mock.assert_not_called()
        self.assertEqual(
            set(failed_report),
            {
                "schema",
                "measurement_schema",
                "timing_schema",
                "profile_id",
                "profile_version",
                "profile_digest",
                "mode",
                "environment",
                "passed",
                "authoritative",
                "dispatchable",
                "error_class",
                "load_contract",
                "acceptance",
                "partial_work",
                "inflight_unknown",
            },
        )
        self.assertEqual(
            set(failed_report["acceptance"]),
            {
                "passed",
                "decision",
                "authoritative",
                "dispatchable",
                "contract_ok",
                "error_class",
            },
        )
        self.assertFalse(failed_report["authoritative"])
        self.assertFalse(failed_report["dispatchable"])
        self.assertFalse(failed_report["acceptance"]["passed"])
        self.assertEqual(failed_report["acceptance"]["decision"], "LOAD RUN FAILED")
        self.assertEqual(
            failed_report["error_class"], failed_report["acceptance"]["error_class"]
        )
        self.assertNotIn("pending_origin_evidence", failed_report["acceptance"])

    def test_all_authored_builders_close_transport_and_server_failures(self) -> None:
        profiles = platform_load.load_profiles()
        self.assertEqual(len(profiles), 13)
        ordinary_profiles = set(profiles) - {READY_VOTE_TRANSPORT_PAIR_PROFILE_ID, "tournament-lifecycle-10k-v1"}
        self.assertEqual(len(ordinary_profiles), 11)
        for profile_id in ordinary_profiles:
            profile = platform_load.get_profile(profile_id)
            for failure_kind, expected_status, expected_error in (
                ("transport", 0, "transport"),
                ("http_error", 500, "server_error"),
            ):
                if (
                    profile.get("client_transport") == "http1-keepalive"
                    and failure_kind == "transport"
                ):
                    expected_error = "other"
                with self.subTest(profile=profile_id, failure=failure_kind):
                    self._exercise_closed_failure_builder(
                        profile_id, failure_kind, expected_status, expected_error
                    )

        for failure_kind, expected_status, expected_error in (
            ("transport", 0, "transport"),
            ("http_error", 500, "server_error"),
        ):
            with self.subTest(
                profile=READY_VOTE_TRANSPORT_PAIR_PROFILE_ID,
                failure=failure_kind,
            ):
                self._exercise_closed_failure_builder(
                    READY_VOTE_TRANSPORT_PAIR_PROFILE_ID,
                    failure_kind,
                    expected_status,
                    expected_error,
                )

        report = self._exercise_closed_failure_builder(
            "authenticated-page-load-v1",
            "http_error",
            500,
            "server_error",
            preserve_profile=True,
            timeout_diagnostics_run_id=RUN_ID,
        )
        self._assert_timeout_diagnostic_receipt(report)
        retry_terminal_report = self._exercise_closed_failure_builder(
            "ready-vote-slo-v2",
            "http_error",
            500,
            "server_error",
            retry_before_terminal_failure=True,
        )
        raw_http = retry_terminal_report["raw_http"]
        self.assertEqual(raw_http["retry_attempts"], 1)
        self.assertEqual(
            raw_http["timing"]["schedule_delay"]["count"],
            raw_http["requests"] - raw_http["retry_attempts"],
        )
        self.assertEqual(
            raw_http["timing"]["late_start"]["count"],
            raw_http["requests"] - raw_http["retry_attempts"],
        )

    def test_explicit_child_boundary_disables_non_ready_raw_alias(self) -> None:
        self._exercise_closed_failure_builder(
            "read-mix-stress-v2",
            "transport",
            0,
            "transport",
            add_explicit_child=True,
        )

    def _exercise_closed_failure_builder(
        self,
        profile_id: str,
        failure_kind: str,
        expected_status: int,
        expected_error: str,
        *,
        add_explicit_child: bool = False,
        preserve_profile: bool = False,
        timeout_diagnostics_run_id: str | None = None,
        retry_before_terminal_failure: bool = False,
    ) -> dict[str, object]:
        profile = deepcopy(platform_load.get_profile(profile_id))
        exact_transport_pair = profile_id == READY_VOTE_TRANSPORT_PAIR_PROFILE_ID
        if preserve_profile:
            fixture = profile["fixture"]
            tournament_count = int(fixture["tournament_count"])
            users_per_tournament = int(fixture["users_per_tournament"])
            manifest = {
                "origin": "https://old-sparky.com",
                "session_cookie_name": "deadlock_platform_session",
                "csrf_cookie_name": "deadlock_platform_session_csrf",
                "marker": "preprod26082900000000ab",
                "tournaments": [
                    {
                        "id": f"tournament-{index + 1}",
                        "slug": f"qa-tournament-{index + 1}",
                        "user_count": users_per_tournament,
                    }
                    for index in range(tournament_count)
                ],
            }
            users = [
                VirtualUser(
                    user_id=f"user-{index + 1:08d}",
                    tournament_slug=f"qa-tournament-{index // users_per_tournament + 1}",
                    session_token=f"{index + 1:064x}",
                    csrf_token=f"{index + 1:064x}",
                )
                for index in range(tournament_count * users_per_tournament)
            ]
        elif exact_transport_pair:
            manifest = {
                "origin": "https://old-sparky.com",
                "session_cookie_name": "deadlock_platform_session",
                "csrf_cookie_name": "deadlock_platform_session_csrf",
                "marker": "preprod26082900000000ab",
                "tournaments": [
                    {
                        "id": f"tournament-{index + 1}",
                        "slug": f"qa-tournament-{index + 1}",
                        "user_count": 500,
                    }
                    for index in range(20)
                ],
            }
            users = [
                VirtualUser(
                    user_id=f"user-{index + 1:08d}",
                    tournament_slug=f"qa-tournament-{index // 500 + 1}",
                    session_token=f"{index + 1:064x}",
                    csrf_token=f"{index + 1:064x}",
                )
                for index in range(10_000)
            ]
        else:
            profile, manifest, users = _small_profile(profile)
        if profile_id == "read-mix-concurrency-ramp-v1" and not preserve_profile:
            # Keep one synthetic cohort but include a non-workspace route so
            # the terminal failure case still exercises an HTTP failure while
            # separate successful workspace responses prove the active state.
            target_users = 6
            users = [
                VirtualUser(
                    user_id=f"user-{index + 1:08d}",
                    tournament_slug="qa-tournament",
                    session_token=f"{index + 1:064x}",
                    csrf_token=f"{index + 1:064x}",
                )
                for index in range(target_users)
            ]
            profile["fixture"]["users_per_tournament"] = target_users
            profile["fixture"]["max_total_users"] = target_users
            manifest["tournaments"][0]["user_count"] = target_users
        if (
            profile.get("mode") == "read-mix"
            and profile.get("traffic", {}).get("concurrency_stages") is not None
        ):
            target_users = len(users)
        elif profile.get("acceptance", {}).get("kind") == "capacity":
            profile["traffic"]["phases"][0]["logical_actions"] = 2
            profile["traffic"]["phases"][0]["target_logical_actions_per_second"] = 2
            target_users = 2
        else:
            target_users = max(2, len(users))
        while len(users) < target_users:
            index = len(users) + 1
            users.append(
                VirtualUser(
                    user_id=f"user-{index:08d}",
                    tournament_slug=users[0].tournament_slug,
                    session_token=f"{index:064x}",
                    csrf_token=f"{index:064x}",
                )
            )
        if not preserve_profile and not exact_transport_pair:
            profile["fixture"]["users_per_tournament"] = target_users
            profile["fixture"]["max_total_users"] = target_users
            manifest["tournaments"][0]["user_count"] = target_users
        users = [
            VirtualUser(
                user_id=user.user_id,
                tournament_slug=user.tournament_slug,
                session_token=(
                    user.session_token
                    if index == 0
                    else f"{index + 1:064x}"
                ),
                csrf_token=(
                    user.csrf_token
                    if index == 0
                    else f"{index + 1:064x}"
                ),
            )
            for index, user in enumerate(users)
        ]
        failure_lock = threading.Lock()
        failing_user_index = 0
        if profile_id == "read-mix-concurrency-ramp-v1":
            failing_user_index = next(
                index
                for index in range(len(users))
                if not platform_external_load._route_for_read(
                    index, users[index].tournament_slug
                ).split("?", 1)[0].endswith("/workspace")
            )
        failing_session_token = users[failing_user_index].session_token
        failing_attempts = 0
        failed_once = False
        pair_ready_counts = {
            str(tournament["slug"]): 420
            for tournament in manifest["tournaments"]
        } if exact_transport_pair else {}
        synthetic_ready_check_end = datetime.now(UTC) + timedelta(days=2)
        if exact_transport_pair:
            pair_ready_counts[users[0].tournament_slug] -= 1

        class FakeResponse:
            headers = {"etag": '"fixture-etag"', "cf-ray": "fixture-ray"}

            def __init__(self, body: bytes, *, status: int = 200) -> None:
                self.status = status
                self._body = body
                self._offset = 0

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    size = len(self._body) - self._offset
                chunk = self._body[self._offset : self._offset + size]
                self._offset += len(chunk)
                return chunk

        class FakeHTTP11Response:
            version = 11
            reason = "synthetic"
            will_close = False

            def __init__(self, status: int) -> None:
                self.status = status
                self.headers = {"etag": '"fixture-etag"', "cf-ray": "fixture-ray"}

            def read(self, _size: int = -1) -> bytes:
                return b'<!doctype html><html><body>synthetic</body></html>'

        def urlopen(
            request_object: object,
            *,
            timeout: float,
            context: ssl.SSLContext,
        ) -> FakeResponse:
            nonlocal failing_attempts, failed_once
            del timeout, context
            method = request_object.get_method()
            path = request_object.full_url
            cookie = request_object.get_header("Cookie") or ""
            failure_eligible = (
                method == "POST"
                if profile.get("mode") == "ready-vote"
                else not path.endswith("/deadlock/ready-check")
            )
            with failure_lock:
                inject_failure = (
                    failing_session_token in cookie and failure_eligible
                )
                if inject_failure and profile.get("mode") != "ready-vote":
                    inject_failure = not failed_once
                    failed_once = True
                if inject_failure:
                    failing_attempts += 1
            if inject_failure:
                if retry_before_terminal_failure and failing_attempts == 1:
                    return FakeResponse(
                        b'{"code":"READY_VOTE_OVERLOADED","retryable":true}',
                        status=503,
                    )
                if failure_kind == "transport":
                    raise URLError("synthetic bounded transport failure")
                raise HTTPError(
                    path,
                    500,
                    "synthetic bounded server failure",
                    {},
                    io.BytesIO(b'{"error":"synthetic"}'),
                )
            body = (
                json.dumps(
                    {
                        "active_round": {
                            "ready_count": (
                                next(
                                    (
                                        count
                                        for slug, count in pair_ready_counts.items()
                                        if f"/tournaments/{slug}/" in path
                                    ),
                                    0,
                                )
                                if exact_transport_pair
                                else max(0, len(users) - 1)
                            )
                        }
                    }
                ).encode("ascii")
                if method == "GET" and "/deadlock/ready-check" in path
                else json.dumps(
                    {
                        "tournament": {
                            "ready_check_ends_at": synthetic_ready_check_end.isoformat()
                        },
                        "ready_check": {
                            "active_round": {"status": "active"}
                        },
                        "server_time": datetime.now(UTC).isoformat(),
                    }
                ).encode("ascii")
                if method == "GET" and path.split("?", 1)[0].endswith("/workspace")
                else b'{"changed":true}'
                if method == "POST"
                else b"<!doctype html><html><body>ok</body></html>"
            )
            return FakeResponse(body)

        def http11_request(
            connection: object, *_args: object, **kwargs: object
        ) -> None:
            headers = kwargs.get("headers")
            cookie = headers.get("Cookie", "") if isinstance(headers, dict) else ""
            setattr(connection, "_terminal_test_cookie", cookie)

        def http11_response(connection: object) -> FakeHTTP11Response:
            nonlocal failing_attempts
            cookie = getattr(connection, "_terminal_test_cookie", "")
            with failure_lock:
                inject_failure = failing_session_token in cookie
                if inject_failure:
                    failing_attempts += 1
            if inject_failure and failure_kind == "transport":
                raise OSError("synthetic bounded HTTP/1.1 transport failure")
            return FakeHTTP11Response(
                500 if inject_failure and failure_kind == "http_error" else 200
            )

        def transport_pair_request(
            _client: object,
            method: str,
            _path: str,
            *,
            headers: dict[str, str],
            **_kwargs: object,
        ) -> object:
            cookie = headers.get("Cookie", "")
            inject_failure = failing_session_token in cookie
            if inject_failure and failure_kind == "transport":
                raise URLError("synthetic bounded paired-transport failure")
            status = 500 if inject_failure and failure_kind == "http_error" else 200
            body = b'{"error":"synthetic"}' if status >= 400 else b'{"changed":true}'
            return SimpleNamespace(
                status=status,
                reason="synthetic",
                headers={"etag": '"fixture-etag"', "cf-ray": "fixture-ray"},
                body=body,
                http_version="1.1",
                connection_reused=False,
                timing={"ttfb_ms": 1.0, "total_ms": 1.0},
            )

        with tempfile.TemporaryDirectory(prefix="terminal-failure-builder-") as temporary:
            report_path = Path(temporary) / "report.json"
            manifest_path = Path(temporary) / "manifest.json"
            manifest_path.write_text("{}\n", encoding="utf-8")
            with ExitStack() as stack:
                stack.enter_context(
                    patch("tools.platform_external_load.load_manifest", return_value=(manifest, users))
                )
                stack.enter_context(
                    patch("tools.platform_external_load._trace", return_value={"status": "200", "ip": "192.0.2.10", "colo": "TEST"})
                )
                if profile_id == "read-mix-concurrency-ramp-v1" and not preserve_profile:
                    stack.enter_context(
                        patch(
                            "tools.platform_external_load._read_mix_ready_deadlines",
                            return_value={"qa-tournament": synthetic_ready_check_end},
                        )
                    )
                if profile.get("client_transport") == "http1-keepalive":
                    stack.enter_context(
                        patch("tools.platform_http_transport._TimedHTTPConnection.request", autospec=True, side_effect=http11_request)
                    )
                    stack.enter_context(
                        patch("tools.platform_http_transport._TimedHTTPConnection.getresponse", autospec=True, side_effect=http11_response)
                    )
                else:
                    stack.enter_context(
                        patch("tools.platform_external_load.urlopen", side_effect=urlopen)
                    )
                if exact_transport_pair:
                    stack.enter_context(
                        patch(
                            "tools.platform_http_transport.HTTP11KeepAliveClient.request",
                            autospec=True,
                            side_effect=transport_pair_request,
                        )
                    )
                    stack.enter_context(
                        patch(
                            "tools.platform_external_load.spread_offsets",
                            side_effect=lambda count, _duration: [0.0] * count,
                        )
                    )
                stack.enter_context(
                    patch("socket.socket.connect", side_effect=AssertionError("network access is forbidden in this test"))
                )
                stack.enter_context(
                    patch.dict(os.environ, {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID}, clear=False)
                )
                with redirect_stdout(io.StringIO()):
                    if preserve_profile:
                        def supervised_worker(
                            *,
                            worker_report_path: Path,
                            worker_config: dict[str, object],
                            max_duration_seconds: float,
                            max_runner_minutes: float,
                            report_path: Path,
                            **_kwargs: object,
                        ) -> platform_load_runtime.SupervisorResult:
                            started = time.monotonic()
                            worker_config = {
                                **worker_config,
                                "runtime_protocol": platform_load_runtime.RUNTIME_PROTOCOL_VERSION,
                                "started_at_monotonic": started,
                                "scenario_deadline_monotonic": (
                                    started + max_duration_seconds
                                ),
                                "runner_deadline_monotonic": (
                                    started + max_runner_minutes * 60.0
                                ),
                                "worker_report_path": str(worker_report_path),
                                "namespace_required": False,
                            }
                            config_path = worker_report_path.with_name(
                                "test-worker-config.json"
                            )
                            config_path.write_text(
                                json.dumps(worker_config, sort_keys=True) + "\n",
                                encoding="utf-8",
                            )
                            try:
                                with patch.object(
                                    platform_load_runtime,
                                    "_set_parent_death_signal",
                                    return_value=None,
                                ):
                                    worker_exit = platform_load_runtime.worker_entry(
                                        platform_load_worker._worker,
                                        config_path=config_path,
                                    )
                            finally:
                                config_path.unlink(missing_ok=True)
                            worker_report = json.loads(
                                worker_report_path.read_text(encoding="utf-8")
                            )
                            closed_report = platform_load_runtime._close_reaped_worker_report(
                                worker_report, returncode=worker_exit
                            )
                            platform_load_runtime._write_json_atomic(
                                report_path, closed_report
                            )
                            return platform_load_runtime.SupervisorResult(
                                returncode=worker_exit,
                                report=closed_report,
                                worker_started=True,
                                worker_exited=True,
                                killed=False,
                                signal=None,
                                reason="none",
                                partial_work=False,
                                inflight_unknown=False,
                                descendants_reaped=True,
                                isolation=PID_NAMESPACE_ISOLATION,
                                namespace_closed=True,
                                namespace_init_pid=None,
                            )

                        stack.enter_context(
                            patch(
                                "tools.platform_load_runtime.require_pid_namespace_capability",
                                return_value=None,
                            )
                        )
                        stack.enter_context(
                            patch(
                                "tools.platform_load_runtime.run_supervised",
                                side_effect=supervised_worker,
                            )
                        )
                        candidate_exit = platform_load.run_profile(
                            profile,
                            manifest_path,
                            report_path,
                            timeout_diagnostics_run_id=timeout_diagnostics_run_id,
                            defer_pending_origin=True,
                        )
                        assembled_report = json.loads(
                            report_path.read_text(encoding="utf-8")
                        )
                        self.assertEqual(
                            candidate_exit,
                            3,
                            {
                                "acceptance": {
                                    key: (assembled_report.get("acceptance") or {}).get(key)
                                    for key in (
                                        "decision",
                                        "contract_ok",
                                        "passed",
                                        "pending_origin_evidence",
                                    )
                                },
                                "worker_exit_code": assembled_report.get("worker_exit_code"),
                                "report_complete": assembled_report.get("report_complete"),
                                "runtime_budget": assembled_report.get("runtime_budget"),
                                "terminal_status_failure": platform_load._closed_terminal_status_failure(
                                    profile, assembled_report
                                ),
                                "pending_candidate": platform_load._is_closed_pending_origin_candidate(
                                    profile,
                                    SimpleNamespace(
                                        returncode=1,
                                        report=assembled_report,
                                        worker_started=True,
                                        worker_exited=True,
                                        killed=False,
                                        signal=None,
                                        reason="none",
                                        partial_work=False,
                                        inflight_unknown=False,
                                        descendants_reaped=True,
                                        isolation=PID_NAMESPACE_ISOLATION,
                                        namespace_closed=True,
                                    ),
                                ),
                            },
                        )
                        worker_exit = 1
                    else:
                        worker_exit = platform_load.run_profile_worker(
                            profile,
                            manifest_path,
                            report_path,
                            timeout_diagnostics_run_id=timeout_diagnostics_run_id,
                        )
            report = json.loads(report_path.read_text(encoding="utf-8"))

        if not preserve_profile:
            report.update(
                {
                    "worker_report_schema": WORKER_REPORT_SCHEMA,
                    "report_complete": True,
                    "namespace_closed": True,
                    "isolation": PID_NAMESPACE_ISOLATION,
                    "partial_work": False,
                    "inflight_unknown": False,
                    "worker_exit_code": worker_exit,
                    "runtime_supervisor": {
                        "reason": "none",
                        "returncode": worker_exit,
                        "isolation": PID_NAMESPACE_ISOLATION,
                        "namespace_closed": True,
                        "descendants_reaped": True,
                        "partial_work": False,
                        "inflight_unknown": False,
                        "report_error": None,
                    },
                }
            )
        if add_explicit_child:
            self.assertTrue(
                _add_explicit_child_to_first_raw_summary(report.get("phases"))
            )
        result = SimpleNamespace(
            returncode=worker_exit,
            report=report,
            worker_started=True,
            worker_exited=True,
            killed=False,
            signal=None,
            reason="none",
            partial_work=False,
            inflight_unknown=False,
            descendants_reaped=True,
            isolation=PID_NAMESPACE_ISOLATION,
            namespace_closed=True,
        )
        with patch.dict(
            os.environ,
            {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
            clear=False,
        ):
            closed_failure = platform_load._closed_terminal_status_failure(profile, report)
            if add_explicit_child:
                self.assertFalse(closed_failure)
            else:
                self.assertTrue(
                    closed_failure,
                    {
                        "profile": profile_id,
                        "failure": failure_kind,
                        "status_counts": report.get("raw_http", {}).get("status_counts"),
                        "error_kinds": report.get("raw_http", {}).get("error_kinds"),
                        "contract_ok": report.get("acceptance", {}).get("contract_ok"),
                        "passed": report.get("acceptance", {}).get("passed"),
                        "failed_checks": {
                            key: value
                            for key, value in (
                                report.get("acceptance", {}).get("checks") or {}
                            ).items()
                            if value is False
                        },
                        "raw_http": {
                            key: report.get("raw_http", {}).get(key)
                            for key in (
                                "requests", "successful_responses", "errors",
                                "unexpected_statuses", "status_counts", "error_kinds",
                                "temporary_overload_responses",
                            )
                        },
                        "summary_keys": {
                            key: sorted(report.get(key, {}).keys())
                            for key in ("raw_http", "overall", "logical")
                            if isinstance(report.get(key), dict)
                        },
                        "logical_status_counts": report.get("logical", {}).get(
                            "final_status_counts",
                            report.get("logical", {}).get("status_counts"),
                        ),
                        "overall_status_counts": report.get("overall", {}).get(
                            "status_counts"
                        ),
                    },
                )
            if not add_explicit_child:
                self.assertTrue(
                    platform_load._is_closed_pending_origin_candidate(profile, result)
                )
            if retry_before_terminal_failure:
                malformed_retry_report = deepcopy(report)
                malformed_retry_report["raw_http"]["timing"]["schedule_delay"][
                    "count"
                ] -= 1
                self.assertFalse(
                    platform_load._closed_terminal_status_failure(
                        profile, malformed_retry_report
                    )
                )
        self.assertFalse(report["acceptance"]["contract_ok"])
        self.assertFalse(report["acceptance"]["passed"])
        observed_failures = report["raw_http"]["status_counts"].get(
            str(expected_status), 0
        )
        self.assertGreaterEqual(observed_failures, 1)
        if retry_before_terminal_failure:
            self.assertEqual(report["raw_http"]["retry_attempts"], 1)
            self.assertGreaterEqual(
                report["raw_http"]["error_kinds"].get(expected_error, 0),
                observed_failures,
            )
        else:
            self.assertEqual(
                report["raw_http"]["error_kinds"].get(expected_error),
                observed_failures,
            )
        return report

    def _assert_timeout_diagnostic_receipt(
        self, report: dict[str, object]
    ) -> None:
        profile = platform_load.get_profile("authenticated-page-load-v1")
        runtime_budget = report.get("runtime_budget")
        self.assertEqual(profile.get("acceptance", {}).get("kind"), "stress")
        with patch.dict(
            os.environ,
            {"SOURCE_GIT_SHA": SOURCE_SHA, "GITHUB_RUN_ID": RUN_ID},
            clear=False,
        ):
            self.assertTrue(
                platform_load._closed_terminal_status_failure(profile, report)
            )
        self.assertIsInstance(runtime_budget, dict)
        assert isinstance(runtime_budget, dict)
        self.assertEqual(
            {
                key: runtime_budget.get(key)
                for key in (
                    "budget_exceeded",
                    "within_duration_budget",
                    "within_runner_budget",
                    "reason",
                )
            },
            {
                "budget_exceeded": False,
                "within_duration_budget": True,
                "within_runner_budget": True,
                "reason": "none",
            },
        )
        load_step = _run_step("load-client", "Run checked-out external HTTP load client")
        evaluate_step = _run_step("evaluate-load", "Evaluate checked-out load report")
        status_start = load_step.index('client_exit_status="$load_status"')
        status_end = load_step.index(
            'if [[ "$TIMEOUT_DIAGNOSTICS" == true ]]; then', status_start
        )
        status_branch = load_step[status_start:status_end]
        with tempfile.TemporaryDirectory(prefix="timeout-status-receipt-") as temporary:
            root = Path(temporary)
            report_path = root / "external-load.json"
            input_path = root / "external-input.json"
            receipt_path = root / "load-status.json"
            report_path.write_text(json.dumps(report, sort_keys=True) + "\n", encoding="utf-8")
            input_path.write_text(
                json.dumps(
                    _fixture_descriptor(
                        runner_sha=SOURCE_SHA, app_sha=SOURCE_SHA,
                        run_id=RUN_ID, attempt="1", binding=None,
                    )
                ) + "\n",
                encoding="ascii",
            )
            input_path.chmod(0o600)
            branch_shell = "\n".join(
                (
                    'TIMEOUT_DIAGNOSTICS=true',
                    'GITHUB_WORKSPACE="$PWD"',
                    f'SOURCE_GIT_SHA={SOURCE_SHA}',
                    f'APP_TARGET_SHA={SOURCE_SHA}',
                    f'GITHUB_RUN_ID={RUN_ID}',
                    'GITHUB_RUN_ATTEMPT=1',
                    'SOURCE_BINDING_BASE64=',
                    'SOURCE_BINDING_SHA256=',
                    f'load_report="{report_path}"',
                    'load_status=3',
                    'report_ready=1',
                    'client_exit_status="$load_status"',
                    'candidate_state=failed',
                    status_branch,
                    'printf "%s:%s:%s:%s\\n" "$load_status" "$client_exit_status" "$candidate_state" "$report_ready"',
                )
            )
            branch_result = subprocess.run(
                ["/bin/bash", "-e", "-o", "pipefail", "-c", branch_shell],
                cwd=REPOSITORY_ROOT,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(branch_result.returncode, 0, branch_result.stderr)
            self.assertEqual(
                branch_result.stdout.strip(),
                "0:1:timeout_diagnostics:1",
                branch_result.stderr,
            )

            receipt_writer = _python_block(
                load_step, '/usr/bin/python3 - "$artifact_dir/load-status.json"'
            )
            evaluator_match = re.search(
                r'validation_kind="\$\(/usr/bin/python3 - "\$load_status_file".*?<<\'PY\'\n'
                r"(?P<script>.*?)\nPY",
                evaluate_step,
                re.DOTALL,
            )
            self.assertIsNotNone(evaluator_match)
            assert evaluator_match is not None
            verifier = evaluator_match.group("script")

            def verify(
                report_value: dict[str, object] | None = None,
                *,
                client_status: str = "1",
                state: str = "timeout_diagnostics",
                timeout: str = "true",
            ) -> subprocess.CompletedProcess[str]:
                report_bytes = (
                    json.dumps(report if report_value is None else report_value, sort_keys=True)
                    + "\n"
                ).encode("utf-8")
                report_path.write_bytes(report_bytes)
                writer_result = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        receipt_writer,
                        str(receipt_path),
                        "0",
                        client_status,
                        state,
                        "1",
                        SOURCE_SHA,
                        SOURCE_SHA,
                        "",
                        RUN_ID,
                        "1",
                        "authenticated-page-load-v1",
                        str(report_path),
                        str(input_path),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(writer_result.returncode, 0, writer_result.stderr)
                payload = json.loads(receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(payload["client_exit_status"], int(client_status))
                return subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        verifier,
                        str(receipt_path),
                        str(report_path),
                        str(input_path),
                        SOURCE_SHA,
                        SOURCE_SHA,
                        RUN_ID,
                        "1",
                        "authenticated-page-load-v1",
                        timeout,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    cwd=REPOSITORY_ROOT,
                    env={
                        **os.environ,
                        "SOURCE_GIT_SHA": SOURCE_SHA,
                        "APP_TARGET_SHA": SOURCE_SHA,
                        "GITHUB_RUN_ID": RUN_ID,
                    },
                )

            accepted_receipt = verify()
            self.assertEqual(accepted_receipt.returncode, 0, accepted_receipt.stderr)
            self.assertNotEqual(verify(client_status="2").returncode, 0)
            self.assertNotEqual(verify(state="failed").returncode, 0)
            self.assertNotEqual(verify(timeout="false").returncode, 0)
            for label, mutate in (
                ("worker failure", lambda value: value.update({"worker_failure": {"stage": "worker_callback"}})),
                ("partial work", lambda value: value.update({"partial_work": True})),
                ("inflight unknown", lambda value: value.update({"inflight_unknown": True})),
                ("runtime budget failure", lambda value: value["runtime_budget"].update({"budget_exceeded": True})),
                ("no terminal status failure", lambda value: value["raw_http"].update({"status_counts": {"200": 20_000}})),
                ("unrecognized status", lambda value: value["raw_http"].update({"status_counts": {"200": 19_999, "418": 1}})),
                ("wrong run binding", lambda value: value.update({"external_run_id": "987654321"})),
                ("origin already attached", lambda value: value.update({"origin_observability": {"binding": {"complete": True}}})),
            ):
                with self.subTest(rejected=label):
                    invalid = copy.deepcopy(report)
                    mutate(invalid)
                    self.assertNotEqual(verify(invalid).returncode, 0)

    def test_cli_pending_then_origin_budget_failure_reaches_yaml_publish_and_final_fail(self) -> None:
        for profile_id in ("read-mix-human-v2", "ready-vote-capacity-ramp-v2"):
            with self.subTest(profile=profile_id):
                self._exercise_deferred_pipeline(profile_id)
        self._exercise_deferred_pipeline(
            "ready-vote-slo-v2",
            retry_failure=True,
        )
        self._exercise_deferred_pipeline(
            "ready-vote-slo-v2",
            retry_failure=True,
            candidate_mutation="missing_retry_schedule_sample",
            expected_candidate_exit=1,
        )

    def test_cli_completed_transport_failure_reaches_origin_bound_red_gate(self) -> None:
        self._exercise_deferred_pipeline(
            "ready-vote-slo-v2", transport_failure=True
        )

    def test_terminal_status_failure_classifier_rejects_unclosed_mutations(self) -> None:
        for mutation in (
            "status_418",
            "unknown_error_class",
            "nonbudget_false_leaf",
            "partial_work",
            "inflight_unknown",
            "forged_source",
            "forged_run",
            "forged_profile",
            "forged_digest",
            "missing_counts",
            "unrecognized_status1",
            "forged_logical_failure_rate",
            "forged_raw_failure_rate",
            "forged_phase_failure_rate",
            "boolean_failure_rate",
            "nonfinite_failure_rate",
            "missing_raw_timing_schema",
            "missing_logical_partial_marker",
            "missing_phase_timing_schema",
            "missing_phase_partial_marker",
            "unrelated_phase_budget",
        ):
            with self.subTest(mutation=mutation):
                self._exercise_deferred_pipeline(
                    "ready-vote-spike-v1"
                    if mutation == "unrelated_phase_budget"
                    else "ready-vote-slo-v2",
                    transport_failure=True,
                    candidate_mutation=mutation,
                    expected_candidate_exit=1,
                )

    def _prepare_private_evidence(
        self, runner_temp: Path, profile_id: str, fixture: dict[str, object],
    ) -> tuple[Path, dict[str, str]]:
        # The synthetic client uses a small sample. The private setup and cleanup
        # receipts must cover the entire legal fixture, including unused sessions.
        inputs = runner_temp / "external-input"
        inputs.mkdir(mode=0o700, parents=True)
        handoff = inputs / "platform-production-external-load-input.json"
        descriptor = inputs / "fixture-descriptor.json"
        manifest = runner_temp / "manifest.json"
        output = runner_temp / "setup-output"
        public = fixture["input"]
        population = fixture["manifest"]
        handoff.write_text(json.dumps({
            **public, "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
            "control_email": "fixture-control@example.invalid",
        }), encoding="ascii")
        users = population["user_count"]
        tournaments = population["tournament_count"]
        manifest.write_text(json.dumps({
            **population, "users": [{}] * users,
            "tournaments": [{"user_count": n} for n in population["users_per_tournament"]],
        }), encoding="ascii")
        env = {
            "RUNNER_TEMP": str(runner_temp), "PROFILE_ID": profile_id,
            "GITHUB_RUN_ID": fixture["run_id"], "GITHUB_RUN_ATTEMPT": fixture["run_attempt"],
            "SOURCE_GIT_SHA": fixture["runner_sha"], "TARGET_SHA": fixture["runner_sha"],
            "APP_TARGET_SHA": fixture["app_target_sha"], "TIMEOUT_DIAGNOSTICS": "false",
            "CPU_DIAGNOSTIC_ONLY": "false", "SSR_CAPACITY_DIAGNOSTIC_ONLY": "false",
        }
        # Execute only the workflow's local Python projections. No network,
        # encryption keys or remote cleanup are involved.
        describe = _python_block(
            _run_step("fixture-setup", "Encrypt fixture manifest and write its nonsecret descriptor"),
            '/usr/bin/python3 - "$RUNNER_TEMP/external-input/platform-production-external-load-input.json"',
        )
        setup = subprocess.run(
            [sys.executable, "-I", "-B", "-c", describe, handoff, manifest, descriptor,
             env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"], env["SOURCE_GIT_SHA"], env["APP_TARGET_SHA"]],
            cwd=REPOSITORY_ROOT, env=env | {"GITHUB_OUTPUT": str(output)},
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(setup.returncode, 0, setup.stderr)
        proof = output.read_text(encoding="ascii").strip()
        self.assertRegex(proof, r"^private_ready_descriptor=[0-9a-f]{64}:[0-9a-f]{64}$")
        env["PRIVATE_READY_DESCRIPTOR"] = proof.split("=", 1)[1]
        self.assertEqual(env["PRIVATE_READY_DESCRIPTOR"].split(":")[0], hashlib.sha256(descriptor.read_bytes()).hexdigest())

        keys = 2 * users + 7 * tournaments
        cleanup = {
            "ok": True, "control_account_preserved": True, "markers": 1,
            "users_deleted": users, "tournaments_deleted": tournaments,
            "remaining_users": 0, "remaining_tournaments": 0, "remaining_sessions": 0, "remaining_audit_logs": 0,
            "read_models": {"keys_expected": keys, "keys_deleted": keys, "keys_remaining": 0},
        }
        raw = runner_temp / "cleanup-result.json"
        raw.write_text(json.dumps(cleanup), encoding="ascii")
        projected = runner_temp / "external-evidence" / "cleanup-summary.json"
        projected.parent.mkdir(mode=0o700)
        project = _python_block(
            _run_step("fixture-finalize", "Exact cleanup of external fixture"), "project_cleanup_summary() {",
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", project, raw, projected],
            cwd=REPOSITORY_ROOT, env=env, capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(projected.read_text(encoding="ascii")), cleanup)
        return descriptor, env

    def _exercise_deferred_pipeline(
        self,
        profile_id: str,
        *,
        transport_failure: bool = False,
        retry_failure: bool = False,
        candidate_mutation: str | None = None,
        expected_candidate_exit: int = 3,
        source_binding: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        profile = _hermetic_profile(profile_id)
        profile, manifest, users = _small_profile(profile)
        target_users = len(users)
        if transport_failure or retry_failure:
            # Preserve one real successful mutation before the typed transport
            # failure so the producer still performs its final state read.
            target_users = max(2, len(users))
        profile["fixture"]["users_per_tournament"] = target_users
        profile["fixture"]["max_total_users"] = target_users
        manifest["tournaments"][0]["user_count"] = target_users
        while len(users) < target_users:
            index = len(users) + 1
            users.append(
                VirtualUser(
                    user_id=f"user-{index:08d}",
                    tournament_slug="qa-tournament",
                    session_token=chr(ord("s") + index) * 64,
                    csrf_token=chr(ord("c") + index) * 64,
                )
            )
        report_marker = str(manifest["marker"])
        app_target_sha = SOURCE_SHA
        source_binding_digest: str | None = None
        source_binding_b64 = ""
        if source_binding is not None:
            app_value = source_binding.get("app_target_sha")
            if not isinstance(app_value, str):
                raise AssertionError("source-binding test fixture lacks app target SHA")
            app_target_sha = app_value
            canonical_binding = json.dumps(
                source_binding,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            source_binding_digest = hashlib.sha256(canonical_binding).hexdigest()
            source_binding_b64 = base64.b64encode(canonical_binding).decode("ascii")
            manifest.update(
                {
                    "schema": 2,
                    "runner_sha": SOURCE_SHA,
                    "app_target_sha": app_target_sha,
                    "source_binding": source_binding,
                    "source_binding_sha256": source_binding_digest,
                }
            )
        candidate_debug: dict[str, object] = {}

        def request(origin: str, user: VirtualUser, **kwargs: object) -> RequestResult:
            del origin, user
            started = time.monotonic()
            # A completed response outside the authored latency target creates
            # a genuine evaluator-produced budget failure without wall delay.
            return RequestResult(
                phase=str(kwargs.get("phase") or "read_mix"),
                method=str(kwargs.get("method") or "GET"),
                path=str(kwargs.get("path") or "/"),
                status=200,
                elapsed_ms=10_000,
                ok=True,
                response_bytes=128,
                response_etag='"fixture-etag"',
                response_json=(
                    {"active_round": {"ready_count": len(users)}}
                    if kwargs.get("phase") == "read_external_vote_state"
                    else {"changed": True}
                    if kwargs.get("method") == "POST"
                    else None
                ),
                started_at_monotonic=started,
                finished_at_monotonic=started + 10,
            )

        transport_failures = 0
        post_requests = 0
        retry_injected = False

        class FakeResponse:
            status = 200
            headers = {
                "etag": '"fixture-etag"',
                "cf-ray": "fixture-ray",
            }

            def __init__(self, body: bytes, *, status: int = 200) -> None:
                self.status = status
                self._body = body
                self._offset = 0

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self, size: int = -1) -> bytes:
                if size is None or size < 0:
                    size = len(self._body) - self._offset
                chunk = self._body[self._offset : self._offset + size]
                self._offset += len(chunk)
                return chunk

        def urlopen(
            request_object: object,
            *,
            timeout: float,
            context: ssl.SSLContext,
        ) -> FakeResponse:
            nonlocal post_requests, transport_failures, retry_injected
            del timeout, context
            method = request_object.get_method()
            path = request_object.full_url
            if retry_failure and method == "POST" and not retry_injected:
                retry_injected = True
                return FakeResponse(
                    b'{"code":"READY_VOTE_OVERLOADED","retryable":true}',
                    status=503,
                )
            if method == "POST":
                post_requests += 1
                if transport_failure and post_requests == 2:
                    transport_failures += 1
                    raise URLError("synthetic bounded transport failure")
            body = (
                b'{"changed":true}'
                if method == "POST"
                else json.dumps(
                    {"active_round": {"ready_count": len(users) if retry_failure else 1}}
                ).encode("ascii")
                if path.endswith("/deadlock/ready-check")
                else b"{}"
            )
            return FakeResponse(body)

        def supervised_worker(
            *, worker_config: dict[str, object], report_path: Path,
            worker_report_path: Path, **_kwargs: object,
        ) -> SimpleNamespace:
            with redirect_stdout(io.StringIO()):
                worker_exit = platform_load.run_profile_worker(
                    profile,
                    Path(str(worker_config["manifest_path"])),
                    worker_report_path,
                )
            report = json.loads(worker_report_path.read_text(encoding="utf-8"))
            report.update(
                {
                    "worker_report_schema": WORKER_REPORT_SCHEMA,
                    "report_complete": True,
                    "namespace_closed": True,
                    "isolation": PID_NAMESPACE_ISOLATION,
                    "partial_work": False,
                    "inflight_unknown": False,
                    "worker_exit_code": worker_exit,
                    "runtime_supervisor": {
                        "reason": "none",
                        "returncode": worker_exit,
                        "isolation": PID_NAMESPACE_ISOLATION,
                        "namespace_closed": True,
                        "descendants_reaped": True,
                        "partial_work": False,
                        "inflight_unknown": False,
                        "report_error": None,
                    },
                }
            )
            supervisor_reason = "none"
            if candidate_mutation == "status_418":
                _replace_status(report, "0", "418")
            elif candidate_mutation == "unknown_error_class":
                _replace_error_class(report, "transport", "unrecognized")
            elif candidate_mutation == "nonbudget_false_leaf":
                population = report["acceptance"]["phase_plan_evidence"]["state_evidence"]["population"]
                population["timing"]["partial"] = True
            elif candidate_mutation == "partial_work":
                report["partial_work"] = True
                report["runtime_supervisor"]["partial_work"] = True
            elif candidate_mutation == "inflight_unknown":
                report["inflight_unknown"] = True
                report["runtime_supervisor"]["inflight_unknown"] = True
            elif candidate_mutation == "forged_source":
                report["source_git_sha"] = "b" * 40
            elif candidate_mutation == "forged_run":
                report["external_run_id"] = "987654321"
            elif candidate_mutation == "forged_profile":
                report["profile_id"] = "ready-vote-capacity-ramp-v2"
            elif candidate_mutation == "forged_digest":
                report["profile_digest"] = "f" * 64
            elif candidate_mutation == "missing_counts":
                report["raw_http"].pop("status_counts", None)
            elif candidate_mutation == "unrecognized_status1":
                supervisor_reason = "worker_error"
                report["runtime_supervisor"]["reason"] = supervisor_reason
            elif candidate_mutation == "forged_logical_failure_rate":
                report["logical"]["final_failure_rate_percent"] += 1.0
            elif candidate_mutation == "forged_raw_failure_rate":
                report["raw_http"]["final_failure_rate_percent"] += 1.0
            elif candidate_mutation == "forged_phase_failure_rate":
                phase_summaries = report.get("phases")
                self.assertTrue(_mutate_first_failure_rate(phase_summaries, 99.0))
            elif candidate_mutation == "boolean_failure_rate":
                report["logical"]["final_failure_rate_percent"] = True
            elif candidate_mutation == "nonfinite_failure_rate":
                report["raw_http"]["final_failure_rate_percent"] = float("inf")
            elif candidate_mutation == "missing_raw_timing_schema":
                report["raw_http"]["timing"].pop("timing_schema", None)
            elif candidate_mutation == "missing_logical_partial_marker":
                report["logical"]["timing"].pop("partial", None)
            elif candidate_mutation == "missing_phase_timing_schema":
                self.assertTrue(
                    _remove_first_timing_marker(report.get("phases"), "timing_schema")
                )
            elif candidate_mutation == "missing_phase_partial_marker":
                self.assertTrue(
                    _remove_first_timing_marker(report.get("phases"), "partial")
                )
            elif candidate_mutation == "unrelated_phase_budget":
                raw_phases = report.get("phases", {})
                status_phases = {
                    name
                    for name, phase in raw_phases.items()
                    if isinstance(phase, dict)
                    and isinstance(phase.get("raw_http"), dict)
                    and phase["raw_http"].get("status_counts", {}).get("0", 0)
                }
                target_phase = next(
                    name for name in report["acceptance"]["phase_budget_evidence"]
                    if name not in status_phases
                )
                for phase_mapping in (
                    report["acceptance"]["phase_budget_evidence"],
                    report["acceptance"]["phase_plan_evidence"]["phase_budgets"],
                ):
                    phase_mapping[target_phase]["checks"]["logical_timing_complete"] = False
                    phase_mapping[target_phase]["passed"] = False
            report_path.write_text(json.dumps(report) + "\n", encoding="utf-8")
            if not candidate_debug:
                candidate_debug.update(
                    {
                    "binding": platform_load._report_binding(profile, report),
                    "ramp": platform_load._authored_ramp_budget_checks(profile, report["acceptance"]),
                    "observer_closed": platform_load._closed_missing_observer_binding(
                        report["acceptance"].get("observer_binding")
                    ),
                    "observer_binding": report["acceptance"].get("observer_binding"),
                    "phase_evidence_equal": report["acceptance"].get(
                        "phase_plan_evidence", {}
                    ).get("phase_budgets") == report["acceptance"].get(
                        "phase_budget_evidence"
                    ),
                    "budget_phases": sorted(platform_load._profile_budget_phase_names(profile)),
                    "scenario_phase_names": [
                        phase.get("name")
                        for phase in profile.get("traffic", {}).get("phases", [])
                    ],
                    "phase_slo_names": sorted(
                        report["acceptance"].get("phase_slo", {})
                    ),
                    "raw_http": report.get("raw_http"),
                    "logical": report.get("logical"),
                    "acceptance_kind": profile.get("acceptance", {}).get("kind"),
                    "origin_observability_present": "origin_observability" in report,
                    "origin_safety": report["acceptance"].get("origin_safety"),
                    "budget_only": platform_load._acceptance_failure_is_budget_only(
                        report["acceptance"], "slo", allow_no_budget_failure=True,
                        allow_pending_observer_binding=True,
                    ),
                    "false_paths": _false_paths(report["acceptance"]),
                    "pending": platform_load._is_closed_pending_origin_candidate(
                        profile,
                        SimpleNamespace(
                            returncode=worker_exit, report=report, worker_started=True,
                            worker_exited=True, killed=False, signal=None, reason="none",
                            partial_work=False, inflight_unknown=False, descendants_reaped=True,
                            isolation=PID_NAMESPACE_ISOLATION, namespace_closed=True,
                        ),
                    ),
                    }
                )
            return SimpleNamespace(
                returncode=worker_exit,
                report=report,
                worker_started=True,
                worker_exited=True,
                killed=False,
                signal=None,
                reason=supervisor_reason,
                partial_work=False,
                inflight_unknown=False,
                descendants_reaped=True,
                isolation=PID_NAMESPACE_ISOLATION,
                namespace_closed=True,
            )

        load_step = _run_step("load-client", "Run checked-out external HTTP load client")
        evaluate_step = _run_step("evaluate-load", "Evaluate checked-out load report")
        sanitize_step = _run_step("evaluate-load", "Sanitize external evidence")
        publish_step = next(
            step
            for step in yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))["jobs"]["evaluate-load"]["steps"]
            if step.get("name") == "Publish external load evidence"
        )
        enforce_step = _run_step("evaluate-load", "Enforce external load and exact cleanup gates")

        with tempfile.TemporaryDirectory(prefix="external-load-pending-origin-") as temporary:
            root = Path(temporary)
            report_path = root / "external-load.json"
            manifest_path = root / "manifest.json"
            manifest_path.write_text("{}\n", encoding="utf-8")
            os_env = {
                "SOURCE_GIT_SHA": SOURCE_SHA,
                "APP_TARGET_SHA": app_target_sha,
                "SOURCE_BINDING_BASE64": source_binding_b64,
                "SOURCE_BINDING_SHA256": source_binding_digest or "",
                "GITHUB_RUN_ID": RUN_ID,
                "GITHUB_RUN_ATTEMPT": "1",
            }
            request_transport = (
                patch("tools.platform_external_load.urlopen", side_effect=urlopen)
                if transport_failure or retry_failure
                else patch("tools.platform_external_load._request", side_effect=request)
            )
            timing_summary_patch = nullcontext()
            if candidate_mutation == "missing_retry_schedule_sample":
                original_timing_summary = platform_external_load._TimingAccumulator.summary
                timing_sample_removed = False

                def timing_summary_missing_first_attempt_sample(
                    accumulator: object,
                    *args: object,
                    **kwargs: object,
                ) -> dict[str, object]:
                    nonlocal timing_sample_removed
                    summary = original_timing_summary(
                        accumulator,
                        *args,
                        **kwargs,
                    )
                    if (
                        not timing_sample_removed
                        and kwargs.get("unit") == "requests"
                        and summary["schedule_delay"]["count"] > 0
                    ):
                        summary["schedule_delay"]["count"] -= 1
                        timing_sample_removed = True
                    return summary

                timing_summary_patch = patch(
                    "tools.platform_external_load._TimingAccumulator.summary",
                    autospec=True,
                    side_effect=timing_summary_missing_first_attempt_sample,
                )
            with (
                patch("tools.platform_load.get_profile", return_value=profile),
                patch("tools.platform_load_runtime.require_pid_namespace_capability", return_value=None),
                patch("tools.platform_load_runtime.run_supervised", side_effect=supervised_worker),
                patch("tools.platform_external_load.load_manifest", return_value=(manifest, users)),
                patch("tools.platform_external_load._trace", return_value={"status": "200", "ip": "192.0.2.10", "colo": "TEST"}),
                request_transport,
                timing_summary_patch,
                patch("tools.platform_external_load.random.uniform", side_effect=lambda low, _high: low),
                patch("socket.socket.connect", side_effect=AssertionError("network access is forbidden in this test")),
                patch.dict(os.environ, os_env, clear=False),
            ):
                with redirect_stdout(io.StringIO()):
                    candidate_exit = platform_load.main(
                        [
                            "run", "--profile", str(profile["profile_id"]),
                            "--manifest", str(manifest_path), "--report-path", str(report_path),
                            "--defer-pending-origin",
                        ]
                    )
                    standalone_exit = platform_load.main(
                        [
                            "run", "--profile", str(profile["profile_id"]),
                            "--manifest", str(manifest_path),
                            "--report-path", str(root / "standalone.json"),
                        ]
                    )
            self.assertEqual(standalone_exit, 1)
            candidate = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                candidate_exit,
                expected_candidate_exit,
                json.dumps(
                    {
                        "debug": candidate_debug,
                    },
                    sort_keys=True,
                    default=repr,
                ),
            )
            if candidate_mutation is not None:
                return None
            if source_binding is not None:
                canonical_digest = hashlib.sha256(
                    json.dumps(
                        source_binding,
                        ensure_ascii=True,
                        allow_nan=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("ascii")
                ).hexdigest()
                self.assertEqual(candidate["source_git_sha"], SOURCE_SHA)
                self.assertEqual(candidate["app_target_sha"], app_target_sha)
                self.assertEqual(candidate["source_binding"], source_binding)
                self.assertEqual(candidate["source_binding_sha256"], canonical_digest)
            self.assertTrue(candidate["acceptance"]["pending_origin_evidence"])
            self.assertFalse(candidate["acceptance"]["passed"])
            if transport_failure:
                self.assertEqual(transport_failures, 1)
                self.assertFalse(candidate["acceptance"]["contract_ok"])
                self.assertEqual(candidate["logical"]["actions"], 2)
                self.assertEqual(candidate["raw_http"]["status_counts"].get("0"), 1)
                self.assertEqual(
                    candidate["raw_http"]["error_kinds"], {"transport": 1}
                )
                self.assertEqual(
                    candidate["raw_http"]["failure_diagnostics"][
                        "transport_error_code_counts"
                    ],
                    {"url_error": 1},
                )
            if retry_failure and candidate_mutation is None:
                raw_timing = candidate["raw_http"]["timing"]
                self.assertEqual(candidate["raw_http"]["retry_attempts"], 1)
                self.assertEqual(raw_timing["completed_count"], 3)
                self.assertEqual(raw_timing["schedule_delay"]["count"], 2)
                self.assertEqual(raw_timing["late_start"]["count"], 2)
                self.assertEqual(raw_timing["service_latency"]["count"], 3)

            # Execute the exact candidate-state Bash branch from the workflow.
            status_branch = load_step[load_step.index("client_exit_status=\"$load_status\""):load_step.index("if [[ \"$TIMEOUT_DIAGNOSTICS\" == true ]]; then", load_step.index("client_exit_status=\"$load_status\""))]
            status_shell = "\n".join(
                (
                    'TIMEOUT_DIAGNOSTICS=false', 'load_status=3',
                    'report_ready=1', status_branch,
                    'printf "%s\\n" "$load_status:$client_exit_status:$candidate_state:$report_ready"',
                )
            )
            state_result = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", status_shell],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(state_result.returncode, 0, state_result.stderr)
            self.assertEqual(state_result.stdout.strip(), "0:3:pending_origin:1")

            # Use the actual YAML receipt writer and downstream receipt
            # verifier so exit 3 is bound to this report/run/source.
            artifact_dir = root / "candidate-artifacts"
            artifact_dir.mkdir()
            receipt_path = artifact_dir / "load-status.json"
            runner_temp = root / "runner"
            input_payload = _fixture_descriptor(
                runner_sha=SOURCE_SHA,
                app_sha=app_target_sha,
                run_id=RUN_ID,
                attempt="1",
                binding=source_binding,
            )
            input_path, evidence_env = self._prepare_private_evidence(runner_temp, profile_id, input_payload)
            receipt_script = _python_block(
                load_step,
                '/usr/bin/python3 - "$artifact_dir/load-status.json"',
            )
            receipt_write = subprocess.run(
                [
                    sys.executable, "-c", receipt_script,
                    str(receipt_path), "0", "3", "pending_origin", "1",
                    SOURCE_SHA, app_target_sha, source_binding_digest or "", RUN_ID, "1",
                    str(profile["profile_id"]), str(report_path), str(input_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(receipt_write.returncode, 0, receipt_write.stderr)
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual(receipt["report_sha256"], hashlib.sha256(report_path.read_bytes()).hexdigest())
            self.assertEqual(receipt["runner_sha"], SOURCE_SHA)
            self.assertEqual(receipt["app_target_sha"], app_target_sha)
            self.assertEqual(receipt["source_binding"], source_binding)
            self.assertEqual(receipt["source_binding_sha256"], source_binding_digest)
            receipt_script = _python_block(
                evaluate_step,
                'validation_kind="$(/usr/bin/python3 - "$load_status_file"',
            )
            receipt_check = subprocess.run(
                [
                    sys.executable, "-c", receipt_script,
                    str(receipt_path), str(report_path), str(input_path),
                    SOURCE_SHA, app_target_sha, RUN_ID, "1",
                    str(profile["profile_id"]), "false",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(receipt_check.returncode, 0, receipt_check.stderr)

            # Attach origin using the real evaluator CLI and require a reserved
            # workflow-only exit for the completed SLO miss.
            observer_path = root / "observer.json"
            observer_path.write_text(
                json.dumps(_observer(marker=report_marker, run_id=RUN_ID)) + "\n",
                encoding="utf-8",
            )
            with (
                patch("tools.platform_load.get_profile", return_value=profile),
                patch.dict(os.environ, os_env, clear=False),
            ):
                with redirect_stdout(io.StringIO()):
                    evaluation_exit = platform_load.main(
                        [
                            "evaluate", "--profile", str(profile["profile_id"]),
                            "--report", str(report_path), "--server-observability", str(observer_path),
                            "--defer-completed-slo-failure",
                        ]
                    )
            self.assertEqual(evaluation_exit, 3)
            evaluated = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertFalse(evaluated["acceptance"]["passed"])
            expected_decision = {
                "slo": "SLO FAIL",
                "capacity": "CAPACITY EXPERIMENT COMPLETE TARGET FAIL",
            }[profile["acceptance"]["kind"]]
            self.assertEqual(evaluated["acceptance"]["decision"], expected_decision)
            self.assertTrue(evaluated["report_binding"]["complete"])
            self.assertEqual(evaluated["source_git_sha"], SOURCE_SHA)
            self.assertEqual(evaluated["app_target_sha"], app_target_sha)
            self.assertEqual(evaluated["source_binding"], source_binding)
            self.assertEqual(
                evaluated["source_binding_sha256"], source_binding_digest
            )

            # Run the actual YAML sanitizer over the exact public evidence set.
            client = runner_temp / "external-client"
            evidence = runner_temp / "external-evidence"
            client.mkdir(parents=True)
            (client / "external-load.json").write_bytes(report_path.read_bytes())
            (client / "client-raw.log").write_text("CLIENT_RESULT status=complete\n", encoding="utf-8")
            (evidence / "server-observability.json").write_text(observer_path.read_text(encoding="utf-8"), encoding="utf-8")
            (evidence / "timeout-diagnostics.json").write_text('{"schema":1,"enabled":false}\n', encoding="utf-8")
            (evidence / "matrix-summary.json").write_text('{"schema":1,"passed":true}\n', encoding="utf-8")
            (evidence / "canonical.log").write_text("FINALIZE status=success\n", encoding="utf-8")
            (evidence / "cleanup-canonical.log").write_text("CLEANUP status=success\n", encoding="utf-8")
            github_output = root / "github-output"
            github_output.touch()
            sanitized = subprocess.run(
                ["/bin/bash", "-e", "-o", "pipefail", "-c", sanitize_step],
                cwd=REPOSITORY_ROOT,
                env={**os.environ, **evidence_env, "GITHUB_OUTPUT": str(github_output)},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(sanitized.returncode, 0, sanitized.stderr)
            self.assertEqual(github_output.read_text(encoding="utf-8").strip(), "sanitizer_status=0", sanitized.stderr)

            upload_members = [
                Path(value.replace("${{ runner.temp }}/", ""))
                for value in publish_step["with"]["path"].splitlines()
            ]
            self.assertIn(Path("external-evidence/cleanup-canonical.log"), upload_members)
            self.assertIn(Path("external-evidence/cleanup-summary.json"), upload_members)
            self.assertNotIn(input_path.relative_to(runner_temp), upload_members)
            upload_zip = root / "public-evidence.zip"
            with zipfile.ZipFile(upload_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for member in upload_members:
                    source = runner_temp / member
                    self.assertTrue(source.is_file(), str(member))
                    archive.write(source, member.as_posix())
            with zipfile.ZipFile(upload_zip) as archive:
                self.assertEqual(set(archive.namelist()), {member.as_posix() for member in upload_members})

            # The final gate must still fail on the completed budget miss.
            gate = re.sub(
                r"\$\{\{\s*(.*?)\s*\}\}",
                lambda match: (
                    "slo_failed" if match.group(1).endswith("acceptance_status")
                    else "pending_origin" if match.group(1).endswith("candidate_state")
                    else "complete" if match.group(1).endswith("cleanup_remote_stage")
                    else "exited" if match.group(1).endswith("cleanup_remote_child_state")
                    else "true" if match.group(1).endswith("cleanup_remote_stdout_eof")
                    else "false" if match.group(1).endswith("cleanup_remote_timed_out")
                    else "1" if match.group(1).endswith(("report_ready", "observer_ready"))
                    else "success" if match.group(1).endswith(".result")
                    else "0"
                ),
                enforce_step,
            )
            final_gate = subprocess.run(
                ["/bin/bash", "-euo", "pipefail", "-c", gate],
                cwd=REPOSITORY_ROOT,
                env={**os.environ, "BASH_ENV": "/dev/null"},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(final_gate.returncode, 1)
            self.assertIn("profile-budget", final_gate.stderr)

            sanitized_report = json.loads(
                (client / "external-load.json").read_text(encoding="utf-8")
            )
            if source_binding is not None:
                self.assertEqual(sanitized_report["source_git_sha"], SOURCE_SHA)
                self.assertEqual(sanitized_report["app_target_sha"], app_target_sha)
                self.assertEqual(sanitized_report["source_binding"], source_binding)
                self.assertEqual(
                    sanitized_report["source_binding_sha256"], source_binding_digest
                )

            # The actual evaluator stays fail-closed for a forged source or
            # incomplete origin, despite the workflow-only completion mode.
            forged = deepcopy(evaluated)
            forged["source_git_sha"] = "b" * 40
            forged_path = root / "forged.json"
            forged_path.write_text(json.dumps(forged), encoding="utf-8")
            with (
                patch("tools.platform_load.get_profile", return_value=profile),
                patch.dict(os.environ, os_env, clear=False),
            ):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        platform_load.main(
                            ["evaluate", "--profile", str(profile["profile_id"]), "--report", str(forged_path), "--server-observability", str(observer_path), "--defer-completed-slo-failure"]
                        ),
                        1,
                    )
            return {
                "candidate": candidate,
                "receipt": receipt,
                "evaluated": evaluated,
                "sanitized": sanitized_report,
                "final_gate_exit": final_gate.returncode,
            }


if __name__ == "__main__":
    unittest.main()
