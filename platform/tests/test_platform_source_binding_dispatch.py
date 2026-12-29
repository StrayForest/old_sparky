"""Closed schema and fixed dispatcher handoff tests for dual-source QA."""

from __future__ import annotations

import base64
import copy
from contextlib import redirect_stdout
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_ROOT))

from tools import platform_workflow_remote_dispatch as dispatcher  # noqa: E402
from tools.platform_host_tools_provision_operator import (  # noqa: E402
    authoritative_dev_ref_matches,
)
from tools.platform_workflow_input_guard import (  # noqa: E402
    EXTERNAL_CONFIRMATION,
    WorkflowInputError,
    validate_cleanup_payload,
    validate_cpu_diagnostic_payload,
    validate_external_payload,
    validate_live_payload,
    validate_ssr_capacity_memory_watch_payload,
)
from tools.platform_autodeploy_freshness_guard import (  # noqa: E402
    main as freshness_guard_main,
    validate_dev_response,
    validate_dev_ref_response,
)
from tools import platform_release_premerge_compatibility as premerge_compatibility  # noqa: E402
from tools import platform_release_premerge as premerge_release  # noqa: E402
from tools import platform_workflow_provenance as workflow_provenance  # noqa: E402
from tools import platform_host_tools_candidate as host_tools_candidate  # noqa: E402
from tools import platform_release_test_pre_push_guard as pre_push_guard  # noqa: E402
from tools import platform_release_test_pre_push_hook as pre_push_hook  # noqa: E402


RUNNER_SHA = "a" * 40
APP_SHA = "b" * 40


def _baseline() -> dict[str, object]:
    return {
        "schema": 1,
        "source_sha": APP_SHA,
        "release_slug": "gha-123456-1-bbbbbbbbbbbb",
        "release_json_sha256": "c" * 64,
        "current_link_dev": 100,
        "current_link_ino": 101,
        "release_dev": 100,
        "release_ino": 102,
        "pending_operation": False,
    }


def _binding() -> dict[str, object]:
    deploy_id = "123456"
    deploy_attempt = "2"
    archive_sha = "d" * 64
    return {
        "schema": 1,
        "binding_mode": "verified-noop",
        "runner_sha": RUNNER_SHA,
        "app_target_sha": APP_SHA,
        "baseline_identity": _baseline(),
        "receipt_document_sha256": "e" * 64,
        "receipt_artifact_id": "456789",
        "receipt_artifact_name": (
            f"platform-production-noop-source-receipt-{deploy_id}-{deploy_attempt}"
        ),
        "receipt_artifact_digest": f"sha256:{archive_sha}",
        "receipt_archive_sha256": archive_sha,
        "cumulative_manifest_sha256": "f" * 64,
        "source_security_run_id": "234567",
        "source_security_run_attempt": "1",
        "autodeploy_run_id": "345678",
        "autodeploy_run_attempt": "3",
        "production_deploy_run_id": deploy_id,
        "production_deploy_run_attempt": deploy_attempt,
    }


def _never_started_cleanup_proof(load_run_id: str = "567890") -> dict[str, object]:
    return {
        "schema": 1,
        "load_run_id": load_run_id,
        "load_run_attempt": "2",
        "repository": "StrayForest/old_sparky",
        "workflow_path": ".github/workflows/platform-production-external-load.yml",
        "head_branch": "dev",
        "head_sha": "d" * 40,
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "failure",
        "jobs": {
            "validate-external-inputs": {"status": "completed", "conclusion": "failure"},
            "fixture-setup": {"status": "completed", "conclusion": "skipped"},
            "load-client": {"status": "completed", "conclusion": "skipped"},
            "cpu-diagnostic-pair": {"status": "completed", "conclusion": "skipped"},
        },
        "finalizer_steps": {
            "Configure finalizer SSH": "skipped",
            "Signal fixture completion and collect origin evidence": "skipped",
            "Exact cleanup of external fixture": "skipped",
        },
    }


def _external_payload(schema: int = 2) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": schema,
        "confirmation": EXTERNAL_CONFIRMATION,
        "target_sha": RUNNER_SHA,
        "control_email": "qa.control@example.test",
        "setup_concurrency": "2",
        "run_id": "567890",
        "profile": "external-vote",
        "tournament_count": "1",
        "users_per_tournament": "14",
        "timeout_diagnostics": "false",
    }
    if schema == 2:
        payload["source_binding"] = _binding()
    return payload


