from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import base64
from io import BytesIO, StringIO, TextIOWrapper
import json
import hashlib
import io
import os
from pathlib import Path
import pwd
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.request
import zipfile

from tools import platform_workflow_input_guard, platform_workflow_remote_dispatch
from tools import platform_live_user_qa_dispatch
from tools import platform_live_qa_guard
from tests.test_platform_candidate_acceptance_receipt import (
    _baseline_compatibility_receipt,
    _gate_envelope,
)
from tools.platform_workflow_input_guard import (
    WorkflowInputError,
    validate_confirmation,
    validate_control_email,
    validate_deployment_payload,
    validate_external_payload,
    validate_live_payload,
    validate_host_tools_payload,
    validate_bounded_integer,
    validate_run_id,
    validate_target_sha,
    validate_utc_timestamp,
)


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLATFORM_ROOT.parent
TOOLS_ROOT = PLATFORM_ROOT / "tools"
APPARMOR_PROFILE = PLATFORM_ROOT / "deploy/apparmor/oldsparky-liveqa-chromium"
LIVE_USER_JOURNEY = (
    PLATFORM_ROOT / "apps/platform_web/tests/smoke/live-user-journey.spec.ts"
)
SANDBOX_ASSERTION = (
    PLATFORM_ROOT / "apps/platform_web/tests/support/live-qa-sandbox.ts"
)
WRAPPERS = (
    TOOLS_ROOT / "platform_install_live_qa_user.sh",
    TOOLS_ROOT / "platform_live_browser_qa.sh",
    TOOLS_ROOT / "platform_live_user_qa.sh",
    TOOLS_ROOT / "platform_provision_live_csp_qa.sh",
    TOOLS_ROOT / "platform_manual_live_auth_qa.sh",
)
SUPERVISORS = WRAPPERS[1:]
BROWSER_WRAPPERS = WRAPPERS[1:3]


def _profile_rejections(capture_reason: str = "complete") -> dict[str, object]:
    return {
        "capture_reason": capture_reason,
        "service_counts": {
            service: {reason: 0 for reason in platform_workflow_remote_dispatch.CPU_PROFILE_REJECTION_CODES}
            for service in ("api", "web", "unattributed")
        },
    }


class LiveQaWrapperContractTests(unittest.TestCase):
    def test_private_image_inventory_evidence_is_closed_and_bounded(self) -> None:
        complete_route = {
            "schema": 1,
            "route": "home",
            "image_count": 3,
            "missing_current_src_count": 0,
            "unloaded_count": 0,
            "complete": True,
            "counts_truncated": False,
        }
        incomplete_stability_route = {
            "schema": 1,
            "route": "patch",
            "image_count": 2,
            "missing_current_src_count": 0,
            "unloaded_count": 0,
            "complete": False,
            "counts_truncated": False,
        }
        captured = {
            "image_inventory_state": "captured",
            "image_inventory": {
                "schema": 1,
                "routes": [complete_route, incomplete_stability_route],
            },
        }
        platform_live_qa_guard._validate_image_inventory_evidence(captured)
        platform_live_qa_guard._validate_image_inventory_evidence({
            "image_inventory_state": "unavailable",
            "image_inventory": None,
        })

        incomplete_image = {
            "ordinal": 2,
            "generation": 1,
            "src_present": True,
            "srcset_present": False,
            "complete": False,
            "natural_width_positive": False,
            "current_src_present": True,
            "loading": "lazy",
            "viewport_state": "intersecting",
            "scroll_attempted": True,
            "request_state": "not_observed",
            "response_received": False,
            "response_status_class": "none",
            "request_finished": False,
            "request_failed": False,
            "request_failure_class": "none",
            "csp_state": "not_observed",
            "csp_image_block_count": 0,
            "terminal_duration_bucket": "not_observed",
        }
        diagnostic_route = {
            "schema": 2,
            "route": "home",
            "image_count": 10,
            "missing_current_src_count": 0,
            "unloaded_count": 7,
            "complete": False,
            "counts_truncated": False,
            "image_entries_truncated": True,
            "coverage": {
                "network_state": "captured",
                "csp_state": "captured",
                "unmatched_csp_count": 0,
                "csp_events_truncated": False,
            },
            "images": [incomplete_image],
        }
        diagnostic = {
            "image_inventory_state": "captured",
            "image_inventory": {"schema": 2, "routes": [diagnostic_route]},
        }
        platform_live_qa_guard._validate_image_inventory_evidence(diagnostic)
        response_then_failure = json.loads(json.dumps(diagnostic))
        response_then_failure["image_inventory"]["routes"][0]["images"][0].update({
            "request_state": "request_failed",
            "response_received": True,
            "response_status_class": "2xx",
            "request_failed": True,
            "request_failure_class": "connection",
            "terminal_duration_bucket": "<1s",
        })
        platform_live_qa_guard._validate_image_inventory_evidence(response_then_failure)
        response_pending = json.loads(json.dumps(diagnostic))
        response_pending["image_inventory"]["routes"][0]["images"][0].update({
            "request_state": "response_received",
            "response_received": True,
            "response_status_class": "2xx",
            "terminal_duration_bucket": ">=5s",
        })
        platform_live_qa_guard._validate_image_inventory_evidence(response_pending)
        matched_csp = json.loads(json.dumps(diagnostic))
        matched_csp["image_inventory"]["routes"][0]["coverage"]["unmatched_csp_count"] = 1
        matched_csp["image_inventory"]["routes"][0]["images"][0].update({
            "csp_state": "matched",
            "csp_image_block_count": 1,
        })
        platform_live_qa_guard._validate_image_inventory_evidence(matched_csp)
        ambiguous_join = json.loads(json.dumps(diagnostic))
        ambiguous_join["image_inventory"]["routes"][0]["images"][0].update({
            "request_state": "ambiguous",
            "response_received": None,
            "response_status_class": "ambiguous",
            "request_finished": None,
            "request_failed": None,
            "request_failure_class": "ambiguous",
            "terminal_duration_bucket": "ambiguous",
            "csp_state": "ambiguous",
        })
        platform_live_qa_guard._validate_image_inventory_evidence(ambiguous_join)
        max_detail = json.loads(json.dumps(diagnostic))
        max_route = max_detail["image_inventory"]["routes"][0]
        max_route["image_count"] = 20
        max_route["unloaded_count"] = 7
        max_route["images"] = [
            dict(incomplete_image, ordinal=ordinal)
            for ordinal in range(1, platform_live_qa_guard.LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_ENTRIES + 1)
        ]
        platform_live_qa_guard._validate_image_inventory_evidence(max_detail)

        request_failure = {
            "browser_request_failure_state": "captured",
            "browser_request_failures": {
                "failure_phase": "hook",
                "truncated": False,
                "events": [{
                    "ordinal": 1,
                    "resource_type": "fetch",
                    "route_scope": "home",
                    "navigation_relation": "changed",
                    "failure_class": "other",
                    "duration_bucket": "<1s",
                }],
            },
        }
        platform_live_qa_guard._validate_browser_request_failure_evidence(request_failure)
        platform_live_qa_guard._validate_browser_request_failure_evidence({
            "browser_request_failure_state": "unavailable",
            "browser_request_failures": None,
        })
        max_request_failures = json.loads(json.dumps(request_failure))
        max_request_failures["browser_request_failure_state"] = "truncated"
        max_request_failures["browser_request_failures"]["truncated"] = True
        max_request_failures["browser_request_failures"]["events"] = [
            {
                "ordinal": ordinal,
                "resource_type": "stylesheet",
                "route_scope": "tournaments",
                "navigation_relation": "same",
                "failure_class": "cancelled",
                "duration_bucket": ">=5s",
            }
            for ordinal in range(1, platform_live_qa_guard.LIVE_BROWSER_REQUEST_FAILURE_MAX_ENTRIES + 1)
        ]
        platform_live_qa_guard._validate_browser_request_failure_evidence(max_request_failures)

        invalid_request_failures = []
        unknown_request_field = json.loads(json.dumps(request_failure))
        unknown_request_field["browser_request_failures"]["private_host"] = "private.example"
        invalid_request_failures.append(unknown_request_field)
        invalid_request_event = json.loads(json.dumps(request_failure))
        invalid_request_event["browser_request_failures"]["events"][0]["url"] = (
            "https://private.example/image.webp"
        )
        invalid_request_failures.append(invalid_request_event)
        invalid_request_phase = json.loads(json.dumps(request_failure))
        invalid_request_phase["browser_request_failures"]["failure_phase"] = "private stack text"
        invalid_request_failures.append(invalid_request_phase)
        invalid_navigation_relation = json.loads(json.dumps(request_failure))
        invalid_navigation_relation["browser_request_failures"]["events"][0][
            "navigation_relation"
        ] = "private navigation url"
        invalid_request_failures.append(invalid_navigation_relation)
        invalid_request_ordinal = json.loads(json.dumps(request_failure))
        invalid_request_ordinal["browser_request_failures"]["events"][0]["ordinal"] = 2
        invalid_request_failures.append(invalid_request_ordinal)
        request_over_cap = json.loads(json.dumps(request_failure))
        request_over_cap["browser_request_failures"]["events"] = [
            {
                "ordinal": ordinal,
                "resource_type": "fetch",
                "route_scope": "home",
                "navigation_relation": "same",
                "failure_class": "other",
                "duration_bucket": "<1s",
            }
            for ordinal in range(1, platform_live_qa_guard.LIVE_BROWSER_REQUEST_FAILURE_MAX_ENTRIES + 2)
        ]
        invalid_request_failures.append(request_over_cap)
        for record in invalid_request_failures:
            with self.subTest(request_failure_record=record):
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_browser_request_failure_evidence(record)

        invalid_records = []
        duplicate_route = json.loads(json.dumps(captured))
        duplicate_route["image_inventory"]["routes"].append(
            dict(complete_route)
        )
        invalid_records.append(duplicate_route)
        unknown_route = json.loads(json.dumps(captured))
        unknown_route["image_inventory"]["routes"][0]["route"] = "private-path"
        invalid_records.append(unknown_route)
        boolean_count = json.loads(json.dumps(captured))
        boolean_count["image_inventory"]["routes"][0]["image_count"] = True
        invalid_records.append(boolean_count)
        count_exceeds_total = json.loads(json.dumps(captured))
        count_exceeds_total["image_inventory"]["routes"][0]["unloaded_count"] = 4
        invalid_records.append(count_exceeds_total)
        inconsistent_truncation = json.loads(json.dumps(captured))
        inconsistent_truncation["image_inventory"]["routes"][0]["counts_truncated"] = True
        invalid_records.append(inconsistent_truncation)
        complete_without_images = json.loads(json.dumps(captured))
        complete_without_images["image_inventory"]["routes"][0].update(
            image_count=0,
        )
        invalid_records.append(complete_without_images)
        unavailable_with_counts = {
            "image_inventory_state": "unavailable",
            "image_inventory": {"schema": 1, "routes": []},
        }
        invalid_records.append(unavailable_with_counts)
        partial_pair = {"image_inventory_state": "captured"}
        invalid_records.append(partial_pair)
        unknown_key = json.loads(json.dumps(captured))
        unknown_key["image_inventory"]["routes"][0]["source"] = "must-not-serialize"
        invalid_records.append(unknown_key)
        raw_image_source = json.loads(json.dumps(diagnostic))
        raw_image_source["image_inventory"]["routes"][0]["images"][0]["source"] = "https://private.example/image.webp"
        invalid_records.append(raw_image_source)
        invalid_lifecycle = json.loads(json.dumps(diagnostic))
        invalid_lifecycle["image_inventory"]["routes"][0]["images"][0].update({
            "request_state": "pending",
            "response_received": True,
            "response_status_class": "2xx",
            "terminal_duration_bucket": "not_observed",
        })
        invalid_records.append(invalid_lifecycle)
        invalid_ambiguous = json.loads(json.dumps(diagnostic))
        invalid_ambiguous["image_inventory"]["routes"][0]["images"][0].update({
            "request_state": "ambiguous",
            "response_received": False,
            "response_status_class": "none",
            "request_finished": False,
            "request_failed": False,
            "request_failure_class": "none",
            "terminal_duration_bucket": "ambiguous",
        })
        invalid_records.append(invalid_ambiguous)
        invalid_image_cap = json.loads(json.dumps(diagnostic))
        invalid_image_cap["image_inventory"]["routes"][0]["image_entries_truncated"] = False
        invalid_image_cap["image_inventory"]["routes"][0]["images"] = [
            dict(incomplete_image, ordinal=ordinal)
            for ordinal in range(1, platform_live_qa_guard.LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_ENTRIES + 2)
        ]
        invalid_records.append(invalid_image_cap)
        inconsistent_csp_count = json.loads(json.dumps(diagnostic))
        inconsistent_csp_count["image_inventory"]["routes"][0]["images"][0].update({
            "csp_state": "matched",
            "csp_image_block_count": 0,
        })
        invalid_records.append(inconsistent_csp_count)
        over_csp_cap = json.loads(json.dumps(diagnostic))
        over_csp_cap["image_inventory"]["routes"][0]["coverage"]["unmatched_csp_count"] = (
            platform_live_qa_guard.LIVE_BROWSER_IMAGE_DIAGNOSTIC_MAX_EVENTS + 1
        )
        invalid_records.append(over_csp_cap)

        for record in invalid_records:
            with self.subTest(record=record):
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_image_inventory_evidence(record)

    def test_public_browser_counts_are_closed_owner_bound_and_partitioned(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        marker_sha = "c" * 64
        uid = os.getuid()
        gid = os.getgid()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o711)
            gate = root / "public-live-qa.a1b2c3d4"
            gate.mkdir(mode=0o700)
            results = gate / "test-results"
            results.mkdir(mode=0o700)
            count_path = results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE
            payload = {
                "schema": 1,
                "source_sha": source_sha,
                "app_sha": app_sha,
                "marker_sha256": marker_sha,
                "run_status": "failed",
                "logical_total": 4,
                "logical_pass": 1,
                "logical_fail": 1,
                "logical_expected_fail": 1,
                "logical_flaky": 0,
                "logical_skip": 1,
                "logical_interrupted": 0,
                "attempt_total": 4,
                "attempt_pass": 1,
                "attempt_fail": 2,
                "attempt_skip": 1,
                "attempt_interrupted": 0,
                "attempt_timedout": 0,
            }
            count_path.write_text(json.dumps(payload) + "\n", encoding="ascii")
            count_path.chmod(0o600)
            with patch.object(platform_live_qa_guard, "RUN_GATE_ROOT", root), \
                patch.object(platform_live_qa_guard, "liveqa_identity", return_value=(uid, gid)):
                line = platform_live_qa_guard.public_browser_counts_line(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                self.assertIn("LIVE_BROWSER_COUNTS schema=1 run_status=failed", line)
                self.assertIn("logical_expected_fail=1", line)
                self.assertTrue(line.endswith(f"marker_sha256={marker_sha}\n"))
                gate.rename(root / "live-user-qa.Abc123")
                gate = root / "live-user-qa.Abc123"
                count_path = gate / "test-results" / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE
                self.assertEqual(
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    ),
                    line,
                )
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "binding"):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha="d" * 40,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    )

                payload["logical_total"] = 3
                count_path.write_text(json.dumps(payload) + "\n", encoding="ascii")
                count_path.chmod(0o600)
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "partitions"):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    )

                count_path.unlink()
                count_path.symlink_to(results / "missing")
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "unavailable"):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    )

    def test_confirmed_public_failure_cleanup_requires_terminal_bound_evidence(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        marker_sha = "c" * 64
        count_values = {
            "logical_total": 4,
            "logical_pass": 1,
            "logical_fail": 1,
            "logical_expected_fail": 0,
            "logical_flaky": 0,
            "logical_skip": 2,
            "logical_interrupted": 0,
            "attempt_total": 4,
            "attempt_pass": 1,
            "attempt_fail": 1,
            "attempt_skip": 2,
            "attempt_interrupted": 0,
            "attempt_timedout": 0,
        }

        def counts_line(status: str, values: dict[str, int] | None = None) -> str:
            counts = count_values if values is None else values
            return (
                f"LIVE_BROWSER_COUNTS schema=1 run_status={status} "
                + " ".join(
                    f"{field}={counts[field]}"
                    for field in platform_live_qa_guard.LIVE_BROWSER_COUNT_FIELDS
                )
                + f" source_sha={source_sha} app_sha={app_sha} marker_sha256={marker_sha}"
            )

        cases = (
            (counts_line("failed"), "failure_report_published", "1", "complete", True),
            (
                counts_line(
                    "passed",
                    {
                        **count_values,
                        "logical_fail": 0,
                        "logical_expected_fail": 1,
                        "attempt_fail": 1,
                    },
                ),
                "failure_report_published",
                "0",
                "complete",
                True,
            ),
            (
                counts_line(
                    "timedout",
                    {
                        **count_values,
                        "logical_pass": 4,
                        "logical_fail": 0,
                        "logical_skip": 0,
                        "attempt_total": 6,
                        "attempt_pass": 5,
                        "attempt_fail": 0,
                        "attempt_skip": 0,
                        "attempt_timedout": 1,
                    },
                ),
                "failure_report_unavailable",
                "0",
                "complete",
                True,
            ),
            (counts_line("interrupted"), "failure_report_published", "1", "complete", False),
            (
                counts_line(
                    "passed",
                    {
                        **count_values,
                        "logical_pass": 2,
                        "logical_fail": 0,
                        "logical_skip": 2,
                        "attempt_pass": 2,
                        "attempt_fail": 0,
                        "attempt_skip": 2,
                    },
                ),
                "failure_report_published",
                "0",
                "complete",
                False,
            ),
            (
                counts_line("failed", {**count_values, "logical_interrupted": 1, "logical_pass": 0}),
                "failure_report_published",
                "1",
                "complete",
                False,
            ),
            (
                counts_line(
                    "failed",
                    {
                        **count_values,
                        "logical_fail": 0,
                        "logical_pass": 2,
                        "logical_skip": 2,
                        "attempt_fail": 0,
                        "attempt_pass": 2,
                        "attempt_skip": 2,
                    },
                ),
                "failure_report_published",
                "1",
                "complete",
                False,
            ),
            (
                counts_line(
                    "failed",
                    {
                        **count_values,
                        "attempt_pass": 2,
                        "attempt_fail": 0,
                    },
                ),
                "failure_report_published",
                "1",
                "complete",
                False,
            ),
            (counts_line("failed"), "child_timeout", "124", "complete", False),
            (counts_line("failed"), "failure_report_published", "1", "failed", False),
        )
        for count_line_value, kind, child_exit, teardown, expected in cases:
            with self.subTest(kind=kind, child_exit=child_exit, teardown=teardown):
                check = platform_live_qa_guard._validate_confirmed_public_failure_counts
                if expected:
                    check(
                        count_line_value,
                        kind,
                        child_exit,
                        f"LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status={teardown}",
                        expected_source_sha=source_sha,
                        expected_app_sha=app_sha,
                        expected_marker_sha256=marker_sha,
                    )
                else:
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        check(
                            count_line_value,
                            kind,
                            child_exit,
                            f"LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status={teardown}",
                            expected_source_sha=source_sha,
                            expected_app_sha=app_sha,
                            expected_marker_sha256=marker_sha,
                        )

        with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "binding"):
            platform_live_qa_guard._validate_confirmed_public_failure_counts(
                counts_line("failed").replace(source_sha, "d" * 40),
                "failure_report_published",
                "1",
                "LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                expected_source_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )

    def test_confirmed_public_failure_state_uses_existing_exact_cleanup_inventory(self) -> None:
        marker = "liveqa-public-owned-123456"
        marker_sha = hashlib.sha256(marker.encode("ascii")).hexdigest()
        source_sha = "a" * 40
        app_sha = "b" * 40
        bundle = Path("/root/.oldsparky/liveqa/csp-live-qa.json")
        platform_root = Path(f"/root/.oldsparky/liveqa/releases/{app_sha}/platform")
        fingerprint = "d" * 64
        roster_ids = tuple(f"{index:08d}-0000-4000-8000-{index:012d}" for index in range(1, 14))
        count_line = (
            "LIVE_BROWSER_COUNTS schema=1 run_status=failed logical_total=1 "
            "logical_pass=0 logical_fail=1 logical_expected_fail=0 logical_flaky=0 "
            "logical_skip=0 logical_interrupted=0 attempt_total=1 attempt_pass=0 "
            "attempt_fail=1 attempt_skip=0 attempt_interrupted=0 attempt_timedout=0 "
            f"source_sha={source_sha} app_sha={app_sha} marker_sha256={marker_sha}"
        )
        with patch.dict(
            os.environ,
            {
                "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                "PLATFORM_LIVE_QA_MARKER_SHA256": marker_sha,
            },
            clear=False,
        ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
            patch.object(platform_live_qa_guard, "assert_bundle_lock") as assert_lock, \
            patch.object(
                platform_live_qa_guard,
                "_public_failure_roster_fingerprint",
                return_value=fingerprint,
            ), patch.object(
                platform_live_qa_guard,
                "assert_no_recovery_state",
            ) as assert_no_state, patch.object(
                platform_live_qa_guard,
                "assert_liveqa_idle",
            ) as assert_idle, patch.object(
                platform_live_qa_guard,
                "_bundle_roster_ids",
                return_value=(marker, roster_ids),
            ), patch.object(
                platform_live_qa_guard,
                "_publish_root_state",
                return_value=Path("/root/.oldsparky/liveqa/live-user-qa.Abc123"),
            ) as publish_state:
            state = platform_live_qa_guard.prepare_confirmed_public_failure_cleanup_state(
                bundle,
                platform_root=platform_root,
                target_sha=app_sha,
                source_sha=source_sha,
                marker=marker,
                expected_roster_fingerprint=fingerprint,
                count_line=count_line,
                diagnostic_kind="failure_report_published",
                diagnostic_child_exit="1",
                teardown_line="LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                lock_fd=7,
            )
        self.assertEqual(state, Path("/root/.oldsparky/liveqa/live-user-qa.Abc123"))
        assert_lock.assert_called_once_with(bundle, 7)
        assert_no_state.assert_called_once_with(bundle, include_manual=True)
        assert_idle.assert_called_once_with()
        publish_state.assert_called_once_with(
            bundle,
            marker=marker,
            roster_ids=roster_ids,
            public_failure_cleanup_recovery=True,
        )

        with patch.dict(
            os.environ,
            {
                "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                "PLATFORM_LIVE_QA_MARKER_SHA256": marker_sha,
            },
            clear=False,
        ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
            patch.object(platform_live_qa_guard, "assert_bundle_lock"), \
            patch.object(
                platform_live_qa_guard,
                "_public_failure_roster_fingerprint",
                return_value=fingerprint,
            ), patch.object(platform_live_qa_guard, "assert_no_recovery_state"), \
            patch.object(
                platform_live_qa_guard,
                "assert_liveqa_idle",
                side_effect=platform_live_qa_guard.GuardError("active QA"),
            ), patch.object(platform_live_qa_guard, "_bundle_roster_ids") as read_roster, \
            patch.object(platform_live_qa_guard, "_publish_root_state") as publish_state:
            with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "active QA"):
                platform_live_qa_guard.prepare_confirmed_public_failure_cleanup_state(
                    bundle,
                    platform_root=platform_root,
                    target_sha=app_sha,
                    source_sha=source_sha,
                    marker=marker,
                    expected_roster_fingerprint=fingerprint,
                    count_line=count_line,
                    diagnostic_kind="failure_report_published",
                    diagnostic_child_exit="1",
                    teardown_line="LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                    lock_fd=7,
                )
        read_roster.assert_not_called()
        publish_state.assert_not_called()

        with tempfile.TemporaryDirectory(prefix="liveqa-public-finalizer-") as directory:
            bundle = Path(directory) / "csp-live-qa.json"
            output = StringIO()
            with patch.dict(
                os.environ,
                {
                    "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                    "PLATFORM_LIVE_QA_MARKER_SHA256": marker_sha,
                },
                clear=False,
            ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
                patch.object(platform_live_qa_guard, "assert_bundle_lock"), \
                patch.object(
                    platform_live_qa_guard,
                    "_public_failure_roster_fingerprint",
                    return_value=fingerprint,
                ), patch.object(platform_live_qa_guard, "assert_no_recovery_state"), \
                patch.object(platform_live_qa_guard, "assert_liveqa_idle"), \
                patch.object(
                    platform_live_qa_guard,
                    "_bundle_roster_ids",
                    return_value=(marker, roster_ids),
                ), patch.object(
                    platform_live_qa_guard,
                    "validate_root_state",
                    side_effect=platform_live_qa_guard.GuardError("post-publication rejection"),
                ), redirect_stdout(output):
                with self.assertRaisesRegex(
                    platform_live_qa_guard.GuardError,
                    "post-publication rejection",
                ):
                    platform_live_qa_guard.prepare_confirmed_public_failure_cleanup_state(
                        bundle,
                        platform_root=platform_root,
                        target_sha=app_sha,
                        source_sha=source_sha,
                        marker=marker,
                        expected_roster_fingerprint=fingerprint,
                        count_line=count_line,
                        diagnostic_kind="failure_report_published",
                        diagnostic_child_exit="1",
                        teardown_line="LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                        lock_fd=7,
                    )
            state_name = output.getvalue().strip().rsplit("state=", 1)[-1]
            self.assertRegex(state_name, r"^live-user-qa\.[A-Za-z0-9]{6}$")
            self.assertTrue((bundle.parent / state_name / "inventory.json").is_file())

    def test_retained_public_failure_recovery_state_keeps_launch_and_bundle_markers_distinct(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        bundle_marker = "liveqa-retained-owned-123456"
        empty_marker_sha = hashlib.sha256(b"").hexdigest()
        helper = Path("/root/.oldsparky/liveqa/platform_live_qa_mailbox_helper.py")
        bundle = Path("/root/.oldsparky/liveqa/csp-live-qa.json")
        platform_root = Path(f"/root/.oldsparky/liveqa/releases/{app_sha}/platform")
        roster_ids = tuple(
            f"{index:08d}-0000-4000-8000-{index:012d}"
            for index in range(1, 14)
        )
        fingerprint = hashlib.sha256(
            "\n".join((source_sha, app_sha, bundle_marker, str(helper), *roster_ids)).encode("ascii")
        ).hexdigest()

        def counts_line(status: str = "failed", *, marker_sha: str = empty_marker_sha) -> str:
            values = {
                "logical_total": 1,
                "logical_pass": 0,
                "logical_fail": 1,
                "logical_expected_fail": 0,
                "logical_flaky": 0,
                "logical_skip": 0,
                "logical_interrupted": 0,
                "attempt_total": 1,
                "attempt_pass": 0,
                "attempt_fail": 1,
                "attempt_skip": 0,
                "attempt_interrupted": 0,
                "attempt_timedout": 0,
            }
            return (
                f"LIVE_BROWSER_COUNTS schema=1 run_status={status} "
                + " ".join(
                    f"{field}={values[field]}"
                    for field in platform_live_qa_guard.LIVE_BROWSER_COUNT_FIELDS
                )
                + f" source_sha={source_sha} app_sha={app_sha} marker_sha256={marker_sha}"
            )

        with patch.dict(
            os.environ,
            {
                "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                "PLATFORM_LIVE_QA_MARKER_SHA256": empty_marker_sha,
            },
            clear=False,
        ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
            patch.object(platform_live_qa_guard, "assert_bundle_lock") as assert_lock, \
            patch.object(platform_live_qa_guard, "assert_no_recovery_state") as assert_no_state, \
            patch.object(platform_live_qa_guard, "assert_liveqa_idle") as assert_idle, \
            patch.object(
                platform_live_qa_guard,
                "_active_live_qa_bundle_roster",
                return_value=(bundle_marker, helper, roster_ids),
            ) as read_roster, patch.object(
                platform_live_qa_guard,
                "_publish_root_state",
                return_value=Path("/root/.oldsparky/liveqa/live-user-qa.Abc123"),
            ) as publish_state:
            state = platform_live_qa_guard.prepare_confirmed_retained_public_failure_recovery_state(
                bundle,
                platform_root=platform_root,
                target_sha=app_sha,
                source_sha=source_sha,
                expected_roster_fingerprint=fingerprint,
                count_line=counts_line(),
                diagnostic_kind="failure_report_published",
                diagnostic_child_exit="1",
                teardown_line="LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                lock_fd=7,
            )
        self.assertEqual(state.name, "live-user-qa.Abc123")
        assert_lock.assert_called_once_with(bundle, 7)
        assert_no_state.assert_called_once_with(bundle, include_manual=True)
        assert_idle.assert_called_once_with()
        read_roster.assert_called_once_with(
            bundle,
            platform_root=platform_root,
            target_sha=app_sha,
            enforce_stale_age=False,
        )
        publish_state.assert_called_once_with(
            bundle,
            marker=bundle_marker,
            roster_ids=roster_ids,
            public_failure_cleanup_recovery=True,
        )

        for count_line, diagnostic, child_exit, teardown, expected in (
            (
                counts_line(marker_sha=hashlib.sha256(bundle_marker.encode("ascii")).hexdigest()),
                "failure_report_published",
                "1",
                "complete",
                "binding",
            ),
            (counts_line("interrupted"), "failure_report_published", "1", "complete", "partitions"),
            (counts_line(), "child_timeout", "124", "complete", "diagnostic"),
            (counts_line(), "failure_report_published", "1", "failed", "teardown"),
        ):
            with self.subTest(expected=expected), patch.dict(
                os.environ,
                {
                    "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                    "PLATFORM_LIVE_QA_MARKER_SHA256": empty_marker_sha,
                },
                clear=False,
            ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
                patch.object(platform_live_qa_guard, "assert_bundle_lock"), \
                patch.object(platform_live_qa_guard, "assert_no_recovery_state"), \
                patch.object(platform_live_qa_guard, "assert_liveqa_idle"), \
                patch.object(
                    platform_live_qa_guard,
                    "_active_live_qa_bundle_roster",
                    return_value=(bundle_marker, helper, roster_ids),
                ), patch.object(platform_live_qa_guard, "_publish_root_state") as refused_publish:
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard.prepare_confirmed_retained_public_failure_recovery_state(
                        bundle,
                        platform_root=platform_root,
                        target_sha=app_sha,
                        source_sha=source_sha,
                        expected_roster_fingerprint=fingerprint,
                        count_line=count_line,
                        diagnostic_kind=diagnostic,
                        diagnostic_child_exit=child_exit,
                        teardown_line=f"LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status={teardown}",
                        lock_fd=7,
                    )
                refused_publish.assert_not_called()

        for state_guard in ("assert_no_recovery_state", "assert_liveqa_idle"):
            with self.subTest(state_guard=state_guard), patch.dict(
                os.environ,
                {
                    "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                    "PLATFORM_LIVE_QA_MARKER_SHA256": empty_marker_sha,
                },
                clear=False,
            ), patch.object(platform_live_qa_guard, "_assert_release_lock_supervisor"), \
                patch.object(platform_live_qa_guard, "assert_bundle_lock"), \
                patch.object(platform_live_qa_guard, "assert_no_recovery_state") as no_state, \
                patch.object(platform_live_qa_guard, "assert_liveqa_idle") as idle, \
                patch.object(
                    platform_live_qa_guard,
                    "_active_live_qa_bundle_roster",
                    return_value=(bundle_marker, helper, roster_ids),
                ), patch.object(platform_live_qa_guard, "_publish_root_state") as refused_publish:
                if state_guard == "assert_no_recovery_state":
                    no_state.side_effect = platform_live_qa_guard.GuardError("existing state")
                else:
                    idle.side_effect = platform_live_qa_guard.GuardError("active QA")
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard.prepare_confirmed_retained_public_failure_recovery_state(
                        bundle,
                        platform_root=platform_root,
                        target_sha=app_sha,
                        source_sha=source_sha,
                        expected_roster_fingerprint=fingerprint,
                        count_line=counts_line(),
                        diagnostic_kind="failure_report_published",
                        diagnostic_child_exit="1",
                        teardown_line="LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete",
                        lock_fd=7,
                    )
                refused_publish.assert_not_called()

    def test_stale_bundle_identity_validation_can_skip_age_without_weakening_stale_age(self) -> None:
        marker = "liveqa-retained-owned-123456"
        helper = Path("/root/.oldsparky/liveqa/platform_live_qa_mailbox_helper.py")
        roster_ids = [
            f"{index:08d}-0000-4000-8000-{index:012d}"
            for index in range(1, 14)
        ]
        payload = {
            "version": 1,
            "marker": marker,
            "created_at": platform_live_qa_guard.datetime.now(
                platform_live_qa_guard.timezone.utc
            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "email": "liveqa@auth.old-sparky.com",
            "password": "valid-password-123",
            "mailbox_helper": str(helper),
            "roster_accounts": [
                {
                    "id": account_id,
                    "email": f"qa{index}+{marker}@auth.old-sparky.com",
                    "password": "valid-password-123",
                }
                for index, account_id in enumerate(roster_ids)
            ],
        }
        bundle = Path("/root/.oldsparky/liveqa/csp-live-qa.json")
        with patch.object(platform_live_qa_guard, "_bundle_marker_and_helper", return_value=(marker, helper)), \
            patch.object(platform_live_qa_guard, "_read_private_json", return_value=payload):
            actual_marker, actual_helper, actual_ids = platform_live_qa_guard._validated_live_qa_bundle_roster(
                bundle,
                enforce_stale_age=False,
            )
            self.assertEqual((actual_marker, actual_helper, actual_ids), (marker, helper, tuple(roster_ids)))
            with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "freshness window"):
                platform_live_qa_guard._validated_live_qa_bundle_roster(
                    bundle,
                    enforce_stale_age=True,
                )

            malformed = dict(payload)
            malformed["roster_accounts"] = [dict(account) for account in payload["roster_accounts"]]
            malformed["roster_accounts"][0]["email"] = "unmarked@auth.old-sparky.com"
            with patch.object(platform_live_qa_guard, "_read_private_json", return_value=malformed):
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "account is invalid"):
                    platform_live_qa_guard._validated_live_qa_bundle_roster(
                        bundle,
                        enforce_stale_age=False,
                    )

    def test_provision_false_terminal_failure_reports_exact_recovery_state_only(self) -> None:
        supervisor = (TOOLS_ROOT / "platform_live_launch_supervisor.sh").read_text(
            encoding="utf-8"
        )
        fingerprint_at = supervisor.index("retained-public-failure-roster-fingerprint")
        browser_at = supervisor.index('"$TOOLS_DIR/platform_live_browser_qa.sh" public')
        self.assertLess(fingerprint_at, browser_at)
        self.assertIn("prepare-confirmed-retained-public-failure-recovery-state", supervisor)

        finalizer_start = supervisor.index("if (( browser_status != 0 )); then")
        finalizer_end = supervisor.index('  exit "$browser_status"\nfi', finalizer_start)
        finalizer = supervisor[finalizer_start : finalizer_end + len('  exit "$browser_status"\nfi')]
        retained_branch_start = finalizer.index('elif [[ "$provision" == "false"')
        retained_branch_end = finalizer.index('  fi\n  printf \'%s\\n\' "$cleanup_result"', retained_branch_start)
        retained_branch = finalizer[retained_branch_start:retained_branch_end]
        self.assertNotIn("cleanup-public-failure", retained_branch)
        self.assertNotIn("platform_cleanup_live_user_qa.py", retained_branch)
        self.assertIn("prepare-confirmed-retained-public-failure-recovery-state", retained_branch)

        result = "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required state=live-user-qa.Abc123"
        script = "\n".join(
            (
                "set -euo pipefail",
                "provision=false",
                "provisioned_here=0",
                f"retained_roster_fingerprint={'d' * 64}",
                "BUNDLE=/root/.oldsparky/liveqa/csp-live-qa.json",
                "INSTALL_ROOT=/root/.oldsparky/liveqa/releases/" + "b" * 40,
                "app_target_sha=" + "b" * 40,
                "runner_sha=" + "a" * 40,
                "marker_sha256=" + hashlib.sha256(b"").hexdigest(),
                "TOOLS_DIR=/root/.oldsparky/liveqa/releases/" + "b" * 40 + "/platform/tools",
                "browser_status=1",
                "diagnostic_kind=failure_report_published",
                "diagnostic_child_exit=1",
                "teardown_line='LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete'",
                "count_line='LIVE_BROWSER_COUNTS schema=1 run_status=failed'",
                f"env() {{ printf '%s\\n' {shlex.quote(result)}; return 0; }}",
                "exec 3>&1",
                finalizer,
            )
        )
        invoked = subprocess.run(
            ["/bin/bash", "-c", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=3,
        )
        self.assertEqual(invoked.returncode, 1)
        self.assertEqual(invoked.stdout, result + "\n", f"stderr={invoked.stderr!r}")
        self.assertEqual(invoked.stderr, "")

        for values in (
            ("2", "failure_report_published", "1", "complete"),
            ("1", "child_timeout", "124", "complete"),
            ("1", "failure_report_published", "1", "failed"),
        ):
            with self.subTest(values=values):
                retry = script.replace("browser_status=1", f"browser_status={values[0]}")
                retry = retry.replace("diagnostic_kind=failure_report_published", f"diagnostic_kind={values[1]}")
                retry = retry.replace("diagnostic_child_exit=1", f"diagnostic_child_exit={values[2]}")
                retry = retry.replace(
                    "status=complete'",
                    f"status={values[3]}'",
                )
                refused = subprocess.run(
                    ["/bin/bash", "-c", retry],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3,
                )
                self.assertEqual(refused.returncode, int(values[0]))
                self.assertIn(
                    "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=not_attempted",
                    refused.stdout,
                )

    def test_failed_public_cleanup_state_publication_reports_exact_retained_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="liveqa-public-cleanup-state-") as directory:
            bundle = Path(directory) / "csp-live-qa.json"
            roster_ids = tuple(
                f"{index:08d}-0000-4000-8000-{index:012d}"
                for index in range(1, 14)
            )
            stdout = StringIO()
            with patch.object(
                platform_live_qa_guard,
                "validate_root_state",
                side_effect=platform_live_qa_guard.GuardError("synthetic post-publication validation failure"),
            ), redirect_stdout(stdout):
                with self.assertRaisesRegex(
                    platform_live_qa_guard.GuardError,
                    "synthetic post-publication validation failure",
                ):
                    platform_live_qa_guard._publish_root_state(
                        bundle,
                        marker="liveqa-public-owned-123456",
                        roster_ids=roster_ids,
                        public_failure_cleanup_recovery=True,
                    )
            retained = stdout.getvalue().strip()
            match = re.fullmatch(
                r"LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                r"state=(live-user-qa\.[A-Za-z0-9]{6})",
                retained,
            )
            self.assertIsNotNone(match)
            assert match is not None
            retained_path = bundle.parent / match.group(1)
            self.assertTrue((retained_path / "inventory.json").is_file())

    @unittest.skipUnless(os.geteuid() == 0, "root-owned live-QA diagnostics contract")
    def test_private_browser_failure_report_survives_gate_cleanup_and_fails_closed(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        marker_sha = "c" * 64
        with tempfile.TemporaryDirectory(prefix="liveqa-diag-", dir="/root") as temporary:
            root = Path(temporary)
            secret = root / "liveqa"
            secret.mkdir(mode=0o700)
            releases = secret / "releases"
            releases.mkdir(mode=0o755)
            payload = releases / app_sha
            payload.mkdir(mode=0o755)
            spec_path = payload / "runtime/web/tests/smoke/live-launch.spec.ts"
            user_spec_path = payload / "runtime/web/tests/smoke/live-user-journey.spec.ts"
            helper_path = payload / "runtime/web/tests/support/live-qa-sandbox.ts"
            reporter_path = payload / "runtime/web/tests/support/live-count-reporter.cjs"
            spec_bytes = (
                'import { test, expect } from "@playwright/test";\n'
                'test("public case", async () => {\n'
                '  expect(true).toBe(false);\n'
                '});\n'
            ).encode("ascii")
            user_spec_bytes = (
                'import { test, expect } from "@playwright/test";\n'
                'test("live player completes the accelerated tournament journey through visible controls", async () => {\n'
                '  expect(true).toBe(false);\n'
                '});\n'
            ).encode("ascii")
            helper_bytes = (
                'export async function checkHelper() {\n'
                '  await expect.poll(readSnapshot).toEqual({ ok: true });\n'
                '}\n'
            ).encode("ascii")
            reporter_bytes = (
                PLATFORM_ROOT / "apps/platform_web/tests/support/live-count-reporter.cjs"
            ).read_bytes()
            for path, content in (
                (spec_path, spec_bytes),
                (user_spec_path, user_spec_bytes),
                (helper_path, helper_bytes),
                (reporter_path, reporter_bytes),
            ):
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                path.write_bytes(content)
                path.chmod(0o444)
            for directory in (
                payload / "runtime/web/tests/smoke",
                payload / "runtime/web/tests/support",
                payload / "runtime/web/tests",
                payload / "runtime/web",
                payload / "runtime",
                payload,
            ):
                directory.chmod(0o555)
            file_map = {
                "runtime/web/tests/smoke/live-launch.spec.ts": hashlib.sha256(spec_bytes).hexdigest(),
                "runtime/web/tests/smoke/live-user-journey.spec.ts": hashlib.sha256(user_spec_bytes).hexdigest(),
                "runtime/web/tests/support/live-qa-sandbox.ts": hashlib.sha256(helper_bytes).hexdigest(),
                "runtime/web/tests/support/live-count-reporter.cjs": hashlib.sha256(reporter_bytes).hexdigest(),
            }
            manifest = {
                "version": 1,
                "source_sha": app_sha,
                "release_slug": "diagnostic-contract",
                "payload": str(payload),
                "payload_tree_sha256": "d" * 64,
                "files": file_map,
            }
            manifest_path = secret / "active-manifest.json"
            manifest_path.write_text(json.dumps(manifest, separators=(",", ":")) + "\n", encoding="ascii")
            manifest_path.chmod(0o444)
            active_pointer = secret / "active"
            active_pointer.symlink_to(payload)

            run_root = root / "run"
            run_root.mkdir(mode=0o711)
            gate = run_root / "public-live-qa.a1b2c3d4"
            gate.mkdir(mode=0o700)
            results = gate / "test-results"
            results.mkdir(mode=0o700)
            counts_path = results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE
            failures_path = results / platform_live_qa_guard.LIVE_BROWSER_FAILURES_FILE
            identities_path = results / platform_live_qa_guard.LIVE_BROWSER_FAILURE_IDENTITIES_FILE
            node = shutil.which("node")
            if node is None:
                self.fail("Node is required for the reporter-to-guard integration contract")
            node_script = textwrap.dedent(
                """
                const path = require("node:path");
                const Reporter = require(process.argv[1]);
                const [gateRoot, sourceRoot] = process.argv.slice(2);
                const stress = process.argv[4] === "stress";
                const projects = ["live-desktop", "live-mobile", "live-webkit-mobile"];
                const titles = [
                  ...["/", "/info", "/tournaments", "/tournaments/new", "/profile/me", "/profile/lisalexy"]
                    .map((route) => `live route ${route} renders without horizontal overflow`),
                  "production Chromium live QA keeps its process sandbox enabled",
                  "live CSP nonce is stable on soft navigation and rotates on hard reload",
                  "local enforced CSP blocks negative inline and external probes",
                  "live tournaments hub exposes a valid empty or populated list",
                  "live 1920 catalog stays contained after every card asset loads",
                  "live tournament detail and bracket routes render from the current public data",
                  "live admin route is protected for anonymous users",
                  "live home uses text-only tournament steps without overflow",
                  "live public contact surfaces do not publish the support recipient",
                  "live current patch route and objective source icons remain available",
                  ...[1, 2, 3, 4].map((slot) => (
                    `live current patch slot ${slot} DTO renders owner-scoped hero and ability changes`
                  )),
                  "live Cloudflare Analytics is conditionally observed without widening CSP",
                  "live image currentSrc inventory stays inside the exact CSP hosts",
                ];
                const mappedTitles = Reporter.publicTestTitles();
                if (!Reporter.publicFailureIdentityMappingIsComplete()
                    || mappedTitles.length !== titles.length
                    || titles.some((title) => !mappedTitles.includes(title))) {
                  throw new Error("public test titles and closed failure ID mapping differ");
                }
                const skips = new Map([
                  ["production Chromium live QA keeps its process sandbox enabled|live-webkit-mobile", "chromium_only:live-webkit-mobile"],
                  ...projects.map((project) => [
                    `local enforced CSP blocks negative inline and external probes|${project}`,
                    `local_csp_disabled:${project}`,
                  ]),
                  ...["live-mobile", "live-webkit-mobile"].map((project) => [
                    `live 1920 catalog stays contained after every card asset loads|${project}`,
                    `desktop_only:${project}`,
                  ]),
                ]);
                const tests = [];
                const maxError = new AggregateError([], "private max-size error");
                maxError.stack = "AggregateError: private max-size error\\n"
                  + "    at render (https://old-sparky.com/_next/static/chunks/turbopack-abcdefghijklm.js:1000000:1000000)";
                const maxAttachment = Reporter.createPageErrorAttachment({
                  pageUrl: "https://old-sparky.com/tournaments",
                  errors: [maxError, maxError, maxError, maxError],
                  successfulScriptResponses: [{
                    url: "https://old-sparky.com/_next/static/chunks/turbopack-abcdefghijklm.js",
                    status: 200,
                    resourceType: "script",
                  }],
                });
                const requestFailureAttachment = {
                  name: "live-browser-request-failures-v2",
                  contentType: "application/json",
                  body: Buffer.from(JSON.stringify({
                    schema: 2,
                    coverage: "since_before_each",
                    failure_phase: "hook",
                    truncated: false,
                    events: [{
                      ordinal: 1,
                      resource_type: "fetch",
                      route_scope: "home",
                      navigation_relation: "changed",
                      failure_class: "cancelled",
                      duration_bucket: "<100ms",
                      method: "GET",
                      failure_route_scope: "other",
                      endpoint_family: "api_content",
                      navigation_phase: "pending_route_change",
                    }],
                  }), "ascii"),
                };
                for (const project of projects) {
                  for (const title of titles) {
                    const key = `${title}|${project}`;
                    const skipDescription = skips.get(key);
                    const imageFailure = title === "live image currentSrc inventory stays inside the exact CSP hosts"
                      && project === "live-webkit-mobile";
                    const cspFailure = title === "live CSP nonce is stable on soft navigation and rotates on hard reload"
                      && project === "live-desktop";
                    const failed = imageFailure || cspFailure;
                    const status = skipDescription ? "skipped" : failed ? "failed" : "passed";
                    const result = {
                      status,
                      annotations: skipDescription === undefined ? [] : [
                        { type: "public-live-qa-expected-skip", description: skipDescription },
                      ],
                    };
                    if (failed) {
                      result.errors = [{
                        message: "private assertion text",
                        location: {
                          file: path.join(sourceRoot, "tests/support/live-qa-sandbox.ts"),
                          line: 2,
                          column: 3,
                        },
                      }];
                      const error = new TypeError("private pageerror text and token");
                      error.stack = "TypeError: private pageerror text and token\\n"
                        + "    at render (https://old-sparky.com/_next/static/chunks/abcdefghijklm.js:12:34)";
                      result.attachments = [
                        Reporter.createPageErrorAttachment({
                          pageUrl: "https://old-sparky.com/patches/12345?token=private",
                          errors: [error],
                          successfulScriptResponses: [{
                            url: "https://old-sparky.com/_next/static/chunks/abcdefghijklm.js",
                            status: 200,
                            resourceType: "script",
                          }],
                        }),
                        ...(cspFailure ? [requestFailureAttachment] : []),
                        ...(imageFailure ? [
                          { route: "home", image_count: 4, missing_current_src_count: 0,
                            unloaded_count: 0, complete: true, counts_truncated: false },
                          { route: "patch", image_count: 3, missing_current_src_count: 0,
                            unloaded_count: 0, complete: true, counts_truncated: false },
                          { route: "tournaments", image_count: 1, missing_current_src_count: 1,
                            unloaded_count: 1, complete: false, counts_truncated: false },
                        ].map((image) => ({
                          name: "live-image-inventory-evidence-v1",
                          contentType: "application/json",
                          body: Buffer.from(JSON.stringify({ schema: 1, ...image }), "ascii"),
                        })) : []),
                      ];
                    }
                    const failureResult = {
                      status: "interrupted",
                      errors: [{
                        message: "private max-size assertion text",
                        location: {
                          file: path.join(sourceRoot, "tests/support/live-qa-sandbox.ts"),
                          line: 2,
                          column: 3,
                        },
                      }],
                      attachments: [maxAttachment],
                    };
                    if (stress && title === "live image currentSrc inventory stays inside the exact CSP hosts") {
                      failureResult.attachments.push({
                        name: "live-image-inventory-evidence-v1",
                        contentType: "application/json",
                        body: Buffer.from(JSON.stringify({
                          schema: 1,
                          route: "home",
                          image_count: 512,
                          missing_current_src_count: 1,
                          unloaded_count: 1,
                          complete: false,
                          counts_truncated: true,
                        }), "ascii"),
                      });
                    }
                    const results = stress
                      ? (skipDescription ? [failureResult, result] : [failureResult])
                      : [result];
                    tests.push({
                      title,
                      expectedStatus: skipDescription ? "skipped" : "passed",
                      location: {
                        file: path.join(sourceRoot, "tests/smoke/live-launch.spec.ts"),
                        line: 1,
                        column: 1,
                      },
                      parent: { project: () => ({ name: project }) },
                      results,
                      outcome: () => skipDescription ? "skipped" : failed || stress ? "unexpected" : "expected",
                    });
                  }
                }
                const reporter = new Reporter({ gateRoot, sourceRoot });
                reporter.onBegin({}, { allTests: () => tests });
                const outcome = reporter.onEnd({ status: "failed" });
                if (outcome?.status === "failed") process.exitCode = 1;
                """
            )
            reporter_env = {
                "PLATFORM_QA_BROWSER_GATE_DIR": str(gate),
                "PLATFORM_LIVE_QA_TARGET_SHA": app_sha,
                "PLATFORM_LIVE_QA_RUNNER_SHA": source_sha,
                "PLATFORM_LIVE_QA_MARKER_SHA256": marker_sha,
            }
            result = subprocess.run(
                [node, "-e", node_script, str(reporter_path), str(run_root), str(payload / "runtime/web")],
                cwd=payload / "runtime/web",
                env=reporter_env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if result.returncode != 0 or result.stdout or result.stderr:
                self.fail(
                    "the immutable reporter failed its disposable onEnd integration: "
                    f"exit={result.returncode} stdout={result.stdout!r} stderr={result.stderr!r}"
                )
            self.assertEqual(counts_path.lstat().st_mode & 0o777, 0o600)
            self.assertEqual(failures_path.lstat().st_mode & 0o777, 0o600)
            self.assertEqual(identities_path.lstat().st_mode & 0o777, 0o600)
            count_payload = json.loads(counts_path.read_text(encoding="ascii"))
            failure_payload = json.loads(failures_path.read_text(encoding="ascii"))
            identities_payload = json.loads(identities_path.read_text(encoding="ascii"))
            self.assertEqual(count_payload["logical_total"], 66)
            self.assertEqual(count_payload["logical_pass"], 58)
            self.assertEqual(count_payload["logical_fail"], 2)
            self.assertEqual(count_payload["logical_skip"], 6)
            failure_by_id = {failure["id"]: failure for failure in failure_payload["failures"]}
            identity_by_id = {failure["id"]: failure for failure in identities_payload["failures"]}
            self.assertEqual(set(failure_by_id), {"csp_nonce_rotation", "image_csp_hosts"})
            self.assertEqual(identity_by_id["image_csp_hosts"], {
                "id": "image_csp_hosts",
                "project": "live-webkit-mobile",
                "status": "failed",
                "attempt": 1,
            })
            self.assertEqual(identity_by_id["csp_nonce_rotation"], {
                "id": "csp_nonce_rotation",
                "project": "live-desktop",
                "status": "failed",
                "attempt": 1,
            })
            self.assertEqual(failure_by_id["image_csp_hosts"]["source_file"], "tests/support/live-qa-sandbox.ts")
            self.assertEqual(failure_by_id["image_csp_hosts"]["source_line"], 2)
            self.assertEqual(failure_by_id["image_csp_hosts"]["source_kind"], "assertion")
            self.assertEqual(failure_by_id["image_csp_hosts"]["image_inventory_state"], "captured")
            self.assertEqual(
                failure_by_id["image_csp_hosts"]["image_inventory"]["routes"],
                [
                    {
                        "schema": 1,
                        "route": "home",
                        "image_count": 4,
                        "missing_current_src_count": 0,
                        "unloaded_count": 0,
                        "complete": True,
                        "counts_truncated": False,
                    },
                    {
                        "schema": 1,
                        "route": "patch",
                        "image_count": 3,
                        "missing_current_src_count": 0,
                        "unloaded_count": 0,
                        "complete": True,
                        "counts_truncated": False,
                    },
                    {
                        "schema": 1,
                        "route": "tournaments",
                        "image_count": 1,
                        "missing_current_src_count": 1,
                        "unloaded_count": 1,
                        "complete": False,
                        "counts_truncated": False,
                    },
                ],
            )
            self.assertNotIn("image_inventory", identity_by_id["image_csp_hosts"])
            self.assertEqual(
                failure_by_id["image_csp_hosts"]["page_errors"],
                [["TypeError", "patch", "abcdefghijklm.js", 12, 34]],
            )
            csp_request_failure = failure_by_id["csp_nonce_rotation"]
            self.assertEqual(csp_request_failure["browser_request_failure_state"], "captured")
            self.assertEqual(csp_request_failure["browser_request_failures"], {
                "schema": 2,
                "failure_phase": "hook",
                "truncated": False,
                "events": [{
                    "ordinal": 1,
                    "resource_type": "fetch",
                    "route_scope": "home",
                    "navigation_relation": "changed",
                    "failure_class": "cancelled",
                    "duration_bucket": "<100ms",
                    "method": "GET",
                    "failure_route_scope": "other",
                    "endpoint_family": "api_content",
                    "navigation_phase": "pending_route_change",
                }],
            })
            self.assertNotIn("private pageerror text", failures_path.read_text(encoding="ascii"))

            env = {
                "PLATFORM_LIVE_QA_INSTALL_ROOT": str(payload),
                "PLATFORM_LIVE_QA_TARGET_SHA": app_sha,
            }
            constant_patches = (
                patch.object(platform_live_qa_guard, "TRUSTED_SECRET_ROOT", secret),
                patch.object(platform_live_qa_guard, "TRUSTED_PAYLOAD_ROOT", releases),
                patch.object(platform_live_qa_guard, "TRUSTED_ACTIVE_MANIFEST", manifest_path),
                patch.object(platform_live_qa_guard, "TRUSTED_ACTIVE_POINTER", active_pointer),
                patch.object(
                    platform_live_qa_guard,
                    "TRUSTED_FAILURE_DIAGNOSTICS_ROOT",
                    secret / "diagnostics",
                ),
                patch.object(platform_live_qa_guard, "RUN_GATE_ROOT", run_root),
                patch.object(platform_live_qa_guard, "liveqa_identity", return_value=(0, 0)),
                patch.dict(os.environ, env),
            )
            with ExitStack() as stack:
                for context in constant_patches:
                    stack.enter_context(context)
                platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                results_path = gate / "test-results"
                saved_results_path = gate / "test-results.identity-reader-test"
                os.rename(results_path, saved_results_path)
                os.symlink(saved_results_path, results_path)
                try:
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        platform_live_qa_guard._read_ephemeral_failure_identity_summary(
                            gate,
                            source_sha=source_sha,
                            app_sha=app_sha,
                            marker_sha256=marker_sha,
                            counts=count_payload,
                        )
                finally:
                    results_path.unlink()
                    os.rename(saved_results_path, results_path)
                user_gate = run_root / "live-user-qa.Abc123"
                user_gate.mkdir(mode=0o700)
                user_results = user_gate / "test-results"
                user_results.mkdir(mode=0o700)
                user_counts = dict(count_payload)
                user_counts.update(
                    logical_total=1,
                    logical_pass=0,
                    logical_fail=1,
                    logical_expected_fail=0,
                    logical_flaky=0,
                    logical_skip=0,
                    logical_interrupted=0,
                    attempt_total=1,
                    attempt_pass=0,
                    attempt_fail=1,
                    attempt_skip=0,
                    attempt_interrupted=0,
                    attempt_timedout=0,
                    run_status="failed",
                )
                (user_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).write_text(
                    json.dumps(user_counts) + "\n", encoding="ascii"
                )
                (user_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).chmod(0o600)
                user_ephemeral = {
                    "schema": 3,
                    "gate": user_gate.name,
                    "source_sha": source_sha,
                    "app_sha": app_sha,
                    "marker_sha256": marker_sha,
                    "run_status": "failed",
                    "failures": [{
                        "id": "live_user_journey",
                        "project": "live-desktop",
                        "status": "failed",
                        "attempt": 1,
                        "source_file": "tests/smoke/live-user-journey.spec.ts",
                        "source_line": 3,
                        "source_column": 3,
                        "source_kind": "test_error_location",
                        "api_failure_state": "captured",
                        "api_failure": {
                            "kind": "unexpected_status",
                            "operation": "tournament_read",
                            "method": "GET",
                            "expected_status": 200,
                            "actual_status": 503,
                        },
                    }],
                }
                user_ephemeral_path = user_results / platform_live_qa_guard.LIVE_USER_FAILURES_FILE
                user_ephemeral_path.write_text(json.dumps(user_ephemeral) + "\n", encoding="ascii")
                user_ephemeral_path.chmod(0o600)
                platform_live_qa_guard.prepare_live_user_failure_diagnostics(
                    user_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with self.assertRaises(platform_live_qa_guard.BrowserFailureCounts) as user_failed:
                    platform_live_qa_guard.public_browser_counts_line(
                        user_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                        fail_on_failure_counts=True,
                    )
                self.assertIn("run_status=failed", user_failed.exception.count_line)
                user_private_report = secret / "diagnostics" / f"{user_gate.name}.failure-v3.json"
                user_private_bytes = user_private_report.read_bytes()
                user_private = json.loads(user_private_bytes)
                self.assertEqual(user_private["schema"], 3)
                self.assertEqual(user_private["payload_manifest_sha256"], hashlib.sha256(manifest_path.read_bytes()).hexdigest())
                self.assertEqual(user_private["failures"][0]["api_failure"]["actual_status"], 503)
                self.assertNotIn(b"private assertion text", user_private_bytes)
                mismatched_retained = dict(user_private)
                mismatched_retained["run_status"] = "timedout"
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_retained_failure_report(
                        user_private_report.name,
                        (json.dumps(mismatched_retained) + "\n").encode("ascii"),
                    )
                unlocated_retained = dict(user_private)
                unlocated_failure = dict(unlocated_retained["failures"][0])
                unlocated_failure.update(
                    source_kind="unavailable",
                    source_file=None,
                    source_line=None,
                    source_column=None,
                )
                unlocated_retained["failures"] = [unlocated_failure]
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_retained_failure_report(
                        user_private_report.name,
                        (json.dumps(unlocated_retained) + "\n").encode("ascii"),
                    )
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.reclaim_browser_gate(user_gate)
                    platform_live_qa_guard.remove_browser_gate(user_gate)
                self.assertFalse(user_gate.exists())
                self.assertEqual(user_private_report.read_bytes(), user_private_bytes)

                malformed_gate = run_root / "live-user-qa.Def456"
                malformed_gate.mkdir(mode=0o700)
                malformed_results = malformed_gate / "test-results"
                malformed_results.mkdir(mode=0o700)
                (malformed_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).write_text(
                    json.dumps(user_counts) + "\n", encoding="ascii"
                )
                (malformed_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).chmod(0o600)
                malformed_ephemeral = dict(user_ephemeral)
                malformed_ephemeral["gate"] = malformed_gate.name
                malformed_ephemeral["failures"] = [dict(user_ephemeral["failures"][0])]
                malformed_ephemeral["failures"][0]["api_failure"] = dict(
                    malformed_ephemeral["failures"][0]["api_failure"], method="DELETE"
                )
                malformed_path = malformed_results / platform_live_qa_guard.LIVE_USER_FAILURES_FILE
                malformed_path.write_text(json.dumps(malformed_ephemeral) + "\n", encoding="ascii")
                malformed_path.chmod(0o600)
                platform_live_qa_guard.prepare_live_user_failure_diagnostics(
                    malformed_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable):
                    platform_live_qa_guard.public_browser_counts_line(
                        malformed_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse((secret / "diagnostics" / f"{malformed_gate.name}.failure-v3.json").exists())
                unlocated_ephemeral = dict(user_ephemeral)
                unlocated_ephemeral["gate"] = malformed_gate.name
                unlocated_failure = dict(unlocated_ephemeral["failures"][0])
                unlocated_failure.update(
                    source_kind="unavailable",
                    source_file=None,
                    source_line=None,
                    source_column=None,
                )
                unlocated_ephemeral["failures"] = [unlocated_failure]
                malformed_path.write_text(
                    json.dumps(unlocated_ephemeral) + "\n", encoding="ascii"
                )
                malformed_path.chmod(0o600)
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable):
                    platform_live_qa_guard.public_browser_counts_line(
                        malformed_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse((secret / "diagnostics" / f"{malformed_gate.name}.failure-v3.json").exists())
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.reclaim_browser_gate(malformed_gate)
                    platform_live_qa_guard.remove_browser_gate(malformed_gate)

                multipletest_gate = run_root / "live-user-qa.Ghi789"
                multipletest_gate.mkdir(mode=0o700)
                multipletest_results = multipletest_gate / "test-results"
                multipletest_results.mkdir(mode=0o700)
                multipletest_counts = dict(user_counts)
                multipletest_counts.update(
                    logical_total=2,
                    logical_pass=1,
                    attempt_total=2,
                    attempt_pass=1,
                )
                (multipletest_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).write_text(
                    json.dumps(multipletest_counts) + "\n", encoding="ascii"
                )
                (multipletest_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).chmod(0o600)
                multipletest_ephemeral = dict(user_ephemeral)
                multipletest_ephemeral["gate"] = multipletest_gate.name
                multipletest_path = multipletest_results / platform_live_qa_guard.LIVE_USER_FAILURES_FILE
                multipletest_path.write_text(
                    json.dumps(multipletest_ephemeral) + "\n", encoding="ascii"
                )
                multipletest_path.chmod(0o600)
                platform_live_qa_guard.prepare_live_user_failure_diagnostics(
                    multipletest_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable):
                    platform_live_qa_guard.public_browser_counts_line(
                        multipletest_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse(
                    (secret / "diagnostics" / f"{multipletest_gate.name}.failure-v3.json").exists()
                )
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.reclaim_browser_gate(multipletest_gate)
                    platform_live_qa_guard.remove_browser_gate(multipletest_gate)
                max_gate = run_root / "public-live-qa.b1a2b3c4"
                max_gate.mkdir(mode=0o700)
                (max_gate / "test-results").mkdir(mode=0o700)
                max_counts_path = (
                    max_gate / "test-results" / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE
                )
                max_failures_path = (
                    max_gate / "test-results" / platform_live_qa_guard.LIVE_BROWSER_FAILURES_FILE
                )
                stress_env = {
                    **reporter_env,
                    "PLATFORM_QA_BROWSER_GATE_DIR": str(max_gate),
                }
                stress_result = subprocess.run(
                    [
                        node,
                        "-e",
                        node_script,
                        str(reporter_path),
                        str(run_root),
                        str(payload / "runtime/web"),
                        "stress",
                    ],
                    cwd=payload / "runtime/web",
                    env=stress_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(
                    (stress_result.returncode, stress_result.stdout, stress_result.stderr),
                    (0, "", ""),
                    "the reporter emits a bounded all-66 interrupted-attempt report; "
                    f"counts_exists={max_counts_path.exists()} "
                    f"failure_report_exists={max_failures_path.exists()}",
                )
                max_ephemeral = json.loads(max_failures_path.read_text(encoding="ascii"))
                self.assertEqual(len(max_ephemeral["failures"]), 66)
                self.assertLessEqual(max_failures_path.stat().st_size, 16 * 1024 - 256)
                self.assertEqual(
                    json.loads(max_counts_path.read_text(encoding="ascii"))["attempt_interrupted"],
                    66,
                )
                platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                    max_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                max_public_line = platform_live_qa_guard.public_browser_counts_line(
                    max_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                    persist_failure_report=True,
                )
                self.assertIn("run_status=failed", max_public_line)
                max_private_report = secret / "diagnostics" / f"{max_gate.name}.failure-v2.json"
                max_private_bytes = max_private_report.read_bytes()
                max_private_payload = json.loads(max_private_bytes)
                self.assertLessEqual(len(max_private_bytes), 16 * 1024)
                self.assertEqual(len(max_private_payload["failures"]), 66)
                self.assertTrue(all(
                    item["status"] == "interrupted"
                    and (
                        (
                            item.get("source_file") == "tests/support/live-qa-sandbox.ts"
                            and item.get("source_line") == 2
                            and item.get("source_column") == 3
                            and item.get("source_kind") == "assertion"
                        )
                        or (
                            item.get("source_file") is None
                            and item.get("source_line") is None
                            and item.get("source_column") is None
                            and item.get("source_kind") == "unavailable"
                        )
                        or not any(
                            key in item
                            for key in (
                                "source_file", "source_line", "source_column", "source_kind",
                            )
                        )
                    )
                    for item in max_private_payload["failures"]
                ))
                self.assertEqual(
                    len({(item["id"], item["project"], item["attempt"])
                         for item in max_private_payload["failures"]}),
                    66,
                )
                durable_events = [
                    event
                    for item in max_private_payload["failures"]
                    for event in item["page_errors"]
                ]
                self.assertTrue(durable_events)
                self.assertTrue(any(
                    event == [
                        "AggregateError",
                        "tournaments",
                        "turbopack-abcdefghijklm.js",
                        1_000_000,
                        1_000_000,
                    ]
                    for event in durable_events
                ))
                self.assertNotIn(b"private max-size assertion text", max_private_bytes)
                self.assertNotIn(b"https://old-sparky.com", max_private_bytes)
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.remove_public_browser_gate(max_gate)
                self.assertFalse(max_gate.exists())
                self.assertEqual(max_private_report.read_bytes(), max_private_bytes)
                platform_live_qa_guard._prune_browser_failure_diagnostics(reserve_slots=0)
                self.assertEqual(max_private_report.read_bytes(), max_private_bytes)
                private_report = secret / "diagnostics" / f"{gate.name}.failure-v2.json"
                success_counts = dict(count_payload)
                success_counts.update(
                    run_status="passed",
                    logical_pass=count_payload["logical_total"] - count_payload["logical_skip"],
                    logical_fail=0,
                    logical_expected_fail=0,
                    logical_flaky=0,
                    logical_interrupted=0,
                    attempt_pass=count_payload["attempt_total"] - count_payload["attempt_skip"],
                    attempt_fail=0,
                    attempt_skip=count_payload["attempt_skip"],
                    attempt_interrupted=0,
                    attempt_timedout=0,
                )
                success_failure_payload = dict(failure_payload)
                success_failure_payload.update(run_status="passed", failures=[])
                counts_path.write_text(json.dumps(success_counts) + "\n", encoding="ascii")
                counts_path.chmod(0o600)
                failures_path.write_text(
                    json.dumps(success_failure_payload) + "\n", encoding="ascii"
                )
                failures_path.chmod(0o600)
                success_line = platform_live_qa_guard.public_browser_counts_line(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                    persist_failure_report=True,
                )
                self.assertIn("run_status=passed", success_line)
                self.assertFalse(private_report.exists())
                counts_path.write_text(json.dumps(count_payload) + "\n", encoding="ascii")
                counts_path.chmod(0o600)
                # Exercise the legacy rich-report-only rejection path when
                # the independent identity fallback itself is unavailable.
                identities_path.unlink()
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                failure_payload["source_sha"] = "d" * 40
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable) as wrong_source:
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertIn("run_status=failed", wrong_source.exception.count_line)
                self.assertFalse(private_report.exists())
                failure_payload["source_sha"] = source_sha
                failure_payload["schema"] = True
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse(private_report.exists())
                failure_payload["schema"] = 2
                failure_payload["marker_sha256"] = "e" * 64
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse(private_report.exists())
                failure_payload["marker_sha256"] = marker_sha
                for valid_evidence in (
                    {
                        "page_error_state": "absent",
                        "page_errors_truncated": False,
                        "page_errors": [],
                    },
                    {
                        "page_error_state": "unavailable",
                        "page_errors_truncated": True,
                        "page_errors": [],
                    },
                    {
                        "page_error_state": "captured",
                        "page_errors_truncated": True,
                        "page_errors": [[
                                "AggregateError",
                                "tournaments",
                                "turbopack-abcdefghijklm.js",
                                1_000_000,
                                1_000_000,
                            ]] * 4,
                    },
                ):
                    platform_live_qa_guard._validate_page_error_evidence(valid_evidence)
                for invalid_evidence in (
                    {
                        "page_error_state": "captured",
                        "page_errors_truncated": False,
                        "page_errors": [],
                    },
                    {
                        "page_error_state": "absent",
                        "page_errors_truncated": True,
                        "page_errors": [],
                    },
                    {
                        "page_error_state": "captured",
                        "page_errors_truncated": False,
                        "page_errors": [["TypeError", "patch", "abcdefghijklm.js", True, 1]],
                    },
                    {
                        "page_error_state": "captured",
                        "page_errors_truncated": False,
                        "page_errors": [["TypeError", "patch", "abcdefghijklm.js", 1, 1]] * 5,
                    },
                ):
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        platform_live_qa_guard._validate_page_error_evidence(invalid_evidence)
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                page_error_record = failure_by_id["image_csp_hosts"]
                for field, invalid_value in (
                    ("page_error_state", []),
                    ("page_errors", [[{}, "patch", None, None, None]]),
                ):
                    original_value = page_error_record[field]
                    page_error_record[field] = invalid_value
                    failures_path.write_text(
                        json.dumps(failure_payload) + "\n", encoding="ascii"
                    )
                    failures_path.chmod(0o600)
                    with self.assertRaises(
                        platform_live_qa_guard.BrowserFailureReportUnavailable
                    ):
                        platform_live_qa_guard.public_browser_counts_line(
                            gate,
                            source_sha=source_sha,
                            app_sha=app_sha,
                            marker_sha256=marker_sha,
                            persist_failure_report=True,
                        )
                    page_error_record[field] = original_value
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                with patch.object(
                    platform_live_qa_guard,
                    "_write_all",
                    side_effect=platform_live_qa_guard.GuardError("synthetic write failure"),
                ):
                    with self.assertRaises(
                        platform_live_qa_guard.BrowserFailureReportUnavailable
                    ) as write_failure:
                        platform_live_qa_guard.public_browser_counts_line(
                            gate,
                            source_sha=source_sha,
                            app_sha=app_sha,
                            marker_sha256=marker_sha,
                            persist_failure_report=True,
                        )
                self.assertIn("run_status=failed", write_failure.exception.count_line)
                self.assertFalse(private_report.exists())
                self.assertEqual(
                    sorted(os.listdir(secret / "diagnostics")),
                    sorted([max_private_report.name, user_private_report.name]),
                    "a failed second publication leaves prior valid records intact",
                )
                failure_by_id["image_csp_hosts"]["status"] = "interrupted"
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                with self.assertRaisesRegex(
                    platform_live_qa_guard.BrowserFailureReportUnavailable,
                    "could not be published",
                ):
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertFalse(private_report.exists())
                failure_by_id["image_csp_hosts"]["status"] = "failed"
                failures_path.write_text(json.dumps(failure_payload) + "\n", encoding="ascii")
                failures_path.chmod(0o600)
                public_line = platform_live_qa_guard.public_browser_counts_line(
                    gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                    persist_failure_report=True,
                )
                private_bytes = private_report.read_bytes()
                private_metadata = private_report.lstat()
                self.assertIn("run_status=failed", public_line)
                self.assertEqual(private_metadata.st_mode & 0o777, 0o600)
                self.assertEqual(private_metadata.st_nlink, 1)
                self.assertLessEqual(private_metadata.st_size, 16 * 1024)
                private_payload = json.loads(private_bytes)
                private_failure_by_id = {
                    failure["id"]: failure for failure in private_payload["failures"]
                }
                self.assertEqual(private_payload["schema"], 2)
                self.assertEqual(private_payload["gate"], gate.name)
                self.assertEqual(private_payload["source_sha"], source_sha)
                self.assertEqual(private_payload["app_sha"], app_sha)
                self.assertEqual(private_payload["marker_sha256"], marker_sha)
                for duration_value in (
                    "unavailable", "timeout_disabled", "under_50_percent",
                    "50_to_89_percent", "90_to_99_percent", "at_or_over_timeout",
                ):
                    duration_payload = json.loads(json.dumps(private_payload))
                    duration_failure = next(
                        item for item in duration_payload["failures"]
                        if item["id"] == "csp_nonce_rotation"
                    )
                    duration_failure["duration_vs_timeout"] = duration_value
                    platform_live_qa_guard._validate_retained_failure_report(
                        private_report.name,
                        (json.dumps(duration_payload) + "\n").encode("ascii"),
                    )
                for invalid_duration in (None, "almost_timeout"):
                    duration_payload = json.loads(json.dumps(private_payload))
                    duration_failure = next(
                        item for item in duration_payload["failures"]
                        if item["id"] == "csp_nonce_rotation"
                    )
                    duration_failure["duration_vs_timeout"] = invalid_duration
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        platform_live_qa_guard._validate_retained_failure_report(
                            private_report.name,
                            (json.dumps(duration_payload) + "\n").encode("ascii"),
                        )
                self.assertEqual(
                    private_failure_by_id["image_csp_hosts"]["page_errors"],
                    [["TypeError", "patch", "abcdefghijklm.js", 12, 34]],
                )
                self.assertEqual(
                    private_failure_by_id["image_csp_hosts"]["source_file"],
                    "tests/support/live-qa-sandbox.ts",
                )
                self.assertEqual(private_failure_by_id["image_csp_hosts"]["source_line"], 2)
                self.assertEqual(private_failure_by_id["image_csp_hosts"]["source_kind"], "assertion")
                self.assertNotIn(b"assertion text", private_bytes)
                self.assertNotIn("image_inventory", public_line)
                platform_live_qa_guard._validate_retained_failure_report(
                    private_report.name,
                    private_bytes,
                )
                screenshot_record = {
                    "objective_screenshot_state": "captured",
                    "objective_screenshot": {
                        "schema": 1,
                        "category": "other",
                        "error_name": "Error",
                        "phase": "capture",
                        "viewport": {"width": 1440, "height": 1000},
                        "document_height_bucket": "10k-30k",
                        "elapsed_bucket": "<30s",
                        "page_closed": False,
                        "browser_connected": True,
                        "crash_observed": False,
                        "error_code": "other",
                    },
                }
                platform_live_qa_guard._validate_objective_screenshot_evidence(screenshot_record)
                for screenshot_category in (
                    "context_closed", "protocol_capture_error", "capture_empty_image",
                    "capture_dimensions_too_large", "capture_invalid_clip_dimension",
                ):
                    categorized_screenshot = json.loads(json.dumps(screenshot_record))
                    categorized_screenshot["objective_screenshot"]["category"] = screenshot_category
                    platform_live_qa_guard._validate_objective_screenshot_evidence(
                        categorized_screenshot
                    )
                    categorized_screenshot["objective_screenshot"]["phase"] = "resolve_options"
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        platform_live_qa_guard._validate_objective_screenshot_evidence(
                            categorized_screenshot
                        )
                legacy_screenshot_record = {
                    "objective_screenshot_state": "captured",
                    "objective_screenshot": {
                        key: value
                        for key, value in screenshot_record["objective_screenshot"].items()
                        if key != "error_code"
                    },
                }
                platform_live_qa_guard._validate_objective_screenshot_evidence(legacy_screenshot_record)
                option_phase_screenshot = json.loads(json.dumps(screenshot_record))
                option_phase_screenshot["objective_screenshot"]["phase"] = "resolve_options"
                platform_live_qa_guard._validate_objective_screenshot_evidence(option_phase_screenshot)
                invalid_screenshot = json.loads(json.dumps(screenshot_record))
                invalid_screenshot["objective_screenshot"]["error_code"] = "/private/path"
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_objective_screenshot_evidence(invalid_screenshot)

                navigation_record = {
                    "navigation_failure_state": "captured",
                    "navigation_failure": {
                        "schema": 1,
                        "test_id": "csp_nonce_rotation",
                        "result_route": "other",
                        "query_present": False,
                        "hash_present": False,
                        "trailing_slash": False,
                        "click_dispatched": True,
                        "click_default_prevented": "unavailable",
                        "document_response": "not_seen",
                        "info_rsc_response": "2xx",
                        "info_rsc_response_phase": "during_click",
                        "info_rsc_response_timing": "<1s",
                        "main_frame_commit": "not_seen",
                        "soft_nonce": "not_read",
                        "reload_nonce": "not_read",
                    },
                }
                platform_live_qa_guard._validate_navigation_failure_evidence(navigation_record)
                invalid_navigation = json.loads(json.dumps(navigation_record))
                invalid_navigation["navigation_failure"]["result_route"] = "/private?token=x"
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_navigation_failure_evidence(invalid_navigation)

                decoded_image_record = {
                    "decoded_image_failure_state": "captured",
                    "decoded_image_failure": {
                        "schema": 1,
                        "patch_id": "1850460852986472",
                        "role": "ability",
                        "section_index": 35,
                        "element_index": 0,
                        "state": "decode_rejected",
                        "decode_error": "rejected",
                        "current_src_present": True,
                        "current_src_changed": False,
                        "width_bucket": "129-512",
                        "height_bucket": "129-512",
                    },
                }
                platform_live_qa_guard._validate_decoded_image_failure_evidence(decoded_image_record)
                pending_decoded_image = json.loads(json.dumps(decoded_image_record))
                pending_decoded_image["decoded_image_failure"]["state"] = "decode_pending"
                pending_decoded_image["decoded_image_failure"]["decode_error"] = "none"
                platform_live_qa_guard._validate_decoded_image_failure_evidence(pending_decoded_image)
                invalid_decoded_image = json.loads(json.dumps(decoded_image_record))
                invalid_decoded_image["decoded_image_failure"]["patch_id"] = "1850460852986472?token=x"
                with self.assertRaises(platform_live_qa_guard.GuardError):
                    platform_live_qa_guard._validate_decoded_image_failure_evidence(invalid_decoded_image)
                for failure_id, pair in (
                    ("csp_nonce_rotation", navigation_record),
                    ("patch_owner_sections_slot_1", decoded_image_record),
                    ("patch_owner_sections", decoded_image_record),
                ):
                    bound_payload = json.loads(json.dumps(private_payload))
                    bound_failure = dict(private_failure_by_id["image_csp_hosts"])
                    for optional_name in (
                        "image_inventory_state", "image_inventory",
                        "browser_request_failure_state", "browser_request_failures",
                        "objective_screenshot_state", "objective_screenshot",
                    ):
                        bound_failure.pop(optional_name, None)
                    bound_failure.update({
                        "id": failure_id,
                        "project": "live-desktop",
                        "source_file": None,
                        "source_line": None,
                        "source_column": None,
                        "source_kind": "unavailable",
                        **pair,
                    })
                    bound_payload["failures"] = [bound_failure]
                    platform_live_qa_guard._validate_retained_failure_report(
                        private_report.name,
                        (json.dumps(bound_payload) + "\n").encode("ascii"),
                    )
                legacy_private_payload = json.loads(private_bytes)
                legacy_image_failure = next(
                    item for item in legacy_private_payload["failures"]
                    if item["id"] == "image_csp_hosts"
                )
                del legacy_image_failure["image_inventory_state"]
                del legacy_image_failure["image_inventory"]
                platform_live_qa_guard._validate_retained_failure_report(
                    private_report.name,
                    (json.dumps(legacy_private_payload) + "\n").encode("ascii"),
                )
                invalid_retained_variants = []
                partial_source_location = json.loads(private_bytes)
                source_location_failure = next(
                    item for item in partial_source_location["failures"]
                    if item["id"] == "image_csp_hosts"
                )
                del source_location_failure["source_line"]
                invalid_retained_variants.append(partial_source_location)
                partial_retained = json.loads(private_bytes)
                partial_image_failure = next(
                    item for item in partial_retained["failures"]
                    if item["id"] == "image_csp_hosts"
                )
                del partial_image_failure["image_inventory"]
                invalid_retained_variants.append(partial_retained)
                wrong_id_retained = json.loads(private_bytes)
                wrong_id_failure = next(
                    item for item in wrong_id_retained["failures"]
                    if item["id"] == "image_csp_hosts"
                )
                wrong_id_failure["id"] = "patch_owner_sections"
                invalid_retained_variants.append(wrong_id_retained)
                unknown_field_retained = json.loads(private_bytes)
                unknown_field_retained["failures"][0]["unexpected"] = "private"
                invalid_retained_variants.append(unknown_field_retained)
                for invalid_retained in invalid_retained_variants:
                    with self.assertRaises(platform_live_qa_guard.GuardError):
                        platform_live_qa_guard._validate_retained_failure_report(
                            private_report.name,
                            (json.dumps(invalid_retained) + "\n").encode("ascii"),
                        )
                for sensitive_value in (
                    b"private pageerror text",
                    b"token=private",
                    b"12345",
                    b"https://old-sparky.com",
                    b"abcdefghijklm.js:12:34",
                ):
                    self.assertNotIn(sensitive_value, private_bytes)

                with self.assertRaises(platform_live_qa_guard.BrowserFailureReportUnavailable) as repeated:
                    platform_live_qa_guard.public_browser_counts_line(
                        gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                    )
                self.assertEqual(repeated.exception.count_line, public_line)
                self.assertEqual(private_report.read_bytes(), private_bytes)

                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.remove_public_browser_gate(gate)
                self.assertFalse(gate.exists())
                self.assertEqual(private_report.read_bytes(), private_bytes)

                diagnostic_directory = secret / "diagnostics"
                now = time.time()
                os.utime(private_report, (now + 5, now + 5))
                old_name = "public-live-qa.00000000.failure-v1.json"
                for index in range(10):
                    old_gate = f"public-live-qa.{index:08d}"
                    record = {
                        "id": "chromium_sandbox",
                        "project": "live-desktop",
                        "status": "failed",
                        "attempt": 1,
                        "source_file": "tests/support/live-qa-sandbox.ts",
                        "source_line": 2,
                        "source_column": 3,
                        "source_kind": "assertion",
                    }
                    old_payload = {
                        "schema": 1,
                        "gate": old_gate,
                        "source_sha": source_sha,
                        "app_sha": app_sha,
                        "marker_sha256": marker_sha,
                        "payload_manifest_sha256": "f" * 64,
                        "payload_tree_sha256": "d" * 64,
                        "observed_at": "2026-10-20T00:00:00Z",
                        "run_status": "failed",
                        "failures": [record],
                    }
                    old_path = diagnostic_directory / f"{old_gate}.failure-v1.json"
                    old_path.write_text(json.dumps(old_payload) + "\n", encoding="ascii")
                    old_path.chmod(0o600)
                os.utime(
                    diagnostic_directory / old_name,
                    (now - 8 * 24 * 60 * 60, now - 8 * 24 * 60 * 60),
                )
                platform_live_qa_guard._prune_browser_failure_diagnostics(reserve_slots=1)
                retained_names = os.listdir(diagnostic_directory)
                self.assertLessEqual(len(retained_names), 9)
                self.assertIn(private_report.name, retained_names)
                self.assertNotIn(old_name, retained_names)

                def write_identity_only_gate(name: str, *, invalid_rich: bool = False) -> Path:
                    fallback_gate = self._recreate_diagnostic_gate(run_root, name)
                    fallback_results = fallback_gate / "test-results"
                    fallback_counts = dict(count_payload)
                    (fallback_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).write_text(
                        json.dumps(fallback_counts) + "\n", encoding="ascii"
                    )
                    (fallback_results / platform_live_qa_guard.LIVE_BROWSER_COUNTS_FILE).chmod(0o600)
                    fallback_identities = dict(identities_payload)
                    fallback_identities.update(gate=fallback_gate.name)
                    identity_path = fallback_results / platform_live_qa_guard.LIVE_BROWSER_FAILURE_IDENTITIES_FILE
                    identity_path.write_text(
                        json.dumps(fallback_identities) + "\n", encoding="ascii"
                    )
                    identity_path.chmod(0o600)
                    if invalid_rich:
                        malformed_rich = fallback_results / platform_live_qa_guard.LIVE_BROWSER_FAILURES_FILE
                        malformed_rich.write_bytes(b'{"schema":true}\n')
                        malformed_rich.chmod(0o600)
                    return fallback_gate

                fallback_gate = write_identity_only_gate("public-live-qa.b1c2d3e5")
                platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                    fallback_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with self.assertRaises(platform_live_qa_guard.BrowserFailureCounts):
                    platform_live_qa_guard.public_browser_counts_line(
                        fallback_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                        fail_on_failure_counts=True,
                    )
                fallback_private = diagnostic_directory / f"{fallback_gate.name}.failure-v4.json"
                fallback_bytes = fallback_private.read_bytes()
                fallback_payload = json.loads(fallback_bytes)
                self.assertEqual(fallback_payload["schema"], 4)
                self.assertEqual(fallback_payload["failure_reason"], "rich_report_unavailable")
                self.assertEqual(fallback_payload["source_sha"], source_sha)
                self.assertEqual(fallback_payload["app_sha"], app_sha)
                self.assertEqual(fallback_payload["marker_sha256"], marker_sha)
                self.assertEqual(fallback_payload["failures"], identities_payload["failures"])
                self.assertNotIn(b"private assertion text", fallback_bytes)
                platform_live_qa_guard._validate_retained_failure_report(
                    fallback_private.name, fallback_bytes
                )
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.remove_public_browser_gate(fallback_gate)

                invalid_rich_gate = write_identity_only_gate(
                    "public-live-qa.b1c2d3e7", invalid_rich=True
                )
                platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                    invalid_rich_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with self.assertRaises(platform_live_qa_guard.BrowserFailureCounts):
                    platform_live_qa_guard.public_browser_counts_line(
                        invalid_rich_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                        persist_failure_report=True,
                        fail_on_failure_counts=True,
                    )
                invalid_private = diagnostic_directory / f"{invalid_rich_gate.name}.failure-v4.json"
                self.assertEqual(json.loads(invalid_private.read_bytes())["failure_reason"], "rich_report_unavailable")
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.remove_public_browser_gate(invalid_rich_gate)

                store_failure_gate = write_identity_only_gate("public-live-qa.b1c2d3e6")
                platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                    store_failure_gate,
                    source_sha=source_sha,
                    app_sha=app_sha,
                    marker_sha256=marker_sha,
                )
                with patch.object(
                    platform_live_qa_guard,
                    "_write_all",
                    side_effect=platform_live_qa_guard.GuardError("synthetic private store failure"),
                ):
                    with self.assertRaises(
                        platform_live_qa_guard.BrowserFailureReportUnavailable
                    ) as store_failure:
                        platform_live_qa_guard.public_browser_counts_line(
                            store_failure_gate,
                            source_sha=source_sha,
                            app_sha=app_sha,
                            marker_sha256=marker_sha,
                            persist_failure_report=True,
                            fail_on_failure_counts=True,
                        )
                self.assertEqual(store_failure.exception.failure_reason, "private_store_unavailable")
                self.assertIsNotNone(store_failure.exception.failure_summary_token)
                summary_bytes = base64.urlsafe_b64decode(
                    store_failure.exception.failure_summary_token
                    + "=" * ((4 - len(store_failure.exception.failure_summary_token) % 4) % 4)
                )
                summary_payload = json.loads(summary_bytes)
                self.assertEqual(summary_payload["source_sha"], source_sha)
                self.assertEqual(summary_payload["app_sha"], app_sha)
                self.assertEqual(summary_payload["marker_sha256"], marker_sha)
                self.assertEqual(summary_payload["failures"], [
                    ["csp_nonce_rotation", "live-desktop", "failed", 1],
                    ["image_csp_hosts", "live-webkit-mobile", "failed", 1],
                ])
                self.assertNotIn(b"private assertion text", summary_bytes)
                with patch.object(platform_live_qa_guard, "assert_liveqa_idle"):
                    platform_live_qa_guard.remove_public_browser_gate(store_failure_gate)

                recovery_gate = self._recreate_diagnostic_gate(run_root, gate.name)
                unsafe_store = diagnostic_directory
                unsafe_store.chmod(0o755)
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "metadata"):
                    platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                        recovery_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    )

                retained_directory = secret / "diagnostics-retained"
                unsafe_store.rename(retained_directory)
                unsafe_store.symlink_to(retained_directory, target_is_directory=True)
                with self.assertRaisesRegex(platform_live_qa_guard.GuardError, "metadata"):
                    platform_live_qa_guard.prepare_public_browser_failure_diagnostics(
                        recovery_gate,
                        source_sha=source_sha,
                        app_sha=app_sha,
                        marker_sha256=marker_sha,
                    )

                self.assertEqual(counts_path.exists(), False)
                self.assertTrue(unsafe_store.is_symlink())
                self.assertEqual(
                    (retained_directory / private_report.name).read_bytes(), private_bytes
                )

    @staticmethod
    def _recreate_diagnostic_gate(run_root: Path, name: str) -> Path:
        gate = run_root / name
        gate.mkdir(mode=0o700)
        (gate / "test-results").mkdir(mode=0o700)
        return gate

    def test_live_dispatcher_lock_capability_uses_manifest_bound_canonical_helper(self) -> None:
        successful = SimpleNamespace(returncode=0)
        with patch.object(platform_live_user_qa_dispatch, "_trusted_directory_chain") as chain, \
            patch.object(
                platform_live_user_qa_dispatch,
                "_regular",
                return_value=SimpleNamespace(st_nlink=1),
            ), \
            patch.object(
                platform_live_user_qa_dispatch.subprocess,
                "run",
                return_value=successful,
            ) as run:
            platform_live_user_qa_dispatch._require_release_lock_supervisor()

        chain.assert_called_once_with(platform_live_user_qa_dispatch.TRUSTED_LIVE_QA_ROOT)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["/usr/bin/bash", "-c"])
        self.assertEqual(argv[3], "platform-release-lock-check")
        self.assertEqual(argv[4], str(platform_live_user_qa_dispatch.RELEASE_LOCK))
        self.assertIn("platform_release_lock_supervisor_holds", argv[2])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        self.assertNotIn("flock", argv)
        self.assertEqual(
            run.call_args.kwargs["env"],
            {"HOME": "/root", "LANG": "C.UTF-8", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        )

        with patch.object(platform_live_user_qa_dispatch, "_trusted_directory_chain"), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_regular",
                return_value=SimpleNamespace(st_nlink=1),
            ), \
            patch.object(
                platform_live_user_qa_dispatch.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=1),
            ):
            with self.assertRaisesRegex(RuntimeError, "canonical release lock is not held"):
                platform_live_user_qa_dispatch._require_release_lock_supervisor()

    def test_direct_run_locked_marker_cannot_bypass_canonical_lock_check(self) -> None:
        sha = "a" * 40
        manifest = {
            "files": {
                "platform/tools/platform_workflow_remote_dispatch.py": "b" * 64,
            }
        }
        for arguments in (
            ["run-locked", sha],
            ["run-launch", sha, "https://old-sparky.com", "false", ""],
        ):
            with self.subTest(mode=arguments[0]):
                output = StringIO()
                with patch.object(platform_live_user_qa_dispatch.os, "geteuid", return_value=0), \
                    patch.object(platform_live_user_qa_dispatch, "_verify_install", return_value=manifest), \
                    patch.object(platform_live_user_qa_dispatch, "_load_verified_remote_dispatcher", return_value=object()), \
                    patch.object(platform_live_user_qa_dispatch, "_validate_source_binding_schema"), \
                    patch.object(platform_live_user_qa_dispatch, "_require_release_lock_supervisor", side_effect=RuntimeError("no lock")) as lock_check, \
                    patch.object(platform_live_user_qa_dispatch, "_validate_source_binding_under_lock") as tuple_check, \
                    patch.object(platform_live_user_qa_dispatch.os, "execve") as execve, \
                    patch.dict(os.environ, {"PLATFORM_RELEASE_LOCK_SUPERVISED": "1"}, clear=True), \
                    redirect_stdout(output):
                    self.assertEqual(platform_live_user_qa_dispatch.main(arguments), 1)
                lock_check.assert_called_once_with()
                tuple_check.assert_not_called()
                execve.assert_not_called()
                if arguments[0] == "run-launch":
                    self.assertEqual(
                        output.getvalue(),
                        "LIVE_LAUNCH_STATUS schema=2 status=failed "
                        f"stage=dispatch check=release_lock child_exit=1 source_sha={sha}\n",
                    )
                else:
                    self.assertEqual(
                        output.getvalue(),
                        "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
                        "stage=dispatch check=release_lock stdout_bytes=0 "
                        "stderr_bytes=0 truncated=false child_exit=1\n",
                    )

    def test_live_launch_pre_supervisor_failures_emit_only_closed_stage(self) -> None:
        sha = "a" * 40
        arguments = ["run-launch", sha, "https://old-sparky.com", "false", ""]
        cases = (
            ("source binding", "validation", 2, "_source_binding_context"),
            ("source binding I/O", "validation", 1, "_source_binding_context"),
            ("identity", "identity", 1, "geteuid"),
            ("installed generation", "trusted_generation", 1, "_verify_install"),
            ("installed dispatcher", "trusted_generation", 1, "_load_verified_remote_dispatcher"),
            ("source schema", "validation", 1, "_validate_source_binding_schema"),
            ("release lock", "dispatch", 1, "_require_release_lock_supervisor"),
            ("locked binding", "validation", 1, "_validate_source_binding_under_lock"),
            ("active payload", "trusted_generation", 1, "_read_manifest"),
            ("trusted directory chain", "trusted_generation", 1, "_trusted_directory_chain"),
            ("supervisor metadata", "trusted_generation", 1, "_regular"),
            ("supervisor exec", "dispatch", 1, "execve"),
        )
        check_by_hook = {
            "_source_binding_context": "source_binding",
            "geteuid": "root_uid",
            "_verify_install": "generation_manifest",
            "_load_verified_remote_dispatcher": "trusted_entry",
            "_validate_source_binding_schema": "source_binding_schema",
            "_require_release_lock_supervisor": "release_lock",
            "_validate_source_binding_under_lock": "source_binding_recheck",
            "_read_manifest": "trusted_entry",
            "_trusted_directory_chain": "trusted_entry",
            "_regular": "trusted_entry",
            "execve": "supervisor_exec",
        }

        def _check_for_hook(hook: str) -> str:
            return (
                "source_binding_io"
                if hook == "_source_binding_context"
                and current_case == "source binding I/O"
                else check_by_hook[hook]
            )

        for name, stage, child_exit, failing_hook in cases:
            current_case = name
            with self.subTest(boundary=name):
                output = StringIO()
                with ExitStack() as stack:
                    stack.enter_context(patch.dict(os.environ, {}, clear=True))
                    stack.enter_context(
                        patch.dict(os.environ, {"PLATFORM_RELEASE_LOCK_SUPERVISED": "1"})
                    )
                    stack.enter_context(redirect_stdout(output))
                    stack.enter_context(
                        patch.object(
                            platform_live_user_qa_dispatch.os,
                            "geteuid",
                            return_value=1000 if failing_hook == "geteuid" else 0,
                        )
                    )
                    defaults = {
                        "_source_binding_context": (sha, None, None),
                        "_verify_install": {"files": {}},
                        "_load_verified_remote_dispatcher": object(),
                        "_validate_source_binding_schema": None,
                        "_require_release_lock_supervisor": None,
                        "_validate_source_binding_under_lock": None,
                        "_trusted_directory_chain": None,
                        "_read_manifest": {"payload": "/trusted/payload"},
                        "_regular": SimpleNamespace(st_nlink=1),
                        "execve": None,
                    }
                    for name_to_patch, return_value in defaults.items():
                        target = (
                            platform_live_user_qa_dispatch.os
                            if name_to_patch == "execve"
                            else platform_live_user_qa_dispatch
                        )
                        if name_to_patch == failing_hook:
                            if name == "source binding I/O" or name_to_patch == "execve":
                                exception_type = OSError
                            else:
                                exception_type = RuntimeError
                            kwargs = {"side_effect": exception_type("private detail")}
                        else:
                            kwargs = {"return_value": return_value}
                        stack.enter_context(
                            patch.object(target, name_to_patch, **kwargs)
                        )
                    result = platform_live_user_qa_dispatch.main(arguments)
                self.assertEqual(result, child_exit)
                self.assertEqual(
                    output.getvalue(),
                    "LIVE_LAUNCH_STATUS schema=2 status=failed "
                    f"stage={stage} check={_check_for_hook(failing_hook)} "
                    f"child_exit={child_exit} source_sha={sha}\n",
                )
                self.assertNotIn("private detail", output.getvalue())
                self.assertEqual(
                    platform_workflow_remote_dispatch._parse_live_launch_status(
                        output.getvalue().encode("ascii"),
                        child_status=child_exit,
                        expected_sha=sha,
                    ),
                    ("failed", stage, _check_for_hook(failing_hook), child_exit),
                )

        output = StringIO()
        with patch.object(
            platform_live_user_qa_dispatch,
            "_source_binding_context",
            return_value=(sha, None, None),
        ), redirect_stdout(output):
            result = platform_live_user_qa_dispatch.main(
                ["run-launch", sha, "https://old-sparky.com", "false", "private\nvalue"]
            )
        self.assertEqual(result, 2)
        self.assertEqual(
            output.getvalue(),
            "LIVE_LAUNCH_STATUS schema=2 status=failed "
            f"stage=validation check=input_validation child_exit=2 source_sha={sha}\n",
        )
        self.assertNotIn("private", output.getvalue())
        invalid_sha_output = StringIO()
        with redirect_stdout(invalid_sha_output):
            self.assertEqual(
                platform_live_user_qa_dispatch.main(
                    ["run-launch", "invalid", "https://old-sparky.com", "false", ""]
                ),
                2,
            )
        self.assertEqual(invalid_sha_output.getvalue(), "")

        success_output = StringIO()
        with patch.dict(os.environ, {"PLATFORM_RELEASE_LOCK_SUPERVISED": "1"}, clear=True), \
            patch.object(platform_live_user_qa_dispatch.os, "geteuid", return_value=0), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_source_binding_context",
                return_value=(sha, None, None),
            ), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_verify_install",
                return_value={"files": {}},
            ), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_load_verified_remote_dispatcher",
                return_value=object(),
            ), \
            patch.object(platform_live_user_qa_dispatch, "_validate_source_binding_schema"), \
            patch.object(platform_live_user_qa_dispatch, "_require_release_lock_supervisor"), \
            patch.object(platform_live_user_qa_dispatch, "_validate_source_binding_under_lock"), \
            patch.object(platform_live_user_qa_dispatch, "_trusted_directory_chain"), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_read_manifest",
                return_value={"payload": "/trusted/payload"},
            ), \
            patch.object(
                platform_live_user_qa_dispatch,
                "_regular",
                return_value=SimpleNamespace(st_nlink=1),
            ), \
            patch.object(platform_live_user_qa_dispatch.os, "execve"), \
            redirect_stdout(success_output):
            self.assertEqual(platform_live_user_qa_dispatch.main(arguments), 0)
        self.assertEqual(success_output.getvalue(), "")

    def test_live_launch_status_parser_rejects_malformed_or_duplicate_markers(self) -> None:
        sha = "a" * 40
        valid = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=dispatch "
            f"check=none child_exit=1 source_sha={sha}\n"
        ).encode("ascii")
        for malformed in (
            valid + valid,
            valid + b"unexpected\n",
            valid.replace(b"check=none", b"check=unknown"),
            valid.replace(b"stage=dispatch", b"stage=unknown"),
            valid.replace(b"stage=dispatch", b"stage=trusted_entry"),
            valid.replace(b"stage=dispatch", b"stage=timeout"),
            valid.replace(b"source_sha=" + sha.encode("ascii"), b"source_sha=" + b"b" * 40),
        ):
            with self.subTest(marker=malformed[:80]):
                self.assertIsNone(
                    platform_workflow_remote_dispatch._parse_live_launch_status(
                        malformed,
                        child_status=1,
                        expected_sha=sha,
                    )
                )

    def test_live_dispatcher_imports_under_isolated_no_bytecode_python(self) -> None:
        result = subprocess.run(
            [
                "/usr/bin/python3.12",
                "-I",
                "-B",
                str(TOOLS_ROOT / "platform_live_user_qa_dispatch.py"),
                "invalid-mode",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=10,
            env={"HOME": "/root", "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(result.returncode, 2, result.stderr.decode("utf-8", "replace"))
        self.assertEqual(result.stderr, b"")

    def test_control_email_json_stdin_is_closed_bounded_and_redacted(self) -> None:
        valid = '{"schema":1,"control_email":"Control+qa@example.invalid"}\n'
        stdout = StringIO()
        stderr = StringIO()
        with patch.object(
            platform_workflow_input_guard.sys,
            "stdin",
            TextIOWrapper(BytesIO(valid.encode("ascii")), encoding="ascii"),
        ), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(
                platform_workflow_input_guard.main(["control-email-json-stdin"]),
                0,
            )
        self.assertEqual(stdout.getvalue(), "control+qa@example.invalid\n")
        self.assertEqual(stderr.getvalue(), "")

        invalid_payloads = (
            '{"schema":1,"control_email":"private@example.invalid","extra":0}\n',
            '{"schema":1,"schema":1,"control_email":"private@example.invalid"}\n',
            '{"schema":true,"control_email":"private@example.invalid"}\n',
            '{"schema":1,"control_email":"bad;id@example.invalid"}\n',
            "{" + " " * 1_024 + "}\n",
        )
        for raw in invalid_payloads:
            with self.subTest(length=len(raw)):
                stdout = StringIO()
                stderr = StringIO()
                with patch.object(
                    platform_workflow_input_guard.sys,
                    "stdin",
                    TextIOWrapper(BytesIO(raw.encode("ascii")), encoding="ascii"),
                ), redirect_stdout(stdout), redirect_stderr(stderr):
                    self.assertEqual(
                        platform_workflow_input_guard.main(
                            ["control-email-json-stdin"]
                        ),
                        2,
                    )
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), "workflow input is invalid\n")
                self.assertNotIn("private@example.invalid", stderr.getvalue())

    def test_cpu_diagnostic_dispatch_uses_closed_canonical_stdin(self) -> None:
        prepare = {
            "schema": 1,
            "operation": "prepare",
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "workload": "authenticated_workspace_read_pair_v1",
            "off_start_ms": 60_000,
            "off_end_ms": 80_000,
            "on_start_ms": 85_000,
            "on_end_ms": 105_000,
        }
        cleanup = {"schema": 1, "operation": "cleanup", "run_id": "a" * 32}
        for payload in (prepare, cleanup):
            raw = json.dumps(
                payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ) + "\n"
            stdout = StringIO()
            stderr = StringIO()
            with (
                patch.object(
                    platform_workflow_remote_dispatch.sys,
                    "stdin",
                    TextIOWrapper(BytesIO(raw.encode("ascii")), encoding="ascii"),
                ),
                patch.object(
                    platform_workflow_remote_dispatch,
                    "_run_cpu_diagnostic_plan",
                    return_value=0,
                ) as invoke,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["cpu-diagnostic-plan"]), 0
                )
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(invoke.call_args.args[0], payload)
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")

        for malformed in (
            b'{"schema":1,"schema":1,"operation":"cleanup","run_id":"' + b"a" * 32 + b'"}\n',
            b'{"schema":1,"operation":"cleanup","run_id":"' + b"a" * 32 + b'","extra":true}\n',
            b'{"schema":1,"operation":"prepare","run_id":"' + b"a" * 32 + b'","source_sha":"' + b"b" * 40 + b'","workload":"authenticated_workspace_read_pair_v1","off_start_ms":60000,"off_end_ms":80000,"on_start_ms":85000,"on_end_ms":105000,"release_slug":"caller"}\n',
        ):
            stdout = StringIO()
            stderr = StringIO()
            with (
                patch.object(
                    platform_workflow_remote_dispatch.sys,
                    "stdin",
                    TextIOWrapper(BytesIO(malformed), encoding="ascii"),
                ),
                patch.object(
                    platform_workflow_remote_dispatch, "_run_cpu_diagnostic_plan"
                ) as invoke,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["cpu-diagnostic-plan"]), 2
                )
            invoke.assert_not_called()
            self.assertEqual(stderr.getvalue(), "remote workflow input is invalid\n")

        rows = []
        for service, phase, targets, cpu_ns in (
            ("api", "off", 2, 4_000_000_000),
            ("api", "on", 2, 4_200_000_000),
            ("web", "off", 1, 1_000_000_000),
            ("web", "on", 1, 1_100_000_000),
        ):
            rows.append({
                "service": service, "phase": phase, "expected_targets": targets,
                "observed_targets": targets, "event_count": targets, "cpu_ns": cpu_ns,
                "window_ms_min": 20_000, "window_ms_max": 20_000,
                "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                "duplicate_count": 0, "timing_complete": True,
            })
        complete_helper_result = {
            "status": "expired_plans_removed", "service_count": 2,
            "workload": "authenticated_workspace_read_pair_v1",
            "usage_status": "complete", "usage_reason": "none", "usage_rows": rows,
            "profile_status": "complete", "profile_reason": "none",
            "profile_rejections": _profile_rejections(),
            "profile_rows": [
                {
                    "service": "api", "expected_targets": 2, "observed_targets": 2,
                    "event_count": 2, "timer": "thread_cpu", "observation_unit": "calls",
                    "total_cpu_us": 2_000_000, "sample_count": None,
                    "sample_class_counts": None,
                    "function_details": {
                        "top_self": [], "top_cumulative": [], "top_samples": [],
                        "mapped_self_cpu_us": 0, "mapped_sample_count": 0,
                    },
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "categories": [{
                        "category": "repo.get_current_user", "cpu_us": 50_000,
                        "observations": 100,
                    }],
                },
                {
                    "service": "web", "expected_targets": 1, "observed_targets": 1,
                    "event_count": 1, "timer": "v8_cpu", "observation_unit": "samples",
                    "total_cpu_us": 1_000_000, "sample_count": 100,
                    "sample_class_counts": {
                        "idle": 0, "garbage_collector": 0, "program": 0,
                        "unmapped_busy": 100, "known_category": 0, "unclassified": 0,
                    },
                    "function_details": {
                        "top_self": [], "top_cumulative": [], "top_samples": [],
                        "mapped_self_cpu_us": 0, "mapped_sample_count": 0,
                    },
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "categories": [{"category": "other", "cpu_us": 1_000_000, "observations": 100}],
                },
            ],
            "memory_status": "incomplete", "memory_reason": "incomplete",
            "cgroup_memory_status": "unknown",
            "cgroup_memory_reason": "hierarchy_unavailable", "memory_rows": [],
        }
        helper_result = {
            "status": "expired_plans_removed", "service_count": 0, "workload": None,
            "usage_status": "unavailable", "usage_reason": "missing", "usage_rows": [],
            "profile_status": "unavailable", "profile_reason": "missing", "profile_rows": [],
            "profile_rejections": _profile_rejections("not_started"),
            "memory_status": "unavailable", "memory_reason": "unavailable", "memory_rows": [],
            "cgroup_memory_status": "unknown",
            "cgroup_memory_reason": "hierarchy_unavailable",
        }
        real_popen = subprocess.Popen

        def invoke_with_helper_result(result: dict[str, object]) -> tuple[int, str]:
            helper_json = (
                "CPU_DIAGNOSTIC_PLAN "
                + json.dumps(result, sort_keys=True, separators=(",", ":"))
                + "\n"
            )

            def fake_popen(command, **kwargs):
                self.assertEqual(
                    command,
                    [
                        platform_workflow_remote_dispatch.SUDO, "-n", "--",
                        platform_workflow_remote_dispatch.SYSTEM_PYTHON, "-I", "-B",
                        str(platform_workflow_remote_dispatch.CPU_DIAGNOSTIC_PLAN_HELPER),
                        "cleanup-stdin",
                    ],
                )
                return real_popen(
                    [sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.stdout.write(" + repr(helper_json) + ")"],
                    **kwargs,
                )

            stdout = StringIO()
            with (
                patch.object(platform_workflow_remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(platform_workflow_remote_dispatch.subprocess, "Popen", side_effect=fake_popen),
                redirect_stdout(stdout),
            ):
                status = platform_workflow_remote_dispatch._run_cpu_diagnostic_plan(cleanup)
            return status, stdout.getvalue()

        dispatch_status, dispatch_output = invoke_with_helper_result(helper_result)
        self.assertEqual(dispatch_status, 0)
        self.assertTrue(dispatch_output.startswith("CPU_DIAGNOSTIC_PLAN "))
        projected = json.loads(dispatch_output.removeprefix("CPU_DIAGNOSTIC_PLAN "))
        self.assertEqual(projected["service_count"], 0)
        self.assertIsNone(projected["workload"])
        self.assertEqual(projected["usage_status"], "unavailable")
        self.assertEqual(projected["usage_rows"], [])
        self.assertEqual(projected["profile_status"], "unavailable")
        self.assertEqual(projected["profile_rows"], [])

        dispatch_status, dispatch_output = invoke_with_helper_result(complete_helper_result)
        self.assertEqual(dispatch_status, 0, dispatch_output)
        self.assertTrue(dispatch_output.startswith("CPU_DIAGNOSTIC_PLAN "))
        projected = json.loads(dispatch_output.removeprefix("CPU_DIAGNOSTIC_PLAN "))
        self.assertEqual(projected["usage_rows"], rows)

        # The producer reports signed endpoint lag; negative values are valid
        # when the final retained sample interval ends before the ON edge.
        for signed_lag in (-1, -250):
            signed_profile = json.loads(json.dumps(complete_helper_result))
            for profile_row in signed_profile["profile_rows"]:
                profile_row["start_lag_ms_min"] = 0
                profile_row["start_lag_ms_max"] = 0
                profile_row["elapsed_ms_min"] = 20_000 + signed_lag
                profile_row["elapsed_ms_max"] = 20_000 + signed_lag
                profile_row["end_lag_ms_min"] = signed_lag
                profile_row["end_lag_ms_max"] = signed_lag
            signed_status, signed_output = invoke_with_helper_result(signed_profile)
            self.assertEqual(signed_status, 0, signed_output)
            signed_projected = json.loads(
                signed_output.removeprefix("CPU_DIAGNOSTIC_PLAN "),
            )
            self.assertEqual(
                [row["end_lag_ms_min"] for row in signed_projected["profile_rows"]],
                [signed_lag, signed_lag],
            )

        def assert_cleanup_failure_marker(output: str, *, stage: str) -> None:
            self.assertTrue(output.startswith("CPU_DIAGNOSTIC_PLAN_FAILURE "))
            self.assertTrue(output.endswith("\n"))
            self.assertLessEqual(
                len(output.encode("ascii")),
                platform_workflow_remote_dispatch.CPU_DIAGNOSTIC_FAILURE_CAP,
            )
            marker = json.loads(output.removeprefix("CPU_DIAGNOSTIC_PLAN_FAILURE "))
            self.assertEqual(set(marker), {
                "schema", "stage", "child_return_code", "child_stdout_shape",
                "child_stdout_bytes",
            })
            self.assertIs(type(marker["schema"]), int)
            self.assertEqual(marker["schema"], 1)
            self.assertIs(type(marker["stage"]), str)
            self.assertEqual(marker["stage"], stage)
            self.assertIs(type(marker["child_return_code"]), int)
            self.assertEqual(marker["child_return_code"], 0)
            self.assertIs(type(marker["child_stdout_shape"]), str)
            self.assertEqual(marker["child_stdout_shape"], "single_line")
            self.assertIs(type(marker["child_stdout_bytes"]), int)
            self.assertGreater(marker["child_stdout_bytes"], 0)
            self.assertLessEqual(
                marker["child_stdout_bytes"],
                platform_workflow_remote_dispatch.CPU_DIAGNOSTIC_OUTPUT_CAP,
            )

        for row_index, field, invalid_lag in (
            (1, "end_lag_ms_min", -251),
            (1, "end_lag_ms_max", 251),
            (1, "end_lag_ms_min", False),
            (1, "start_lag_ms_min", -1),
            (1, "total_cpu_us", -1),
        ):
            invalid_lag_profile = json.loads(json.dumps(complete_helper_result))
            invalid_lag_profile["profile_rows"][row_index][field] = invalid_lag
            bad_status, bad_output = invoke_with_helper_result(invalid_lag_profile)
            self.assertEqual(bad_status, 2)
            assert_cleanup_failure_marker(bad_output, stage="profile_rows")

        real_popen = subprocess.Popen

        def invoke_refusal(line: bytes) -> tuple[int, str]:
            def fake_popen(command, **kwargs):
                self.assertEqual(
                    command,
                    [
                        platform_workflow_remote_dispatch.SUDO, "-n", "--",
                        platform_workflow_remote_dispatch.SYSTEM_PYTHON, "-I", "-B",
                        str(platform_workflow_remote_dispatch.CPU_DIAGNOSTIC_PLAN_HELPER),
                        "prepare-stdin",
                    ],
                )
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    f"sys.stdout.buffer.write({line!r}); "
                    "sys.stderr.write('PRIVATE_SENTINEL'); sys.exit(2)"
                )
                return real_popen([sys.executable, "-c", script], **kwargs)

            stdout = StringIO()
            stderr = StringIO()
            with (
                patch.object(platform_workflow_remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(platform_workflow_remote_dispatch.subprocess, "Popen", side_effect=fake_popen),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                status = platform_workflow_remote_dispatch._run_cpu_diagnostic_plan(prepare)
            self.assertNotIn("PRIVATE_SENTINEL", stdout.getvalue() + stderr.getvalue())
            self.assertEqual(stderr.getvalue(), "")
            return status, stdout.getvalue()

        refusal_status, refusal_output = invoke_refusal(
            b"CPU_DIAGNOSTIC_PLAN status=refused class=PlanError\n"
        )
        self.assertEqual(refusal_status, 2)
        self.assertEqual(
            refusal_output,
            "CPU_DIAGNOSTIC_PLAN status=refused class=PlanError\n",
        )
        bad_refusal_status, bad_refusal_output = invoke_refusal(
            b"CPU_DIAGNOSTIC_PLAN status=refused class=PrivateError\n"
        )
        self.assertEqual(bad_refusal_status, 2)
        self.assertEqual(bad_refusal_output, "")

        duplicate_result = dict(complete_helper_result)
        duplicate_rows = [dict(row) for row in rows]
        duplicate_rows[0]["duplicate_count"] = 1
        duplicate_result["usage_rows"] = duplicate_rows
        bad_status, bad_output = invoke_with_helper_result(duplicate_result)
        self.assertEqual(bad_status, 2)
        assert_cleanup_failure_marker(bad_output, stage="usage_aggregate")
        private_label = dict(complete_helper_result)
        private_profiles = [dict(row) for row in complete_helper_result["profile_rows"]]
        private_profiles[0]["categories"] = [{
            "category": "raw_function_name", "cpu_us": 1, "observations": 1,
        }]
        private_label["profile_rows"] = private_profiles
        bad_status, bad_output = invoke_with_helper_result(private_label)
        self.assertEqual(bad_status, 2)
        assert_cleanup_failure_marker(bad_output, stage="profile_categories")
        self.assertNotIn("raw_function_name", bad_output)

    def test_cpu_python_helper_accepts_read_only_release_script_shape(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tools_dir = Path(directory) / "tools"
            tools_dir.mkdir()
            helper = tools_dir / "platform_cpu_diagnostic_plan.py"
            helper.write_text("# immutable helper fixture\n", encoding="ascii")
            helper.chmod(0o644)
            real_lstat = Path.lstat

            def root_shaped_lstat(path: Path):
                actual = real_lstat(path)
                if path != helper:
                    return actual
                return SimpleNamespace(
                    st_mode=actual.st_mode,
                    st_uid=0,
                    st_gid=0,
                    st_nlink=1,
                )

            def accepted(mode: int, *, uid: int = 0, gid: int = 0,
                         nlink: int = 1, file_type: int = stat.S_IFREG) -> bool:
                with patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_dir):
                    with patch.object(
                        Path,
                        "lstat",
                        return_value=SimpleNamespace(
                            st_mode=file_type | mode,
                            st_uid=uid,
                            st_gid=gid,
                            st_nlink=nlink,
                        ),
                    ):
                        return platform_workflow_remote_dispatch._trusted_python_helper(helper)

            with patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_dir), \
                 patch.object(Path, "lstat", root_shaped_lstat):
                self.assertTrue(platform_workflow_remote_dispatch._trusted_python_helper(helper))
            self.assertFalse(accepted(0o644, uid=1000))
            self.assertFalse(accepted(0o644, gid=1000))
            self.assertFalse(accepted(0o644, nlink=2))
            self.assertFalse(accepted(0o664))
            self.assertFalse(accepted(0o200))
            self.assertFalse(accepted(0o644, file_type=stat.S_IFLNK))
            with patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_dir.parent):
                self.assertFalse(platform_workflow_remote_dispatch._trusted_python_helper(helper))

    def test_cpu_python_helper_runs_real_0644_file_through_fixed_interpreter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tools_dir = root / "tools"
            tools_dir.mkdir()
            helper = tools_dir / "platform_cpu_diagnostic_plan.py"
            helper.write_text(
                "import sys\n"
                "sys.stdin.buffer.read()\n"
                "sys.stdout.write('CPU_DIAGNOSTIC_PLAN {\\\"api_target_count\\\":2,\\\"release_slug\\\":\\\"release-123456789012\\\",\\\"status\\\":\\\"prepared\\\",\\\"web_target_count\\\":1}\\n')\n",
                encoding="ascii",
            )
            helper.chmod(0o644)
            sudo_shim = root / "sudo-shim"
            sudo_shim.write_text(
                "#!/bin/sh\n"
                "[ \"$1\" = -n ] && [ \"$2\" = -- ] || exit 125\n"
                "shift 2\nexec \"$@\"\n",
                encoding="ascii",
            )
            sudo_shim.chmod(0o755)
            real_lstat = Path.lstat

            def root_shaped_lstat(path: Path):
                actual = real_lstat(path)
                if path != helper:
                    return actual
                return SimpleNamespace(
                    st_mode=actual.st_mode, st_uid=0, st_gid=0, st_nlink=1
                )

            payload = {
                "schema": 1, "operation": "prepare", "run_id": "a" * 32,
                "source_sha": "b" * 40, "workload": "authenticated_workspace_read_pair_v1",
                "off_start_ms": 60_000, "off_end_ms": 80_000,
                "on_start_ms": 85_000, "on_end_ms": 105_000,
            }
            stdout = StringIO()
            real_popen = subprocess.Popen
            children = []

            def checked_popen(command, **kwargs):
                try:
                    child = real_popen(command, **kwargs)
                    children.append(child)
                    return child
                except OSError as exc:
                    raise AssertionError(type(exc).__name__) from None

            with (
                patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_dir),
                patch.object(platform_workflow_remote_dispatch, "CPU_DIAGNOSTIC_PLAN_HELPER", helper),
                patch.object(platform_workflow_remote_dispatch, "SUDO", str(sudo_shim)),
                patch.object(Path, "lstat", root_shaped_lstat),
                patch.object(platform_workflow_remote_dispatch.subprocess, "Popen", side_effect=checked_popen),
                redirect_stdout(stdout),
            ):
                status = platform_workflow_remote_dispatch._run_cpu_diagnostic_plan(payload)
                self.assertEqual(
                    status, 0,
                    f"stdout={stdout.getvalue()!r} child_rc={[child.returncode for child in children]!r}",
                )
            self.assertEqual(len(children), 1)
            self.assertEqual(children[0].returncode, 0)
            self.assertEqual(
                stdout.getvalue(),
                "CPU_DIAGNOSTIC_PLAN status=prepared targets=3 release_slug=release-123456789012\n",
            )

    def _check_private_fixture_supervisor(self, source: str) -> None:
        normalize = source.index('if [[ -z "$fixture_kind" ]]; then')
        decision = source.index("private_ready=0\n")
        arguments = source.index("fixture_source_binding_args=(--runner-sha")
        script = "\n".join((
            "set -eu",
            "control_email=fixture-control@example.invalid",
            source[normalize:source.index("\nfi", normalize) + 3],
            source[decision:source.index('\nif [[ "$fixture_kind" == "cpu_diagnostic_only_v1"', decision)],
            source[arguments:source.index("\nset +e", arguments)],
            '[[ "${fixture_source_binding_args[*]}" != *"$control_email"* ]]',
            '[[ "$private_ready" == "$expected" ]]',
            'if [[ "$expected" == 1 ]]; then',
            '  [[ "$fixture_stdin" == "$control_email" ]]',
            '  [[ "${fixture_source_binding_args[*]}" == "--runner-sha $target_sha --private-ready $run_id $run_attempt $input_handoff_sha256" ]]',
            'else',
            '  [[ "${fixture_source_binding_args[*]}" != *--private-ready* ]]',
            '  [[ "$fixture_kind" == "$LIFECYCLE_KIND" || -z "$fixture_stdin" ]]',
            'fi',
        ))
        env = {
            "fixture_kind": "", "fixture_schedule": "", "timeout_diagnostics": "false",
            "target_sha": "a" * 40, "run_id": "456", "run_attempt": "1",
            "source_binding_b64": "", "input_handoff_sha256": "b" * 64,
            "confirmation": "external", "EXTERNAL_CONFIRMATION": "external",
            "LIFECYCLE_KIND": "tournament_lifecycle_10k_v1", "expected": "1",
        }
        for overrides, status in (
            ({}, 0), ({"fixture_kind": "external_load"}, 0),
            ({"run_attempt": ""}, 1), ({"run_attempt": "2"}, 1), ({"input_handoff_sha256": ""}, 1),
            ({"fixture_schedule": "read-mix-concurrency-ramp-v1", "expected": "0"}, 0),
            ({"timeout_diagnostics": "true", "expected": "0"}, 0),
            ({"fixture_kind": "cpu_diagnostic_only_v1", "expected": "0"}, 0),
            ({"fixture_kind": "ssr_capacity_diagnostic_v1", "expected": "0"}, 0),
            ({"fixture_kind": env["LIFECYCLE_KIND"], "expected": "0"}, 0),
        ):
            result = subprocess.run(["bash", "-c", script], env={**env, **overrides}, capture_output=True)
            self.assertEqual(result.returncode, status, overrides)
            self.assertNotIn(b"fixture-control", result.stdout + result.stderr)
        self.assertIn('2>&1 <<< "$fixture_stdin"', source)
        self.assertIn('if [[ "$private_ready" != "1" ]]; then\n  install -d -o root -g root -m 0700 "$external_vote_root"', source)
        self.assertIn('if ! record_progress "fixture_setup_requested" false && [[ "$private_ready" == "1" ]]', source)
        cleanup = (PLATFORM_ROOT / "tools/platform_production_retained_load_cleanup_qa.sh").read_text()
        scanner = cleanup.index('--verify-no-active-run "$load_run_id"')
        guarded = cleanup.index('if [[ "$private_attempt" == "1" ]]; then\n    run_external_vote_recovery')
        self.assertLess(cleanup.index('if [[ "$private_attempt" == "1" || -f'), scanner)
        self.assertLess(cleanup.index('|| -e "$run_root/external-vote" || -L "$run_root/external-vote"'), scanner)
        self.assertLess(scanner, guarded)
        self.assertLess(guarded, cleanup.index('if [[ -f "$private_empty" && ! -L "$private_empty" ]]'))
        self.assertIn('if [[ "$run_root_uid" == "0" && "$private_attempt" == "0" ]]', cleanup)
        zero = cleanup.index("elif (( profile_count == 0 )); then")
        no_process = cleanup.index('--verify-no-active-run "$load_run_id"', zero)
        recovery = cleanup.index("run_external_vote_recovery", no_process)
        witness = cleanup.index('[[ -f "$partial_empty" && ! -L "$partial_empty" ]] || exit 1', recovery)
        self.assertLess(witness, cleanup.index("partial_root=1", zero))
        self.assertLess(witness, cleanup.index('rm -rf -- "$run_root"'))
        self.assertIn('recovery_profile="external-vote"', cleanup[no_process:recovery])
        self.assertNotIn("mkdir", cleanup[zero:witness])
        self._check_private_cleanup_source(cleanup)
        failure = source.index("Typed fixture abort binding could not be published safely.")
        rejected = source.index("qa_status=1", failure)
        export = source.index('if [[ "$qa_status" == "0" ]]; then\n    install ', rejected)
        observer = source.index('if [[ "$qa_status" == "0" && -n "$fixture_marker" ]]', export)
        ready = source.index('if [[ "$qa_status" == "0" ]]; then\n    : > "$external_vote_ready"', observer)
        self.assertLess(ready, source.index("PRODUCTION_EXTERNAL_LOAD_READY="))
        selection = source.index("shopt -s nullglob\nsummaries=")
        select_summary = source[selection:source.index('\nif [[ "$progress_enabled"', selection)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary = root / "external-vote" / "matrix-summary.json"
            summary.parent.mkdir()
            options = {
                "private_ready": "1", "qa_status": "1", "run_root": directory,
                "external_vote_summary": str(summary),
            }
            for existing in (False, True):
                if existing:
                    summary.write_text("unchanged", encoding="ascii")
                result = subprocess.run(
                    ["bash", "-c", "set -eu\n" + select_summary + '\n[[ "$summary_path" == "$external_vote_summary" ]]'],
                    env=options, capture_output=True,
                )
                self.assertEqual(result.returncode, int(existing))
                self.assertFalse((root / "matrix-summary.json").exists())
                self.assertEqual(summary.exists(), existing)
            self.assertEqual(summary.read_text(encoding="ascii"), "unchanged")

    def _check_private_cleanup_source(self, cleanup: str) -> None:
        start = cleanup.index("\nimport hashlib\n", cleanup.index("# Authenticate the original run"))
        code = compile(cleanup[start:cleanup.index("\nPY\n", start)], "private-cleanup-source", "exec")
        sha = "a" * 40
        argv = ["-", "/synthetic/gha-456", "456", sha, sha, "", "1"]
        attempt = {
            "external_run_id": "456", "external_run_attempt": "1",
            "runner_sha": sha, "app_target_sha": sha, "source_binding_sha256": None,
        }
        progress = {"source_sha": sha, "run_id": "456", "run_attempt": "1", "profile_id": "external-vote"}
        guard = SimpleNamespace(_closed_root_json=Mock())
        verifier = SimpleNamespace(validate_active_runtime_binding_argument=Mock())
        with (
            patch.object(sys, "path", list(sys.path)), patch.object(sys, "argv", argv),
            patch.dict(sys.modules, {"platform_abort_retained_load": guard, "platform_noop_source_binding": verifier}),
        ):
            for record, observed in (
                (None, progress), ({**attempt, "external_run_attempt": "2"}, progress),
                ({**attempt, "runner_sha": "f" * 40}, progress), (attempt, None),
                (attempt, {**progress, "run_attempt": "3"}), (attempt, {**progress, "run_id": "44"}),
            ):
                guard._closed_root_json.side_effect = [record, observed]
                with self.assertRaises(SystemExit):
                    exec(code, {})
            guard._closed_root_json.side_effect = [attempt, progress]
            exec(code, {})
            verifier.validate_active_runtime_binding_argument.assert_not_called()
            argv[-1] = "0"
            guard._closed_root_json.side_effect = [None, progress]
            exec(code, {})
            for record, observed in ((attempt, progress), (None, {**progress, "source_sha": "f" * 40})):
                guard._closed_root_json.side_effect = [record, observed]
                with self.assertRaises(SystemExit):
                    exec(code, {})
            argv[4:] = ["d" * 40, "fixture-only", "1"]
            binding = {"app_target_sha": argv[4], "runner_sha": sha}
            verifier.validate_active_runtime_binding_argument.return_value = binding
            canonical = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("ascii")
            attempt.update(app_target_sha=argv[4], source_binding_sha256=hashlib.sha256(canonical).hexdigest())
            guard._closed_root_json.side_effect = [attempt, progress]
            exec(code, {})
            verifier.validate_active_runtime_binding_argument.assert_called_once_with("fixture-only", expected_runner_sha=sha)
            guard._closed_root_json.side_effect = [{**attempt, "source_binding_sha256": "f" * 64}, progress]
            with self.assertRaises(SystemExit):
                exec(code, {})

    def _check_private_fixture_binding(self, source: str) -> None:
        from tools import platform_abort_retained_load as abort

        def root_owned(record):
            fields = list(record)
            fields[4] = fields[5] = 0
            return os.stat_result(fields)

        def write(path: Path, payload: dict, *, padding: int = 0) -> None:
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
            path.write_bytes(raw + b" " * padding + b"\n")
            path.chmod(0o600)

        lstat, fstat = Path.lstat, os.fstat
        sha, marker = "a" * 40, "preprod123456789012abcd"
        ids = [f"00000000-0000-4000-8000-{index:012d}" for index in range(15)]
        slug = f"wb01-{marker[-10:]}-exter"
        begin = source.index("\nimport hashlib\n", source.index("write_fixture_summary()"))
        publish = compile(source[begin:source.index("\nPY\n", begin)], "publish-private-binding", "exec")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "gha-456"
            root.mkdir(mode=0o700)
            vote = root / "external-vote"
            vote.mkdir(mode=0o700)
            manifest_path = vote / "manifest.json"
            report_path = vote / "external-vote.json"
            receipt = root / "diagnostic-abort-binding.json"
            report = {
                "mode": "write-burst", "marker": marker, "origin_class": "production_origin",
                "runner_sha": sha, "app_target_sha": sha, "source_binding_sha256": None,
                "report_path": str(report_path), "passed": True, "tournament_visibility": "invite_only",
                "invite_code_present": True, "requested_users": 14, "created_users": 14,
                "tournament_ids": ids[:1], "user_ids": ids[1:],
                "external_vote": {
                    "fixture_kind": "external_ready_private_v1", "tournament_count": 1,
                    "users_per_tournament": 14, "manifest_user_count": 14,
                    "measurement_origin": "https://old-sparky.com", "preparation_origin": "http://127.0.0.1:8010",
                },
            }
            manifest = {
                "schema": 2, "purpose": "external_ready_vote", "origin": "https://old-sparky.com",
                "marker": marker, "runner_sha": sha, "app_target_sha": sha, "source_binding": None,
                "source_binding_sha256": None, "created_at": "2026-01-01T00:00:00+00:00",
                "session_cookie_name": "session", "csrf_cookie_name": "csrf",
                "tournaments": [{"id": ids[0], "slug": slug, "user_count": 14}],
                "users": [{"user_id": uid, "tournament_slug": slug, "session_token": "fixture",
                           "csrf_token": "fixture"} for uid in ids[1:]],
            }
            argv = ["-", str(root), str(manifest_path), "456", "2", sha, sha, "b" * 64, "external_load", "1", "14"]
            write(report_path, report)
            with (
                patch.object(abort, "RUN_ROOT_BASE", Path(directory)),
                patch.object(Path, "lstat", lambda path: root_owned(lstat(path))),
                patch.object(os, "fstat", lambda fd: root_owned(fstat(fd))),
                patch.object(sys, "argv", argv), patch.object(sys, "path", list(sys.path)),
                patch.dict(sys.modules, {"platform_abort_retained_load": abort}),
            ):
                for bad in (
                    {"users": list(reversed(manifest["users"]))}, {"source_binding": {}},
                    {"fixture_schedule": "read-mix-concurrency-ramp-v1"}, {"runner_sha": "f" * 40},
                ):
                    write(manifest_path, {**manifest, **bad})
                    with self.assertRaises(SystemExit):
                        exec(publish, {})
                    self.assertFalse(receipt.exists())
                write(manifest_path, manifest, padding=1_048_576)
                exec(publish, {})
                binding = abort._diagnostic_abort_binding("456", "2", sha)
                self.assertIsNotNone(binding)
                self.assertEqual(binding["fixture_report_sha256"], hashlib.sha256(report_path.read_bytes()).hexdigest())
                self.assertEqual(binding["fixture_manifest_sha256"], hashlib.sha256(manifest_path.read_bytes()).hexdigest())
                self.assertIsNone(abort._diagnostic_abort_binding("456", "1", sha))
                self.assertIsNone(abort._diagnostic_abort_binding("456", "2", "d" * 40))
                write(manifest_path, manifest)
                self.assertIsNone(abort._diagnostic_abort_binding("456", "2", sha))
                manifest_path.unlink()
                self.assertEqual(abort._diagnostic_abort_binding("456", "2", sha), binding)
                for change in ({"passed": False}, {"created_users": 0}, {"tournament_visibility": "public"},
                               {"user_ids": list(reversed(ids[1:]))}):
                    write(report_path, {**report, **change})
                    self.assertIsNone(abort._diagnostic_abort_binding("456", "2", sha))
                report_path.unlink()
                self.assertIsNone(abort._diagnostic_abort_binding("456", "2", sha))

    def test_external_fixture_forwards_control_identity_only_on_stdin(self) -> None:
        class CapturedInput:
            def __init__(self) -> None:
                self.data = b""
                self.closed = False

            def write(self, value: bytes) -> int:
                self.data += value
                return len(value)

            def flush(self) -> None:
                return None

            def close(self) -> None:
                self.closed = True

        class FailingInput(CapturedInput):
            def write(self, value: bytes) -> int:
                raise OSError("private control pipe failed")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            helper = root / "platform_production_external_fixture_qa.sh"
            helper.write_text("#!/bin/sh\n", encoding="ascii")
            helper.chmod(0o755)
            child = Mock(pid=1234)
            child.stdin = CapturedInput()
            payload = {
                "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
                "schema": "1",
                "target_sha": "a" * 40,
                "control_email": "control@example.invalid",
                "setup_concurrency": "8",
                "run_id": "123456",
                "profile": "external-vote",
                "tournament_count": "1",
                "users_per_tournament": "14",
                "timeout_diagnostics": "false",
            }
            payload_sha = hashlib.sha256(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
            ).hexdigest()
            with patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", root), \
                patch.object(platform_workflow_remote_dispatch, "EXTERNAL_HELPER", helper), \
                patch.object(platform_workflow_remote_dispatch, "SUDO", "/usr/bin/sudo"), \
                patch.object(
                    platform_workflow_remote_dispatch.subprocess,
                    "Popen",
                    return_value=child,
                ) as popen:
                self.assertEqual(
                    platform_workflow_remote_dispatch._external_fixture(
                        payload, run_id="123456", run_attempt="2"
                    ), 0
                )
            command = popen.call_args.args[0]
            self.assertEqual(
                command,
                [
                    "/usr/bin/sudo", "-n", "--", str(helper),
                    payload["confirmation"], payload["target_sha"],
                    payload["setup_concurrency"], payload["run_id"],
                    payload["profile"], payload["tournament_count"],
                    payload["users_per_tournament"], payload["timeout_diagnostics"],
                    "--run-attempt", "2", "--input-handoff-sha256", payload_sha,
                ],
            )
            self.assertNotIn(payload["control_email"], command)
            self.assertEqual(
                json.loads(child.stdin.data.decode("ascii")),
                {"schema": 1, "control_email": payload["control_email"]},
            )
            self.assertTrue(child.stdin.closed)

            failed_child = Mock(pid=5678)
            failed_child.stdin = FailingInput()
            with patch.object(
                platform_workflow_remote_dispatch.subprocess,
                "Popen",
                return_value=failed_child,
            ) as failed_popen, patch.object(
                platform_workflow_remote_dispatch,
                "_terminate_process_group",
            ) as terminate:
                self.assertEqual(
                    platform_workflow_remote_dispatch._external_fixture(
                        payload, run_id="123456", run_attempt="2"
                    ), 2
                )
            terminate.assert_called_once_with(failed_child)
            self.assertTrue(failed_child.stdin.closed)
            failed_command = failed_popen.call_args.args[0]
            self.assertNotIn(payload["control_email"], failed_command)

            mismatched_child = Mock(pid=9012)
            mismatched_child.stdin = CapturedInput()
            with patch.object(
                platform_workflow_remote_dispatch.subprocess,
                "Popen",
                return_value=mismatched_child,
            ) as mismatched_popen:
                self.assertEqual(
                    platform_workflow_remote_dispatch._external_fixture(
                        payload, run_id="123457", run_attempt="2"
                    ), 2
                )
            mismatched_popen.assert_not_called()

            helper_source = (
                PLATFORM_ROOT / "tools" / "platform_production_external_fixture_qa.sh"
            ).read_text(encoding="utf-8")
            self.assertIn('"fixture_kind": fixture_kind', helper_source)
            self.assertIn('destination = run_root / "diagnostic-abort-binding.json"', helper_source)
            self._check_private_fixture_supervisor(helper_source)
            self._check_private_fixture_binding(helper_source)
            confirmation_function = re.search(
                r"(?ms)^validate_fixture_confirmation\(\) \{\n.*?^\}\n",
                helper_source,
            )
            self.assertIsNotNone(confirmation_function)
            function_source = confirmation_function.group(0)
            supervisor_function = re.search(
                r"(?ms)^write_supervisor_exit\(\) \{\n.*?^\}\n",
                helper_source,
            )
            self.assertIsNotNone(supervisor_function)
            self.assertLess(
                helper_source.index("export_created=1"),
                helper_source.index("validate_fixture_confirmation || exit 1"),
            )
            self.assertLess(
                helper_source.index("validate_fixture_confirmation || exit 1"),
                helper_source.index("platform_prepare_external_vote_fixture.py"),
            )

            with tempfile.TemporaryDirectory() as temporary:
                export_dir = Path(temporary) / "exports" / "run"
                rejected_script = "\n".join(
                    (
                        "platform_retained_load_lock_close() { :; }",
                        supervisor_function.group(0),
                        function_source,
                        'export_dir="$TEST_EXPORT_DIR"',
                        'supervisor_exit_path="$export_dir/supervisor.exit"',
                        'mkdir -p "$export_dir"',
                        'chmod 700 "$export_dir"',
                        'export_dir_identity="$(/usr/bin/stat -c \'%d:%i:%u:%g:%a:%h\' -- "$export_dir")"',
                        "export_created=1",
                        'export_uid="$(id -u)"; export_gid="$(id -g)"',
                        "progress_enabled=0",
                        "trap write_supervisor_exit EXIT",
                        'confirmation="$CPU_DIAGNOSTIC_CONFIRMATION"',
                        'fixture_kind="cpu_diagnostic_only_v1"',
                        'timeout_diagnostics=false',
                        'external_vote_tournament_count=2',
                        'external_vote_users_per_tournament=14',
                        "validate_fixture_confirmation || exit 1",
                        'printf called > "$TEST_DB_PREPARED"',
                    )
                )
                rejected_environment = {
                    **os.environ,
                    "CPU_DIAGNOSTIC_CONFIRMATION": "RUN-PRODUCTION-CPU-DIAGNOSTIC",
                    "TEST_EXPORT_DIR": str(export_dir),
                    "TEST_DB_PREPARED": str(Path(temporary) / "db-prepared"),
                }
                rejected = subprocess.run(
                    ["bash", "-c", rejected_script],
                    env=rejected_environment,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(rejected.returncode, 1)
                self.assertEqual((export_dir / "supervisor.exit").read_bytes(), b"1\n")
                marker = (export_dir / "supervisor.exit").lstat()
                self.assertEqual(stat.S_IMODE(marker.st_mode), 0o600)
                self.assertEqual(marker.st_nlink, 1)
                self.assertFalse((export_dir / "ready").exists())
                self.assertFalse((export_dir / "manifest.json").exists())
                self.assertFalse(Path(rejected_environment["TEST_DB_PREPARED"]).exists())

            def run_confirmation(
                confirmation: str, timeout: str, tournaments: str, users: str,
                fixture_kind: str,
            ) -> int:
                environment = {
                    **os.environ,
                    "EXTERNAL_CONFIRMATION": "RUN-PRODUCTION-EXTERNAL-LOAD",
                    "TIMEOUT_DIAGNOSTICS_CONFIRMATION": "RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS",
                    "CPU_DIAGNOSTIC_CONFIRMATION": "RUN-PRODUCTION-CPU-DIAGNOSTIC",
                    "SSR_CAPACITY_CONFIRMATION": "RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC",
                    "confirmation": confirmation,
                    "fixture_kind": fixture_kind,
                    "timeout_diagnostics": timeout,
                    "external_vote_tournament_count": tournaments,
                    "external_vote_users_per_tournament": users,
                }
                completed = subprocess.run(
                    ["bash", "-c", function_source + "validate_fixture_confirmation\n"],
                    env=environment,
                    capture_output=True,
                    check=False,
                )
                self.assertNotIn(b"control@example.invalid", completed.stderr)
                return completed.returncode

            self.assertEqual(
                run_confirmation("RUN-PRODUCTION-EXTERNAL-LOAD", "false", "1", "14", "external_load"),
                0,
            )
            self.assertEqual(
                run_confirmation("RUN-PRODUCTION-TIMEOUT-DIAGNOSTICS", "true", "1", "14", "external_load"),
                0,
            )
            self.assertEqual(
                run_confirmation("RUN-PRODUCTION-CPU-DIAGNOSTIC", "false", "1", "14", "cpu_diagnostic_only_v1"),
                0,
            )
            self.assertEqual(
                run_confirmation("RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC", "false", "1", "14", "ssr_capacity_diagnostic_v1"),
                0,
            )
            self.assertEqual(
                run_confirmation("RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC", "false", "1", "14", "ssr_html_capacity_diagnostic_v1"),
                0,
            )
            self.assertNotEqual(
                run_confirmation("RUN-PRODUCTION-CPU-DIAGNOSTIC", "false", "1", "14", "ssr_html_capacity_diagnostic_v1"),
                0,
            )
            self.assertNotEqual(
                run_confirmation("RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC", "false", "1", "14", "cpu_diagnostic_only_v1"),
                0,
            )
            self.assertNotEqual(
                run_confirmation("RUN-PRODUCTION-CPU-DIAGNOSTIC", "false", "2", "14", "cpu_diagnostic_only_v1"),
                0,
            )
            self.assertNotEqual(
                run_confirmation("RUN-PRODUCTION-SSR-CAPACITY-DIAGNOSTIC", "true", "1", "14", "ssr_capacity_diagnostic_v1"),
                0,
            )
            self.assertNotEqual(
                run_confirmation("RUN-PRODUCTION-CPU-DIAGNOSTIC", "false", "1", "15", "cpu_diagnostic_only_v1"),
                0,
            )

    def test_release_baseline_input_requires_an_exact_integer_schema(self) -> None:
        valid = {
            "schema": 1,
            "source_sha": "a" * 40,
            "release_slug": "gha-35511236041-1-87547df2abd4",
            "release_json_sha256": "b" * 64,
            "current_link_dev": 1,
            "current_link_ino": 2,
            "release_dev": 3,
            "release_ino": 4,
            "pending_operation": False,
        }
        self.assertEqual(
            platform_workflow_input_guard.validate_release_baseline_payload(valid),
            valid,
        )
        with self.assertRaises(WorkflowInputError):
            platform_workflow_input_guard.validate_release_baseline_payload(
                {**valid, "schema": True}
            )

    def test_host_tools_handoff_is_closed_and_binds_contract(self) -> None:
        valid = {
            "schema": 1,
            "target_sha": "a" * 40,
            "host_tools_sha": "b" * 40,
            "artifact_id": "123456",
            "artifact_name": "platform-host-tools-bundle-123456-2",
            "artifact_size": "4096",
            "artifact_digest": "c" * 64,
            "bundle_sha256": "d" * 64,
            "manifest_sha256": "e" * 64,
            "capabilities_sha256": "f" * 64,
            "files_contract_sha256": "0" * 64,
            "modes_contract_sha256": "1" * 64,
            "producer_workflow_path": platform_workflow_input_guard.HOST_TOOLS_PRODUCER_WORKFLOW_PATH,
            "source_ref": "refs/heads/dev",
            "source_digest": "a" * 40,
            "producer_run_id": "123456",
            "producer_run_attempt": "2",
            "producer_job_id": "654321",
        }
        self.assertEqual(
            validate_host_tools_payload(valid),
            {**{key: str(value) for key, value in valid.items()}, "schema": "1"},
        )
        for field, value in (
            ("artifact_digest", "not-a-digest"),
            ("bundle_sha256", "0" * 63),
            ("artifact_name", "platform-host-tools-bundle-123456-0"),
            ("artifact_name", "platform-host-tools-bundle-654321-2"),
            ("source_digest", "b" * 40),
            ("producer_workflow_path", "wrong/repository/workflow.yml"),
            ("artifact_size", "0"),
            ("producer_job_id", None),
        ):
            with self.subTest(field=field):
                with self.assertRaises(WorkflowInputError):
                    validate_host_tools_payload({**valid, field: value})

    def test_live_launch_workflow_delegates_to_server_supervisor(self) -> None:
        source = (REPO_ROOT / ".github/workflows/platform-live-launch.yml").read_text(
            encoding="utf-8"
        )
        validation_step_start = source.index(
            "      - name: Validate sanitized live-launch report\n"
        )
        validator_script_start = source.index("<<'PY'\n", validation_step_start) + len(
            "<<'PY'\n"
        )
        validator_script_end = source.index("\n          PY\n", validator_script_start)
        validator_script = textwrap.dedent(
            source[validator_script_start:validator_script_end]
        )

        def failure_report(
            *,
            logical_fail: int = 5,
            attempt_fail: int = 3,
            attempt_timedout: int = 2,
            failure_statuses: tuple[str, ...] = (
                "failed", "failed", "failed", "timedOut", "timedOut",
            ),
            retry_attempt: bool = False,
        ) -> dict[str, object]:
            source_sha = "a" * 40
            app_sha = "b" * 40
            marker_sha = "c" * 64
            skipped = 10
            logical_pass = 66 - skipped - logical_fail
            attempt_pass = 66 - skipped - attempt_fail - attempt_timedout
            attempts = {
                "attempt_total": 66,
                "attempt_pass": attempt_pass,
                "attempt_fail": attempt_fail,
                "attempt_skip": skipped,
                "attempt_interrupted": 0,
                "attempt_timedout": attempt_timedout,
            }
            failures = [
                [
                    (
                        "objective_icons",
                        "patch_owner_sections_slot_1",
                        "csp_nonce_rotation",
                        "image_csp_hosts",
                        "route_root_overflow",
                    )[index],
                    "live-desktop",
                    status,
                    1,
                ]
                for index, status in enumerate(failure_statuses)
            ]
            if retry_attempt:
                attempts["attempt_total"] += 1
                attempts["attempt_fail"] += 1
                failures.append(
                    ["route_tournaments_overflow", "live-mobile", "failed", 2]
                )
            return {
                "schema": 1,
                "source_git_sha": source_sha,
                "app_target_sha": app_sha,
                "source_binding_sha256": "d" * 64,
                "status": "failed",
                "success": False,
                "failure_reason": "child_failed",
                "truncated": False,
                "test_count": 66 - skipped,
                "failed_test_count": logical_fail,
                "flaky_test_count": 0,
                "skipped_test_count": skipped,
                "interrupted_test_count": 0,
                "logical_counts": {
                    "logical_total": 66,
                    "logical_pass": logical_pass,
                    "logical_fail": logical_fail,
                    "logical_expected_fail": 0,
                    "logical_flaky": 0,
                    "logical_skip": skipped,
                    "logical_interrupted": 0,
                },
                "attempt_counts": attempts,
                "tests": [],
                "error_class_counts": {"browser_test_failure": len(failures)},
                "child_diagnostic": {
                    "kind": "failure_report_published",
                    "failure_reason": "private_store_available",
                },
                "browser_failure_metadata": {
                    "schema": 1,
                    "gate": "public-live-qa.a1b2c3d4",
                    "source_sha": source_sha,
                    "app_sha": app_sha,
                    "marker_sha256": marker_sha,
                    "run_status": "timedout" if attempt_fail == 0 else "failed",
                    "failure_reason": "private_store_available",
                    "failures": failures,
                },
            }

        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            report_path = Path(temporary) / "live-launch-report.json"

            def validate_report(report: dict[str, object]) -> subprocess.CompletedProcess[str]:
                report_path.write_text(json.dumps(report), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-", str(report_path), "a" * 40],
                    input=validator_script,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )

            mixed_failure_timeout = validate_report(failure_report())
            self.assertEqual(
                mixed_failure_timeout.returncode,
                0,
                mixed_failure_timeout.stderr,
            )
            all_timeout = validate_report(
                failure_report(
                    logical_fail=2,
                    attempt_fail=0,
                    attempt_timedout=2,
                    failure_statuses=("timedOut", "timedOut"),
                )
            )
            self.assertEqual(all_timeout.returncode, 0, all_timeout.stderr)

            too_many_logical_failures = validate_report(
                failure_report(logical_fail=6)
            )
            self.assertNotEqual(too_many_logical_failures.returncode, 0)
            wrong_timeout_identity_count = validate_report(
                failure_report(
                    failure_statuses=(
                        "failed", "failed", "failed", "failed", "timedOut",
                    )
                )
            )
            self.assertNotEqual(wrong_timeout_identity_count.returncode, 0)
            retried_attempt = validate_report(failure_report(retry_attempt=True))
            self.assertNotEqual(retried_attempt.returncode, 0)
            wrong_source_binding = failure_report()
            wrong_source_binding["browser_failure_metadata"]["source_sha"] = "e" * 40
            wrong_source = validate_report(wrong_source_binding)
            self.assertNotEqual(wrong_source.returncode, 0)

        browser_spec = (
            REPO_ROOT / "platform/apps/platform_web/tests/smoke/live-launch.spec.ts"
        ).read_text(encoding="utf-8")
        self.assertIn("pageErrorCollectorReady: boolean", browser_spec)
        self.assertIn("pageErrorCollectorReady: false", browser_spec)
        attachment_guard = browser_spec.index(
            "if (!evidence.pageErrorCollectorReady) return;"
        )
        self.assertLess(
            browser_spec.index("async function attachPageErrorEvidence("),
            attachment_guard,
        )
        attach_function_end = browser_spec.index(
            "async function currentIndexedPatchId(", attachment_guard
        )
        attach_function = browser_spec[
            browser_spec.index("async function attachPageErrorEvidence("):
            attach_function_end
        ]
        attachment_guard_in_function = attach_function.index(
            "if (!evidence.pageErrorCollectorReady) return;"
        )
        self.assertLess(
            attachment_guard_in_function,
            attach_function.index("LiveCountReporter.createPageErrorAttachment({"),
        )
        self.assertLess(
            attachment_guard_in_function,
            attach_function.index("testInfo.attach(attachment.name, {"),
        )
        pageerror_listener = browser_spec.index('page.on("pageerror", (error) => {')
        collector_ready = browser_spec.index(
            "evidence.pageErrorCollectorReady = true;", pageerror_listener
        )
        next_listener = browser_spec.index('page.on("requestfailed", (request) => {', pageerror_listener)
        self.assertLess(pageerror_listener, collector_ready)
        self.assertLess(collector_ready, next_listener)
        after_each_start = browser_spec.index("test.afterEach(async ({ page }, testInfo) => {")
        after_each_end = browser_spec.index("\n});", after_each_start)
        self.assertIn(
            "if (evidence) await attachPageErrorEvidence(page, testInfo, evidence);",
            browser_spec[after_each_start:after_each_end],
        )
        browser_config = (
            REPO_ROOT / "platform/apps/platform_web/playwright.live.config.ts"
        ).read_text(encoding="utf-8")
        supervisor = (
            TOOLS_ROOT / "platform_live_launch_supervisor.sh"
        ).read_text(encoding="utf-8")
        browser_wrapper = (TOOLS_ROOT / "platform_live_browser_qa.sh").read_text(
            encoding="utf-8"
        )
        engine_preflight = (
            REPO_ROOT
            / "platform/apps/platform_web/tests/support/live-engine-preflight.cjs"
        ).read_text(encoding="utf-8")
        user_wrapper = (TOOLS_ROOT / "platform_live_user_qa.sh").read_text(
            encoding="utf-8"
        )
        # The workflow embeds a second closed marker grammar. Keep every
        # emitted stage/check in lockstep with that parser and its failure gate.
        marker_pattern_start = source.index("marker_pattern = re.compile(")
        marker_pattern_end = source.index("count_fields = (", marker_pattern_start)
        marker_pattern_literals = re.findall(
            r'rb"([^"]*)"', source[marker_pattern_start:marker_pattern_end]
        )
        self.assertTrue(marker_pattern_literals)
        workflow_marker_pattern = re.compile(
            "".join(marker_pattern_literals).encode("ascii")
        )

        def marker_values(pattern: bytes, field: str) -> set[str]:
            field_bytes = field.encode("ascii")
            match = re.search(
                rb"\b" + field_bytes + rb"=\((?:\?P<" + field_bytes + rb">)?([^)]*)\)",
                pattern,
            )
            self.assertIsNotNone(match, f"missing closed {field} alternatives")
            assert match is not None
            return set(match.group(1).decode("ascii").split("|"))

        workflow_stages = marker_values(workflow_marker_pattern.pattern, "stage")
        workflow_checks = marker_values(workflow_marker_pattern.pattern, "check")
        remote_pattern = platform_workflow_remote_dispatch.LIVE_LAUNCH_STATUS_RE.pattern
        remote_stages = marker_values(remote_pattern, "stage")
        remote_checks = marker_values(remote_pattern, "check")

        canonical_failure_stages = set(
            platform_workflow_remote_dispatch.LIVE_LAUNCH_FAILURE_STAGES
        )
        canonical_stages = canonical_failure_stages | {"complete"}
        canonical_checks = set(platform_workflow_remote_dispatch.LIVE_LAUNCH_CHECK_IDS)
        self.assertSetEqual(remote_stages, canonical_stages)
        self.assertSetEqual(remote_checks, canonical_checks)
        self.assertSetEqual(workflow_stages, canonical_stages)
        self.assertSetEqual(workflow_checks, canonical_checks)
        failure_stage_start = source.index("stage in {", marker_pattern_end)
        failure_stage_end = source.index("}", failure_stage_start)
        workflow_failure_stages = set(
            re.findall(r'"([a-z_]+)"', source[failure_stage_start:failure_stage_end])
        )
        self.assertSetEqual(workflow_failure_stages, canonical_failure_stages)
        supervisor_stages = set(re.findall(r'launch_stage="([a-z_]+)"', supervisor)) | {
            "complete"
        }
        supervisor_checks = set(re.findall(r'launch_check="([a-z_]+)"', supervisor)) | {
            "none"
        }
        self.assertTrue(supervisor_stages <= workflow_stages)
        self.assertTrue(supervisor_checks <= workflow_checks)

        route_cases = re.findall(r'^  \{ path: "[^"]+", text:', browser_spec, re.MULTILINE)
        explicit_tests = re.findall(r"^test\(", browser_spec, re.MULTILINE)
        patch_slot_loops = browser_spec.count("for (const slotIndex of [0, 1, 2, 3] as const)")
        browser_projects = re.findall(r'^      name: "live-[a-z-]+",$', browser_config, re.MULTILINE)
        logical_test_count = len(route_cases) + len(explicit_tests) + 4 * patch_slot_loops
        self.assertEqual((logical_test_count, len(browser_projects)), (22, 3))
        self.assertEqual(logical_test_count * len(browser_projects), 66)
        self.assertIn(
            'test(`live current patch slot ${slotNumber} DTO renders owner-scoped hero and ability changes`',
            browser_spec,
        )
        self.assertEqual(browser_spec.count('type: "public-live-qa-expected-skip"'), 7)
        self.assertIn("PROD_SSH_HOST", source)
        self.assertIn("ssh " + "\\", source)
        self.assertIn(
            "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
            source,
        )
        self.assertIn("live-launch < \"$input_path\"", source)
        self.assertIn("platform_live_browser_qa.sh\" public", supervisor)
        self.assertIn('launch_stage="engine_preflight"', supervisor)
        self.assertIn('launch_check="engine_preflight"', supervisor)
        self.assertLess(
            supervisor.index('launch_stage="engine_preflight"'),
            supervisor.index('launch_stage="account_install"'),
        )
        self.assertLess(
            supervisor.index('launch_stage="engine_preflight"'),
            supervisor.index('launch_stage="provision"'),
        )
        self.assertIn('"$TOOLS_DIR/platform_live_browser_qa.sh" engine-preflight', supervisor)
        self.assertIn('[[ "$QA_MODE" == "public" ]]', browser_wrapper)
        self.assertIn('"$QA_MODE" == "engine-preflight"', browser_wrapper)
        self.assertIn('if [[ "$QA_MODE" == "public" ]]; then', browser_wrapper)
        self.assertIn('live-engine-preflight.cjs', browser_wrapper)
        self.assertIn('browser.newContext(contextOptions)', engine_preflight)
        self.assertIn('context.newPage()', engine_preflight)
        self.assertEqual(engine_preflight.count('await page.goto("about:blank")'), 1)
        self.assertIn('checkEngine(chromium, {', engine_preflight)
        self.assertIn('checkEngine(webkit, devices["iPhone 13"])', engine_preflight)
        self.assertNotIn("csp-live-qa.json", engine_preflight)
        self.assertNotIn("provision_live_csp_qa", engine_preflight)
        self.assertIn("failure_report_unavailable", source)
        self.assertIn("failure_report_unavailable", supervisor)
        self.assertIn("failure_report_unavailable", browser_wrapper)
        self.assertIn("failure_report_unavailable", user_wrapper)
        supervisor_diagnostic_start = supervisor.index("browser_lines=()")
        supervisor_diagnostic_end = supervisor.index(
            "if (( browser_status != 0 )); then", supervisor_diagnostic_start
        )
        supervisor_diagnostic_block = supervisor[
            supervisor_diagnostic_start:supervisor_diagnostic_end
        ]

        def run_supervisor_diagnostic(token: str) -> subprocess.CompletedProcess[str]:
            diagnostic = (
                "LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
                "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
                "failure_reason=private_store_unavailable failure_summary=" + token
            )
            count_record = "LIVE_BROWSER_COUNTS schema=1 synthetic=true"
            teardown_record = "LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete"
            script = "\n".join(
                (
                    "set -euo pipefail",
                    f"browser_output={shlex.quote(count_record + chr(10) + diagnostic + chr(10) + teardown_record)}",
                    "browser_status=0",
                    "exec 3>&1",
                    supervisor_diagnostic_block,
                    "printf 'RESULT=%s\\n' \"$browser_status\"",
                )
            )
            return subprocess.run(
                ["/bin/bash", "-c", script],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )

        def run_supervisor_output(
            child_output: str, *, child_status: int = 0
        ) -> subprocess.CompletedProcess[str]:
            teardown_record = "LIVE_PUBLIC_BROWSER_TEARDOWN schema=1 status=complete"
            script = "\n".join(
                (
                    "set -euo pipefail",
                    f"browser_output={shlex.quote(child_output.rstrip(chr(10)) + chr(10) + teardown_record)}",
                    f"browser_status={child_status}",
                    "exec 3>&1",
                    "printf '%s\\n' \"${browser_output%%$'\\n'*}\" >&3",
                    supervisor_diagnostic_block,
                    "printf 'RESULT=%s\\n' \"$browser_status\"",
                )
            )
            return subprocess.run(
                ["/bin/bash", "-c", script],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )

        bounded_supervisor_token = "A" * (12 * 1024)
        bounded_supervisor_diagnostic = run_supervisor_diagnostic(
            bounded_supervisor_token
        )
        self.assertEqual(bounded_supervisor_diagnostic.returncode, 0)
        self.assertIn(
            "failure_summary=" + bounded_supervisor_token,
            bounded_supervisor_diagnostic.stdout,
        )
        self.assertIn("RESULT=0", bounded_supervisor_diagnostic.stdout)
        oversized_supervisor_diagnostic = run_supervisor_diagnostic(
            "A" * (16 * 1024 + 1)
        )
        self.assertEqual(oversized_supervisor_diagnostic.returncode, 0)
        self.assertNotIn(
            "LIVE_QA_CHILD_DIAGNOSTIC",
            oversized_supervisor_diagnostic.stdout,
        )
        self.assertIn("RESULT=2", oversized_supervisor_diagnostic.stdout)
        self.assertIn("--fail-on-failure-counts", browser_wrapper)
        self.assertIn("if (( count_status != 0 )); then", browser_wrapper)
        preflight_start = browser_wrapper.index(
            "if (( TRUSTED_MODE == 1 )) && [[ \"$QA_MODE\" == \"public\" ]]; then\n"
            "  # Private diagnostics are auxiliary:"
        )
        preflight_end = browser_wrapper.index("\nSYSTEMD_BIND_ARGS=()", preflight_start)
        preflight_block = browser_wrapper[preflight_start:preflight_end]
        self.assertNotIn("failure_report_unavailable", preflight_block)
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            fixture = Path(temporary)
            rejecting_guard = fixture / "guard"
            rejecting_guard.write_text("#!/bin/sh\nexit 1\n", encoding="ascii")
            rejecting_guard.chmod(0o700)
            shell_script = "\n".join(
                (
                    "set -euo pipefail",
                    "TRUSTED_MODE=1",
                    'QA_MODE="public"',
                    "BROWSER_GATE=public-live-qa.a1b2c3d4",
                    f"LIVE_QA_RUNNER_SHA={'a' * 40}",
                    f"LIVE_QA_TARGET_SHA={'b' * 40}",
                    f"LIVE_QA_MARKER_SHA256={'c' * 64}",
                    f"GUARD=({shlex.quote(str(rejecting_guard))})",
                    preflight_block,
                    "printf 'browser-started\\n'",
                )
            )
            preflight_result = subprocess.run(
                ["/bin/bash", "-c", shell_script],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )
            self.assertEqual(preflight_result.returncode, 0, "private-store failure skipped browser execution")
            self.assertEqual(preflight_result.stdout, "browser-started\n")
            self.assertEqual(preflight_result.stderr, "")

            failed_counts_line = (
                "LIVE_BROWSER_COUNTS schema=1 run_status=failed logical_total=66 logical_pass=59 "
                "logical_fail=1 logical_expected_fail=0 logical_flaky=0 logical_skip=6 "
                "logical_interrupted=0 attempt_total=66 attempt_pass=59 attempt_fail=1 "
                "attempt_skip=6 attempt_interrupted=0 attempt_timedout=0 "
                f"source_sha={'a' * 40} app_sha={'b' * 40} marker_sha256={'c' * 64}"
            )
            passing_counts_line = failed_counts_line.replace(
                "run_status=failed logical_total=66 logical_pass=59 logical_fail=1",
                "run_status=passed logical_total=66 logical_pass=60 logical_fail=0",
            ).replace("attempt_pass=59 attempt_fail=1", "attempt_pass=60 attempt_fail=0")
            count_tail = browser_wrapper[browser_wrapper.index("count_status=0\nCOUNT_DIAGNOSTIC_ARGS=()"):]
            def run_count_tail(
                status: int,
                count_line: str,
                *,
                browser_exit: int = 0,
                preflight: bool = False,
                fd3_mode: str = "report",
                failure_summary_line: str = "",
                initial_kind: str | None = None,
            ):
                fake_guard = fixture / f"guard-{status}-{browser_exit}-{int(preflight)}"
                fake_guard.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = prepare-public-failure-diagnostics ]; then exit 1; fi\n'
                    'if [ "$1" = emit-public-browser-counts ]; then printf "%s\\n" "$FAKE_COUNT_LINE"; '
                    'if [ -n "${FAKE_FAILURE_SUMMARY_LINE:-}" ]; then printf "%s\\n" "$FAKE_FAILURE_SUMMARY_LINE"; fi; '
                    'exit "$FAKE_COUNT_STATUS"; fi\n'
                    "exit 2\n",
                    encoding="ascii",
                )
                fake_guard.chmod(0o700)
                count_output = fixture / f"counts-{status}-{browser_exit}-{int(preflight)}.txt"
                child_kind = initial_kind or ("browser_launch_error" if browser_exit else "none")
                script = "\n".join(
                    (
                        "set -euo pipefail",
                        "TRUSTED_MODE=1",
                        'QA_MODE="public"',
                        "BROWSER_GATE=public-live-qa.a1b2c3d4",
                        f"LIVE_QA_RUNNER_SHA={'a' * 40}",
                        f"LIVE_QA_TARGET_SHA={'b' * 40}",
                        f"LIVE_QA_MARKER_SHA256={'c' * 64}",
                        f"SOURCE_COMMIT={'a' * 40}",
                        f"browser_status={browser_exit}",
                        "diagnostic_valid=1",
                        f"diagnostic_kind={child_kind}",
                        "diagnostic_stdout_bytes=0",
                        "diagnostic_stderr_bytes=0",
                        "diagnostic_truncated=false",
                        f"diagnostic_child_exit={browser_exit}",
                        f"GUARD=({shlex.quote(str(fake_guard))})",
                        *(
                            ["exec 3>\"$COUNT_OUTPUT\"", "PLATFORM_LIVE_QA_LOCK_FD=3"]
                            if fd3_mode == "lock"
                            else ["PLATFORM_LIVE_QA_LOCK_FD=4"]
                            if fd3_mode == "closed"
                            else ["exec 3>\"$COUNT_OUTPUT\""]
                        ),
                        *(preflight_block.splitlines() if preflight else []),
                        count_tail,
                    )
                )
                return subprocess.run(
                    ["/bin/bash", "-c", script],
                    env={
                        **os.environ,
                        "FAKE_COUNT_LINE": count_line,
                        "FAKE_COUNT_STATUS": str(status),
                        "FAKE_FAILURE_SUMMARY_LINE": failure_summary_line,
                        "COUNT_OUTPUT": str(count_output),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3,
                ), count_output

            persisted_failure, persisted_counts = run_count_tail(43, failed_counts_line)
            self.assertEqual(
                persisted_failure.returncode, 1,
                f"stdout={persisted_failure.stdout!r} stderr={persisted_failure.stderr!r}",
            )
            self.assertNotIn("LIVE_BROWSER_QA_SUCCESS", persisted_failure.stdout)
            self.assertNotIn("failure_report_unavailable", persisted_failure.stdout)
            self.assertEqual(persisted_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            direct_lock_fd, lock_fd_output = run_count_tail(
                0, passing_counts_line, fd3_mode="lock"
            )
            self.assertEqual(direct_lock_fd.returncode, 0)
            self.assertIn(passing_counts_line + "\n", direct_lock_fd.stdout)
            self.assertEqual(lock_fd_output.read_text(encoding="ascii"), "")

            direct_closed_fd, _unused_count_file = run_count_tail(
                0, passing_counts_line, fd3_mode="closed"
            )
            self.assertEqual(direct_closed_fd.returncode, 0)
            self.assertIn(passing_counts_line + "\n", direct_closed_fd.stdout)
            self.assertNotIn("Bad file descriptor", direct_closed_fd.stderr)

            unavailable_failure, unavailable_counts = run_count_tail(42, failed_counts_line)
            self.assertEqual(unavailable_failure.returncode, 1)
            self.assertNotIn("LIVE_BROWSER_QA_SUCCESS", unavailable_failure.stdout)
            self.assertIn("kind=failure_report_unavailable", unavailable_failure.stdout)
            self.assertIn("child_exit=0", unavailable_failure.stdout)
            self.assertEqual(unavailable_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            failure_summary = (
                "LIVE_BROWSER_FAILURE_SUMMARY schema=1 reason=private_store_unavailable "
                "token=eyJzY2hlbWEiOjF9"
            )
            summarized_failure, summarized_counts = run_count_tail(
                42,
                failed_counts_line,
                failure_summary_line=failure_summary,
            )
            self.assertEqual(summarized_failure.returncode, 1)
            self.assertIn("schema=2 kind=failure_report_unavailable", summarized_failure.stdout)
            self.assertIn("failure_reason=private_store_unavailable", summarized_failure.stdout)
            self.assertIn("failure_summary=eyJzY2hlbWEiOjF9", summarized_failure.stdout)
            self.assertEqual(summarized_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            available_summary = (
                "LIVE_BROWSER_FAILURE_SUMMARY schema=1 reason=private_store_available "
                "token=eyJzY2hlbWEiOjF9"
            )
            assertion_failure, assertion_counts = run_count_tail(
                43,
                failed_counts_line,
                browser_exit=1,
                failure_summary_line=available_summary,
                initial_kind="unclassified",
            )
            self.assertEqual(assertion_failure.returncode, 1)
            self.assertIn("schema=2 kind=failure_report_published", assertion_failure.stdout)
            self.assertIn("child_exit=1 failure_reason=private_store_available", assertion_failure.stdout)
            self.assertIn("failure_summary=eyJzY2hlbWEiOjF9", assertion_failure.stdout)
            self.assertEqual(assertion_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            summary_unavailable, _summary_unavailable_counts = run_count_tail(
                43,
                failed_counts_line,
                browser_exit=1,
                initial_kind="unclassified",
            )
            self.assertIn("schema=2 kind=failure_report_published", summary_unavailable.stdout)
            self.assertIn(
                "failure_reason=identity_summary_unavailable failure_summary=none",
                summary_unavailable.stdout,
            )

            for priority_kind, child_status in (
                ("child_timeout", 124),
                ("cleanup_failure", 2),
                ("browser_launch_error", 1),
            ):
                with self.subTest(priority_kind=priority_kind):
                    priority_failure, _priority_counts = run_count_tail(
                        43,
                        failed_counts_line,
                        browser_exit=child_status,
                        failure_summary_line=available_summary,
                        initial_kind=priority_kind,
                    )
                    self.assertEqual(priority_failure.returncode, child_status)
                    self.assertIn(f"schema=1 kind={priority_kind}", priority_failure.stdout)
                    self.assertNotIn("failure_summary=", priority_failure.stdout)

            bounded_summary_token = "A" * (12 * 1024)
            bounded_summary, bounded_summary_counts = run_count_tail(
                42,
                failed_counts_line,
                failure_summary_line=(
                    "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                    "reason=private_store_unavailable token=" + bounded_summary_token
                ),
            )
            self.assertEqual(bounded_summary.returncode, 1)
            self.assertIn("failure_summary=" + bounded_summary_token, bounded_summary.stdout)
            self.assertEqual(bounded_summary_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            oversized_summary, oversized_summary_counts = run_count_tail(
                42,
                failed_counts_line,
                failure_summary_line=(
                    "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                    "reason=private_store_unavailable token=" + "A" * (16 * 1024 + 1)
                ),
            )
            self.assertEqual(oversized_summary.returncode, 1)
            self.assertNotIn("LIVE_QA_CHILD_DIAGNOSTIC", oversized_summary.stdout)
            self.assertNotIn("LIVE_BROWSER_QA_SUCCESS", oversized_summary.stdout)
            self.assertIn("Public browser QA count record is unavailable.", oversized_summary.stderr)
            self.assertEqual(oversized_summary_counts.read_text(encoding="ascii"), failed_counts_line + "\n")

            original_failure, _original_counts = run_count_tail(
                42, failed_counts_line, browser_exit=7
            )
            self.assertEqual(original_failure.returncode, 7)
            self.assertNotIn("LIVE_BROWSER_QA_SUCCESS", original_failure.stdout)
            self.assertIn("kind=failure_report_unavailable", original_failure.stdout)
            self.assertIn("child_exit=7", original_failure.stdout)

            passing_after_preflight, passing_counts = run_count_tail(
                0, passing_counts_line, preflight=True
            )
            self.assertEqual(passing_after_preflight.returncode, 0)
            self.assertNotIn("LIVE_BROWSER_QA_SUCCESS", passing_after_preflight.stdout)
            self.assertIn("LIVE_BROWSER_QA_SUCCESS", passing_after_preflight.stderr)
            self.assertNotIn("failure_report_unavailable", passing_after_preflight.stdout)
            self.assertEqual(passing_counts.read_text(encoding="ascii"), passing_counts_line + "\n")
            self.assertEqual(
                passing_after_preflight.stdout.splitlines(),
                [
                    passing_counts_line,
                    "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none "
                    "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0",
                ],
            )
            passing_supervisor_output = run_supervisor_output(
                passing_after_preflight.stdout
            )
            self.assertEqual(passing_supervisor_output.returncode, 0)
            self.assertIn(
                "RESULT=0\n",
                passing_supervisor_output.stdout,
                f"wrapper_output={passing_after_preflight.stdout!r} "
                f"supervisor_output={passing_supervisor_output.stdout!r}",
            )
            self.assertIn(passing_counts_line, passing_supervisor_output.stdout)
            self.assertIn(
                "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none",
                passing_supervisor_output.stdout,
            )
        self.assertIn("LIVE_LAUNCH_STATUS schema=2", supervisor)
        self.assertIn('required = ("oldsparky-platform",)', supervisor)
        self.assertIn('exec 3>&1', supervisor)
        self.assertIn('exec >/dev/null 2>&1', supervisor)
        self.assertLess(
            supervisor.index('launch_stage="account_install"'),
            supervisor.index('"$TOOLS_DIR/platform_install_live_qa_user.sh" --apply'),
        )
        self.assertGreater(
            supervisor.index('launch_stage="provision"'),
            supervisor.index('"$TOOLS_DIR/platform_install_live_qa_user.sh" --apply'),
        )
        self.assertIn("type: boolean", source)
        self.assertIn("LIVE_PROVISION", source)
        self.assertIn("LIVE_MARKER", source)
        self.assertIn("live-launch-input.json", source)
        self.assertIn("resolve-workflow-source-binding", source)
        self.assertIn("create-live-handoff", source)
        self.assertIn("SameOriginRedirect", source)
        self.assertIn("ArtifactRedirect", source)
        self.assertIn("HANDOFF_ARTIFACT_ID", source)
        self.assertIn('LIVE_HANDOFF status=verified', source)
        self.assertIn("APP_TARGET_SHA", source)
        self.assertNotIn("platform_workflow_input_guard.py live", source)
        self.assertIn('stat -c \'%a\' "$RUNNER_TEMP/live-launch-input.json"', source)
        self.assertIn("LIVE_QA_IDENTITY", supervisor)
        self.assertIn("LIVE_QA_ENV_PATH", supervisor)
        self.assertIn("uid_collision", supervisor)
        self.assertIn("platform_live_user_qa_dispatch.py verify", supervisor)
        self.assertIn("liveqa-[a-z0-9-]{6,56}", supervisor)
        self.assertIn("platform_provision_live_csp_qa.sh", supervisor)
        self.assertEqual(
            supervisor.count("/usr/bin/python3.12 -I -B - <<'PY'"),
            1,
        )
        self.assertIn("Provisioning requires a fresh liveqa marker", supervisor)
        self.assertNotIn("Refusing to replace the existing live QA bundle", source)
        self.assertIn("PLATFORM_LIVE_QA_INSTALL_ROOT", supervisor)
        self.assertIn("platform_live_user_qa_dispatch.py verify", supervisor)
        self.assertIn("platform_release_lock_exec.sh", supervisor)
        self.assertNotIn("/root/old_sparky", supervisor)
        self.assertNotIn("npm ci", source)
        self.assertNotIn("npm run test:live", source)
        self.assertNotIn('bash -s -- "$LIVE_BASE_URL"', source)
        self.assertNotIn("live_browser_qa_success", source.lower())
        self.assertIn('rb"LIVE_LAUNCH_STATUS schema=2 status=(passed|failed) "', source)
        self.assertIn('stage == "complete"', source)
        self.assertIn('child_status == 0', source)
        self.assertLess(
            source.index('LIVE_HANDOFF status=verified'),
            source.index('printf \'%s\\n\' "$PROD_SSH_KEY"'),
        )
        self.assertEqual(
            os.geteuid(),
            0,
            "this wrapper execution contract belongs to backend-privileged",
        )
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            fixture = Path(temporary)
            trusted_root = fixture / "liveqa"
            trusted_root.mkdir(mode=0o700)
            app_dir = fixture / "platform"
            app_dir.mkdir(mode=0o700)
            dispatcher = trusted_root / "platform_live_user_qa_dispatch.py"
            dispatcher.write_text(
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="ascii",
            )
            os.chmod(dispatcher, 0o500)
            release_lock_exec = trusted_root / "platform_release_lock_exec.sh"
            release_lock_exec.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                "[ \"$1\" = --app-dir ]\n"
                "shift 2\n"
                "[ \"$1\" = --expected-sha ]\n"
                "shift 2\n"
                "[ \"$1\" = -- ]\n"
                "shift\n"
                "exec \"$@\"\n",
                encoding="ascii",
            )
            os.chmod(release_lock_exec, 0o500)
            wrapper_source = (
                TOOLS_ROOT / "platform_live_launch_trusted.sh"
            ).read_text(encoding="utf-8")
            wrapper_source = wrapper_source.replace(
                'TRUSTED_ROOT="/root/.oldsparky/liveqa"',
                f'TRUSTED_ROOT="{trusted_root}"',
            ).replace(
                'APP_DIR="/opt/oldsparky/platform"',
                f'APP_DIR="{app_dir}"',
            ).replace("/usr/bin/python3.12", sys.executable)
            wrapper = fixture / "platform_live_launch_trusted.sh"
            wrapper.write_text(wrapper_source, encoding="utf-8")
            os.chmod(wrapper, 0o500)

            target_sha = "a" * 40
            base_url = "https://old-sparky.com"
            marker = "liveqa-contract-test"
            completed = subprocess.run(
                [str(wrapper), base_url, "true", marker, target_sha],
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                completed.stdout.splitlines(),
                [
                    json.dumps(["verify", target_sha]),
                    json.dumps(
                        [
                            "run-launch",
                            target_sha,
                            base_url,
                            "true",
                            marker,
                        ]
                    ),
                ],
            )
            self.assertEqual(completed.stderr, "")

            malformed = subprocess.run(
                [str(wrapper), base_url, "true", marker],
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(malformed.returncode, 2)
            self.assertEqual(malformed.stdout, "")
            self.assertIn("invalid argument count", malformed.stderr)
        status_sha = "a" * 40

        identity_match = re.search(
            r"/usr/bin/python3\.12 -I -B - <<'PY'\n(.*?)\nPY",
            supervisor,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(identity_match)
        assert identity_match is not None

        def run_identity_report(
            users: dict[str, SimpleNamespace],
            groups: dict[str, SimpleNamespace],
        ) -> tuple[int, dict[str, object]]:
            fake_pwd = SimpleNamespace(
                getpwnam=lambda name: users[name],
                getpwall=lambda: list(users.values()),
            )
            fake_grp = SimpleNamespace(
                getgrnam=lambda name: groups[name],
                getgrall=lambda: list(groups.values()),
            )
            output = StringIO()
            with patch.dict(sys.modules, {"pwd": fake_pwd, "grp": fake_grp}), redirect_stdout(output):
                try:
                    exec(compile(identity_match.group(1), "supervisor-identity", "exec"), {})
                except SystemExit as error:
                    status = int(error.code)
                else:
                    status = 0
            return status, json.loads(output.getvalue().removeprefix("LIVE_QA_IDENTITY "))

        def identity_fixture(*, legacy: bool = False, platform: bool = True):
            users = {
                "oldsparky-liveqa": SimpleNamespace(
                    pw_name="oldsparky-liveqa", pw_uid=998, pw_gid=998,
                    pw_dir="/nonexistent", pw_shell="/usr/sbin/nologin",
                ),
            }
            groups = {"oldsparky-liveqa": SimpleNamespace(gr_name="oldsparky-liveqa", gr_gid=998, gr_mem=[])}
            if platform:
                users["oldsparky-platform"] = SimpleNamespace(
                    pw_name="oldsparky-platform", pw_uid=992, pw_gid=992,
                    pw_dir="/srv/oldsparky", pw_shell="/usr/sbin/nologin",
                )
                groups["oldsparky-platform"] = SimpleNamespace(
                    gr_name="oldsparky-platform", gr_gid=992, gr_mem=[]
                )
            if legacy:
                users["oldsparky"] = SimpleNamespace(
                    pw_name="oldsparky", pw_uid=991, pw_gid=991,
                    pw_dir="/srv/oldsparky-legacy", pw_shell="/usr/sbin/nologin",
                )
                groups["oldsparky"] = SimpleNamespace(
                    gr_name="oldsparky", gr_gid=991, gr_mem=[]
                )
            return users, groups

        absent_users, absent_groups = identity_fixture()
        status, identity = run_identity_report(absent_users, absent_groups)
        self.assertEqual(status, 0)
        self.assertEqual(identity["status"], "valid")
        self.assertEqual(identity["required_identities_present"], True)

        present_users, present_groups = identity_fixture(legacy=True)
        status, identity = run_identity_report(present_users, present_groups)
        self.assertEqual(status, 0)
        self.assertEqual(identity["status"], "valid")

        collision_users, collision_groups = identity_fixture(legacy=True)
        collision_users["oldsparky"] = SimpleNamespace(
            pw_name="oldsparky", pw_uid=998, pw_gid=998,
            pw_dir="/srv/oldsparky-legacy", pw_shell="/usr/sbin/nologin",
        )
        status, identity = run_identity_report(collision_users, collision_groups)
        self.assertEqual(status, 1)
        self.assertIn("uid_collision", identity["reasons"])

        group_collision_users, group_collision_groups = identity_fixture(legacy=True)
        group_collision_users["oldsparky"] = SimpleNamespace(
            pw_name="oldsparky", pw_uid=991, pw_gid=998,
            pw_dir="/srv/oldsparky-legacy", pw_shell="/usr/sbin/nologin",
        )
        group_collision_groups["oldsparky"] = SimpleNamespace(
            gr_name="oldsparky", gr_gid=998, gr_mem=[]
        )
        status, identity = run_identity_report(group_collision_users, group_collision_groups)
        self.assertEqual(status, 1)
        self.assertIn("gid_collision", identity["reasons"])

        missing_users, missing_groups = identity_fixture(platform=False)
        status, identity = run_identity_report(missing_users, missing_groups)
        self.assertEqual(status, 1)
        self.assertEqual(identity["required_identities_present"], False)
        self.assertIn("oldsparky-platform_user_missing", identity["reasons"])

        missing_group_users, missing_group_groups = identity_fixture()
        missing_group_groups.pop("oldsparky-liveqa")
        status, identity = run_identity_report(missing_group_users, missing_group_groups)
        self.assertEqual(status, 1)
        self.assertIn("group_missing", identity["reasons"])

        emitter_prologue = supervisor.split('EXPECTED_ORIGIN="https://old-sparky.com"', 1)[0]
        emitter_script = (
            emitter_prologue
            + 'launch_stage="identity"\nlaunch_check="identity"\nexit 1\n'
        )
        emitter = subprocess.run(
            [
                "/bin/bash", "-c", emitter_script, "live-launch-test",
                "https://old-sparky.com", "true", "liveqa-test-marker", status_sha,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=3,
        )
        self.assertEqual(emitter.returncode, 1)
        self.assertEqual(
            emitter.stdout,
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=identity "
            f"check=identity child_exit=1 source_sha={status_sha}\n",
        )
        self.assertEqual(emitter.stderr, "")

        # OpenSSH concatenates command arguments into a remote shell command,
        # so every workflow SSH command must end at a fixed dispatcher mode.
        dispatcher = "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py"
        workflow_modes = (
            (source, ("live-launch",)),
            (
                (REPO_ROOT / ".github/workflows/platform-production-external-load.yml")
                .read_text(encoding="utf-8"),
                (
                    "external-fixture",
                    "external-finalize",
                    "external-cleanup",
                    "external-cleanup-exports",
                ),
            ),
            (
                (REPO_ROOT / ".github/workflows/platform-production-retained-load-cleanup.yml")
                .read_text(encoding="utf-8"),
                ("retained-cleanup", "retained-cleanup-exports"),
            ),
            (
                (REPO_ROOT / ".github/workflows/platform-production-deploy.yml")
                .read_text(encoding="utf-8"),
                ("production-prepare-artifact", "production-deploy"),
            ),
        )
        external_source = workflow_modes[1][0]
        cleanup_source = workflow_modes[2][0]
        deploy_source = workflow_modes[3][0]
        self.assertLess(
            external_source.index(
                "- name: Revalidate external handoff and exact target SHA"
            ),
            external_source.index('printf \'%s\\n\' "$PROD_SSH_KEY"'),
        )
        self.assertLess(
            cleanup_source.index("platform-retained-cleanup-input.json"),
            cleanup_source.index('printf \'%s\\n\' "$PROD_SSH_KEY"'),
        )
        for workflow_source, modes in workflow_modes:
            for mode in modes:
                dispatch_mode = (
                    "external-cleanup --run-attempt"
                    if workflow_source is external_source and mode == "external-cleanup"
                    else "retained-cleanup --run-attempt"
                    if workflow_source is cleanup_source and mode == "retained-cleanup"
                    else mode
                )
                if workflow_source is source:
                    expected_dispatcher = dispatcher
                elif workflow_source is deploy_source:
                    expected_dispatcher = '"$HOST_TOOLS_DISPATCHER"'
                elif (
                    workflow_source is external_source
                    and mode in {"external-finalize", "external-cleanup-exports"}
                ) or (
                    workflow_source is cleanup_source
                    and mode == "retained-cleanup-exports"
                ):
                    expected_dispatcher = '"$retained_load_dispatcher"'
                else:
                    expected_dispatcher = "/opt/oldsparky/platform/current/tools/platform_workflow_remote_dispatch.py"
                mode_positions = [
                    position
                    for position in range(len(workflow_source))
                    if workflow_source.startswith(f"{dispatch_mode} ", position)
                ]
                self.assertGreaterEqual(len(mode_positions), 1, mode)
                if workflow_source is source:
                    # The live workflow also refers to its mode in validation
                    # and report steps. Bound this assertion to the actual SSH
                    # step so private handoff/sanitizer references elsewhere
                    # cannot be mistaken for remote command arguments.
                    step_start = workflow_source.index(
                        "      - name: Run the dedicated production browser supervisor"
                    )
                    step_end = workflow_source.index(
                        "      - name: Remove production SSH material", step_start
                    )
                    ssh_position = workflow_source.index("          ssh \\\n", step_start)
                    mode_position = workflow_source.index(
                        '            live-launch < "$input_path"', ssh_position, step_end
                    )
                else:
                    mode_position = mode_positions[-1]
                    ssh_position = workflow_source.rfind("ssh \\\n", 0, mode_position)
                    if ssh_position < 0:
                        ssh_position = workflow_source.rfind("ssh ", 0, mode_position)
                self.assertGreaterEqual(ssh_position, 0)
                command = workflow_source[
                    ssh_position : mode_position + len(dispatch_mode) + 1
                ]
                self.assertIn(expected_dispatcher, command)
                self.assertNotRegex(
                    command,
                    r"\$(?:CONTROL_EMAIL|LIVE_BASE_URL|LIVE_PROVISION|"
                    r"LIVE_MARKER|live_marker|marker|DEPLOY_MODE|RUNTIME_PROFILE|"
                    r"RELEASE_SLUG|ARTIFACT_REMOTE_DIR|release_slug)",
                )
                if workflow_source is external_source and mode == "external-cleanup":
                    self.assertIn('--profile-id "$PROFILE_ID"', workflow_source)
                if workflow_source is cleanup_source and mode == "retained-cleanup":
                    self.assertIn('--load-run-id "$LOAD_RUN_ID"', workflow_source)
                    self.assertIn('rb"profile=retained-load-cleanup\\n"', workflow_source)

        # Adversarial dispatch data is rejected by the same canonical parser
        # before the remote dispatcher can invoke SSH/sudo.
        invalid_emails = (
            "x; touch /tmp/pwn #",
            'x"\'@example.invalid',
            "x\n@example.invalid",
            "x$(id)@example.invalid",
            "`id`@example.invalid",
            "--control-email@example.invalid",
            "user@éxample.invalid",
            "user\x01@example.invalid",
            "user\x00@example.invalid",
            "u" * 255 + "@example.invalid",
        )
        for value in invalid_emails:
            with self.subTest(control_email=value):
                with self.assertRaises(WorkflowInputError):
                    validate_control_email(value)

        self.assertEqual(
            validate_confirmation("RUN-LIVE-USER-QA", "RUN-LIVE-USER-QA"),
            "RUN-LIVE-USER-QA",
        )
        for value in (
            "RUN-LIVE-USER-QA ",
            "RUN-LIVE-USER-QA\n",
            "RUN-LIVE-USER-QA;id",
            "RUN-LIVE-USER-QB",
        ):
            with self.subTest(confirmation=value):
                with self.assertRaises(WorkflowInputError):
                    validate_confirmation(value, "RUN-LIVE-USER-QA")
        self.assertEqual(validate_target_sha("a" * 40), "a" * 40)
        self.assertEqual(validate_run_id("123456"), "123456")
        for value, validator in (
            ("A" * 40, validate_target_sha),
            ("a" * 39, validate_target_sha),
            ("1;id", validate_run_id),
            ("", validate_run_id),
        ):
            with self.subTest(guard_value=value):
                with self.assertRaises(WorkflowInputError):
                    validator(value)

        valid_live = {
            "schema": 1,
            "base_url": "https://old-sparky.com",
            "provision": "true",
            "marker": "liveqa-csp-test-abc123",
            "target_sha": "a" * 40,
        }
        invalid_markers = (
            "x; touch /tmp/pwn #",
            'liveqa-quote"-abc123',
            "liveqa-line\nbreak",
            "liveqa-$()abc123",
            "liveqa-`id`abc123",
            "--marker=liveqa-abc123",
            "liveqa-unicode-é",
            "liveqa-control\x01",
            "liveqa-nul\x00",
            "liveqa-" + "a" * 57,
        )
        for value in invalid_markers:
            with self.subTest(marker=value):
                invalid_payload = {**valid_live, "marker": value}
                with self.assertRaises(WorkflowInputError):
                    validate_live_payload(invalid_payload)

        invalid_payload = {**valid_live, "marker": invalid_markers[0]}
        stdin = TextIOWrapper(
            BytesIO((json.dumps(invalid_payload) + "\n").encode("utf-8")),
            encoding="utf-8",
        )
        stderr = StringIO()
        with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
            patch.object(platform_workflow_remote_dispatch.subprocess, "run") as run, \
            patch.object(platform_workflow_remote_dispatch.subprocess, "Popen") as popen, \
            redirect_stderr(stderr):
            self.assertEqual(
                platform_workflow_remote_dispatch.main(["live-launch"]),
                2,
            )
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(stderr.getvalue(), "remote workflow input is invalid\n")
        self.assertNotIn(invalid_markers[0], stderr.getvalue())

        valid_external = {
            "schema": 1,
            "confirmation": "RUN-PRODUCTION-EXTERNAL-LOAD",
            "target_sha": "a" * 40,
            "control_email": "Control+qa@example.invalid",
            "setup_concurrency": "8",
            "run_id": "123456",
            "profile": "external-vote",
            "tournament_count": "1",
            "users_per_tournament": "14",
            "timeout_diagnostics": "false",
        }
        invalid_external = {
            **valid_external,
            "control_email": invalid_emails[0],
        }
        with self.assertRaises(WorkflowInputError):
            validate_external_payload(invalid_external)
        stdin = TextIOWrapper(
            BytesIO((json.dumps(invalid_external) + "\n").encode("utf-8")),
            encoding="utf-8",
        )
        stderr = StringIO()
        with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
            patch.object(platform_workflow_remote_dispatch.subprocess, "run") as run, \
            patch.object(platform_workflow_remote_dispatch.subprocess, "Popen") as popen, \
            redirect_stderr(stderr):
            self.assertEqual(
                platform_workflow_remote_dispatch.main(
                    ["external-fixture", "--run-id", "123456", "--run-attempt", "2"]
                ),
                2,
            )
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(stderr.getvalue(), "remote workflow input is invalid\n")
        self.assertNotIn(invalid_emails[0], stderr.getvalue())

        # CLI identity is mandatory and must agree with the exact payload
        # before the helper process can be started.
        valid_external = {
            **valid_external,
            "run_id": "123456",
        }
        for argv in (
            ["external-fixture", "--run-id", "123456"],
            ["external-fixture", "--run-id", "123457", "--run-attempt", "2"],
            ["external-fixture", "--run-id", "123456", "--run-attempt", "0"],
        ):
            stdin = TextIOWrapper(
                BytesIO((json.dumps(valid_external) + "\n").encode("utf-8")),
                encoding="utf-8",
            )
            with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
                patch.object(platform_workflow_remote_dispatch.subprocess, "Popen") as popen:
                self.assertEqual(platform_workflow_remote_dispatch.main(argv), 2)
            popen.assert_not_called()

        # A valid payload still produces a fixed helper argv; shell quoting is
        # not involved at this local subprocess boundary.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "platform_live_launch_supervisor.sh"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o755)
            stdin = TextIOWrapper(
                BytesIO((json.dumps(valid_live) + "\n").encode("utf-8")),
                encoding="utf-8",
            )
            with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
                patch.object(platform_workflow_remote_dispatch, "TRUSTED_LIVE_ROOT", root), \
                patch.object(platform_workflow_remote_dispatch, "TRUSTED_LIVE_LAUNCH", helper), \
                patch.object(
                    platform_workflow_remote_dispatch,
                    "_run_bounded_child",
                    return_value=0,
                ) as run_child:
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["live-launch"]),
                    0,
                )
            self.assertEqual(
                run_child.call_args.args[0],
                [
                    "/usr/bin/sudo",
                    "-n",
                    "--",
                    str(helper),
                    valid_live["base_url"],
                    valid_live["provision"],
                    valid_live["marker"],
                    valid_live["target_sha"],
                ],
            )
            self.assertEqual(
                run_child.call_args.kwargs,
                {
                    "timeout_seconds": platform_workflow_remote_dispatch.LIVE_LAUNCH_OPERATION_TIMEOUT_SECONDS,
                    "expected_live_launch_sha": valid_live["target_sha"],
                    "expected_live_app_sha": valid_live["target_sha"],
                    "expected_live_marker_sha256": hashlib.sha256(
                        valid_live["marker"].encode("ascii")
                    ).hexdigest(),
                },
            )

        def run_status_child(lines: tuple[str, ...], exit_code: int) -> tuple[int, str]:
            script = "import sys; " + "".join(
                f"print({line!r})\n" for line in lines
            ) + f"raise SystemExit({exit_code})"
            output = StringIO()
            with redirect_stdout(output):
                child_status = platform_workflow_remote_dispatch._run_bounded_child(
                    [sys.executable, "-c", script],
                    timeout_seconds=2,
                    expected_live_launch_sha=status_sha,
                )
            return child_status, output.getvalue()

        good_status = (
            "LIVE_LAUNCH_STATUS schema=2 status=passed stage=complete check=none "
            f"child_exit=0 source_sha={status_sha}"
        )
        failed_status = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=identity check=none "
            f"child_exit=1 source_sha={status_sha}"
        )
        with self.subTest(live_status="success"):
            self.assertEqual(
                run_status_child((good_status,), 0), (0, good_status + "\n")
            )
        with self.subTest(live_status="fixed_failure"):
            self.assertEqual(
                run_status_child((failed_status,), 1), (1, failed_status + "\n")
            )
        for lines, child_exit in (
            (("PRIVATE_CHILD_OUTPUT", good_status), 0),
            ((good_status,), 1),
            ((good_status.replace(status_sha, "b" * 40),), 0),
            (("x" * 300, good_status), 0),
        ):
            with self.subTest(live_status="invalid", child_exit=child_exit):
                result, sanitized = run_status_child(lines, child_exit)
                self.assertEqual(result, child_exit or 2)
                self.assertIn("stage=trusted_entry", sanitized)
                self.assertIn("check=protocol", sanitized)
                self.assertNotIn("PRIVATE_CHILD_OUTPUT", sanitized)
                self.assertNotIn("x" * 300, sanitized)

        with tempfile.TemporaryDirectory() as directory:
            heartbeat = Path(directory) / "heartbeat"
            child_pid = Path(directory) / "child-pid"
            fork_script = textwrap.dedent(
                f"""
                import os, signal, sys, time
                child = os.fork()
                if child == 0:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    with open({str(child_pid)!r}, "w", encoding="ascii") as stream:
                        stream.write(str(os.getpid()))
                    while True:
                        with open({str(heartbeat)!r}, "a", encoding="ascii") as stream:
                            stream.write("x")
                        time.sleep(0.005)
                signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
                time.sleep(0.03)
                print("x" * 8192, flush=True)
                while True:
                    time.sleep(1)
                """
            )
            output = StringIO()
            with patch.object(
                platform_workflow_remote_dispatch,
                "CHILD_TERMINATION_GRACE_SECONDS",
                0.1,
            ), patch.object(
                platform_workflow_remote_dispatch,
                "LIVE_LAUNCH_STREAM_MAX_BYTES",
                1024,
            ), redirect_stdout(output):
                result = platform_workflow_remote_dispatch._run_bounded_child(
                    [sys.executable, "-c", fork_script],
                    timeout_seconds=2,
                    expected_live_launch_sha=status_sha,
                )
            self.assertEqual(result, 2)
            self.assertIn("stage=trusted_entry", output.getvalue())
            self.assertIn("check=stream_limit", output.getvalue())
            self.assertTrue(child_pid.exists())
            heartbeat_size = heartbeat.stat().st_size
            time.sleep(0.05)
            self.assertEqual(heartbeat.stat().st_size, heartbeat_size)

        sanitizer_match = re.search(
            r'/usr/bin/python3 - "\$raw_report" "\$safe_report" '
            r'"\$SUPERVISOR_STATUS" \\\s*'
            r'"\$GITHUB_SHA" "\$APP_TARGET_SHA" "\$SOURCE_BINDING_SHA256" "\$LIVE_MARKER" '
            r'<<\'PY\'\n(.*?)\n          PY',
            source,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(sanitizer_match)
        assert sanitizer_match is not None
        sanitizer = textwrap.dedent(sanitizer_match.group(1))

        def sanitize_status(line: bytes, ssh_status: int, *, sha: str = status_sha):
            with tempfile.TemporaryDirectory() as directory:
                raw_path = Path(directory) / "raw.log"
                safe_path = Path(directory) / "safe.json"
                raw_path.write_bytes(line)
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        sanitizer,
                        str(raw_path),
                        str(safe_path),
                        str(ssh_status),
                        sha,
                        sha,
                        "",
                        "liveqa-count-contract",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                return json.loads(safe_path.read_text(encoding="utf-8"))

        count_fields = {
            "run_status": "passed",
            "logical_total": 66,
            "logical_pass": 56,
            "logical_fail": 0,
            "logical_expected_fail": 0,
            "logical_flaky": 0,
            "logical_skip": 10,
            "logical_interrupted": 0,
            "attempt_total": 66,
            "attempt_pass": 56,
            "attempt_fail": 0,
            "attempt_skip": 10,
            "attempt_interrupted": 0,
            "attempt_timedout": 0,
            "source_sha": status_sha,
            "app_sha": status_sha,
            "marker_sha256": hashlib.sha256(b"liveqa-count-contract").hexdigest(),
        }
        counts_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={count_fields[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
            + "\n"
        )
        success_diagnostic = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none "
            "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0\n"
        )
        passed_report = sanitize_status(
            (counts_line + success_diagnostic + good_status + "\n").encode(), 0
        )
        self.assertEqual(passed_report["status"], "passed")
        self.assertTrue(passed_report["success"])
        self.assertEqual(passed_report["child_diagnostic"]["kind"], "none")
        self.assertEqual(passed_report["failure_reason"], "none")
        self.assertEqual(passed_report["test_count"], 56)
        self.assertEqual(passed_report["logical_counts"]["logical_total"], 66)
        self.assertEqual(passed_report["logical_counts"]["logical_skip"], 10)
        self.assertEqual(passed_report["attempt_counts"]["attempt_pass"], 56)
        self.assertEqual(passed_report["tests"], [])
        self.assertEqual(passed_report["stage"], "complete")
        self.assertEqual(passed_report["check_id"], "none")
        self.assertEqual(passed_report["source_git_sha"], status_sha)
        self.assertEqual(passed_report["app_target_sha"], status_sha)
        self.assertIsNone(passed_report["source_binding_sha256"])
        self.assertNotIn("public_failure_cleanup", passed_report)
        validator_match = re.search(
            r'/usr/bin/python3 - "\$RUNNER_TEMP/live-launch-report\.json" \\\s*'
            r'"\$GITHUB_SHA" <<\'PY\'\n(.*?)\n\s*PY',
            source,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(validator_match)
        assert validator_match is not None
        validator_script = textwrap.dedent(validator_match.group(1))
        with tempfile.TemporaryDirectory(prefix="live-launch-validator-") as directory:
            report_path = Path(directory) / "report.json"
            report_path.write_text(json.dumps(passed_report), encoding="utf-8")
            valid_summary = subprocess.run(
                [sys.executable, "-", str(report_path), status_sha],
                input=validator_script,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(valid_summary.returncode, 0, valid_summary.stderr)
            inconsistent_status = {**passed_report, "status": "failed"}
            report_path.write_text(json.dumps(inconsistent_status), encoding="utf-8")
            rejected_summary = subprocess.run(
                [sys.executable, "-", str(report_path), status_sha],
                input=validator_script,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(rejected_summary.returncode, 0)

        failed_fields = {
            **count_fields,
            "run_status": "failed",
            "logical_pass": 53,
            "logical_fail": 3,
            "attempt_pass": 53,
            "attempt_fail": 3,
        }
        failed_counts_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={failed_fields[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
        )
        failed_identities = [
            ["patch_owner_sections_slot_1", project, "failed", 1]
            for project in ("live-desktop", "live-mobile", "live-webkit-mobile")
        ]
        summary_payload = {
            "schema": 1,
            "gate": "public-live-qa.a1b2c3d4",
            "source_sha": status_sha,
            "app_sha": status_sha,
            "marker_sha256": hashlib.sha256(b"liveqa-count-contract").hexdigest(),
            "run_status": "failed",
            "failure_reason": "private_store_available",
            "failures": failed_identities,
        }
        summary_token = base64.urlsafe_b64encode(
            json.dumps(summary_payload, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=").decode("ascii")
        failed_diagnostic = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_published "
            "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1 "
            f"failure_reason=private_store_available failure_summary={summary_token}\n"
        )
        failed_browser_status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa check=browser_qa "
            f"child_exit=1 source_sha={status_sha}\n"
        )
        diagnosed_failure = sanitize_status(
            (failed_counts_line + "\n" + failed_diagnostic + failed_browser_status_line).encode(), 1
        )
        self.assertEqual(diagnosed_failure["status"], "failed")
        self.assertFalse(diagnosed_failure["success"])
        self.assertEqual(diagnosed_failure["tests"], [])
        self.assertEqual(
            diagnosed_failure["browser_failure_metadata"]["failures"],
            failed_identities,
        )
        passed_rejected_fields = {
            **count_fields,
            "logical_pass": 55,
            "logical_flaky": 1,
            "attempt_pass": 55,
            "attempt_fail": 1,
        }
        passed_rejected_counts_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={passed_rejected_fields[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
        )
        passed_rejected_identity = [["patch_owner_sections_slot_1", "live-desktop", "failed", 1]]
        passed_rejected_summary = dict(
            summary_payload,
            run_status="passed",
            failures=passed_rejected_identity,
        )
        passed_rejected_token = base64.urlsafe_b64encode(
            json.dumps(passed_rejected_summary, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=").decode("ascii")
        passed_rejected_diagnostic = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_published "
            "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
            f"failure_reason=private_store_available failure_summary={passed_rejected_token}\n"
        )
        passed_rejected_failure = sanitize_status(
            (
                passed_rejected_counts_line
                + "\n"
                + passed_rejected_diagnostic
                + "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=cleaned\n"
                + failed_browser_status_line
            ).encode(),
            1,
        )
        self.assertEqual(passed_rejected_failure["status"], "failed")
        self.assertFalse(passed_rejected_failure["success"])
        self.assertEqual(
            passed_rejected_failure["public_failure_cleanup"], {"status": "cleaned"}
        )
        self.assertEqual(
            passed_rejected_failure["browser_failure_metadata"]["run_status"], "passed"
        )
        cleaned_failure = sanitize_status(
            (
                failed_counts_line
                + "\n"
                + failed_diagnostic
                + "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=cleaned\n"
                + failed_browser_status_line
            ).encode(),
            1,
        )
        self.assertEqual(cleaned_failure["status"], "failed")
        self.assertFalse(cleaned_failure["success"])
        self.assertEqual(cleaned_failure["stage"], "browser_qa")
        self.assertEqual(cleaned_failure["public_failure_cleanup"], {"status": "cleaned"})
        self.assertEqual(cleaned_failure["line_count"], 4)
        recovery_required = sanitize_status(
            (
                failed_counts_line
                + "\n"
                + failed_diagnostic
                + "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                + "state=live-user-qa.Abc123\n"
                + failed_browser_status_line
            ).encode(),
            1,
        )
        self.assertEqual(
            recovery_required["public_failure_cleanup"],
            {"status": "recovery_required", "state": "live-user-qa.Abc123"},
        )
        invalid_cleanup = sanitize_status(
            (
                failed_counts_line
                + "\n"
                + failed_diagnostic
                + "LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                + "state=../bad\n"
                + failed_browser_status_line
            ).encode(),
            1,
        )
        self.assertEqual(invalid_cleanup["status"], "unavailable")
        self.assertIsNone(invalid_cleanup.get("public_failure_cleanup"))
        self.assertNotIn("public_failure_cleanup", invalid_cleanup)
        with tempfile.TemporaryDirectory(prefix="live-launch-validator-failure-") as directory:
            report_path = Path(directory) / "report.json"
            report_path.write_text(json.dumps(diagnosed_failure), encoding="utf-8")
            valid_failed_summary = subprocess.run(
                [sys.executable, "-", str(report_path), status_sha],
                input=validator_script,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                valid_failed_summary.returncode,
                0,
                f"{valid_failed_summary.stderr}; report={diagnosed_failure!r}",
            )
            invalid_failed = dict(diagnosed_failure, browser_failure_metadata=None)
            report_path.write_text(json.dumps(invalid_failed), encoding="utf-8")
            rejected_failed_summary = subprocess.run(
                [sys.executable, "-", str(report_path), status_sha],
                input=validator_script,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(rejected_failed_summary.returncode, 0)

        fallback_payload = dict(summary_payload, failure_reason="private_store_unavailable")
        fallback_token = base64.urlsafe_b64encode(
            json.dumps(fallback_payload, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=").decode("ascii")
        fallback_diagnostic = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
            "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
            f"failure_reason=private_store_unavailable failure_summary={fallback_token}\n"
        )
        diagnosed_fallback = sanitize_status(
            (failed_counts_line + "\n" + fallback_diagnostic + failed_browser_status_line).encode(), 1
        )
        self.assertEqual(diagnosed_fallback["status"], "failed")
        self.assertEqual(
            diagnosed_fallback["error_class_counts"],
            {"browser_test_failure": 3},
        )
        with tempfile.TemporaryDirectory(prefix="live-launch-validator-fallback-") as directory:
            report_path = Path(directory) / "report.json"
            report_path.write_text(json.dumps(diagnosed_fallback), encoding="utf-8")
            valid_fallback_summary = subprocess.run(
                [sys.executable, "-", str(report_path), status_sha],
                input=validator_script,
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(valid_fallback_summary.returncode, 0, valid_fallback_summary.stderr)
        no_pass_fields = {
            **count_fields,
            "logical_pass": 0,
            "logical_expected_fail": 1,
            "logical_skip": 65,
            "attempt_total": 66,
            "attempt_pass": 0,
            "attempt_fail": 1,
            "attempt_skip": 65,
        }
        no_pass_counts_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={no_pass_fields[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
            + "\n"
        )
        no_pass_report = sanitize_status(
            (no_pass_counts_line + good_status + "\n").encode(), 0
        )
        self.assertEqual(no_pass_report["status"], "failed")
        self.assertFalse(no_pass_report["success"])
        self.assertEqual(no_pass_report["logical_counts"]["logical_pass"], 0)
        self.assertEqual(no_pass_report["logical_counts"]["logical_expected_fail"], 1)
        self.assertEqual(no_pass_report["logical_counts"]["logical_skip"], 65)
        self.assertEqual(no_pass_report["test_count"], 1)
        self.assertEqual(no_pass_report["failure_reason"], "coverage_incomplete")
        failed_report = sanitize_status((failed_status + "\n").encode(), 1)
        self.assertEqual(failed_report["status"], "failed")
        self.assertIsNone(failed_report["test_count"])
        self.assertEqual(failed_report["stage"], "identity")
        self.assertEqual(failed_report["failure_reason"], "child_failed")
        checked_failure_status = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=validation "
            "check=provision_marker child_exit=1 "
            f"source_sha={status_sha}\n"
        )
        checked_failure = sanitize_status(checked_failure_status.encode(), 1)
        self.assertEqual(checked_failure["status"], "failed")
        self.assertEqual(checked_failure["check_id"], "provision_marker")
        for malformed, reason, error_classes in (
            (
                (counts_line.replace(status_sha, "b" * 40) + good_status + "\n").encode(),
                "counts_unavailable",
                {"other": 1},
            ),
            (
                (good_status + "\nPRIVATE_OUTPUT\n").encode(),
                "marker_unavailable",
                {"unclassified_child_or_dispatch_failure": 1},
            ),
            (
                b"x" * 300,
                "marker_unavailable",
                {"unclassified_child_or_dispatch_failure": 1},
            ),
            (
                b"",
                "marker_unavailable",
                {"unclassified_child_or_dispatch_failure": 1},
            ),
        ):
            report = sanitize_status(malformed, 0)
            self.assertEqual(report["status"], "unavailable")
            self.assertIsNone(report["test_count"])
            self.assertEqual(report["failure_reason"], reason)
            self.assertEqual(report["error_class_counts"], error_classes)
            self.assertNotIn("PRIVATE_OUTPUT", json.dumps(report))

        # The local handoff is an atomic private file, not a shell fragment or
        # an Actions artifact.
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "input.json"
            self.assertEqual(
                platform_workflow_input_guard.main(
                    [
                        "live",
                        "--output",
                        str(output),
                        "--base-url",
                        valid_live["base_url"],
                        "--provision",
                        valid_live["provision"],
                        "--marker",
                        valid_live["marker"],
                        "--target-sha",
                        valid_live["target_sha"],
                    ]
                ),
                0,
            )
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                json.loads(output.read_text(encoding="utf-8")),
                {
                    "schema": "1",
                    "base_url": valid_live["base_url"],
                    "provision": valid_live["provision"],
                    "marker": valid_live["marker"],
                    "target_sha": valid_live["target_sha"],
                },
            )

            symlink_target = Path(directory) / "symlink-target.json"
            symlink_target.write_text("{}\n", encoding="utf-8")
            symlink_output = Path(directory) / "symlink-output.json"
            symlink_output.symlink_to(symlink_target)
            with self.assertRaises(WorkflowInputError):
                platform_workflow_input_guard._write_private_json(
                    symlink_output,
                    {"schema": "1"},
                )
            symlink_parent = Path(directory) / "symlink-parent"
            symlink_parent_target = Path(directory) / "real-parent"
            symlink_parent_target.mkdir()
            symlink_parent.symlink_to(symlink_parent_target, target_is_directory=True)
            with self.assertRaises(WorkflowInputError):
                platform_workflow_input_guard._write_private_json(
                    symlink_parent / "input.json",
                    {"schema": "1"},
                )

        # Every production dispatch input that reaches the assigned workflow
        # set is parsed before a step receives an SSH secret.  Keep these as
        # table-driven contracts so adding another confirmation/SHA surface
        # does not create a second test identity in the catalog.
        confirmation_cases = (
            ("platform-production-release-recover.yml", "RECOVER-PENDING-RELEASE"),
            ("platform-production-service-recovery.yml", "RECOVER-DEADLOCK-WEB"),
            (
                "platform-production-storage-maintenance.yml",
                "APPLY-PRODUCTION-STORAGE-MAINTENANCE",
            ),
        )
        sha_cases = (
            "platform-production-as12-proof.yml",
            "platform-production-storage-diagnostics.yml",
            "platform-production-storage-maintenance.yml",
            "platform-production-web-runtime-diagnostics.yml",
        )
        workflow_dir = REPO_ROOT / ".github/workflows"
        legacy_abort = (workflow_dir / "platform-production-release-abort.yml").read_text(
            encoding="utf-8"
        )
        legacy_secret_position = legacy_abort.index("secrets.PROD_SSH")
        self.assertIn(
            'test "$RECOVERY_CONFIRMATION" = "ABORT-LEGACY-RELEASE"',
            legacy_abort[:legacy_secret_position],
        )
        self.assertIn(
            'test "$GITHUB_REF" = "refs/heads/dev"',
            legacy_abort[:legacy_secret_position],
        )
        for filename, expected in confirmation_cases:
            source = (workflow_dir / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename, input="confirmation"):
                # These recovery workflows validate the exact confirmation in
                # the runner before their SSH-secret step.  Some use the
                # shared parser; the older recovery wrappers intentionally
                # keep an inline literal check because they do not checkout a
                # repository on the secret-bearing job.
                secret_position = source.index("secrets.PROD_SSH")
                validation_source = source[:secret_position]
                self.assertIn(expected, validation_source)
                if "platform_workflow_input_guard.py confirmation" in source:
                    marker = "platform_workflow_input_guard.py confirmation"
                    self.assertIn(f'--expected "{expected}"', source)
                    self.assertLess(source.index(marker), secret_position)
                else:
                    self.assertRegex(
                        validation_source,
                        rf"(?s)(?:case|test) .*{re.escape(expected)}",
                    )
                for value in (
                    expected,
                    expected + " ",
                    expected + "\n",
                    expected + ";id",
                    expected.replace("-", "_") + "$(id)",
                    "é" + expected,
                    expected + "\x01",
                    expected + "\x00",
                ):
                    if value == expected:
                        self.assertEqual(validate_confirmation(value, expected), expected)
                    else:
                        with self.assertRaises(WorkflowInputError):
                            validate_confirmation(value, expected)

        for filename in sha_cases:
            source = (workflow_dir / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename, input="target_sha"):
                marker = "platform_workflow_input_guard.py sha"
                secret_position = source.index("secrets.PROD_SSH")
                validation_source = source[:secret_position]
                if marker in source:
                    self.assertLess(source.index(marker), secret_position)
                else:
                    # The storage wrappers validate their exact SHA inline
                    # before exposing SSH secrets; keep that fixture contract
                    # explicit instead of requiring a checkout-side parser.
                    self.assertRegex(
                        validation_source,
                        r'\[\[ "\$EXPECTED_SHA" =~ \^\[0-9a-f\]\{40\}\$ \]\]',
                    )
                for value in (
                    "a" * 40,
                    "A" * 40,
                    "a" * 39,
                    "a" * 41,
                    "a" * 20 + "\n" + "a" * 19,
                    "$(id)",
                    "é" * 40,
                    "a" * 39 + "\x01",
                    "a" * 39 + "\x00",
                ):
                    if value == "a" * 40:
                        self.assertEqual(validate_target_sha(value), value)
                    else:
                        with self.assertRaises(WorkflowInputError):
                            validate_target_sha(value)

        for filename, marker in (
            (
                "platform-production-profile-review-fixture.yml",
                '"RUN-PRODUCTION-PROFILE-REVIEW"',
            ),
            ("platform-live-user-qa.yml", '"RUN-LIVE-USER-QA"'),
        ):
            source = (workflow_dir / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename, input="remote-revalidation"):
                if filename == "platform-live-user-qa.yml":
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        source,
                    )
                    self.assertIn("TARGET_SHA", source)
                    self.assertIn("APP_TARGET_SHA", source)
                    self.assertIn("HANDOFF_ARTIFACT_ID", source)
                    self.assertIn('metadata.get("digest")', source)
                    self.assertIn('hashlib.sha256(binding_bytes).hexdigest()', source)
                    self.assertIn("LIVE_USER_HANDOFF_VERIFIED", source)
                    self.assertNotIn("download-live-handoff", source)
                    secret_job = source.split("  live-user-qa:\n", 1)[1]
                    self.assertNotIn("actions/checkout", secret_job)
                    self.assertNotIn("platform_noop_source_binding.py", secret_job)
                    self.assertNotIn("bash -s", source)
                    continue
                self.assertIn('input_guard="$runtime/current/tools/platform_workflow_input_guard.py"', source)
                self.assertIn('"$input_guard" confirmation', source)
                self.assertIn(f"--expected {marker}", source)
                self.assertIn('"$input_guard" sha --value "$target_sha"', source)

        for filename in (
            "platform-production-profile-review-fixture.yml",
            "platform-live-user-qa.yml",
            "platform-production-storage-diagnostics.yml",
            "platform-production-storage-maintenance.yml",
            "platform-patch-translation-qa.yml",
        ):
            source = (workflow_dir / filename).read_text(encoding="utf-8")
            with self.subTest(workflow=filename, input="helper-failure"):
                if filename == "platform-live-user-qa.yml":
                    self.assertIn(
                        "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                        source,
                    )
                    self.assertIn("TARGET_SHA", source)
                    self.assertIn("APP_TARGET_SHA", source)
                    self.assertIn("HANDOFF_ARTIFACT_ID", source)
                    self.assertIn('metadata.get("digest")', source)
                    self.assertNotIn("download-live-handoff", source)
                    secret_job = source.split("  live-user-qa:\n", 1)[1]
                    self.assertNotIn("actions/checkout", secret_job)
                    self.assertNotIn("platform_noop_source_binding.py", secret_job)
                    continue
                self.assertIn(
                    'test -f "$input_guard" && test ! -L "$input_guard"',
                    source,
                )

        translation_source = (workflow_dir / "platform-patch-translation-qa.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("platform_workflow_input_guard.py bounded-int", translation_source)
        self.assertNotRegex(translation_source, r'\[\[ "\$MAX_OPENAI_CALLS" =~')

        self.assertEqual(validate_bounded_integer("4", minimum=1, maximum=4), "4")
        for value in ("0", "5", "4\n", "$(id)", "é", "04"):
            with self.subTest(bounded_integer=value):
                with self.assertRaises(WorkflowInputError):
                    validate_bounded_integer(value, minimum=1, maximum=4)
        self.assertEqual(validate_run_id("1"), "1")
        self.assertEqual(validate_run_id("9" * 32), "9" * 32)
        for value in ("0", "00", "01", "9" * 33, "1\n", "$(id)"):
            with self.subTest(run_id=value):
                with self.assertRaises(WorkflowInputError):
                    validate_run_id(value)
        self.assertEqual(
            validate_utc_timestamp("2026-09-09T09:33:00Z"),
            "2026-09-09T09:33:00Z",
        )
        for value in (
            "2026-09-09T09:33:00Z\n",
            "2026-09-09T09:33:00+00:00",
            "2026-09-09T09:33:00Z;id",
            "2026-09-09T09:33:00Z$(id)",
            "2026-09-09T09:33:00Zé",
        ):
            with self.subTest(utc_timestamp=value):
                with self.assertRaises(WorkflowInputError):
                    validate_utc_timestamp(value)

    def test_deployment_payload_is_bounded_and_dispatch_has_fixed_argv(self) -> None:
        valid = {
            "schema": 1,
            "mode": "preflight",
            "runtime_profile": "baseline",
            "release_slug": "gha-123456-2-aaaaaaaaaaaa",
            "target_sha": "a" * 40,
            "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-123456-2",
            "classifier_run_id": "123456",
            "classifier_run_attempt": "2",
            "web_compression": "enabled",
        }
        host_tools = {
            "schema": 1,
            "target_sha": "a" * 40,
            "host_tools_sha": "b" * 40,
            "artifact_id": "123456",
            "artifact_name": "platform-host-tools-bundle-123456-2",
            "artifact_size": "4096",
            "artifact_digest": "c" * 64,
            "bundle_sha256": "d" * 64,
            "manifest_sha256": "e" * 64,
            "capabilities_sha256": "f" * 64,
            "files_contract_sha256": "0" * 64,
            "modes_contract_sha256": "1" * 64,
            "producer_workflow_path": platform_workflow_input_guard.HOST_TOOLS_PRODUCER_WORKFLOW_PATH,
            "source_ref": "refs/heads/dev",
            "source_digest": "a" * 40,
            "producer_run_id": "123456",
            "producer_run_attempt": "2",
            "producer_job_id": "654321",
        }
        valid_deploy = {**valid, "schema": 2, "host_tools": host_tools}
        target_sha = "a" * 40
        target_slug = "gha-123456-2-" + target_sha[:12]
        baseline_sha = "b" * 40
        baseline_slug = "gha-123457-1-" + baseline_sha[:12]
        classifier_id = valid["classifier_run_id"]
        classifier_attempt = valid["classifier_run_attempt"]
        security_digest = "d" * 64
        target_gate = _gate_envelope(
            source_sha=target_sha,
            release_slug=target_slug,
            archive_sha256="b" * 64,
            outer_id="456",
            outer_digest="sha256:" + "c" * 64,
            origin_run_id="123456",
            origin_attempt="2",
            qa_run_id="123456",
            qa_attempt="2",
            classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt,
            security_digest=security_digest,
            baseline_proof_digest="none",
        )
        baseline_gate = _gate_envelope(
            source_sha=baseline_sha,
            release_slug=baseline_slug,
            archive_sha256="6" * 64,
            outer_id="654",
            outer_digest="sha256:" + "5" * 64,
            origin_run_id="123457",
            origin_attempt="1",
            qa_run_id="123456",
            qa_attempt="2",
            classifier_run_id=classifier_id,
            classifier_attempt=classifier_attempt,
            security_digest=security_digest,
            baseline_proof_digest="none",
        )
        baseline_identity = {
            "schema": 1,
            "source_sha": baseline_sha,
            "release_slug": baseline_slug,
            "release_json_sha256": "9" * 64,
            "current_link_dev": 7,
            "current_link_ino": 8,
            "release_dev": 7,
            "release_ino": 9,
            "pending_operation": False,
        }
        compatibility_receipt, compatibility_sha = _baseline_compatibility_receipt(
            baseline_gate["archive_origin"], target_gate["archive_origin"]
        )
        valid_candidate_deploy = {
            **valid_deploy,
            "schema": 6,
            "mode": "deploy",
            "baseline_identity": baseline_identity,
            "candidate_gate": target_gate,
            "baseline_candidate_gate": baseline_gate,
            "security_provenance_digest": security_digest,
            "baseline_runtime_proof_digest": "none",
            "baseline_compatibility_receipt": compatibility_receipt,
            "baseline_compatibility_receipt_sha256": compatibility_sha,
        }
        self.assertEqual(
            validate_deployment_payload(valid_candidate_deploy)["mode"], "deploy"
        )
        self.assertEqual(
            validate_deployment_payload({
                **valid_deploy,
                "runtime_profile": "authenticated-read-admission-24x8-native",
            })["runtime_profile"],
            "authenticated-read-admission-24x8-native",
        )
        for invalid_payload in (
            {**valid, "schema": 2},
            {**valid_deploy, "mode": "deploy"},
            {**valid_deploy, "schema": 1},
            {**valid_deploy, "schema": 3},
        ):
            with self.subTest(schema_payload=invalid_payload):
                with self.assertRaises(WorkflowInputError):
                    validate_deployment_payload(invalid_payload)
        invalid_values = {
            "mode": (
                "x; touch /tmp/pwn #",
                '"deploy"',
                "deploy\npreflight",
                "$(id)",
                "`id`",
                "--deploy",
                "déploy",
                "deploy\x01",
                "deploy\x00",
                "d" * 181,
            ),
            "runtime_profile": (
                "x; touch /tmp/pwn #",
                'baseline";id',
                "baseline\nprofile",
                "$(id)",
                "`id`",
                "--profile",
                "baseline-é",
                "baseline\x01",
                "baseline\x00",
                "p" * 181,
            ),
            "release_slug": (
                "x; touch /tmp/pwn #",
                'release"quote',
                "release\nslug",
                "$(id)",
                "`id`",
                "--release",
                "release-é",
                "release\x01",
                "release\x00",
                "r" * 181,
                "gha-123456-2-bbbbbbbbbbbb",
                "gha-123456-2-aaaaaaaaaaa",
                "gha-123456-2-aaaaaaaaaaaaa",
                "gha-123456-0-aaaaaaaaaaaa",
                "gha-123456-2-AAAAAAAAAAAA",
            ),
            "target_sha": (
                "x; touch /tmp/pwn #",
                '"' + "a" * 38 + '"',
                "a" * 20 + "\n" + "a" * 19,
                "$(id)",
                "`id`",
                "--" + "a" * 38,
                "é" * 40,
                "a" * 39 + "\x01",
                "a" * 39 + "\x00",
                "a" * 41,
            ),
            "artifact_remote_dir": (
                "/tmp/old-sparky-platform-artifact-1-2;id",
                "/tmp/old-sparky-platform-artifact-1-2\n",
                "/tmp/old-sparky-platform-artifact-$(id)-2",
                "/tmp/old-sparky-platform-artifact-`id`-2",
                "/tmp/old-sparky-platform-artifact---",
                "/tmp/old-sparky-platform-artifact-é-2",
                "/tmp/old-sparky-platform-artifact-1-\x00",
                "/tmp/old-sparky-platform-artifact-" + "1" * 33 + "-2",
            ),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(WorkflowInputError):
                        validate_deployment_payload({**valid, field: value})

        invalid_payload = {**valid, "runtime_profile": "$(id)"}
        stdin = TextIOWrapper(
            BytesIO((json.dumps(invalid_payload) + "\n").encode("utf-8")),
            encoding="utf-8",
        )
        stderr = StringIO()
        with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
            patch.object(platform_workflow_remote_dispatch.subprocess, "run") as run, \
            patch.object(platform_workflow_remote_dispatch.subprocess, "Popen") as popen, \
            redirect_stderr(stderr):
            self.assertEqual(
                platform_workflow_remote_dispatch.main(["production-deploy"]),
                2,
            )
        run.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(stderr.getvalue(), "remote workflow input is invalid\n")
        self.assertNotIn("$(id)", stderr.getvalue())

        # A deploy handoff without the final immutable host-tools contract is
        # rejected before either privileged dispatcher command is reached.
        stdin = TextIOWrapper(
            BytesIO((json.dumps(valid) + "\n").encode("utf-8")),
            encoding="utf-8",
        )
        stderr = StringIO()
        with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
            patch.object(platform_workflow_remote_dispatch, "_trusted_generation", return_value=True), \
            patch.object(platform_workflow_remote_dispatch.subprocess, "run") as run, \
            redirect_stderr(stderr):
            self.assertEqual(
                platform_workflow_remote_dispatch.main(["production-deploy"]),
                2,
            )
        run.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")

        with tempfile.TemporaryDirectory() as directory:
            tools_root = Path(directory)
            helper = tools_root / "platform_production_deploy_supervisor.sh"
            helper.write_text("#!/bin/sh\n", encoding="utf-8")
            helper.chmod(0o555)
            stored_receipts: dict[str, dict[str, str]] = {}
            stored_compatibility: dict[str, str] | None = None

            def store_candidate_receipt(
                payload: dict[str, object], *, slot: str,
                expected_source_sha: str, expected_release_slug: str,
            ) -> dict[str, str] | None:
                envelope = payload[slot]
                if not isinstance(envelope, dict):
                    return None
                receipt = envelope["receipt"]
                archive = envelope["archive_origin"]
                raw = (json.dumps(
                    receipt, ensure_ascii=True, sort_keys=True, separators=(",", ":")
                ) + "\n").encode("ascii")
                digest = hashlib.sha256(raw).hexdigest()
                if (
                    envelope["receipt_sha256"] != digest
                    or archive["source_sha"] != expected_source_sha
                    or archive["release_slug"] != expected_release_slug
                    or receipt["source_sha"] != expected_source_sha
                    or receipt["release_slug"] != expected_release_slug
                ):
                    return None
                path = (
                    tools_root / "candidate-acceptance" / slot
                    / expected_release_slug / f"{digest}.json"
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                path.chmod(0o600)
                result = {
                    "path": str(path), "sha256": digest,
                    "source_sha": expected_source_sha,
                    "release_slug": expected_release_slug,
                    "artifact_sha256": str(archive["artifact_sha256"]),
                }
                stored_receipts[slot] = result
                return result

            def store_compatibility_receipt(
                payload: dict[str, object],
            ) -> dict[str, str] | None:
                nonlocal stored_compatibility
                receipt = payload["baseline_compatibility_receipt"]
                digest = payload["baseline_compatibility_receipt_sha256"]
                baseline = payload["baseline_candidate_gate"]["archive_origin"]
                raw = (json.dumps(
                    receipt, ensure_ascii=True, sort_keys=True, separators=(",", ":")
                ) + "\n").encode("ascii")
                actual_digest = hashlib.sha256(raw).hexdigest()
                if actual_digest != digest:
                    return None
                path = (
                    tools_root / "baseline-compatibility"
                    / str(baseline["release_slug"]) / f"{actual_digest}.json"
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                path.chmod(0o600)
                stored_compatibility = {"path": str(path), "sha256": actual_digest}
                return stored_compatibility

            store_candidate = Mock(side_effect=store_candidate_receipt)
            store_compatibility = Mock(side_effect=store_compatibility_receipt)
            stdin = TextIOWrapper(
                BytesIO((json.dumps(valid_candidate_deploy) + "\n").encode("utf-8")),
                encoding="utf-8",
            )
            with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
                patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_root), \
                patch.object(platform_workflow_remote_dispatch, "DEPLOY_HELPER", helper), \
                patch.object(platform_workflow_remote_dispatch, "_trusted_generation", return_value=True), \
                patch.object(platform_workflow_remote_dispatch, "_verify_host_tools_contract", return_value=True), \
                patch.object(platform_workflow_remote_dispatch, "_store_candidate_gate_receipt", store_candidate), \
                patch.object(platform_workflow_remote_dispatch, "_store_baseline_compatibility_receipt", store_compatibility), \
                patch.object(
                    platform_workflow_remote_dispatch, "_run_bounded_child", return_value=0
                ) as run_child:
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["production-deploy"]),
                    0,
                )
            self.assertEqual(
                [
                    (call.kwargs["slot"], call.kwargs["expected_source_sha"],
                     call.kwargs["expected_release_slug"])
                    for call in store_candidate.call_args_list
                ],
                [
                    ("candidate_gate", target_sha, target_slug),
                    ("baseline_candidate_gate", baseline_sha, baseline_slug),
                ],
            )
            store_compatibility.assert_called_once_with(
                validate_deployment_payload(valid_candidate_deploy)
            )
            candidate_storage = stored_receipts["candidate_gate"]
            baseline_storage = stored_receipts["baseline_candidate_gate"]
            self.assertIsNotNone(stored_compatibility)
            compatibility_storage = stored_compatibility
            self.assertEqual(
                candidate_storage,
                {
                    "path": candidate_storage["path"],
                    "sha256": valid_candidate_deploy["candidate_gate"]["receipt_sha256"],
                    "source_sha": target_sha,
                    "release_slug": target_slug,
                    "artifact_sha256": valid_candidate_deploy["candidate_gate"]["archive_origin"]["artifact_sha256"],
                },
            )
            self.assertEqual(
                baseline_storage,
                {
                    "path": baseline_storage["path"],
                    "sha256": valid_candidate_deploy["baseline_candidate_gate"]["receipt_sha256"],
                    "source_sha": baseline_sha,
                    "release_slug": baseline_slug,
                    "artifact_sha256": valid_candidate_deploy["baseline_candidate_gate"]["archive_origin"]["artifact_sha256"],
                },
            )
            assert compatibility_storage is not None
            self.assertEqual(
                compatibility_storage["sha256"],
                valid_candidate_deploy["baseline_compatibility_receipt_sha256"],
            )
            baseline_json = json.dumps(
                baseline_identity, ensure_ascii=True, sort_keys=True, separators=(",", ":")
            ).encode("ascii")
            self.assertEqual(
                run_child.call_args.args[0],
                [
                    "/usr/bin/sudo",
                    "-n",
                    "--",
                    str(helper),
                    valid_candidate_deploy["target_sha"],
                    valid_candidate_deploy["release_slug"],
                    valid_candidate_deploy["mode"],
                    valid_candidate_deploy["artifact_remote_dir"],
                    valid_candidate_deploy["runtime_profile"],
                    host_tools["host_tools_sha"],
                    host_tools["manifest_sha256"],
                    host_tools["capabilities_sha256"],
                    base64.b64encode(baseline_json).decode("ascii"),
                    candidate_storage["path"],
                    candidate_storage["sha256"],
                    candidate_storage["artifact_sha256"],
                    baseline_storage["path"],
                    baseline_storage["sha256"],
                    baseline_storage["artifact_sha256"],
                    baseline_sha,
                    baseline_slug,
                    compatibility_storage["path"],
                    compatibility_storage["sha256"],
                ],
            )
            self.assertEqual(
                run_child.call_args.kwargs,
                {
                    "timeout_seconds": platform_workflow_remote_dispatch.DEPLOY_OPERATION_TIMEOUT_SECONDS,
                    "expected_release_marker": (
                        valid_candidate_deploy["mode"],
                        valid_candidate_deploy["release_slug"],
                        valid_candidate_deploy["target_sha"],
                    ),
                },
            )

        with tempfile.TemporaryDirectory() as directory:
            tools_root = Path(directory)
            helper = tools_root / "platform_prepare_artifact_dir.py"
            helper.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            helper.chmod(0o555)
            stdin = TextIOWrapper(
                BytesIO((json.dumps(valid_candidate_deploy) + "\n").encode("utf-8")),
                encoding="utf-8",
            )
            child = Mock(pid=1236)
            child.wait.return_value = 0
            with patch.object(platform_workflow_remote_dispatch.sys, "stdin", stdin), \
                patch.object(platform_workflow_remote_dispatch, "ACTIVE_TOOLS_DIR", tools_root), \
                patch.object(platform_workflow_remote_dispatch, "ARTIFACT_DIR_HELPER", helper), \
                patch.object(platform_workflow_remote_dispatch, "_trusted_generation", return_value=True), \
                patch.object(platform_workflow_remote_dispatch, "_verify_host_tools_contract", return_value=True), \
                patch.object(platform_workflow_remote_dispatch.sys, "executable", "/usr/bin/python3.12"), \
                patch.object(
                    platform_workflow_remote_dispatch.subprocess, "Popen", return_value=child
                ) as popen:
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["production-prepare-artifact"]),
                    0,
                )
            self.assertEqual(
                popen.call_args.args[0],
                [
                    "/usr/bin/sudo",
                    "-n",
                    "--",
                    "/usr/bin/python3.12",
                    "-I",
                    "-B",
                    str(helper),
                    valid["artifact_remote_dir"],
                ],
            )
            self.assertIs(
                popen.call_args.kwargs["stdout"],
                subprocess.DEVNULL,
            )

    def test_deploy_marker_capture_is_exact_bounded_and_status_preserving(self) -> None:
        source_sha = "a" * 40
        release_slug = "gha-123456-2-aaaaaaaaaaaa"
        expected = ("deploy", release_slug, source_sha)
        timing_unavailable = (
            "RELEASE_PHASE_TIMING schema=1 status=unavailable reason=missing "
            f"run_id={release_slug.split('-')[1]} "
            f"run_attempt={release_slug.split('-')[2]} source_sha={source_sha} "
            f"release_slug={release_slug}\n"
        )
        passed = (
            "RELEASE_DEPLOY schema=1 status=passed class=deployment "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        )
        failed = (
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=preflight reason=environment "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        )
        legacy_lock_failure = (
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=preflight reason=lock "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        )
        baseline_changed_failure = (
            "RELEASE_DEPLOY schema=1 status=failed class=preflight "
            "phase=preflight reason=baseline_changed "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        )

        def run_child(
            output: bytes,
            *,
            status: int = 0,
            stderr: bytes = b"",
            expected_marker: tuple[str, str, str] = expected,
        ) -> tuple[int, str, str]:
            child_code = (
                "import os,sys; "
                f"os.write(1, bytes.fromhex({output.hex()!r})); "
                f"os.write(2, bytes.fromhex({stderr.hex()!r})); "
                f"raise SystemExit({status})"
            )
            stdout = StringIO()
            captured_stderr = StringIO()
            popen_kwargs: list[dict[str, object]] = []
            real_popen = platform_workflow_remote_dispatch.subprocess.Popen

            def launch_child(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
                popen_kwargs.append(kwargs)
                return real_popen(*args, **kwargs)  # type: ignore[arg-type]

            with redirect_stdout(stdout), redirect_stderr(captured_stderr):
                with patch.object(
                    platform_workflow_remote_dispatch.subprocess,
                    "Popen",
                    side_effect=launch_child,
                ):
                    child_status = platform_workflow_remote_dispatch._run_bounded_child(
                        [sys.executable, "-c", child_code],
                        timeout_seconds=5,
                        expected_release_marker=expected_marker,
                    )
            self.assertEqual(len(popen_kwargs), 1)
            self.assertIs(popen_kwargs[0]["stdin"], subprocess.DEVNULL)
            self.assertIs(popen_kwargs[0]["stdout"], subprocess.PIPE)
            self.assertIs(popen_kwargs[0]["stderr"], subprocess.DEVNULL)
            self.assertTrue(popen_kwargs[0]["start_new_session"])
            self.assertTrue(popen_kwargs[0]["close_fds"])
            return child_status, stdout.getvalue(), captured_stderr.getvalue()

        self.assertEqual(run_child(passed.encode()), (0, passed + timing_unavailable, ""))
        self.assertEqual(run_child(failed.encode(), status=7), (7, failed + timing_unavailable, ""))
        self.assertEqual(
            run_child(passed.encode(), stderr=b"private child stderr"),
            (0, passed + timing_unavailable, ""),
        )
        preflight = (
            "RELEASE_DEPLOY schema=1 status=passed class=preflight "
            f"release_slug={release_slug} source_sha={source_sha}\n"
        )
        self.assertEqual(
            run_child(preflight.encode(), expected_marker=("preflight", release_slug, source_sha)),
            (0, preflight, ""),
        )
        self.assertEqual(
            run_child(legacy_lock_failure.encode(), status=1),
            (1, legacy_lock_failure + timing_unavailable, ""),
        )
        self.assertEqual(
            run_child(baseline_changed_failure.encode(), status=1),
            (1, baseline_changed_failure + timing_unavailable, ""),
        )
        for stage in (
            "helper_metadata",
            "release_supervise",
            "release_open",
            "retained_supervise",
            "retained_open",
        ):
            staged_lock_failure = (
                "RELEASE_DEPLOY schema=1 status=failed class=preflight "
                f"phase=preflight reason=lock lock_stage={stage} "
                f"release_slug={release_slug} source_sha={source_sha}\n"
            )
            with self.subTest(lock_stage=stage):
                self.assertEqual(
                    run_child(staged_lock_failure.encode(), status=1),
                    (1, staged_lock_failure + timing_unavailable, ""),
                )

        malformed = (
            passed.replace("class=deployment", "class=preflight").encode(),
            passed.replace(release_slug, "gha-123456-2-bbbbbbbbbbbb").encode(),
            passed.replace(source_sha, "b" * 40).encode(),
            passed.encode() + passed.encode(),
            legacy_lock_failure.replace(
                "reason=lock ", "reason=lock lock_stage=unknown "
            ).encode(),
            legacy_lock_failure.replace(
                "reason=lock ", "reason=lock lock_stage=release_open lock_stage=retained_open "
            ).encode(),
            failed.replace(
                "reason=environment ", "reason=environment lock_stage=release_open "
            ).encode(),
            legacy_lock_failure.replace(
                "class=preflight", "class=deployment"
            ).encode(),
            baseline_changed_failure.replace(
                "class=preflight", "class=artifact"
            ).encode(),
            baseline_changed_failure.replace(
                "phase=preflight", "phase=candidate"
            ).encode(),
            legacy_lock_failure.replace(
                "status=failed", "status=passed"
            ).encode(),
            b"x" * (platform_workflow_remote_dispatch.RELEASE_TRANSPORT_MAX_BYTES + 4096),
        )
        for output in malformed:
            with self.subTest(output_length=len(output)):
                observed = min(
                    len(output),
                    platform_workflow_remote_dispatch.RELEASE_TRANSPORT_MAX_BYTES + 1,
                )
                reason = (
                    "oversized_marker"
                    if observed > platform_workflow_remote_dispatch.RELEASE_MARKER_MAX_BYTES
                    else "missing_marker"
                    if observed == 0
                    else "invalid_marker"
                )
                self.assertEqual(
                    run_child(output),
                    (
                        2,
                        "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                        f"reason={reason} child_exit=0 observed_bytes={observed} "
                        "dispatcher_exit=2\n",
                        "",
                    ),
                )

        self.assertEqual(
            run_child(passed.encode(), status=9),
            (
                9,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                f"reason=invalid_marker child_exit=9 observed_bytes={len(passed.encode())} "
                "dispatcher_exit=9\n",
                "",
            ),
        )
        self.assertEqual(
            run_child(failed.encode()),
            (
                2,
                "RELEASE_REMOTE_DIAGNOSTIC schema=1 status=failed "
                f"reason=invalid_marker child_exit=0 observed_bytes={len(failed.encode())} "
                "dispatcher_exit=2\n",
                "",
            ),
        )

    def test_live_launch_count_protocol_is_ordered_bounded_and_bound(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        marker_sha = "c" * 64
        counts = {
            "run_status": "passed",
            "logical_total": 2,
            "logical_pass": 1,
            "logical_fail": 0,
            "logical_expected_fail": 1,
            "logical_flaky": 0,
            "logical_skip": 0,
            "logical_interrupted": 0,
            "attempt_total": 2,
            "attempt_pass": 1,
            "attempt_fail": 1,
            "attempt_skip": 0,
            "attempt_interrupted": 0,
            "attempt_timedout": 0,
            "source_sha": source_sha,
            "app_sha": app_sha,
            "marker_sha256": marker_sha,
        }
        count_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={counts[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
            + "\n"
        ).encode("ascii")
        status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=passed stage=complete check=none "
            f"child_exit=0 source_sha={source_sha}\n"
        ).encode("ascii")
        expected_status = ("passed", "complete", "none", 0)
        parsed = platform_workflow_remote_dispatch._parse_live_launch_protocol(
            count_line + status_line,
            child_status=0,
            expected_sha=source_sha,
            expected_app_sha=app_sha,
            expected_marker_sha256=marker_sha,
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed[0], expected_status)
        self.assertEqual(parsed[1], counts)
        child_script = (
            "import sys\n"
            f"print({count_line.decode('ascii').rstrip()!r})\n"
            f"print({status_line.decode('ascii').rstrip()!r})\n"
        )
        output = StringIO()
        with redirect_stdout(output):
            child_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", child_script],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
                expected_live_app_sha=app_sha,
                expected_live_marker_sha256=marker_sha,
            )
        self.assertEqual(child_exit, 0)
        self.assertEqual(output.getvalue(), (count_line + status_line).decode("ascii"))
        unavailable_diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=failure_report_unavailable "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1\n"
        )
        self.assertIsNotNone(
            platform_live_qa_guard.LIVE_QA_CHILD_MARKER_RE.fullmatch(
                unavailable_diagnostic.decode("ascii")
            )
        )
        self.assertIsNone(
            platform_live_qa_guard.LIVE_QA_CHILD_MARKER_RE.fullmatch(
                unavailable_diagnostic.decode("ascii").replace(
                    "failure_report_unavailable", "unknown"
                )
            )
        )
        failed_status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa check=browser_qa "
            f"child_exit=1 source_sha={source_sha}\n"
        ).encode("ascii")
        self.assertIsNotNone(
            platform_workflow_remote_dispatch.LIVE_QA_DIAGNOSTIC_RE.fullmatch(
                unavailable_diagnostic
            )
        )
        failure_counts = dict(
            counts,
            run_status="failed",
            logical_pass=1,
            logical_fail=1,
            logical_expected_fail=0,
        )
        failure_summary = {
            "schema": 1,
            "gate": "public-live-qa.a1b2c3d4",
            "source_sha": source_sha,
            "app_sha": app_sha,
            "marker_sha256": marker_sha,
            "run_status": "failed",
            "failure_reason": "private_store_unavailable",
            "failures": [["patch_owner_sections_slot_1", "live-mobile", "failed", 1]],
        }
        failure_token = base64.urlsafe_b64encode(
            json.dumps(failure_summary, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=")
        summarized_diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
            b"failure_reason=private_store_unavailable failure_summary="
            + failure_token
            + b"\n"
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                summarized_diagnostic, 1
            )
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_browser_failure_summary(
                summarized_diagnostic,
                failure_counts,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        published_summary = dict(failure_summary, failure_reason="private_store_available")
        published_token = base64.urlsafe_b64encode(
            json.dumps(published_summary, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=")
        published_diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_published "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1 "
            b"failure_reason=private_store_available failure_summary="
            + published_token
            + b"\n"
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                published_diagnostic, 1
            )
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_browser_failure_summary(
                published_diagnostic,
                failure_counts,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                published_diagnostic.replace(b"failure_report_published", b"unclassified"),
                1,
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                published_diagnostic.replace(b"schema=2", b"schema=1").split(b" failure_reason=", 1)[0]
                + b"\n",
                1,
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_browser_failure_summary(
                summarized_diagnostic,
                failure_counts,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256="d" * 64,
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_browser_failure_summary(
                summarized_diagnostic,
                dict(failure_counts, attempt_fail=0),
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        large_failure_counts = dict(
            failure_counts,
            logical_total=128,
            logical_pass=0,
            logical_fail=0,
            logical_expected_fail=0,
            logical_interrupted=128,
            attempt_total=128,
            attempt_pass=0,
            attempt_fail=0,
            attempt_interrupted=128,
        )
        large_failure_summary = dict(
            failure_summary,
            failures=[
                ["route_profile_lisalexy_overflow", "live-webkit-mobile", "interrupted", attempt]
                for attempt in range(1, 129)
            ],
        )
        large_failure_token = base64.urlsafe_b64encode(
            json.dumps(large_failure_summary, separators=(",", ":")).encode("ascii")
        ).rstrip(b"=")
        self.assertGreater(len(large_failure_token), 12 * 1024)
        large_summary_diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
            b"failure_reason=private_store_unavailable failure_summary="
            + large_failure_token
            + b"\n"
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_browser_failure_summary(
                large_summary_diagnostic,
                large_failure_counts,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        oversized_summary_diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
            b"failure_reason=private_store_unavailable failure_summary="
            + b"x" * (platform_workflow_remote_dispatch.LIVE_LAUNCH_FAILURE_SUMMARY_MAX_TOKEN_CHARS + 1)
            + b"\n"
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                oversized_summary_diagnostic, 1
            )
        )
        self.assertIsNone(
            platform_workflow_remote_dispatch._extract_live_qa_diagnostic(
                oversized_summary_diagnostic
            )
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                unavailable_diagnostic, 1
            )
        )
        self.assertTrue(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                unavailable_diagnostic.replace(b"child_exit=1", b"child_exit=0"), 1
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                unavailable_diagnostic.replace(b"failure_report_unavailable", b"unclassified").replace(
                    b"child_exit=1", b"child_exit=0"
                ),
                1,
            )
        )
        self.assertFalse(
            platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                unavailable_diagnostic.replace(b"failure_report_unavailable", b"unknown"), 1
            )
        )
        self.assertEqual(
            platform_workflow_remote_dispatch._parse_live_launch_protocol(
                failed_status_line,
                child_status=1,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            ),
            (("failed", "browser_qa", "browser_qa", 1), None),
        )
        preflight_status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed "
            "stage=engine_preflight check=engine_preflight child_exit=1 "
            f"source_sha={source_sha}\n"
        ).encode("ascii")
        self.assertEqual(
            platform_workflow_remote_dispatch._parse_live_launch_protocol(
                preflight_status_line,
                child_status=1,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            ),
            (("failed", "engine_preflight", "engine_preflight", 1), None),
        )
        self.assertIsNone(
            platform_workflow_remote_dispatch._parse_live_launch_protocol(
                preflight_status_line.replace(
                    b"check=engine_preflight", b"check=unknown"
                ),
                child_status=1,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        unavailable_child = (
            f"import os; os.write(1, bytes.fromhex({(unavailable_diagnostic + failed_status_line).hex()!r})); "
            "raise SystemExit(1)"
        )
        unavailable_output = StringIO()
        with redirect_stdout(unavailable_output):
            unavailable_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", unavailable_child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
                expected_live_app_sha=app_sha,
                expected_live_marker_sha256=marker_sha,
            )
        self.assertEqual(unavailable_exit, 1)
        self.assertEqual(
            unavailable_output.getvalue(),
            (unavailable_diagnostic + failed_status_line).decode("ascii"),
        )
        passing_counts_line = count_line.replace(
            b"logical_pass=1 logical_fail=0 logical_expected_fail=1",
            b"logical_pass=2 logical_fail=0 logical_expected_fail=0",
        ).replace(b"attempt_pass=1 attempt_fail=1", b"attempt_pass=2 attempt_fail=0")
        inconsistent_success_child = (
            f"import os; os.write(1, bytes.fromhex({(unavailable_diagnostic.replace(b'child_exit=1', b'child_exit=0') + passing_counts_line + status_line).hex()!r})); "
            "raise SystemExit(0)"
        )
        inconsistent_output = StringIO()
        with redirect_stdout(inconsistent_output):
            inconsistent_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", inconsistent_success_child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
                expected_live_app_sha=app_sha,
                expected_live_marker_sha256=marker_sha,
            )
        self.assertEqual(inconsistent_exit, 2)
        self.assertEqual(
            inconsistent_output.getvalue(),
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=trusted_entry "
            f"check=protocol child_exit=2 source_sha={source_sha}\n",
        )
        failed_count_line = count_line.replace(b"run_status=passed", b"run_status=failed")
        failed_count_status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa check=browser_qa "
            f"child_exit=1 source_sha={source_sha}\n"
        ).encode("ascii")
        failed_count_child = (
            f"import os; os.write(1, bytes.fromhex({(unavailable_diagnostic.replace(b'child_exit=1', b'child_exit=0') + failed_count_line + failed_count_status_line).hex()!r})); "
            "raise SystemExit(1)"
        )
        failed_count_output = StringIO()
        with redirect_stdout(failed_count_output):
            failed_count_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", failed_count_child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
                expected_live_app_sha=app_sha,
                expected_live_marker_sha256=marker_sha,
            )
        self.assertEqual(failed_count_exit, 1)
        self.assertEqual(
            failed_count_output.getvalue(),
            (
                unavailable_diagnostic.replace(b"child_exit=1", b"child_exit=0")
                + failed_count_line
                + failed_count_status_line
            ).decode("ascii"),
        )
        large_failure_counts_line = (
            "LIVE_BROWSER_COUNTS schema=1 "
            + " ".join(
                f"{name}={large_failure_counts[name]}"
                for name in (
                    "run_status",
                    *platform_workflow_remote_dispatch.LIVE_BROWSER_COUNT_FIELDS,
                    "source_sha",
                    "app_sha",
                    "marker_sha256",
                )
            )
            + "\n"
        ).encode("ascii")
        large_failure_status_line = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa check=browser_qa "
            f"child_exit=1 source_sha={source_sha}\n"
        ).encode("ascii")
        large_failure_child = (
            f"import os; os.write(1, bytes.fromhex({(large_summary_diagnostic + large_failure_counts_line + large_failure_status_line).hex()!r})); "
            "raise SystemExit(1)"
        )
        large_failure_output = StringIO()
        with redirect_stdout(large_failure_output):
            large_failure_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", large_failure_child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
                expected_live_app_sha=app_sha,
                expected_live_marker_sha256=marker_sha,
            )
        self.assertEqual(large_failure_exit, 1)
        self.assertEqual(
            large_failure_output.getvalue(),
            (large_summary_diagnostic + large_failure_counts_line + large_failure_status_line).decode("ascii"),
        )
        ordinary_failure_diagnostic = unavailable_diagnostic.replace(
            b"failure_report_unavailable", b"unclassified"
        )
        valid_failure_status = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa check=browser_qa "
            f"child_exit=1 source_sha={source_sha}\n"
        ).encode("ascii")
        invalid_count_line = count_line.replace(b"logical_total=2", b"logical_total=3")
        for child_output, expected_output in (
            (
                ordinary_failure_diagnostic + failed_count_line + valid_failure_status,
                ordinary_failure_diagnostic + failed_count_line + valid_failure_status,
            ),
            (
                ordinary_failure_diagnostic + invalid_count_line + valid_failure_status,
                ordinary_failure_diagnostic + valid_failure_status,
            ),
        ):
            child_code = (
                f"import os; os.write(1, bytes.fromhex({child_output.hex()!r})); "
                "raise SystemExit(1)"
            )
            failure_output = StringIO()
            with redirect_stdout(failure_output):
                failure_exit = platform_workflow_remote_dispatch._run_bounded_child(
                    [sys.executable, "-c", child_code],
                    timeout_seconds=3,
                    expected_live_launch_sha=source_sha,
                    expected_live_app_sha=app_sha,
                    expected_live_marker_sha256=marker_sha,
                )
            self.assertEqual(failure_exit, 1)
            self.assertEqual(failure_output.getvalue(), expected_output.decode("ascii"))
        self.assertIsNone(
            platform_workflow_remote_dispatch._parse_live_launch_protocol(
                status_line + count_line,
                child_status=0,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        self.assertIsNone(
            platform_workflow_remote_dispatch._parse_live_launch_protocol(
                count_line + count_line + status_line,
                child_status=0,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256=marker_sha,
            )
        )
        invalid_count_line = count_line.replace(b"logical_total=2", b"logical_total=3")
        partial = platform_workflow_remote_dispatch._parse_live_launch_protocol(
            invalid_count_line + status_line,
            child_status=0,
            expected_sha=source_sha,
            expected_app_sha=app_sha,
            expected_marker_sha256=marker_sha,
        )
        self.assertIsNotNone(partial)
        assert partial is not None
        self.assertEqual(partial, (expected_status, None))
        self.assertIsNone(
            platform_workflow_remote_dispatch._parse_live_browser_counts(
                count_line,
                expected_sha=source_sha,
                expected_app_sha=app_sha,
                expected_marker_sha256="d" * 64,
            )
        )

    def test_public_failure_cleanup_status_is_closed_and_browser_failure_bound(self) -> None:
        source_sha = "a" * 40
        status = (
            "LIVE_LAUNCH_STATUS schema=2 status=failed stage=browser_qa "
            f"check=browser_qa child_exit=1 source_sha={source_sha}\n"
        ).encode("ascii")
        cleanup = b"LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=cleaned\n"
        extracted = platform_workflow_remote_dispatch._extract_live_qa_protocol_markers(
            cleanup + status
        )
        self.assertEqual(extracted, (status, None, cleanup))
        self.assertIsNone(
            platform_workflow_remote_dispatch._extract_live_qa_protocol_markers(
                cleanup + cleanup + status
            )
        )
        self.assertIsNone(
            platform_workflow_remote_dispatch._extract_live_qa_protocol_markers(
                b"LIVE_PUBLIC_FAILURE_CLEANUP schema=1 status=recovery_required "
                b"state=../unsafe\n" + status
            )
        )

        child = (
            "import os; os.write(1, bytes.fromhex("
            f"{(cleanup + status).hex()!r})); raise SystemExit(1)"
        )
        output = StringIO()
        with redirect_stdout(output):
            exit_code = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
            )
        self.assertEqual(exit_code, 1)
        self.assertEqual(output.getvalue(), (cleanup + status).decode("ascii"))

        unrelated_status = status.replace(b"stage=browser_qa", b"stage=identity").replace(
            b"check=browser_qa", b"check=identity"
        )
        invalid_child = (
            "import os; os.write(1, bytes.fromhex("
            f"{(cleanup + unrelated_status).hex()!r})); raise SystemExit(1)"
        )
        invalid_output = StringIO()
        with redirect_stdout(invalid_output):
            invalid_exit = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", invalid_child],
                timeout_seconds=3,
                expected_live_launch_sha=source_sha,
            )
        self.assertEqual(invalid_exit, 1)
        self.assertNotIn("LIVE_PUBLIC_FAILURE_CLEANUP", invalid_output.getvalue())
        self.assertIn("stage=trusted_entry", invalid_output.getvalue())

    def test_qa_child_capture_drains_both_streams_and_retains_only_safe_summary(self) -> None:
        secret = b"private-token-sentinel"
        late_error = b"\nError: browserType.launch: private detail"
        script = (
            "import os,sys\n"
            "os.write(1, b'x' * 70000 + " + repr(secret) + ")\n"
            "os.write(2, b'y' * 70000 + " + repr(late_error) + ")\n"
            "raise SystemExit(2)\n"
        )
        status, marker = platform_live_qa_guard._capture_qa_child(
            [sys.executable, "-c", script], timeout_seconds=3.0
        )
        self.assertEqual(status, 2)
        match = platform_live_qa_guard.LIVE_QA_CHILD_MARKER_RE.fullmatch(marker)
        self.assertIsNotNone(match)
        assert match is not None
        marker_fields = dict(
            field.split("=", 1)
            for field in marker.rstrip("\n").split()[1:]
        )
        self.assertEqual(
            marker_fields,
            {
                "schema": "1",
                "kind": "unclassified",
                "stdout_bytes": str(70000 + len(secret)),
                "stderr_bytes": str(70000 + len(late_error)),
                "truncated": "true",
                "child_exit": "2",
            },
        )
        self.assertNotIn(secret.decode("ascii"), marker)
        wide_count = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=unclassified "
            "stdout_bytes=123456789 stderr_bytes=987654321 "
            "truncated=true child_exit=2\n"
        )
        wide_match = platform_live_qa_guard.LIVE_QA_CHILD_MARKER_RE.fullmatch(wide_count)
        self.assertIsNotNone(wide_match)
        assert wide_match is not None
        wide_fields = dict(
            field.split("=", 1)
            for field in wide_count.rstrip("\n").split()[1:]
        )
        self.assertEqual(wide_fields["stdout_bytes"], "123456789")
        self.assertEqual(wide_fields["stderr_bytes"], "987654321")

    def test_qa_child_capture_timeout_reaps_the_child_group(self) -> None:
        status, marker = platform_live_qa_guard._capture_qa_child(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout_seconds=0.05,
        )
        self.assertEqual(status, 124)
        self.assertRegex(marker, r"kind=child_timeout .* child_exit=124\n$")

    def test_qa_child_timeout_stops_and_verifies_only_the_fixed_browser_unit(self) -> None:
        stop = SimpleNamespace(returncode=0, stdout=b"")
        state = SimpleNamespace(
            returncode=0,
            stdout=b"LoadState=loaded\nActiveState=inactive\n",
        )
        with (
            patch.object(platform_live_qa_guard.subprocess, "run", side_effect=(stop, state)) as run,
            patch.object(platform_live_qa_guard, "_liveqa_cgroup_process_ids", return_value=()),
            patch.object(platform_live_qa_guard, "_liveqa_process_ids", return_value=()),
        ):
            self.assertTrue(platform_live_qa_guard._stop_timed_out_qa_browser_unit())
        self.assertEqual(run.call_args_list[0].args[0], [
            "/usr/bin/systemctl",
            "--no-ask-password",
            "stop",
            "oldsparky-liveqa-browser.service",
        ])
        self.assertEqual(run.call_args_list[1].args[0][-1], "oldsparky-liveqa-browser.service")

        collected = SimpleNamespace(
            returncode=0,
            stdout=b"LoadState=not-found\nActiveState=inactive\n",
        )
        with (
            patch.object(platform_live_qa_guard.subprocess, "run", side_effect=(stop, collected)),
            patch.object(platform_live_qa_guard, "_liveqa_cgroup_process_ids", return_value=()),
            patch.object(platform_live_qa_guard, "_liveqa_process_ids", return_value=()),
        ):
            self.assertTrue(platform_live_qa_guard._stop_timed_out_qa_browser_unit())

        with (
            patch.object(platform_live_qa_guard.subprocess, "run", side_effect=(stop, collected)),
            patch.object(platform_live_qa_guard, "_liveqa_cgroup_process_ids", return_value=(123,)),
            patch.object(platform_live_qa_guard, "_liveqa_process_ids", return_value=()),
        ):
            self.assertFalse(platform_live_qa_guard._stop_timed_out_qa_browser_unit())

        with (
            patch.object(platform_live_qa_guard.subprocess, "run", side_effect=(stop, collected)),
            patch.object(platform_live_qa_guard, "_liveqa_cgroup_process_ids", return_value=()),
            patch.object(platform_live_qa_guard, "_liveqa_process_ids", return_value=(123,)),
        ):
            self.assertFalse(platform_live_qa_guard._stop_timed_out_qa_browser_unit())

        failed = SimpleNamespace(returncode=1, stdout=b"")
        with patch.object(platform_live_qa_guard.subprocess, "run", return_value=failed):
            self.assertFalse(platform_live_qa_guard._stop_timed_out_qa_browser_unit())

    def test_qa_child_runner_accepts_only_the_fixed_playwright_scope(self) -> None:
        runtime = "/var/lib/oldsparky-liveqa/runtime-suite-" + "a" * 40
        command = [
            "/usr/bin/systemd-run",
            "--no-ask-password",
            "--quiet",
            "--wait",
            "--collect",
            "--pipe",
            "--service-type=exec",
            "--expand-environment=no",
            "--unit=oldsparky-liveqa-browser.service",
            "--uid=1001",
            "--gid=1001",
            f"--working-directory={runtime}/web",
            "--property=KillMode=control-group",
            "--property=Restart=no",
            "--property=RuntimeMaxSec=30min",
            "--property=SendSIGKILL=yes",
            "--property=TimeoutStopSec=5s",
            "--property=UMask=0077",
            "--",
            "/usr/bin/env",
            "-i",
            "LANG=C.UTF-8",
            f"{runtime}/node/bin/node",
            f"{runtime}/web/node_modules/@playwright/test/cli.js",
            "test",
            f"--config={runtime}/web/playwright.live.config.ts",
            f"{runtime}/web/tests/smoke/live-launch.spec.ts",
        ]
        self.assertTrue(platform_live_qa_guard._is_fixed_live_browser_command(command))
        arbitrary = list(command)
        arbitrary[23] = "/bin/sh"
        self.assertFalse(platform_live_qa_guard._is_fixed_live_browser_command(arbitrary))

        suite_root = (
            "/var/lib/oldsparky-liveqa/runtime-suite-"
            + "a" * 40
            + "-fixture1"
        )
        engine_root = (
            "/var/lib/oldsparky-liveqa/runtime-engine-"
            + "b" * 40
            + "-fixture1"
        )
        browser_command = [
            "/usr/bin/systemd-run",
            "--no-ask-password",
            "--quiet",
            "--wait",
            "--collect",
            "--pipe",
            "--service-type=exec",
            "--expand-environment=no",
            "--unit=oldsparky-liveqa-browser.service",
            "--uid=1001",
            "--gid=1001",
            f"--working-directory={suite_root}/web",
            "--property=KillMode=control-group",
            "--property=Restart=no",
            "--property=RuntimeMaxSec=30min",
            "--property=SendSIGKILL=yes",
            "--property=TimeoutStopSec=5s",
            "--property=UMask=0077",
            f"--property=BindReadOnlyPaths={suite_root}:{suite_root}",
            f"--property=BindReadOnlyPaths={engine_root}:{engine_root}",
            "--",
            "/usr/bin/env",
            "-i",
            (
                "CHROME_DEVEL_SANDBOX="
                f"{engine_root}/{platform_live_qa_guard.CHROMIUM_SANDBOX_RELATIVE.as_posix()}"
            ),
            "LANG=C.UTF-8",
            f"NODE_PATH={engine_root}/web/node_modules",
            f"PATH={engine_root}/node/bin:/usr/bin:/bin",
            f"PLAYWRIGHT_BROWSERS_PATH={engine_root}/browsers",
            f"{engine_root}/node/bin/node",
            f"{engine_root}/web/node_modules/@playwright/test/cli.js",
            "test",
            f"--config={suite_root}/web/playwright.live.config.ts",
            f"{suite_root}/web/tests/smoke/live-user-journey.spec.ts",
            "--project=live-desktop",
        ]
        self.assertTrue(
            platform_live_qa_guard._is_fixed_live_user_browser_command(browser_command)
        )
        mismatched_engine = list(browser_command)
        node_position = mismatched_engine.index(f"{engine_root}/node/bin/node")
        mismatched_engine[node_position] = f"{suite_root}/node/bin/node"
        self.assertFalse(
            platform_live_qa_guard._is_fixed_live_user_browser_command(
                mismatched_engine
            )
        )
        with self.assertRaises(platform_live_qa_guard.GuardError):
            platform_live_qa_guard._capture_qa_child(
                browser_command, timeout_seconds=1500.0
            )
        with self.assertRaises(platform_live_qa_guard.GuardError):
            platform_live_qa_guard._capture_qa_child(
                arbitrary,
                timeout_seconds=1500.0,
                live_user_browser=True,
            )

        marker = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none stdout_bytes=1 "
            "stderr_bytes=0 truncated=false child_exit=0\n"
        )
        output = StringIO()
        with (
            patch.object(platform_live_qa_guard.os, "geteuid", return_value=0),
            patch.object(
                platform_live_qa_guard,
                "_capture_qa_child",
                return_value=(0, marker),
            ) as capture,
            redirect_stdout(output),
        ):
            result = platform_live_qa_guard.main(
                ["capture-qa-browser-child", "--", *browser_command]
            )
        self.assertEqual(result, 0)
        capture.assert_called_once_with(
            browser_command,
            timeout_seconds=1500.0,
            live_user_browser=True,
        )
        self.assertEqual(output.getvalue(), marker)

        with (
            patch.object(platform_live_qa_guard.os, "geteuid", return_value=0),
            patch.object(
                platform_live_qa_guard,
                "_capture_qa_child",
                return_value=(0, marker),
            ) as capture,
            redirect_stdout(StringIO()),
        ):
            result = platform_live_qa_guard.main(
                ["capture-qa-browser-child", "--", *command]
            )
        self.assertEqual(result, 0)
        capture.assert_called_once_with(
            command,
            timeout_seconds=300.0,
            live_user_browser=False,
        )

    def test_only_exact_full_public_suite_uses_the_longer_capture_cap(self) -> None:
        source_sha = "a" * 40
        provider_sha = "b" * 40
        runner_sha = "d" * 40
        suffix = "a1b2c3d4"
        suite_root = f"/var/lib/oldsparky-liveqa/runtime-suite-{source_sha}-{suffix}"
        engine_root = f"/var/lib/oldsparky-liveqa/runtime-engine-{provider_sha}-{suffix}"
        suite_source = f"/root/.oldsparky/liveqa/releases/{source_sha}/runtime"
        engine_source = f"/root/.oldsparky/liveqa/releases/{provider_sha}/provider-runtime"
        gate = "/run/oldsparky-liveqa/public-live-qa.abcdefgh"
        command = [
            "/usr/bin/systemd-run", "--no-ask-password", "--quiet", "--wait",
            "--collect", "--pipe", "--service-type=exec", "--expand-environment=no",
            "--unit=oldsparky-liveqa-browser.service", "--uid=1001", "--gid=1001",
            f"--working-directory={suite_root}/web", "--property=KillMode=control-group",
            "--property=Restart=no", "--property=RuntimeMaxSec=30min",
            "--property=SendSIGKILL=yes", "--property=TimeoutStopSec=5s",
            "--property=UMask=0077",
            f"--property=BindReadOnlyPaths={suite_source}:{suite_root}",
            f"--property=BindReadOnlyPaths={engine_source}:{engine_root}",
            "--", "/usr/bin/env", "-i",
            "CHROME_DEVEL_SANDBOX="
            f"{engine_root}/{platform_live_qa_guard.CHROMIUM_SANDBOX_RELATIVE.as_posix()}",
            f"HOME={gate}/home", "LANG=C.UTF-8",
            f"NODE_PATH={engine_root}/web/node_modules",
            f"PATH={engine_root}/node/bin:/usr/bin:/bin",
            "PLATFORM_LIVE_EXPECTED_ORIGIN=https://old-sparky.com",
            "PLATFORM_LIVE_USER_QA_UID=1001", f"PLATFORM_QA_BROWSER_GATE_DIR={gate}",
            f"PLATFORM_LIVE_QA_RUNNER_SHA={runner_sha}",
            f"PLATFORM_LIVE_QA_TARGET_SHA={source_sha}",
            f"PLATFORM_LIVE_QA_MARKER_SHA256={'c' * 64}",
            f"PLAYWRIGHT_BROWSERS_PATH={engine_root}/browsers",
            "PLAYWRIGHT_LIVE_BASE_URL=https://old-sparky.com",
            f"TMPDIR={gate}/tmp", f"XDG_CACHE_HOME={gate}/home/.cache",
            f"{engine_root}/node/bin/node",
            f"{engine_root}/web/node_modules/@playwright/test/cli.js", "test",
            f"--config={suite_root}/web/playwright.live.config.ts",
            f"{suite_root}/web/tests/smoke/live-launch.spec.ts",
        ]
        def is_public_browser(candidate: list[str]) -> bool:
            with patch.object(
                platform_live_qa_guard,
                "liveqa_identity",
                return_value=(1001, 1001),
            ), patch.object(
                platform_live_qa_guard,
                "_trusted_runtime_root",
                return_value=Path(engine_source),
            ):
                return platform_live_qa_guard._is_fixed_public_live_browser_command(candidate)

        def is_fixed_browser(candidate: list[str]) -> bool:
            with patch.object(
                platform_live_qa_guard,
                "_trusted_runtime_root",
                return_value=Path(engine_source),
            ):
                return platform_live_qa_guard._is_fixed_live_browser_command(candidate)

        self.assertTrue(is_fixed_browser(command))
        self.assertTrue(is_public_browser(command))

        project_subset = [*command, "--project=live-desktop"]
        self.assertTrue(is_fixed_browser(project_subset))
        self.assertFalse(
            is_public_browser(project_subset)
        )
        malformed_public = [*command, "--update-snapshots"]
        self.assertFalse(platform_live_qa_guard._is_fixed_live_browser_command(malformed_public))

        separator = command.index("--")
        fixed_prefix = command[:separator]
        invalid_prefixes = (
            [*fixed_prefix, "--uid=0"],
            [*fixed_prefix, "--gid=0"],
            [*fixed_prefix, f"--working-directory={engine_root}/web"],
            [*fixed_prefix, "--property=Restart=no"],
            [*fixed_prefix, "--property=BindReadOnlyPaths=/run:/run"],
        )
        for invalid_prefix in invalid_prefixes:
            malformed = [*invalid_prefix, *command[separator:]]
            self.assertTrue(is_fixed_browser(malformed))
            self.assertFalse(is_public_browser(malformed))

        wrong_suite_binding = [
            item.replace(
                f"PLATFORM_LIVE_QA_TARGET_SHA={source_sha}",
                f"PLATFORM_LIVE_QA_TARGET_SHA={'e' * 40}",
            )
            for item in command
        ]
        self.assertTrue(is_fixed_browser(wrong_suite_binding))
        self.assertFalse(is_public_browser(wrong_suite_binding))

        wrong_suite_sha = "e" * 40
        wrong_suite_root = f"/var/lib/oldsparky-liveqa/runtime-suite-{wrong_suite_sha}-{suffix}"
        wrong_suite_identity = [
            item.replace(suite_root, wrong_suite_root) for item in command
        ]
        self.assertTrue(is_fixed_browser(wrong_suite_identity))
        self.assertFalse(
            is_public_browser(wrong_suite_identity)
        )

        wrong_suite_source = [
            item.replace(suite_source, "/run/untrusted-suite") for item in command
        ]
        self.assertTrue(is_fixed_browser(wrong_suite_source))
        self.assertFalse(is_public_browser(wrong_suite_source))

        wrong_engine_source = [
            item.replace(engine_source, "/run/untrusted-engine") for item in command
        ]
        self.assertTrue(is_fixed_browser(wrong_engine_source))
        with patch.object(
            platform_live_qa_guard,
            "_trusted_runtime_root",
            return_value=Path(engine_source),
        ):
            self.assertFalse(is_public_browser(wrong_engine_source))

        alias_bindings = [
            item.replace(suite_source, suite_root).replace(engine_source, engine_root)
            for item in command
        ]
        self.assertTrue(platform_live_qa_guard._is_fixed_live_browser_command(alias_bindings))
        self.assertFalse(is_public_browser(alias_bindings))

        duplicate_environment = list(command)
        node_position = duplicate_environment.index(f"{engine_root}/node/bin/node")
        duplicate_environment.insert(node_position, duplicate_environment[separator + 3])
        self.assertTrue(
            platform_live_qa_guard._is_fixed_live_browser_command(duplicate_environment)
        )
        self.assertFalse(
            is_public_browser(duplicate_environment)
        )

        node_position = command.index(f"{engine_root}/node/bin/node")
        engine_preflight = [
            *command[:node_position + 1],
            f"{suite_root}/web/tests/support/live-engine-preflight.cjs",
        ]
        self.assertTrue(platform_live_qa_guard._is_fixed_live_browser_command(engine_preflight))
        self.assertFalse(
            is_public_browser(engine_preflight)
        )

        replaced_uid = [
            item.replace("--uid=1001", "--uid=1002").replace(
                "PLATFORM_LIVE_USER_QA_UID=1001", "PLATFORM_LIVE_USER_QA_UID=1002"
            )
            for item in command
        ]
        self.assertTrue(platform_live_qa_guard._is_fixed_live_browser_command(replaced_uid))
        self.assertFalse(is_public_browser(replaced_uid))
        replaced_gid = [item.replace("--gid=1001", "--gid=1002") for item in command]
        self.assertTrue(platform_live_qa_guard._is_fixed_live_browser_command(replaced_gid))
        self.assertFalse(is_public_browser(replaced_gid))

        with patch.object(
            platform_live_qa_guard,
            "liveqa_identity",
            side_effect=platform_live_qa_guard.GuardError("identity unavailable"),
        ):
            self.assertFalse(
                platform_live_qa_guard._is_fixed_public_live_browser_command(command)
            )

        marker = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none stdout_bytes=1 "
            "stderr_bytes=0 truncated=false child_exit=0\n"
        )

        def selected_timeout(candidate: list[str]) -> float:
            with (
                patch.object(platform_live_qa_guard.os, "geteuid", return_value=0),
                patch.object(
                    platform_live_qa_guard,
                    "liveqa_identity",
                    return_value=(1001, 1001),
                ),
                patch.object(
                    platform_live_qa_guard,
                    "_trusted_runtime_root",
                    return_value=Path(engine_source),
                ),
                patch.object(
                    platform_live_qa_guard,
                    "_capture_qa_child",
                    return_value=(0, marker),
                ) as capture,
                redirect_stdout(StringIO()),
            ):
                result = platform_live_qa_guard.main(
                    ["capture-qa-browser-child", "--", *candidate]
                )
            self.assertEqual(result, 0)
            return capture.call_args.kwargs["timeout_seconds"]

        self.assertEqual(selected_timeout(command), 1500.0)
        self.assertEqual(selected_timeout(project_subset), 300.0)
        self.assertEqual(selected_timeout(engine_preflight), 300.0)
        self.assertEqual(selected_timeout(wrong_suite_source), 300.0)
        self.assertEqual(selected_timeout(wrong_engine_source), 300.0)
        self.assertEqual(selected_timeout(alias_bindings), 300.0)

    def test_deploy_marker_capture_keeps_bounded_timeout_cleanup(self) -> None:
        expected = ("deploy", "gha-123456-2-aaaaaaaaaaaa", "a" * 40)
        child_code = (
            "import os,time\n"
            "while True:\n"
            " try: os.write(1, b'x' * 4096)\n"
            " except BrokenPipeError: time.sleep(30)\n"
        )
        stdout = StringIO()
        with redirect_stdout(stdout):
            result = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", child_code],
                timeout_seconds=0.05,
                expected_release_marker=expected,
            )
        self.assertEqual(result, 124)
        self.assertEqual(stdout.getvalue(), "")

    def test_deploy_marker_selector_failure_terminates_and_closes_child(self) -> None:
        expected = ("deploy", "gha-123456-2-aaaaaaaaaaaa", "a" * 40)
        child_code = (
            "import os,time\n"
            "while True:\n"
            " try: os.write(1, b'x' * 4096)\n"
            " except OSError: time.sleep(30)\n"
        )
        children: list[subprocess.Popen[bytes]] = []
        real_popen = platform_workflow_remote_dispatch.subprocess.Popen

        def launch_child(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            child = real_popen(*args, **kwargs)  # type: ignore[arg-type]
            children.append(child)
            return child

        with (
            patch.object(
                platform_workflow_remote_dispatch.subprocess,
                "Popen",
                side_effect=launch_child,
            ),
            patch.object(
                platform_workflow_remote_dispatch.selectors,
                "DefaultSelector",
                side_effect=OSError(24, "too many open files"),
            ),
        ):
            result = platform_workflow_remote_dispatch._run_bounded_child(
                [sys.executable, "-c", child_code],
                timeout_seconds=5,
                expected_release_marker=expected,
            )
        self.assertEqual(result, 2)
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].poll())
        self.assertIsNotNone(children[0].stdout)
        self.assertTrue(children[0].stdout.closed)

    def test_bounded_dispatch_child_terminates_process_group_on_timeout(self) -> None:
        child = Mock(pid=9876)
        child.wait.side_effect = [
            subprocess.TimeoutExpired(["helper"], 1),
            None,
        ]
        killpg_calls = 0

        def kill_group(_pgid: int, sig: int) -> None:
            nonlocal killpg_calls
            killpg_calls += 1
            if sig == 0:
                raise ProcessLookupError

        with (
            patch.object(
                platform_workflow_remote_dispatch.subprocess,
                "Popen",
                return_value=child,
            ) as popen,
            patch.object(
                platform_workflow_remote_dispatch.os,
                "killpg",
                side_effect=kill_group,
            ) as killpg,
        ):
            result = platform_workflow_remote_dispatch._run_bounded_child(
                ["helper"], timeout_seconds=1
            )
        self.assertEqual(result, 124)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(killpg_calls, 2)
        self.assertEqual(killpg.call_args_list[0].args, (9876, platform_workflow_remote_dispatch.signal.SIGTERM))
        self.assertEqual(killpg.call_args_list[1].args, (9876, 0))

    def test_cleanup_export_inventory_is_closed_and_idempotent(self) -> None:
        # The app-release dispatcher is deliberately not a privileged export
        # remover. Only the exact pinned immutable host-tools generation may
        # reach the fixed setpriv executor; filesystem inventory and deletion
        # are covered by the executor's real non-root tests.
        with patch.object(
            platform_workflow_remote_dispatch,
            "_current_pin_matches_host_generation",
            return_value=False,
        ), patch.object(
            platform_workflow_remote_dispatch.subprocess,
            "Popen",
        ) as popen:
            self.assertEqual(
                platform_workflow_remote_dispatch._remove_exports(
                    load_run_id="41",
                    cleanup_run_id="42",
                    target_sha="a" * 40,
                ),
                1,
            )
            popen.assert_not_called()
        self.assertFalse(
            platform_workflow_remote_dispatch._current_pin_matches_host_generation(
                target_sha="not-a-source-sha"
            )
        )

    def test_export_remove_dispatch_forwards_only_bounded_closed_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            executor = root / "executor.py"
            executor.write_text(
                "import sys\n"
                "sys.stdin.buffer.read()\n"
                "sys.stdout.write(" + repr("ARTIFACT_EXPORT_REMOVE schema=1 status=passed removed_roots=2\n") + ")\n",
                encoding="ascii",
            )
            executor.chmod(0o644)
            setpriv_shim = root / "setpriv-shim"
            setpriv_shim.write_text(
                "#!/bin/sh\n"
                "while [ \"$#\" -gt 0 ] && [ \"$1\" != -- ]; do shift; done\n"
                "[ \"$#\" -gt 0 ] || exit 125\nshift\nexec \"$@\"\n",
                encoding="ascii",
            )
            setpriv_shim.chmod(0o755)

            def invoke(output: bytes, status: int = 0, *, timeout: float = 1.0) -> tuple[int, str]:
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    f"sys.stdout.buffer.write({output!r}); raise SystemExit({status})"
                )
                actual_popen = subprocess.Popen

                def shimmed_popen(command, **kwargs):
                    self.assertEqual(command[0], str(setpriv_shim))
                    self.assertIn(str(executor), command)
                    return actual_popen(
                        [sys.executable, "-c", script], **kwargs
                    )

                stdout = StringIO()
                with (
                    patch.object(platform_workflow_remote_dispatch, "SETPRIV", str(setpriv_shim)),
                    patch.object(platform_workflow_remote_dispatch, "SYSTEM_PYTHON", "/usr/bin/python3.12"),
                    patch.object(platform_workflow_remote_dispatch, "RETAINED_LOAD_EXPORT_EXECUTOR", executor),
                    patch.object(platform_workflow_remote_dispatch, "CLEANUP_OPERATION_TIMEOUT_SECONDS", timeout),
                    patch.object(platform_workflow_remote_dispatch, "_trusted_generation", return_value=True),
                    patch.object(platform_workflow_remote_dispatch, "_trusted_export_executor", return_value=True),
                    patch.object(platform_workflow_remote_dispatch, "_retained_load_export_owner", return_value={"uid": 990, "gid": 982}),
                    patch.object(platform_workflow_remote_dispatch.os, "geteuid", return_value=0),
                    patch.object(platform_workflow_remote_dispatch.subprocess, "Popen", side_effect=shimmed_popen),
                    redirect_stdout(stdout),
                ):
                    result = platform_workflow_remote_dispatch._run_retained_export_executor(
                        "remove", {"schema": 1, "load_run_id": "41", "cleanup_run_id": "42"}
                    )
                return result, stdout.getvalue()

            passed, passed_output = invoke(
                b"ARTIFACT_EXPORT_REMOVE schema=1 status=passed removed_roots=2\n"
            )
            self.assertEqual(passed, 0)
            self.assertEqual(
                passed_output,
                "ARTIFACT_EXPORT_REMOVE schema=1 status=passed removed_roots=2\n",
            )
            failed, failed_output = invoke(
                b"ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=export_root_changed\n",
                status=1,
            )
            self.assertEqual(failed, 1)
            self.assertEqual(
                failed_output,
                "ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=export_root_changed\n",
            )
            for output, status in (
                (b"PRIVATE_SENTINEL\n", 1),
                (b"x" * 129, 0),
            ):
                result, forwarded = invoke(output, status=status)
                self.assertEqual(result, 1)
                self.assertEqual(
                    forwarded,
                    "ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_protocol\n"
                    if len(output) <= 128
                    else "ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_output_limit\n",
                )
                self.assertNotIn("PRIVATE_SENTINEL", forwarded)

            preflight_stdout = StringIO()
            with (
                patch.object(
                    platform_workflow_remote_dispatch,
                    "load_stdin_payload",
                    side_effect=platform_workflow_remote_dispatch.WorkflowInputError(
                        "private payload detail"
                    ),
                ),
                redirect_stdout(preflight_stdout),
            ):
                self.assertEqual(
                    platform_workflow_remote_dispatch.main(["retained-cleanup-exports"]),
                    1,
                )
            self.assertEqual(
                preflight_stdout.getvalue(),
                "ARTIFACT_EXPORT_REMOVE schema=1 status=failed error_class=dispatcher_preflight\n",
            )

    def test_cleanup_workflows_project_public_artifacts_before_private_deletion(self) -> None:
        external = (
            REPO_ROOT / ".github/workflows/platform-production-external-load.yml"
        ).read_text(encoding="utf-8")
        retained = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-cleanup.yml"
        ).read_text(encoding="utf-8")
        for source, dispatch in (
            (external, "external-cleanup-exports"),
            (retained, "retained-cleanup-exports"),
        ):
            start = source.index("      - name: Exact cleanup") if dispatch.startswith("external") else source.index("      - name: Clean the exact retained load run")
            end = source.index("      - name:", start + 1)
            step = source[start:end]
            self.assertIn("project_cleanup_summary", step)
            self.assertLess(step.index("project_cleanup_summary"), step.index(dispatch))
            self.assertNotRegex(step, r"scp[^\n]*\|\| true")
            self.assertIn("summary_copy_status", step)
            self.assertIn("canonical_copy_status", step)
            self.assertIn("projection_status", step)
            self.assertIn("cleanup_artifact_status", step)
            self.assertIn("cleanup_export_status", step)
            self.assertIn("canonical.log", step)
            self.assertIn('rm -f -- "$cleanup_summary" "$public_summary"', step)
            self.assertIn("cleanup_summary_invalid", step)
            self.assertIn("cleanup_summary_unavailable", step)
        self.assertIn("steps.cleanup.outputs.cleanup_export_status", external)
        self.assertIn("steps.run-cleanup.outputs.cleanup_export_status", retained)
        for workflow in (external, retained):
            self.assertIn("RETAINED_CLEANUP_DIAGNOSTIC", workflow)
            self.assertIn("external_vote_recovery", workflow)
            self.assertIn("remote_ssh_exit_code", workflow)
            self.assertIn('>> "$GITHUB_STEP_SUMMARY"', workflow)

        project_start = retained.index("          project_cleanup_summary() {")
        project_end = retained.index(
            "\n          runner_failure_stage=ssh_invocation", project_start
        )
        project_function = textwrap.dedent(retained[project_start:project_end])
        receipt = {
            "ok": True,
            "markers": 0,
            "users_deleted": 0,
            "tournaments_deleted": 0,
            "control_account_preserved": True,
            "never_started": True,
            "load_run_id": "567890",
            "load_run_attempt": "2",
            "load_source_sha": "d" * 40,
        }
        with tempfile.TemporaryDirectory(prefix="retained-cleanup-summary-projection-") as temporary:
            root = Path(temporary)
            source = root / "source.json"
            destination = root / "projected.json"
            for mutation, expected_attempt, expected_sha, expected_status in (
                (receipt, "2", "d" * 40, 0),
                ({**receipt, "load_run_attempt": "1"}, "2", "d" * 40, 1),
                ({**receipt, "load_source_sha": "e" * 40}, "2", "d" * 40, 1),
                (receipt, "", "", 1),
            ):
                source.write_text(json.dumps(mutation), encoding="utf-8")
                destination.unlink(missing_ok=True)
                completed = subprocess.run(
                    [
                        "/bin/bash",
                        "-c",
                        project_function
                        + '\nproject_cleanup_summary "$1" "$2" "$3" "$4" "$5"\n',
                        "bash",
                        str(source),
                        str(destination),
                        "567890",
                        expected_attempt,
                        expected_sha,
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(completed.returncode, expected_status, completed.stderr)

        abort = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-abort.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("      load_run_attempt:", abort)
        self.assertIn("LOAD_RUN_ATTEMPT: ${{ inputs.load_run_attempt }}", abort)
        remote_invocation = abort.split("sudo -n -- /usr/bin/bash -s --", 1)[1]
        remote_invocation = remote_invocation.split("<<'REMOTE'", 1)[0]
        normalized_invocation = " ".join(remote_invocation.replace("\\\n", " ").split())
        self.assertIn(
            '"$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" "$HELPER_SHA256" '
            '"$HELPER_SOURCE_SHA" "$TARGET_SHA" "$LOAD_RUNNER_SHA" "$LOAD_RUN_ID" '
            '"$LOAD_RUN_ATTEMPT" "$QA_CONFIRMATION"',
            normalized_invocation,
        )
        self.assertIn("id: selected-load", abort)
        self.assertIn('expected_path = ".github/workflows/platform-production-external-load.yml"', abort)
        self.assertIn('selected.get("event") != "workflow_dispatch"', abort)
        self.assertIn('selected.get("head_branch") != "dev"', abort)
        self.assertIn('repository.get("full_name") != "StrayForest/old_sparky"', abort)
        for source, marker, next_step, fields in (
            (
                external,
                "      - name: Diagnose origin evidence publication gate",
                "      - name: Publish origin evidence",
                ("ORIGIN_PUBLISH_GATE", "explicit_conditions_met=", "ORIGIN_OBSERVER_READY"),
            ),
            (
                abort,
                "      - name: Diagnose abort evidence inputs",
                "      - name: Normalize abort evidence",
                ("RETAINED_ABORT_INPUT", "process_tree", "observer"),
            ),
            (
                abort,
                "      - name: Diagnose abort evidence normalization",
                "      - name: Publish abort evidence",
                ("RETAINED_ABORT_EVIDENCE", "evidence_status", "truncated"),
            ),
            (
                retained,
                "      - name: Diagnose cleanup evidence inputs",
                "      - name: Normalize cleanup evidence",
                ("RETAINED_CLEANUP_INPUT", "canonical_raw", "summary"),
            ),
            (
                retained,
                "      - name: Diagnose normalized cleanup evidence",
                "      - name: Reject incomplete cleanup log evidence",
                ("RETAINED_CLEANUP_EVIDENCE", "summary_error", "canonical"),
            ),
        ):
            start = source.index(marker)
            end = source.index(next_step, start + 1)
            step = source[start:end]
            self.assertIn("if: ${{ always() }}", step)
            for field in fields:
                self.assertIn(field, step)
            self.assertNotIn("GITHUB_STEP_SUMMARY", step)
            # Source/run identities are consumed as private parser inputs so
            # receipts can be bound to their invocation. Secret-bearing SSH
            # and control-account values must never enter these diagnostics,
            # and identity values must not be printed to public runner output.
            self.assertNotRegex(step, r"(?:PROD_SSH|CONTROL_EMAIL)")
            self.assertNotRegex(
                step,
                r"(?im)^\s*(?:echo|printf|print\s*\()[^\n]*(?:\$TARGET_SHA|"
                r"\$LOAD_RUN_ID|TARGET_SHA|LOAD_RUN_ID)",
            )
            self.assertNotRegex(step, r"print\([^\n]*(?:path|raw|payload|email|secret)")
            if source is retained and marker == "      - name: Diagnose cleanup evidence inputs":
                self.assertIn(
                    "CLEANUP_LOAD_RUN_ID: ${{ inputs.load_run_id }}", step
                )
                self.assertIn(
                    'os.environ.get("CLEANUP_LOAD_RUN_ID", "")', step
                )

        self.assertIn(
            "if: ${{ always() && steps.cleanup_ssh.outcome == 'success' && steps.normalize_abort_evidence.outcome == 'success' && (env.LOAD_TERMINAL_RECOVERY_ENABLED != 'true' || (steps.revalidate_terminal_before_ssh.outcome == 'success' && steps.revalidate_terminal_after_remote.outcome == 'success' && steps.revalidate_terminal_after_normalization.outcome == 'success')) }}",
            abort,
        )
        self.assertIn(
            "if: ${{ always() && steps.cleanup_ssh.outcome == 'success' && steps.diagnose-cleanup-inputs.outcome == 'success' && steps.validate_cleanup_evidence.outcome == 'success' }}",
            retained,
        )
        self.assertIn(
            "test \"${{ steps.run-cleanup.outputs.cleanup_artifact_status }}\" = \"0\"",
            retained,
        )
        self.assertIn('elif error_class is None:', retained)
        self.assertIn(
            'summary_error = "none" if payload.get("ok") is True else "missing"',
            retained,
        )
        self._exercise_retained_cleanup_outputs_survive_marker_parse_failure()

    def _exercise_retained_cleanup_outputs_survive_marker_parse_failure(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-cleanup.yml"
        ).read_text(encoding="utf-8")
        step_start = workflow.index(
            "      - name: Clean the exact retained load run on production\n"
        )
        run_start = workflow.index("        run: |\n", step_start) + len("        run: |\n")
        run_end = workflow.index("\n      - name:", run_start)
        script = textwrap.dedent(workflow[run_start:run_end])
        source_sha, app_sha = "a" * 40, "b" * 40
        marker = (
            "RETAINED_CLEANUP_DIAGNOSTIC schema=2 stage=complete "
            "dispatcher_exit=0 child_state=exited child_exit=0 stdout_eof=true "
            f"timed_out=false source_sha={source_sha} app_sha={app_sha} "
            "run_id=123456 run_attempt=2 load_run_id=234567 "
            "profile=retained-load-cleanup"
        )
        self.assertIn("if parsed_cleanup_diagnostic=", script)
        self.assertIn("trap cleanup_exit_trap EXIT", script)
        failure_gate = workflow.split(
            "      - name: Fail if cleanup was not verified\n", 1
        )[1].split("\n      - name:", 1)[0]
        self.assertIn("remote_exit_code", failure_gate)
        self.assertIn("remote_diagnostic_status", failure_gate)

        with tempfile.TemporaryDirectory(prefix="retained-cleanup-shell-test-") as temp:
            root = Path(temp)
            bin_dir = root / "bin"
            fixtures = root / "fixtures"
            bin_dir.mkdir(mode=0o700)
            fixtures.mkdir(mode=0o700)
            (fixtures / "cleanup-summary.json").write_text(
                '{"schema":1,"ok":true,"markers":1,"users_deleted":2,'
                '"tournaments_deleted":3,"control_account_preserved":true}\n',
                encoding="ascii",
            )
            (fixtures / "canonical.log").write_text(
                '{"schema":1,"status":"passed","line_count":1,'
                '"retained_line_count":1,"truncated":false}\n',
                encoding="ascii",
            )
            ssh = bin_dir / "ssh"
            ssh.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/bash
                    set -euo pipefail
                    if [[ " $* " == *" retained-cleanup-exports "* ]]; then exit 0; fi
                    printf 'called\\n' >> "$SSH_INVOKED"
                    case "$SSH_MODE" in
                      valid) printf '%s\\n' "$SSH_MARKER"; exit 0 ;;
                      invalid) printf '%s\\n' 'INVALID_MARKER RAW_SENTINEL'; exit 0 ;;
                      missing) printf '%s\\n' 'Permission denied (publickey).' >&2; exit 255 ;;
                    esac
                    exit 70
                    """
                ),
                encoding="ascii",
            )
            ssh.chmod(0o700)
            scp = bin_dir / "scp"
            scp.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/bash
                    set -euo pipefail
                    previous=""
                    current=""
                    for argument in "$@"; do
                      previous="$current"
                      current="$argument"
                    done
                    destination="$current"
                    source="$previous"
                    case "$source" in
                      */cleanup-summary.json) cp "$FIXTURES/cleanup-summary.json" "$destination" ;;
                      */canonical.log) cp "$FIXTURES/canonical.log" "$destination" ;;
                      *) exit 71 ;;
                    esac
                    """
                ),
                encoding="ascii",
            )
            scp.chmod(0o700)
            install = bin_dir / "install"
            install.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/bash
                    set -euo pipefail
                    if [[ "$FAIL_INSTALL" == "1" && "$1" == "-d" ]]; then exit 73; fi
                    exec /usr/bin/install "$@"
                    """
                ),
                encoding="ascii",
            )
            install.chmod(0o700)

            for mode in ("valid", "invalid", "missing", "setup-failure"):
                with self.subTest(mode=mode):
                    case_root = root / mode
                    case_root.mkdir(mode=0o700)
                    runner_temp = case_root / "runner-temp"
                    runner_temp.mkdir(mode=0o700)
                    input_path = runner_temp / "platform-retained-cleanup-input.json"
                    input_path.write_text("{}\n", encoding="ascii")
                    input_path.chmod(0o600)
                    ssh_dir = runner_temp / "production-retained-cleanup-ssh"
                    ssh_dir.mkdir(mode=0o700)
                    for name, content in (("config", "Host *\n"), ("id_ed25519", "synthetic\n")):
                        item = ssh_dir / name
                        item.write_text(content, encoding="ascii")
                        item.chmod(0o600)
                    output_path = case_root / "github-output"
                    output_path.touch(mode=0o600)
                    summary_path = case_root / "step-summary"
                    summary_path.touch(mode=0o600)
                    invoked = case_root / "ssh-invoked"
                    env = {
                        "PATH": f"{bin_dir}:/usr/bin:/bin",
                        "RUNNER_TEMP": str(runner_temp),
                        "SSH_DIR": str(ssh_dir),
                        "GITHUB_OUTPUT": str(output_path),
                        "GITHUB_STEP_SUMMARY": str(summary_path),
                        "GITHUB_RUN_ID": "123456",
                        "GITHUB_RUN_ATTEMPT": "2",
                        "HOST_TOOLS_SHA": "c" * 40,
                        "TARGET_SHA": source_sha,
                        "APP_TARGET_SHA": app_sha,
                        "LOAD_RUN_ID": "234567",
                        "NEVER_STARTED_ATTEMPT": "",
                        "NEVER_STARTED_SOURCE_SHA": "",
                        "PROD_SSH_HOST": "fixture.invalid",
                        "PROD_SSH_USER": "synthetic-runner",
                        "SSH_MODE": (
                            "valid" if mode == "valid" else
                            "invalid" if mode == "invalid" else "missing"
                        ),
                        "SSH_MARKER": marker,
                        "SSH_INVOKED": str(invoked),
                        "FIXTURES": str(fixtures),
                        "FAIL_INSTALL": "1" if mode == "setup-failure" else "0",
                    }
                    result = subprocess.run(
                        ["/bin/bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
                        check=False,
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=10,
                    )
                    if mode == "setup-failure":
                        self.assertEqual(result.returncode, 73)
                    else:
                        self.assertEqual(
                            result.returncode,
                            0,
                            result.stdout + result.stderr + output_path.read_text() + summary_path.read_text(),
                        )
                    fields = dict(
                        line.split("=", 1) for line in output_path.read_text().splitlines()
                    )
                    self.assertEqual(fields["remote_exit_code"], "0" if mode == "valid" else "1")
                    self.assertEqual(fields["remote_diagnostic_status"], "0" if mode == "valid" else "1")
                    self.assertEqual(fields["remote_stage"], "complete" if mode == "valid" else "unknown")
                    self.assertEqual(
                        fields["runner_failure_stage"],
                        {
                            "valid": "remote_dispatch_complete",
                            "invalid": "remote_diagnostic_invalid",
                            "missing": "remote_diagnostic_invalid",
                            "setup-failure": "artifact_directory_setup",
                        }[mode],
                    )
                    self.assertEqual(
                        fields["remote_stderr_class"],
                        {
                            "valid": "empty",
                            "invalid": "empty",
                            "missing": "authentication_denied",
                            "setup-failure": "unavailable",
                        }[mode],
                    )
                    summary = summary_path.read_text(encoding="utf-8")
                    self.assertIn("stderr_bytes=", summary)
                    self.assertNotIn("RAW_SENTINEL", summary)
                    self.assertNotIn("Permission denied", summary)
                    self.assertFalse((runner_temp / "production-retained-cleanup-ssh-output").exists())
                    self.assertFalse((runner_temp / "production-retained-cleanup-ssh-stderr").exists())
                    self.assertFalse(input_path.exists())
                    self.assertFalse(ssh_dir.exists())
                    self.assertEqual(invoked.exists(), mode != "setup-failure")

    def test_live_launch_inline_handoff_verifier_uses_api_digest_and_exact_run(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-live-launch.yml").read_text(
            encoding="utf-8"
        )
        step = workflow.split(
            "      - name: Authenticate and validate live-launch handoff artifact\n", 1
        )[1].split("      - name: Configure SSH\n", 1)[0]
        run_block = step.split("        run: |\n", 1)[1]
        inline = run_block.split("/usr/bin/python3 - <<'PY'\n", 1)[1].split(
            "\n          PY\n", 1
        )[0]
        inline = textwrap.dedent(inline)
        runner_sha = "a" * 40

        class Response:
            status = 200

            def __init__(self, content: bytes):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, maximum: int) -> bytes:
                return self.content[:maximum]

        def canonical(value: object) -> bytes:
            return json.dumps(
                value,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")

        def run_case(case: str) -> bool:
            payload = {
                "schema": "3" if case == "wrong-schema" else (
                    "2" if case in {"valid-noop", "wrong-binding"} else "1"
                ),
                "base_url": "https://old-sparky.com",
                "provision": "false",
                "marker": "",
                "target_sha": runner_sha,
            }
            app_sha = "b" * 40
            if payload["schema"] == "2":
                source_binding = {
                    "schema": 1,
                    "binding_mode": "verified-noop",
                    "runner_sha": runner_sha,
                    "app_target_sha": app_sha,
                    "baseline_identity": {
                        "schema": 1,
                        "source_sha": app_sha,
                        "release_slug": "gha-123456-1-bbbbbbbbbbbb",
                        "release_json_sha256": "c" * 64,
                        "current_link_dev": 100,
                        "current_link_ino": 101,
                        "release_dev": 100,
                        "release_ino": 102,
                        "pending_operation": False,
                    },
                    "receipt_document_sha256": "d" * 64,
                    "receipt_artifact_id": "456789",
                    "receipt_artifact_name": "platform-production-noop-source-receipt-123456-2",
                    "receipt_artifact_digest": "sha256:" + "e" * 64,
                    "receipt_archive_sha256": "e" * 64,
                    "cumulative_manifest_sha256": "f" * 64,
                    "source_security_run_id": "234567",
                    "source_security_run_attempt": "1",
                    "autodeploy_run_id": "345678",
                    "autodeploy_run_attempt": "3",
                    "production_deploy_run_id": "123456",
                    "production_deploy_run_attempt": "2",
                }
                if case == "wrong-binding":
                    source_binding["app_target_sha"] = "c" * 40
                payload["source_binding"] = source_binding
            member_name = "other.json" if case == "wrong-member" else "live-launch-input.json"
            raw = canonical(payload) + b"\n"
            if case == "oversized-member":
                raw = b"x" * (20 * 1024 + 1)
            archive_buffer = io.BytesIO()
            with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
                zipped.writestr(member_name, raw)
            archive_bytes = archive_buffer.getvalue()
            real_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
            api_digest = "missing" if case == "missing-api-digest" else (
                "sha256:invalid" if case == "invalid-api-digest" else real_digest
            )
            metadata_run = {"id": 123456, "head_sha": runner_sha}
            if case == "wrong-present-attempt":
                metadata_run["run_attempt"] = 2
            elif case != "missing-metadata-attempt":
                metadata_run["run_attempt"] = 1
            run_record = {
                "id": 123456,
                "run_attempt": 1,
                "workflow_id": 88,
                "head_sha": runner_sha,
                "head_branch": "dev",
                "event": "workflow_dispatch",
                "status": "in_progress",
            }
            if case == "wrong-run-attempt":
                run_record["run_attempt"] = True
            workflow_record = {
                "id": 88,
                "path": ".github/workflows/platform-live-launch.yml",
                "state": "active",
            }
            name = "platform-live-launch-input-123456-1"
            row_name = "wrong-name" if case == "wrong-artifact-name" else name
            row_id = 457 if case == "wrong-artifact-id" else 456
            listing_row = {"id": row_id, "name": row_name, "size_in_bytes": len(archive_bytes),
                           "digest": real_digest, "expired": False}
            metadata = {
                "id": 456,
                "name": name,
                "expired": False,
                "size_in_bytes": len(archive_bytes),
                "digest": ("sha256:" + "0" * 64) if case == "zip-digest-mismatch" else api_digest,
                "workflow_run": metadata_run,
            }
            if case == "wrong-size":
                metadata["size_in_bytes"] = len(archive_bytes) + 1
            base = "https://api.github.com/repos/example/repo/"
            responses = {
                base + "actions/workflows/platform-live-launch.yml": workflow_record,
                base + "actions/runs/123456": run_record,
                base + "actions/runs/123456/artifacts?per_page=100&page=1": {
                    "total_count": 1,
                    "artifacts": [listing_row],
                },
                base + "actions/artifacts/456": metadata,
            }

            class FakeOpener:
                def open(self, request, timeout=30):
                    if request.full_url.endswith("/actions/artifacts/456/zip"):
                        return Response(archive_bytes)
                    value = responses.get(request.full_url)
                    if value is None:
                        raise AssertionError(f"unexpected test URL {request.full_url}")
                    return Response(json.dumps(value).encode("ascii"))

            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "live-launch-input.json"
                github_env = Path(directory) / "github-env"
                github_env.write_text("", encoding="ascii")
                expected_app_sha = app_sha if payload.get("schema") == "2" else runner_sha
                expected_binding_digest = (
                    hashlib.sha256(canonical(payload["source_binding"])).hexdigest()
                    if payload.get("schema") == "2"
                    else ""
                )
                env = {
                    "TARGET_SHA": runner_sha,
                    "GITHUB_RUN_ID": "123456",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_REPOSITORY": "example/repo",
                    "GITHUB_API_URL": "https://api.github.com",
                    "GITHUB_REF": "refs/heads/dev",
                    "GITHUB_EVENT_NAME": "workflow_dispatch",
                    "HANDOFF_ARTIFACT_ID": "456",
                    "HANDOFF_ARTIFACT_NAME": name,
                    "HANDOFF_MEMBER_NAME": "live-launch-input.json",
                    "HANDOFF_OUTPUT_PATH": str(output),
                    "GITHUB_ENV": str(github_env),
                    "GH_TOKEN": "test-only-token",
                }
                success = False
                verifier_namespace = {"__name__": "__main__"}
                with patch.dict(os.environ, env, clear=False), \
                    patch("urllib.request.build_opener", side_effect=lambda *_handlers: FakeOpener()), \
                    redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                    try:
                        exec(compile(inline, "live-launch-inline-verifier", "exec"), verifier_namespace)
                    except SystemExit:
                        success = False
                    else:
                        success = True
                if success:
                    self.assertTrue(output.is_file())
                    self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(output.read_bytes(), raw)
                    environment = github_env.read_text(encoding="ascii")
                    self.assertIn(f"APP_TARGET_SHA={expected_app_sha}\n", environment)
                    self.assertIn(f"SOURCE_BINDING_SHA256={expected_binding_digest}\n", environment)
                    api_handler = verifier_namespace["SameOriginRedirect"]()
                    request = urllib.request.Request(
                        "https://api.github.com/repos/example/repo/x",
                        headers={"Authorization": "Bearer test-only", "Cookie": "session=test-only"},
                    )
                    self.assertIsNotNone(
                        api_handler.redirect_request(
                            request, None, 302, "Found", {},
                            "https://api.github.com/repos/example/repo/next",
                        )
                    )
                    self.assertIsNone(
                        api_handler.redirect_request(
                            request, None, 302, "Found", {}, "https://blob.example/file",
                        )
                    )
                    artifact_handler = verifier_namespace["ArtifactRedirect"]()
                    cross_host = artifact_handler.redirect_request(
                        request, None, 302, "Found", {}, "https://blob.example/file",
                    )
                    self.assertIsNotNone(cross_host)
                    forwarded = {
                        key.casefold()
                        for collection in (cross_host.headers, cross_host.unredirected_hdrs)
                        for key in collection
                    }
                    self.assertTrue(
                        {"authorization", "cookie", "proxy-authorization", "cookie2"}.isdisjoint(forwarded)
                    )
                    self.assertIsNone(
                        artifact_handler.redirect_request(
                            request, None, 302, "Found", {}, "http://blob.example/file",
                        )
                    )
                else:
                    self.assertFalse(output.exists())
                return success

        self.assertNotIn("HANDOFF_ARTIFACT_DIGEST", step)
        self.assertTrue(run_case("valid"))
        self.assertTrue(run_case("valid-noop"))
        self.assertTrue(run_case("missing-metadata-attempt"))
        for invalid in (
            "wrong-present-attempt",
            "wrong-run-attempt",
            "missing-api-digest",
            "invalid-api-digest",
            "wrong-size",
            "wrong-artifact-id",
            "wrong-artifact-name",
            "zip-digest-mismatch",
            "wrong-member",
            "oversized-member",
            "wrong-schema",
            "wrong-binding",
        ):
            with self.subTest(case=invalid):
                self.assertFalse(run_case(invalid))

    def test_live_user_qa_is_dispatchable_and_runs_on_the_server(self) -> None:
        source = (REPO_ROOT / ".github/workflows/platform-live-user-qa.yml").read_text(
            encoding="utf-8"
        )
        dispatcher = (
            REPO_ROOT / "platform/tools/platform_live_user_qa_dispatch.py"
        ).read_text(encoding="utf-8")

        self.assertIn("workflow_dispatch:", source)
        self.assertIn("RUN-LIVE-USER-QA", source)
        self.assertIn("ssh", source)
        self.assertIn("LIVE_USER_QA_SUCCESS", source)
        self.assertIn("LIVE_BROWSER_COUNTS schema=1", source)
        self.assertIn(
            "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
            source,
        )
        self.assertIn("HANDOFF_ARTIFACT_ID", source)
        self.assertIn('metadata.get("digest")', source)
        self.assertIn("hashlib.sha256(archive_bytes)", source)
        self.assertIn('stream.write(f"APP_TARGET_SHA={app}\\n")', source)
        self.assertIn("SameOriginHTTPS", source)
        self.assertIn("SafeArtifactHTTPS", source)
        self.assertIn("LIVE_USER_HANDOFF_VERIFIED", source)
        self.assertIn("APP_TARGET_SHA", source)
        self.assertIn(
            "live-user-qa",
            source,
        )
        self.assertNotIn("bash -s", source)
        self.assertNotIn("/root/old_sparky", source)
        secret_job = source.split("  live-user-qa:\n", 1)[1]
        validator_outputs = source.split("    outputs:\n", 1)[1].split(
            "    permissions:\n", 1
        )[0]
        self.assertEqual(
            [line.strip().split(":", 1)[0] for line in validator_outputs.splitlines() if line.strip()],
            ["handoff_artifact_id"],
        )
        self.assertNotIn("actions/checkout", secret_job)
        self.assertNotIn("platform_noop_source_binding.py", secret_job)
        self.assertIn("contents: none", secret_job)
        self.assertLess(
            secret_job.index("LIVE_USER_HANDOFF_VERIFIED"),
            secret_job.index("- name: Configure SSH"),
        )
        self.assertIn("TRUSTED_LIVE_QA_ROOT", dispatcher)
        self.assertIn("platform_live_user_qa_trusted.sh", dispatcher)
        self.assertIn("platform_live_qa_mailbox_helper.py", dispatcher)
        self.assertIn("PLATFORM_LIVE_QA_TARGET_SHA", dispatcher)
        user_wrapper = (TOOLS_ROOT / "platform_live_user_qa.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn("prepare-live-user-failure-diagnostics", user_wrapper)
        self.assertIn("--persist-failure-report --fail-on-failure-counts", user_wrapper)
        self.assertLess(
            user_wrapper.index("prepare-live-user-failure-diagnostics"),
            user_wrapper.index("capture-qa-browser-child"),
        )
        self.assertGreater(
            user_wrapper.index("printf 'LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=%s"),
            user_wrapper.index("emit-public-browser-counts"),
        )
        preflight_comment = user_wrapper.index(
            "# Retention is best-effort and must not prevent the authorized QA journey."
        )
        preflight_start = user_wrapper.rfind(
            "if (( TRUSTED_MODE == 1 ))", 0, preflight_comment
        )
        preflight_end = user_wrapper.index("\nfi", preflight_start) + len("\nfi")
        preflight = user_wrapper[preflight_start:preflight_end]
        with tempfile.TemporaryDirectory(dir="/root") as temporary:
            fixture = Path(temporary)
            rejected = fixture / "guard"
            rejected.write_text("#!/bin/sh\nexit 1\n", encoding="ascii")
            rejected.chmod(0o700)
            result = subprocess.run(
                [
                    "/bin/bash", "-c",
                    "set -euo pipefail\nTRUSTED_MODE=1\n"
                    "BROWSER_GATE=live-user-qa.Abc123\n"
                    f"LIVE_QA_RUNNER_SHA={'a' * 40}\n"
                    f"LIVE_QA_MARKER_SHA256={'c' * 64}\n"
                    f"SOURCE_COMMIT={'b' * 40}\n"
                    f"GUARD=({shlex.quote(str(rejected))})\n"
                    + preflight + "\nprintf 'browser-started\\n'\n",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "browser-started\n", ""))

            count_start = user_wrapper.index("diagnostic_valid=0\ndiagnostic_kind=")
            count_end_marker = 'exit "$browser_status"'
            count_end = user_wrapper.rindex(count_end_marker, count_start) + len(count_end_marker)
            count_tail = user_wrapper[count_start:count_end]
            line = (
                "LIVE_BROWSER_COUNTS schema=1 run_status=failed logical_total=1 logical_pass=0 "
                "logical_fail=1 logical_expected_fail=0 logical_flaky=0 logical_skip=0 "
                "logical_interrupted=0 attempt_total=1 attempt_pass=0 attempt_fail=1 "
                "attempt_skip=0 attempt_interrupted=0 attempt_timedout=0 "
                f"source_sha={'a' * 40} app_sha={'b' * 40} marker_sha256={'c' * 64}"
            )

            def run_user_count_tail(
                count_status: int,
                child_status: int,
                guard_output: str | None = None,
            ) -> tuple[subprocess.CompletedProcess[str], str]:
                fake_guard = fixture / f"count-guard-{count_status}-{child_status}"
                trace = fixture / f"count-args-{count_status}-{child_status}"
                fake_guard.write_text(
                    "#!/bin/sh\n"
                    'if [ "$1" = emit-public-browser-counts ]; then\n'
                    '  printf "%s" "$FAKE_COUNT_OUTPUT"\n'
                    '  printf "%s\\n" "$*" > "$FAKE_COUNT_TRACE"\n'
                    '  exit "$FAKE_COUNT_STATUS"\n'
                    "fi\nexit 2\n",
                    encoding="ascii",
                )
                fake_guard.chmod(0o700)
                marker = (
                    "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=browser_launch_error "
                    f"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit={child_status}"
                    if child_status
                    else "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none "
                    "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0"
                )
                result = subprocess.run(
                    [
                        "/bin/bash", "-c",
                        "set -euo pipefail\nTRUSTED_MODE=1\n"
                        "BROWSER_GATE=live-user-qa.Abc123\n"
                        f"LIVE_QA_RUNNER_SHA={'a' * 40}\n"
                        f"LIVE_QA_MARKER_SHA256={'c' * 64}\n"
                        f"SOURCE_COMMIT={'b' * 40}\n"
                        f"browser_status={child_status}\n"
                        f"browser_diagnostic={shlex.quote(marker)}\n"
                        f"GUARD=({shlex.quote(str(fake_guard))})\n"
                        + count_tail,
                    ],
                    env={
                        **os.environ,
                        "FAKE_COUNT_OUTPUT": guard_output if guard_output is not None else line + "\n",
                        "FAKE_COUNT_STATUS": str(count_status),
                        "FAKE_COUNT_TRACE": str(trace),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=3,
                )
                return result, trace.read_text(encoding="ascii")

            persisted_failure, count_args = run_user_count_tail(
                43,
                0,
                line
                + "\nLIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                + "reason=private_store_available token=YWJj\n",
            )
            self.assertEqual(
                persisted_failure.returncode, 1,
                f"stdout={persisted_failure.stdout!r} stderr={persisted_failure.stderr!r}",
            )
            self.assertIn("LIVE_BROWSER_COUNTS schema=1", persisted_failure.stdout)
            self.assertNotIn("LIVE_QA_CHILD_DIAGNOSTIC", persisted_failure.stdout)
            self.assertIn("--persist-failure-report --fail-on-failure-counts", count_args)
            summary_line = (
                "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                "reason=identity_summary_unavailable token=none\n"
            )
            unavailable, _count_args = run_user_count_tail(
                42, 7, line + "\n" + summary_line
            )
            self.assertEqual(unavailable.returncode, 7)
            self.assertIn("kind=failure_report_unavailable", unavailable.stdout)
            self.assertIn("child_exit=7", unavailable.stdout)
            self.assertIn(line + "\n", unavailable.stdout)
            self.assertNotIn("LIVE_BROWSER_FAILURE_SUMMARY", unavailable.stdout)

            private_store_summary = (
                "LIVE_BROWSER_FAILURE_SUMMARY schema=1 "
                "reason=private_store_unavailable token=YWJj\n"
            )
            private_store_unavailable, _count_args = run_user_count_tail(
                42, 7, line + "\n" + private_store_summary
            )
            self.assertEqual(private_store_unavailable.returncode, 7)
            self.assertIn(line + "\n", private_store_unavailable.stdout)
            self.assertNotIn("LIVE_BROWSER_FAILURE_SUMMARY", private_store_unavailable.stdout)
            self.assertNotIn("YWJj", private_store_unavailable.stdout)

            malformed_status_42_outputs = (
                line + "\n",
                line + "\nLIVE_BROWSER_FAILURE_SUMMARY schema=2 reason=identity_summary_unavailable token=none\n",
                line + "\nLIVE_BROWSER_FAILURE_SUMMARY schema=1 reason=identity_summary_unavailable token=token123\n",
                line + "\nLIVE_BROWSER_FAILURE_SUMMARY schema=1 reason=private_store_unavailable token=none\n",
                line + "\n" + summary_line + line + "\n",
                line + "\n" + summary_line + "unexpected extra output\n",
                line + "\n" + summary_line + "\n",
            )
            for malformed_output in malformed_status_42_outputs:
                with self.subTest(malformed_output=malformed_output[-80:]):
                    malformed, _count_args = run_user_count_tail(
                        42, 7, malformed_output
                    )
                    self.assertEqual(malformed.returncode, 7)
                    self.assertIn("kind=failure_report_unavailable", malformed.stdout)
                    self.assertNotIn(line + "\n", malformed.stdout)
                    self.assertNotIn("LIVE_BROWSER_FAILURE_SUMMARY", malformed.stdout)
        self.assertEqual(
            dispatcher.splitlines()[0],
            "#!/usr/bin/env -S /usr/bin/python3.12 -I -B",
        )

        with tempfile.TemporaryDirectory(prefix="live-user-shebang-") as directory:
            root = Path(directory)
            ambient = root / "ambient"
            ambient.mkdir()
            site_sentinel = root / "sitecustomize-imported"
            (ambient / "sitecustomize.py").write_text(
                "from pathlib import Path\n"
                f"Path({str(site_sentinel)!r}).write_text('unexpected')\n",
                encoding="utf-8",
            )
            (ambient / "ambient_probe.py").write_text("VALUE = 1\n", encoding="utf-8")
            helper = root / "direct-entry.py"
            helper.write_text(
                dispatcher.splitlines()[0]
                + "\nimport os, pathlib, sys\n"
                + "if not sys.flags.isolated or not sys.dont_write_bytecode: raise SystemExit(31)\n"
                + "if pathlib.Path(os.environ['SITE_SENTINEL']).exists(): raise SystemExit(32)\n"
                + "if str(pathlib.Path(os.environ['AMBIENT_ROOT'])) in sys.path: raise SystemExit(33)\n"
                + "sys.path.insert(0, os.environ['AMBIENT_ROOT'])\n"
                + "import ambient_probe\n"
                + "print('isolated-bytecode-disabled')\n",
                encoding="utf-8",
            )
            helper.chmod(0o700)
            direct_env = {
                **os.environ,
                "PYTHONPATH": str(ambient),
                "SITE_SENTINEL": str(site_sentinel),
                "AMBIENT_ROOT": str(ambient),
            }
            direct = subprocess.run(
                [str(helper)],
                check=False,
                capture_output=True,
                text=True,
                env=direct_env,
                timeout=5,
            )
            self.assertEqual(direct.returncode, 0, direct.stderr)
            self.assertEqual(direct.stdout, "isolated-bytecode-disabled\n")
            self.assertFalse(site_sentinel.exists())
            self.assertFalse((ambient / "__pycache__").exists())

    def test_live_user_dispatch_forwards_only_one_bound_playwright_count_record(self) -> None:
        dispatch = platform_workflow_remote_dispatch
        source_sha = "a" * 40
        app_sha = "b" * 40
        count = (
            "LIVE_BROWSER_COUNTS schema=1 run_status=passed logical_total=1 logical_pass=1 "
            "logical_fail=0 logical_expected_fail=0 logical_flaky=0 logical_skip=0 "
            "logical_interrupted=0 attempt_total=1 attempt_pass=1 attempt_fail=0 "
            "attempt_skip=0 attempt_interrupted=0 attempt_timedout=0 "
            f"source_sha={source_sha} app_sha={app_sha} marker_sha256={'c' * 64}\n"
        ).encode("ascii")
        diagnostic = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none stdout_bytes=128 "
            b"stderr_bytes=0 truncated=false child_exit=0\n"
        )
        real_popen = subprocess.Popen

        class Capture:
            def __init__(self) -> None:
                self.buffer = BytesIO()
                self.text = StringIO()

            def write(self, value: str) -> int:
                return self.text.write(value)

            def flush(self) -> None:
                self.text.flush()

            def output(self) -> bytes:
                return self.buffer.getvalue() + self.text.getvalue().encode("ascii")

        def invoke(child_stdout: bytes, child_exit: int = 0) -> tuple[int, bytes]:
            capture = Capture()

            def local_child(_command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
                script = (
                    "import sys; "
                    f"sys.stdout.buffer.write({child_stdout!r}); "
                    f"sys.stdout.flush(); sys.stderr.write('secret-sentinel\\n'); raise SystemExit({child_exit})"
                )
                return real_popen(
                    [sys.executable, "-c", script],
                    **kwargs,
                )

            with patch.object(dispatch, "_trusted_helper", return_value=True), \
                patch.object(dispatch.subprocess, "Popen", side_effect=local_child), \
                patch.object(dispatch.sys, "stdout", capture):
                status = dispatch._run_live_user_qa_sudo(
                    [source_sha], expected_sha=source_sha, expected_app_sha=app_sha
                )
            return status, capture.output()

        status, output = invoke(diagnostic + count)
        self.assertEqual(status, 0, output.decode("ascii", errors="replace"))
        self.assertIn(count, output)
        self.assertIn(b"LIVE_USER_QA_SUCCESS\n", output)
        self.assertNotIn(b"secret-sentinel", output)

        early_dispatch = (
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            b"stage=trusted_generation check=generation_manifest "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1\n"
        )
        dispatch_status, dispatch_output = invoke(early_dispatch, child_exit=1)
        self.assertEqual(dispatch_status, 1)
        self.assertEqual(dispatch_output, early_dispatch)
        self.assertNotIn(b"secret-sentinel", dispatch_output)

        for invalid_diagnostic in (
            early_dispatch.replace(b"stage=trusted_generation", b"stage=unknown"),
            early_dispatch.replace(b"child_exit=1", b"child_exit=2"),
            early_dispatch.replace(b"stderr_bytes=0", b"stderr_bytes=21"),
        ):
            invalid_status, invalid_output = invoke(invalid_diagnostic, child_exit=1)
            self.assertEqual(invalid_status, 1)
            self.assertIn(b"kind=unclassified", invalid_output)
            self.assertIn(b"child_exit=1\n", invalid_output)
            self.assertNotIn(b"secret-sentinel", invalid_output)

        for invalid_output in (
            diagnostic,
            diagnostic + count + count,
            diagnostic + count.replace(source_sha.encode(), b"e" * 40),
        ):
            with self.subTest(invalid_output=invalid_output[:40]):
                invalid_status, invalid_forwarded = invoke(invalid_output)
                self.assertEqual(invalid_status, 2)
                self.assertIn(b"kind=protocol_failure stage=dispatch check=child_protocol", invalid_forwarded)
                self.assertNotIn(b"LIVE_USER_QA_SUCCESS", invalid_forwarded)
                self.assertNotIn(b"secret-sentinel", invalid_forwarded)

        private_child_text = b"private child output that must not escape\n"
        unclassified_status, unclassified_output = invoke(
            private_child_text,
            child_exit=7,
        )
        self.assertEqual(unclassified_status, 7)
        expected_unclassified = dispatch._live_qa_diagnostic_line(
            kind="unclassified",
            stdout_bytes=len(private_child_text),
            stderr_bytes=len(b"secret-sentinel\n"),
            child_exit=7,
        )
        self.assertEqual(unclassified_output, expected_unclassified)
        self.assertNotIn(private_child_text, unclassified_output)
        self.assertNotIn(b"secret-sentinel", unclassified_output)

        empty_child_status, empty_child_output = invoke(b"")
        self.assertEqual(empty_child_status, 2)
        self.assertIn(
            b"kind=protocol_failure stage=dispatch check=child_protocol "
            b"stdout_bytes=0 stderr_bytes=16 truncated=false child_exit=0\n",
            empty_child_output,
        )
        self.assertNotIn(b"LIVE_USER_QA_SUCCESS", empty_child_output)

        counted_child_status, counted_child_output = invoke(count)
        self.assertEqual(counted_child_status, 2)
        self.assertIn(count, counted_child_output)
        self.assertIn(
            b"kind=protocol_failure stage=dispatch check=child_protocol",
            counted_child_output,
        )
        self.assertNotIn(b"LIVE_USER_QA_SUCCESS", counted_child_output)

        for stage, checks in dispatch.LIVE_QA_DISPATCH_FAILURE_CHECKS.items():
            for check in checks:
                candidate = dispatch._live_qa_diagnostic_line(
                    kind="dispatch_failure",
                    stage=stage,
                    check=check,
                    child_exit=2,
                )
                with self.subTest(stage=stage, check=check):
                    self.assertTrue(dispatch._valid_live_qa_diagnostic(candidate, 2), candidate)

        self.assertTrue(
            dispatch.LIVE_QA_DISPATCH_FAILURE_CHECKS["dispatch"]
            >= platform_live_user_qa_dispatch.LIVE_USER_QA_FAILURE_CHECKS["dispatch"]
        )

        failed_helper_capture = Capture()
        with (
            patch.object(dispatch, "_trusted_helper", return_value=False),
            patch.object(dispatch.sys, "stdout", failed_helper_capture),
        ):
            missing_helper_status = dispatch._run_live_user_qa_sudo(
                [source_sha], expected_sha=source_sha, expected_app_sha=app_sha
            )
        self.assertEqual(missing_helper_status, 2)
        self.assertEqual(
            failed_helper_capture.output(),
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            b"stage=trusted_generation check=trusted_entry "
            b"stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=2\n",
        )

        spawn_failure_capture = Capture()
        with (
            patch.object(dispatch, "_trusted_helper", return_value=True),
            patch.object(dispatch.subprocess, "Popen", side_effect=OSError("private")),
            patch.object(dispatch.sys, "stdout", spawn_failure_capture),
        ):
            spawn_failure_status = dispatch._run_live_user_qa_sudo(
                [source_sha], expected_sha=source_sha, expected_app_sha=app_sha
            )
        self.assertEqual(spawn_failure_status, 2)
        self.assertEqual(
            spawn_failure_capture.output(),
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            b"stage=dispatch check=child_spawn stdout_bytes=0 stderr_bytes=0 "
            b"truncated=false child_exit=2\n",
        )

        input_failure_capture = Capture()
        with (
            patch.object(dispatch, "load_stdin_payload", side_effect=ValueError("private")),
            patch.object(dispatch.sys, "stdout", input_failure_capture),
        ):
            input_failure_status = dispatch.main(["live-user-qa"])
        self.assertEqual(input_failure_status, 2)
        self.assertEqual(
            input_failure_capture.output(),
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            b"stage=validation check=input_shape stdout_bytes=0 stderr_bytes=0 "
            b"truncated=false child_exit=2\n",
        )

        source_binding_capture = Capture()
        with (
            patch.object(
                dispatch,
                "load_stdin_payload",
                return_value={
                    "base_url": "https://old-sparky.com",
                    "provision": "false",
                    "marker": "",
                    "target_sha": source_sha,
                },
            ),
            patch.object(
                dispatch,
                "_source_binding_context",
                side_effect=ValueError("private-source-binding-detail"),
            ),
            patch.object(dispatch.sys, "stdout", source_binding_capture),
        ):
            source_binding_status = dispatch.main(["live-user-qa"])
        self.assertEqual(source_binding_status, 2)
        self.assertEqual(
            source_binding_capture.output(),
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            b"stage=validation check=source_binding stdout_bytes=0 stderr_bytes=0 "
            b"truncated=false child_exit=2\n",
        )
        self.assertNotIn(b"private-source-binding-detail", source_binding_capture.output())

        all_skipped = count.replace(
            b"logical_total=1 logical_pass=1", b"logical_total=1 logical_pass=0"
        ).replace(b"logical_skip=0", b"logical_skip=1").replace(
            b"attempt_pass=1", b"attempt_pass=0"
        ).replace(b"attempt_skip=0", b"attempt_skip=1")
        skipped_status, skipped_output = invoke(diagnostic + all_skipped)
        self.assertEqual(skipped_status, 0)
        self.assertIn(all_skipped, skipped_output)
        self.assertNotIn(b"LIVE_USER_QA_SUCCESS", skipped_output)

        timed_processes: list[subprocess.Popen[bytes]] = []
        timeout_capture = Capture()

        def sleeping_child(_command: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            process = real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                **kwargs,
            )
            timed_processes.append(process)
            return process

        with (
            patch.object(dispatch, "_trusted_helper", return_value=True),
            patch.object(dispatch, "LIVE_USER_QA_OPERATION_TIMEOUT_SECONDS", 0.05),
            patch.object(dispatch.subprocess, "Popen", side_effect=sleeping_child),
            patch.object(dispatch.sys, "stdout", timeout_capture),
            patch.object(
                dispatch,
                "_terminate_process_group",
                wraps=dispatch._terminate_process_group,
            ) as terminate_group,
        ):
            timed_status = dispatch._run_live_user_qa_sudo(
                [source_sha], expected_sha=source_sha, expected_app_sha=app_sha
            )
        self.assertEqual(timed_status, 124)
        terminate_group.assert_called_once()
        self.assertEqual(len(timed_processes), 1)
        self.assertIsNotNone(timed_processes[0].poll())
        self.assertEqual(
            timeout_capture.output(),
            b"LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=child_timeout "
            b"stdout_bytes=0 stderr_bytes=0 truncated=true child_exit=124\n",
        )

    def test_live_user_dispatch_reports_only_fixed_early_preflight_boundary(self) -> None:
        dispatch = platform_live_user_qa_dispatch
        source_sha = "a" * 40
        app_sha = "b" * 40
        output = StringIO()
        with (
            patch.object(dispatch, "_source_binding_context", return_value=(app_sha, {}, None)),
            patch.object(dispatch.os, "geteuid", return_value=0),
            patch.object(dispatch, "_verify_install", side_effect=RuntimeError("private-path-secret")),
            patch.object(dispatch.sys, "stdout", output),
        ):
            status = dispatch.main(["run-locked", source_sha])

        self.assertEqual(status, 1)
        self.assertEqual(
            output.getvalue(),
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
            "stage=trusted_generation check=generation_manifest "
            "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1\n",
        )
        self.assertNotIn("private-path-secret", output.getvalue())

    def test_live_user_inline_handoff_verifier_authenticates_and_fails_closed(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-live-user-qa.yml").read_text(
            encoding="utf-8"
        )
        step = workflow.split(
            "      - name: Authenticate and install closed live-user QA handoff\n", 1
        )[1].split("      - name: Configure SSH\n", 1)[0]
        run_block = step.split("        run: |\n", 1)[1]
        inline = run_block.split("/usr/bin/python3 - <<'PY'\n", 1)[1].split(
            "\n          PY\n", 1
        )[0]
        inline = textwrap.dedent(inline)

        runner_sha = "a" * 40
        app_sha = "b" * 40
        binding = {
            "schema": 1,
            "binding_mode": "verified-noop",
            "runner_sha": runner_sha,
            "app_target_sha": app_sha,
            "baseline_identity": {
                "schema": 1,
                "source_sha": app_sha,
                "release_slug": "gha-123456-1-bbbbbbbbbbbb",
                "release_json_sha256": "c" * 64,
                "current_link_dev": 100,
                "current_link_ino": 101,
                "release_dev": 100,
                "release_ino": 102,
                "pending_operation": False,
            },
            "receipt_document_sha256": "d" * 64,
            "receipt_artifact_id": "456789",
            "receipt_artifact_name": "platform-production-noop-source-receipt-123456-2",
            "receipt_artifact_digest": "sha256:" + "e" * 64,
            "receipt_archive_sha256": "e" * 64,
            "cumulative_manifest_sha256": "f" * 64,
            "source_security_run_id": "234567",
            "source_security_run_attempt": "1",
            "autodeploy_run_id": "345678",
            "autodeploy_run_attempt": "3",
            "production_deploy_run_id": "123456",
            "production_deploy_run_attempt": "2",
        }

        def canonical(value: object) -> bytes:
            return json.dumps(
                value,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")

        class Response:
            status = 200

            def __init__(self, content: bytes):
                self.content = content

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, maximum: int) -> bytes:
                return self.content[:maximum]

        def run_case(case: str) -> tuple[bool, str | None, int | None]:
            case_app_sha = runner_sha if case == "same-source" else app_sha
            payload: dict[str, object] = {
                "schema": "1" if case == "same-source" else "2",
                "base_url": "https://old-sparky.com",
                "provision": "false",
                "marker": "",
                "target_sha": runner_sha,
            }
            if case != "same-source":
                payload["source_binding"] = dict(binding)
            current_binding = payload.get("source_binding")
            assert current_binding is None or isinstance(current_binding, dict)
            expected_binding_digest = (
                hashlib.sha256(canonical(current_binding)).hexdigest()
                if isinstance(current_binding, dict)
                else ""
            )
            run_record: dict[str, object] = {
                "id": 123456,
                "run_attempt": 1,
                "workflow_id": 88,
                "head_sha": runner_sha,
                "head_branch": "dev",
                "event": "workflow_dispatch",
                "status": "in_progress",
            }
            if case == "wrong-run":
                run_record["id"] = 123457
            elif case == "boolean-attempt":
                run_record["run_attempt"] = True
            elif case == "wrong-schema":
                payload["schema"] = "3"
            elif case == "wrong-binding-digest":
                assert isinstance(current_binding, dict)
                current_binding["receipt_document_sha256"] = "z" * 64
            elif case == "wrong-binding-source":
                assert isinstance(current_binding, dict)
                current_binding["app_target_sha"] = "c" * 40
            expected_binding_digest = (
                hashlib.sha256(canonical(current_binding)).hexdigest()
                if isinstance(current_binding, dict)
                else ""
            )
            member_name = "unexpected.json" if case == "wrong-member" else "live-user-qa-input.json"
            member_raw = canonical(payload) + b"\n"
            if case == "oversized-member":
                member_raw = b"x" * (20 * 1024 + 1)
            zip_buffer = io.BytesIO()
            with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(member_name, member_raw)
            archive_bytes = zip_buffer.getvalue()
            artifact_digest = "sha256:" + hashlib.sha256(archive_bytes).hexdigest()
            artifact_name = "wrong-name" if case == "wrong-name" else "platform-live-user-qa-input-123456-1"
            metadata_digest = "sha256:" + "0" * 64 if case == "wrong-digest" else artifact_digest
            metadata_size = len(archive_bytes) + 1 if case == "wrong-size" else len(archive_bytes)
            workflow_record = {"id": 88, "path": ".github/workflows/platform-live-user-qa.yml", "state": "active"}
            artifact_row = {"id": 456, "name": artifact_name, "size_in_bytes": len(archive_bytes),
                            "digest": artifact_digest, "expired": False}
            workflow_run = {"id": 123456, "run_attempt": 1, "head_sha": runner_sha}
            if case == "missing-metadata-attempt":
                workflow_run.pop("run_attempt")
            elif case == "wrong-metadata-attempt":
                workflow_run["run_attempt"] = 2
            artifact_metadata = {
                "id": 456,
                "name": artifact_name,
                "size_in_bytes": metadata_size,
                "digest": metadata_digest,
                "expired": False,
                "workflow_run": workflow_run,
            }
            prefix = "https://api.github.com/repos/example/repo"
            responses = {
                prefix + "/actions/workflows/platform-live-user-qa.yml": workflow_record,
                prefix + "/actions/runs/123456": run_record,
                prefix + "/actions/runs/123456/artifacts?per_page=100&page=1": {
                    "total_count": 1,
                    "artifacts": [artifact_row],
                },
                prefix + "/actions/artifacts/456": artifact_metadata,
            }

            class FakeOpener:
                def open(self, request, timeout=30):
                    self.last_timeout = timeout
                    if request.full_url.endswith("/actions/artifacts/456/zip"):
                        return Response(archive_bytes)
                    value = responses.get(request.full_url)
                    if value is None:
                        raise AssertionError(f"unexpected test URL {request.full_url}")
                    return Response(json.dumps(value).encode("ascii"))

            env_base = {
                "TARGET_SHA": runner_sha,
                "GITHUB_SHA": runner_sha,
                "APP_TARGET_SHA": case_app_sha,
                "SOURCE_BINDING_SHA256": expected_binding_digest,
                "HANDOFF_ARTIFACT_ID": "456",
                "HANDOFF_ARTIFACT_NAME": "platform-live-user-qa-input-123456-1",
                "HANDOFF_MEMBER_NAME": "live-user-qa-input.json",
                "GITHUB_API_URL": "https://api.github.com",
                "GITHUB_REPOSITORY": "example/repo",
                "GITHUB_RUN_ID": "123456",
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_OUTPUT": "",
                "RUNNER_TEMP": "",
                "GH_TOKEN": "test-only-token",
            }
            with tempfile.TemporaryDirectory() as directory:
                env_base["GITHUB_OUTPUT"] = str(Path(directory) / "output.txt")
                env_base["GITHUB_ENV"] = str(Path(directory) / "environment.txt")
                env_base["RUNNER_TEMP"] = directory
                Path(env_base["GITHUB_OUTPUT"]).write_text("", encoding="ascii")
                Path(env_base["GITHUB_ENV"]).write_text("", encoding="ascii")
                output = Path(directory) / "live-user-qa-input.json"
                stdout = StringIO()
                success = False
                verifier_namespace = {"__name__": "__main__"}
                with patch.dict(os.environ, env_base, clear=False), \
                    patch("urllib.request.build_opener", side_effect=lambda *_handlers: FakeOpener()), \
                    redirect_stdout(stdout):
                    try:
                        exec(compile(inline, "live-user-inline-verifier", "exec"), verifier_namespace)
                    except SystemExit:
                        success = False
                    else:
                        success = True
                if success:
                    self.assertTrue(output.is_file())
                    self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(output.read_bytes(), member_raw)
                    self.assertEqual(
                        Path(env_base["GITHUB_OUTPUT"]).read_text(encoding="ascii"),
                        f"source_binding_sha256={expected_binding_digest}\n",
                    )
                    self.assertEqual(
                        Path(env_base["GITHUB_ENV"]).read_text(encoding="ascii"),
                        f"APP_TARGET_SHA={case_app_sha}\nSOURCE_BINDING_SHA256={expected_binding_digest}\n",
                    )
                    self.assertEqual(stdout.getvalue(), "LIVE_USER_HANDOFF_VERIFIED\n")
                    api_handler = verifier_namespace["SameOriginHTTPS"]()
                    api_request = urllib.request.Request(
                        "https://api.github.com/repos/example/repo/x",
                        headers={"Authorization": "Bearer test-only", "Cookie": "session=test-only"},
                    )
                    self.assertIsNotNone(
                        api_handler.redirect_request(
                            api_request, None, 302, "Found", {},
                            "https://api.github.com/repos/example/repo/next",
                        )
                    )
                    self.assertIsNone(
                        api_handler.redirect_request(
                            api_request, None, 302, "Found", {}, "https://blob.example/file",
                        )
                    )
                    artifact_handler = verifier_namespace["SafeArtifactHTTPS"]()
                    artifact_request = urllib.request.Request(
                        "https://api.github.com/repos/example/repo/zip",
                        headers={"Authorization": "Bearer test-only", "Cookie": "session=test-only"},
                    )
                    same_host = artifact_handler.redirect_request(
                        artifact_request, None, 302, "Found", {},
                        "https://api.github.com/repos/example/repo/zip-next",
                    )
                    self.assertIsNotNone(same_host)
                    cross_host = artifact_handler.redirect_request(
                        artifact_request, None, 302, "Found", {}, "https://blob.example/file",
                    )
                    self.assertIsNotNone(cross_host)
                    forwarded = {
                        key.casefold()
                        for collection in (cross_host.headers, cross_host.unredirected_hdrs)
                        for key in collection
                    }
                    self.assertTrue(
                        {"authorization", "cookie", "proxy-authorization", "cookie2"}.isdisjoint(forwarded)
                    )
                    self.assertIsNone(
                        artifact_handler.redirect_request(
                            artifact_request, None, 302, "Found", {}, "http://blob.example/file",
                        )
                    )
                else:
                    self.assertFalse(output.exists())
                return success, stdout.getvalue(), output.stat().st_mode & 0o777 if output.exists() else None

        self.assertTrue(run_case("same-source")[0])
        self.assertTrue(run_case("missing-metadata-attempt")[0])
        self.assertTrue(run_case("valid-schema2")[0])
        for invalid_case in (
            "wrong-run",
            "boolean-attempt",
            "wrong-metadata-attempt",
            "wrong-name",
            "wrong-digest",
            "wrong-size",
            "wrong-member",
            "oversized-member",
            "wrong-schema",
            "wrong-binding-digest",
            "wrong-binding-source",
        ):
            with self.subTest(case=invalid_case):
                self.assertFalse(run_case(invalid_case)[0])

    def test_live_user_report_preserves_required_source_binding_identity(self) -> None:
        workflow = (REPO_ROOT / ".github/workflows/platform-live-user-qa.yml").read_text(
            encoding="utf-8"
        )
        self.assertNotIn(
            'steps.authenticate_live_user_handoff.outputs.source_binding_sha256', workflow
        )
        self.assertIn('binding_digest="${SOURCE_BINDING_SHA256:-}"', workflow)

        sanitizer_step = workflow.split(
            "      - name: Sanitize live-user QA report\n", 1
        )[1].split("      - name: Remove production SSH material\n", 1)[0]
        sanitizer = textwrap.dedent(
            sanitizer_step.split("<<'PY'\n", 1)[1].split("\n          PY", 1)[0]
        )
        validator_step = workflow.split(
            "      - name: Reject incomplete live-user QA report\n", 1
        )[1].split("      - name: QA summary\n", 1)[0]
        validator = textwrap.dedent(
            validator_step.split("<<'PY'\n", 1)[1].split("\n          PY", 1)[0]
        )
        runner_sha = "a" * 40
        app_sha = "b" * 40
        binding_digest = "c" * 64
        marker_sha = "d" * 64
        counts = (
            "LIVE_BROWSER_COUNTS schema=1 run_status=passed logical_total=1 logical_pass=1 "
            "logical_fail=0 logical_expected_fail=0 logical_flaky=0 logical_skip=0 "
            "logical_interrupted=0 attempt_total=1 attempt_pass=1 attempt_fail=0 "
            "attempt_skip=0 attempt_interrupted=0 attempt_timedout=0 "
            f"source_sha={runner_sha} app_sha={app_sha} marker_sha256={marker_sha}\n"
        )
        child = (
            "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=none stdout_bytes=128 "
            "stderr_bytes=0 truncated=false child_exit=0\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = root / "raw.log"
            report = root / "report.json"
            raw.write_text(child + counts + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            valid = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(valid.returncode, 0, valid.stderr)
            self.assertEqual(
                json.loads(report.read_text(encoding="utf-8"))["source_binding_sha256"],
                binding_digest,
            )
            passed_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(passed_report["status"], "passed")
            self.assertEqual(passed_report["coverage_status"], "complete")
            self.assertEqual(passed_report["test_count"], 1)
            self.assertEqual(passed_report["logical_total"], 1)
            self.assertEqual(passed_report["logical_skip_count"], 0)
            accepted = subprocess.run(
                [sys.executable, "-c", validator, str(report), runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                accepted.returncode, 0,
                accepted.stderr + json.dumps(passed_report, sort_keys=True),
            )

            missing_binding = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, ""],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(missing_binding.returncode, 0)

            raw.write_text(
                child + counts.replace(f"app_sha={app_sha}", f"app_sha={runner_sha}")
                + "LIVE_USER_QA_SUCCESS\n",
                encoding="utf-8",
            )
            same_source = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, runner_sha, ""],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(same_source.returncode, 0, same_source.stderr)
            same_source_valid = subprocess.run(
                [sys.executable, "-c", validator, str(report), runner_sha, runner_sha, ""],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(same_source_valid.returncode, 0, same_source_valid.stderr)

            raw.write_text(child + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            marker_only = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(marker_only.returncode, 0, marker_only.stderr)
            marker_only_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(marker_only_report["success"])
            self.assertEqual(marker_only_report["coverage_status"], "unavailable")
            self.assertIsNone(marker_only_report["test_count"])
            rejected_marker_only = subprocess.run(
                [sys.executable, "-c", validator, str(report), runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertNotEqual(rejected_marker_only.returncode, 0)

            all_skipped = counts.replace("logical_pass=1", "logical_pass=0").replace(
                "logical_skip=0", "logical_skip=1"
            ).replace("attempt_pass=1", "attempt_pass=0").replace(
                "attempt_skip=0", "attempt_skip=1"
            )
            raw.write_text(child + all_skipped + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            skipped_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(skipped_run.returncode, 0, skipped_run.stderr)
            skipped_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(skipped_report["success"])
            self.assertEqual(skipped_report["status"], "failed")
            self.assertEqual(skipped_report["test_count"], 0)

            unexpected_skip = counts.replace("logical_total=1", "logical_total=2").replace(
                "logical_skip=0", "logical_skip=1"
            ).replace("attempt_total=1", "attempt_total=2").replace(
                "attempt_skip=0", "attempt_skip=1"
            )
            raw.write_text(child + unexpected_skip + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            skipped_case = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(skipped_case.returncode, 0, skipped_case.stderr)
            skipped_case_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(skipped_case_report["success"])
            self.assertEqual(skipped_case_report["test_count"], 1)
            self.assertEqual(skipped_case_report["logical_skip_count"], 1)
            self.assertEqual(skipped_case_report["status"], "failed")

            expected_failure = counts.replace("logical_pass=1", "logical_pass=0").replace(
                "logical_expected_fail=0", "logical_expected_fail=1"
            ).replace("attempt_pass=1", "attempt_pass=0").replace(
                "attempt_fail=0", "attempt_fail=1"
            )
            raw.write_text(child + expected_failure + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            expected_failure_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(expected_failure_run.returncode, 0, expected_failure_run.stderr)
            expected_failure_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(expected_failure_report["success"])
            self.assertEqual(expected_failure_report["logical_expected_fail_count"], 1)
            self.assertEqual(expected_failure_report["status"], "failed")

            raw.write_text(child + counts + counts + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            duplicate_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(duplicate_run.returncode, 0, duplicate_run.stderr)
            duplicate_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(duplicate_report["coverage_status"], "invalid")
            self.assertEqual(duplicate_report["status"], "error")

            stale = counts.replace(f"source_sha={runner_sha}", f"source_sha={'e' * 40}")
            raw.write_text(child + stale + "LIVE_USER_QA_SUCCESS\n", encoding="utf-8")
            stale_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "0", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(stale_run.returncode, 0, stale_run.stderr)
            stale_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(stale_report["coverage_status"], "invalid")
            self.assertFalse(stale_report["success"])

            raw.write_text("", encoding="utf-8")
            no_cause = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "2", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(no_cause.returncode, 0, no_cause.stderr)
            no_cause_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(no_cause_report["status"], "failed")
            self.assertEqual(
                no_cause_report["error_class_counts"],
                {"unclassified_child_or_dispatch_failure": 1},
            )
            self.assertEqual(no_cause_report["failure_origin"], "unclassified")

            failed_counts = (
                counts.replace("run_status=passed", "run_status=failed")
                .replace("logical_pass=1", "logical_pass=0")
                .replace("logical_fail=0", "logical_fail=1")
                .replace("attempt_pass=1", "attempt_pass=0")
                .replace("attempt_fail=0", "attempt_fail=1")
            )
            unavailable = (
                "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=failure_report_unavailable "
                "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0\n"
            )
            raw.write_text(unavailable + failed_counts, encoding="ascii")
            unavailable_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "1", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(unavailable_run.returncode, 0, unavailable_run.stderr)
            unavailable_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(unavailable_report["status"], "failed")
            self.assertFalse(unavailable_report["success"])
            self.assertEqual(unavailable_report["failure_origin"], "browser_child")
            self.assertEqual(unavailable_report["coverage_status"], "complete")
            self.assertEqual(unavailable_report["test_count"], 1)
            self.assertEqual(
                unavailable_report["error_class_counts"],
                {"browser_child_failure_report_unavailable": 1},
            )
            self.assertEqual(
                unavailable_report["child_diagnostic"]["kind"],
                "failure_report_unavailable",
            )
            self.assertNotIn("private", json.dumps(unavailable_report))
            unavailable_schema2 = (
                "LIVE_QA_CHILD_DIAGNOSTIC schema=2 kind=failure_report_unavailable "
                "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=0 "
                "failure_reason=identity_summary_unavailable failure_summary=none\n"
            )
            raw.write_text(unavailable_schema2 + failed_counts, encoding="ascii")
            unavailable_schema2_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "1", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(unavailable_schema2_run.returncode, 0, unavailable_schema2_run.stderr)
            unavailable_schema2_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(unavailable_schema2_report["status"], "error")
            self.assertIsNone(unavailable_schema2_report["child_diagnostic"])

            invalid_failure_unavailable = unavailable.replace(
                "kind=failure_report_unavailable", "kind=unclassified"
            )
            raw.write_text(
                invalid_failure_unavailable + failed_counts,
                encoding="ascii",
            )
            invalid_failure_unavailable_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "1", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(invalid_failure_unavailable_run.returncode, 0)
            invalid_failure_unavailable_report = json.loads(
                report.read_text(encoding="utf-8")
            )
            self.assertEqual(invalid_failure_unavailable_report["status"], "error")
            self.assertIsNone(invalid_failure_unavailable_report["child_diagnostic"])
            raw.write_text(unavailable, encoding="ascii")
            invalid_unavailable = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "2", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(invalid_unavailable.returncode, 0, invalid_unavailable.stderr)
            invalid_unavailable_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(invalid_unavailable_report["status"], "error")
            self.assertIsNone(invalid_unavailable_report["child_diagnostic"])

            for stage, checks in platform_workflow_remote_dispatch.LIVE_QA_DISPATCH_FAILURE_CHECKS.items():
                for check in checks:
                    marker = platform_workflow_remote_dispatch._live_qa_diagnostic_line(
                        kind="dispatch_failure",
                        stage=stage,
                        check=check,
                        child_exit=2,
                    )
                    raw.write_bytes(marker)
                    accepted_stage = subprocess.run(
                        [sys.executable, "-c", sanitizer, str(raw), str(report), "2", runner_sha, app_sha, binding_digest],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(accepted_stage.returncode, 0, accepted_stage.stderr)
                    stage_report = json.loads(report.read_text(encoding="utf-8"))
                    self.assertEqual(stage_report["status"], "failed")
                    self.assertEqual(stage_report["failure_origin"], "dispatcher")
                    self.assertEqual(stage_report["child_diagnostic"]["stage"], stage)
                    self.assertEqual(stage_report["child_diagnostic"]["check"], check)

            protocol_failure = platform_workflow_remote_dispatch._live_qa_diagnostic_line(
                kind="protocol_failure",
                stage="dispatch",
                check="child_protocol",
                child_exit=0,
            )
            self.assertTrue(
                platform_workflow_remote_dispatch._valid_live_qa_diagnostic(
                    protocol_failure, 2
                )
            )
            raw.write_bytes(protocol_failure)
            protocol_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "2", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(protocol_run.returncode, 0, protocol_run.stderr)
            protocol_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(protocol_report["status"], "failed")
            self.assertFalse(protocol_report["success"])
            self.assertEqual(protocol_report["failure_origin"], "dispatcher")
            self.assertEqual(protocol_report["child_diagnostic"]["kind"], "protocol_failure")
            for invalid_protocol, ssh_status in (
                (protocol_failure.replace(b"child_exit=0", b"child_exit=1"), 2),
                (protocol_failure, 1),
                (
                    protocol_failure.replace(b"check=child_protocol", b"check=child_spawn"),
                    2,
                ),
            ):
                raw.write_bytes(invalid_protocol)
                invalid_protocol_run = subprocess.run(
                    [sys.executable, "-c", sanitizer, str(raw), str(report), str(ssh_status), runner_sha, app_sha, binding_digest],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(invalid_protocol_run.returncode, 0, invalid_protocol_run.stderr)
                invalid_protocol_report = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(invalid_protocol_report["status"], "error")
                self.assertIsNone(invalid_protocol_report["child_diagnostic"])

            unclassified_marker = platform_workflow_remote_dispatch._live_qa_diagnostic_line(
                kind="unclassified",
                stdout_bytes=37,
                stderr_bytes=19,
                child_exit=7,
            )
            raw.write_bytes(unclassified_marker)
            unclassified_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "7", runner_sha, app_sha, binding_digest],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(unclassified_run.returncode, 0, unclassified_run.stderr)
            unclassified_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(unclassified_report["failure_origin"], "unclassified")
            self.assertEqual(unclassified_report["child_diagnostic"]["kind"], "unclassified")
            self.assertNotIn("private", json.dumps(unclassified_report))

            dispatch_failure = (
                "LIVE_QA_CHILD_DIAGNOSTIC schema=1 kind=dispatch_failure "
                "stage=trusted_generation check=generation_manifest "
                "stdout_bytes=0 stderr_bytes=0 truncated=false child_exit=1\n"
            )
            raw.write_text(dispatch_failure, encoding="ascii")
            dispatch_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "1", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(dispatch_run.returncode, 0, dispatch_run.stderr)
            dispatch_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(dispatch_report["status"], "failed")
            self.assertEqual(dispatch_report["failure_origin"], "dispatcher")
            self.assertEqual(dispatch_report["test_count"], None)
            self.assertIsNone(dispatch_report["browser_counts"])
            self.assertEqual(dispatch_report["error_class_counts"], {"live_user_dispatch_failure": 1})
            self.assertEqual(
                dispatch_report["child_diagnostic"]["stage"], "trusted_generation"
            )
            self.assertEqual(
                dispatch_report["child_diagnostic"]["check"], "generation_manifest"
            )

            for invalid_marker in (
                dispatch_failure.replace("stage=trusted_generation", "stage=untrusted"),
                dispatch_failure.replace("child_exit=1", "child_exit=2"),
            ):
                raw.write_text(invalid_marker, encoding="ascii")
                invalid_run = subprocess.run(
                    [sys.executable, "-c", sanitizer, str(raw), str(report), "1", runner_sha, app_sha, binding_digest],
                    check=False, capture_output=True, text=True,
                )
                self.assertEqual(invalid_run.returncode, 0, invalid_run.stderr)
                invalid_report = json.loads(report.read_text(encoding="utf-8"))
                self.assertEqual(invalid_report["status"], "error")
                self.assertEqual(invalid_report["failure_origin"], "unclassified")
                self.assertIsNone(invalid_report["child_diagnostic"])
                self.assertIsNone(invalid_report["test_count"])

            raw.write_text("", encoding="ascii")
            transport_run = subprocess.run(
                [sys.executable, "-c", sanitizer, str(raw), str(report), "255", runner_sha, app_sha, binding_digest],
                check=False, capture_output=True, text=True,
            )
            self.assertEqual(transport_run.returncode, 0, transport_run.stderr)
            transport_report = json.loads(report.read_text(encoding="utf-8"))
            self.assertEqual(
                transport_report["failure_origin"], "ssh_exit_255_unclassified"
            )
            self.assertEqual(
                transport_report["error_class_counts"],
                {"ssh_exit_255_unclassified": 1},
            )

    def test_all_wrappers_disable_xtrace_before_any_work(self) -> None:
        for wrapper in WRAPPERS:
            with self.subTest(wrapper=wrapper.name):
                lines = wrapper.read_text(encoding="utf-8").splitlines()
                self.assertEqual(lines[1], "set +x")
                self.assertNotIn("set -x", lines)

    def test_root_supervisors_never_source_runtime_or_production_env(self) -> None:
        for wrapper in SUPERVISORS:
            with self.subTest(wrapper=wrapper.name):
                source = wrapper.read_text(encoding="utf-8")
                # Reject shell source commands specifically.  Plain-language
                # comments and diagnostics may legitimately mention a source
                # checkout or source SHA.
                self.assertNotRegex(source, r"(?m)^\s*(?:source|\.)\s+")
                self.assertNotIn("platform_runtime_common", source)
                self.assertNotIn("platform_load_env_file", source)
                self.assertNotIn("${PYTHONPATH", source)
                self.assertRegex(
                    source,
                    r'(?m)^\s*TRUSTED_REPO_ROOT="/root/old_sparky"\s*$',
                )
                self.assertRegex(
                    source,
                    r'(?m)^\s*PLATFORM_ROOT="\$TRUSTED_(?:REPO|INSTALL)_ROOT/platform"\s*$',
                )
                self.assertRegex(
                    source,
                    r'(?m)^\s*TOOLS_DIR="\$PLATFORM_ROOT/tools"\s*$',
                )
                self.assertIn('SYSTEM_PYTHON="/usr/bin/python3.12"', source)
                self.assertIn("platform_safe_env_exec.py", source)

    def test_trusted_database_callers_use_manifest_pythonpath(self) -> None:
        for wrapper_name in (
            "platform_provision_live_csp_qa.sh",
            "platform_live_user_qa.sh",
        ):
            with self.subTest(wrapper=wrapper_name):
                source = (TOOLS_ROOT / wrapper_name).read_text(encoding="utf-8")
                self.assertIn('SAFE_PYTHONPATH="$PLATFORM_ROOT"', source)
                self.assertIn('SAFE_PYTHONPATH="$TRUSTED_INSTALL_ROOT"', source)
                self.assertIn('--pythonpath "$SAFE_PYTHONPATH"', source)
                self.assertNotIn('--pythonpath "$PLATFORM_ROOT"', source)

    def test_all_live_operations_enter_the_machine_lock_guard(self) -> None:
        for wrapper in SUPERVISORS:
            with self.subTest(wrapper=wrapper.name):
                source = wrapper.read_text(encoding="utf-8")
                self.assertIn("PLATFORM_LIVE_QA_LOCK_FD", source)
                self.assertIn("locked-exec", source)
                self.assertIn("assert-lock", source)
        for wrapper in BROWSER_WRAPPERS:
            with self.subTest(recovery_wrapper=wrapper.name):
                self.assertIn(
                    "recovery-locked-exec",
                    wrapper.read_text(encoding="utf-8"),
                )
        live_user = (TOOLS_ROOT / "platform_live_user_qa.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('"$1" == "recover-bundle"', live_user)
        self.assertIn('prepare-stale-bundle-cleanup-state', live_user)
        self.assertIn('recover_exact_state "$QA_STATE_DIR"', live_user)
        self.assertIn('trap stale_bundle_cleanup_exit EXIT', live_user)
        stale_mode = live_user[
            live_user.index('if (( $# == 1 )) && [[ "$1" == "recover-bundle" ]]; then\n  if'):
            live_user.index(
                '\nif (( $# == 2 )) && [[ "$1" == "recover-setup" ]]; then'
            )
        ]
        self.assertIn("--mode provision", stale_mode)
        self.assertNotIn("prepare-browser-gate", stale_mode)

        usage_start = live_user.index("usage() {")
        usage_end = live_user.index("\n}", usage_start) + len("\n}")
        parser_start = live_user.index('case "$#" in')
        parser_end = live_user.index("\nesac", parser_start) + len("\nesac")
        argv_probe = "\n".join(
            (
                "set -euo pipefail",
                live_user[usage_start:usage_end],
                live_user[parser_start:parser_end],
                'printf "ARGV_VALIDATION_REACHED_NEXT_GUARD\\n"',
            )
        )
        argv_cases = (
            ((), True),
            (("recover-bundle",), True),
            (("recover", "/tmp/live-user-qa.fixture"), True),
            (("recover-setup", "/tmp/.live-user-qa.setup-fixture"), True),
            (("recover",), False),
            (("recover-setup",), False),
            (("recover", "relative/path"), False),
            (("recover-setup", "relative/path"), False),
            (("unknown",), False),
            (("recover-bundle", "/tmp/inventory.json"), False),
            (("recover", "/tmp/live-user-qa.fixture", "extra"), False),
        )
        for argv, accepted in argv_cases:
            with self.subTest(argv=argv):
                result = subprocess.run(
                    [
                        "/usr/bin/bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        argv_probe,
                        "live-qa-argv-probe",
                        *argv,
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={"LANG": "C", "PATH": "/usr/bin:/bin"},
                    timeout=5,
                    check=False,
                )
                if accepted:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn(b"ARGV_VALIDATION_REACHED_NEXT_GUARD\n", result.stdout)
                else:
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertNotIn(b"ARGV_VALIDATION_REACHED_NEXT_GUARD", result.stdout)
                    self.assertIn(b"Usage:", result.stderr)

        recovery_start = live_user.index("recover_exact_state() {")
        recovery_end = live_user.index("\n}\n", recovery_start) + len("\n}\n")
        recovery_function = live_user[recovery_start:recovery_end]
        with tempfile.TemporaryDirectory(prefix="live-qa-recovery-retention-") as temporary:
            root = Path(temporary)
            stub = root / "guard-stub.sh"
            state = root / "live-user-qa.fixture"
            state.mkdir()
            (state / "inventory.json").write_text("synthetic inventory\n", encoding="ascii")
            removed_marker = root / "state-removed"
            stub.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  validate-recovery) printf 'liveqa-test-marker\\n' ;;\n"
                "  merge-browser-inventory|remove-browser-gate) exit 0 ;;\n"
                "  remove-root-state) : > \"$REMOVED_MARKER\" ;;\n"
                "  *) exit 2 ;;\n"
                "esac\n",
                encoding="ascii",
            )
            stub.chmod(0o700)
            shell_fixture = "\n".join(
                (
                    "set -Eeuo pipefail",
                    f"GUARD=({shlex.quote(str(stub))})",
                    f"PLATFORM_LIVE_CSP_QA_BUNDLE={shlex.quote(str(root / 'bundle.json'))}",
                    recovery_function,
                    "reconcile_and_cleanup() { return 31; }",
                    f"recover_exact_state {shlex.quote(str(state))}",
                )
            )
            result = subprocess.run(
                ["/usr/bin/bash", "--noprofile", "--norc", "-c", shell_fixture],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={"LANG": "C", "PATH": "/usr/bin:/bin", "REMOVED_MARKER": str(removed_marker)},
                timeout=5,
                check=False,
            )
            self.assertEqual(result.returncode, 31)
            self.assertTrue(state.is_dir())
            self.assertTrue((state / "inventory.json").is_file())
            self.assertFalse(removed_marker.exists())

        def shell_function(source: str, name: str) -> str:
            start = source.index(f"{name}() {{")
            end = source.index("\n}\n", start) + len("\n}\n")
            return source[start:end]

        with tempfile.TemporaryDirectory(prefix="live-qa-db-argv-") as temporary:
            root = Path(temporary)
            recorder = root / "system-python-recorder"
            recorder.write_text(
                "#!/bin/sh\n"
                "n=0\n"
                "if [ -f \"$CALL_INDEX\" ]; then n=$(cat \"$CALL_INDEX\"); fi\n"
                "n=$((n + 1))\n"
                "printf '%s' \"$n\" > \"$CALL_INDEX\"\n"
                "printf '%s\\n' \"$@\" > \"$CALL_PREFIX.$n\"\n",
                encoding="ascii",
            )
            recorder.chmod(0o700)
            tools = Path("/payload/platform/tools")
            python = Path("/opt/oldsparky/platform/shared/venv/bin/python")
            pythonpath = Path("/root/.oldsparky/liveqa/releases") / ("a" * 40)
            inventory = root / "inventory.json"
            shell_fixture = "\n".join(
                (
                    "set -euo pipefail",
                    f"SYSTEM_PYTHON={shlex.quote(str(recorder))}",
                    f"TOOLS_DIR={shlex.quote(str(tools))}",
                    f"SAFE_PYTHONPATH={shlex.quote(str(pythonpath))}",
                    f"QA_PYTHON={shlex.quote(str(python))}",
                    f"SOURCE_COMMIT={'b' * 40}",
                    f"LIVE_QA_RUNNER_SHA={'a' * 40}",
                    shell_function(live_user, "safe_database_python"),
                    shell_function(live_user, "reconcile_and_cleanup"),
                    "reconcile_and_cleanup liveqa-stale-marker "
                    + shlex.quote(str(inventory)),
                )
            )
            prefix = root / "argv"
            result = subprocess.run(
                ["/usr/bin/bash", "--noprofile", "--norc", "-c", shell_fixture],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={
                    "LANG": "C",
                    "PATH": "/usr/bin:/bin",
                    "CALL_INDEX": str(root / "call-index"),
                    "CALL_PREFIX": str(prefix),
                },
                timeout=5,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                (root / "argv.1").read_text(encoding="ascii").splitlines(),
                [
                    "-I",
                    "-B",
                    str(tools / "platform_safe_env_exec.py"),
                    "exec",
                    "--pythonpath",
                    str(pythonpath),
                    "--",
                    str(python),
                    str(tools / "platform_recover_live_user_qa.py"),
                    "--marker",
                    "liveqa-stale-marker",
                    "--inventory",
                    str(inventory),
                    "--confirm",
                    "recover-live-user-qa",
                ],
            )
            self.assertEqual(
                (root / "argv.2").read_text(encoding="ascii").splitlines(),
                [
                    "-I",
                    "-B",
                    str(tools / "platform_safe_env_exec.py"),
                    "exec",
                    "--pythonpath",
                    str(pythonpath),
                    "--",
                    str(python),
                    str(tools / "platform_cleanup_live_user_qa.py"),
                    "--marker",
                    "liveqa-stale-marker",
                    "--inventory",
                    str(inventory),
                    "--state-dir",
                    str(root),
                    "--runner-source-sha",
                    "a" * 40,
                    "--app-sha",
                    "b" * 40,
                    "--marker-sha256",
                    hashlib.sha256(b"liveqa-stale-marker").hexdigest(),
                    "--gate-id-sha256",
                    hashlib.sha256(root.name.encode("ascii")).hexdigest(),
                    "--confirm",
                    "cleanup-live-user-qa",
                ],
            )

        with tempfile.TemporaryDirectory(prefix="live-qa-stale-bundle-recovery-") as temporary:
            root = Path(temporary)
            stub = root / "guard-stub.sh"
            state = root / "live-user-qa.stale"
            state.mkdir()
            retained_message = f"Live QA recovery state retained at {state}"
            stub.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  preflight) exit \"${PRE_FAIL:-0}\" ;;\n"
                "  prepare-stale-bundle-cleanup-state) printf '%s\\n' \"$STATE_PATH\" ;;\n"
                "  validate-recovery) printf 'liveqa-stale-marker\\n' ;;\n"
                "  merge-browser-inventory|remove-browser-gate) exit 0 ;;\n"
                "  remove-root-state) : > \"$REMOVED_MARKER\" ;;\n"
                "  *) exit 2 ;;\n"
                "esac\n",
                encoding="ascii",
            )
            stub.chmod(0o700)
            shell_fixture = "\n".join(
                (
                    "set -Eeuo pipefail",
                    f"GUARD=({shlex.quote(str(stub))})",
                    "TRUSTED_MODE=1",
                    "PLATFORM_RELEASE_LOCK_SUPERVISED=1",
                    "PLATFORM_LIVE_QA_LOCK_FD=9",
                    "SOURCE_COMMIT=" + "'" + "a" * 40 + "'",
                    "PLATFORM_ROOT=/fixed/payload/platform",
                    f"PLATFORM_LIVE_CSP_QA_BUNDLE={shlex.quote(str(root / 'bundle.json'))}",
                    f"STATE_PATH={shlex.quote(str(state))}",
                    recovery_function,
                    "reconcile_and_cleanup() { return 31; }",
                    "set -- recover-bundle",
                    stale_mode,
                )
            )
            env = {
                "LANG": "C",
                "PATH": "/usr/bin:/bin",
                "STATE_PATH": str(state),
                "REMOVED_MARKER": str(root / "removed"),
            }
            failed_cleanup = subprocess.run(
                ["/usr/bin/bash", "--noprofile", "--norc", "-c", shell_fixture],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                timeout=5,
                check=False,
            )
            self.assertEqual(failed_cleanup.returncode, 31)
            self.assertIn(retained_message.encode("utf-8"), failed_cleanup.stderr)
            self.assertTrue(state.is_dir())
            self.assertFalse((root / "removed").exists())

            shutil.rmtree(state)
            refused_before_state = subprocess.run(
                ["/usr/bin/bash", "--noprofile", "--norc", "-c", shell_fixture],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env={**env, "PRE_FAIL": "22"},
                timeout=5,
                check=False,
            )
            self.assertEqual(refused_before_state.returncode, 22)
            self.assertNotIn(b"recovery state retained", refused_before_state.stderr)
            self.assertFalse(state.exists())
            self.assertFalse((root / "removed").exists())

    def test_browser_wrappers_use_the_fixed_nonroot_systemd_cgroup(self) -> None:
        for wrapper in BROWSER_WRAPPERS:
            with self.subTest(wrapper=wrapper.name):
                source = wrapper.read_text(encoding="utf-8")
                self.assertIn("/usr/bin/systemd-run", source)
                self.assertIn("--unit=oldsparky-liveqa-browser.service", source)
                self.assertIn('--uid="$LIVE_QA_UID"', source)
                self.assertIn('--gid="$LIVE_QA_GID"', source)
                self.assertIn("--property=KillMode=control-group", source)
                self.assertIn("--property=Restart=no", source)
                self.assertIn("--property=SendSIGKILL=yes", source)
                self.assertIn("CHROME_DEVEL_SANDBOX=", source)
                self.assertIn("/usr/bin/env -i", source)
                self.assertNotIn("/usr/bin/setpriv", source)
                self.assertNotIn("--no-sandbox", source)
                self.assertNotIn("--disable-setuid-sandbox", source)
        live_user = (TOOLS_ROOT / "platform_live_user_qa.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('LIVE_QA_RUNNER_SHA="${PLATFORM_LIVE_QA_RUNNER_SHA:-$SOURCE_COMMIT}"', live_user)
        self.assertIn('printf \'%s\' "$MARKER" | /usr/bin/sha256sum', live_user)
        self.assertIn('PLATFORM_LIVE_QA_TARGET_SHA="$SOURCE_COMMIT"', live_user)
        self.assertIn('PLATFORM_LIVE_QA_RUNNER_SHA="$LIVE_QA_RUNNER_SHA"', live_user)
        self.assertIn('PLATFORM_LIVE_QA_MARKER_SHA256="$LIVE_QA_MARKER_SHA256"', live_user)

    def test_public_browser_cleanup_reclaims_runner_ownership_before_removal(
        self,
    ) -> None:
        source = (TOOLS_ROOT / "platform_live_browser_qa.sh").read_text(
            encoding="utf-8"
        )
        self.assertGreaterEqual(source.count("remove-public-browser-gate"), 2)
        self.assertNotIn("remove-browser-gate", source)

    def test_secret_bearing_journey_refuses_auth_pages_and_turnstile(self) -> None:
        source = LIVE_USER_JOURNEY.read_text(encoding="utf-8")
        gate_helper = (
            REPO_ROOT
            / "platform/apps/platform_web/tests/support/live-user-browser-gate.ts"
        ).read_text(encoding="utf-8")
        self.assertIn("installLiveUserBrowserGate", source)
        self.assertIn('parsed.hostname === "challenges.cloudflare.com"', gate_helper)
        self.assertIn(
            '["/auth/login", "/auth/register", "/reset-password", "/verify-email"]',
            gate_helper,
        )
        self.assertIn("forbidden-auth-automation", gate_helper)

    def test_sandbox_assertion_uses_the_dedicated_systemd_cgroup(self) -> None:
        source = SANDBOX_ASSERTION.read_text(encoding="utf-8")
        self.assertIn(
            'const LIVE_QA_CGROUP = "/system.slice/oldsparky-liveqa-browser.service"',
            source,
        )
        self.assertIn("/proc/self/cgroup", source)
        self.assertIn("/cgroup.procs", source)
        self.assertIn('statusNumbers(status, "NSpid")', source)
        self.assertIn('statusNumber(status, "NoNewPrivs") === 1', source)
        self.assertIn('statusNumber(status, "Seccomp") === 2', source)
        self.assertIn('statusName(status).startsWith("chrome")', source)
        self.assertNotIn("isDescendantOf", source)

    def test_installer_checks_service_identity_collisions_and_rolls_back_partial_work(
        self,
    ) -> None:
        source = WRAPPERS[0].read_text(encoding="utf-8")
        for identity in (
            "oldsparky",
            "oldsparky-platform",
            "oldsparky-api",
            "oldsparky-web",
            "oldsparky-worker",
        ):
            self.assertIn(identity, source)
        self.assertIn("passwd_matches", source)
        self.assertIn("group_matches", source)
        self.assertIn("supplementary", source)
        self.assertIn("rollback_partial_identity", source)
        self.assertIn("--no-user-group", source)
        self.assertIn("/usr/bin/getent", source)
        self.assertIn(
            'if production_name in {"oldsparky-platform"}',
            source,
        )
        self.assertNotIn(
            'if production_name in {"oldsparky", "oldsparky-platform"}',
            source,
        )

    def test_installer_owns_a_narrow_revision_pinned_apparmor_profile(self) -> None:
        installer = WRAPPERS[0].read_text(encoding="utf-8")
        profile = APPARMOR_PROFILE.read_text(encoding="utf-8")
        self.assertIn("apparmor_parser -Q -T", installer)
        self.assertIn("apparmor_parser -r -T", installer)
        self.assertIn("/etc/apparmor.d/$APPARMOR_PROFILE_NAME", installer)
        self.assertIn(
            "/var/lib/oldsparky-liveqa/runtime-*/browsers/"
            "chromium-1228/chrome-linux64/chrome",
            profile,
        )
        self.assertIn(
            "/var/lib/oldsparky-liveqa/runtime-*/browsers/"
            "chromium_headless_shell-1228/chrome-headless-shell-linux64/"
            "chrome-headless-shell",
            profile,
        )
        self.assertEqual(profile.count("userns,"), 2)
        self.assertNotIn("network,", profile)
        self.assertNotIn("capability,", profile)
        self.assertNotIn("--no-sandbox", profile)

    @unittest.skipUnless(
        os.geteuid() == 0 and Path("/usr/bin/setpriv").is_file(),
        "root is needed to exercise the nonroot refusal boundary",
    )
    def test_every_wrapper_refuses_nonroot_before_privileged_work(self) -> None:
        nobody = pwd.getpwnam("nobody")
        arguments = {
            "platform_install_live_qa_user.sh": [],
            "platform_live_browser_qa.sh": ["public"],
            "platform_live_user_qa.sh": [],
            "platform_provision_live_csp_qa.sh": [],
            "platform_manual_live_auth_qa.sh": [],
        }
        with tempfile.TemporaryDirectory() as temporary:
            temporary_root = Path(temporary)
            os.chmod(temporary_root, 0o755)
            for wrapper in WRAPPERS:
                copied = temporary_root / wrapper.name
                shutil.copyfile(wrapper, copied)
                os.chmod(copied, 0o755)
                command = [
                    "/usr/bin/setpriv",
                    f"--reuid={nobody.pw_uid}",
                    f"--regid={nobody.pw_gid}",
                    "--clear-groups",
                    "/usr/bin/bash",
                    str(copied),
                    *arguments[wrapper.name],
                ]
                result = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={"LANG": "C", "PATH": "/usr/bin:/bin"},
                    check=False,
                    timeout=10,
                )
                with self.subTest(wrapper=wrapper.name):
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(b"root", result.stderr.lower())


    def test_retained_abort_resolves_runner_sha_from_exact_external_attempt(self) -> None:
        workflow_text = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-abort.yml"
        ).read_text(encoding="utf-8")
        step = workflow_text.split(
            "      - name: Resolve the selected external-load runner SHA from its exact attempt\n",
            1,
        )[1].split("      - name: Pin the exact helper bytes\n", 1)[0]
        run_block = step.split("        run: |\n", 1)[1]
        self.assertIn("id: revalidate_terminal_before_ssh", workflow_text)
        self.assertIn("id: revalidate_terminal_after_remote", workflow_text)
        self.assertIn("id: revalidate_terminal_after_normalization", workflow_text)
        self.assertIn("steps.revalidate_terminal_before_ssh.outcome == 'success'", workflow_text)
        self.assertIn("steps.revalidate_terminal_after_remote.outcome == 'success'", workflow_text)
        self.assertIn("steps.revalidate_terminal_after_normalization.outcome == 'success'", workflow_text)
        remote_step = workflow_text.split(
            "      - name: Abort the exact production load process tree\n", 1
        )[1].split("      - name: Revalidate exact failed load attempt immediately after remote abort\n", 1)[0]
        self.assertLess(
            remote_step.index("remote_status=$?"),
            remote_step.index('recheck_dir="$RUNNER_TEMP/retained-abort-terminal-immediate-post-ssh"'),
        )
        self.assertLess(
            remote_step.index('recheck_dir="$RUNNER_TEMP/retained-abort-terminal-immediate-post-ssh"'),
            remote_step.index("copy_if_present()"),
        )
        script = textwrap.dedent(
            run_block.split("<<'PY'\n", 1)[1].split("\n          PY\n", 1)[0]
        )
        expected_path = ".github/workflows/platform-production-external-load.yml"
        workflow = {"id": 71, "path": expected_path}
        actor = {"login": "operator", "id": 19}
        selected = {
            "id": 123456,
            "run_attempt": 2,
            "workflow_id": 71,
            "path": expected_path,
            "head_branch": "dev",
            "event": "workflow_dispatch",
            "head_sha": "a" * 40,
            "repository": {"full_name": "StrayForest/old_sparky"},
            "actor": actor,
            "status": "completed",
            "conclusion": "failure",
        }
        jobs = [{
            "id": 991,
            "run_id": 123456,
            "run_attempt": 2,
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "failure",
        }]

        def run_case(mutation: dict[str, object] | None = None,
                     workflow_mutation: dict[str, object] | None = None,
                     latest_mutation: dict[str, object] | None = None,
                     jobs_mutation: dict[str, object] | None = None) -> tuple[subprocess.CompletedProcess[str], str]:
            with tempfile.TemporaryDirectory(prefix="retained-abort-selected-load-") as temporary:
                root = Path(temporary)
                workflow_path = root / "workflow.json"
                attempt_path = root / "attempt.json"
                latest_path = root / "latest.json"
                jobs_path = root / "jobs.json"
                output_path = root / "github-output"
                workflow_path.write_text(
                    json.dumps({**workflow, **(workflow_mutation or {})}), encoding="utf-8"
                )
                attempt_path.write_text(
                    json.dumps({**selected, **(mutation or {})}), encoding="utf-8"
                )
                latest_path.write_text(
                    json.dumps({**selected, **(latest_mutation or {})}), encoding="utf-8"
                )
                jobs_payload = {"total_count": len(jobs), "jobs": jobs}
                if jobs_mutation:
                    jobs_payload.update(jobs_mutation)
                jobs_path.write_text(json.dumps(jobs_payload), encoding="utf-8")
                output_path.write_text("", encoding="ascii")
                completed = subprocess.run(
                    [sys.executable, "-", str(workflow_path), str(attempt_path),
                     str(latest_path), str(jobs_path), "123456", "2", "operator", str(output_path)],
                    input=script,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=5,
                )
                return completed, output_path.read_text(encoding="ascii")

        accepted, output = run_case()
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertIn(f"runner_sha={'a' * 40}\n", output)
        self.assertIn("terminal_recovery_enabled=true\n", output)
        for mutation, workflow_mutation in (
            ({"id": 123457}, None),
            ({"run_attempt": 1}, None),
            ({"workflow_id": 72}, None),
            ({"path": ".github/workflows/other.yml"}, None),
            ({"head_branch": "main"}, None),
            ({"event": "push"}, None),
            ({"repository": {"full_name": "Other/repo"}}, None),
            ({"head_sha": "A" * 40}, None),
            (None, {"path": ".github/workflows/other.yml"}),
        ):
            with self.subTest(mutation=mutation, workflow_mutation=workflow_mutation):
                self.assertNotEqual(run_case(mutation, workflow_mutation)[0].returncode, 0)
        for latest_mutation, jobs_mutation in (
            ({"run_attempt": 3}, None),
            ({"conclusion": "success"}, None),
            ({"actor": {"login": "other", "id": 19}}, None),
            (None, {"total_count": 2}),
            (None, {"jobs": [{**jobs[0], "status": "in_progress"}]}),
            (None, {"jobs": [{**jobs[0], "run_attempt": 1}]}),
            (None, {"jobs": [jobs[0], jobs[0]], "total_count": 2}),
        ):
            with self.subTest(latest_mutation=latest_mutation, jobs_mutation=jobs_mutation):
                self.assertNotEqual(
                    run_case(latest_mutation=latest_mutation, jobs_mutation=jobs_mutation)[0].returncode,
                    0,
                )
        oversized_jobs = [
            {**jobs[0], "id": jobs[0]["id"] + offset}
            for offset in range(101)
        ]
        self.assertNotEqual(
            run_case(jobs_mutation={"total_count": 101, "jobs": oversized_jobs})[0].returncode,
            0,
        )

        recheck_step = workflow_text.split(
            "      - name: Revalidate exact failed load attempt immediately before SSH\n",
            1,
        )[1].split("      - name: Abort the exact production load process tree\n", 1)[0]
        recheck_script = textwrap.dedent(
            recheck_step.split('cat > "$validator" <<\'PY\'\n', 1)[1]
            .split("\n          PY\n", 1)[0]
        )
        normalized_jobs = [{
            "id": 991,
            "run_id": 123456,
            "run_attempt": 2,
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "failure",
        }]
        projection = {
            "schema": 1,
            "repository": "StrayForest/old_sparky",
            "workflow_path": expected_path,
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "run_id": 123456,
            "run_attempt": 2,
            "workflow_id": 71,
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "a" * 40,
            "actor_id": actor["id"],
            "jobs": normalized_jobs,
        }
        projection_sha = hashlib.sha256(
            json.dumps(projection, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":"), allow_nan=False).encode("ascii")
        ).hexdigest()

        def run_recheck(latest_row: dict[str, object] | None = None,
                        attempt_row: dict[str, object] | None = None,
                        job_rows: list[dict[str, object]] | None = None,
                        total_count: int = 1) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory(prefix="retained-abort-recheck-") as temporary:
                root = Path(temporary)
                paths = [root / name for name in ("latest.json", "attempt.json", "jobs.json")]
                documents = [
                    latest_row or selected,
                    attempt_row or selected,
                    {"total_count": total_count, "jobs": normalized_jobs if job_rows is None else job_rows},
                ]
                for path, document in zip(paths, documents, strict=True):
                    path.write_text(json.dumps(document), encoding="utf-8")
                return subprocess.run(
                    [sys.executable, "-", *(str(path) for path in paths), "123456", "2",
                     "a" * 40, "operator", "71", "1", "1", projection_sha],
                    input=recheck_script,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=5,
                )

        self.assertEqual(run_recheck().returncode, 0)
        for latest_row, attempt_row, job_rows, total_count in (
            ({**selected, "run_attempt": 3}, None, None, 1),
            ({**selected, "conclusion": "success"}, None, None, 1),
            (None, {**selected, "repository": {"full_name": "Other/repo"}}, None, 1),
            ({**selected, "actor": {"login": "other", "id": 19}}, None, None, 1),
            (None, None, [{**normalized_jobs[0], "status": "in_progress"}], 1),
            (None, None, None, 2),
        ):
            with self.subTest(latest_row=latest_row, attempt_row=attempt_row, total_count=total_count):
                self.assertNotEqual(
                    run_recheck(latest_row, attempt_row, job_rows, total_count).returncode,
                    0,
                )

    def test_retained_abort_normalizer_accepts_only_bound_cpu_abort_proof(self) -> None:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-retained-load-abort.yml"
        ).read_text(encoding="utf-8")
        marker = '/usr/bin/python3 - "$artifact_dir/canonical.log" "$artifact_dir/abort-only.json"'
        start = workflow.index(marker)
        heredoc = workflow.index("<<'PY'\n", start) + len("<<'PY'\n")
        end = workflow.index("\n          PY", heredoc)
        script = textwrap.dedent(workflow[heredoc:end])
        run_id, attempt, target_sha = "39178530966", "1", "a" * 40
        runner_sha = target_sha
        proof = {
            "schema": 1,
            "status": "safe_for_exact_fixture_cleanup",
            "fixture_kind": "cpu_diagnostic_only_v1",
            "external_run_id": run_id,
            "external_run_attempt": attempt,
            "source_sha": target_sha,
            "app_target_sha": target_sha,
            "input_handoff_sha256": "b" * 64,
            "fixture_manifest_sha256": "c" * 64,
            "remote_stage": "supervisor_terminated",
            "supervisor_selector": "fixed_script_paths_run_root_and_run_id",
            "supervisor_roots_before": 1,
            "supervisor_tree_before": 7,
            "supervisor_roots_after": 0,
            "supervisor_descendants_after": 0,
            "proc_read_errors": 0,
            "supervisor_exit_code": 0,
            "shared_lock_clear": True,
            "namespace_closed": False,
            "recovery_workflow_sha": "d" * 40,
            "recovery_helper_sha256": "e" * 64,
        }
        controller = {
            "schema": 1,
            "repository": "StrayForest/old_sparky",
            "workflow_path": ".github/workflows/platform-production-external-load.yml",
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "run_id": run_id,
            "run_attempt": attempt,
            "workflow_id": 71,
            "status": "completed",
            "conclusion": "failure",
            "head_sha": runner_sha,
            "actor_matches_abort_dispatch": True,
            "jobs_complete": True,
            "job_count": 2,
            "failure_job_count": 1,
            "projection_sha256": "f" * 64,
        }

        def execute(
            canonical: object,
            abort_proof: object | None,
            *,
            selected_attempt: str = attempt,
            selected_runner_sha: str = runner_sha,
            remote_step: str = "success",
            remote_status: str = "0",
            ssh_cleanup: str = "success",
            stage_cleanup: str = "success",
            terminal_enabled: bool = False,
        ):
            with tempfile.TemporaryDirectory() as directory:
                canonical_path = Path(directory) / "canonical.log"
                proof_path = Path(directory) / "abort-only.json"
                canonical_path.write_text(json.dumps(canonical), encoding="utf-8")
                if abort_proof is not None:
                    if isinstance(abort_proof, bytes):
                        proof_path.write_bytes(abort_proof)
                    else:
                        proof_path.write_bytes(
                            json.dumps(
                                abort_proof, ensure_ascii=True, sort_keys=True,
                                separators=(",", ":"),
                            ).encode("ascii") + b"\n"
                        )
                return subprocess.run(
                    [sys.executable, "-", str(canonical_path), str(proof_path), run_id,
                     selected_attempt, target_sha, selected_runner_sha],
                    input=script,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env={
                        **os.environ,
                        "ABORT_REMOTE_STEP": remote_step,
                        "ABORT_REMOTE_STATUS": remote_status,
                        "ABORT_STAGE_CLEANUP_STEP": stage_cleanup,
                        "ABORT_SSH_CLEANUP_STEP": ssh_cleanup,
                        "RECOVERY_WORKFLOW_SHA": "d" * 40,
                        "RECOVERY_HELPER_SHA256": "e" * 64,
                        "LOAD_TERMINAL_RECOVERY_ENABLED": "true" if terminal_enabled else "false",
                        "LOAD_TERMINAL_RUN_WORKFLOW_ID": "71",
                        "LOAD_TERMINAL_RUN_JOB_COUNT": "2",
                        "LOAD_TERMINAL_RUN_FAILURE_JOB_COUNT": "1",
                        "LOAD_TERMINAL_RUN_PROJECTION_SHA256": "f" * 64,
                    },
                    check=False,
                    timeout=5,
                )

        unavailable = {"schema": 1, "status": "unavailable", "truncated": False}
        passed = {"schema": 1, "status": "passed", "truncated": False}
        for fixture_kind in (
            "cpu_diagnostic_only_v1",
            "ssr_capacity_diagnostic_v1",
            "ssr_html_capacity_diagnostic_v1",
            "ssr_html_capacity_composite_diagnostic_v1",
        ):
            with self.subTest(fixture_kind=fixture_kind):
                self.assertEqual(
                    execute(unavailable, {**proof, "fixture_kind": fixture_kind}).returncode,
                    0,
                )
        self.assertNotEqual(
            execute(unavailable, {**proof, "fixture_kind": "external_load"}).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, {**proof, "fixture_kind": []}).returncode,
            0,
        )
        self.assertNotEqual(execute(passed, {"schema": 1, "status": "not_applicable"}).returncode, 0)
        self.assertNotEqual(
            execute({"schema": 1, "status": "failed", "truncated": False},
                    {"schema": 1, "status": "not_applicable"}).returncode,
            0,
        )
        self.assertNotEqual(execute(unavailable, None).returncode, 0)
        for canonical_status in ("passed", "failed", "unknown"):
            with self.subTest(canonical_status=canonical_status):
                canonical = {"schema": 1, "status": canonical_status, "truncated": False}
                self.assertNotEqual(execute(canonical, None).returncode, 0)
                self.assertEqual(execute(canonical, proof).returncode, 0)
        self.assertNotEqual(execute(unavailable, proof, selected_attempt="2").returncode, 0)
        split_runner_sha = "f" * 40
        split_proof = {**proof, "source_sha": split_runner_sha}
        self.assertEqual(
            execute(unavailable, split_proof, selected_runner_sha=split_runner_sha).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, split_proof, selected_runner_sha="e" * 40).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, {**split_proof, "app_target_sha": "c" * 40},
                    selected_runner_sha=split_runner_sha).returncode,
            0,
        )
        self.assertNotEqual(execute(unavailable, proof, remote_status="1").returncode, 0)
        self.assertNotEqual(execute(unavailable, proof, ssh_cleanup="failure").returncode, 0)
        self.assertNotEqual(execute(unavailable, proof, stage_cleanup="failure").returncode, 0)
        already_absent = {
            **proof,
            "remote_stage": "supervisor_already_absent",
            "supervisor_roots_before": 0,
            "supervisor_tree_before": 0,
        }
        self.assertEqual(execute(unavailable, already_absent).returncode, 0)
        composite_already_absent = {
            **already_absent,
            "fixture_kind": "ssr_html_capacity_composite_diagnostic_v1",
        }
        self.assertEqual(
            execute(unavailable, composite_already_absent).returncode, 0
        )
        self.assertNotEqual(
            execute(unavailable, {**already_absent, "supervisor_tree_before": 1}).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, {**proof, "recovery_workflow_sha": "f" * 40}).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, {**proof, "recovery_helper_sha256": "f" * 64}).returncode,
            0,
        )
        self.assertNotEqual(
            execute(unavailable, {**proof, "namespace_closed": True}).returncode, 0
        )
        self.assertNotEqual(execute(unavailable, 7).returncode, 0)
        malformed = {**proof, "supervisor_exit_code": True}
        self.assertNotEqual(execute(unavailable, malformed).returncode, 0)
        for field in (
            "supervisor_roots_after", "supervisor_descendants_after", "proc_read_errors"
        ):
            malformed_zero = {**proof, field: False}
            with self.subTest(field=field):
                self.assertNotEqual(execute(unavailable, malformed_zero).returncode, 0)
        duplicate_key_proof = (
            b'{"schema":1,"status":"safe_for_exact_fixture_cleanup",'
            b'"status":"safe_for_exact_fixture_cleanup"}\n'
        )
        self.assertNotEqual(execute(unavailable, duplicate_key_proof).returncode, 0)
        oversized_proof = b" " * 4097
        self.assertNotEqual(execute(unavailable, oversized_proof).returncode, 0)

        missing_exit = {
            **proof,
            "schema": 2,
            "remote_stage": "run_owned_process_tree_already_absent_without_exit_record",
            "run_owned_process_selector": "fixed_script_paths_run_root_and_run_id",
            "run_owned_roots_before": 0,
            "run_owned_processes_before": 0,
            "run_owned_roots_after": 0,
            "run_owned_processes_after": 0,
            "run_owned_roots_after_scan_1": 0,
            "run_owned_processes_after_scan_1": 0,
            "run_owned_roots_after_scan_2": 0,
            "run_owned_processes_after_scan_2": 0,
            "post_abort_scan_count": 2,
            "post_scan_separation_ms": 100,
            "supervisor_exit_record_present": False,
            "supervisor_exit_code": None,
            "termination_signals": [],
            "release_lock_held": True,
            "retained_lock_held": True,
            "recovery_lock_order": ["release", "retained"],
            "recovery_locks_held_through_scans_and_revalidation": True,
            "binding_revalidated": True,
            "active_release_sha": target_sha,
            "terminal_controller": controller,
        }
        for legacy_only_field in (
            "supervisor_selector", "supervisor_roots_before", "supervisor_tree_before",
            "supervisor_roots_after", "supervisor_descendants_after",
        ):
            missing_exit.pop(legacy_only_field)
        self.assertNotEqual(execute(unavailable, missing_exit).returncode, 0)
        valid_absent = execute(unavailable, missing_exit, terminal_enabled=True)
        for kind in ("tournament_lifecycle_10k_v1", "external_load"):
            for variant in (proof, missing_exit):
                bound = {**variant, "fixture_kind": kind, "terminal_controller": controller}
                receipt = execute(unavailable, bound, terminal_enabled=True)
                self.assertEqual(receipt.returncode, 0, receipt.stderr)
                self.assertNotEqual(execute(unavailable, bound).returncode, 0)
                del bound["terminal_controller"]
                self.assertNotEqual(execute(unavailable, bound, terminal_enabled=True).returncode, 0)
                bound["terminal_controller"] = {**controller, "actor_matches_abort_dispatch": False}
                self.assertNotEqual(execute(unavailable, bound, terminal_enabled=True).returncode, 0)
        self.assertEqual(
            valid_absent.returncode,
            0,
            valid_absent.stderr,
        )
        stopped_without_exit = {
            **missing_exit,
            "remote_stage": "run_owned_process_tree_stopped_without_exit_record",
            "run_owned_roots_before": 1,
            "run_owned_processes_before": 7,
            "termination_signals": ["SIGTERM"],
        }
        self.assertEqual(
            execute(unavailable, stopped_without_exit, terminal_enabled=True).returncode,
            0,
        )
        invalid_controller_proofs = (
            {**missing_exit, "remote_stage": "supervisor_reaped_without_exit_record"},
            {**missing_exit, "external_run_attempt": "2"},
            {**missing_exit, "source_sha": "f" * 40},
            {**missing_exit, "app_target_sha": "f" * 40},
            {**missing_exit, "supervisor_exit_record_present": True},
            {**missing_exit, "supervisor_exit_code": 0},
            {**missing_exit, "namespace_closed": True},
            {**missing_exit, "post_abort_scan_count": True},
            {**missing_exit, "post_scan_separation_ms": 99},
            {**missing_exit, "post_scan_separation_ms": 5001},
            {**missing_exit, "run_owned_roots_after_scan_2": 1},
            {**missing_exit, "release_lock_held": False},
            {**missing_exit, "recovery_lock_order": ["retained", "release"]},
            {**missing_exit, "recovery_locks_held_through_scans_and_revalidation": False},
            {**missing_exit, "terminal_controller": {**controller, "conclusion": "success"}},
            {**missing_exit, "terminal_controller": {**controller, "actor_matches_abort_dispatch": False}},
            {**missing_exit, "terminal_controller": {**controller, "jobs_complete": False}},
            {**missing_exit, "terminal_controller": {**controller, "run_attempt": "2"}},
            {**missing_exit, "terminal_controller": {**controller, "projection_sha256": "0" * 64}},
        )
        for invalid in invalid_controller_proofs:
            with self.subTest(invalid=invalid):
                self.assertNotEqual(
                    execute(unavailable, invalid, terminal_enabled=True).returncode,
                    0,
                )


if __name__ == "__main__":
    unittest.main()