class SourceBindingDispatchTests(unittest.TestCase):
    def test_cleanup_helper_selection_defers_root_baseline_checks_to_sudo_child(self) -> None:
        fixed_helper = (
            dispatcher.RUNTIME_ROOT
            / "current"
            / "tools"
            / dispatcher.RETAINED_LOAD_CLEANUP_HELPER_NAME
        )
        with (
            patch.object(dispatcher.os, "geteuid", return_value=1000),
            patch.object(
                dispatcher,
                "_release_baseline",
                side_effect=AssertionError("root-only baseline read ran before sudo"),
            ),
        ):
            for app_sha, baseline in ((APP_SHA, _baseline()), (RUNNER_SHA, None)):
                with self.subTest(app_sha=app_sha, has_baseline=baseline is not None):
                    self.assertEqual(
                        dispatcher._active_app_retained_cleanup_helper(
                            app_sha,
                            expected_baseline=baseline,
                        ),
                        fixed_helper,
                    )
            self.assertIsNone(
                dispatcher._active_app_retained_cleanup_helper(
                    "not-a-source-sha",
                    expected_baseline=_baseline(),
                )
            )
            self.assertIsNone(
                dispatcher._active_app_retained_cleanup_helper(
                    APP_SHA,
                    expected_baseline={**_baseline(), "source_sha": "c" * 40},
                )
            )
            self.assertIsNone(
                dispatcher._active_app_retained_cleanup_helper(
                    APP_SHA,
                    expected_baseline={"schema": 1},
                )
            )

        with (
            patch.object(dispatcher.os, "geteuid", return_value=1000),
            patch.object(dispatcher, "_release_baseline", side_effect=AssertionError),
            patch.object(dispatcher.subprocess, "Popen") as spawn,
            redirect_stdout(io.StringIO()),
        ):
            result = dispatcher._run_retained_cleanup_sudo(
                None,
                ["DELETE-PRODUCTION-RETAINED-LOAD", RUNNER_SHA, "567890", "567890"],
                control_email="qa.control@example.test",
                expected_app_sha=APP_SHA,
                expected_baseline={**_baseline(), "source_sha": "c" * 40},
            )
        self.assertEqual(result, 2)
        spawn.assert_not_called()

    def test_nonroot_cleanup_dispatch_uses_fixed_sudo_app_entrypoint_and_stdin(self) -> None:
        real_popen = subprocess.Popen
        observed: list[str] = []

        def spawn(command: list[str], **options: object) -> subprocess.Popen[bytes]:
            observed.extend(command)
            child = (
                "import json,sys; "
                "assert json.load(sys.stdin) == "
                "{'schema': 1, 'control_email': 'qa.control@example.test'}; "
                "print('RETAINED_CLEANUP_STAGE schema=1 stage=complete exit_code=0')"
            )
            return real_popen([sys.executable, "-c", child], **options)

        fixed_helper = (
            dispatcher.RUNTIME_ROOT
            / "current"
            / "tools"
            / dispatcher.RETAINED_LOAD_CLEANUP_HELPER_NAME
        )
        cases = (
            (
                APP_SHA,
                _baseline(),
                [
                    "DELETE-PRODUCTION-RETAINED-LOAD",
                    RUNNER_SHA,
                    "567890",
                    "567890",
                    "--source-binding-base64",
                    "c2FmZS1maXh0dXJl",
                ],
            ),
            (
                RUNNER_SHA,
                None,
                ["DELETE-PRODUCTION-RETAINED-LOAD", RUNNER_SHA, "567890", "567890"],
            ),
        )
        with (
            patch.object(dispatcher.os, "geteuid", return_value=1000),
            patch.object(
                dispatcher,
                "_release_baseline",
                side_effect=AssertionError("root-only baseline read ran before sudo"),
            ),
            patch.object(dispatcher.subprocess, "Popen", side_effect=spawn),
        ):
            for app_sha, baseline, arguments in cases:
                with self.subTest(app_sha=app_sha, has_binding=baseline is not None):
                    observed.clear()
                    output = io.StringIO()
                    with redirect_stdout(output):
                        result = dispatcher._run_retained_cleanup_sudo(
                            None,
                            arguments,
                            control_email="qa.control@example.test",
                            expected_app_sha=app_sha,
                            expected_baseline=baseline,
                        )

                    self.assertEqual(result, 0)
                    self.assertEqual(
                        observed,
                        [dispatcher.SUDO, "-n", "--", str(fixed_helper), *arguments],
                    )
                    self.assertNotIn("qa.control@example.test", observed)
                    self.assertEqual(
                        output.getvalue(),
                        "RETAINED_CLEANUP_DIAGNOSTIC schema=1 stage=complete child_exit=0\n",
                    )

    def test_root_cleanup_script_revalidates_active_source_path_and_lock_before_work(self) -> None:
        script = (
            PLATFORM_ROOT / "tools" / dispatcher.RETAINED_LOAD_CLEANUP_HELPER_NAME
        ).read_text(encoding="utf-8")
        self.assertIn('[[ "$EUID" -ne 0 ]]', script)
        self.assertIn('"${BASH_SOURCE[0]}"', script)
        self.assertIn("validate-active-runtime-binding", script)
        self.assertIn('test "$release_sha" = "$app_target_sha"', script)
        self.assertIn("platform_retained_load_lock_supervise", script)
        self.assertIn("platform_retained_load_lock_open", script)

    def test_cpu_plan_cleanup_accepts_only_bounded_sorted_request_ids(self) -> None:
        payload = {
            "schema": 1, "operation": "cleanup",
            "run_id": "0123456789abcdef0123456789abcdef",
            "client_request_ids": ["00000000000000000000000000000002"],
            "client_cohort_counts": {
                "submitted_html_count": 2,
                "valid_response_id_count": 2,
                "missing_response_id_count": 0,
                "duplicate_response_id_count": 0,
                "malformed_response_id_count": 0,
                "eligible_response_id_count": 1,
                "retained_sample_count": 1,
                "sample_scheme": "sha256-runid-requestid-1of8-v1",
                "sample_cap_truncated": False,
            },
            "client_failure_targets": {
                "failure_count": 1, "records_truncated": False,
                "records": [{
                    "ordinal": 1, "phase": "on_worker", "id_status": "valid_unique",
                    "window_status": "on_window", "sample_membership": "failure_only",
                    "request_id": "f" * 32,
                }],
            },
        }
        self.assertEqual(
            validate_cpu_diagnostic_payload(payload)["client_request_ids"],
            ["00000000000000000000000000000002"],
        )
        self.assertEqual(
            validate_cpu_diagnostic_payload(payload)["client_failure_targets"],
            payload["client_failure_targets"],
        )
        for malformed in (
            {**payload, "client_request_ids": ["11111111111111111111111111111111"]},
            {**payload, "client_request_ids": ["other"]},
            {**payload, "client_request_ids": ["b" * 32] * 1_001},
            {**payload, "client_cohort_counts": {**payload["client_cohort_counts"], "submitted_html_count": 3}},
            {**payload, "client_failure_targets": {**payload["client_failure_targets"], "raw_request_ids": []}},
            {**payload, "client_failure_targets": {**payload["client_failure_targets"], "records": [{
                **payload["client_failure_targets"]["records"][0],
                "request_id": "00000000000000000000000000000002",
            }]}},
        ):
            with self.subTest(ids=malformed["client_request_ids"][:1]):
                with self.assertRaises(WorkflowInputError):
                    validate_cpu_diagnostic_payload(malformed)

    def test_html_capacity_workload_crosses_both_cpu_plan_dispatch_guards(self) -> None:
        html_plan = {
            "schema": 1,
            "operation": "prepare",
            "run_id": "a" * 32,
            "source_sha": APP_SHA,
            "workload": "authenticated_html_ssr_capacity_v1",
            "off_start_ms": 1_000_000,
            "off_end_ms": 1_020_000,
            "on_start_ms": 1_025_000,
            "on_end_ms": 1_045_000,
        }
        self.assertEqual(
            validate_cpu_diagnostic_payload(html_plan)["workload"],
            "authenticated_html_ssr_capacity_v1",
        )
        html_watch = {
            "schema": 1,
            "operation": "memory-watch",
            "run_id": html_plan["run_id"],
            "source_sha": APP_SHA,
            "workload": html_plan["workload"],
            "observer_deadline_ms": html_plan["on_end_ms"] + 25_000,
        }
        self.assertEqual(
            validate_ssr_capacity_memory_watch_payload(html_watch)["workload"],
            "authenticated_html_ssr_capacity_v1",
        )
        for validator, payload in (
            (validate_cpu_diagnostic_payload, {**html_plan, "workload": []}),
            (validate_ssr_capacity_memory_watch_payload, {**html_watch, "workload": []}),
        ):
            with self.subTest(validator=validator.__name__):
                with self.assertRaises(WorkflowInputError):
                    validator(payload)

    def test_ssr_memory_watch_accepts_only_the_two_typed_capacity_workloads(self) -> None:
        payload = {
            "schema": 1,
            "operation": "memory-watch",
            "run_id": "a" * 32,
            "source_sha": APP_SHA,
            "workload": "authenticated_workspace_read_capacity_v1",
            "observer_deadline_ms": 2_000_000,
        }
        for workload in (
            "authenticated_workspace_read_capacity_v1",
            "authenticated_html_ssr_capacity_v1",
            "authenticated_html_ssr_capacity_120s_v1",
            "authenticated_html_ssr_cpu_profile_20s_v1",
        ):
            with self.subTest(workload=workload):
                value = {**payload, "workload": workload}
                self.assertEqual(
                    validate_ssr_capacity_memory_watch_payload(value)["workload"], workload,
                )
        for invalid in (
            {**payload, "workload": "authenticated_workspace_read_pair_v1"},
            {**payload, "observer_deadline_ms": True},
            {**payload, "observer_deadline_ms": 0},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(WorkflowInputError):
                    validate_ssr_capacity_memory_watch_payload(invalid)
        for mutation in (
            {**payload, "workload": "authenticated_workspace_read_pair_v1"},
            {**payload, "workload": []},
            {**payload, "unexpected": True},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_ssr_capacity_memory_watch_payload(mutation)

    def test_autodeploy_freshness_guard_binds_exact_live_dev_sha(self) -> None:
        tested_sha = "a" * 40
        exact_response = json.dumps(
            {"name": "dev", "commit": {"sha": tested_sha}},
            separators=(",", ":"),
        ).encode("ascii")
        moved_response = json.dumps(
            {"name": "dev", "commit": {"sha": "b" * 40}},
            separators=(",", ":"),
        ).encode("ascii")
        exact_ref_response = json.dumps(
            {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": tested_sha}},
            separators=(",", ":"),
        ).encode("ascii")

        self.assertTrue(validate_dev_response(exact_response, tested_sha))
        self.assertFalse(validate_dev_response(moved_response, tested_sha))
        self.assertFalse(validate_dev_response(b'{"name":"dev","commit":{}}', tested_sha))
        self.assertFalse(validate_dev_response(exact_response, ""))
        self.assertTrue(validate_dev_ref_response(exact_ref_response, tested_sha))
        exact_ref_payload = json.loads(exact_ref_response)
        self.assertTrue(authoritative_dev_ref_matches(exact_ref_payload, tested_sha))
        for invalid_document in (
            {"ref": "refs/heads/main", "object": {"type": "commit", "sha": tested_sha}},
            {"ref": "refs/heads/dev", "object": {"type": "tag", "sha": tested_sha}},
            {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": "b" * 40}},
            {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": tested_sha.upper()}},
        ):
            with self.subTest(invalid_document=invalid_document):
                self.assertFalse(authoritative_dev_ref_matches(invalid_document, tested_sha))
        for invalid_ref in (
            json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": tested_sha}}).encode(),
            json.dumps({"ref": "refs/heads/dev", "object": {"type": "tag", "sha": tested_sha}}).encode(),
            json.dumps({"ref": "refs/heads/dev", "object": {"type": "commit", "sha": "b" * 40}}).encode(),
            b'{"ref":"refs/heads/dev","ref":"refs/heads/dev","object":{"type":"commit","sha":"' + tested_sha.encode() + b'"}',
            exact_ref_response + b" " * (64 * 1024),
            b"{",
        ):
            with self.subTest(invalid_ref=invalid_ref[:100]):
                self.assertFalse(validate_dev_ref_response(invalid_ref, tested_sha))
        self.assertFalse(validate_dev_ref_response(exact_ref_response, ""))
        with tempfile.TemporaryDirectory() as temp_dir:
            response_path = Path(temp_dir) / "branch-response.json"
            response_path.write_bytes(exact_response)
            self.assertEqual(
                freshness_guard_main([
                    "--response", str(response_path), "--expected-sha", tested_sha,
                ]),
                0,
            )
            response_path.write_bytes(moved_response)
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(
                    freshness_guard_main([
                        "--response", str(response_path), "--expected-sha", tested_sha,
                    ]),
                    1,
                )
            response_path.write_bytes(b'{"name":"dev","commit":{}}')
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(
                    freshness_guard_main([
                        "--response", str(response_path), "--expected-sha", tested_sha,
                    ]),
                    1,
                )
            response_path.write_bytes(exact_ref_response)
            self.assertEqual(
                freshness_guard_main([
                    "--response", str(response_path), "--response-kind", "git-ref",
                    "--expected-sha", tested_sha,
                ]),
                0,
            )
            moved_ref_response = json.dumps(
                {"ref": "refs/heads/dev", "object": {"type": "commit", "sha": "b" * 40}},
                separators=(",", ":"),
            ).encode("ascii")
            response_path.write_bytes(moved_ref_response)
            with patch("sys.stderr", new=io.StringIO()):
                self.assertEqual(
                    freshness_guard_main([
                        "--response", str(response_path), "--response-kind", "git-ref",
                        "--expected-sha", tested_sha,
                    ]),
                    3,
                )

    def test_premerge_probe_accepts_only_compact_authenticated_dev_ref_shape(self) -> None:
        tested_sha = "a" * 40
        exact = json.dumps(
            {
                "ref": "refs/heads/dev",
                "node_id": "REF_kwDOExample",
                "url": "https://api.github.com/repos/StrayForest/old_sparky/git/refs/heads/dev",
                "object": {
                    "type": "commit",
                    "sha": tested_sha,
                    "url": f"https://api.github.com/repos/StrayForest/old_sparky/git/commits/{tested_sha}",
                },
            },
            separators=(",", ":"),
        ).encode("ascii")
        self.assertEqual(premerge_compatibility.parse_dev_ref(exact), tested_sha)
        for invalid in (
            json.dumps({"ref": "refs/heads/dev", "object": {"type": "commit", "sha": tested_sha}}).encode(),
            exact[:-1] + b',"large_or_unreviewed_shape":true}',
            exact + b" " * premerge_compatibility.REF_RESPONSE_LIMIT,
            b'{"ref":"refs/heads/dev","ref":"refs/heads/dev"}',
        ):
            with self.subTest(invalid_size=len(invalid)):
                with self.assertRaises(premerge_compatibility.CompatibilityError):
                    premerge_compatibility.parse_dev_ref(invalid)

    def test_premerge_probe_binds_push_candidate_separately_from_remote_base(self) -> None:
        base_sha = "a" * 40
        candidate_sha = "b" * 40
        ref = json.dumps(
            {
                "ref": "refs/heads/dev",
                "node_id": "REF_kwDOExample",
                "url": "https://api.github.com/repos/StrayForest/old_sparky/git/refs/heads/dev",
                "object": {
                    "type": "commit",
                    "sha": base_sha,
                    "url": f"https://api.github.com/repos/StrayForest/old_sparky/git/commits/{base_sha}",
                },
            },
            separators=(",", ":"),
        ).encode("ascii")
        calls: list[tuple[str, int]] = []

        def github_get(path: str, *, limit: int) -> bytes:
            calls.append((path, limit))
            return ref

        host_tools = {
            "source_sha": "c" * 40,
            "toolset_version": "production-host-tools-v5",
            "manifest_sha256": "d" * 64,
            "members_verified": 45,
            "supported_toolset_versions": sorted(premerge_compatibility.SUPPORTED_INSTALLED_TOOLSETS),
            "locked_generation_probe": "passed",
        }
        result = premerge_compatibility.run_probe(
            candidate_sha=candidate_sha,
            expected_base_sha=base_sha,
            github_get=github_get,
            installed_probe=lambda: host_tools,
        )
        self.assertEqual(result["expected_base_sha"], base_sha)
        self.assertEqual(result["observed_dev_sha"], base_sha)
        self.assertEqual(result["candidate_sha"], candidate_sha)
        self.assertEqual(result["status"], "ready")
        self.assertIs(result["authenticated_get_only"], True)
        self.assertIs(result["mutations_authorized"], False)
        self.assertEqual(
            calls,
            [(premerge_compatibility.REF_PATH, premerge_compatibility.REF_RESPONSE_LIMIT)],
        )
        with self.assertRaisesRegex(premerge_compatibility.CompatibilityError, "authoritative_dev_base_changed"):
            premerge_compatibility.run_probe(
                candidate_sha=candidate_sha,
                expected_base_sha="e" * 40,
                github_get=github_get,
                installed_probe=lambda: host_tools,
            )

    def test_premerge_probe_binds_pull_request_head_to_current_dev_base(self) -> None:
        base_sha = "a" * 40
        candidate_sha = "b" * 40
        ref = json.dumps(
            {
                "ref": "refs/heads/dev",
                "node_id": "REF_kwDOExample",
                "url": "https://api.github.com/repos/StrayForest/old_sparky/git/refs/heads/dev",
                "object": {
                    "type": "commit",
                    "sha": base_sha,
                    "url": f"https://api.github.com/repos/StrayForest/old_sparky/git/commits/{base_sha}",
                },
            },
            separators=(",", ":"),
        ).encode("ascii")
        pull = {
            "number": 17,
            "state": "open",
            "draft": False,
            "base": {
                "ref": "dev",
                "sha": base_sha,
                "repo": {"full_name": premerge_compatibility.REPOSITORY},
            },
            "head": {
                "sha": candidate_sha,
                "repo": {"full_name": "contributor/old_sparky"},
            },
            "body": "This field is ignored and never included in the result.",
        }
        pull_raw = json.dumps(pull, separators=(",", ":")).encode("utf-8")
        calls: list[tuple[str, int]] = []

        def github_get(path: str, *, limit: int) -> bytes:
            calls.append((path, limit))
            return ref if path == premerge_compatibility.REF_PATH else pull_raw

        host_tools = {
            "source_sha": "c" * 40,
            "toolset_version": "production-host-tools-v4",
            "manifest_sha256": "d" * 64,
            "members_verified": 17,
            "supported_toolset_versions": sorted(premerge_compatibility.SUPPORTED_INSTALLED_TOOLSETS),
            "locked_generation_probe": "passed",
        }
        result = premerge_compatibility.run_probe(
            candidate_sha=candidate_sha,
            pull_request=17,
            github_get=github_get,
            installed_probe=lambda: host_tools,
        )
        self.assertEqual(result["mode"], "pull_request")
        self.assertEqual(result["pull_request_number"], 17)
        self.assertEqual(result["expected_base_sha"], base_sha)
        self.assertEqual(result["candidate_sha"], candidate_sha)
        self.assertNotIn("body", result)
        self.assertEqual(
            calls,
            [
                (premerge_compatibility.REF_PATH, premerge_compatibility.REF_RESPONSE_LIMIT),
                (f"{premerge_compatibility.PULL_PATH_PREFIX}17", premerge_compatibility.PULL_RESPONSE_LIMIT),
            ],
        )
        for field, value in (
            ("head", {"sha": "f" * 40, "repo": {"full_name": "contributor/old_sparky"}}),
            ("base", {**pull["base"], "sha": "e" * 40}),
            ("base", {**pull["base"], "ref": "main"}),
        ):
            bad = {**pull, field: value}
            with self.subTest(field=field, value=value):
                with self.assertRaises(premerge_compatibility.CompatibilityError):
                    premerge_compatibility.validate_pull_request(
                        json.dumps(bad).encode(),
                        pull_request=17,
                        candidate_sha=candidate_sha,
                        current_dev_sha=base_sha,
                    )

    def test_premerge_probe_evidence_requires_locked_v4_or_v5_validation(self) -> None:
        for version, count in (
            ("production-host-tools-v4", 17),
            ("production-host-tools-v5", 45),
        ):
            with self.subTest(version=version):
                self.assertEqual(
                    premerge_compatibility.validate_installed_bootstrap_evidence(
                        {
                            "source_sha": "c" * 40,
                            "toolset_version": version,
                            "manifest_sha256": "d" * 64,
                            "members_verified": count,
                            "supported_toolset_versions": sorted(premerge_compatibility.SUPPORTED_INSTALLED_TOOLSETS),
                            "locked_generation_probe": "passed",
                        }
                    )["toolset_version"],
                    version,
                )
        with self.assertRaises(premerge_compatibility.CompatibilityError):
            premerge_compatibility.validate_installed_bootstrap_evidence(
                {
                    "source_sha": "c" * 40,
                    "toolset_version": "production-host-tools-v3",
                    "manifest_sha256": "d" * 64,
                    "members_verified": 16,
                    "supported_toolset_versions": sorted(premerge_compatibility.SUPPORTED_INSTALLED_TOOLSETS),
                    "locked_generation_probe": "passed",
                }
            )

    def test_premerge_current_release_directory_uses_active_root_owned_mode_policy(self) -> None:
        def metadata(
            mode: int,
            *,
            kind: int = stat.S_IFDIR,
            owner: int | None = None,
            group: int | None = None,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                st_mode=kind | mode,
                st_uid=os.geteuid() if owner is None else owner,
                st_gid=os.getegid() if group is None else group,
            )

        self.assertTrue(
            premerge_compatibility._trusted_directory_metadata(
                metadata(0o755), owner=os.geteuid(), group=os.getegid()
            )
        )
        self.assertTrue(
            premerge_compatibility._trusted_directory_metadata(
                metadata(0o555), owner=os.geteuid(), group=os.getegid()
            )
        )
        self.assertTrue(
            premerge_compatibility._trusted_directory_metadata(
                metadata(0o755),
                owner=os.geteuid(),
                group=os.getegid(),
                expected_mode=0o755,
            )
        )
        self.assertFalse(
            premerge_compatibility._trusted_directory_metadata(
                metadata(0o555),
                owner=os.geteuid(),
                group=os.getegid(),
                expected_mode=0o755,
            )
        )
        for unsafe in (
            metadata(0o775),
            metadata(0o2755),
            metadata(0o755, kind=stat.S_IFREG),
            metadata(0o777, kind=stat.S_IFLNK),
            metadata(0o755, owner=os.geteuid() + 1),
            metadata(0o755, group=os.getegid() + 1),
        ):
            with self.subTest(mode=oct(unsafe.st_mode)):
                self.assertFalse(
                    premerge_compatibility._trusted_directory_metadata(
                        unsafe, owner=os.geteuid(), group=os.getegid()
                    )
                )

    def test_premerge_probe_uses_only_authenticated_get_api_calls(self) -> None:
        with (
            patch.object(premerge_compatibility, "_validate_gh_cli", return_value=Path("/usr/bin/gh")),
            patch.object(premerge_compatibility.subprocess, "run", return_value=type("Result", (), {"returncode": 0})()) as auth,
            patch.object(premerge_compatibility, "_run_bounded_gh", return_value=b"response") as request,
        ):
            self.assertEqual(
                premerge_compatibility._github_get(premerge_compatibility.REF_PATH, limit=123),
                b"response",
            )
        auth_args = auth.call_args.args[0]
        self.assertEqual(auth_args[1:4], ["auth", "status", "--hostname"])
        api_args = request.call_args.args[0]
        self.assertEqual(api_args[api_args.index("--method") + 1], "GET")
        self.assertIn("Cache-Control: no-cache", api_args)
        self.assertEqual(api_args[-1], premerge_compatibility.REF_PATH)
        self.assertNotIn("Authorization", api_args)

        candidate_sha = "d" * 40
        base_sha = "a" * 40
        compatibility_result = {
            "schema": 1,
            "status": "ready",
            "mode": "push",
            "repository": "StrayForest/old_sparky",
            "ref": "refs/heads/dev",
            "expected_base_sha": base_sha,
            "observed_dev_sha": base_sha,
            "candidate_sha": candidate_sha,
            "dev_ref_response_limit_bytes": 65536,
            "dev_ref_shape": "compact_git_ref_commit",
            "authenticated_get_only": True,
            "installed_host_tools": {},
            "mutations_authorized": False,
        }
        compatibility_raw = json.dumps(
            compatibility_result,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii") + b"\n"
        self.assertEqual(
            pre_push_hook._validate_probe_output(
                compatibility_raw,
                base_sha=base_sha,
                candidate_sha=candidate_sha,
            ),
            compatibility_result,
        )
        with self.assertRaisesRegex(pre_push_hook.HookError, "exact read-only source binding"):
            pre_push_hook._validate_probe_output(
                compatibility_raw,
                base_sha="b" * 40,
                candidate_sha=candidate_sha,
            )

        canonical_remote = "https://github.com/StrayForest/old_sparky.git"
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            with (
                patch.object(
                    pre_push_guard,
                    "_text",
                    side_effect=[str(repo), canonical_remote, canonical_remote],
                ) as git_text,
                patch.object(pre_push_guard, "_common_dir", return_value=Path("/common")),
            ):
                pre_push_guard._repo_identity(repo)
            self.assertEqual(
                git_text.call_args_list[2].args[1:],
                ("remote", "get-url", "--push", "--all", "origin"),
            )
            with (
                patch.object(
                    pre_push_guard,
                    "_text",
                    side_effect=[str(repo), canonical_remote, "https://example.invalid/fork.git"],
                ),
                patch.object(pre_push_guard, "_common_dir", return_value=Path("/common")),
            ):
                with self.assertRaisesRegex(
                    pre_push_guard.GuardError,
                    "origin is not the canonical repository",
                ):
                    pre_push_guard._repo_identity(repo)

        branch = "refs/heads/codex/release-guard"
        ticket = {
            "schema": 1,
            "repository": pre_push_guard.REPOSITORY,
            "repo_root": "/candidate",
            "branch": branch,
            "candidate_sha": candidate_sha,
            "expected_base_sha": base_sha,
            "remote_ref": "refs/heads/dev",
            "created_epoch": int(pre_push_guard.time.time()),
        }
        with (
            patch.object(pre_push_guard, "_repo_identity", return_value=(Path("/candidate"), Path("/common"), "https://github.com/StrayForest/old_sparky.git")),
            patch.object(pre_push_guard, "_validate_remote_ref"),
            patch.object(pre_push_guard, "_paths", return_value=("platform/tools/release.py",)),
            patch.object(pre_push_guard, "_worktree", return_value=branch),
            patch.object(pre_push_guard, "_ticket_directory", return_value=Path("/tickets")),
            patch.object(pre_push_guard, "_read_ticket", return_value=ticket),
            patch.object(pre_push_guard, "_text", return_value=""),
        ):
            result = pre_push_guard.execute_check(
                Path("/candidate"),
                base_sha=base_sha,
                candidate_sha=candidate_sha,
                local_ref=branch,
                remote_ref="refs/heads/dev",
                ticket_id="f" * 32,
            )
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["candidate_sha"], candidate_sha)
        self.assertIs(result["local_candidate_execution"], False)
        self.assertIs(result["github_write_performed"], False)
        self.assertIs(result["hosted_security_required"], True)

        with (
            patch.object(pre_push_guard, "_repo_identity", return_value=(Path("/candidate"), Path("/common"), "https://github.com/StrayForest/old_sparky.git")),
            patch.object(pre_push_guard, "_validate_remote_ref"),
            patch.object(pre_push_guard, "_paths", return_value=("README.md",)),
            patch.object(pre_push_guard, "_worktree", side_effect=AssertionError("unrelated push must not be gated")),
        ):
            unrelated = pre_push_guard.execute_check(
                Path("/candidate"),
                base_sha=base_sha,
                candidate_sha=candidate_sha,
                local_ref=branch,
                remote_ref="refs/heads/docs-only",
                ticket_id="",
            )
        self.assertEqual(unrelated["status"], "not_required")

        with (
            patch.object(pre_push_guard.os, "geteuid", return_value=0),
            patch.object(pre_push_guard, "_repo_identity", return_value=(Path("/candidate"), Path("/common"), "https://github.com/StrayForest/old_sparky.git")),
            patch.object(pre_push_guard, "_assert_installed_guard", return_value=candidate_sha),
            patch.object(pre_push_guard, "_validate_remote_ref"),
            patch.object(pre_push_guard, "_worktree", return_value=branch),
            patch.object(pre_push_guard, "_paths", return_value=("platform/tools/release.py",)),
            patch.object(pre_push_guard, "_ticket_directory", return_value=Path("/tickets")),
            patch.object(pre_push_guard, "_cleanup_stale_tickets"),
            patch.object(pre_push_guard, "_write_ticket", return_value=("f" * 32, Path("/tickets/ticket.json"), (1, 2))),
            patch.object(pre_push_guard, "_remove_ticket") as cleanup,
            patch.object(pre_push_guard.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as push,
            patch.dict(pre_push_guard.os.environ, {}, clear=True),
        ):
            self.assertEqual(
                pre_push_guard.publish(
                    Path("/candidate"),
                    candidate_sha=candidate_sha,
                    expected_base_sha=base_sha,
                    remote_ref="refs/heads/dev",
                ),
                0,
            )
        self.assertEqual(
            push.call_args.args[0],
            [
                "/usr/bin/git", "-C", "/candidate", "-c",
                "core.hooksPath=/common/hooks", "-c",
                "credential.helper=!/usr/bin/gh auth git-credential", "push", "origin",
                f"{candidate_sha}:refs/heads/dev",
            ],
        )
        self.assertNotIn("--force", push.call_args.args[0])
        push_environment = push.call_args.kwargs["env"]
        self.assertEqual(push_environment["PLATFORM_RELEASE_PREPUSH_TICKET"], "f" * 32)
        self.assertEqual(push_environment["GIT_CONFIG_NOSYSTEM"], "1")
        self.assertEqual(push_environment["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(push.call_args.args[0][3:5], ["-c", "core.hooksPath=/common/hooks"])
        cleanup.assert_called_once_with(Path("/tickets/ticket.json"), (1, 2))

        with (
            patch.object(pre_push_guard.os, "geteuid", return_value=0),
            patch.object(pre_push_guard, "_repo_identity", return_value=(Path("/candidate"), Path("/common"), "https://github.com/StrayForest/old_sparky.git")),
            patch.object(pre_push_guard, "_assert_installed_guard", return_value="e" * 40),
            patch.object(pre_push_guard.subprocess, "run") as blocked_push,
        ):
            with self.assertRaisesRegex(
                pre_push_guard.GuardError,
                "installed publication helper is not pinned to the exact candidate SHA",
            ):
                pre_push_guard.publish(
                    Path("/candidate"),
                    candidate_sha=candidate_sha,
                    expected_base_sha=base_sha,
                    remote_ref="refs/heads/dev",
                )
        blocked_push.assert_not_called()

    def test_premerge_manifest_requires_the_exact_trusted_common_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            common_dir = Path(temporary)
            common_dir.chmod(0o755)
            common = common_dir / "oldsparky-release-prepush"
            common.mkdir(mode=0o700)
            hooks = common_dir / "hooks"
            hooks.mkdir(mode=0o755)
            tools = common / "trusted/platform/tools"
            tools.mkdir(parents=True, mode=0o700)
            expected_modes = premerge_release.MANIFEST_FILES
            manifest_files: dict[str, dict[str, object]] = {}
            for relative, mode in expected_modes.items():
                path = hooks / "pre-push" if relative == "pre-push" else common / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = f"reviewed:{relative}".encode("ascii")
                path.write_bytes(payload)
                path.chmod(mode)
                manifest_files[relative] = {
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "mode": mode,
                }
            (common / "trusted").chmod(0o555)
            (common / "trusted/platform").chmod(0o555)
            tools.chmod(0o555)
            manifest = {
                "schema": 1,
                "source_sha": "a" * 40,
                "files": manifest_files,
            }
            manifest_path = common / "manifest.json"
            manifest_path.write_bytes(
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
            )
            manifest_path.chmod(0o600)
            verified = premerge_release.verify_install_manifest(
                common,
                owner=os.geteuid(),
                group=os.getegid(),
            )
            self.assertEqual(verified["source_sha"], "a" * 40)
            hook = hooks / "pre-push"
            hook.chmod(0o644)
            with self.assertRaisesRegex(
                premerge_release.PremergeError,
                "trusted_payload_mode_invalid",
            ):
                premerge_release.verify_install_manifest(
                    common,
                    owner=os.geteuid(),
                    group=os.getegid(),
                )
            hook.chmod(0o755)
            hook.unlink()
            hooks.rmdir()
            hooks.symlink_to(common, target_is_directory=True)
            with self.assertRaisesRegex(
                premerge_release.PremergeError,
                "trusted_hook_directory_invalid",
            ):
                premerge_release.verify_install_manifest(
                    common,
                    owner=os.geteuid(),
                    group=os.getegid(),
                )
            hooks.unlink()
            hooks.mkdir(mode=0o755)
            hook = hooks / "pre-push"
            hook.write_bytes(b"reviewed:pre-push")
            hook.chmod(0o755)
            tampered = common / "trusted/platform/tools/platform_host_tools_candidate.py"
            tools.chmod(0o755)
            tampered.chmod(0o644)
            tampered.write_bytes(b"not the reviewed source")
            tools.chmod(0o555)
            with self.assertRaisesRegex(premerge_release.PremergeError, "trusted_payload_mode_invalid|trusted_payload_digest_invalid"):
                premerge_release.verify_install_manifest(
                    common,
                    owner=os.geteuid(),
                    group=os.getegid(),
                )

    def test_premerge_candidate_loads_only_the_pinned_provenance_in_isolated_process(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            common = Path(temporary) / "oldsparky-release-prepush"
            common.mkdir(mode=0o700)
            tools = common / "trusted/platform/tools"
            tools.mkdir(parents=True, mode=0o700)
            installed_premerge = common / "platform_release_premerge.py"
            installed_premerge.write_bytes(
                (PLATFORM_ROOT / "tools/platform_release_premerge.py").read_bytes()
            )
            installed_premerge.chmod(0o444)
            for name in (
                "platform_host_tools_candidate.py",
                "platform_host_tools_bundle.py",
                "platform_ci_classifier.py",
                "platform_workflow_provenance.py",
            ):
                installed = tools / name
                installed.write_bytes((PLATFORM_ROOT / "tools" / name).read_bytes())
                installed.chmod(0o444)

            isolated_loader = r"""
import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType

helper_path = Path(sys.argv[1])
common_root = Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("installed_premerge", helper_path)
assert spec is not None and spec.loader is not None
helper = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = helper
spec.loader.exec_module(helper)

strict_read_regular = helper._read_regular
def fixture_read_regular(path, *, maximum, owner, group):
    return strict_read_regular(
        path,
        maximum=maximum,
        owner=os.geteuid(),
        group=os.getegid(),
    )

helper._read_regular = fixture_read_regular
expected_path = common_root / "trusted/platform/tools/platform_workflow_provenance.py"
starting_path = sys.path[:]
for _ in range(2):
    candidate, provenance = helper._load_trusted_candidate(common_root)
    assert Path(provenance.__file__).resolve() == expected_path.resolve()
    assert candidate.classifier.parse_run_id.__globals__ is provenance.__dict__
    assert candidate.classifier.validate_security_marker.__globals__ is provenance.__dict__
    assert sys.path == starting_path
    assert "_trusted_release_host_tools_candidate" not in sys.modules
    assert helper.TRUSTED_PROVENANCE_MODULE_NAME not in sys.modules
    assert helper.TRUSTED_PROVENANCE_IMPORT_NAME not in sys.modules

candidate_path = common_root / "trusted/platform/tools/platform_host_tools_candidate.py"
candidate_path.chmod(0o644)
candidate_path.write_bytes(b"not valid Python")
candidate_path.chmod(0o444)
try:
    helper._load_trusted_candidate(common_root)
except helper.PremergeError as exc:
    assert str(exc) == "trusted_security_validator_load_failed"
else:
    raise AssertionError("invalid trusted candidate source was accepted")
assert "_trusted_release_host_tools_candidate" not in sys.modules
assert helper.TRUSTED_PROVENANCE_MODULE_NAME not in sys.modules
assert helper.TRUSTED_PROVENANCE_IMPORT_NAME not in sys.modules

wrong = ModuleType("platform_workflow_provenance")
wrong.__file__ = "/untrusted/platform_workflow_provenance.py"
sys.modules[helper.TRUSTED_PROVENANCE_IMPORT_NAME] = wrong
try:
    helper._load_trusted_candidate(common_root)
except helper.PremergeError as exc:
    assert str(exc) == "trusted_security_validator_load_failed"
else:
    raise AssertionError("conflicting provenance module was accepted")
assert sys.modules[helper.TRUSTED_PROVENANCE_IMPORT_NAME] is wrong
assert helper.TRUSTED_PROVENANCE_MODULE_NAME not in sys.modules
assert "_trusted_release_host_tools_candidate" not in sys.modules
"""
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    isolated_loader,
                    str(installed_premerge),
                    str(common),
                ],
                cwd=temporary,
                capture_output=True,
                check=False,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_premerge_security_status_binds_exact_attempt_to_source_head_e(self) -> None:
        base_sha = "a" * 40
        source_sha = "b" * 40
        merge_sha = "c" * 40
        run_id = 123456
        run_attempt = 2
        context = SimpleNamespace(
            original_base_sha=base_sha,
            original_source_head_sha=source_sha,
            tested_merge_sha=merge_sha,
            run_id=run_id,
            run_attempt=run_attempt,
        )
        run_url = (
            f"{workflow_provenance.GITHUB_SERVER_URL}/"
            f"{workflow_provenance.REPOSITORY_FULL_NAME}/actions/runs/{run_id}"
        )
        attempt_url = f"{run_url}/attempts/{run_attempt}"
        now = premerge_release.datetime.now(premerge_release.timezone.utc)
        current_timestamp = now.isoformat(timespec="seconds").replace("+00:00", "Z")
        stale_timestamp = (
            now - workflow_provenance.STATUS_MAX_AGE - timedelta(seconds=1)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")

        def status_row(target_url: str, timestamp: str) -> dict[str, object]:
            return {
                "id": 987654,
                "context": premerge_release.SECURITY_CONTEXT,
                "state": "success",
                "description": workflow_provenance.SECURITY_SUCCESS_DESCRIPTION,
                "target_url": target_url,
                "created_at": timestamp,
                "updated_at": timestamp,
                "creator": {
                    "login": workflow_provenance.ACTIONS_BOT_LOGIN,
                    "type": workflow_provenance.ACTIONS_BOT_TYPE,
                    "id": workflow_provenance.ACTIONS_BOT_ID,
                },
            }

        source_path = (
            f"repos/{premerge_release.REPOSITORY}/commits/{source_sha}/statuses"
            "?per_page=100&page=1"
        )
        merge_path = (
            f"repos/{premerge_release.REPOSITORY}/commits/{merge_sha}/statuses"
            "?per_page=100&page=1"
        )

        def check_status(
            responses: dict[str, list[dict[str, object]]],
        ) -> tuple[object, list[str]]:
            requests: list[str] = []

            def github_get(path: str, limit: int) -> bytes:
                requests.append(path)
                self.assertEqual(limit, premerge_release.JOB_PAGE_LIMIT)
                return json.dumps(responses.get(path, [])).encode("ascii")

            marker = premerge_release._check_security_status(
                workflow_provenance,
                github_get,
                context=context,
                exact_run={"html_url": run_url},
            )
            return marker, requests

        exact_marker = status_row(attempt_url, current_timestamp)
        previous_merge_marker = status_row(f"{run_url}/attempts/1", current_timestamp)
        marker, requests = check_status(
            {
                source_path: [exact_marker],
                merge_path: [previous_merge_marker],
            }
        )
        self.assertEqual(marker["target_url"], attempt_url)
        self.assertEqual(requests, [source_path])

        for label, rejected in (
            ("stale", status_row(attempt_url, stale_timestamp)),
            ("wrong_attempt", status_row(f"{run_url}/attempts/1", current_timestamp)),
        ):
            with self.subTest(marker=label):
                requests = []

                def github_get(path: str, limit: int) -> bytes:
                    requests.append(path)
                    self.assertEqual(limit, premerge_release.JOB_PAGE_LIMIT)
                    return json.dumps([rejected]).encode("ascii")

                with self.assertRaisesRegex(
                    premerge_release.PremergeError,
                    "security_status_invalid",
                ):
                    premerge_release._check_security_status(
                        workflow_provenance,
                        github_get,
                        context=context,
                        exact_run={"html_url": run_url},
                    )
                self.assertEqual(requests, [source_path])

        requests = []

        def github_get_without_source_marker(path: str, limit: int) -> bytes:
            requests.append(path)
            self.assertEqual(limit, premerge_release.JOB_PAGE_LIMIT)
            return json.dumps(
                [status_row(attempt_url, current_timestamp)] if path == merge_path else []
            ).encode("ascii")

        with self.assertRaisesRegex(
            premerge_release.PremergeError,
            "security_status_invalid",
        ):
            premerge_release._check_security_status(
                workflow_provenance,
                github_get_without_source_marker,
                context=context,
                exact_run={"html_url": run_url},
            )
        self.assertEqual(requests, [source_path])

    def test_premerge_security_run_binds_source_head_e_separately_from_tested_merge_m(self) -> None:
        base_sha = "a" * 40
        source_sha = "b" * 40
        merge_sha = "c" * 40
        head_ref = "feature/release-guard"
        row = {
            "id": 123456,
            "run_attempt": 2,
            "workflow_id": premerge_release.SECURITY_WORKFLOW_ID,
            "path": premerge_release.SECURITY_WORKFLOW_PATH,
            "name": premerge_release.SECURITY_WORKFLOW_NAME,
            "event": "pull_request",
            "head_sha": source_sha,
            "head_branch": head_ref,
            "repository": {"full_name": premerge_release.REPOSITORY},
            "head_repository": {"full_name": premerge_release.REPOSITORY},
            "pull_requests": [
                {
                    "number": 17,
                    "base": {"ref": "dev", "sha": base_sha},
                    "head": {"ref": head_ref, "sha": source_sha},
                }
            ],
        }
        matches = premerge_release._matching_run_rows(
            [row],
            number=17,
            base_sha=base_sha,
            candidate_sha=source_sha,
            head_ref=head_ref,
            workflow_name=premerge_release.SECURITY_WORKFLOW_NAME,
            workflow_path=premerge_release.SECURITY_WORKFLOW_PATH,
            workflow_id=premerge_release.SECURITY_WORKFLOW_ID,
        )
        self.assertEqual(matches, [row])
        self.assertNotEqual(row["head_sha"], merge_sha)
        self.assertNotEqual(row["head_sha"], base_sha)
        workflow = f"repos/{premerge_release.REPOSITORY}/contents/{premerge_release.SECURITY_WORKFLOW_PATH}"
        endpoint = f"{workflow}?ref={merge_sha}"
        with patch.object(premerge_compatibility, "_run_bounded_gh", return_value=b"{}") as request:
            get = premerge_release._github_get_factory(premerge_compatibility)
            self.assertEqual(get(endpoint), b"{}")
            args = request.call_args.args[0]
            self.assertEqual(args[args.index("--method") + 1], "GET")
            self.assertEqual(args[-1], endpoint)
            self.assertEqual(request.call_args.kwargs["limit"], 1024 * 1024)
            for invalid in (
                workflow, f"{workflow}?ref=dev", f"{endpoint}&extra=1",
                endpoint.replace("platform-security.yml", "other.yml"),
            ):
                with self.subTest(path=invalid), self.assertRaises(premerge_release.PremergeError):
                    get(invalid)
            request.assert_called_once()
        changed = {**row, "head_sha": merge_sha}
        with self.assertRaisesRegex(premerge_release.PremergeError, "security_workflow_run_filter_invalid"):
            premerge_release._matching_run_rows(
                [changed],
                number=17,
                base_sha=base_sha,
                candidate_sha=source_sha,
                head_ref=head_ref,
                workflow_name=premerge_release.SECURITY_WORKFLOW_NAME,
                workflow_path=premerge_release.SECURITY_WORKFLOW_PATH,
                workflow_id=premerge_release.SECURITY_WORKFLOW_ID,
            )

    def test_premerge_summary_accepts_canonical_web_only_pr_route_with_e_distinct_from_m(self) -> None:
        base_sha = "a" * 40
        source_sha = "b" * 40
        merge_sha = "c" * 40
        tree_sha = "d" * 40
        classifier = host_tools_candidate.classifier
        manifest = classifier.classify(
            ["platform/apps/platform_web/src/premerge-contract.ts"],
            event="pull_request",
            branch="feature/web-contract",
            target_sha=merge_sha,
            repository_ready=True,
            same_repository_dev_pr=True,
        )
        self.assertEqual(manifest["class"], "web-pr-only")
        context = SimpleNamespace(
            original_source_head_sha=source_sha,
            original_base_sha=base_sha,
            tested_tree_sha=tree_sha,
            tested_parents=(base_sha, source_sha),
            tested_merge_sha=merge_sha,
            original_base_ref="dev",
            repository=premerge_release.REPOSITORY,
            original_base_repository=premerge_release.REPOSITORY,
            original_head_repository=premerge_release.REPOSITORY,
            run_id="123456",
            run_attempt="2",
        )
        expected = set(manifest["expected_gates"])
        summary = {
            "schema": 1,
            "tested_sha": merge_sha,
            "event": "pull_request",
            "route_event": "pull_request",
            "class": manifest["class"],
            "reason": manifest["reason"],
            "deployable": False,
            "fallback": manifest["fallback"],
            "manifest_digest": manifest["digest"],
            "expected_gates": manifest["expected_gates"],
            "gate_results": {
                gate: ("success" if gate in expected else "skipped")
                for gate in classifier.FULL_GATE_IDS
            },
            "conditional_gate_results": {
                "release-runtime": "skipped",
                "release-runtime-real": "skipped",
            },
            "runtime_sensitive": manifest["runtime_sensitive"],
            "requires_release_runtime": False,
            "requires_real_release_runtime": False,
            "missing_or_failed": [],
            "route_errors": [],
            "status_start_result": "skipped",
            "passed": True,
            "source_head_sha": source_sha,
            "base_sha": base_sha,
            "tested_tree_sha": tree_sha,
            "tested_parents": [base_sha, source_sha],
        }
        premerge_release._validate_summary_payload(
            host_tools_candidate,
            summary,
            manifest,
            context,
        )
        self.assertNotEqual(summary["tested_sha"], summary["source_head_sha"])
        bad = {**summary, "tested_sha": source_sha}
        with self.assertRaisesRegex(premerge_release.PremergeError, "security_summary_route_or_gates_invalid"):
            premerge_release._validate_summary_payload(
                host_tools_candidate,
                bad,
                manifest,
                context,
            )

    def test_candidate_summary_accepts_only_canonical_reused_source_security_proof(self) -> None:
        source_sha = "b" * 40
        base_sha = "a" * 40
        merge_sha = "c" * 40
        context = SimpleNamespace(
            run_id="50597541138",
            run_attempt="1",
            tested_merge_sha=merge_sha,
            original_source_head_sha=source_sha,
            original_base_sha=base_sha,
            tested_tree_sha="d" * 40,
            tested_parents=(base_sha, source_sha),
            original_base_ref="dev",
            repository=host_tools_candidate.REPOSITORY,
            original_base_repository=host_tools_candidate.REPOSITORY,
            original_head_repository=host_tools_candidate.REPOSITORY,
        )
        summary: dict[str, object] = {
            "schema": 1,
            "tested_sha": merge_sha,
            "event": "pull_request",
            "route_event": "pull_request",
            "class": "full",
            "reason": "changed files require full validation",
            "deployable": False,
            "fallback": False,
            "manifest_digest": "e" * 64,
            "expected_gates": list(host_tools_candidate.FULL_GATE_IDS),
            "gate_results": {gate: "success" for gate in host_tools_candidate.FULL_GATE_IDS},
            "conditional_gate_results": {
                "release-runtime": "skipped",
                "release-runtime-real": "skipped",
            },
            "runtime_sensitive": False,
            "requires_release_runtime": False,
            "requires_real_release_runtime": False,
            "missing_or_failed": [],
            "route_errors": [],
            "status_start_result": "skipped",
            "passed": True,
            "proof_mode": "standard",
            "proof_run_id": context.run_id,
            "proof_run_attempt": context.run_attempt,
            "baseline_guard_result": "skipped",
            "reused_source_security": {
                "run_id": None,
                "run_attempt": None,
                "validated_by_baseline_guard": False,
                "gates": [],
            },
        }
        manifest = {
            "event": "pull_request",
            "target_sha": merge_sha,
            "deployable": False,
            "expected_gates": list(host_tools_candidate.FULL_GATE_IDS),
            "class": "full",
            "reason": summary["reason"],
            "fallback": False,
            "runtime_sensitive": False,
            "digest": summary["manifest_digest"],
        }
        validators = (
            host_tools_candidate._validate_summary,
            host_tools_candidate._validate_summary_provenance,
        )
        for validator in validators:
            with self.subTest(validator=validator.__name__):
                validator(summary, context)
        premerge_release._validate_summary_payload(
            host_tools_candidate, summary, manifest, context
        )
        historical_proof = copy.deepcopy(summary)
        del historical_proof["reused_source_security"]
        for validator in validators:
            with self.subTest(validator=validator.__name__, shape="historical_standard_pr"):
                validator(historical_proof, context)
        premerge_release._validate_summary_payload(
            host_tools_candidate, historical_proof, manifest, context
        )

        invalid_summaries: list[tuple[str, dict[str, object]]] = []
        for label, key, value in (
            ("nested_run_id", "run_id", "50597541138"),
            ("nested_attempt", "run_attempt", "1"),
            ("nested_guard_not_bool", "validated_by_baseline_guard", 0),
            ("nested_guard_true", "validated_by_baseline_guard", True),
            ("nested_gate", "gates", ["security"]),
            ("nested_gates_type", "gates", None),
        ):
            invalid = copy.deepcopy(summary)
            invalid["reused_source_security"][key] = value
            invalid_summaries.append((label, invalid))
        for label, key, value in (
            ("wrong_run", "proof_run_id", "50597541139"),
            ("run_id_type", "proof_run_id", 50597541138),
            ("wrong_attempt", "proof_run_attempt", "2"),
            ("attempt_type", "proof_run_attempt", True),
            ("wrong_mode", "proof_mode", "reused"),
            ("wrong_guard_result", "baseline_guard_result", "success"),
        ):
            invalid = copy.deepcopy(summary)
            invalid[key] = value
            invalid_summaries.append((label, invalid))
        extra_key = copy.deepcopy(summary)
        extra_key["unrecognized_proof"] = False
        invalid_summaries.append(("top_level_extra", extra_key))
        missing_key = copy.deepcopy(summary)
        del missing_key["reused_source_security"]["gates"]
        invalid_summaries.append(("nested_missing", missing_key))
        extra_nested_key = copy.deepcopy(summary)
        extra_nested_key["reused_source_security"]["source_sha"] = source_sha
        invalid_summaries.append(("nested_extra", extra_nested_key))
        for label, value in (("nested_not_mapping_none", None), ("nested_not_mapping_list", [])):
            invalid = copy.deepcopy(summary)
            invalid["reused_source_security"] = value
            invalid_summaries.append((label, invalid))

        for validator in validators:
            for label, invalid in invalid_summaries:
                with self.subTest(validator=validator.__name__, invalid=label):
                    with self.assertRaises(host_tools_candidate.CandidateError):
                        validator(invalid, context)
        for label, invalid in invalid_summaries:
            with self.subTest(validator="premerge_payload", invalid=label):
                with self.assertRaises(premerge_release.PremergeError):
                    premerge_release._validate_summary_payload(
                        host_tools_candidate, invalid, manifest, context
                    )

        non_pr_context = SimpleNamespace(**vars(context))
        non_pr_context.original_base_ref = "release"
        with self.assertRaises(host_tools_candidate.CandidateError):
            host_tools_candidate._validate_summary(summary, non_pr_context)
        runtime_mismatch = copy.deepcopy(summary)
        runtime_mismatch["runtime_sensitive"] = True
        with self.assertRaises(host_tools_candidate.CandidateError):
            host_tools_candidate._validate_summary(runtime_mismatch, context)

    def test_premerge_merge_is_opt_in_and_rechecks_before_head_bound_put(self) -> None:
        base_sha = "a" * 40
        source_sha = "b" * 40
        tested_merge_sha = "c" * 40
        tested_tree_sha = "d" * 40
        context = SimpleNamespace(
            original_base_sha=base_sha,
            original_source_head_sha=source_sha,
            tested_merge_sha=tested_merge_sha,
            tested_tree_sha=tested_tree_sha,
            original_head_ref="feature/release-guard",
            run_id="123456",
            run_attempt="2",
        )
        context_payload = {"tested_merge": {"sha": tested_merge_sha}}
        evidence = {
            "summary": {"tested_sha": tested_merge_sha},
            "route_class": "full",
            "manifest_digest": "f" * 64,
        }
        marker = {"id": 998877, "state": "success"}
        state = (context_payload, context, evidence, "pending_allowed", marker)
        compatibility = {
            "schema": 1,
            "status": "ready",
            "mode": "pull_request",
            "pull_request_number": 17,
            "candidate_sha": source_sha,
            "expected_base_sha": base_sha,
            "observed_dev_sha": base_sha,
            "mutations_authorized": False,
            "installed_host_tools": {
                "source_sha": "f" * 40,
                "toolset_version": "production-host-tools-v5",
                "manifest_sha256": "1" * 64,
            },
        }
        def probe(**_kwargs: object) -> dict[str, object]:
            return compatibility
        candidate = ModuleType("candidate-test-double")
        provenance = ModuleType("provenance-test-double")
        get = Mock()
        with patch.object(premerge_release, "_capture_current_state", return_value=state) as capture:
            read_only = premerge_release.run_premerge(
                pull_request=17,
                candidate_sha=source_sha,
                compatibility_probe=probe,
                github_get=get,
                candidate=candidate,
                provenance=provenance,
                parse_dev_ref=lambda _raw: base_sha,
            )
        self.assertIs(read_only["github_write_performed"], False)
        self.assertEqual(capture.call_count, 1)
        get.assert_not_called()

        probe = Mock(return_value=compatibility)
        with patch.object(premerge_release, "_capture_current_state", side_effect=AssertionError("merge must refuse before reads")):
            with self.assertRaisesRegex(
                premerge_release.PremergeError,
                "atomic_base_precondition_unavailable",
            ):
                premerge_release.run_premerge(
                    pull_request=17,
                    candidate_sha=source_sha,
                    merge=True,
                    compatibility_probe=probe,
                    github_get=get,
                    candidate=candidate,
                    provenance=provenance,
                    parse_dev_ref=lambda _raw: base_sha,
                )
        probe.assert_not_called()
        get.assert_not_called()

    def test_premerge_merge_aborts_without_put_when_final_context_moves(self) -> None:
        base_sha = "a" * 40
        source_sha = "b" * 40
        with patch.object(premerge_release, "_capture_current_state") as capture:
            with self.assertRaisesRegex(
                premerge_release.PremergeError,
                "atomic_base_precondition_unavailable",
            ):
                premerge_release.run_premerge(
                    pull_request=17,
                    candidate_sha=source_sha,
                    merge=True,
                    compatibility_probe=Mock(),
                    github_get=lambda *_args: b"{}",
                    candidate=ModuleType("candidate-test-double"),
                    provenance=ModuleType("provenance-test-double"),
                    parse_dev_ref=lambda _raw: base_sha,
                )
        self.assertEqual(capture.call_count, 0)

    def test_codex_companion_pending_is_permitted_and_failed_is_not(self) -> None:
        source_sha = "b" * 40
        base_sha = "a" * 40
        row = {
            "path": premerge_release.CODEX_WORKFLOW_PATH,
            "name": premerge_release.CODEX_WORKFLOW_NAME,
            "event": "pull_request",
            "head_sha": source_sha,
            "head_branch": "feature/codex-companion",
            "repository": {"full_name": premerge_release.REPOSITORY},
            "head_repository": {"full_name": premerge_release.REPOSITORY},
            "pull_requests": [{
                "number": 17,
                "base": {"ref": "dev", "sha": base_sha},
                "head": {"ref": "feature/codex-companion", "sha": source_sha},
            }],
            "status": "in_progress",
            "conclusion": None,
        }
        provenance = ModuleType("pagination-test-double")
        provenance.collect_github_api_pages = lambda _fetch, **_kwargs: [row]
        self.assertEqual(
            premerge_release._codex_companion_state(
                provenance,
                lambda *_args: b"{}",
                number=17,
                base_sha=base_sha,
                candidate_sha=source_sha,
                head_ref="feature/codex-companion",
            ),
            "pending_allowed",
        )
        failed = {**row, "status": "completed", "conclusion": "failure"}
        provenance.collect_github_api_pages = lambda _fetch, **_kwargs: [failed]
        with self.assertRaisesRegex(premerge_release.PremergeError, "codex_companion_failed_or_invalid"):
            premerge_release._codex_companion_state(
                provenance,
                lambda *_args: b"{}",
                number=17,
                base_sha=base_sha,
                candidate_sha=source_sha,
                head_ref="feature/codex-companion",
            )

    def test_schema_two_is_closed_across_load_cleanup_and_live_inputs(self) -> None:
        external = validate_external_payload(_external_payload())
        self.assertEqual(external["schema"], "2")
        self.assertEqual(external["target_sha"], RUNNER_SHA)
        self.assertEqual(external["source_binding"]["app_target_sha"], APP_SHA)

        cleanup = validate_cleanup_payload(
            {
                "schema": 2,
                "target_sha": RUNNER_SHA,
                "control_email": "qa.control@example.test",
                "load_run_id": "567890",
                "cleanup_run_id": "678901",
                "source_binding": _binding(),
            }
        )
        self.assertEqual(cleanup["target_sha"], RUNNER_SHA)
        self.assertEqual(cleanup["source_binding"]["app_target_sha"], APP_SHA)

        live = validate_live_payload(
            {
                "schema": 2,
                "base_url": "https://old-sparky.com",
                "provision": "false",
                "marker": "",
                "target_sha": RUNNER_SHA,
                "source_binding": _binding(),
            }
        )
        self.assertEqual(live["target_sha"], RUNNER_SHA)
        self.assertEqual(live["source_binding"]["app_target_sha"], APP_SHA)

        malformed = _external_payload()
        malformed["source_binding"] = {**_binding(), "unexpected": "value"}
        with self.assertRaises(WorkflowInputError):
            validate_external_payload(malformed)
        oversized = _external_payload()
        oversized["source_binding"] = {
            **_binding(),
            "receipt_artifact_name": "x" * 65_536,
        }
        with self.assertRaises(WorkflowInputError):
            validate_external_payload(oversized)

    def test_scheduled_ready_fixture_is_bound_to_exact_read_ramp_shape(self) -> None:
        payload = _external_payload()
        payload.update(
            tournament_count="40",
            users_per_tournament="500",
            fixture_schedule="read-mix-concurrency-ramp-v1",
        )
        validated = validate_external_payload(payload)
        self.assertEqual(
            validated["fixture_schedule"], "read-mix-concurrency-ramp-v1"
        )
        for mutation in (
            {**payload, "tournament_count": "39"},
            {**payload, "users_per_tournament": "499"},
            {**payload, "timeout_diagnostics": "true"},
            {**payload, "fixture_kind": "cpu_diagnostic_only_v1"},
            {**payload, "fixture_schedule": None},
            {**payload, "fixture_schedule": "other-profile"},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_external_payload(mutation)

    def test_never_started_cleanup_proof_is_exact_and_keeps_old_load_sha_separate(self) -> None:
        proof = _never_started_cleanup_proof()
        payload = validate_cleanup_payload(
            {
                "schema": 2,
                "target_sha": RUNNER_SHA,
                "control_email": "qa.control@example.test",
                "load_run_id": "567890",
                "cleanup_run_id": "678901",
                "source_binding": _binding(),
                "never_started_proof": proof,
            }
        )
        self.assertEqual(payload["never_started_proof"], proof)
        self.assertNotEqual(proof["head_sha"], payload["target_sha"])
        self.assertNotEqual(proof["head_sha"], payload["source_binding"]["app_target_sha"])

        invalid_proofs = []
        invalid_proofs.append({**proof, "load_run_id": "123456"})
        invalid_proofs.append({**proof, "workflow_path": ".github/workflows/other.yml"})
        invalid_proofs.append({**proof, "head_sha": "not-a-sha"})
        invalid_proofs.append({**proof, "conclusion": "success"})
        invalid_proofs.append(
            {**proof, "jobs": {**proof["jobs"], "fixture-setup": {"status": "completed", "conclusion": "failure"}}}
        )
        invalid_proofs.append(
            {
                **proof,
                "finalizer_steps": {
                    **proof["finalizer_steps"],
                    "Configure finalizer SSH": "success",
                },
            }
        )
        invalid_proofs.append({**proof, "unexpected": True})
        for invalid in invalid_proofs:
            with self.subTest(proof=invalid):
                with self.assertRaises(WorkflowInputError):
                    validate_cleanup_payload(
                        {
                            "schema": 2,
                            "target_sha": RUNNER_SHA,
                            "control_email": "qa.control@example.test",
                            "load_run_id": "567890",
                            "cleanup_run_id": "678901",
                            "source_binding": _binding(),
                            "never_started_proof": invalid,
                        }
                    )

    def test_cpu_only_fixture_is_explicit_and_fixed_to_qa_minimum(self) -> None:
        payload = _external_payload()
        payload.update(
            confirmation="RUN-PRODUCTION-CPU-DIAGNOSTIC",
            fixture_kind="cpu_diagnostic_only_v1",
            tournament_count="1",
            users_per_tournament="14",
        )
        validated = validate_external_payload(payload)
        self.assertEqual(validated["fixture_kind"], "cpu_diagnostic_only_v1")
        self.assertNotIn("ssr_capacity_concurrency", validated)
        for mutation in (
            {**payload, "tournament_count": "2"},
            {**payload, "users_per_tournament": "500"},
            {**payload, "timeout_diagnostics": "true"},
            {**payload, "fixture_kind": "external_load"},
            {**payload, "fixture_kind": "cpu_diagnostic_only_v1", "confirmation": EXTERNAL_CONFIRMATION},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_external_payload(mutation)

        cpu_payload = _external_payload()
        cpu_payload.update(
            confirmation="RUN-PRODUCTION-CPU-DIAGNOSTIC",
            fixture_kind="cpu_diagnostic_only_v1",
            tournament_count="1", users_per_tournament="14",
        )
        self.assertEqual(
            validate_external_payload(cpu_payload)["fixture_kind"],
            "cpu_diagnostic_only_v1",
        )
        ordinary = _external_payload()
        with self.assertRaises(WorkflowInputError):
            validate_external_payload({**ordinary, "ssr_capacity_concurrency": "16"})

    def test_ssr_capacity_fixture_is_a_separate_fixed_zero_credit_route(self) -> None:
        payload = _external_payload()
        payload.update(
            confirmation="RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
            fixture_kind="ssr_capacity_diagnostic_v1",
            ssr_capacity_concurrency="8",
            tournament_count="1",
            users_per_tournament="14",
        )
        validated = validate_external_payload(payload)
        self.assertEqual(validated["fixture_kind"], "ssr_capacity_diagnostic_v1")
        self.assertEqual(validated["ssr_capacity_concurrency"], "8")
        for concurrency in ("8", "16"):
            self.assertEqual(
                validate_external_payload({**payload, "ssr_capacity_concurrency": concurrency})[
                    "ssr_capacity_concurrency"
                ],
                concurrency,
            )
        for mutation in (
            {**payload, "confirmation": EXTERNAL_CONFIRMATION},
            {**payload, "tournament_count": "2"},
            {**payload, "users_per_tournament": "500"},
            {**payload, "timeout_diagnostics": "true"},
            {**payload, "fixture_kind": "cpu_diagnostic_only_v1"},
            {**payload, "fixture_kind": "external_load"},
            {**payload, "ssr_capacity_concurrency": "4"},
            {**payload, "fixture_kind": "cpu_diagnostic_only_v1", "ssr_capacity_concurrency": "16"},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_external_payload(mutation)

    def test_html_ssr_capacity_is_separately_typed_and_reuses_only_14_fixture_actors(self) -> None:
        payload = _external_payload()
        payload.update(
            confirmation="RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
            fixture_kind="ssr_html_capacity_diagnostic_v1",
            ssr_capacity_workload="authenticated_html_ssr_capacity_v1",
            ssr_capacity_concurrency="8",
            tournament_count="1",
            users_per_tournament="14",
        )
        validated = validate_external_payload(payload)
        self.assertEqual(validated["ssr_capacity_workload"], "authenticated_html_ssr_capacity_v1")
        self.assertEqual(validated["ssr_capacity_concurrency"], "8")
        for concurrency in ("8", "16", "32", "64"):
            self.assertEqual(
                validate_external_payload({**payload, "ssr_capacity_concurrency": concurrency})[
                    "ssr_capacity_concurrency"
                ],
                concurrency,
            )
        for mutation in (
            {**payload, "ssr_capacity_workload": "authenticated_workspace_read_capacity_v1"},
            {**payload, "ssr_capacity_concurrency": "128"},
            {**payload, "tournament_count": "2"},
            {**payload, "users_per_tournament": "15"},
            {**payload, "timeout_diagnostics": "true"},
            {**payload, "fixture_kind": "ssr_capacity_diagnostic_v1"},
            {**payload, "fixture_kind": "external_load"},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_external_payload(mutation)

    def test_composite_html_ssr_capacity_is_fixed_to_c32_and_typed_workload(self) -> None:
        workload = "authenticated_html_ssr_capacity_120s_plus_cpu_profile_20s_v1"
        payload = _external_payload()
        payload.update(
            confirmation="RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
            fixture_kind="ssr_html_capacity_composite_diagnostic_v1",
            ssr_capacity_workload=workload,
            ssr_capacity_concurrency="32",
            tournament_count="1",
            users_per_tournament="14",
        )
        validated = validate_external_payload(payload)
        self.assertEqual(validated["ssr_capacity_workload"], workload)
        self.assertEqual(validated["ssr_capacity_concurrency"], "32")
        for mutation in (
            {**payload, "ssr_capacity_concurrency": "16"},
            {**payload, "ssr_capacity_concurrency": "64"},
            {**payload, "ssr_capacity_workload": "authenticated_html_ssr_capacity_v1"},
            {**payload, "fixture_kind": "ssr_html_capacity_diagnostic_v1"},
            {**payload, "timeout_diagnostics": "true"},
        ):
            with self.subTest(mutation=mutation):
                with self.assertRaises(WorkflowInputError):
                    validate_external_payload(mutation)

    def test_legacy_schema_one_preserves_same_source_shape(self) -> None:
        payload = _external_payload(schema=1)
        payload["target_sha"] = APP_SHA
        result = validate_external_payload(payload)
        self.assertEqual(result["schema"], "1")
        self.assertNotIn("source_binding", result)

    def test_fixed_binding_argument_keeps_runner_and_app_identities_separate(self) -> None:
        payload = validate_external_payload(_external_payload())
        app_sha, baseline, arguments = dispatcher._source_binding_context(payload)
        self.assertEqual(app_sha, APP_SHA)
        self.assertEqual(baseline, _baseline())
        self.assertEqual(arguments[0], "--source-binding-base64")
        encoded = arguments[1]
        decoded = json.loads(base64.b64decode(encoded, validate=True))
        self.assertEqual(decoded, _binding())
        self.assertEqual(payload["target_sha"], RUNNER_SHA)

        without_binding = _external_payload(schema=1)
        app_sha, baseline, arguments = dispatcher._source_binding_context(without_binding)
        self.assertEqual((app_sha, baseline, arguments), (RUNNER_SHA, None, []))

    def test_fixture_uses_fixed_argv_and_appends_only_the_bounded_binding(self) -> None:
        class FakeProcess:
            def __init__(self) -> None:
                self.stdin = io.BytesIO()

        payload = validate_external_payload(_external_payload())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            helper = root / "platform_production_external_fixture_qa.sh"
            helper.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            helper.chmod(0o700)
            process = FakeProcess()
            with (
                patch.object(dispatcher, "ACTIVE_TOOLS_DIR", root),
                patch.object(dispatcher, "EXTERNAL_HELPER", helper),
                patch.object(dispatcher, "SUDO", "/usr/bin/sudo"),
                patch.object(dispatcher.subprocess, "Popen", return_value=process) as popen,
            ):
                self.assertEqual(
                    dispatcher._external_fixture(
                        payload, run_id="567890", run_attempt="3"
                    ), 0
                )
            for fixture_kind in (
                "cpu_diagnostic_only_v1",
                "ssr_capacity_diagnostic_v1",
                "ssr_html_capacity_diagnostic_v1",
                "ssr_html_capacity_composite_diagnostic_v1",
            ):
                typed_payload = {**payload, "fixture_kind": fixture_kind}
                typed_child = FakeProcess()
                with (
                    patch.object(dispatcher, "ACTIVE_TOOLS_DIR", root),
                    patch.object(dispatcher, "EXTERNAL_HELPER", helper),
                    patch.object(dispatcher, "SUDO", "/usr/bin/sudo"),
                    patch.object(
                        dispatcher.subprocess, "Popen", return_value=typed_child,
                    ) as typed_popen,
                ):
                    self.assertEqual(
                        dispatcher._external_fixture(
                            typed_payload, run_id="567890", run_attempt="3"
                        ),
                        0,
                    )
                self.assertEqual(
                    typed_popen.call_args.args[0][-2:],
                    ["--fixture-kind", fixture_kind],
                )
        command = popen.call_args.args[0]
        self.assertEqual(command[:4], ["/usr/bin/sudo", "-n", "--", str(helper)])
        self.assertEqual(
            command[4:12],
            [
                EXTERNAL_CONFIRMATION,
                RUNNER_SHA,
                "2",
                "567890",
                "external-vote",
                "1",
                "14",
                "false",
            ],
        )
        self.assertEqual(command[12], "--source-binding-base64")
        decoded = json.loads(base64.b64decode(command[13], validate=True))
        self.assertEqual(decoded, _binding())
        self.assertEqual(command[14:16], ["--run-attempt", "3"])
        self.assertEqual(command[16], "--input-handoff-sha256")
        self.assertRegex(command[17], r"^[0-9a-f]{64}$")
        self.assertEqual(command[18:], [])
        self.assertNotIn("shell", popen.call_args.kwargs)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

        scheduled_payload = _external_payload()
        scheduled_payload.update(
            tournament_count="40",
            users_per_tournament="500",
            fixture_schedule="read-mix-concurrency-ramp-v1",
        )
        scheduled_payload = validate_external_payload(scheduled_payload)
        with tempfile.TemporaryDirectory() as scheduled_temporary:
            scheduled_root = Path(scheduled_temporary)
            scheduled_helper = scheduled_root / "platform_production_external_fixture_qa.sh"
            scheduled_helper.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
            scheduled_helper.chmod(0o700)
            scheduled_process = FakeProcess()
            with (
                patch.object(dispatcher, "ACTIVE_TOOLS_DIR", scheduled_root),
                patch.object(dispatcher, "EXTERNAL_HELPER", scheduled_helper),
                patch.object(dispatcher, "SUDO", "/usr/bin/sudo"),
                patch.object(
                    dispatcher.subprocess, "Popen", return_value=scheduled_process
                ) as scheduled_popen,
            ):
                self.assertEqual(
                    dispatcher._external_fixture(
                        scheduled_payload, run_id="567890", run_attempt="3"
                    ),
                    0,
                )
            self.assertEqual(
                scheduled_popen.call_args.args[0][-2:],
                ["--fixture-schedule", "read-mix-concurrency-ramp-v1"],
            )

    def test_cleanup_dispatch_keeps_runner_sha_and_forwards_closed_binding(self) -> None:
        payload = validate_cleanup_payload(
            {
                "schema": 2,
                "target_sha": RUNNER_SHA,
                "control_email": "qa.control@example.test",
                "load_run_id": "567890",
                "cleanup_run_id": "567890",
                "source_binding": _binding(),
            }
        )
        with (
            patch.object(dispatcher, "load_stdin_payload", return_value=payload),
            patch.object(dispatcher, "_run_retained_cleanup_sudo", return_value=0) as cleanup,
        ):
            self.assertEqual(
                dispatcher.main(
                    ["external-cleanup", "--run-attempt", "1", "--profile-id", "ready-vote-slo-v2"]
                ),
                0,
            )
        self.assertIsNone(cleanup.call_args.args[0])
        self.assertEqual(cleanup.call_args.kwargs["expected_app_sha"], APP_SHA)
        self.assertEqual(
            cleanup.call_args.kwargs["expected_baseline"],
            _binding()["baseline_identity"],
        )
        arguments = cleanup.call_args.args[1]
        self.assertEqual(
            arguments[:4],
            [
                "DELETE-PRODUCTION-RETAINED-LOAD",
                RUNNER_SHA,
                "567890",
                "567890",
            ],
        )
        self.assertEqual(
            cleanup.call_args.kwargs["diagnostic_binding"],
            {
                "source_sha": RUNNER_SHA,
                "app_sha": APP_SHA,
                "run_id": "567890",
                "load_run_id": "567890",
                "run_attempt": "1",
                "profile": "ready-vote-slo-v2",
            },
        )

    def test_retained_cleanup_dispatch_forwards_exact_never_started_proof(self) -> None:
        proof = _never_started_cleanup_proof()
        payload = validate_cleanup_payload(
            {
                "schema": 2,
                "target_sha": RUNNER_SHA,
                "control_email": "qa.control@example.test",
                "load_run_id": "567890",
                "cleanup_run_id": "678901",
                "source_binding": _binding(),
                "never_started_proof": proof,
            }
        )
        with (
            patch.object(dispatcher, "load_stdin_payload", return_value=payload),
            patch.object(dispatcher, "_run_retained_cleanup_sudo", return_value=0) as cleanup,
        ):
            self.assertEqual(
                dispatcher.main(
                    ["retained-cleanup", "--run-attempt", "2", "--load-run-id", "567890"]
                ),
                0,
            )
        arguments = cleanup.call_args.args[1]
        self.assertEqual(arguments[:4], [
            "DELETE-PRODUCTION-RETAINED-LOAD", RUNNER_SHA, "567890", "678901"
        ])
        self.assertEqual(arguments[4], "--source-binding-base64")
        self.assertEqual(
            json.loads(base64.b64decode(arguments[5], validate=True)), _binding()
        )
        self.assertEqual(cleanup.call_args.kwargs["diagnostic_binding"]["app_sha"], APP_SHA)
        self.assertEqual(arguments[6], "--never-started-proof-base64")
        self.assertEqual(
            json.loads(base64.b64decode(arguments[7], validate=True)), proof
        )

        mismatched_payload = validate_cleanup_payload(
            {
                "schema": 2,
                "target_sha": RUNNER_SHA,
                "control_email": "qa.control@example.test",
                "load_run_id": "567890",
                "cleanup_run_id": "678901",
                "source_binding": _binding(),
            }
        )
        with (
            patch.object(dispatcher, "load_stdin_payload", return_value=mismatched_payload),
            patch.object(dispatcher, "_run_retained_cleanup_sudo") as rejected_cleanup,
        ):
            self.assertEqual(
                dispatcher.main(
                    ["external-cleanup", "--run-attempt", "1", "--profile-id", "ready-vote-slo-v2"]
                ),
                2,
            )
        rejected_cleanup.assert_not_called()

        with (
            patch.object(dispatcher, "load_stdin_payload", return_value=payload),
            patch.object(dispatcher, "_run_retained_cleanup_sudo", return_value=0) as cleanup,
        ):
            self.assertEqual(
                dispatcher.main(
                    ["retained-cleanup", "--run-attempt", "1", "--load-run-id", "567890"]
                ),
                0,
            )
        self.assertEqual(
            cleanup.call_args.kwargs["diagnostic_binding"],
            {
                "source_sha": RUNNER_SHA,
                "app_sha": APP_SHA,
                "run_id": "678901",
                "load_run_id": "567890",
                "run_attempt": "1",
                "profile": "retained-load-cleanup",
            },
        )

    def test_source_binding_context_rejects_changed_or_malformed_tuple(self) -> None:
        payload = _external_payload()
        payload["source_binding"] = copy.deepcopy(_binding())
        payload["source_binding"]["baseline_identity"]["current_link_ino"] = True
        with self.assertRaises(ValueError):
            dispatcher._source_binding_context(payload)

        payload = _external_payload()
        payload["source_binding"]["runner_sha"] = "c" * 40
        with self.assertRaises(ValueError):
            dispatcher._source_binding_context(payload)

    def test_finalize_and_export_cleanup_pin_the_app_sha_and_exact_tuple(self) -> None:
        payload = validate_external_payload(_external_payload())
        payload["run_id"] = "567890"
        with (
            patch.object(dispatcher, "_current_pin_matches_host_generation", return_value=True) as pin,
            patch.object(dispatcher, "_run_retained_export_executor", return_value=0) as executor,
        ):
            self.assertEqual(dispatcher._touch_complete(payload), 0)
        pin.assert_called_once_with(
            target_sha=APP_SHA,
            expected_baseline_identity=_baseline(),
        )
        executor.assert_called_once_with(
            "touch-complete", {"schema": 1, "load_run_id": "567890"}
        )

        with (
            patch.object(dispatcher, "_current_pin_matches_host_generation", return_value=True) as pin,
            patch.object(dispatcher, "_run_retained_export_executor", return_value=0) as executor,
        ):
            self.assertEqual(
                dispatcher._remove_exports(
                    load_run_id="567890",
                    cleanup_run_id="678901",
                    target_sha=APP_SHA,
                    expected_baseline_identity=_baseline(),
                ),
                0,
            )
        pin.assert_called_once_with(
            target_sha=APP_SHA,
            expected_baseline_identity=_baseline(),
        )
        executor.assert_called_once_with(
            "remove",
            {"schema": 1, "load_run_id": "567890", "cleanup_run_id": "678901"},
        )


if __name__ == "__main__":
    unittest.main()
