from __future__ import annotations

import ast
import base64
import gzip
import os
import json
import hashlib
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import sys
import socket
import struct
import tempfile
import stat
import threading
import textwrap
import signal
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from concurrent.futures import Future, ThreadPoolExecutor
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from python_packages.platform_infra.cpu_profile import ReadyVoteCpuProfiler
from tools import platform_cpu_diagnostic_pair as cpu_pair
from tools import platform_external_load as external_load
from tools import platform_ssr_capacity_control as capacity_control
from tools import platform_ssr_capacity_diagnostic as capacity_diagnostic
from tools import platform_workflow_remote_dispatch as remote_dispatch
from python_packages.platform_infra.performance_diagnostic import (
    ApiCpuDiagnostic,
    DiagnosticPlan,
    authorize_html_request_perf_capture,
    parse_plan_payload,
)
from tools import platform_cpu_diagnostic_plan as diagnostic_plan_tool
from tools.platform_cpu_diagnostic_plan import (
    PlanError,
    _read_request,
    _validate_windows,
)
from tests.platform_async_case import PlatformIsolatedAsyncioTestCase


def _diagnostic_payload(*, service: str = "api") -> dict[str, object]:
    return {
        "schema": 1,
        "run_id": "a" * 32,
        "source_sha": "b" * 40,
        "release_slug": "release-bbbbbbbbbbbb",
        "workload": "authenticated_workspace_read_pair_v1",
        "off_start_ms": 1_000,
        "off_end_ms": 21_000,
        "on_start_ms": 26_000,
        "on_end_ms": 46_000,
        "expires_at_ms": 46_000,
        "targets": [{
            "service": service,
            "pid": os.getpid(),
            "start_ticks": 123,
            "invocation_id": "c" * 32,
        }],
    }


def _canonical_payload(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _profile_rejections(capture_reason: str = "complete") -> dict[str, object]:
    return {
        "capture_reason": capture_reason,
        "service_counts": {
            service: {reason: 0 for reason in diagnostic_plan_tool.PROFILE_REJECTION_CODES}
            for service in ("api", "web", "unattributed")
        },
    }


class ReadyVoteCpuProfilerTests(PlatformIsolatedAsyncioTestCase):
    def test_cpu_parent_preserves_post_prepare_failure_projection(self) -> None:
        cases = (
            ("post_prepare_binding", "post_prepare_pair_error", None),
            ("post_prepare_ssh_hide", "post_prepare_pair_error", None),
            ("post_prepare_ssh_receipt", "post_prepare_value_error", None),
            ("post_prepare_worker_payload", "post_prepare_value_error", None),
            ("post_prepare_supervisor", "post_prepare_external_load_error", None),
            ("post_prepare_merge", "post_prepare_os_error", None),
            ("post_prepare_worker_report_read", "post_prepare_worker_report_unavailable", "unavailable"),
            ("post_prepare_worker_report_read", "post_prepare_worker_report_symlink", "symlink"),
            ("post_prepare_worker_report_read", "post_prepare_worker_report_metadata_rejected", "metadata_rejected"),
            ("post_prepare_worker_report_read", "post_prepare_worker_report_changed_during_read", "changed_during_read"),
        )
        original_dumps = cpu_pair.json.dumps

        for failure_stage, expected_failure_code, read_reason in cases:
            with self.subTest(failure_stage=failure_stage, failure_code=expected_failure_code), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                os.chmod(root, 0o700)
                manifest_path = root / "manifest.json"
                manifest_path.write_bytes(b"fixture manifest bytes\n")
                os.chmod(manifest_path, 0o600)
                handoff_path = root / "handoff.json"
                handoff_path.write_text(json.dumps({
                    "schema": 1, "confirmation": "RUN-PRODUCTION-CPU-DIAGNOSTIC",
                    "target_sha": "a" * 40, "control_email": "operator@example.test",
                    "setup_concurrency": "8", "run_id": "123", "profile": "external-vote",
                    "tournament_count": "1", "users_per_tournament": "14",
                    "timeout_diagnostics": "false", "fixture_kind": "cpu_diagnostic_only_v1",
                }, sort_keys=True, separators=(",", ":")), encoding="ascii")
                os.chmod(handoff_path, 0o600)
                ssh_dir = root / "external-ssh"
                ssh_dir.mkdir(mode=0o700)
                for name, content in (("config", b"ssh config"), ("id_ed25519", b"private key"),
                                      ("known_hosts", b"host key")):
                    path = ssh_dir / name
                    path.write_bytes(content)
                    os.chmod(path, 0o600)
                report_path = root / "report.json"
                manifest = {
                    "runner_sha": "a" * 40, "app_target_sha": "a" * 40,
                    "source_binding": None, "source_binding_sha256": None,
                    "origin": "https://old-sparky.com", "session_cookie_name": "session",
                    "csrf_cookie_name": "csrf",
                    "tournaments": [{"slug": "cpu-fixture", "user_count": 14}],
                }
                users = [SimpleNamespace(
                    tournament_slug="cpu-fixture", session_token=f"s{index:031d}",
                    csrf_token=f"c{index:042d}.{'a' * 64}",
                ) for index in range(14)]

                def fake_plan(_args, _host, _user, _config, _key, payload, lifecycle, **_kwargs):
                    lifecycle.update({
                        "closed": True, "mux_off_enforced": True, "last_command_returned": True,
                    })
                    if payload["operation"] == "prepare":
                        lifecycle["plan_prepare_status"] = "prepared"
                        lifecycle["plan_prepare_refusal_class"] = "none"
                        lifecycle["prepare_transport"] = {
                            "stage": "complete", "return_code": 0,
                            "stdout_shape": "prepared_marker", "child_state": "reaped",
                        }
                        release = None if failure_stage == "post_prepare_binding" else "release-aaaaaaaaaaaa"
                        return True, release, None
                    lifecycle["plan_cleanup_status"] = "complete"
                    lifecycle["plan_cleanup_refusal_class"] = "none"
                    lifecycle["cleanup_transport"] = {
                        "stage": "complete", "return_code": 0,
                        "stdout_shape": "complete_marker", "child_state": "reaped",
                    }
                    return True, None, None

                argv = [
                    "parent", "--manifest", str(manifest_path), "--input-handoff", str(handoff_path),
                    "--report", str(report_path), "--source-sha", "a" * 40,
                    "--app-target-sha", "a" * 40, "--external-run-id", "123",
                    "--external-run-attempt", "1", "--fixture-kind", "cpu_diagnostic_only_v1",
                    "--ssh-config", str(ssh_dir / "config"), "--ssh-key", str(ssh_dir / "id_ed25519"),
                ]
                real_hide = cpu_pair._hide_ssh_material
                real_validate = cpu_pair._validate_ssh_lifecycle_receipt

                def failing_hide(*args, **kwargs):
                    real_hide(*args, **kwargs)
                    raise cpu_pair.PairError("private sentinel https://secret.invalid")

                def receipt_validation(*args, **kwargs):
                    if failure_stage == "post_prepare_ssh_receipt" and not receipt_validation.failed:
                        receipt_validation.failed = True
                        raise ValueError("private sentinel https://secret.invalid")
                    return real_validate(*args, **kwargs)

                receipt_validation.failed = False

                def failing_dumps(value, *args, **kwargs):
                    if failure_stage == "post_prepare_worker_payload" and isinstance(value, dict) \
                            and value.get("workload") == cpu_pair.WORKLOAD \
                            and "actor_payload" in value:
                        raise ValueError("private sentinel https://secret.invalid")
                    return original_dumps(value, *args, **kwargs)

                def inject_merge_failure(*_args, **_kwargs):
                    if failure_stage == "post_prepare_merge":
                        raise OSError("private sentinel https://secret.invalid")
                    return None

                def successful_closed_supervisor(**kwargs):
                    worker_report = Path(kwargs["worker_report_path"])
                    if failure_stage == "post_prepare_worker_report_read":
                        if read_reason == "unavailable":
                            pass
                        elif read_reason == "symlink":
                            target = worker_report.with_name("worker-target.json")
                            target.write_bytes(b"{}\n")
                            os.chmod(target, 0o600)
                            worker_report.symlink_to(target)
                        elif read_reason == "metadata_rejected":
                            worker_report.write_bytes(b"{}\n")
                            os.chmod(worker_report, 0o644)
                        else:
                            worker_report.write_bytes(b"{}\n")
                            os.chmod(worker_report, 0o600)
                    else:
                        # Merge faults are downstream of a valid readable child report.
                        worker_report.write_bytes(b"{}\n")
                        os.chmod(worker_report, 0o600)
                    return SimpleNamespace(namespace_closed=True, reason="none", returncode=0)

                original_os_read = os.read
                worker_report_path = report_path.with_name(report_path.name + ".worker")
                worker_report_changed = False

                def mutate_worker_report_during_read(fd, count):
                    nonlocal worker_report_changed
                    data = original_os_read(fd, count)
                    if data and not worker_report_changed:
                        fd_stat = os.fstat(fd)
                        try:
                            path_stat = worker_report_path.lstat()
                        except OSError:
                            return data
                        if (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino):
                            worker_report_changed = True
                            worker_report_path.write_bytes(b"changed during read\n")
                    return data

                patches = [
                    patch.object(cpu_pair.external_load, "load_manifest_bytes", return_value=(manifest, users)),
                    patch.object(cpu_pair, "_ssh_plan", side_effect=fake_plan),
                    patch.object(cpu_pair, "_wait_past"),
                    patch.object(cpu_pair, "_validate_ssh_lifecycle_receipt", side_effect=receipt_validation),
                    patch.object(cpu_pair, "_merge_supervisor_report", side_effect=inject_merge_failure),
                    patch.dict(os.environ, {"PROD_SSH_HOST": "example.test", "PROD_SSH_USER": "deploy"}),
                ]
                if failure_stage == "post_prepare_ssh_hide":
                    patches.append(patch.object(cpu_pair, "_hide_ssh_material", side_effect=failing_hide))
                if failure_stage == "post_prepare_worker_payload":
                    patches.append(patch.object(cpu_pair.json, "dumps", side_effect=failing_dumps))
                if failure_stage == "post_prepare_supervisor":
                    patches.append(patch.object(
                        cpu_pair.load_runtime, "run_supervised",
                        side_effect=cpu_pair.external_load.ExternalLoadError("private sentinel https://secret.invalid"),
                    ))
                if failure_stage in {"post_prepare_merge", "post_prepare_worker_report_read"}:
                    patches.append(patch.object(
                        cpu_pair.load_runtime, "run_supervised",
                        side_effect=successful_closed_supervisor,
                    ))
                if read_reason == "changed_during_read":
                    patches.append(patch.object(os, "read", side_effect=mutate_worker_report_during_read))

                stdout, stderr = io.StringIO(), io.StringIO()
                with ExitStack() as stack:
                    for item in patches:
                        stack.enter_context(item)
                    stack.enter_context(redirect_stdout(stdout))
                    stack.enter_context(redirect_stderr(stderr))
                    self.assertEqual(cpu_pair.main(argv), 2)

                raw_report = report_path.read_text(encoding="ascii")
                public = json.loads(raw_report)
                self.assertEqual(public["failure_stage"], failure_stage)
                self.assertEqual(public["failure_code"], expected_failure_code)
                self.assertEqual(public["plan_cleanup_status"], "complete")
                if failure_stage in {"post_prepare_merge", "post_prepare_worker_report_read"}:
                    self.assertTrue(public["namespace_closed"])
                    self.assertEqual(public["worker_exit_code"], 0)
                    self.assertEqual(public["supervisor_reason"], "none")
                else:
                    self.assertFalse(public["namespace_closed"])
                if failure_stage == "post_prepare_worker_report_read":
                    self.assertIsNone(public["result"])
                    self.assertEqual(public["failure_stage"], "post_prepare_worker_report_read")
                self.assertFalse(public["capacity_slo_credit"])
                self.assertFalse(public["diagnostic_credit"])
                self.assertNotIn("private sentinel", raw_report + stdout.getvalue() + stderr.getvalue())
                self.assertNotIn("secret.invalid", raw_report + stdout.getvalue() + stderr.getvalue())

    def test_cpu_worker_entrypoint_starts_in_cleared_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            config_path = root / "worker-config.json"
            report_path = root / "worker-report.json"
            raw_payload = b'{"external_run_attempt":"1"}\n'
            source_sha = "a" * 40
            config_path.write_text(json.dumps({
                "worker_report_path": str(report_path),
                "pair_payload_sha256": hashlib.sha256(raw_payload).hexdigest(),
                "binding": {
                    "source_git_sha": source_sha,
                    "app_target_sha": "b" * 40,
                    "source_binding": None,
                    "source_binding_sha256": None,
                    "external_run_id": "123",
                },
            }, sort_keys=True, separators=(",", ":")), encoding="ascii")
            os.chmod(config_path, 0o600)
            completed = subprocess.run(
                [sys.executable, str(Path(cpu_pair.__file__).resolve()), "worker-entry"],
                input=raw_payload,
                capture_output=True,
                check=False,
                env={
                    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                    "LANG": "C.UTF-8",
                    "LC_ALL": "C.UTF-8",
                    "TZ": "UTC",
                    "SOURCE_GIT_SHA": source_sha,
                    "PLATFORM_LOAD_WORKER_CONFIG": str(config_path),
                    "PYTHONUNBUFFERED": "1",
                },
            )
            self.assertEqual(completed.returncode, 1, completed.stderr)
            report = json.loads(report_path.read_text(encoding="ascii"))
            self.assertTrue(report["report_complete"])
            self.assertFalse(report["namespace_closed"])
            self.assertFalse(report["passed"])
            self.assertEqual(report["worker_failure"]["stage"], "worker_callback")
            # The isolated runtime intentionally classifies unregistered
            # application exception types as the closed fallback `other`.
            self.assertEqual(report["worker_failure"]["exception_class"], "other")
            self.assertNotIn("worker_failure", completed.stdout.decode("ascii", errors="replace"))
            self.assertNotIn("worker_failure", completed.stderr.decode("ascii", errors="replace"))

    def test_cpu_pair_worker_entry_uses_supervised_namespace_before_rejecting_payload(self) -> None:
        """Exercise the production namespace/ACK path without fixture or HTTP work."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_sha = "a" * 40
            payload = b'{"external_run_attempt":"1"}\n'
            result = cpu_pair.load_runtime.run_supervised(
                worker_command=(
                    sys.executable,
                    str(Path(cpu_pair.__file__).resolve()),
                    "worker-entry",
                ),
                report_path=root / "final.json",
                worker_report_path=root / "child.json",
                max_duration_seconds=10,
                max_runner_minutes=1,
                worker_config={
                    "binding": {
                        "source_git_sha": source_sha,
                        "app_target_sha": source_sha,
                        "source_binding": None,
                        "source_binding_sha256": None,
                        "external_run_id": "1",
                    },
                    "pair_payload_sha256": hashlib.sha256(payload).hexdigest(),
                },
                worker_stdin_payload=payload,
                worker_stdin_payload_max_bytes=32 * 1024,
                clear_worker_environment=True,
                env={"SOURCE_GIT_SHA": source_sha},
            )

            self.assertEqual(
                result.reason,
                "none",
                "the supported hosted runner must complete the real namespace handshake; "
                f"reason={result.reason!r}, startup_stage={result.startup_failure_stage!r}, "
                f"watchdog_stage={result.watchdog_startup_failure_stage!r}",
            )
            self.assertTrue(result.worker_started)
            self.assertTrue(result.worker_exited)
            self.assertTrue(result.namespace_closed)
            self.assertEqual(result.returncode, 1)
            self.assertTrue(result.report["report_complete"])
            self.assertEqual(result.report["worker_failure"]["stage"], "worker_callback")
            self.assertEqual(
                result.report["worker_failure"]["exception_class"], "other"
            )

    def test_cpu_worker_attempt_binding_is_canonical_and_checked_before_warmup(self) -> None:
        source_sha = "a" * 40
        binding = {
            "source_git_sha": source_sha,
            "app_target_sha": source_sha,
            "source_binding": None,
            "source_binding_sha256": None,
            "external_run_id": "1",
        }
        for attempt in (None, "", "1234567", "١"):
            with self.subTest(attempt=attempt):
                payload = {
                    "schema": 1,
                    "workload": cpu_pair.WORKLOAD,
                    "actor_payload": {},
                    "plan": {},
                }
                if attempt is not None:
                    payload["external_run_attempt"] = attempt
                raw_payload = json.dumps(
                    payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")
                ).encode("ascii") + b"\n"
                config = {
                    "pair_payload_sha256": hashlib.sha256(raw_payload).hexdigest(),
                    "binding": binding,
                }
                with (
                    patch.object(cpu_pair.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw_payload))),
                    patch.dict(os.environ, {"SOURCE_GIT_SHA": source_sha}),
                    patch.object(cpu_pair, "_warmup") as warmup,
                ):
                    with self.assertRaises(cpu_pair.PairError):
                        cpu_pair._worker_callback(config)
                warmup.assert_not_called()
        for attempt in ("1", "123456"):
            self.assertTrue(cpu_pair._valid_external_run_attempt(attempt))

    def test_html_ssr_profile_is_distinct_and_only_extends_concurrency_for_html(self) -> None:
        self.assertEqual(
            capacity_diagnostic.profile_payload(8),
            {
                "schema": capacity_diagnostic.SCHEMA,
                "workload": capacity_diagnostic.WORKLOAD,
                "fixture_kind": capacity_diagnostic.FIXTURE_KIND,
                "fixture_tournaments": 1,
                "fixture_users": 14,
                "actors": 8,
                "concurrency": 8,
                "max_inflight": 8,
                "load_model": "closed_loop_best_effort",
                "window_ms": 20_000,
                "matrix_credit": False,
                "slo_credit": False,
            },
        )
        html = capacity_diagnostic.profile_payload(
            64, capacity_diagnostic.HTML_WORKLOAD,
        )
        self.assertEqual(html["fixture_kind"], capacity_diagnostic.HTML_FIXTURE_KIND)
        self.assertEqual(html["actors"], 14)
        self.assertEqual(html["concurrency"], 64)
        self.assertNotEqual(
            capacity_diagnostic.profile_digest(8),
            capacity_diagnostic.profile_digest(8, capacity_diagnostic.HTML_WORKLOAD),
        )
        with self.assertRaises(ValueError):
            capacity_diagnostic.profile_payload(32, capacity_diagnostic.WORKLOAD)
        self.assertIn(
            capacity_diagnostic.HTML_WORKLOAD,
            diagnostic_plan_tool.SUPPORTED_WORKLOADS,
        )
        self.assertIn(
            capacity_diagnostic.HTML_WORKLOAD,
            diagnostic_plan_tool.MEMORY_WATCH_WORKLOADS,
        )

    def test_capacity_response_errors_use_closed_codes_without_untrusted_text(self) -> None:
        cases = (
            ("unexpected_content_type", 200, "unexpected_content_type"),
            ("page_marker_missing", 200, "page_marker_missing"),
            ("unexpected_status", 503, "server_error"),
            ("TimeoutError", 0, "timeout"),
            ("private header leaked", 200, "other"),
        )
        for error_kind, status, expected in cases:
            with self.subTest(error_kind=error_kind):
                code = capacity_diagnostic._capacity_error_code(
                    SimpleNamespace(error_kind=error_kind, status=status),
                )
                self.assertEqual(code, expected)
                self.assertIn(code, capacity_diagnostic.CAPACITY_ERROR_CODES)
        self.assertTrue(capacity_diagnostic._worker_counts_are_closed({
            "status": "incomplete", "completed": 2,
            "http_status_counts": {"200": 1, "503": 1},
            "error_counts": {"page_marker_missing": 1},
        }))
        self.assertFalse(capacity_diagnostic._worker_counts_are_closed({
            "status": "incomplete", "completed": 1,
            "http_status_counts": {"200": 1},
            "error_counts": {"private identity leaked": 1},
        }))

        for reused in (True, False, None):
            with self.subTest(connection_reused=reused):
                transport_timing = (
                    {"connection_reused": reused} if reused is not None else {}
                )
                failed_request = external_load.RequestResult(
                    "on", "GET", "/private/route", 0, 1.0, False, 0,
                    error_kind="TimeoutError", started_at_utc="2026-11-10T09:14:20Z",
                    exception_at_utc="2026-11-10T09:14:20.500000Z",
                    finished_at_utc="2026-11-10T09:14:21Z",
                    transport_timing=transport_timing,
                    failure_stage="response_headers",
                )
                reuse_evidence = capacity_diagnostic._failure_evidence(
                    on_results=[failed_request],
                )
                record = reuse_evidence["records"][0]
                self.assertIs(record["connection_reused"], reused)
                self.assertTrue(capacity_diagnostic._failure_evidence_is_closed(
                    reuse_evidence, completed=1,
                    phase_completed={"off_probe": 0, "on_worker": 1},
                ))

                # A previously emitted record without the new field remains valid.
                legacy_record = dict(record)
                del legacy_record["connection_reused"]
                reuse_evidence["records"][0] = legacy_record
                self.assertTrue(capacity_diagnostic._failure_evidence_is_closed(
                    reuse_evidence, completed=1,
                    phase_completed={"off_probe": 0, "on_worker": 1},
                ))

        unsafe_reuse_evidence = capacity_diagnostic._failure_evidence(
            on_results=[external_load.RequestResult(
                "on", "GET", "/private/route", 0, 1.0, False, 0,
                error_kind="TimeoutError", started_at_utc="2026-11-10T09:14:20Z",
                exception_at_utc="2026-11-10T09:14:20.500000Z",
                finished_at_utc="2026-11-10T09:14:21Z",
                transport_timing={"connection_reused": True},
                failure_stage="response_headers",
            )],
        )
        unsafe_reuse_evidence["records"][0]["connection_reused"] = "socket detail"
        self.assertFalse(capacity_diagnostic._failure_evidence_is_closed(
            unsafe_reuse_evidence, completed=1,
            phase_completed={"off_probe": 0, "on_worker": 1},
        ))

        marker_body = (
            b'<span data-testid="tournament-detail-lifecycle" '
            b'data-ssr-workspace-ready="true"></span>'
            b'<span class="header-profile-avatar"></span>'
            b'<section class="route-loading-shell"></section>'
        )
        content_type_ok, marker_ok, marker_flags, parse_outcome = (
            external_load._authenticated_html_marker_details(
                "", marker_body, content_type_is_html=True,
            )
        )
        self.assertTrue(content_type_ok)
        self.assertTrue(marker_ok)
        self.assertEqual(parse_outcome, "parsed")
        self.assertEqual(set(marker_flags), {
            "lifecycle", "authenticated_header", "workspace_ready", "detail_fallback",
        })
        missing_marker_body = marker_body.replace(
            b'data-ssr-workspace-ready="true"', b'data-ssr-workspace-ready="false"',
        )
        content_type_ok, marker_ok, marker_flags, parse_outcome = (
            external_load._authenticated_html_marker_details(
                "", missing_marker_body, content_type_is_html=True,
            )
        )
        failed_marker = external_load.RequestResult(
            "on", "GET", "/private/route-is-not-retained", 200, 100.0,
            False, len(missing_marker_body),
            html_content_type_ok=content_type_ok,
            html_page_marker_ok=marker_ok,
            html_content_encoding="identity",
            html_marker_flags=marker_flags,
            html_marker_parse_outcome=parse_outcome,
            error_kind="page_marker_missing",
            observed_status=200,
            started_at_utc="2026-11-10T09:14:20.000000+00:00",
            finished_at_utc="2026-11-10T09:14:23.000000+00:00",
        )
        failure_evidence = capacity_diagnostic._failure_evidence(
            on_results=[failed_marker],
        )
        self.assertTrue(capacity_diagnostic._failure_evidence_is_closed(
            failure_evidence, completed=1, phase_completed={"off_probe": 0, "on_worker": 1},
        ))
        marker_diagnostics = failure_evidence["records"][0]["html_marker_diagnostics"]
        self.assertEqual(marker_diagnostics, {
            "response_bytes": len(missing_marker_body),
            "content_type": "html", "content_encoding": "identity",
            "parse_outcome": "parsed",
            "markers": {
                "authenticated_header": True, "detail_fallback": True,
                "lifecycle": True, "workspace_ready": False,
            },
        })
        self.assertNotIn("/private/route-is-not-retained", json.dumps(failure_evidence))
        self.assertNotIn(missing_marker_body.decode("ascii"), json.dumps(failure_evidence))
        invalid_marker_evidence = json.loads(json.dumps(failure_evidence))
        invalid_marker_evidence["records"][0]["html_marker_diagnostics"]["markers"][
            "workspace_ready"
        ] = "untrusted marker value"
        self.assertFalse(capacity_diagnostic._failure_evidence_is_closed(
            invalid_marker_evidence, completed=1,
            phase_completed={"off_probe": 0, "on_worker": 1},
        ))
        _type_ok, oversized_ok, oversized_flags, oversized_outcome = (
            external_load._authenticated_html_marker_details(
                "", b"x" * (external_load.RESPONSE_BODY_LIMIT + 1),
                content_type_is_html=True,
            )
        )
        self.assertFalse(oversized_ok)
        self.assertIsNone(oversized_flags)
        self.assertEqual(oversized_outcome, "body_too_large")
        with patch.object(external_load._AuthenticatedHtmlMarkerParser, "feed", side_effect=ValueError):
            parser_type_ok, parser_marker_ok, parser_flags, parser_outcome = (
                external_load._authenticated_html_marker_details(
                    "", b"bounded body", content_type_is_html=True,
                )
            )
        self.assertTrue(parser_type_ok)
        self.assertFalse(parser_marker_ok)
        self.assertIsNone(parser_flags)
        self.assertEqual(parser_outcome, "parser_error")
        parser_failure = external_load.RequestResult(
            "on", "GET", "/fixture", 200, 100.0, False, len(b"bounded body"),
            html_content_type_ok=parser_type_ok,
            html_page_marker_ok=parser_marker_ok,
            html_content_encoding="identity",
            html_marker_flags=parser_flags,
            html_marker_parse_outcome=parser_outcome,
            error_kind="page_marker_missing", observed_status=200,
            started_at_utc="2026-11-10T09:14:20.000000+00:00",
            finished_at_utc="2026-11-10T09:14:23.000000+00:00",
        )
        parser_evidence = capacity_diagnostic._failure_evidence(on_results=[parser_failure])
        self.assertEqual(
            parser_evidence["records"][0]["html_marker_diagnostics"]["parse_outcome"],
            "parser_error",
        )
        self.assertTrue(capacity_diagnostic._failure_evidence_is_closed(
            parser_evidence, completed=1, phase_completed={"off_probe": 0, "on_worker": 1},
        ))

    def test_ssr_capacity_control_is_bound_atomic_fresh_and_accepts_complete(self) -> None:
        expected = {
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "app_target_sha": "c" * 40,
            "profile_digest": "d" * 64,
            "external_run_id": "12345",
            "external_run_attempt": "1",
        }

        def record(sequence: int, decision: str = "continue", reason: str = "none"):
            return {
                "schema": 1, **expected, "decision": decision, "reason": reason,
                "sequence": sequence, "updated_monotonic_ns": 10_000_000_000 + sequence,
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capacity-control.json"
            capacity_control.write_control(
                path, record(1), expected=expected, now_monotonic_ns=10_000_000_001,
            )
            first = capacity_control.read_control(
                path, expected=expected, now_monotonic_ns=10_000_000_002,
            )
            self.assertEqual(first["decision"], "continue")
            self.assertEqual(
                capacity_control.stop_reason_from_control(
                    path, expected=expected, previous_sequence=first["sequence"],
                    now_monotonic_ns=10_000_000_002,
                ),
                (None, first["sequence"]),
            )
            capacity_control.write_control(
                path, record(2, "complete"), expected=expected, now_monotonic_ns=10_000_000_002,
            )
            complete = capacity_control.read_control(
                path, expected=expected, previous_sequence=1,
                now_monotonic_ns=10_000_000_003,
            )
            self.assertEqual(complete["decision"], "complete")
            self.assertEqual(
                capacity_control.stop_reason_from_control(
                    path, expected=expected, previous_sequence=1,
                    now_monotonic_ns=10_000_000_003,
                ),
                ("window_complete", 2),
            )
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected={**expected, "source_sha": "e" * 40},
                    previous_sequence=1, now_monotonic_ns=10_000_000_003,
                ),
                ("control_file_invalid", 1, "binding"),
            )
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected=expected, previous_sequence=1,
                    now_monotonic_ns=10_000_000_001,
                ),
                ("control_file_invalid", 1, "future"),
            )
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected=expected, previous_sequence=1,
                    now_monotonic_ns=12_000_000_000,
                ),
                ("control_file_invalid", 1, "stale"),
            )
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected=expected, previous_sequence=3,
                    now_monotonic_ns=10_000_000_003,
                ),
                ("control_file_invalid", 3, "sequence"),
            )
            with self.assertRaises(capacity_control.CapacityControlError):
                capacity_control.read_control(
                    path, expected={**expected, "source_sha": "e" * 40},
                    now_monotonic_ns=10_000_000_003,
                )
            with self.assertRaises(capacity_control.CapacityControlError):
                capacity_control.write_control(
                    path, record(3, "abort", "memory_floor"), expected=expected,
                    now_monotonic_ns=12_000_000_000,
                )

    def test_ssr_capacity_control_retries_atomic_replace_at_each_snapshot_boundary(self) -> None:
        expected = {
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "app_target_sha": "c" * 40,
            "profile_digest": "d" * 64,
            "external_run_id": "12345",
            "external_run_attempt": "1",
        }
        now = 10_000_000_100

        def record(sequence: int) -> dict[str, object]:
            return {
                "schema": 1, **expected, "decision": "continue", "reason": "none",
                "sequence": sequence, "updated_monotonic_ns": 10_000_000_000 + sequence,
            }

        for boundary in ("before_open", "after_open_before_fstat", "before_final_path_check"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "capacity-control.json"
                capacity_control.write_control(
                    path, record(1), expected=expected,
                    now_monotonic_ns=10_000_000_001,
                )
                replacement = path.with_name("capacity-control.next")

                def replace_control() -> None:
                    replacement.write_bytes(capacity_control.canonical_json(record(2)))
                    os.chmod(replacement, 0o600)
                    os.replace(replacement, path)

                if boundary == "before_open":
                    original_open = capacity_control.os.open
                    replaced = False

                    def replace_before_open(candidate, flags, *args, **kwargs):
                        nonlocal replaced
                        if Path(candidate) == path and not replaced:
                            replaced = True
                            replace_control()
                        return original_open(candidate, flags, *args, **kwargs)

                    with patch.object(
                        capacity_control.os, "open", side_effect=replace_before_open,
                    ):
                        observed = capacity_control.read_control(
                            path, expected=expected, now_monotonic_ns=now,
                        )
                elif boundary == "after_open_before_fstat":
                    original_fstat = capacity_control.os.fstat
                    replaced = False

                    def replace_after_open(fd):
                        nonlocal replaced
                        if not replaced:
                            replaced = True
                            replace_control()
                        return original_fstat(fd)

                    with patch.object(
                        capacity_control.os, "fstat", side_effect=replace_after_open,
                    ):
                        observed = capacity_control.read_control(
                            path, expected=expected, now_monotonic_ns=now,
                        )
                else:
                    original_lstat = Path.lstat
                    target_lstat_calls = 0
                    replaced = False

                    def replace_before_final_check(candidate):
                        nonlocal target_lstat_calls, replaced
                        if candidate == path:
                            target_lstat_calls += 1
                            if target_lstat_calls == 2 and not replaced:
                                replaced = True
                                replace_control()
                        return original_lstat(candidate)

                    with patch.object(Path, "lstat", new=replace_before_final_check):
                        observed = capacity_control.read_control(
                            path, expected=expected, now_monotonic_ns=now,
                        )

                self.assertTrue(replaced)
                self.assertEqual(observed["sequence"], 2)

        def zero_link_snapshot(metadata):
            return SimpleNamespace(
                st_dev=metadata.st_dev, st_ino=metadata.st_ino,
                st_mode=metadata.st_mode, st_uid=metadata.st_uid, st_nlink=0,
                st_size=metadata.st_size, st_mtime_ns=metadata.st_mtime_ns,
            )

        for boundary in ("initial_path", "replacement_target", "after_read_path"):
            with self.subTest(zero_link_boundary=boundary), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "capacity-control.json"
                capacity_control.write_control(
                    path, record(1), expected=expected,
                    now_monotonic_ns=10_000_000_001,
                )
                replacement = path.with_name("capacity-control.next")
                replaced = False

                def replace_control() -> None:
                    nonlocal replaced
                    replacement.write_bytes(capacity_control.canonical_json(record(2)))
                    os.chmod(replacement, 0o600)
                    os.replace(replacement, path)
                    replaced = True

                original_lstat = Path.lstat
                original_fstat = capacity_control.os.fstat
                original_read = capacity_control.os.read
                stale_open_metadata = None
                stale_lstat_returned = False

                def return_zero_link_snapshot(candidate):
                    nonlocal stale_lstat_returned
                    if candidate == path:
                        if boundary == "initial_path" and not stale_lstat_returned:
                            stale_lstat_returned = True
                            stale = original_lstat(candidate)
                            replace_control()
                            return zero_link_snapshot(stale)
                        if (boundary == "replacement_target" and replaced
                                and not stale_lstat_returned):
                            stale_lstat_returned = True
                            return zero_link_snapshot(stale_open_metadata)
                        if (boundary == "after_read_path" and replaced
                                and not stale_lstat_returned):
                            stale_lstat_returned = True
                            return zero_link_snapshot(stale_open_metadata)
                    return original_lstat(candidate)

                def replace_after_open(fd):
                    nonlocal stale_open_metadata
                    if boundary == "replacement_target" and not replaced:
                        replace_control()
                        stale_open_metadata = original_fstat(fd)
                        return stale_open_metadata
                    return original_fstat(fd)

                def replace_during_read(fd, size):
                    if boundary == "after_read_path" and not replaced:
                        nonlocal stale_open_metadata
                        replace_control()
                        stale_open_metadata = original_fstat(fd)
                    return original_read(fd, size)

                with patch.object(Path, "lstat", new=return_zero_link_snapshot), \
                        patch.object(capacity_control.os, "fstat", side_effect=replace_after_open), \
                        patch.object(capacity_control.os, "read", side_effect=replace_during_read):
                    observed = capacity_control.read_control(
                        path, expected=expected, now_monotonic_ns=now,
                    )
                self.assertTrue(replaced)
                self.assertTrue(stale_lstat_returned)
                self.assertEqual(observed["sequence"], 2)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capacity-control.json"
            capacity_control.write_control(
                path, record(1), expected=expected,
                now_monotonic_ns=10_000_000_001,
            )
            original_lstat = Path.lstat
            stale_lstat_returned = False

            def same_inode_zero_link(candidate):
                nonlocal stale_lstat_returned
                metadata = original_lstat(candidate)
                if candidate == path and not stale_lstat_returned:
                    stale_lstat_returned = True
                    return zero_link_snapshot(metadata)
                return metadata

            with patch.object(Path, "lstat", new=same_inode_zero_link):
                with self.assertRaises(capacity_control.CapacityControlError) as context:
                    capacity_control.read_control(
                        path, expected=expected, now_monotonic_ns=now,
                    )
            self.assertEqual(context.exception.reason, "replacement_target_metadata")
            self.assertTrue(stale_lstat_returned)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capacity-control.json"
            capacity_control.write_control(
                path, record(1), expected=expected,
                now_monotonic_ns=10_000_000_001,
            )
            original_fstat = capacity_control.os.fstat
            mode_changed = False

            def change_opened_metadata(fd):
                nonlocal mode_changed
                if not mode_changed:
                    mode_changed = True
                    os.chmod(path, 0o640)
                return original_fstat(fd)

            with patch.object(capacity_control.os, "fstat", side_effect=change_opened_metadata):
                with self.assertRaises(capacity_control.CapacityControlError) as context:
                    capacity_control.read_control(
                        path, expected=expected, now_monotonic_ns=now,
                    )
            self.assertTrue(mode_changed)
            self.assertEqual(context.exception.reason, "opened_metadata")

        for unsafe_replacement in ("mode", "hardlink", "symlink", "owner", "size"):
            with self.subTest(unsafe_replacement=unsafe_replacement), \
                    tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "capacity-control.json"
                capacity_control.write_control(
                    path, record(1), expected=expected,
                    now_monotonic_ns=10_000_000_001,
                )
                replacement = path.with_name("capacity-control.next")

                def replace_with_unsafe_control() -> None:
                    replacement.write_bytes(capacity_control.canonical_json(record(2)))
                    os.chmod(replacement, 0o600)
                    if unsafe_replacement == "mode":
                        os.chmod(replacement, 0o640)
                    elif unsafe_replacement == "hardlink":
                        os.link(replacement, path.with_name("capacity-control.link"))
                    elif unsafe_replacement == "symlink":
                        replacement.unlink()
                        replacement.symlink_to(path.with_name("missing-target"))
                    elif unsafe_replacement == "size":
                        replacement.write_bytes(
                            capacity_control.canonical_json(record(2))
                            + b" " * capacity_control.MAX_CONTROL_BYTES,
                        )
                    os.replace(replacement, path)

                original_fstat = capacity_control.os.fstat
                original_lstat = Path.lstat
                replaced = False

                def replace_with_unsafe_control_after_open(fd):
                    nonlocal replaced
                    if not replaced:
                        replace_with_unsafe_control()
                        replaced = True
                    return original_fstat(fd)

                def unsafe_owner_snapshot(candidate):
                    metadata = original_lstat(candidate)
                    if (unsafe_replacement == "owner" and candidate == path and replaced):
                        return SimpleNamespace(
                            st_dev=metadata.st_dev, st_ino=metadata.st_ino,
                            st_mode=metadata.st_mode, st_uid=os.geteuid() + 1,
                            st_nlink=metadata.st_nlink, st_size=metadata.st_size,
                            st_mtime_ns=metadata.st_mtime_ns,
                        )
                    return metadata

                with patch.object(
                    capacity_control.os, "fstat",
                    side_effect=replace_with_unsafe_control_after_open,
                ), patch.object(Path, "lstat", new=unsafe_owner_snapshot):
                    with self.assertRaises(capacity_control.CapacityControlError) as context:
                        capacity_control.read_control(
                            path, expected=expected, now_monotonic_ns=now,
                        )
                self.assertTrue(replaced)
                self.assertEqual(
                    context.exception.reason, "replacement_target_metadata",
                )

    def test_ssr_capacity_control_exhaustion_and_invalid_records_fail_closed(self) -> None:
        expected = {
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "app_target_sha": "c" * 40,
            "profile_digest": "d" * 64,
            "external_run_id": "12345",
            "external_run_attempt": "1",
        }
        base_ns = 10_000_000_000

        def record(sequence: int) -> dict[str, object]:
            return {
                "schema": 1, **expected, "decision": "continue", "reason": "none",
                "sequence": sequence, "updated_monotonic_ns": base_ns + sequence,
            }

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "capacity-control.json"
            capacity_control.write_control(
                path, record(1), expected=expected, now_monotonic_ns=base_ns + 10,
            )
            replacement = path.with_name("capacity-control.next")
            replace_count = 0
            original_open = capacity_control.os.open

            def replace_before_every_open(candidate, flags, *args, **kwargs):
                nonlocal replace_count
                if Path(candidate) == path:
                    replace_count += 1
                    replacement.write_bytes(
                        capacity_control.canonical_json(record(replace_count + 1)),
                    )
                    os.chmod(replacement, 0o600)
                    os.replace(replacement, path)
                return original_open(candidate, flags, *args, **kwargs)

            with patch.object(capacity_control.os, "open", side_effect=replace_before_every_open):
                with self.assertRaises(capacity_control.CapacityControlError) as context:
                    capacity_control.read_control(
                        path, expected=expected, now_monotonic_ns=base_ns + 100,
                    )
            self.assertEqual(context.exception.reason, "snapshot_replaced")
            self.assertEqual(replace_count, capacity_control.CONTROL_READ_ATTEMPTS)

            capacity_control.write_control(
                path, record(3), expected=expected, now_monotonic_ns=base_ns + 100,
            )
            original_reader = capacity_control._read_control_once
            with patch.object(
                capacity_control, "_read_control_once", wraps=original_reader,
            ) as reader:
                with self.assertRaises(capacity_control.CapacityControlError) as context:
                    capacity_control.read_control(
                        path, expected=expected, previous_sequence=4,
                        now_monotonic_ns=base_ns + 200,
                    )
                self.assertEqual(context.exception.reason, "sequence")
                with self.assertRaises(capacity_control.CapacityControlError):
                    capacity_control.read_control(
                        path, expected={**expected, "source_sha": "e" * 40},
                        now_monotonic_ns=base_ns + 200,
                    )
                with self.assertRaises(capacity_control.CapacityControlError):
                    capacity_control.read_control(
                        path, expected=expected, now_monotonic_ns=base_ns + 1_600_000_000,
                    )
                self.assertEqual(reader.call_count, 3)

            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    Path(directory) / "missing-control.json", expected=expected,
                    previous_sequence=3, now_monotonic_ns=base_ns + 200,
                ),
                ("control_file_invalid", 3, "unavailable"),
            )
            with patch.object(capacity_control, "read_control", side_effect=RuntimeError):
                self.assertEqual(
                    capacity_control.stop_reason_from_control_diagnostic(
                        path, expected=expected, previous_sequence=3,
                        now_monotonic_ns=base_ns + 200,
                    ),
                    ("control_file_invalid", 3, "unexpected"),
                )

            os.chmod(path, 0o640)
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected=expected, previous_sequence=3,
                    now_monotonic_ns=base_ns + 200,
                ),
                ("control_file_invalid", 3, "path_metadata"),
            )
            os.chmod(path, 0o600)
            path.write_bytes(b"{}\n")
            self.assertEqual(
                capacity_control.stop_reason_from_control_diagnostic(
                    path, expected=expected, previous_sequence=3,
                    now_monotonic_ns=base_ns + 200,
                ),
                ("control_file_invalid", 3, "schema"),
            )

            capacity_control.write_control(
                path, record(5), expected=expected, now_monotonic_ns=base_ns + 200,
            )
            original_open = capacity_control.os.open
            original_read = capacity_control.os.read
            control_fd = None
            touched = False

            def capture_control_fd(candidate, flags, *args, **kwargs):
                nonlocal control_fd
                fd = original_open(candidate, flags, *args, **kwargs)
                if Path(candidate) == path:
                    control_fd = fd
                return fd

            def touch_snapshot(fd, size):
                nonlocal touched
                chunk = original_read(fd, size)
                if fd == control_fd and chunk and not touched:
                    touched = True
                    metadata = path.stat()
                    os.utime(path, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1))
                return chunk

            with patch.object(capacity_control.os, "open", side_effect=capture_control_fd), \
                    patch.object(capacity_control.os, "read", side_effect=touch_snapshot):
                self.assertEqual(
                    capacity_control.stop_reason_from_control_diagnostic(
                        path, expected=expected, previous_sequence=4,
                        now_monotonic_ns=base_ns + 300,
                    ),
                    ("control_file_invalid", 4, "snapshot_changed"),
                )

    def test_ssr_capacity_control_rejects_symlink_destination(self) -> None:
        expected = {
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "app_target_sha": "c" * 40,
            "profile_digest": "d" * 64,
            "external_run_id": "12345",
            "external_run_attempt": "1",
        }
        record = {
            "schema": 1, **expected, "decision": "continue", "reason": "none",
            "sequence": 1, "updated_monotonic_ns": 10_000_000_000,
        }
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("retained", encoding="ascii")
            link = Path(directory) / "capacity-control.json"
            link.symlink_to(target)
            with self.assertRaises(capacity_control.CapacityControlError):
                capacity_control.write_control(
                    link, record, expected=expected, now_monotonic_ns=10_000_000_001,
                )
            self.assertEqual(target.read_text(encoding="ascii"), "retained")

    def test_ssr_capacity_watch_uses_bound_plan_wall_clock_windows(self) -> None:
        plan = {
            "off_start_ms": 2_000, "off_end_ms": 22_000,
            "on_start_ms": 27_000, "on_end_ms": 47_000,
            "workload": diagnostic_plan_tool.CAPACITY_WORKLOAD,
        }
        unit = {
            "ActiveState": "active", "InvocationID": "f" * 32,
            "MainPID": "345", "ControlGroup": "/system.slice/deadlock-web.service",
        }
        target = {"pid": 345, "start_ticks": 123, "invocation_id": "f" * 32}
        values = {
            "memory.current": "1024", "memory.peak": "2048",
            "memory.max": str(diagnostic_plan_tool.SSR_CAPACITY_MEMORY_MAX_BYTES),
            "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0",
        }
        for workload in (diagnostic_plan_tool.CAPACITY_WORKLOAD, diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD):
            with self.subTest(workload=workload):
                bound_plan = {**plan, "workload": workload}
                with (
                    patch.object(diagnostic_plan_tool.os, "geteuid", return_value=0),
                    patch.object(diagnostic_plan_tool, "_capacity_plan_identity", return_value=(unit, target, bound_plan)),
                    patch.object(diagnostic_plan_tool, "_systemd_memory_max", return_value=diagnostic_plan_tool.SSR_CAPACITY_MEMORY_MAX_BYTES),
                    patch.object(diagnostic_plan_tool, "_systemd_unit", return_value=unit),
                    patch.object(diagnostic_plan_tool, "_service_targets", return_value=[target]),
                    patch.object(diagnostic_plan_tool, "_read_cgroup_pseudo", side_effect=lambda path, maximum: values[path.name]),
                    patch.object(diagnostic_plan_tool.time, "time_ns", side_effect=[1_000_000_000, 22_000_000_000, 47_000_000_000]),
                    patch.object(diagnostic_plan_tool.time, "sleep"),
                ):
                    rows = list(diagnostic_plan_tool.watch_capacity_memory(Namespace(
                        run_id="a" * 32, source_sha="b" * 40, workload=workload,
                    )))
                self.assertEqual([row["decision"] for row in rows], ["continue", "continue", "complete"])
                self.assertEqual([row["phase"] for row in rows], ["off", "idle", "complete"])
                self.assertEqual([row["elapsed_ms"] for row in rows], [0, 20_000, 45_000])
                self.assertTrue(all(row["workload"] == workload for row in rows))
                self.assertTrue(all(row["plan_on_start_ms"] == 27_000 for row in rows))

        # One pipe read can contain several valid records whose aggregate
        # size exceeds the per-record cap. Split before applying that cap,
        # but still reject an oversized unterminated record.
        def watcher_with_chunk() -> capacity_diagnostic._RemoteMemoryWatcher:
            watcher = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="example.invalid", ssh_user="tester",
                ssh_config=Path("/tmp/external-ssh/config"),
                ssh_key=Path("/tmp/external-ssh/id_ed25519"),
                control_path=Path("/tmp/capacity-control.json"), binding={},
                run_id="a" * 32, source_sha="b" * 40,
                expected_plan=(0, 25_000, 45_000),
                workload=diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            )
            watcher.process = SimpleNamespace(
                stdout=SimpleNamespace(fileno=lambda: 47), poll=lambda: None,
            )
            watcher.selector = SimpleNamespace(
                select=lambda _timeout: [(SimpleNamespace(fd=47), 1)],
                unregister=lambda _fd: None,
            )
            return watcher

        wire_prefix = capacity_diagnostic.REMOTE_WATCH_PREFIX
        first_wire = wire_prefix + json.dumps(
            {"sequence": 1, "padding": "x" * 600}, sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii") + b"\n"
        second_wire = wire_prefix + json.dumps(
            {"sequence": 2, "padding": "y" * 600}, sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii") + b"\n"
        combined_wire = first_wire + second_wire
        self.assertGreater(len(combined_wire), capacity_diagnostic.REMOTE_ROW_CAP)
        coalesced = watcher_with_chunk()
        with (
            patch.object(capacity_diagnostic.os, "set_blocking"),
            patch.object(capacity_diagnostic.os, "read", return_value=combined_wire),
        ):
            self.assertEqual(coalesced._read_row(1)["sequence"], 1)
            self.assertEqual(coalesced._read_row(1)["sequence"], 2)

        oversized_wire = wire_prefix + b"x" * (capacity_diagnostic.REMOTE_ROW_CAP + 1)
        oversized_tail = watcher_with_chunk()
        with (
            patch.object(capacity_diagnostic.os, "set_blocking"),
            patch.object(capacity_diagnostic.os, "read", return_value=oversized_wire),
            self.assertRaisesRegex(ValueError, "row cap"),
        ):
            oversized_tail._read_row(1)

        remote_error = {
            "schema": 1, "stage": "helper_spawn", "reason": "spawn_error",
        }
        error_wire = (
            capacity_diagnostic.REMOTE_WATCH_ERROR_PREFIX
            + json.dumps(remote_error, sort_keys=True, separators=(",", ":")).encode("ascii")
            + b"\n"
        )
        remote_failed = watcher_with_chunk()
        remote_failed.process.wait = lambda timeout=None: 2
        remote_failed.process.poll = lambda: 2
        remote_failed.selector.close = lambda: None
        with (
            patch.object(capacity_diagnostic.os, "set_blocking"),
            patch.object(capacity_diagnostic.os, "read", return_value=error_wire),
            patch.object(capacity_diagnostic, "write_control"),
        ):
            remote_failed._consume()
            remote_summary = remote_failed.stop()
        self.assertEqual(remote_summary["status"], "incomplete")
        self.assertEqual(remote_summary["failure_stage"], "sample_loop")
        self.assertEqual(remote_summary["error_class"], "ValueError")
        self.assertEqual(remote_summary["remote_failure_stage"], "helper_spawn")
        self.assertEqual(remote_summary["remote_failure_reason"], "spawn_error")
        self.assertNotIn("stderr", json.dumps(remote_summary))
        self.assertNotIn("exception", json.dumps(remote_summary))

        remote_refusal_output = io.StringIO()
        with (
            patch.object(remote_dispatch, "_trusted_python_helper", return_value=False),
            redirect_stdout(remote_refusal_output),
        ):
            refusal_status = remote_dispatch._run_cpu_diagnostic_memory_watch({
                "schema": 1, "run_id": "a" * 32, "source_sha": "b" * 40,
                "workload": diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            })
        self.assertEqual(refusal_status, 2)
        refusal_line = remote_refusal_output.getvalue().strip()
        self.assertTrue(refusal_line.startswith(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX))
        refusal_marker = json.loads(
            refusal_line[len(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX):],
        )
        self.assertEqual(refusal_marker, {
            "schema": 1, "stage": "helper_validation", "reason": "refused",
        })
        self.assertNotIn("ssh", refusal_line.lower())
        self.assertNotIn(str(Path("/")), refusal_line)

        fallback_output = io.StringIO()
        with (
            patch.object(remote_dispatch, "_trusted_python_helper", return_value=False),
            patch.object(remote_dispatch, "CAPACITY_MEMORY_WATCH_FAILURE_PAIRS", frozenset()),
            redirect_stdout(fallback_output),
        ):
            fallback_status = remote_dispatch._run_cpu_diagnostic_memory_watch({
                "schema": 1, "run_id": "a" * 32, "source_sha": "b" * 40,
                "workload": diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            })
        self.assertEqual(fallback_status, 2)
        fallback_line = fallback_output.getvalue().strip()
        self.assertTrue(fallback_line.startswith(
            remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX,
        ))
        fallback_marker = json.loads(
            fallback_line[len(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX):],
        )
        self.assertEqual(fallback_marker, {
            "schema": 1, "stage": "unknown", "reason": "unknown",
        })
        fallback_watcher = watcher_with_chunk()
        fallback_watcher.process.wait = lambda timeout=None: 2
        fallback_watcher.process.poll = lambda: 2
        fallback_watcher.selector.close = lambda: None
        with (
            patch.object(capacity_diagnostic.os, "set_blocking"),
            patch.object(capacity_diagnostic.os, "read", return_value=(fallback_line + "\n").encode("ascii")),
            patch.object(capacity_diagnostic, "write_control"),
        ):
            fallback_watcher._consume()
            fallback_summary = fallback_watcher.stop()
        self.assertEqual(fallback_summary["status"], "incomplete")
        self.assertEqual(fallback_summary["remote_failure_stage"], "unknown")
        self.assertEqual(fallback_summary["remote_failure_reason"], "unknown")

        malformed_error = {
            **remote_error, "private": "must-not-project",
        }
        malformed_wire = (
            capacity_diagnostic.REMOTE_WATCH_ERROR_PREFIX
            + json.dumps(malformed_error, sort_keys=True, separators=(",", ":")).encode("ascii")
            + b"\n"
        )
        malformed_remote = watcher_with_chunk()
        malformed_remote.process.wait = lambda timeout=None: 2
        malformed_remote.process.poll = lambda: 2
        malformed_remote.selector.close = lambda: None
        with (
            patch.object(capacity_diagnostic.os, "set_blocking"),
            patch.object(capacity_diagnostic.os, "read", return_value=malformed_wire),
            patch.object(capacity_diagnostic, "write_control"),
        ):
            malformed_remote._consume()
            malformed_summary = malformed_remote.stop()
        self.assertEqual(malformed_summary["status"], "incomplete")
        self.assertIsNone(malformed_summary["remote_failure_stage"])
        self.assertIsNone(malformed_summary["remote_failure_reason"])
        self.assertNotIn("must-not-project", json.dumps(malformed_summary))

        terminal_sample = {
            "schema": 1, "run_id": "a" * 32, "source_sha": "b" * 40,
            "workload": diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            "sequence": 1, "elapsed_ms": 45_000, "phase": "complete",
            "sampled_at_ms": 45_000, "plan_off_start_ms": 0,
            "plan_on_start_ms": 25_000, "plan_on_end_ms": 45_000,
            "decision": "complete", "reason": "none",
            "memory_current_bytes": 1024, "memory_peak_bytes": 2048,
            "memory_max_bytes": diagnostic_plan_tool.SSR_CAPACITY_MEMORY_MAX_BYTES,
            "memory_events_delta": {
                "low": 0, "high": 0, "max": 0, "oom": 0,
                "oom_kill": 0, "oom_group_kill": 0,
            },
            "target_pid": 345, "target_start_ticks": 123,
            "target_invocation_id": "f" * 32, "identity_status": "complete",
        }
        terminal_wire = (
            wire_prefix
            + json.dumps(terminal_sample, sort_keys=True, separators=(",", ":")).encode("ascii")
            + b"\n"
        )
        self.assertLessEqual(len(terminal_wire) - 1, capacity_diagnostic.REMOTE_ROW_CAP)
        max_counter = 18_446_744_073_709_551_615
        widest_closed_row = {
            **terminal_sample,
            "workload": capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
            "sequence": 600,
            "elapsed_ms": 145_000,
            "phase": "abort",
            "sampled_at_ms": 9_999_999_999_999,
            "plan_off_start_ms": 9_999_999_854_999,
            "plan_on_start_ms": 9_999_999_879_999,
            "plan_on_end_ms": 9_999_999_999_999,
            "decision": "abort",
            "reason": "memory_event",
            "memory_current_bytes": 800_000_000,
            "memory_peak_bytes": max_counter,
            "memory_events_delta": {key: max_counter for key in (
                "low", "high", "max", "oom", "oom_kill", "oom_group_kill",
            )},
            "target_pid": 4_194_303,
            "target_start_ticks": max_counter,
            "target_invocation_id": "a" * 36,
        }
        widest_wire = (
            wire_prefix
            + json.dumps(widest_closed_row, sort_keys=True, separators=(",", ":")).encode("ascii")
            + b"\n"
        )
        self.assertLessEqual(len(widest_wire) - 1, capacity_diagnostic.REMOTE_ROW_CAP)
        widest_row_watcher = watcher_with_chunk()
        widest_row_watcher.sequence = widest_closed_row["sequence"] - 1
        widest_row_watcher.workload = capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
        widest_row_watcher.expected_plan = (
            widest_closed_row["plan_off_start_ms"],
            widest_closed_row["plan_on_start_ms"],
            widest_closed_row["plan_on_end_ms"],
        )
        with patch.object(capacity_diagnostic, "write_control"):
            widest_row_watcher._accept(widest_closed_row)

        def consume_terminal_then_tail(chunks: list[bytes]):
            trailing = watcher_with_chunk()
            trailing.expected_plan = (0, 25_000, 45_000)
            trailing.process.poll = lambda: 0
            trailing.process.wait = lambda timeout=None: 0
            trailing.selector.close = lambda: None
            with (
                patch.object(capacity_diagnostic.os, "set_blocking"),
                patch.object(capacity_diagnostic.os, "read", side_effect=chunks),
                patch.object(capacity_diagnostic, "write_control"),
            ):
                trailing._consume()
                return trailing.stop()

        same_read_marker = (
            capacity_diagnostic.REMOTE_WATCH_ERROR_PREFIX
            + b'{"reason":"missing_terminal","schema":1,"stage":"helper_exit"}\n'
        )
        with self.subTest(terminal_tail="same_read_marker"):
            same_read_failure = consume_terminal_then_tail([terminal_wire + same_read_marker])
            self.assertEqual(same_read_failure["status"], "incomplete")
            self.assertEqual(same_read_failure["failure_stage"], "terminal_drain")
            self.assertIsNone(same_read_failure["remote_failure_stage"])
            self.assertIsNone(same_read_failure["remote_failure_reason"])

        with self.subTest(terminal_tail="malformed_bytes"):
            malformed_tail_failure = consume_terminal_then_tail([
                terminal_wire + b"\xff",
            ])
            self.assertEqual(malformed_tail_failure["status"], "incomplete")
            self.assertEqual(malformed_tail_failure["failure_stage"], "terminal_drain")
            self.assertIsNone(malformed_tail_failure["remote_failure_stage"])

        with self.subTest(terminal_tail="later_read_payload"):
            later_read_payload = wire_prefix + b'{"sequence":2}\n'
            later_read_failure = consume_terminal_then_tail([
                terminal_wire, later_read_payload,
            ])
            self.assertEqual(later_read_failure["status"], "incomplete")
            self.assertEqual(later_read_failure["failure_stage"], "terminal_drain")
            self.assertIsNone(later_read_failure["remote_failure_stage"])

        with self.subTest(first_fault="startup_timeout_preserved"):
            preserved = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="example.invalid", ssh_user="tester",
                ssh_config=Path("/tmp/external-ssh/config"),
                ssh_key=Path("/tmp/external-ssh/id_ed25519"),
                control_path=Path("/tmp/capacity-control.json"), binding={},
                run_id="a" * 32, source_sha="b" * 40,
                expected_plan=(0, 25_000, 45_000),
                workload=diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            )
            def fail_initial_read() -> None:
                preserved._set_stage("first_row_read")
                raise TimeoutError()

            with patch.object(capacity_diagnostic, "write_control"):
                with (
                    patch.object(preserved, "_start", side_effect=fail_initial_read),
                    self.assertRaises(TimeoutError),
                ):
                    preserved.start()
                # A real startup refusal occurs before child or selector creation.
                preserved.fail_closed()
                preserved_summary = preserved.stop()
            self.assertEqual(preserved_summary["failure_stage"], "first_row_read")
            self.assertEqual(preserved_summary["error_class"], "TimeoutError")

        # Exercise the no-HTTP memory chain against temporary cgroup/systemd
        # fixtures. The child producer advances the real fixed 250ms sampling
        # loop with a controlled wall clock; producer sleeps and dispatcher
        # monotonic time use one shared acceleration ratio over the full horizon.
        source_sha = "b" * 40
        run_id = "a" * 32
        off_start_ms = time.time_ns() // 1_000_000 + 60_000
        typed_capacity_workload = diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD
        self.assertEqual(
            remote_dispatch.CAPACITY_MEMORY_WATCH_TYPED_120S_TIMEOUT_SECONDS, 207,
        )
        plan = {
            "off_start_ms": off_start_ms, "off_end_ms": off_start_ms + 20_000,
            "on_start_ms": off_start_ms + 25_000, "on_end_ms": off_start_ms + 145_000,
            "workload": typed_capacity_workload,
        }
        interval_ms = round(diagnostic_plan_tool.SSR_CAPACITY_WATCH_INTERVAL_SECONDS * 1000)
        self.assertEqual(interval_ms, 250)
        full_horizon_ms = plan["on_end_ms"] - (plan["off_start_ms"] - 60_000)
        expected_full_rows = full_horizon_ms // interval_ms + 1
        unit = {
            "ActiveState": "active", "InvocationID": "f" * 32,
            "MainPID": "345", "ControlGroup": "/system.slice/deadlock-web.service",
        }
        target = {"pid": 345, "start_ticks": 1234567890, "invocation_id": "f" * 32}
        pseudo_values = {
            "memory.current": "1024", "memory.peak": "2048",
            "memory.max": str(diagnostic_plan_tool.SSR_CAPACITY_MEMORY_MAX_BYTES),
            "memory.events": "low 0\nhigh 0\nmax 0\noom 0\noom_kill 0\noom_group_kill 0",
        }
        request = {
            "schema": 1, "operation": "memory-watch", "run_id": run_id, "source_sha": source_sha,
            "workload": typed_capacity_workload,
            "observer_deadline_ms": plan["on_end_ms"] + 7_000,
        }
        with tempfile.TemporaryDirectory(prefix="ssr-memory-chain-") as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            ssh_dir = root / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            for name, content in (
                ("config", b"fixed ssh config"),
                ("id_ed25519", b"fixed test key"),
                ("known_hosts", b"fixed host key"),
            ):
                path = ssh_dir / name
                path.write_bytes(content)
                path.chmod(0o600)

            helper_path = root / "fake-sudo"
            helper_source = f"#!{sys.executable}\n" + textwrap.dedent(f"""\
                import sys
                import time
                sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
                from tools import platform_cpu_diagnostic_plan as plan_tool
                plan = {plan!r}
                unit = {unit!r}
                target = {target!r}
                values = {pseudo_values!r}
                clock = {{"ms": plan["off_start_ms"] - 60_000}}
                real_sleep = time.sleep
                plan_tool.os.geteuid = lambda: 0
                plan_tool._capacity_plan_identity = lambda _run, _sha: (unit, target, plan)
                plan_tool._systemd_memory_max = lambda: plan_tool.SSR_CAPACITY_MEMORY_MAX_BYTES
                plan_tool._systemd_unit = lambda _service, **_kw: unit
                plan_tool._service_targets = lambda _service, _unit: [target]
                plan_tool._read_cgroup_pseudo = lambda path, **_kw: values[path.name]
                plan_tool.time.time_ns = lambda: clock["ms"] * 1_000_000
                def fast_forward(seconds):
                    clock["ms"] = min(plan["on_end_ms"], clock["ms"] + round(seconds * 1000))
                    # Apply the same 10× acceleration to the producer's
                    # sleep and the dispatcher's monotonic clock.
                    real_sleep(seconds / 10)
                plan_tool.time.sleep = fast_forward
                raise SystemExit(plan_tool.main(["memory-watch-stdin"]))
            """)
            ast.parse(helper_source, filename="generated-fake-sudo-helper.py")
            helper_path.write_text(helper_source, encoding="utf-8")
            helper_path.chmod(0o700)

            def dispatcher_source(
                *, timeout_seconds: int, output_cap: int,
                plan_payload: dict[str, object] | None = None,
            ) -> str:
                selected_plan = plan if plan_payload is None else plan_payload
                source = textwrap.dedent(f"""\
                    import sys
                    import time
                    sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
                    from tools import platform_workflow_remote_dispatch as dispatch
                    plan = {selected_plan!r}
                    real_monotonic = time.monotonic
                    dispatch_clock = [0.0]
                    dispatch.time.monotonic = lambda: dispatch_clock[0]
                    real_selector = dispatch.selectors.DefaultSelector
                    class FastSelector:
                        def __init__(self):
                            self._selector = real_selector()
                        def register(self, *args, **kwargs):
                            return self._selector.register(*args, **kwargs)
                        def unregister(self, *args, **kwargs):
                            return self._selector.unregister(*args, **kwargs)
                        def select(self, timeout=None):
                            before = real_monotonic()
                            events = self._selector.select(
                                None if timeout is None else timeout / 10
                            )
                            if timeout is not None:
                                dispatch_clock[0] += (real_monotonic() - before) * 10
                            return events
                        def close(self):
                            return self._selector.close()
                    dispatch.selectors.DefaultSelector = FastSelector
                    dispatch.time.time_ns = lambda: (plan["off_start_ms"] - 60_000) * 1_000_000
                    dispatch.SUDO = {str(helper_path)!r}
                    dispatch._trusted_python_helper = lambda _path: True
                    dispatch.CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS = {timeout_seconds}
                    dispatch.CAPACITY_MEMORY_WATCH_TIMEOUT_SECONDS_BY_WORKLOAD = {{
                        {typed_capacity_workload!r}: {timeout_seconds},
                    }}
                    dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP = {output_cap}
                    raise SystemExit(dispatch.main(["cpu-diagnostic-memory-watch"]))
                """)
                ast.parse(source, filename="generated-memory-watch-dispatcher.py")
                return source

            def run_dispatcher_direct(*, timeout_seconds: int, output_cap: int):
                request_payload = {
                    **request,
                    "observer_deadline_ms": (
                        plan["off_start_ms"] - 60_000 + timeout_seconds * 1_000
                    ),
                }
                return subprocess.run(
                    [sys.executable, "-c", dispatcher_source(
                        timeout_seconds=timeout_seconds, output_cap=output_cap,
                    )],
                    input=json.dumps(
                        request_payload, sort_keys=True, separators=(",", ":"),
                    ).encode("ascii") + b"\n", capture_output=True, check=False,
                    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                )

            def write_helper_output(output: bytes) -> None:
                fixture_source = f"#!{sys.executable}\n" + textwrap.dedent(f"""\
                    import sys
                    sys.stdin.buffer.read(4097)
                    sys.stdout.buffer.write({output!r})
                    sys.stdout.buffer.flush()
                """)
                ast.parse(fixture_source, filename="generated-malformed-memory-helper.py")
                helper_path.write_text(fixture_source, encoding="utf-8")
                helper_path.chmod(0o700)

            helper_row_prefix = remote_dispatch.CAPACITY_MEMORY_WATCH_ROW_PREFIX.encode("ascii")
            for helper_output_case, helper_output in (
                ("bare_json", b'{"schema":1}\n'),
                ("double_prefix", helper_row_prefix + helper_row_prefix + b'{"schema":1}\n'),
                ("malformed_prefixed_json", helper_row_prefix + b"not-json\n"),
            ):
                with self.subTest(helper_row=helper_output_case):
                    write_helper_output(helper_output)
                    malformed_child = run_dispatcher_direct(
                        timeout_seconds=130,
                        output_cap=remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP,
                    )
                    self.assertTrue(
                        malformed_child.stdout,
                        "malformed child produced no dispatcher marker; "
                        f"rc={malformed_child.returncode} stderr={malformed_child.stderr[:1000]!r}",
                    )
                    self.assertEqual(
                        malformed_child.returncode, 2,
                        f"generated dispatcher stderr={malformed_child.stderr[:1000]!r}",
                    )
                    marker_line = malformed_child.stdout.splitlines()[-1]
                    self.assertTrue(marker_line.startswith(
                        remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii"),
                    ))
                    marker = json.loads(
                        marker_line[len(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii")):],
                    )
                    self.assertEqual(marker, {
                        "schema": 1, "stage": "row_protocol", "reason": "malformed",
                    })

            helper_path.write_text(helper_source, encoding="utf-8")
            helper_path.chmod(0o700)

            full_dispatch = run_dispatcher_direct(
                # Keep this producer/dispatcher integration independent of
                # interpreter scheduling jitter at the production 207s cap;
                # the exact production cap is asserted above and elsewhere.
                timeout_seconds=225,
                output_cap=remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP,
            )
            self.assertEqual(
                full_dispatch.returncode, 0,
                f"full dispatcher stderr={full_dispatch.stderr[:1000]!r} "
                f"stdout_head={full_dispatch.stdout[:500]!r} "
                f"stdout_tail={full_dispatch.stdout[-1000:]!r}",
            )
            prefixed_rows = [
                line for line in full_dispatch.stdout.splitlines()
                if line.startswith(helper_row_prefix)
            ]
            self.assertEqual(len(prefixed_rows), expected_full_rows)
            self.assertEqual(len(prefixed_rows), len(full_dispatch.stdout.splitlines()))
            full_rows = [json.loads(line[len(helper_row_prefix):]) for line in prefixed_rows]
            sample_times = [row["sampled_at_ms"] for row in full_rows]
            self.assertEqual(sample_times[0], plan["off_start_ms"] - 60_000)
            self.assertEqual(sample_times[-1], plan["on_end_ms"])
            self.assertTrue(all(
                0 < later - earlier <= 250
                for earlier, later in zip(sample_times, sample_times[1:])
            ))
            full_dispatch_bytes = len(full_dispatch.stdout)
            self.assertGreater(full_dispatch_bytes, 131_072)
            self.assertLessEqual(
                full_dispatch_bytes, remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP,
            )

            with self.subTest(dispatcher_bound="old_timeout"):
                short_timeout = run_dispatcher_direct(
                    timeout_seconds=55,
                    output_cap=remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP,
                )
                self.assertTrue(
                    short_timeout.stdout,
                    "generated dispatcher produced no diagnostic stdout; "
                    f"rc={short_timeout.returncode} stderr={short_timeout.stderr[:1000]!r}",
                )
                self.assertEqual(short_timeout.returncode, 2)
                timeout_marker_line = short_timeout.stdout.splitlines()[-1]
                self.assertTrue(timeout_marker_line.startswith(
                    remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii"),
                ))
                timeout_marker = json.loads(
                    timeout_marker_line[
                        len(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii")):
                    ],
                )
                self.assertEqual(timeout_marker, {
                    "schema": 1, "stage": "watch_timeout", "reason": "timeout",
                })
                timed_rows = [
                    json.loads(line[len(helper_row_prefix):])
                    for line in short_timeout.stdout.splitlines()
                    if line.startswith(helper_row_prefix)
                ]
                self.assertTrue(timed_rows)
                timed_span_ms = timed_rows[-1]["sampled_at_ms"] - timed_rows[0]["sampled_at_ms"]
                self.assertGreater(timed_span_ms, 45_000)
                self.assertLess(timed_span_ms, 56_000)
            with self.subTest(dispatcher_bound="old_output_cap"):
                old_output_cap = run_dispatcher_direct(
                    timeout_seconds=130, output_cap=131_072,
                )
                self.assertTrue(
                    old_output_cap.stdout,
                    "generated dispatcher produced no diagnostic stdout; "
                    f"rc={old_output_cap.returncode} stderr={old_output_cap.stderr[:1000]!r}",
                )
                self.assertEqual(old_output_cap.returncode, 2)
                self.assertLessEqual(len(old_output_cap.stdout), 131_072)
                self.assertTrue(old_output_cap.stdout.startswith(b"CAPACITY_MEMORY_GUARD "))
                output_cap_marker_line = old_output_cap.stdout.splitlines()[-1]
                self.assertTrue(output_cap_marker_line.startswith(
                    remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii"),
                ))
                output_cap_marker = json.loads(
                    output_cap_marker_line[
                        len(remote_dispatch.CAPACITY_MEMORY_WATCH_ERROR_PREFIX.encode("ascii")):
                    ],
                )
                self.assertEqual(output_cap_marker, {
                    "schema": 1, "stage": "output_limit", "reason": "limit",
                })

            memory_watch_plan = {
                **plan,
                "workload": diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
                "on_end_ms": plan["on_start_ms"] + 20_000,
            }
            expected_memory_rows = (
                memory_watch_plan["on_end_ms"]
                - (memory_watch_plan["off_start_ms"] - 60_000)
            ) // interval_ms + 1
            memory_watch_helper_source = helper_source.replace(
                f"plan = {plan!r}", f"plan = {memory_watch_plan!r}",
            )
            self.assertNotEqual(memory_watch_helper_source, helper_source)
            helper_path.write_text(memory_watch_helper_source, encoding="utf-8")
            helper_path.chmod(0o700)
            full_dispatcher = dispatcher_source(
                timeout_seconds=130,
                output_cap=remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP,
                plan_payload=memory_watch_plan,
            )
            real_popen = subprocess.Popen

            def fake_ssh_popen(command, **kwargs):
                self.assertEqual(command[-1], "cpu-diagnostic-memory-watch")
                return real_popen([sys.executable, "-c", full_dispatcher], **kwargs)

            binding = {
                "run_id": run_id, "source_sha": source_sha, "app_target_sha": source_sha,
                "profile_digest": capacity_diagnostic.profile_digest(8),
                "external_run_id": "12345", "external_run_attempt": "1",
            }
            control_path = root / "capacity-control.json"
            watcher = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="example.invalid", ssh_user="tester",
                ssh_config=ssh_dir / "config", ssh_key=ssh_dir / "id_ed25519",
                control_path=control_path, binding=binding,
                run_id=run_id, source_sha=source_sha,
                expected_plan=(
                    memory_watch_plan["off_start_ms"],
                    memory_watch_plan["on_start_ms"],
                    memory_watch_plan["on_end_ms"],
                ),
                workload=diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            )
            memory_result = None
            with patch.object(capacity_diagnostic.subprocess, "Popen", side_effect=fake_ssh_popen):
                with self.subTest(memory_chain="full"):
                    try:
                        watcher.start()
                        self.assertGreaterEqual(watcher.samples, 1)
                        self.assertIsNotNone(watcher.thread)
                        watcher.thread.join(timeout=30)
                        self.assertFalse(watcher.thread.is_alive())
                    finally:
                        memory_result = watcher.stop()
                    self.assertEqual(
                        memory_result["status"], "complete",
                        f"parent report={memory_result!r}; child_rc="
                        f"{watcher.process.poll() if watcher.process is not None else None}",
                    )
                    self.assertEqual(memory_result["terminal_decision"], "complete")
                    self.assertEqual(memory_result["terminal_reason"], "none")
                    self.assertEqual(memory_result["samples"], expected_memory_rows)
                    self.assertGreater(watcher.total, 131_072)
                    self.assertLessEqual(watcher.total, capacity_diagnostic.REMOTE_WATCH_CAP)

            # The parent reader has the same cumulative-stream bound. Prove
            # it rejects this actual workload stream at a deliberately small
            # bound; the typed120 child stream above independently covers the
            # production 131072-byte limit.
            old_parent_watcher = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="example.invalid", ssh_user="tester",
                ssh_config=ssh_dir / "config", ssh_key=ssh_dir / "id_ed25519",
                control_path=root / "capacity-control-old-cap.json", binding=binding,
                run_id=run_id, source_sha=source_sha,
                expected_plan=(
                    memory_watch_plan["off_start_ms"],
                    memory_watch_plan["on_start_ms"],
                    memory_watch_plan["on_end_ms"],
                ),
                workload=diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            )
            with self.subTest(parent_bound="old_output_cap"):
                with (
                    patch.object(capacity_diagnostic, "REMOTE_WATCH_CAP", 1_024),
                    patch.object(capacity_diagnostic.subprocess, "Popen", side_effect=fake_ssh_popen),
                ):
                    try:
                        old_parent_watcher.start()
                    finally:
                        old_parent_result = old_parent_watcher.stop()
                self.assertEqual(
                    old_parent_result["status"], "incomplete",
                    f"parent report={old_parent_result!r}; child_rc="
                    f"{old_parent_watcher.process.poll() if old_parent_watcher.process is not None else None}",
                )
                self.assertEqual(old_parent_result["terminal_reason"], "observer_failed")
                self.assertGreater(old_parent_watcher.total, 1_024)
                maximum_rows = expected_full_rows
                parent_stream_bound = maximum_rows * (capacity_diagnostic.REMOTE_ROW_CAP + 1)
                helper_stream_bound = maximum_rows * (
                    remote_dispatch.CAPACITY_MEMORY_WATCH_LINE_CAP + 1
                )
                self.assertGreaterEqual(
                    remote_dispatch.CAPACITY_MEMORY_WATCH_OUTPUT_CAP, helper_stream_bound,
                )
                self.assertGreaterEqual(
                    capacity_diagnostic.REMOTE_WATCH_CAP, parent_stream_bound,
                )
                if memory_result is not None and memory_result.get("status") == "complete":
                    self.assertLess(old_parent_result["samples"], memory_result["samples"])

    def test_ssr_capacity_watch_rejects_non_root_before_reading_plan(self) -> None:
        with (
            patch.object(diagnostic_plan_tool.os, "geteuid", return_value=1000),
            patch.object(diagnostic_plan_tool, "_capacity_plan_identity") as plan_identity,
        ):
            with self.assertRaisesRegex(PlanError, "root identity required"):
                list(diagnostic_plan_tool.watch_capacity_memory(
                    Namespace(run_id="a" * 32, source_sha="b" * 40),
                ))
        plan_identity.assert_not_called()

    def test_ssr_capacity_watch_rejects_cross_workload_memory_request(self) -> None:
        plan = {
            "off_start_ms": 2_000, "off_end_ms": 22_000,
            "on_start_ms": 27_000, "on_end_ms": 47_000,
            "workload": diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
        }
        with (
            patch.object(diagnostic_plan_tool.os, "geteuid", return_value=0),
            patch.object(
                diagnostic_plan_tool, "_capacity_plan_identity",
                return_value=({}, {}, plan),
            ),
        ):
            with self.assertRaisesRegex(PlanError, "workload binding changed"):
                list(diagnostic_plan_tool.watch_capacity_memory(Namespace(
                    run_id="a" * 32, source_sha="b" * 40,
                    workload=diagnostic_plan_tool.CAPACITY_WORKLOAD,
                )))

    def test_ssr_capacity_remote_observation_maps_only_bound_abort_to_worker_control(self) -> None:
        binding = {
            "run_id": "a" * 32, "source_sha": "b" * 40,
            "app_target_sha": "c" * 40, "profile_digest": "d" * 64,
            "external_run_id": "12345", "external_run_attempt": "1",
        }
        with tempfile.TemporaryDirectory() as directory:
            control_path = Path(directory) / "capacity-control.json"
            watcher = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="host", ssh_user="user", ssh_config=Path("/tmp/config"),
                ssh_key=Path("/tmp/key"), control_path=control_path,
                binding=binding, run_id=binding["run_id"], source_sha=binding["app_target_sha"],
                expected_plan=(1_000, 26_000, 46_000),
            )
            row = {
                "schema": 1, "run_id": binding["run_id"],
                "source_sha": binding["app_target_sha"],
                "workload": capacity_diagnostic.WORKLOAD, "sequence": 1,
                "elapsed_ms": 0, "phase": "off", "sampled_at_ms": 1_000,
                "plan_off_start_ms": 1_000, "plan_on_start_ms": 26_000,
                "plan_on_end_ms": 46_000, "decision": "abort", "reason": "memory_floor",
                "memory_current_bytes": 805_306_368, "memory_peak_bytes": 810_000_000,
                "memory_max_bytes": 1_073_741_824,
                "memory_events_delta": {name: 0 for name in (
                    "low", "high", "max", "oom", "oom_kill", "oom_group_kill",
                )},
                "target_pid": 345, "target_start_ticks": 123,
                "target_invocation_id": "f" * 32, "identity_status": "complete",
            }
            watcher._accept(row)
            control = capacity_control.read_control(
                control_path, expected=binding, now_monotonic_ns=time.monotonic_ns(),
            )
            self.assertEqual(control["decision"], "abort")
            self.assertEqual(control["reason"], "memory_floor")
            self.assertEqual(watcher.stop()["status"], "complete")
            tampered = {**row, "sequence": 2, "source_sha": "e" * 40}
            with self.assertRaises(ValueError):
                watcher._accept(tampered)
            mismatched_window = {**row, "sequence": 2, "plan_on_start_ms": 27_000, "plan_on_end_ms": 47_000}
            with self.assertRaises(ValueError):
                watcher._accept(mismatched_window)

    def test_ssr_capacity_remote_identity_failure_preserves_typed_abort_reason(self) -> None:
        binding = {
            "run_id": "a" * 32, "source_sha": "b" * 40,
            "app_target_sha": "c" * 40, "profile_digest": "d" * 64,
            "external_run_id": "12345", "external_run_attempt": "1",
        }
        with tempfile.TemporaryDirectory() as directory:
            control_path = Path(directory) / "capacity-control.json"
            watcher = capacity_diagnostic._RemoteMemoryWatcher(
                ssh_host="host", ssh_user="user", ssh_config=Path("/tmp/config"),
                ssh_key=Path("/tmp/key"), control_path=control_path,
                binding=binding, run_id=binding["run_id"], source_sha=binding["app_target_sha"],
                expected_plan=(1_000, 26_000, 46_000),
            )
            row = {
                "schema": 1, "run_id": binding["run_id"],
                "source_sha": binding["app_target_sha"], "workload": capacity_diagnostic.WORKLOAD,
                "sequence": 1, "elapsed_ms": 0, "phase": "off", "sampled_at_ms": 1_000,
                "plan_off_start_ms": 1_000, "plan_on_start_ms": 26_000,
                "plan_on_end_ms": 46_000, "decision": "abort", "reason": "identity_changed",
                "memory_current_bytes": None, "memory_peak_bytes": None,
                "memory_max_bytes": None, "memory_events_delta": None,
                "target_pid": 345, "target_start_ticks": 123,
                "target_invocation_id": "f" * 32, "identity_status": "invalid",
            }
            watcher._accept(row)
            control = capacity_control.read_control(
                control_path, expected=binding, now_monotonic_ns=time.monotonic_ns(),
            )
            self.assertEqual(control["decision"], "abort")
            self.assertEqual(control["reason"], "identity_changed")
            self.assertEqual(watcher.stop()["terminal_reason"], "identity_changed")

    def test_ssr_capacity_parent_rejects_worker_report_binding_mutations(self) -> None:
        binding = {
            "run_id": "a" * 32, "source_sha": "b" * 40,
            "app_target_sha": "c" * 40, "profile_digest": "d" * 64,
            "external_run_id": "12345", "external_run_attempt": "1",
        }
        config = {
            "binding": binding, "manifest_sha256": "e" * 64,
            "manifest_bytes": 2048,
            "concurrency": 8, "on_start_ms": 26_000, "on_end_ms": 46_000,
            "workload": capacity_diagnostic.WORKLOAD,
            "fixture_kind": capacity_diagnostic.FIXTURE_KIND,
        }
        report = {
            "report_complete": True, "schema": 1,
            "workload": capacity_diagnostic.WORKLOAD,
            "fixture_kind": capacity_diagnostic.FIXTURE_KIND,
            **binding,
            "fixture_manifest_sha256": "e" * 64,
            "concurrency": 8, "actors": 8,
            "fixture_tournaments": 1, "fixture_users": 14,
            "fixture_manifest_bytes": 2048,
            "load_model": "closed_loop_best_effort", "window_ms": 20_000,
            "on_window_start_ms": 26_000, "on_window_end_ms": 46_000,
            "matrix_credit": False, "slo_credit": False,
            "diagnostic_credit": False, "namespace_closed": False,
            "status": "complete", "submitted": 40, "completed": 40,
            "max_inflight": 8, "response_bytes_total": 8192,
            "observed_duration_ms": 20_000,
            "http_status_counts": {"200": 40}, "error_counts": {},
            "latency_ms": {"sample_count": 40, "p50": 10.0, "p95": 20.0, "p99": 25.0, "max": 30.0},
            "off_probe": {"submitted": 8, "completed": 8, "http_status": 200},
            "process_cpu_windows": [
                {"window": name, "status": "complete", "cpu_ns": 4_000_000_000,
                 "elapsed_ns": 20_000_000_000, "cores": 0.2}
                for name in ("off", "on")
            ],
            "resource_abort_reason": None, "passed": True,
            "generator_cpu_evidence": "measured",
            "server_capacity_claim": None,
            "server_capacity_claim_reason": "resource_correlation_not_provided",
        }
        def through_worker_entry(
            callback_report: dict[str, object],
        ) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                report_path = root / "worker-report.json"
                config_path = root / "worker-config.json"
                config_path.write_text(
                    json.dumps({"worker_report_path": str(report_path)}),
                    encoding="utf-8",
                )
                with patch.object(
                    capacity_diagnostic.load_runtime, "_set_parent_death_signal",
                ):
                    return_code = capacity_diagnostic.load_runtime.worker_entry(
                        lambda _config: callback_report,
                        config_path=config_path,
                    )
                self.assertEqual(
                    return_code,
                    0 if callback_report.get("passed") is True else 1,
                )
                return json.loads(report_path.read_text(encoding="utf-8"))

        html_binding = {
            **binding,
            "profile_digest": capacity_diagnostic.profile_digest(
                64, capacity_diagnostic.HTML_WORKLOAD,
            ),
        }
        html_config = {
            **config,
            "binding": html_binding,
            "workload": capacity_diagnostic.HTML_WORKLOAD,
            "fixture_kind": capacity_diagnostic.HTML_FIXTURE_KIND,
            "concurrency": 64,
        }
        joined_ids = [
            f"{candidate:032x}"
            for candidate in range(1, 10_000)
            if capacity_diagnostic._ssr_join_id_is_eligible("a" * 32, f"{candidate:032x}")
        ][:40]
        self.assertEqual(len(joined_ids), 40)
        request_results = [SimpleNamespace(
            started_at_utc="1970-01-01T00:00:30+00:00",
            finished_at_utc=(
                "1970-01-01T00:00:45+00:00" if index < 20
                else "1970-01-01T00:00:47+00:00"
            ),
            cf_ray=f"edge-{index}", ssr_request_id=request_id,
        ) for index, request_id in enumerate(joined_ids)]
        selected_results, join_evidence = capacity_diagnostic._phase_request_window_evidence(
            request_results, start_ms=26_000, end_ms=46_000, run_id="a" * 32,
        )
        self.assertEqual(len(selected_results), 40)
        self.assertEqual(join_evidence["drain_completed_after_window_count"], 20)
        self.assertEqual(
            capacity_diagnostic._plan_expiry_ms(capacity_diagnostic.HTML_WORKLOAD, 46_000),
            61_000,
        )
        self.assertEqual(
            diagnostic_plan_tool._plan_expiry_ms(
                46_000, diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            ),
            61_000,
        )
        html_report = through_worker_entry({
            **report,
            **capacity_diagnostic.profile_payload(64, capacity_diagnostic.HTML_WORKLOAD),
            **html_binding,
            "actors": 14,
            "concurrency": 64,
            "max_inflight": 64,
            "off_probe": {"submitted": 64, "completed": 64, "http_status": 200},
            "request_window_evidence": join_evidence,
            "client_join_request_ids": joined_ids,
            "failure_evidence": capacity_diagnostic._failure_evidence(),
            "client_failure_targets": {
                "failure_count": 0, "records_truncated": False, "records": [],
            },
            "actual_on_request_started_at_utc": "1970-01-01T00:00:30+00:00",
            "actual_on_request_finished_at_utc": "1970-01-01T00:00:47+00:00",
            "failure_evidence_status": "available",
        })
        self.assertTrue(capacity_diagnostic._phase_request_window_evidence_is_closed(
            html_report["request_window_evidence"], start_ms=26_000, end_ms=46_000,
        ))
        self.assertEqual(
            html_report["client_join_request_ids"],
            capacity_diagnostic._selected_ssr_join_request_ids(request_results, "a" * 32),
        )
        self.assertTrue(capacity_diagnostic._worker_report_matches(html_report, html_config))
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {key: value for key, value in html_report.items() if key != "client_join_request_ids"},
            html_config,
        ))
        ineligible_id = next(
            f"{candidate:032x}"
            for candidate in range(10_000, 20_000)
            if not capacity_diagnostic._ssr_join_id_is_eligible("a" * 32, f"{candidate:032x}")
        )
        wrong_run_ids = sorted([*joined_ids[:-1], ineligible_id])
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**html_report, "client_join_request_ids": wrong_run_ids}, html_config,
        ))
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**html_report, "workload": capacity_diagnostic.WORKLOAD}, html_config,
        ))

        report = through_worker_entry(report)
        self.assertTrue(capacity_diagnostic._worker_report_matches(report, config))
        control_abort = {
            **report,
            "status": "incomplete",
            "passed": False,
            "resource_abort_reason": "control_file_invalid",
            "control_failure_reason": "stale",
        }
        self.assertTrue(capacity_diagnostic._worker_report_matches(control_abort, config))
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**control_abort, "control_failure_reason": "untrusted text"}, config,
        ))
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**control_abort, "resource_abort_reason": "memory_event"}, config,
        ))
        classified_off_results = (
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, 50.0, True, 1,
                html_content_type_ok=True, html_page_marker_ok=True,
            ), "success", "2xx"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 503, 50.0, False, 1,
                error_kind="unexpected_status",
            ), "http_status", "5xx"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, 50.0, False, 1,
                html_content_type_ok=False, html_page_marker_ok=True,
            ), "content_type", "2xx"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, 50.0, False, 1,
                html_content_type_ok=True, html_page_marker_ok=False,
            ), "page_marker", "2xx"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 0, 5_100.0, False, 0,
                error_kind="TimeoutError",
            ), "request_error", "unknown"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, 5_001.0, True, 1,
                html_content_type_ok=True, html_page_marker_ok=True,
            ), "response_over_5s", "2xx"),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, float("nan"), True, 1,
                html_content_type_ok=True, html_page_marker_ok=True,
            ), "invalid_result", None),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, float("inf"), True, 1,
                html_content_type_ok=True, html_page_marker_ok=True,
            ), "invalid_result", None),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 503, float("inf"), False, 1,
                error_kind="unexpected_status",
            ), "invalid_result", None),
            (external_load.RequestResult(
                "off", "GET", "/fixture", 200, 10**1000, True, 1,
                html_content_type_ok=True, html_page_marker_ok=True,
            ), "invalid_result", None),
        )
        for result, expected_reason, expected_status_class in classified_off_results:
            with self.subTest(reason=expected_reason):
                reason, status_class, _elapsed = capacity_diagnostic._classify_off_probe_result(
                    result,
                )
                self.assertEqual((reason, status_class), (expected_reason, expected_status_class))
        self.assertEqual(
            capacity_diagnostic._classify_off_probe_result(None),
            ("invalid_result", None, None),
        )
        invalid_timing_projection = {
            "submitted": 1, "completed": 0, "http_status": None,
            "diagnostics": {
                "reason_counts": {
                    "success": 0, "request_error": 0, "http_status": 0,
                    "content_type": 0, "page_marker": 0, "response_over_5s": 0,
                    "future_timeout": 0, "future_exception": 0,
                    "barrier_failed": 0, "invalid_result": 1,
                },
                "status_classes": {
                    "1xx": 0, "2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "unknown": 0,
                },
                "http_status_counts": {},
                "max_elapsed_ms": None, "batch_elapsed_ms": 1,
                "batch_over_11s": 0,
            },
        }
        self.assertTrue(capacity_diagnostic._valid_off_probe(
            invalid_timing_projection, submitted_limit=1, status="incomplete",
            resource_abort_reason="off_probe_failed",
        ))
        invalid_timing_projection["diagnostics"]["status_classes"]["2xx"] = 1
        self.assertFalse(capacity_diagnostic._valid_off_probe(
            invalid_timing_projection, submitted_limit=1, status="incomplete",
            resource_abort_reason="off_probe_failed",
        ))
        off_probe_diagnostics = {
            "reason_counts": {
                "success": 6, "request_error": 0, "http_status": 2,
                "content_type": 0, "page_marker": 0, "response_over_5s": 0,
                "future_timeout": 0, "future_exception": 0,
                "barrier_failed": 0, "invalid_result": 0,
            },
            "status_classes": {
                "1xx": 0, "2xx": 6, "3xx": 0, "4xx": 1, "5xx": 1, "unknown": 0,
            },
            "http_status_counts": {"200": 6, "401": 1, "503": 1},
            "max_elapsed_ms": 5_020, "batch_elapsed_ms": 6_200,
            "batch_over_11s": 0,
        }
        failed_off_probe = through_worker_entry({
            **report, "status": "incomplete", "passed": False,
            "resource_abort_reason": "off_probe_failed",
            "off_probe": {
                "submitted": 8, "completed": 8, "http_status": None,
                "diagnostics": off_probe_diagnostics,
            },
        })
        self.assertTrue(capacity_diagnostic._worker_report_matches(failed_off_probe, config))
        bad_off_probe_diagnostics = {
            **off_probe_diagnostics,
            "reason_counts": {**off_probe_diagnostics["reason_counts"], "http_status": 0},
        }
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**failed_off_probe, "off_probe": {
                **failed_off_probe["off_probe"], "diagnostics": bad_off_probe_diagnostics,
            }}, config,
        ))
        bad_http_status_counts = json.loads(json.dumps(failed_off_probe))
        bad_http_status_counts["off_probe"]["diagnostics"]["http_status_counts"] = {
            "200": 8,
        }
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            bad_http_status_counts, config,
        ))
        self.assertFalse(capacity_diagnostic._worker_report_matches(
            {**report, "off_probe": {
                **report["off_probe"], "diagnostics": off_probe_diagnostics,
            }}, config,
        ))
        for mutation in (
            {**report, "worker_report_schema": 999},
            {key: value for key, value in report.items() if key != "partial_work"},
            {**report, "partial_work": 0},
            {**report, "unknown_envelope_field": False},
            {**report, "status": []},
            {**report, "error_counts": {"private identity leaked": 1}},
            {**report, "http_status_counts": {"200": 39}},
            {**report, "partial_work": True},
            {**report, "inflight_unknown": True},
        ):
            with self.subTest(envelope=mutation):
                self.assertFalse(
                    capacity_diagnostic._worker_report_matches(mutation, config)
                )
        callback_abort = capacity_diagnostic._incomplete_report(
            config,
            binding,
            "observer_failed",
            submitted=0,
            completed=0,
            observed_duration_ms=0,
            manifest_sha256="e" * 64,
        )
        self.assertFalse(capacity_diagnostic._worker_report_matches(callback_abort, config))
        pre_request_abort = through_worker_entry(callback_abort)
        self.assertEqual(pre_request_abort["observed_duration_ms"], 0)
        self.assertIn("request_window_evidence", pre_request_abort)
        self.assertNotIn("client_join_request_ids", pre_request_abort)
        self.assertTrue(
            capacity_diagnostic._worker_report_matches(pre_request_abort, config)
        )
        malformed_pre_request_abort = {
            key: value for key, value in pre_request_abort.items()
            if key != "observed_duration_ms"
        }
        self.assertFalse(
            capacity_diagnostic._worker_report_matches(
                malformed_pre_request_abort, config,
            )
        )
        measured_abort = through_worker_entry(
            capacity_diagnostic._incomplete_report(
                config,
                binding,
                "worker_error",
                submitted=0,
                completed=0,
                observed_duration_ms=1_234,
                manifest_sha256="e" * 64,
            )
        )
        self.assertEqual(measured_abort["observed_duration_ms"], 1_234)
        self.assertTrue(capacity_diagnostic._worker_report_matches(measured_abort, config))
        self.assertEqual(
            capacity_diagnostic._generator_cpu_evidence_status(report["process_cpu_windows"]),
            "measured",
        )
        one_probe = json.loads(json.dumps(report))
        one_probe["off_probe"] = {"submitted": 1, "completed": 1, "http_status": 200}
        self.assertFalse(capacity_diagnostic._worker_report_matches(one_probe, config))
        for key, value in (
            ("source_sha", "f" * 40), ("app_target_sha", "f" * 40),
            ("external_run_id", "54321"), ("external_run_attempt", "2"),
            ("run_id", "f" * 32), ("profile_digest", "f" * 64),
            ("fixture_manifest_sha256", "f" * 64), ("concurrency", 16),
            ("on_window_end_ms", 46_001),
        ):
            with self.subTest(field=key):
                self.assertFalse(capacity_diagnostic._worker_report_matches(
                    {**report, key: value}, config,
                ))

        incomplete_cpu = json.loads(json.dumps(report))
        incomplete_cpu["process_cpu_windows"][1] = {
            "window": "on", "status": "incomplete", "cpu_ns": None,
            "elapsed_ns": None, "cores": None,
        }
        incomplete_cpu["generator_cpu_evidence"] = "incomplete"
        self.assertEqual(
            capacity_diagnostic._generator_cpu_evidence_status(
                incomplete_cpu["process_cpu_windows"],
            ),
            "incomplete",
        )
        self.assertTrue(capacity_diagnostic._worker_report_matches(incomplete_cpu, config))
        missing_cpu = {key: value for key, value in report.items() if key != "process_cpu_windows"}
        missing_cpu["generator_cpu_evidence"] = "incomplete"
        self.assertTrue(capacity_diagnostic._worker_report_matches(missing_cpu, config))
        self.assertEqual(
            capacity_diagnostic.evaluate_capacity_report(
                {"not": "a full report"}, source_sha="b" * 40,
                app_target_sha="c" * 40, run_id="12345", attempt="1",
                manifest_sha256="e" * 64,
            ),
            "INVALID",
        )

        start = {
            "target_ns": 1_000_000_000, "wall_before_ns": 999_999_990,
            "wall_after_ns": 1_000_000_010, "mono_before_ns": 5_000_000_000,
            "mono_after_ns": 5_000_000_010, "cpu_ns": 1_000_000_000,
        }
        end = {
            "target_ns": 21_000_000_000, "wall_before_ns": 20_999_999_990,
            "wall_after_ns": 21_000_000_010, "mono_before_ns": 25_000_000_000,
            "mono_after_ns": 25_000_000_010, "cpu_ns": 5_000_000_000,
        }
        self.assertEqual(
            capacity_diagnostic._cpu_window_row("off", start, end),
            {"window": "off", "status": "complete", "cpu_ns": 4_000_000_000,
             "elapsed_ns": 20_000_000_000, "cores": 0.2},
        )
        late_end = {**end, "wall_before_ns": 21_300_000_000,
                    "wall_after_ns": 21_300_000_020}
        self.assertEqual(
            capacity_diagnostic._cpu_window_row("on", start, late_end),
            {"window": "on", "status": "incomplete", "cpu_ns": None,
             "elapsed_ns": None, "cores": None},
        )
        self.assertFalse(capacity_diagnostic._valid_cpu_window_rows([
            capacity_diagnostic._cpu_window_row("off", start, end),
            {"window": "on", "status": "complete", "cpu_ns": 200_000_000,
             "elapsed_ns": 1_000_000_000, "cores": 0.2},
        ]))

    def test_ssr_capacity_remote_complete_cannot_end_local_window_early(self) -> None:
        self.assertEqual(
            capacity_diagnostic._guard_reason_for_local_window(
                "window_complete", local_window_end_monotonic=20.0, now_monotonic=19.999,
            ),
            "observer_timing_error",
        )
        self.assertEqual(
            capacity_diagnostic._guard_reason_for_local_window(
                "window_complete", local_window_end_monotonic=20.0, now_monotonic=20.0,
            ),
            "window_complete",
        )
        self.assertIsNone(capacity_diagnostic._guard_reason_for_local_window(
            None, local_window_end_monotonic=20.0, now_monotonic=19.0,
        ))

    def test_ssr_parent_plan_refusal_preserves_closed_failure_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            ssh_dir = root / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            manifest_path = root / "manifest.json"
            report_path = root / "report.json"
            manifest_raw = b"fixture manifest\n"
            manifest = {
                "runner_sha": "a" * 40,
                "app_target_sha": "b" * 40,
                "tournaments": [{"user_count": 14}],
            }
            actors = [object() for _ in range(14)]

            def fake_ssh_plan(_args, _host, _user, _config, _key, payload, lifecycle, **_kwargs):
                if payload["operation"] == "prepare":
                    lifecycle.update({
                        "plan_prepare_status": "refused",
                        "plan_prepare_refusal_class": "ValueError",
                        "prepare_transport": {
                            "stage": "complete", "return_code": 2,
                            "stdout_shape": "refusal_marker", "child_state": "reaped",
                        },
                    })
                    return False, None, None
                lifecycle.update({
                    "plan_cleanup_status": "complete",
                    "plan_cleanup_refusal_class": "none",
                    "cleanup_transport": {
                        "stage": "complete", "return_code": 0,
                        "stdout_shape": "summary_marker", "child_state": "reaped",
                    },
                })
                return True, None, {"service_count": 0}

            args = Namespace(
                source_sha="a" * 40, app_target_sha="b" * 40,
                external_run_id="12345", external_run_attempt="1",
                concurrency=8, report=str(report_path),
                ssh_config=str(ssh_dir / "config"), ssh_key=str(ssh_dir / "id_ed25519"),
                manifest=str(manifest_path), ssh_host="example.test", ssh_user="deploy",
            )
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(cpu_pair, "_ssh_plan", side_effect=fake_ssh_plan) as ssh_plan,
            ):
                receipt = capacity_diagnostic._parent_run(args)
                self.assertEqual(ssh_plan.call_count, 1)

            self.assertIsNotNone(capacity_diagnostic._project_parent_failure_receipt(receipt))
            self.assertEqual(receipt["status"], "incomplete")
            self.assertEqual(receipt["stage"], "remote_plan_prepare")
            self.assertEqual(receipt["error_class"], "ValueError")
            self.assertEqual(receipt["plan_prepare_status"], "refused")
            self.assertEqual(receipt["plan_prepare_refusal_class"], "ValueError")
            self.assertEqual(receipt["ssh_prepare_transport"], {
                "stage": "complete", "return_code": 2,
                "stdout_shape": "refusal_marker", "child_state": "reaped",
            })
            self.assertEqual(receipt["plan_cleanup_status"], "not_attempted")
            self.assertEqual(receipt["remote_plan_cleanup"], "not_attempted")
            self.assertFalse(receipt["namespace_closed"])
            self.assertFalse(receipt["passed"])
            self.assertFalse(receipt["diagnostic_credit"])
            refusal_report_path = root / "parent-refusal-report.json"
            refusal_fingerprint_path = root / "failure-fingerprint.json"
            refusal_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                patch.object(cpu_pair, "_ssh_plan", side_effect=fake_ssh_plan),
                redirect_stdout(refusal_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(refusal_report_path),
                    "--failure-report", str(refusal_fingerprint_path),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            refusal_marker = json.loads(refusal_stdout.getvalue())
            self.assertEqual(refusal_marker["parent_phase"], "remote_plan_prepare")
            self.assertEqual(refusal_marker["parent_error_class"], "ValueError")
            self.assertEqual(refusal_marker["parent_return_code"], 2)
            self.assertEqual(refusal_marker["plan_prepare_status"], "refused")
            self.assertEqual(refusal_marker["plan_cleanup_status"], "not_attempted")
            self.assertEqual(
                refusal_marker["plan_prepare_refusal_class"], "ValueError",
            )
            self.assertEqual(refusal_marker["remote_plan_cleanup"], "not_attempted")
            self.assertFalse(refusal_marker["namespace_closed"])
            self.assertFalse(refusal_marker["diagnostic_credit"])
            refusal_fingerprint = json.loads(
                refusal_fingerprint_path.read_text(encoding="ascii")
            )
            self.assertEqual(refusal_fingerprint["parent_error_class"], "ValueError")
            self.assertEqual(refusal_fingerprint["parent_exit_code"], 2)
            self.assertEqual(
                refusal_fingerprint["parent_exit_code_basis"],
                "derived_from_passed_outcome",
            )
            self.assertFalse(refusal_fingerprint["passed"])
            self.assertFalse(refusal_fingerprint["diagnostic_credit"])
            observer_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                {
                    "status": "incomplete", "passed": False,
                    "namespace_closed": False, "runner_headroom": {
                        "status": "unknown", "reason": "runner_snapshot_unavailable",
                    },
                },
                args=Namespace(
                    source_sha="a" * 40, app_target_sha="b" * 40,
                    external_run_id="12345", external_run_attempt="1",
                    concurrency=8, workload=capacity_diagnostic.HTML_WORKLOAD,
                ),
                stage_state={
                    "memory_observer_failure": {
                        "failure_stage": "first_row_read",
                        "error_class": "TimeoutError",
                        "remote_failure_stage": "helper_spawn",
                        "remote_failure_reason": "spawn_error",
                    },
                },
            )
            self.assertEqual(observer_fingerprint["memory_observer_failure"], {
                "stage": "first_row_read", "error_class": "TimeoutError",
                "remote_stage": "helper_spawn", "remote_reason": "spawn_error",
            })
            self.assertFalse(observer_fingerprint["namespace_closed"])
            self.assertFalse(observer_fingerprint["diagnostic_credit"])
            self.assertNotIn("example.test", json.dumps(observer_fingerprint))
            self.assertNotIn("example.test", refusal_stdout.getvalue())
            self.assertNotIn(str(root), refusal_stdout.getvalue())
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                receipt, source_sha="a" * 40, app_target_sha="b" * 40,
                run_id="12345", attempt="1",
                manifest_sha256=hashlib.sha256(manifest_raw).hexdigest(),
            ), "INVALID")
            bad_profile_binding = {**receipt, "profile_digest": "0" * 64}
            self.assertIsNone(capacity_diagnostic._project_parent_failure_receipt(
                bad_profile_binding
            ))
            serialized = json.dumps(receipt, sort_keys=True)
            self.assertNotIn("example.test", serialized)
            self.assertNotIn(str(root), serialized)
            self.assertNotIn("argv", serialized)

            input_path = root / "input.json"
            output_path = root / "sanitized.json"
            capacity_diagnostic._write_report(input_path, receipt)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=input_path, output_path=output_path,
                    manifest_path=manifest_path, source_sha="a" * 40,
                    app_target_sha="b" * 40, run_id="12345", attempt="1",
                ), "INVALID")
            public = json.loads(output_path.read_text(encoding="ascii"))
            self.assertEqual(public, receipt)
            self.assertEqual(stat.S_IMODE(output_path.stat().st_mode), 0o600)

            def fake_unknown_prepare(_args, _host, _user, _config, _key, payload, lifecycle, **_kwargs):
                self.assertEqual(payload["operation"], "prepare")
                lifecycle.update({
                    "closed": False,
                    "plan_prepare_status": "transport_failed",
                    "plan_prepare_refusal_class": "none",
                    "prepare_transport": {
                        "stage": "timeout", "return_code": None,
                        "stdout_shape": "none", "child_state": "unknown",
                    },
                })
                return False, None, None

            cli_output_path = root / "main-report.json"
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(cpu_pair, "_ssh_plan", side_effect=fake_unknown_prepare) as unknown_ssh,
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(cli_output_path),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            unknown_ssh.assert_called_once()
            unknown_receipt = json.loads(cli_output_path.read_text(encoding="ascii"))
            self.assertEqual(stat.S_IMODE(cli_output_path.stat().st_mode), 0o600)
            self.assertEqual(unknown_receipt["plan_cleanup_status"], "not_attempted")
            self.assertEqual(unknown_receipt["remote_plan_cleanup"], "failed")
            self.assertEqual(unknown_receipt["profile_digest"], capacity_diagnostic.profile_digest(8))
            self.assertEqual(unknown_receipt["ssh_cleanup_transport"], {
                "stage": "not_started", "return_code": None,
                "stdout_shape": "none", "child_state": "unknown",
            })
            self.assertFalse(unknown_receipt["namespace_closed"])
            self.assertEqual(unknown_receipt["stage"], "remote_plan_prepare")

            early_report_path = root / "manifest-read-report.json"
            early_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    side_effect=ValueError("private manifest parse detail"),
                ),
                redirect_stdout(early_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(early_report_path),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            early_receipt = json.loads(early_report_path.read_text(encoding="ascii"))
            self.assertEqual(early_receipt["stage"], "manifest_read")
            self.assertEqual(early_receipt["error_class"], "ValueError")
            self.assertIsNone(early_receipt["fixture_manifest_sha256"])
            self.assertNotIn("private manifest parse detail", early_stdout.getvalue())
            self.assertNotIn(str(root), early_report_path.read_text(encoding="ascii"))
            sanitized_early = root / "manifest-read-sanitized.json"
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=early_report_path, output_path=sanitized_early,
                    manifest_path=manifest_path, source_sha="a" * 40,
                    app_target_sha="b" * 40, run_id="12345", attempt="1",
                ), "INVALID")
            sanitized_receipt = json.loads(sanitized_early.read_text(encoding="ascii"))
            self.assertEqual(
                sanitized_receipt["fixture_manifest_sha256"],
                hashlib.sha256(manifest_raw).hexdigest(),
            )

            worker_report_path = root / "worker-failure-report.json"
            prepared_run_ids: list[str] = []

            def fake_prepare_plan(*, lifecycle, run_id, workload, **_kwargs):
                prepared_run_ids.append(run_id)
                on_window_ms = diagnostic_plan_tool.ON_WINDOW_MS_BY_WORKLOAD[workload]
                on_end_ms = 125_000 + on_window_ms
                lifecycle.update({
                    "closed": True, "plan_prepare_status": "prepared",
                    "plan_prepare_refusal_class": "none",
                    "prepare_transport": {
                        "stage": "complete", "return_code": 0,
                        "stdout_shape": "prepared_marker", "child_state": "reaped",
                    },
                })
                return ({
                    "release_slug": "release-test", "off_start_ms": 100_000,
                    "off_end_ms": 120_000, "on_start_ms": 125_000,
                    "on_end_ms": on_end_ms,
                    "expires_at_ms": capacity_diagnostic._plan_expiry_ms(
                        workload, on_end_ms,
                    ),
                    "remote_clock_lag_bound_ms": 33_000,
                }, lifecycle)

            def fake_cleanup(_args, _host, _user, _config, _key, payload, lifecycle, **_kwargs):
                self.assertEqual(payload["operation"], "cleanup")
                lifecycle.update({
                    "plan_cleanup_status": "complete",
                    "plan_cleanup_refusal_class": "none",
                    "cleanup_transport": {
                        "stage": "complete", "return_code": 0,
                        "stdout_shape": "summary_marker", "child_state": "reaped",
                    },
                })
                return True, None, {"service_count": 0}

            worker_stdout = io.StringIO()
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare_plan),
                patch.object(capacity_diagnostic, "run_isolated_capacity_worker", side_effect=RuntimeError("private worker detail")),
                patch.object(cpu_pair, "_ssh_plan", side_effect=fake_cleanup) as cleanup_ssh,
                redirect_stdout(worker_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(worker_report_path),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            worker_failure = json.loads(worker_report_path.read_text(encoding="ascii"))
            self.assertEqual(worker_failure["stage"], "worker_supervision")
            self.assertEqual(worker_failure["error_class"], "RuntimeError")
            self.assertEqual(worker_failure["plan_cleanup_status"], "not_attempted")
            self.assertEqual(worker_failure["remote_plan_cleanup"], "failed")
            self.assertFalse(worker_failure["namespace_closed"])
            cleanup_ssh.assert_not_called()
            self.assertNotIn("private worker detail", worker_stdout.getvalue())
            self.assertNotIn(str(root), worker_report_path.read_text(encoding="ascii"))

            events: list[tuple[str, int | None, str | None]] = []
            expected_cleanup_workload: list[str] = []

            def fake_closed_worker(**_kwargs):
                return {
                    "namespace_closed": True,
                    "worker": {}, "runner_headroom": {},
                }

            def fake_wait(expiry_ms: int, *, workload, **clock_anchor) -> None:
                events.append(("wait", expiry_ms, workload))

            def fake_exact_cleanup(*, run_id, lifecycle, workload, **_kwargs):
                self.assertEqual(run_id, prepared_run_ids[-1])
                self.assertEqual(workload, expected_cleanup_workload[-1])
                events.append(("cleanup", None, workload))
                lifecycle.update({
                    "plan_cleanup_status": "complete",
                    "plan_cleanup_refusal_class": "none",
                    "cleanup_transport": {
                        "stage": "complete", "return_code": 0,
                        "stdout_shape": "summary_marker", "child_state": "reaped",
                    },
                })
                return True, {}

            for workload in (
                capacity_diagnostic.WORKLOAD,
                diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD,
                diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
            ):
                expected_cleanup_workload.append(workload)
                closed_args = Namespace(**vars(args))
                closed_args.workload = workload
                if workload != capacity_diagnostic.WORKLOAD:
                    closed_args.concurrency = 32
                on_end_ms = 125_000 + diagnostic_plan_tool.ON_WINDOW_MS_BY_WORKLOAD[workload]
                expires_at_ms = capacity_diagnostic._plan_expiry_ms(workload, on_end_ms)
                with (
                    patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                    patch.object(capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare_plan),
                    patch.object(capacity_diagnostic, "run_isolated_capacity_worker", side_effect=fake_closed_worker),
                    patch.object(capacity_diagnostic, "_wait_for_remote_plan_expiry", side_effect=fake_wait),
                    patch.object(capacity_diagnostic, "_cleanup_remote_capacity_plan", side_effect=fake_exact_cleanup) as exact_cleanup,
                ):
                    closed_outcome = capacity_diagnostic._parent_run(closed_args)
                self.assertEqual(events[-2:], [
                    ("wait", expires_at_ms, workload),
                    ("cleanup", None, workload),
                ])
                exact_cleanup.assert_called_once()
                self.assertTrue(closed_outcome["namespace_closed"])
                self.assertEqual(closed_outcome["remote_plan_cleanup"], "complete")

            fake_monotonic = [50.0]

            def advance(seconds: float) -> None:
                fake_monotonic[0] += seconds

            with (
                patch.object(capacity_diagnostic.time, "time_ns", return_value=9_999_999_999_000_000) as wall_clock,
                patch.object(capacity_diagnostic.time, "monotonic", side_effect=lambda: fake_monotonic[0]),
                patch.object(capacity_diagnostic.time, "sleep", side_effect=advance) as fake_sleep,
            ):
                capacity_diagnostic._wait_for_remote_plan_expiry(
                    1_097_000, workload=capacity_diagnostic.WORKLOAD,
                    plan_created_at_ms=1_000_000,
                    plan_created_monotonic=50.0,
                )
            self.assertLessEqual(sum(call.args[0] for call in fake_sleep.call_args_list), 106.1)
            wall_clock.assert_not_called()

            simulated_wait = sum(call.args[0] for call in fake_sleep.call_args_list)
            self.assertLessEqual(simulated_wait, capacity_diagnostic.PLAN_EXPIRY_WAIT_LIMIT_MS / 1000)

            fake_monotonic[0] = 157.0
            with (
                patch.object(capacity_diagnostic.time, "time_ns", return_value=0) as wall_clock,
                patch.object(
                    capacity_diagnostic.time, "monotonic",
                    side_effect=lambda: fake_monotonic[0],
                ),
                patch.object(capacity_diagnostic.time, "sleep") as no_sleep,
            ):
                capacity_diagnostic._wait_for_remote_plan_expiry(
                    1_097_000, workload=capacity_diagnostic.WORKLOAD,
                    plan_created_at_ms=1_000_000,
                    plan_created_monotonic=50.0,
                )
            no_sleep.assert_not_called()
            wall_clock.assert_not_called()

            producer_report = root / "namespace-open-parent-report.json"
            sanitized_report = root / "namespace-open-sanitized.json"
            worker_source_binding = {
                "schema": 1,
                "binding_mode": "verified-noop",
                "runner_sha": "a" * 40,
                "app_target_sha": "b" * 40,
                "baseline_identity": {
                    "schema": 1,
                    "source_sha": "b" * 40,
                    "release_slug": "gha-123456-2-bbbbbbbbbbbb",
                    "release_json_sha256": "c" * 64,
                    "current_link_dev": 1,
                    "current_link_ino": 2,
                    "release_dev": 1,
                    "release_ino": 3,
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
            from tools.platform_noop_source_binding import validate_source_binding_handoff

            worker_source_binding = validate_source_binding_handoff(
                worker_source_binding,
                expected_runner_sha="a" * 40,
                expected_app_target_sha="b" * 40,
                expected_security_run_id="234567",
                expected_security_attempt="1",
                expected_autodeploy_run_id="345678",
                expected_autodeploy_attempt="3",
                expected_deploy_run_id="123456",
                expected_deploy_attempt="2",
                expected_artifact_id="456789",
                expected_artifact_name=(
                    "platform-production-noop-source-receipt-123456-2"
                ),
                expected_artifact_digest="sha256:" + "e" * 64,
            )
            worker_source_binding_raw = json.dumps(
                worker_source_binding,
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            worker_source_binding_env = {
                "SOURCE_GIT_SHA": "a" * 40,
                "APP_TARGET_SHA": "b" * 40,
                "SOURCE_BINDING_BASE64": base64.b64encode(
                    worker_source_binding_raw,
                ).decode("ascii"),
                "SOURCE_BINDING_SHA256": hashlib.sha256(
                    worker_source_binding_raw,
                ).hexdigest(),
            }
            composite_manifest = {
                **manifest,
                "source_binding": worker_source_binding,
                "source_binding_sha256": worker_source_binding_env[
                    "SOURCE_BINDING_SHA256"
                ],
            }
            with (
                patch.dict(os.environ, worker_source_binding_env),
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, composite_manifest, actors),
                ),
                patch.object(capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare_plan),
                patch.object(
                    capacity_diagnostic.load_runtime, "run_supervised",
                    return_value=SimpleNamespace(
                        namespace_closed=False, reason="namespace_unavailable",
                        worker_started=False, worker_exited=False,
                        returncode=None, signal=None,
                        startup_failure_stage="unknown",
                        namespace_ready_failure_stage="namespace_config_read",
                        namespace_post_ready_failure_stage=None,
                        watchdog_startup_failure_stage="watchdog_supervision",
                        report={
                            "runtime_supervisor": {
                                "reason": "namespace_unavailable",
                                "report_error": "NamespaceCapabilityError",
                            },
                            "runtime_budget": {"phase": "namespace_probe"},
                        },
                    ),
                ),
                patch.object(capacity_diagnostic, "_cleanup_remote_capacity_plan") as no_namespace_cleanup,
            ):
                stage_state: dict[str, object] = {}
                composed = capacity_diagnostic._parent_run(
                    Namespace(**vars(args)), stage_state,
                )
                preflight_stdout = io.StringIO()
                with redirect_stdout(preflight_stdout):
                    self.assertEqual(capacity_diagnostic.main([
                        "parent", "--manifest", str(manifest_path),
                        "--report", str(root / "namespace-preflight-cli.json"),
                        "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                        "--external-run-id", "12345", "--external-run-attempt", "1",
                        "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                        "--ssh-key", str(ssh_dir / "id_ed25519"),
                        "--ssh-host", "example.test", "--ssh-user", "deploy",
                    ]), 2)
            no_namespace_cleanup.assert_not_called()
            preflight_marker = json.loads(preflight_stdout.getvalue())
            self.assertEqual(preflight_marker["parent_phase"], "worker_supervision")
            self.assertEqual(preflight_marker["supervisor_report_phase"], "namespace_probe")
            self.assertEqual(
                preflight_marker["supervisor_report_error_class"],
                "NamespaceCapabilityError",
            )
            self.assertIsNone(preflight_marker["supervisor_return_code"])
            self.assertEqual(preflight_marker["supervisor_reason"], "namespace_unavailable")
            self.assertFalse(preflight_marker["supervisor_process_started"])
            self.assertFalse(preflight_marker["supervisor_namespace_closed"])
            self.assertEqual(preflight_marker["remote_plan_cleanup"], "failed")
            self.assertEqual(preflight_marker["plan_cleanup_status"], "not_attempted")
            self.assertFalse(preflight_marker["matrix_credit"])
            self.assertFalse(preflight_marker["slo_credit"])
            self.assertFalse(preflight_marker["diagnostic_credit"])
            self.assertNotIn("example.test", preflight_stdout.getvalue())
            self.assertNotIn(str(root), preflight_stdout.getvalue())
            self.assertFalse(composed["namespace_closed"])
            self.assertFalse(composed["passed"])
            self.assertEqual(composed["remote_plan_cleanup"], "failed")
            self.assertEqual(composed["runner_headroom"]["status"], "unknown")
            self.assertEqual(composed["runner_headroom"]["reason"], "runner_context_unavailable")
            self.assertEqual(set(composed["runner_headroom"]["identity"]), set(
                external_load.RunnerCgroupSampler.IDENTITY_FIELDS
            ))
            self.assertFalse(any(composed["runner_headroom"]["identity"].values()))
            self.assertEqual(composed["memory_guard"]["memory_events_sampled_max_delta"], None)
            self.assertEqual(composed["server_telemetry"]["node_memory_reason"], "unavailable")
            self.assertIsNotNone(capacity_diagnostic._project_capacity_report(composed))
            self.assertEqual(stage_state["supervisor_evidence"], {
                "reason": "namespace_unavailable", "worker_started": False,
                "worker_exited": False, "namespace_closed": False,
                "return_code": None, "signal": None,
                "startup_failure_stage": "unknown",
                "namespace_ready_failure_stage": "namespace_config_read",
                "namespace_post_ready_failure_stage": None,
                "watchdog_startup_failure_stage": "watchdog_supervision",
                "report_error_class": "NamespaceCapabilityError",
                "report_phase": "namespace_probe",
            })
            preinit_fingerprint = capacity_diagnostic._parent_outcome_fingerprint(
                composed, stage_state["supervisor_evidence"],
                parent_phase=stage_state["stage"],
                prepare_lifecycle=stage_state["prepare_lifecycle"],
                cleanup_lifecycle=stage_state["cleanup_lifecycle"],
            )
            started_fingerprint = capacity_diagnostic._parent_outcome_fingerprint(
                composed, {
                    "reason": "namespace_unclosed", "worker_started": True,
                    "worker_exited": True, "namespace_closed": False,
                    "return_code": 2, "signal": None,
                },
            )
            self.assertFalse(preinit_fingerprint["supervisor_process_started"])
            self.assertEqual(preinit_fingerprint["parent_phase"], "worker_supervision")
            self.assertEqual(
                preinit_fingerprint["supervisor_report_phase"], "namespace_probe",
            )
            self.assertEqual(
                preinit_fingerprint["supervisor_report_error_class"],
                "NamespaceCapabilityError",
            )
            self.assertIsNone(preinit_fingerprint["supervisor_return_code"])
            self.assertEqual(preinit_fingerprint["plan_cleanup_status"], "not_attempted")
            self.assertEqual(preinit_fingerprint["remote_plan_cleanup"], "failed")
            self.assertEqual(
                preinit_fingerprint["supervisor_startup_failure_stage"], "unknown",
            )
            self.assertEqual(
                preinit_fingerprint["supervisor_namespace_ready_failure_stage"],
                "namespace_config_read",
            )
            self.assertEqual(
                preinit_fingerprint["supervisor_watchdog_startup_failure_stage"],
                "watchdog_supervision",
            )
            self.assertTrue(started_fingerprint["supervisor_process_started"])
            self.assertEqual(started_fingerprint["supervisor_reason"], "namespace_unclosed")
            self.assertNotEqual(preinit_fingerprint, started_fingerprint)
            self.assertEqual(capacity_diagnostic._project_supervisor_evidence({
                "reason": "supervisor_error",
            })["reason"], "supervisor_error")
            fingerprint_text = json.dumps(preinit_fingerprint, sort_keys=True)
            self.assertNotIn("private worker detail", fingerprint_text)
            self.assertNotIn(str(root), fingerprint_text)

            parent_cli_report = root / "parent-cli-report.json"
            parent_cli_stdout = io.StringIO()
            with (
                patch.dict(os.environ, worker_source_binding_env),
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, composite_manifest, actors),
                ),
                patch.object(capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare_plan),
                patch.object(
                    capacity_diagnostic.load_runtime, "run_supervised",
                    return_value=SimpleNamespace(
                        namespace_closed=False, reason="namespace_unclosed",
                        worker_started=True, worker_exited=True,
                        returncode=7, signal=None,
                        startup_failure_stage="namespace_config_read",
                        namespace_ready_failure_stage="namespace_config_read",
                        namespace_post_ready_failure_stage=None,
                        watchdog_startup_failure_stage=None,
                    ),
                ),
                redirect_stdout(parent_cli_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(parent_cli_report),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            parent_cli_marker = json.loads(parent_cli_stdout.getvalue())
            self.assertEqual(parent_cli_marker["supervisor_reason"], "namespace_unclosed")
            self.assertTrue(parent_cli_marker["supervisor_process_started"])
            self.assertTrue(parent_cli_marker["supervisor_process_exited"])
            self.assertEqual(parent_cli_marker["supervisor_return_code"], 7)
            self.assertFalse(parent_cli_marker["supervisor_namespace_closed"])
            self.assertEqual(parent_cli_marker["supervisor_startup_failure_stage"], "namespace_config_read")
            self.assertEqual(
                parent_cli_marker["supervisor_namespace_ready_failure_stage"],
                "namespace_config_read",
            )
            self.assertIsNone(
                parent_cli_marker["supervisor_namespace_post_ready_failure_stage"],
            )
            self.assertIsNone(
                parent_cli_marker["supervisor_watchdog_startup_failure_stage"],
            )
            self.assertNotIn("supervisor_worker_started", parent_cli_marker)
            self.assertNotIn(str(root), parent_cli_stdout.getvalue())
            self.assertNotIn("example.test", parent_cli_stdout.getvalue())
            self.assertNotIn("id_ed25519", parent_cli_stdout.getvalue())
            self.assertNotIn("private worker detail", parent_cli_stdout.getvalue())

            def fail_after_supervisor(*, stage_state, **_kwargs):
                stage_state["supervisor_evidence"] = {
                    "reason": "worker_failed", "worker_started": True,
                    "worker_exited": True, "namespace_closed": False,
                    "return_code": 3, "signal": None,
                }
                raise RuntimeError("private worker detail")

            exception_report = root / "exception-report.json"
            exception_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                patch.object(capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare_plan),
                patch.object(capacity_diagnostic, "run_isolated_capacity_worker", side_effect=fail_after_supervisor),
                redirect_stdout(exception_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "parent", "--manifest", str(manifest_path),
                    "--report", str(exception_report),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                    "--concurrency", "8", "--ssh-config", str(ssh_dir / "config"),
                    "--ssh-key", str(ssh_dir / "id_ed25519"),
                    "--ssh-host", "example.test", "--ssh-user", "deploy",
                ]), 2)
            exception_marker = json.loads(exception_stdout.getvalue())
            self.assertEqual(exception_marker["supervisor_reason"], "worker_failed")
            self.assertEqual(exception_marker["supervisor_return_code"], 3)
            self.assertNotIn("private worker detail", exception_stdout.getvalue())
            self.assertNotIn(str(root), exception_stdout.getvalue())

            capacity_diagnostic._write_report(producer_report, composed)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=producer_report, output_path=sanitized_report,
                    manifest_path=manifest_path, source_sha="a" * 40,
                    app_target_sha="b" * 40, run_id="12345", attempt="1",
                )
            self.assertEqual(decision, "INVALID")
            closed_failure = json.loads(sanitized_report.read_text(encoding="ascii"))
            self.assertFalse(closed_failure["passed"])
            self.assertFalse(closed_failure["namespace_closed"])
            self.assertFalse(closed_failure["matrix_credit"])
            self.assertFalse(closed_failure["slo_credit"])
            self.assertFalse(closed_failure["diagnostic_credit"])

            rejected_report = root / "rejected-report.json"
            rejected_output = root / "rejected-public.json"
            malformed = dict(composed)
            malformed["runner_headroom"] = {
                **composed["runner_headroom"], "identity": {},
            }
            capacity_diagnostic._write_report(rejected_report, malformed)
            rejection_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                redirect_stdout(rejection_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "sanitize-report", "--input", str(rejected_report),
                    "--output", str(rejected_output), "--manifest", str(manifest_path),
                    "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                    "--external-run-id", "12345", "--external-run-attempt", "1",
                ]), 2)
            rejection = json.loads(rejection_stdout.getvalue())
            self.assertEqual(rejection, {
                "status": "invalid", "stage": "report_projection",
                "reason": "runner_identity_shape", "section": "runner_headroom",
                "field": "identity", "present": True, "value_type": "object",
                "binding_status": "unknown", "matrix_credit": False,
                "slo_credit": False, "diagnostic_credit": False,
            })
            self.assertFalse(rejected_output.exists())
            self.assertNotIn(str(root), rejection_stdout.getvalue())
            self.assertNotIn("example.test", rejection_stdout.getvalue())
            self.assertNotIn("id_ed25519", rejection_stdout.getvalue())

            parent_fingerprint = capacity_diagnostic._parent_outcome_fingerprint(
                composed,
                prepare_lifecycle=stage_state["prepare_lifecycle"],
                cleanup_lifecycle=stage_state["cleanup_lifecycle"],
            )
            self.assertEqual(parent_fingerprint["stage"], "parent_outcome")
            self.assertFalse(parent_fingerprint["namespace_closed"])
            self.assertFalse(parent_fingerprint["worker_present"])
            self.assertEqual(parent_fingerprint["runner_context_reason"], "runner_context_unavailable")
            self.assertEqual(parent_fingerprint["remote_plan_cleanup"], "failed")
            self.assertEqual(parent_fingerprint["plan_cleanup_status"], "not_attempted")

    def test_ssr_capacity_evaluator_requires_complete_bound_zero_credit_evidence(self) -> None:
        report = {
            "schema": 1, "report_complete": True,
            "workload": capacity_diagnostic.WORKLOAD,
            "fixture_kind": capacity_diagnostic.FIXTURE_KIND,
            "status": "complete", "passed": True,
            "matrix_credit": False, "slo_credit": False, "diagnostic_credit": False,
            "source_sha": "b" * 40, "app_target_sha": "c" * 40,
            "external_run_id": "12345", "external_run_attempt": "1",
            "run_id": "a" * 32, "profile_digest": capacity_diagnostic.profile_digest(8),
            "fixture_manifest_sha256": "e" * 64,
            "fixture_manifest_bytes": 2048,
            "fixture_tournaments": 1, "fixture_users": 14, "actors": 8,
            "concurrency": 8, "max_inflight": 8,
            "load_model": "closed_loop_best_effort", "window_ms": 20_000,
            "namespace_closed": True,
            "worker": {
                "status": "complete", "submitted": 40, "completed": 40,
                "max_inflight": 8, "fixture_manifest_bytes": 2048,
                "response_bytes_total": 8192,
                "http_status_counts": {"200": 40}, "error_counts": {},
                "latency_ms": {"sample_count": 40, "p50": 10.0, "p95": 20.0, "p99": 25.0, "max": 30.0},
                "resource_abort_reason": None,
                "on_window_start_ms": 100_000, "on_window_end_ms": 120_000,
                "observed_duration_ms": 20_000,
                "off_probe": {"submitted": 8, "completed": 8, "http_status": 200},
                "process_cpu_windows": [
                    {"window": name, "status": "complete", "cpu_ns": 4_000_000_000,
                     "elapsed_ns": 20_000_000_000, "cores": 0.2}
                    for name in ("off", "on")
                ],
            },
            "memory_guard": {
                "status": "complete", "samples": 250,
                "current_min_bytes": 300_000_000, "current_max_bytes": 400_000_000,
                "memory_peak_lifetime_max_bytes": 500_000_000,
                "memory_events_sampled_max_delta": {key: 0 for key in (
                    "low", "high", "max", "oom", "oom_kill", "oom_group_kill",
                )},
                "target_identity_status": "complete", "terminal_decision": "complete",
                "terminal_reason": "none", "ssh_material_restored": True,
            },
            "runner_headroom": {
                "schema": 1, "status": "complete", "reason": "none",
                "runner_environment": "github-hosted",
                "identity": {key: True for key in (
                    "outer_pid_namespace_matches_pid1", "outer_mount_namespace_matches_pid1",
                    "outer_cgroup_namespace_matches_pid1", "target_cgroup_namespace_matches_outer",
                    "target_mount_namespace_is_isolated", "target_pid_namespace_is_isolated",
                    "global_cgroup2_mount", "workload_membership_matches_outer",
                )},
                "sample_count": 10, "window_seconds": 20.0,
                "effective_cpu_capacity_cores": 4.0,
                "max_cgroup_cpu_usage_cores": 1.2,
                "max_visible_throttled_periods_delta": 0,
                "window_scope": "on_window",
                "window_start_offset_ms": 0,
                "window_end_offset_ms": 20_000,
            },
            "server_telemetry": {
                "schema": 1, "cpu_status": "complete", "cpu_reason": "none",
                "cpu_rows": [
                    {
                        "service": service, "phase": phase,
                        "expected_targets": targets, "observed_targets": targets,
                        "event_count": targets, "cpu_ns": 1_000_000,
                        "window_ms_min": 20_000, "window_ms_max": 20_000,
                        "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                        "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                        "timing_complete": True,
                    }
                    for service, phase, targets in (
                        ("api", "off", 2), ("api", "on", 2),
                        ("web", "off", 1), ("web", "on", 1),
                    )
                ],
                "node_memory_status": "complete", "node_memory_reason": "none",
                "cgroup_memory_status": "complete", "cgroup_memory_reason": "none",
                "node_memory_rows": [
                    {
                        "service": "web", "phase": phase, "status": "complete",
                        "sample_count": 5, "rss_min_bytes": 1, "rss_max_bytes": 2,
                        "rss_mean_bytes": 1, "heap_total_min_bytes": 1,
                        "heap_total_max_bytes": 2, "heap_total_mean_bytes": 1,
                        "heap_used_min_bytes": 1, "heap_used_max_bytes": 2,
                        "heap_used_mean_bytes": 1, "heap_limit_min_bytes": 1,
                        "heap_limit_max_bytes": 2, "heap_limit_mean_bytes": 1,
                        "external_min_bytes": 1, "external_max_bytes": 2,
                        "external_mean_bytes": 1, "array_buffers_min_bytes": 1,
                        "array_buffers_max_bytes": 2, "array_buffers_mean_bytes": 1,
                        "sampled_window_start_elapsed_ms": 0,
                        "sampled_window_end_elapsed_ms": 16_000,
                        "sampled_window_duration_ms": 16_000,
                        "cgroup_sample_count": 5,
                        "cgroup_memory_current_start_bytes": 1,
                        "cgroup_memory_current_end_bytes": 1,
                        "cgroup_memory_current_sampled_max_bytes": 1,
                        "cgroup_memory_peak_start_bytes": 1,
                        "cgroup_memory_peak_end_bytes": 1,
                        "cgroup_memory_peak_sampled_max_bytes": 1,
                        "memory_events_low_sampled_delta": 0,
                        "memory_events_high_sampled_delta": 0,
                        "memory_events_max_sampled_delta": 0,
                        "memory_events_oom_sampled_delta": 0,
                        "memory_events_oom_kill_sampled_delta": 0,
                        "memory_events_oom_group_kill_sampled_delta": 0,
                        "gc_count": 0, "gc_duration_ms": 0, "gc_major_count": 0,
                        "gc_minor_count": 0, "gc_incremental_count": 0,
                        "gc_weakcb_count": 0, "gc_other_count": 0,
                        "gc_status": "complete", "cgroup_memory_status": "complete",
                        "cgroup_memory_reason": "none", "gc_overflow": False,
                    }
                    for phase in ("off", "on")
                ],
            },
            "server_capacity_claim": None,
            "server_capacity_claim_reason": "resource_correlation_not_provided",
            "generator_cpu_evidence": "measured",
            "remote_plan_cleanup": "complete",
        }
        projector = capacity_diagnostic._project_capacity_report
        self.assertIsNotNone(projector(report))
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            report, source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "PASS")
        gc_rows = report["server_telemetry"]["node_memory_rows"]
        def server_summary(memory_rows: list[dict[str, Any]]) -> dict[str, Any]:
            raw_usage_rows = [
                {**row, "duplicate_count": 0}
                for row in report["server_telemetry"]["cpu_rows"]
            ]
            raw_memory_rows = [
                {
                    **row,
                    "expected_targets": 1, "observed_targets": 1,
                    "event_count": 1, "duplicate_count": 0,
                }
                for row in memory_rows
            ]
            return {
                "status": "expired_plans_removed", "service_count": 2,
                "workload": capacity_diagnostic.WORKLOAD,
                "usage_status": "complete", "usage_reason": "none",
                "usage_rows": raw_usage_rows,
                "profile_status": "complete", "profile_reason": "none",
                "profile_rejections": _profile_rejections(),
                "profile_rows": [
                    {
                        "service": "api", "expected_targets": 2,
                        "observed_targets": 0, "event_count": 0,
                        "timer": "thread_cpu", "observation_unit": "calls",
                        "start_lag_ms_min": None, "start_lag_ms_max": None,
                        "elapsed_ms_min": None, "elapsed_ms_max": None,
                        "end_lag_ms_min": None, "end_lag_ms_max": None,
                        "total_cpu_us": 0, "sample_count": None,
                        "sample_class_counts": None, "categories": [],
                        "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                             "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                    },
                    {
                        "service": "web", "expected_targets": 1,
                        "observed_targets": 0, "event_count": 0,
                        "timer": "v8_cpu", "observation_unit": "samples",
                        "start_lag_ms_min": None, "start_lag_ms_max": None,
                        "elapsed_ms_min": None, "elapsed_ms_max": None,
                        "end_lag_ms_min": None, "end_lag_ms_max": None,
                        "total_cpu_us": 0, "sample_count": 0,
                        "sample_class_counts": None, "categories": [],
                        "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                             "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                    },
                ],
                "memory_status": "complete", "memory_reason": "none",
                "cgroup_memory_status": "complete", "cgroup_memory_reason": "none",
                "memory_rows": raw_memory_rows,
            }

        fractional_gc_rows = [
            {**row, "gc_duration_ms": duration}
            for row, duration in zip(gc_rows, (0.0, 1.25), strict=True)
        ]
        projected_gc = capacity_diagnostic._project_server_telemetry(
            server_summary(fractional_gc_rows),
        )
        self.assertEqual(
            [row["gc_duration_ms"] for row in projected_gc["node_memory_rows"]],
            [0.0, 1.25],
        )
        fractional_gc_report = {**report, "server_telemetry": projected_gc}
        self.assertIsNotNone(capacity_diagnostic._project_capacity_report(fractional_gc_report))
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            fractional_gc_report, source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "PASS")
        for invalid_duration in (True, float("nan"), float("inf"), -0.001, 20_000.001):
            direct_invalid_rows = [
                {**row, "gc_duration_ms": invalid_duration if index == 0 else row["gc_duration_ms"]}
                for index, row in enumerate(gc_rows)
            ]
            direct_invalid_report = {
                **report,
                "server_telemetry": {
                    **report["server_telemetry"], "node_memory_rows": direct_invalid_rows,
                },
            }
            self.assertIsNone(capacity_diagnostic._project_capacity_report(direct_invalid_report))
            invalid_gc_rows = [
                {**row, "gc_duration_ms": invalid_duration if index == 0 else row["gc_duration_ms"]}
                for index, row in enumerate(gc_rows)
            ]
            projected_invalid_gc = capacity_diagnostic._project_server_telemetry(
                server_summary(invalid_gc_rows),
            )
            self.assertIsNone(projected_invalid_gc["node_memory_rows"][0]["gc_duration_ms"])
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                {**report, "server_telemetry": projected_invalid_gc},
                source_sha="b" * 40, app_target_sha="c" * 40,
                run_id="12345", attempt="1", manifest_sha256="e" * 64,
            ), "INVALID")
        incomplete_gc_report = {
            **report, "status": "incomplete", "passed": False,
            "server_telemetry": projected_invalid_gc,
        }
        self.assertIsNotNone(capacity_diagnostic._project_capacity_report(incomplete_gc_report))
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            incomplete_gc_report, source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "INVALID")
        fractional_integer_rows = [
            {**row, "rss_min_bytes": 1.5 if index == 0 else row["rss_min_bytes"]}
            for index, row in enumerate(gc_rows)
        ]
        projected_fractional_integer = capacity_diagnostic._project_server_telemetry(
            server_summary(fractional_integer_rows),
        )
        self.assertIsNone(projected_fractional_integer["node_memory_rows"][0]["rss_min_bytes"])
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            {**report, "server_telemetry": projected_fractional_integer},
            source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "INVALID")
        optional_metric_rows = [
            {
                **row,
                "memory_events_low_sampled_delta": (
                    1.5 if index == 0 else row["memory_events_low_sampled_delta"]
                ),
            }
            for index, row in enumerate(gc_rows)
        ]
        projected_optional_metric = capacity_diagnostic._project_server_telemetry(
            server_summary(optional_metric_rows),
        )
        self.assertIsNone(
            projected_optional_metric["node_memory_rows"][0][
                "memory_events_low_sampled_delta"
            ],
        )
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            {**report, "server_telemetry": projected_optional_metric},
            source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "PASS")
        for reason in (
            "metadata", "snapshot_replaced", "path_metadata", "opened_metadata",
            "replacement_target_metadata",
        ):
            with self.subTest(control_failure_reason=reason):
                control_diagnostic = json.loads(json.dumps(report))
                control_diagnostic["status"] = "incomplete"
                control_diagnostic["passed"] = False
                control_diagnostic["worker"]["status"] = "incomplete"
                control_diagnostic["worker"]["resource_abort_reason"] = "control_file_invalid"
                control_diagnostic["worker"]["control_failure_reason"] = reason
                projected_control = capacity_diagnostic._project_capacity_report(
                    control_diagnostic,
                )
                self.assertIsNotNone(projected_control)
                self.assertEqual(
                    projected_control["worker"]["control_failure_reason"], reason,
                )
                fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                    projected_control,
                    args=Namespace(
                        concurrency=8, source_sha="b" * 40, app_target_sha="c" * 40,
                        external_run_id="12345", external_run_attempt="1",
                        workload=capacity_diagnostic.WORKLOAD,
                    ),
                    stage_state={},
                )
                self.assertEqual(fingerprint["worker"]["control_failure_reason"], reason)
        off_probe_diagnostic_report = json.loads(json.dumps(report))
        off_probe_diagnostic_report["status"] = "incomplete"
        off_probe_diagnostic_report["passed"] = False
        off_probe_diagnostic_report["worker"]["status"] = "incomplete"
        off_probe_diagnostic_report["worker"]["resource_abort_reason"] = "off_probe_failed"
        off_probe_diagnostic_report["worker"]["off_probe"] = {
            "submitted": 8, "completed": 8, "http_status": None,
            "diagnostics": {
                "reason_counts": {
                    "success": 6, "request_error": 0, "http_status": 2,
                    "content_type": 0, "page_marker": 0, "response_over_5s": 0,
                    "future_timeout": 0, "future_exception": 0,
                    "barrier_failed": 0, "invalid_result": 0,
                },
                "status_classes": {
                    "1xx": 0, "2xx": 6, "3xx": 0, "4xx": 1,
                    "5xx": 1, "unknown": 0,
                },
                "http_status_counts": {"200": 6, "401": 1, "503": 1},
                "max_elapsed_ms": 5_020, "batch_elapsed_ms": 6_200,
                "batch_over_11s": 0,
            },
        }
        projected_off_failure = capacity_diagnostic._project_capacity_report(
            off_probe_diagnostic_report,
        )
        self.assertIsNotNone(projected_off_failure)
        self.assertEqual(
            projected_off_failure["worker"]["off_probe"]["diagnostics"],
            off_probe_diagnostic_report["worker"]["off_probe"]["diagnostics"],
        )
        off_failure_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
            projected_off_failure,
            args=Namespace(
                concurrency=8, source_sha="b" * 40, app_target_sha="c" * 40,
                external_run_id="12345", external_run_attempt="1",
                workload=capacity_diagnostic.WORKLOAD,
            ),
            stage_state={},
        )
        self.assertEqual(
            off_failure_fingerprint["worker"]["off_probe"]["diagnostics"],
            off_probe_diagnostic_report["worker"]["off_probe"]["diagnostics"],
        )
        malformed_off_diagnostics = json.loads(json.dumps(off_probe_diagnostic_report))
        malformed_off_diagnostics["worker"]["off_probe"]["diagnostics"]["reason_counts"][
            "http_status"
        ] = 0
        self.assertIsNone(capacity_diagnostic._project_capacity_report(malformed_off_diagnostics))
        malformed_off_diagnostics = json.loads(json.dumps(off_probe_diagnostic_report))
        malformed_off_diagnostics["worker"]["off_probe"]["diagnostics"][
            "http_status_counts"
        ] = {"200": 7, "503": 1}
        self.assertIsNone(capacity_diagnostic._project_capacity_report(malformed_off_diagnostics))
        invalid_control_diagnostic = json.loads(json.dumps(control_diagnostic))
        invalid_control_diagnostic["worker"]["control_failure_reason"] = "raw path"
        self.assertIsNone(capacity_diagnostic._project_capacity_report(
            invalid_control_diagnostic,
        ))
        complete_without_full_probe = json.loads(json.dumps(report))
        complete_without_full_probe["worker"]["off_probe"] = {
            "submitted": 0, "completed": 0, "http_status": None,
        }
        self.assertIsNone(capacity_diagnostic._project_capacity_report(
            complete_without_full_probe,
        ))
        html_report = json.loads(json.dumps(report))
        manifest_raw = json.dumps({
            "runner_sha": "b" * 40, "app_target_sha": "c" * 40,
        }, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        html_report.update({
            "workload": capacity_diagnostic.HTML_WORKLOAD,
            "fixture_kind": capacity_diagnostic.HTML_FIXTURE_KIND,
            "profile_digest": capacity_diagnostic.profile_digest(
                8, capacity_diagnostic.HTML_WORKLOAD,
            ),
            "fixture_manifest_sha256": manifest_sha,
            "fixture_manifest_bytes": len(manifest_raw),
            "actors": 14,
        })
        html_report["worker"]["fixture_manifest_bytes"] = len(manifest_raw)
        html_window_start = html_report["worker"]["on_window_start_ms"]
        html_window_end = html_report["worker"]["on_window_end_ms"]
        html_run_id = html_report["run_id"]
        html_join_ids = [
            f"{candidate:032x}"
            for candidate in range(1, 10_000)
            if capacity_diagnostic._ssr_join_id_is_eligible(
                html_run_id, f"{candidate:032x}",
            )
        ][:40]
        html_request_results = [SimpleNamespace(
            started_at_utc=datetime.fromtimestamp(
                (html_window_start + 1_000) / 1_000, tz=timezone.utc,
            ).isoformat(),
            finished_at_utc=datetime.fromtimestamp(
                (html_window_start + 2_000) / 1_000, tz=timezone.utc,
            ).isoformat(),
            cf_ray=f"edge-{index}", ssr_request_id=request_id,
        ) for index, request_id in enumerate(html_join_ids)]
        _selected_html_requests, html_request_evidence = (
            capacity_diagnostic._phase_request_window_evidence(
                html_request_results,
                start_ms=html_window_start,
                end_ms=html_window_end,
                run_id=html_run_id,
            )
        )
        html_report["worker"]["request_window_evidence"] = html_request_evidence
        html_report["worker"].update({
            "failure_evidence": capacity_diagnostic._failure_evidence(),
            "actual_on_request_started_at_utc": html_request_results[0].started_at_utc,
            "actual_on_request_finished_at_utc": html_request_results[-1].finished_at_utc,
            "failure_evidence_status": "available",
        })
        html_window_start_utc = datetime.fromtimestamp(
            html_window_start / 1_000, tz=timezone.utc,
        ).isoformat()
        html_window_end_utc = datetime.fromtimestamp(
            html_window_end / 1_000, tz=timezone.utc,
        ).isoformat()
        html_event_utc = datetime.fromtimestamp(
            (html_window_start + 1_000) / 1_000, tz=timezone.utc,
        ).isoformat()
        html_context_rows = [{
            "run_id": html_run_id,
            "phase": "on",
            "window_start_utc": html_window_start_utc,
            "window_end_utc": html_window_end_utc,
            "event_at_utc": html_event_utc,
            "request_id": request_id,
        } for request_id in html_join_ids]
        correlation_summary = diagnostic_plan_tool.summarize_ssr_request_correlation(
            selected_request_ids=html_join_ids,
            submitted_html_count=len(html_join_ids),
            valid_response_id_count=len(html_join_ids),
            eligible_response_id_count=len(html_join_ids),
            selection_scheme=capacity_diagnostic.SSR_JOIN_SAMPLE_SCHEME,
            missing_response_id_count=0,
            duplicate_response_id_count=0,
            malformed_response_id_count=0,
            run_id=html_run_id,
            phase="on",
            window_start_utc=html_window_start_utc,
            window_end_utc=html_window_end_utc,
            nginx_rows=[{
                **row, "request_time_ms": 50.0, "cf_ray": f"edge-{index}",
            } for index, row in enumerate(html_context_rows)],
            ssr_rows=[{
                **row, "stage": "page_component", "duration_ms": 40.0,
            } for row in html_context_rows],
            stream_rows=[{
                **row, "stage": "request_start", "elapsed_ms": 0.5,
            } for row in html_context_rows],
            api_rows=[{
                **row, "route_class": "tournament_workspace",
                "total_ms": 20.0, "sql_ms": 4.0, "max_sql_ms": 2.0,
                "pool_checkout_wait_ms": 1.0, "pool_connection_hold_ms": 3.0,
                "compute_ms": 8.0, "sql_count": 2,
            } for row in html_context_rows],
        )
        correlation_summary["ssr_stream_coverage"] = {
            "records": len(html_context_rows), "selector_overflow": 0,
            "selector_overflow_unattributed": 0, "row_cap_records": 0,
            "row_cap_rows": 0, "truncated_records": 0,
            "malformed_records": 0, "capture_marker_records": 1,
            "capture_eligible_requests": len(html_context_rows),
            "capture_retained_requests": len(html_context_rows),
            "capture_lost_requests": 0, "capture_rows": len(html_context_rows),
            "capture_lost_rows": 0, "capture_truncated_records": 0,
            "capture_malformed_records": 0, "capture_status": "complete",
            "plan_selected": len(html_context_rows), "header_set": len(html_context_rows),
            "header_already_sent": 0, "header_unavailable": 0, "header_error": 0,
            "selector_invalid": 0, "selector_unmatched": 0, "selector_capacity": 0,
            "outcome_truncated_records": 0,
            "status": "none",
        }
        html_report["server_telemetry"]["request_correlation"] = {
            "status": "complete", "summary": correlation_summary,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            input_path = root / "html-report.json"
            output_path = root / "html-sanitized.json"
            manifest_path = root / "manifest.json"
            capacity_diagnostic._write_report(input_path, html_report)
            manifest_path.write_bytes(manifest_raw)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, {
                    "runner_sha": "b" * 40, "app_target_sha": "c" * 40,
                }, []),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=input_path, output_path=output_path,
                    manifest_path=manifest_path, source_sha="b" * 40,
                    app_target_sha="c" * 40, run_id="12345", attempt="1",
                    workload=capacity_diagnostic.HTML_WORKLOAD,
                ), "PASS")
            sanitized_legacy = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertIsNotNone(capacity_diagnostic._project_capacity_report(
                sanitized_legacy,
            ))
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                sanitized_legacy, source_sha="b" * 40, app_target_sha="c" * 40,
                run_id="12345", attempt="1", manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_WORKLOAD,
            ), "PASS")
            incomplete_full_cohort_ids = json.loads(json.dumps(sanitized_legacy))
            incomplete_evidence = incomplete_full_cohort_ids["worker"][
                "request_window_evidence"
            ]
            incomplete_evidence["ssr_request_id_singleton_count"] -= 1
            incomplete_evidence["ssr_request_id_missing_count"] += 1
            self.assertEqual(
                incomplete_full_cohort_ids["server_telemetry"][
                    "request_correlation"
                ]["status"],
                "complete",
            )
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                incomplete_full_cohort_ids,
                source_sha="b" * 40, app_target_sha="c" * 40,
                run_id="12345", attempt="1", manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_WORKLOAD,
            ), "INVALID")
            incomplete_correlation = json.loads(json.dumps(sanitized_legacy))
            incomplete_correlation["server_telemetry"]["request_correlation"] = {
                "status": "incomplete", "summary": None,
            }
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                incomplete_correlation,
                source_sha="b" * 40, app_target_sha="c" * 40,
                run_id="12345", attempt="1", manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_WORKLOAD,
            ), "INVALID")
            aborted_incomplete_correlation = json.loads(
                json.dumps(incomplete_correlation),
            )
            aborted_incomplete_correlation["status"] = "resource_abort"
            aborted_incomplete_correlation["passed"] = False
            aborted_incomplete_correlation["memory_guard"].update({
                "terminal_decision": "abort",
                "terminal_reason": "resource_abort",
            })
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                aborted_incomplete_correlation,
                source_sha="b" * 40, app_target_sha="c" * 40,
                run_id="12345", attempt="1", manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_WORKLOAD,
            ), "FAIL")
        incomplete_window_report = json.loads(json.dumps(report))
        incomplete_window_report["worker"]["process_cpu_windows"][1] = {
            "window": "on", "status": "incomplete", "cpu_ns": None,
            "elapsed_ns": None, "cores": None,
        }
        incomplete_window_report["generator_cpu_evidence"] = "incomplete"
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            incomplete_window_report, source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "PASS")
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            {**report, "matrix_credit": True}, source_sha="b" * 40,
            app_target_sha="c" * 40, run_id="12345", attempt="1",
            manifest_sha256="e" * 64,
        ), "INVALID")
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            {**report, "status": "resource_abort", "passed": False},
            source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "FAIL")
        missing_api_target = json.loads(json.dumps(report))
        api_off = next(
            row for row in missing_api_target["server_telemetry"]["cpu_rows"]
            if row["service"] == "api" and row["phase"] == "off"
        )
        api_off["observed_targets"] = 1
        api_off["event_count"] = 1
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            missing_api_target, source_sha="b" * 40, app_target_sha="c" * 40,
            run_id="12345", attempt="1", manifest_sha256="e" * 64,
        ), "INVALID")

    def test_parent_html_incomplete_report_reaches_sanitizer_cli(self) -> None:
        source_sha = "a" * 40
        self.assertEqual(
            capacity_diagnostic._warmup_diagnostic_trace_run_id(
                capacity_diagnostic.HTML_WORKLOAD, "b" * 32,
            ),
            "b" * 32,
        )
        self.assertIsNone(capacity_diagnostic._warmup_diagnostic_trace_run_id(
            capacity_diagnostic.WORKLOAD, "b" * 32,
        ))
        runner_identity_fields = external_load.RunnerCgroupSampler.IDENTITY_FIELDS
        ready_html = (
            b'<span data-testid="tournament-detail-lifecycle" '
            b'data-ssr-workspace-ready="true" hidden></span>'
            b'<span class="header-profile-avatar"></span>'
            b'<h1 class="hero-title" aria-label="fixture"></h1>'
            b'<section class="route-loading-shell"></section>'
        )
        self.assertNotIn(b"avatar_media", ready_html)
        self.assertNotIn(b"avatar_url", ready_html)
        request_encodings: list[str | None] = []
        request_paths: list[str] = []
        warmup_trace_headers: list[str | None] = []
        request_observations: list[dict[str, object]] = []
        request_count_lock = threading.Lock()
        off_requests_complete = threading.Event()
        warmup_state = {
            "all_ready": False, "off_failure": False,
            "request_count": 0, "off_request_count": 0,
        }

        class WarmupHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                request_encodings.append(self.headers.get("Accept-Encoding"))
                request_paths.append(self.path)
                session_value = next((
                    part.partition("=")[2]
                    for part in (item.strip() for item in self.headers.get("Cookie", "").split(";"))
                    if part.startswith("session=")
                ), "")
                try:
                    actor_index = int(session_value[:2])
                except ValueError:
                    actor_index = -1
                phase = self.headers.get("X-Platform-QA-Phase")
                status = 200
                content_type = "text/html; charset=utf-8"
                body = ready_html
                coding: str | None = None
                if warmup_state["all_ready"]:
                    if (
                        phase == "authenticated_workspace_capacity_off_probe"
                        and warmup_state["off_failure"] and actor_index == 0
                    ):
                        status = 503
                elif actor_index == 0:
                    status = 503
                elif actor_index == 1:
                    content_type = "application/json"
                elif actor_index == 2:
                    body = ready_html.replace(
                        b'<span data-testid="tournament-detail-lifecycle" '
                        b'data-ssr-workspace-ready="true" hidden></span>', b"",
                    )
                elif actor_index == 3:
                    body = ready_html.replace(
                        b'<span class="header-profile-avatar"></span>', b"",
                    )
                elif actor_index == 4:
                    body = ready_html.replace(
                        b'data-ssr-workspace-ready="true"',
                        b'data-ssr-workspace-ready="false"',
                    )
                elif actor_index == 5:
                    body = ready_html.replace(
                        b'<section class="route-loading-shell"></section>', b"",
                    )
                elif actor_index in {6, 7}:
                    body = gzip.compress(ready_html)
                    coding = "gzip"
                    if actor_index == 7:
                        # End the HTTP/1.1 handler so its buffered reader releases
                        # the socket before the client and warmup barrier time out.
                        self.close_connection = True
                        return
                else:
                    status = 500
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if coding is not None:
                    self.send_header("Content-Encoding", coding)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                with request_count_lock:
                    if warmup_state["all_ready"] and warmup_state["request_count"] < 8:
                        if phase == "authenticated_workspace_capacity_warmup":
                            warmup_trace_headers.append(self.headers.get("x-platform-ssr-trace"))
                    warmup_state["request_count"] += 1
                    if phase == "authenticated_workspace_capacity_off_probe":
                        warmup_state["off_request_count"] += 1
                        if warmup_state["off_request_count"] == 8:
                            off_requests_complete.set()

            def log_message(self, _format: str, *_args: object) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), WarmupHandler)
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        loopback_origin = f"http://127.0.0.1:{server.server_port}"
        manifest = {
            "schema": 2,
            "purpose": "external_ready_vote",
            "origin": loopback_origin,
            "session_cookie_name": "session",
            "csrf_cookie_name": "csrf",
            "marker": "preprod261025120154ed2c",
            "created_at": "2026-10-25T12:00:00Z",
            "tournaments": [{"id": "fixture-0001", "slug": "ssr-fixture-0001", "user_count": 14}],
            "users": [
                {
                    "user_id": f"fixture-user-{index:04d}",
                    "tournament_slug": "ssr-fixture-0001",
                    "session_token": f"{index:02d}" + "s" * 62,
                    "csrf_token": f"{index:02d}" + "c" * 62,
                }
                for index in range(14)
            ],
            "runner_sha": source_sha,
            "app_target_sha": source_sha,
            "source_binding": None,
            "source_binding_sha256": None,
        }

        class FakeRunner:
            def __init__(self, **_kwargs):
                pass

            def start(self, _pid, _starttime):
                pass

            def stop(self, **_kwargs):
                return {
                    "schema": 1, "status": "unknown",
                    "reason": "runner_snapshot_unavailable",
                    "runner_environment": "github-hosted",
                    "identity": {key: False for key in runner_identity_fields},
                    "sample_count": 0, "window_scope": "on_window",
                    "window_seconds": None, "effective_cpu_capacity_cores": None,
                    "max_cgroup_cpu_usage_cores": None,
                    "max_visible_throttled_periods_delta": None,
                    "window_start_offset_ms": None, "window_end_offset_ms": None,
                }

        class FakeWatcher:
            def __init__(self, **_kwargs):
                pass

            def start(self):
                pass

            def fail_closed(self, *_args, **_kwargs):
                pass

            def stop(self):
                return {
                    "status": "incomplete", "samples": 0,
                    "current_min_bytes": None, "current_max_bytes": None,
                    "memory_peak_lifetime_max_bytes": None,
                    "memory_events_sampled_max_delta": None,
                    "target_identity_status": "unknown", "terminal_decision": None,
                    "terminal_reason": "observer_failed", "ssh_material_restored": True,
                }

        def fake_supervised(
            *, report_path, worker_report_path, worker_config,
            on_namespace_init, on_namespace_exit, **_kwargs,
        ):
            capacity = worker_config["capacity_diagnostic"]
            binding = capacity["binding"]
            config_path = Path(worker_report_path).with_name("worker-config.json")
            config = {**worker_config, "worker_report_path": str(worker_report_path)}
            capacity_diagnostic.load_runtime._write_json_atomic(config_path, config)
            pid, starttime = os.getpid(), 1
            on_namespace_init(pid, starttime)
            control_sequence = -1
            control_lock = threading.Lock()

            def write_control_state(decision: str, reason: str) -> None:
                nonlocal control_sequence
                with control_lock:
                    control_sequence += 1
                    capacity_control.write_control(Path(capacity["control_path"]), {
                        "schema": 1, **binding, "decision": decision,
                        "reason": reason, "sequence": control_sequence,
                        "updated_monotonic_ns": time.monotonic_ns(),
                    }, expected=binding)

            write_control_state("continue", "none")
            worker_result: dict[str, int] = {}
            worker_errors: list[BaseException] = []

            def run_worker_entry() -> None:
                try:
                    with patch.dict(os.environ, {
                        "SOURCE_GIT_SHA": binding["source_sha"],
                        "APP_TARGET_SHA": binding["app_target_sha"],
                        "SOURCE_BINDING_BASE64": "",
                        "SOURCE_BINDING_SHA256": "",
                    }):
                        worker_result["returncode"] = capacity_diagnostic.load_runtime.worker_entry(
                            capacity_diagnostic._worker_callback, config_path=config_path,
                        )
                except BaseException as exc:
                    worker_errors.append(exc)

            if warmup_state["all_ready"]:
                worker_thread = threading.Thread(target=run_worker_entry, daemon=True)
                heartbeat_stop = threading.Event()

                def refresh_control() -> None:
                    # The callback fast-forwards its test wall clock to OFF;
                    # keep the fake supervisor's real-monotonic heartbeat alive
                    # instead of disabling the production stale-control guard.
                    while not heartbeat_stop.wait(timeout=0.5):
                        write_control_state("continue", "none")

                heartbeat_thread = threading.Thread(
                    target=refresh_control, daemon=True,
                )
                worker_thread.start()
                heartbeat_thread.start()
                try:
                    requests_finished = off_requests_complete.wait(timeout=5)
                finally:
                    heartbeat_stop.set()
                    heartbeat_thread.join(timeout=2)
                    if heartbeat_thread.is_alive():
                        raise AssertionError("fake supervisor heartbeat did not stop")
                if requests_finished and not warmup_state["off_failure"]:
                    write_control_state("abort", "memory_event")
                worker_thread.join(timeout=5)
                if worker_thread.is_alive():
                    raise AssertionError("valid OFF probe callback did not stop promptly")
                if not requests_finished:
                    raise AssertionError("OFF probe cohort did not finish promptly")
            else:
                run_worker_entry()
            if worker_errors:
                raise worker_errors[0]
            child_rc = worker_result["returncode"]
            on_namespace_exit(pid, starttime)
            child_payload, read_error = capacity_diagnostic.load_runtime._read_closed_report(
                Path(worker_report_path),
            )
            self.assertIsNone(read_error)
            final_payload = capacity_diagnostic.load_runtime._close_reaped_worker_report(
                child_payload, returncode=child_rc,
            )
            capacity_diagnostic.load_runtime._write_json_atomic(Path(report_path), final_payload)
            return SimpleNamespace(
                returncode=child_rc, report=final_payload,
                worker_started=True, worker_exited=True, killed=False, signal=None,
                reason="none", partial_work=True, inflight_unknown=False,
                descendants_reaped=True,
                isolation=capacity_diagnostic.load_runtime.PID_NAMESPACE_ISOLATION,
                namespace_closed=True, namespace_init_pid=pid,
                startup_failure_stage=None, namespace_ready_failure_stage=None,
                namespace_post_ready_failure_stage=None, watchdog_startup_failure_stage=None,
            )

        prepared_run_ids: list[str] = []

        def fake_prepare(**kwargs):
            prepared_run_ids.append(kwargs["run_id"])
            now_ms = time.time_ns() // 1_000_000
            off_start = now_ms + 52_000
            lifecycle = kwargs["lifecycle"]
            lifecycle.update({
                "closed": True, "plan_prepare_status": "prepared",
                "plan_prepare_refusal_class": "none",
                "prepare_transport": {
                    "stage": "complete", "return_code": 0,
                    "stdout_shape": "prepared_marker", "child_state": "reaped",
                },
            })
            on_end_ms = off_start + 45_000
            return ({
                "off_start_ms": off_start, "off_end_ms": off_start + 20_000,
                "on_start_ms": off_start + 25_000, "on_end_ms": on_end_ms,
                "expires_at_ms": capacity_diagnostic._plan_expiry_ms(
                    capacity_diagnostic.HTML_WORKLOAD, on_end_ms,
                ),
                "remote_clock_lag_bound_ms": 0,
                "release_slug": "test-release",
            }, lifecycle)

        def fake_cleanup(**kwargs):
            kwargs["lifecycle"].update({
                "plan_cleanup_status": "complete", "plan_cleanup_refusal_class": "none",
                "cleanup_transport": {
                    "stage": "complete", "return_code": 0,
                    "stdout_shape": "summary_marker", "child_state": "reaped",
                },
            })
            return True, None

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            manifest_path = root / "manifest.json"
            manifest_raw = json.dumps(
                manifest, sort_keys=True, separators=(",", ":"),
            ).encode("ascii") + b"\n"
            manifest_path.write_bytes(manifest_raw)
            manifest_path.chmod(0o600)
            ssh_dir = root / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            for name, value in (
                ("config", b"ssh config"),
                ("id_ed25519", b"private key"),
                ("known_hosts", b"host key"),
            ):
                path = ssh_dir / name
                path.write_bytes(value)
                path.chmod(0o600)
            report_path = root / "report.json"
            fingerprint_path = root / "failure-fingerprint.json"
            output_path = root / "ssr-capacity.json"
            args = [
                "parent", "--manifest", str(manifest_path), "--report", str(report_path),
                "--failure-report", str(fingerprint_path),
                "--source-sha", source_sha, "--app-target-sha", source_sha,
                "--external-run-id", "40191312869", "--external-run-attempt", "1",
                "--concurrency", "8", "--workload", capacity_diagnostic.HTML_WORKLOAD,
                "--ssh-config", str(ssh_dir / "config"),
                "--ssh-key", str(ssh_dir / "id_ed25519"),
                "--ssh-host", "example.invalid", "--ssh-user", "tester",
            ]
            successful_root = root / "all-valid"
            successful_root.mkdir(mode=0o700)
            success_report_path = successful_root / "report.json"
            success_fingerprint_path = successful_root / "failure-fingerprint.json"
            success_args = list(args)
            success_args[success_args.index("--report") + 1] = str(success_report_path)
            success_args[success_args.index("--failure-report") + 1] = str(
                success_fingerprint_path,
            )

            real_page_request = capacity_diagnostic.external_load._page_request

            def observe_page_request(*request_args, **request_kwargs):
                phase = request_args[2]
                client = getattr(
                    capacity_diagnostic.external_load._page_transport_local,
                    "client", None,
                )
                connection = getattr(client, "_connection", None)
                socket_live_before = bool(
                    connection is not None and connection.sock is not None
                )
                result = real_page_request(*request_args, **request_kwargs)
                client_after = getattr(
                    capacity_diagnostic.external_load._page_transport_local,
                    "client", None,
                )
                observation = {
                    "phase": phase,
                    "thread_id": threading.get_ident(),
                    "client_id": id(client_after) if client_after is not None else None,
                    "ssl_context_id": (
                        id(client_after._ssl_context) if client_after is not None else None
                    ),
                    "socket_live_before": socket_live_before,
                    "connection_reused": (
                        result.transport_timing.get("connection_reused")
                        if isinstance(result, external_load.RequestResult)
                        and isinstance(result.transport_timing, dict) else None
                    ),
                }
                with request_count_lock:
                    request_observations.append(observation)
                return result

            class FastWorkerClock:
                """Advance only callback wall time; keep transport timing real."""

                def __init__(self) -> None:
                    self._now_ns = time.time_ns()

                def time_ns(self) -> int:
                    self._now_ns += 25_000_000
                    return self._now_ns

                def sleep(self, _seconds: float) -> None:
                    return

                def __getattr__(self, name: str):
                    return getattr(time, name)

            def run_fast_worker_clock(callback, *callback_args, **callback_kwargs):
                with patch.object(capacity_diagnostic, "time", FastWorkerClock()):
                    return callback(*callback_args, **callback_kwargs)

            original_worker_entry = capacity_diagnostic.load_runtime.worker_entry

            def fast_worker_entry(*entry_args, **entry_kwargs):
                return run_fast_worker_clock(
                    original_worker_entry, *entry_args, **entry_kwargs,
                )
            with patch.dict(os.environ, {
                "SOURCE_GIT_SHA": source_sha, "APP_TARGET_SHA": source_sha,
                "SOURCE_BINDING_BASE64": "", "SOURCE_BINDING_SHA256": "",
            }), patch.object(
                capacity_diagnostic, "_prepare_remote_capacity_plan", side_effect=fake_prepare,
            ), patch.object(
                capacity_diagnostic, "_cleanup_remote_capacity_plan", side_effect=fake_cleanup,
            ), patch.object(
                capacity_diagnostic, "_wait_for_remote_plan_expiry", return_value=None,
            ), patch.object(
                capacity_diagnostic, "_RemoteMemoryWatcher", FakeWatcher,
            ), patch.object(
                capacity_diagnostic.external_load, "RunnerCgroupSampler", FakeRunner,
            ), patch.object(
                capacity_diagnostic.load_runtime, "run_supervised", side_effect=fake_supervised,
            ), patch.object(
                capacity_diagnostic.external_load, "EXPECTED_ORIGIN", loopback_origin,
            ), patch.object(
                capacity_diagnostic.external_load, "_page_request",
                side_effect=observe_page_request,
            ), patch.object(
                capacity_diagnostic.load_runtime, "worker_entry",
                side_effect=fast_worker_entry,
            ):
                warmup_state["all_ready"] = True
                warmup_state["off_failure"] = False
                warmup_state["request_count"] = 0
                warmup_state["off_request_count"] = 0
                warmup_trace_headers.clear()
                off_requests_complete.clear()
                request_observations.clear()
                self.assertEqual(capacity_diagnostic.main(success_args), 2)
                self.assertEqual(warmup_trace_headers, [prepared_run_ids[-1]] * 8)
                successful_report = json.loads(
                    success_report_path.read_text(encoding="ascii"),
                )
                self.assertEqual(successful_report["worker"]["resource_abort_reason"], "memory_event", (
                    "all-valid loopback warmup was rejected: "
                    + json.dumps(successful_report["worker"], sort_keys=True)
                ))
                self.assertNotIn("warmup_failure", successful_report["worker"])
                self.assertEqual(successful_report["worker"]["off_probe"], {
                    "submitted": 8, "completed": 8, "http_status": 200,
                })
                self.assertFalse(successful_report["diagnostic_credit"])
                successful_observations = list(request_observations)
                warm_observations = [
                    item for item in successful_observations
                    if item["phase"] == "authenticated_workspace_capacity_warmup"
                ]
                off_observations = [
                    item for item in successful_observations
                    if item["phase"] == "authenticated_workspace_capacity_off_probe"
                ]
                self.assertEqual(len(warm_observations), 8)
                self.assertEqual(len(off_observations), 8)
                warm_by_thread = {item["thread_id"]: item for item in warm_observations}
                off_by_thread = {item["thread_id"]: item for item in off_observations}
                self.assertEqual(len(warm_by_thread), 8)
                self.assertEqual(set(warm_by_thread), set(off_by_thread))
                for thread_id, warm in warm_by_thread.items():
                    off = off_by_thread[thread_id]
                    self.assertEqual(off["client_id"], warm["client_id"])
                    self.assertEqual(off["ssl_context_id"], warm["ssl_context_id"])
                    self.assertFalse(off["socket_live_before"])
                    self.assertFalse(off["connection_reused"])

                failure_root = root / "off-failure"
                failure_root.mkdir(mode=0o700)
                failure_report_path = failure_root / "report.json"
                failure_fingerprint_path = failure_root / "failure-fingerprint.json"
                failure_args = list(args)
                failure_args[failure_args.index("--report") + 1] = str(failure_report_path)
                failure_args[failure_args.index("--failure-report") + 1] = str(
                    failure_fingerprint_path,
                )
                warmup_state["off_failure"] = True
                warmup_state["request_count"] = 0
                warmup_state["off_request_count"] = 0
                off_requests_complete.clear()
                request_observations.clear()
                self.assertEqual(capacity_diagnostic.main(failure_args), 2)
                failed_off_report = json.loads(
                    failure_report_path.read_text(encoding="ascii"),
                )
                self.assertEqual(
                    failed_off_report["worker"]["resource_abort_reason"],
                    "off_probe_failed",
                )
                failed_off_probe = failed_off_report["worker"]["off_probe"]
                self.assertEqual(
                    {key: failed_off_probe[key] for key in ("submitted", "completed", "http_status")},
                    {"submitted": 8, "completed": 8, "http_status": None},
                )
                self.assertEqual(
                    failed_off_probe["diagnostics"][
                        "reason_counts"]["http_status"],
                    1,
                )
                self.assertEqual(
                    failed_off_probe["diagnostics"][
                        "status_classes"]["5xx"],
                    1,
                )
                self.assertFalse(failed_off_report["diagnostic_credit"])
                self.assertTrue(failed_off_report["namespace_closed"])
                self.assertEqual(failed_off_report["remote_plan_cleanup"], "complete")
                off_failure_observations = [
                    item for item in request_observations
                    if item["phase"] == "authenticated_workspace_capacity_off_probe"
                ]
                self.assertEqual(len(off_failure_observations), 8)
                self.assertEqual(
                    sum(item["connection_reused"] is True for item in off_failure_observations),
                    0,
                )
                self.assertEqual(warmup_state["off_request_count"], 8)

                warmup_state["all_ready"] = False
                warmup_state["off_failure"] = False
                warmup_state["request_count"] = 0
                warmup_state["off_request_count"] = 0
                self.assertEqual(capacity_diagnostic.main(args), 2)

            raw_report = json.loads(report_path.read_text(encoding="ascii"))
            self.assertEqual(raw_report["workload"], capacity_diagnostic.HTML_WORKLOAD)
            self.assertEqual(raw_report["worker"]["status"], "incomplete")
            self.assertEqual(raw_report["worker"]["resource_abort_reason"], "off_warmup_failed")
            self.assertEqual(raw_report["worker"]["off_probe"], {
                "submitted": 0, "completed": 0, "http_status": None,
            })
            warmup = raw_report["worker"]["warmup_failure"]
            self.assertEqual(
                capacity_diagnostic._project_warmup_failure(warmup, concurrency=8), warmup,
            )
            extra_warmup_field = {**warmup, "untrusted": "private-value"}
            self.assertIsNone(capacity_diagnostic._project_warmup_failure(
                extra_warmup_field, concurrency=8,
            ))
            oversized_count = {
                **warmup,
                "failure_counts": {
                    **warmup["failure_counts"], "non_200": 9,
                },
            }
            self.assertIsNone(capacity_diagnostic._project_warmup_failure(
                oversized_count, concurrency=8,
            ))
            unavailable_markers = capacity_diagnostic._new_warmup_failure(1)
            capacity_diagnostic._record_warmup_result(
                unavailable_markers,
                external_load.RequestResult(
                    "warmup", "GET", "/tournaments/fixture", 200, 10.0,
                    False, 128, html_content_type_ok=True,
                    html_page_marker_ok=False, html_content_encoding="identity",
                    html_marker_flags=None,
                ),
            )
            projected_unavailable = capacity_diagnostic._project_warmup_failure(
                unavailable_markers, concurrency=1,
            )
            self.assertIsNotNone(projected_unavailable)
            self.assertEqual(unavailable_markers["marker_parsed_results"], 0)
            self.assertEqual(unavailable_markers["failure_counts"]["marker_parse_unavailable"], 1)
            self.assertEqual(unavailable_markers["failure_counts"]["page_marker_missing"], 0)
            self.assertEqual(unavailable_markers["failure_counts"]["marker_lifecycle_missing"], 0)
            self.assertEqual(warmup["submitted"], 8)
            self.assertEqual(warmup["results"], 8)
            self.assertEqual(warmup["future_exceptions"], 0)
            self.assertEqual(warmup["future_timeouts"], 0)
            self.assertEqual(warmup["http_status_counts"], {"200": 6, "503": 1})
            self.assertEqual(warmup["content_encoding_counts"], {
                "br": 0, "deflate": 0, "gzip": 1,
                "identity": 6, "other": 0, "unknown": 1,
            })
            self.assertEqual(warmup["failure_counts"]["request_exception"], 1)
            self.assertEqual(warmup["exception_class_counts"]["TimeoutError"], 0)
            self.assertEqual(
                sum(warmup["exception_class_counts"].values()), 1,
                f"closed exception projection: {json.dumps(warmup['exception_class_counts'], sort_keys=True)}",
            )
            self.assertEqual(warmup["failure_counts"]["non_200"], 1)
            self.assertEqual(warmup["failure_counts"]["content_type_mismatch"], 1)
            self.assertGreaterEqual(warmup["failure_counts"]["page_marker_missing"], 4)
            self.assertGreaterEqual(warmup["failure_counts"]["marker_lifecycle_missing"], 1)
            self.assertGreaterEqual(warmup["failure_counts"]["marker_authenticated_header_missing"], 1)
            self.assertGreaterEqual(warmup["failure_counts"]["marker_workspace_not_ready"], 2)
            self.assertGreaterEqual(warmup["failure_counts"]["marker_detail_fallback_missing"], 1)
            self.assertEqual(len(request_encodings), 40)
            self.assertEqual(set(request_encodings), {"identity"})
            self.assertEqual(
                set(request_paths), {"/tournaments/ssr-fixture-0001"},
            )
            self.assertTrue(raw_report["namespace_closed"])
            self.assertEqual(raw_report["remote_plan_cleanup"], "complete")
            self.assertFalse(raw_report["diagnostic_credit"])

            sanitizer_stdout = io.StringIO()
            with patch.dict(os.environ, {
                "SOURCE_GIT_SHA": source_sha, "APP_TARGET_SHA": source_sha,
                "SOURCE_BINDING_BASE64": "", "SOURCE_BINDING_SHA256": "",
            }), patch.object(
                capacity_diagnostic.external_load, "EXPECTED_ORIGIN", loopback_origin,
            ), redirect_stdout(sanitizer_stdout):
                sanitizer_returncode = capacity_diagnostic.main([
                    "sanitize-report", "--input", str(report_path),
                    "--output", str(output_path), "--manifest", str(manifest_path),
                    "--source-sha", source_sha, "--app-target-sha", source_sha,
                    "--external-run-id", "40191312869", "--external-run-attempt", "1",
                    "--workload", capacity_diagnostic.HTML_WORKLOAD,
                ])
            self.assertEqual(sanitizer_returncode, 0, sanitizer_stdout.getvalue())
            self.assertEqual(sanitizer_stdout.getvalue().strip(), "INVALID")
            sanitized_report = json.loads(output_path.read_text(encoding="ascii"))
            self.assertEqual(sanitized_report["status"], "incomplete")
            self.assertEqual(sanitized_report["worker"]["off_probe"], {
                "submitted": 0, "completed": 0, "http_status": None,
            })
            self.assertEqual(sanitized_report["worker"]["warmup_failure"], warmup)
            self.assertFalse(sanitized_report["passed"])
            self.assertFalse(sanitized_report["matrix_credit"])
            self.assertFalse(sanitized_report["slo_credit"])
            self.assertFalse(sanitized_report["diagnostic_credit"])

            fingerprint = json.loads(fingerprint_path.read_text(encoding="ascii"))
            self.assertEqual(fingerprint["event"], "ssr_capacity_parent_fingerprint")
            self.assertEqual(fingerprint["workload"], capacity_diagnostic.HTML_WORKLOAD)
            self.assertFalse(fingerprint["passed"])
            self.assertFalse(fingerprint["diagnostic_credit"])
            self.assertEqual(fingerprint["worker"]["reason"], "off_warmup_failed")
            self.assertEqual(fingerprint["worker"]["submitted"], 0)
            self.assertEqual(fingerprint["worker"]["completed"], 0)
            self.assertEqual(fingerprint["worker"]["warmup_failure"], warmup)
            self.assertEqual(fingerprint["runner"]["reason"], "runner_snapshot_unavailable")
            self.assertEqual(fingerprint["cleanup"]["transport"], {
                "stage": "complete", "return_code": 0,
                "stdout_shape": "summary_marker", "child_state": "reaped",
            })
            self.assertIsNone(capacity_diagnostic._project_capacity_report(fingerprint))
            fingerprint_text = json.dumps(fingerprint, sort_keys=True)
            self.assertNotIn("ssr-fixture-0001", fingerprint_text)
            self.assertNotIn("fixture-user-", fingerprint_text)
            self.assertNotIn(loopback_origin, fingerprint_text)
            self.assertNotIn(str(root), fingerprint_text)
            raw_report_text = report_path.read_text(encoding="ascii")
            sanitized_text = output_path.read_text(encoding="ascii")
            tokens = ("00" + "s" * 62, "00" + "c" * 62)
            self.assertFalse(any(token in raw_report_text for token in tokens))
            self.assertFalse(any(token in sanitized_text for token in tokens))
            self.assertNotIn("ssr-fixture-0001", raw_report_text)
            self.assertNotIn("fixture-user-", raw_report_text)
            self.assertNotIn(loopback_origin, raw_report_text)
            self.assertNotIn("ssr-fixture-0001", sanitized_text)
            self.assertNotIn("fixture-user-", sanitized_text)
            self.assertNotIn(loopback_origin, sanitized_text)

    def test_capacity_closed_loop_reuses_warmed_executor_and_never_zero_waits(self) -> None:
        local = threading.local()
        executor = ThreadPoolExecutor(max_workers=1)
        warmed_thread = executor.submit(
            lambda: (setattr(local, "http11_client", "warm"), threading.get_ident())[1]
        ).result(timeout=2)
        guard_calls = 0
        wait_timeouts: list[float] = []
        real_wait = external_load.wait

        def stop_after_submit() -> str | None:
            nonlocal guard_calls
            guard_calls += 1
            return None if guard_calls == 1 else "memory_floor"

        def request_builder(_origin, _actor, _phase, _timeout):
            self.assertEqual(getattr(local, "http11_client", None), "warm")
            time.sleep(0.08)
            return SimpleNamespace(
                ok=True, status=200, elapsed_ms=80.0, response_bytes=1, error_kind=None,
            )

        def observed_wait(*args, **kwargs):
            wait_timeouts.append(float(kwargs.get("timeout", args[1] if len(args) > 1 else 0)))
            return real_wait(*args, **kwargs)

        actor = external_load.VirtualUser("u", "t", "s" * 32, "c" * 32)
        now_ms = time.time_ns() // 1_000_000
        try:
            with patch.object(external_load, "wait", side_effect=observed_wait):
                result = external_load.run_authenticated_workspace_capacity_phase(
                    "http://127.0.0.1:3000", [actor],
                    phase="test_capacity", duration_seconds=20,
                    start_at_epoch_ms=now_ms, end_at_epoch_ms=now_ms + 20_000,
                    concurrency=1, timeout=1.0, request_builder=request_builder,
                    stop_requested=stop_after_submit, executor=executor,
                )
            self.assertTrue(result["aborted"])
            self.assertEqual(result["completed"], 1)
            self.assertTrue(wait_timeouts)
            self.assertTrue(all(timeout > 0 for timeout in wait_timeouts))
            self.assertEqual(executor.submit(threading.get_ident).result(timeout=2), warmed_thread)
        finally:
            executor.shutdown(wait=True, cancel_futures=True)

    def test_ssr_capacity_parent_hides_and_restores_only_exact_ssh_material(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ssh_dir = Path(directory) / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            os.chmod(ssh_dir, 0o700)
            for name, contents in (
                ("config", b"Host *\nStrictHostKeyChecking yes\n"),
                ("id_ed25519", b"safe-test-key-material\n"),
                ("known_hosts", b"host ssh-ed25519 AAAA\n"),
            ):
                path = ssh_dir / name
                path.write_bytes(contents)
                os.chmod(path, 0o600)
            contents, lifecycle = capacity_diagnostic._hide_parent_ssh_material(ssh_dir)
            self.assertFalse(ssh_dir.exists())
            capacity_diagnostic._restore_parent_ssh_material(ssh_dir, contents, lifecycle)
            self.assertEqual(
                {path.name for path in ssh_dir.iterdir()},
                {"config", "id_ed25519", "known_hosts"},
            )
            for path in ssh_dir.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_ssr_capacity_parent_rejects_ssh_symlink_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ssh_dir = root / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            target = root / "target"
            target.write_bytes(b"unchanged")
            for name, contents in (
                ("id_ed25519", b"key\n"), ("known_hosts", b"host ssh-ed25519 AAAA\n"),
            ):
                path = ssh_dir / name
                path.write_bytes(contents)
                os.chmod(path, 0o600)
            (ssh_dir / "config").symlink_to(target)
            with self.assertRaises((OSError, ValueError)):
                capacity_diagnostic._hide_parent_ssh_material(ssh_dir)
            self.assertEqual(target.read_bytes(), b"unchanged")

    def test_node_memory_event_parser_is_closed_bounded_and_preserves_unknown_cgroup(self) -> None:
        fields = {
            "service": "web", "run_id": "a" * 32, "phase": "off", "sample_count": "5",
            "status": "complete", "cgroup_sample_count": "0",
            "gc_duration_ms": "1.250", "gc_status": "complete", "gc_overflow": "false",
        }
        for prefix in ("rss", "heap_total", "heap_used", "heap_limit", "external", "array_buffers"):
            for suffix in ("min", "max", "mean"):
                fields[f"{prefix}_{suffix}_bytes"] = "100"
        for key in (
            "cgroup_memory_current_start_bytes", "cgroup_memory_current_end_bytes",
            "cgroup_memory_current_sampled_max_bytes", "cgroup_memory_peak_start_bytes",
            "cgroup_memory_peak_end_bytes", "cgroup_memory_peak_sampled_max_bytes",
            "memory_events_low_sampled_delta", "memory_events_high_sampled_delta",
            "memory_events_max_sampled_delta", "memory_events_oom_sampled_delta",
            "memory_events_oom_kill_sampled_delta", "memory_events_oom_group_kill_sampled_delta",
        ):
            fields[key] = "unknown"
        fields.update({
            "sampled_window_start_elapsed_ms": "0", "sampled_window_end_elapsed_ms": "16000",
            "sampled_window_duration_ms": "16000", "cgroup_memory_status": "unavailable",
            "cgroup_memory_reason": "hierarchy_unavailable",
        })
        for key in ("gc_count", "gc_major_count", "gc_minor_count", "gc_incremental_count", "gc_weakcb_count", "gc_other_count"):
            fields[key] = "0"
        message = "cpu_diagnostic_memory " + " ".join(f"{key}={value}" for key, value in fields.items())
        parsed = diagnostic_plan_tool._parse_node_memory_event(message)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertIsNone(parsed["cgroup_memory_peak_end_bytes"])
        self.assertEqual(parsed["rss_max_bytes"], 100)
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(
            message.replace("sampled_window_end_elapsed_ms=16000", "sampled_window_end_elapsed_ms=20001")
            .replace("sampled_window_duration_ms=16000", "sampled_window_duration_ms=20001")
        ))
        typed_120s_message = (
            message.replace("sampled_window_start_elapsed_ms=0", "sampled_window_start_elapsed_ms=97")
            .replace("sampled_window_end_elapsed_ms=16000", "sampled_window_end_elapsed_ms=120022")
            .replace("sampled_window_duration_ms=16000", "sampled_window_duration_ms=119925")
        )
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(typed_120s_message))
        typed_120s = diagnostic_plan_tool._parse_node_memory_event(
            typed_120s_message,
            max_sampled_window_ms=120_000,
            max_sampled_window_end_ms=120_500,
        )
        self.assertIsNotNone(typed_120s)
        assert typed_120s is not None
        self.assertEqual(typed_120s["sampled_window_duration_ms"], 119_925)
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(
            typed_120s_message.replace(
                "sampled_window_end_elapsed_ms=120022", "sampled_window_end_elapsed_ms=120501",
            ).replace(
                "sampled_window_duration_ms=119925", "sampled_window_duration_ms=120404",
            ),
            max_sampled_window_ms=120_000,
            max_sampled_window_end_ms=120_500,
        ))
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(
            typed_120s_message.replace(
                "sampled_window_start_elapsed_ms=97", "sampled_window_start_elapsed_ms=0",
            ).replace(
                "sampled_window_end_elapsed_ms=120022", "sampled_window_end_elapsed_ms=120001",
            ).replace(
                "sampled_window_duration_ms=119925", "sampled_window_duration_ms=120001",
            ),
            max_sampled_window_ms=120_000,
            max_sampled_window_end_ms=120_500,
        ))
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(
            message, max_sampled_window_ms=diagnostic_plan_tool.MAX_TOTAL_WINDOW_MS + 1,
        ))
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(f"{message} token=private"))
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(message.replace("run_id=" + "a" * 32, "run_id=bad")))

    def test_cpu_only_evaluator_is_typed_zero_credit_and_fails_closed(self) -> None:
        protocol_fixture = Path(__file__).parent / "fixtures/cpu-diagnostic-memory-complete-v1.protocol"
        fixture_line = protocol_fixture.read_text(encoding="ascii").strip()
        node_event = diagnostic_plan_tool._parse_node_memory_event(fixture_line)
        self.assertIsNotNone(node_event)
        assert node_event is not None
        self.assertEqual(node_event["cgroup_memory_status"], "complete")
        self.assertEqual(node_event["sampled_window_duration_ms"], 16_000)
        self.assertIsNone(diagnostic_plan_tool._parse_node_memory_event(
            fixture_line.replace("cgroup_memory_current_sampled_max_bytes", "cgroup_memory_current_max_bytes")
        ))
        report = {
            "schema": 1,
            "workload": cpu_pair.WORKLOAD,
            "fixture_kind": "cpu_diagnostic_only_v1",
            "capacity_slo_credit": False,
            "diagnostic_credit": False,
            "source_sha": "a" * 40,
            "app_target_sha": "b" * 40,
            "external_run_id": "12345",
            "external_run_attempt": "1",
            "status": "complete",
            "fixture_manifest_sha256": "c" * 64,
            "namespace_closed": True,
            "plan_cleanup": "complete",
            "failure_stage": "none",
            "failure_code": "none",
            "canonical_fixture": {
                "fixture_kind": "cpu_diagnostic_only_v1",
                "tournaments": 1,
                "users": 14,
                "users_per_tournament": 14,
                "selected_actors": 8,
            },
            "actor_payload_bytes": 2048,
            "workload_contract": {
                "actors": 8,
                "requests_per_phase": 500,
                "phase_window_ms": 20_000,
                "idle_between_phases_ms": 5_000,
                "max_inflight": 8,
            },
            "service_cpu_usage": {"status": "complete", "reason": "none", "rows": [{"service": "api"}] * 2 + [{"service": "web"}] * 2},
            "cpu_profile_attribution": {
                "status": "complete",
                "reason": "none",
                "rows": [
                    {
                        "service": "api", "expected_targets": 2, "observed_targets": 2,
                        "event_count": 2, "total_cpu_us": 1_000_000, "sample_count": None,
                        "timer": "thread_cpu", "observation_unit": "calls",
                        "categories": [{"category": "other", "cpu_us": 1_000_000, "observations": 10}],
                        "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                             "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                    },
                    {
                        "service": "web", "expected_targets": 1, "observed_targets": 1,
                        "event_count": 1, "total_cpu_us": 1_000_000, "sample_count": 100,
                        "timer": "v8_cpu", "observation_unit": "samples",
                        "categories": [{"category": "other", "cpu_us": 1_000_000, "observations": 100}],
                        "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                             "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                    },
                ],
            },
            "memory_attribution": {
                "status": "complete", "reason": "none", "cgroup_memory_status": "complete",
                "cgroup_memory_reason": "none",
                "rows": [
                    {
                        **node_event, "phase": phase, "status": "complete",
                        "cgroup_memory_status": "complete", "cgroup_memory_reason": "none",
                        "expected_targets": 1,
                        "observed_targets": 1, "event_count": 1, "duplicate_count": 0,
                        "sample_count": 5, "rss_min_bytes": 100, "rss_max_bytes": 100,
                        "rss_mean_bytes": 1500, "heap_total_max_bytes": 900,
                        "heap_used_max_bytes": 700, "heap_limit_max_bytes": 8000,
                        "external_max_bytes": 100, "array_buffers_max_bytes": 100,
                        "gc_status": "complete", "gc_overflow": False,
                        "gc_count": 1, "gc_duration_ms": 0.5,
                    }
                    for phase in ("off", "on")
                ],
            },
            "result": {
                "capture_complete": True,
                "all_expected_statuses": True,
                "warmup": {"expected_actors": 8, "authenticated_200": 8, "page_warm_200": 8},
                **{
                    phase: {
                        "complete": True,
                        "all_expected_statuses": True,
                        "scheduled": 500,
                        "submitted": 500,
                        "completed": 500,
                        "completed_in_window": 500,
                        "status_counts": {"200": 500},
                        "latency_ms": {"count": 500, "p50": 20.0, "p95": 25.0, "p99": 30.0},
                    }
                    for phase in ("off", "on")
                },
                "quality_gate": {
                    "status": "passed",
                    "request_p95_delta_percent": 2.0,
                    "service_cpu_delta_percentage_points": {"api": 1.0, "web": -2.0},
                },
            },
        }
        expected = {
            "source_sha": "a" * 40,
            "app_target_sha": "b" * 40,
            "run_id": "12345",
            "attempt": "1",
            "manifest_sha256": "c" * 64,
        }
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        # Request 500 is scheduled at 19.96s; a 90ms response finishes at
        # 20.05s, inside the existing bounded drain. Keep the nominal-window
        # count truthful while still requiring all 500 successful responses.
        for phase in ("off", "on"):
            report["result"][phase]["completed_in_window"] = 499
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        report["result"]["off"]["completed"] = 499
        self.assertEqual(
            cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID"
        )
        report["result"]["off"]["completed"] = 500
        report["result"]["on"]["status_counts"] = {"200": 499, "500": 1}
        report["result"]["on"]["all_expected_statuses"] = False
        self.assertEqual(
            cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID"
        )
        report["result"]["on"]["status_counts"] = {"200": 500}
        report["result"]["on"]["all_expected_statuses"] = True
        for row in report["memory_attribution"]["rows"]:
            row["cgroup_sample_count"] = 4
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID")
        for row in report["memory_attribution"]["rows"]:
            row["cgroup_sample_count"] = 5
            row["cgroup_memory_reason"] = "file_unavailable"
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID")
        report["memory_attribution"]["cgroup_memory_reason"] = "none"
        for row in report["memory_attribution"]["rows"]:
            row["cgroup_memory_reason"] = "none"
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        report["memory_attribution"]["cgroup_memory_status"] = "unknown"
        report["memory_attribution"]["cgroup_memory_reason"] = "hierarchy_unavailable"
        for row in report["memory_attribution"]["rows"]:
            row["cgroup_memory_status"] = "unknown"
            row["cgroup_memory_reason"] = "hierarchy_unavailable"
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        report["memory_attribution"]["cgroup_memory_status"] = "complete"
        report["memory_attribution"]["cgroup_memory_reason"] = "none"
        for row in report["memory_attribution"]["rows"]:
            row["cgroup_memory_status"] = "complete"
            row["cgroup_memory_reason"] = "none"
        for row in report["memory_attribution"]["rows"]:
            row["sampled_window_end_elapsed_ms"] = 16_037
            row["sampled_window_duration_ms"] = 16_037
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        for row in report["memory_attribution"]["rows"]:
            row["sampled_window_start_elapsed_ms"] = 1_000
            row["sampled_window_end_elapsed_ms"] = 999
            row["sampled_window_duration_ms"] = -1
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID")
        for row in report["memory_attribution"]["rows"]:
            row["sampled_window_start_elapsed_ms"] = 0
            row["sampled_window_end_elapsed_ms"] = 16_000
            row["sampled_window_duration_ms"] = 16_000
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "PASS")
        for row in report["memory_attribution"]["rows"]:
            row["sampled_window_end_elapsed_ms"] = 20_001
            row["sampled_window_duration_ms"] = 20_001
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID")
        for row in report["memory_attribution"]["rows"]:
            row["sampled_window_end_elapsed_ms"] = 16_000
            row["sampled_window_duration_ms"] = 16_000
        report["result"]["quality_gate"]["request_p95_delta_percent"] = 5.1
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "FAIL")
        report["canonical_fixture"]["users"] = 20_000
        self.assertEqual(cpu_pair.evaluate_cpu_only_report(report, **expected), "INVALID")
        report["canonical_fixture"]["users"] = 14
        self.assertEqual(
            cpu_pair.evaluate_cpu_only_report(report, **{**expected, "source_sha": "d" * 40}),
            "INVALID",
        )

    def test_preflight_fallback_report_is_bound_and_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            manifest = root / "manifest.json"
            raw_manifest = b'{"schema":1,"fixture":"private"}\n'
            manifest.write_bytes(raw_manifest)
            manifest.chmod(0o600)
            report = root / "report.json"
            report_value = {
                "schema": 1,
                "workload": cpu_pair.WORKLOAD,
                "fixture_kind": "cpu_diagnostic_only_v1",
                "source_sha": "a" * 40,
                "app_target_sha": "b" * 40,
                "external_run_id": "12345",
                "external_run_attempt": "1",
                "status": "incomplete",
                "failure_stage": "unknown",
                "failure_code": "unknown",
                "capacity_slo_credit": False,
                "diagnostic_credit": False,
                "fixture_manifest_sha256": hashlib.sha256(raw_manifest).hexdigest(),
                "canonical_fixture": {
                    "fixture_kind": "cpu_diagnostic_only_v1", "tournaments": 1,
                    "users": 14, "users_per_tournament": 14, "selected_actors": 8,
                },
                "namespace_closed": False,
                "plan_cleanup": "unknown",
                "memory_attribution": {
                    "status": "incomplete", "reason": "incomplete",
                    "cgroup_memory_status": "unknown",
                    "rows": [{
                        "service": "web", "phase": "off", "status": "incomplete",
                        "cgroup_memory_status": "unknown", "gc_status": "unavailable",
                        "gc_overflow": False, "sample_count": 3, "rss_max_bytes": 12345,
                        "cgroup_memory_peak_end_bytes": None, "secret": "must not escape",
                    }],
                },
            }
            cpu_pair._write_report(report, report_value)
            output = root / "public.json"
            command = [
                sys.executable, str(Path(cpu_pair.__file__)), "sanitize-report",
                "--input", str(report), "--output", str(output), "--manifest", str(manifest),
                "--source-sha", "a" * 40, "--app-target-sha", "b" * 40,
                "--external-run-id", "12345", "--external-run-attempt", "1",
                "--fixture-kind", "cpu_diagnostic_only_v1",
            ]
            accepted = subprocess.run(command, capture_output=True, check=False)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            projected = json.loads(output.read_text(encoding="ascii"))
            self.assertEqual(projected["status"], "incomplete")
            self.assertFalse(projected["capacity_slo_credit"])
            self.assertFalse(projected["diagnostic_credit"])
            self.assertEqual(projected["source_sha"], "a" * 40)
            self.assertEqual(projected["external_run_id"], "12345")
            self.assertEqual(projected["memory_attribution"]["rows"][0]["rss_max_bytes"], 12345)
            self.assertIsNone(projected["memory_attribution"]["rows"][0]["cgroup_memory_peak_end_bytes"])
            self.assertNotIn("private", output.read_text(encoding="ascii"))
            self.assertNotIn("must not escape", output.read_text(encoding="ascii"))
            mismatch = [*command]
            mismatch[mismatch.index("--manifest") + 1] = str(root / "wrong-manifest.json")
            wrong = root / "wrong-manifest.json"
            wrong.write_bytes(b'{"schema":1,"fixture":"different"}\n')
            wrong.chmod(0o600)
            rejected = subprocess.run(mismatch, capture_output=True, check=False)
            self.assertNotEqual(rejected.returncode, 0)

    def test_pair_quality_gate_keeps_capture_and_overhead_separate(self) -> None:
        off = {"latency_ms": {"p95": 100.0}}
        on = {"latency_ms": {"p95": 104.0}}
        self.assertEqual(
            cpu_pair._quality_gate(
                off, on,
                service_cpu_delta_percentage_points={"api": 3.0, "web": 2.5},
            )["status"],
            "passed",
        )
        unavailable_cpu = cpu_pair._quality_gate(
            off, on, service_cpu_delta_percentage_points=None
        )
        self.assertEqual(unavailable_cpu["status"], "unmeasured")
        self.assertEqual(
            unavailable_cpu["service_cpu_within_limit"],
            {"api": None, "web": None},
        )
        excessive_latency = cpu_pair._quality_gate(
            off, {"latency_ms": {"p95": 106.0}},
            service_cpu_delta_percentage_points=None,
        )
        self.assertEqual(excessive_latency["status"], "failed")
        excessive_cpu = cpu_pair._quality_gate(
            off, on,
            service_cpu_delta_percentage_points={"api": 3.01, "web": 0.0},
        )
        self.assertEqual(excessive_cpu["status"], "failed")

    def test_cpu_usage_aggregation_uses_process_cpu_and_rejects_incomplete_targets(self) -> None:
        rows = []
        for service, phase, targets, cpu_ns in (
            ("api", "off", 2, 4_000_000_000),
            ("api", "on", 2, 4_400_000_000),
            ("web", "off", 1, 1_000_000_000),
            ("web", "on", 1, 1_200_000_000),
        ):
            rows.append({
                "service": service,
                "phase": phase,
                "expected_targets": targets,
                "observed_targets": targets,
                "event_count": targets,
                "cpu_ns": cpu_ns,
                "window_ms_min": 20_000,
                "window_ms_max": 20_000,
                "start_lag_ms_min": 0,
                "start_lag_ms_max": 0,
                "end_lag_ms_min": 0,
                "end_lag_ms_max": 0,
                "duplicate_count": 0,
                "timing_complete": True,
            })
        summary = {
            "status": "expired_plans_removed",
            "service_count": 2,
            "usage_status": "complete",
            "usage_reason": "none",
            "usage_rows": rows,
            "profile_status": "complete",
            "profile_reason": "none",
            "profile_rejections": _profile_rejections(),
            "profile_rows": [
                {
                    "service": "api", "expected_targets": 2, "observed_targets": 2,
                    "event_count": 2, "timer": "thread_cpu", "observation_unit": "calls",
                    "total_cpu_us": 2_000_000, "sample_count": None,
                    "sample_class_counts": None,
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "categories": [{
                        "category": "repo.get_current_user", "cpu_us": 50_000,
                        "observations": 100,
                    }],
                    "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                         "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                },
                {
                    "service": "web", "expected_targets": 1, "observed_targets": 1,
                    "event_count": 1, "timer": "v8_cpu", "observation_unit": "samples",
                    "total_cpu_us": 1_000_000, "sample_count": 100,
                    "sample_class_counts": {
                        "idle": 0, "garbage_collector": 0, "program": 0,
                        "unmapped_busy": 100, "known_category": 0, "unclassified": 0,
                    },
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "categories": [{"category": "other", "cpu_us": 1_000_000, "observations": 100}],
                    "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                         "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                },
            ],
            "memory_status": "incomplete",
            "memory_reason": "incomplete",
            "cgroup_memory_status": "unknown",
            "cgroup_memory_reason": "hierarchy_unavailable",
            "memory_rows": [],
        }
        validated = cpu_pair._validate_usage_summary(summary)
        deltas = cpu_pair._usage_delta_percentage_points(validated)
        self.assertEqual(deltas, {"api": 2.0, "web": 1.0})
        self.assertEqual(
            cpu_pair._quality_gate(
                {"latency_ms": {"p95": 100.0}},
                {"latency_ms": {"p95": 104.0}},
                service_cpu_delta_percentage_points=deltas,
            )["status"],
            "passed",
        )
        rows[1]["duplicate_count"] = 1
        rows[1]["cpu_ns"] = None
        rows[1]["timing_complete"] = False
        incomplete = dict(summary, usage_status="incomplete", usage_reason="duplicate")
        validated_incomplete = cpu_pair._validate_usage_summary(incomplete)
        self.assertIsNotNone(validated_incomplete)
        self.assertIsNone(cpu_pair._usage_delta_percentage_points(validated_incomplete))
        rows[1]["duplicate_count"] = 0
        rows[1]["cpu_ns"] = 4_200_000_000
        rows[1]["timing_complete"] = True
        rows[1]["start_lag_ms_max"] = 251
        self.assertIsNone(cpu_pair._validate_usage_summary(summary))
        rows[1]["start_lag_ms_max"] = 0
        summary["profile_rows"][0]["categories"][0]["category"] = "raw_function_name"
        self.assertIsNone(cpu_pair._validate_usage_summary(summary))

    def test_pair_capture_completeness_preserves_http_500_as_observation(self) -> None:
        now_ms = time.time_ns() // 1_000_000
        plan = {
            "run_id": "a" * 32,
            "off_start_ms": now_ms + 40,
            "off_end_ms": now_ms + 1_040,
            "on_start_ms": now_ms + 1_290,
            "on_end_ms": now_ms + 2_290,
        }
        actors = [
            external_load.VirtualUser(
                "diagnostic-user", "same-workspace", f"s{index:031d}", f"c{index:031d}"
            )
            for index in range(8)
        ]
        self.assertIsNot(cpu_pair.external_load, external_load)

        def server_error(*_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                status=500,
                error_kind="unexpected_status",
                elapsed_ms=12.0,
                finished_at_monotonic=time.monotonic(),
                ok=False,
            )

        with (
            patch.object(cpu_pair, "LEG_MS", 1_000),
            patch.object(cpu_pair, "REQUESTS_PER_LEG", 4),
            patch.object(cpu_pair.external_load, "_page_request", side_effect=server_error) as request,
            patch.object(
                cpu_pair.external_load, "_page_request_http11_keepalive",
                side_effect=AssertionError("network tripwire: HTTP transport reached"),
            ) as transport_tripwire,
            patch.object(
                cpu_pair.external_load, "urlopen",
                side_effect=AssertionError("network tripwire: urllib reached"),
            ) as urllib_tripwire,
            ThreadPoolExecutor(max_workers=8) as executor,
        ):
            capture = cpu_pair._leg(
                "https://old-sparky.com",
                actors,
                ("session", "csrf"),
                plan,
                "off",
                executor,
            )
        self.assertTrue(capture["complete"])
        self.assertFalse(capture["all_expected_statuses"])
        self.assertEqual(capture["scheduled"], 4)
        self.assertEqual(capture["submitted"], 4)
        self.assertEqual(capture["completed"], 4)
        self.assertEqual(capture["successful"], 0)
        self.assertEqual(capture["error_count"], 4)
        self.assertTrue(capture["drained_before_deadline"])
        self.assertEqual(capture["status_counts"], {"500": 4})
        self.assertEqual(capture["error_kinds"], {"unexpected_status": 4})
        self.assertEqual(request.call_count, 4)
        transport_tripwire.assert_not_called()
        urllib_tripwire.assert_not_called()

        def run_synthetic_leg(last_response_seconds: float) -> dict[str, object]:
            clock = [100.0]
            index = [0]
            synthetic_plan = {
                "run_id": "d" * 32,
                "off_start_ms": 100_000,
                "off_end_ms": 120_000,
                "on_start_ms": 125_000,
                "on_end_ms": 145_000,
            }

            def successful_request(
                *_args: object, **_kwargs: object
            ) -> SimpleNamespace:
                current_index = index[0]
                index[0] += 1
                latency = last_response_seconds if current_index == 499 else 0.01
                return SimpleNamespace(
                    status=200,
                    error_kind=None,
                    elapsed_ms=latency * 1000,
                    finished_at_monotonic=clock[0] + latency,
                    ok=True,
                )

            class ImmediateExecutor:
                def submit(self, callback):
                    future = Future()
                    future.set_result(callback())
                    return future

            def advance_wait(futures, *, timeout, return_when):
                del return_when
                end = clock[0] + max(timeout, 0.0)
                finished = {
                    future
                    for future in futures
                    if future.result().finished_at_monotonic <= end
                }
                if finished:
                    clock[0] = max(
                        clock[0],
                        max(
                            future.result().finished_at_monotonic
                            for future in finished
                        ),
                    )
                    return finished, set(futures) - finished
                clock[0] = end
                return set(), set(futures)

            with (
                patch.object(cpu_pair, "_wait_until", return_value=100.0),
                patch.object(cpu_pair.time, "monotonic", side_effect=lambda: clock[0]),
                patch.object(
                    cpu_pair.time,
                    "sleep",
                    side_effect=lambda delay: clock.__setitem__(0, clock[0] + delay),
                ),
                patch.object(cpu_pair, "wait", side_effect=advance_wait),
                patch.object(
                    cpu_pair.external_load,
                    "_page_request",
                    side_effect=successful_request,
                ),
            ):
                return cpu_pair._leg(
                    "https://old-sparky.com",
                    actors,
                    ("session", "csrf"),
                    synthetic_plan,
                    "off",
                    ImmediateExecutor(),
                )

        in_drain = run_synthetic_leg(0.09)
        self.assertTrue(in_drain["complete"])
        self.assertTrue(in_drain["all_expected_statuses"])
        self.assertEqual(in_drain["submitted"], 500)
        self.assertEqual(in_drain["completed"], 500)
        self.assertEqual(in_drain["successful"], 500)
        self.assertEqual(in_drain["error_count"], 0)
        self.assertTrue(in_drain["drained_before_deadline"])
        self.assertEqual(in_drain["error_kinds"], {"none": 500})
        self.assertEqual(in_drain["completed_in_window"], 499)
        self.assertEqual(in_drain["drain_deadline_ms"], 125_000)
        self.assertAlmostEqual(in_drain["elapsed_seconds"], 20.05, places=6)
        with self.assertRaises(cpu_pair.PairError):
            run_synthetic_leg(5.05)

        # Exercise the complete worker callback without HTTP. In particular,
        # capture completion must be published before the parent-only CPU
        # quality gate runs; the callback must not read a field it has not
        # assigned yet or convert a complete capture to worker failure.
        actor_payload = {
            "schema": 1,
            "workload": cpu_pair.WORKLOAD,
            "origin": external_load.EXPECTED_ORIGIN,
            "session_cookie_name": "session",
            "csrf_cookie_name": "csrf",
            "actors": [
                {
                    "tournament_slug": "same-workspace",
                    "session_token": f"s{index:031d}",
                    "csrf_token": f"c{index:042d}.{'a' * 64}",
                }
                for index in range(8)
            ],
        }
        now_ms = time.time_ns() // 1_000_000
        worker_plan = {
            "schema": 1,
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "release_slug": "release-bbbbbbbbbbbb",
            "workload": cpu_pair.WORKLOAD,
            "off_start_ms": now_ms + 50_000,
            "off_end_ms": now_ms + 70_000,
            "on_start_ms": now_ms + 75_000,
            "on_end_ms": now_ms + 95_000,
        }
        worker_payload = {
            "schema": 1,
            "workload": cpu_pair.WORKLOAD,
            "actor_payload": actor_payload,
            "plan": worker_plan,
            "external_run_attempt": "1",
        }
        worker_bytes = json.dumps(
            worker_payload, sort_keys=True, separators=(",", ":")
        ).encode("ascii") + b"\n"

        class _ExecutorStub:
            def shutdown(self, *, wait: bool, cancel_futures: bool) -> None:
                self.shutdown_args = (wait, cancel_futures)

        executor_stub = _ExecutorStub()
        leg_result = {
            "scheduled": 500,
            "submitted": 500,
            "completed": 500,
            "completed_in_window": 500,
            "successful": 500,
            "error_count": 0,
            "drained_before_deadline": True,
            "status_counts": {"200": 500},
            "error_kinds": {"none": 500},
            "latency_ms": {"count": 500, "p50": 10.0, "p95": 20.0, "p99": 30.0},
            "elapsed_seconds": 20.0,
            "drain_deadline_ms": worker_plan["on_end_ms"] + 5_000,
            "complete": True,
            "all_expected_statuses": True,
        }
        with (
            patch.object(cpu_pair.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(worker_bytes))),
            patch.dict(os.environ, {"SOURCE_GIT_SHA": "b" * 40}),
            patch.object(cpu_pair, "_warmup", return_value=(8, 8, 8, executor_stub)),
            patch.object(cpu_pair, "_leg", side_effect=[dict(leg_result), dict(leg_result)]),
        ):
            worker_report = cpu_pair._worker_callback({
                "pair_payload_sha256": cpu_pair.hashlib.sha256(worker_bytes).hexdigest(),
                "binding": {
                    "source_git_sha": "b" * 40,
                    "app_target_sha": "b" * 40,
                    "source_binding": {"schema": 1},
                    "source_binding_sha256": "c" * 64,
                    "external_run_id": "12345",
                },
            })
        self.assertTrue(worker_report["capture_complete"])
        self.assertTrue(worker_report["all_expected_statuses"])
        self.assertTrue(worker_report["passed"])
        self.assertEqual(worker_report["status"], "complete")
        self.assertEqual(executor_stub.shutdown_args, (False, True))

        partial_off = {
            **leg_result,
            "submitted": 416,
            "completed": 416,
            "completed_in_window": 408,
            "successful": 416,
            "error_count": 0,
            "drained_before_deadline": True,
            "status_counts": {"200": 416},
            "error_kinds": {"none": 416},
            "latency_ms": {"count": 416, "p50": 10.0, "p95": 20.0, "p99": 30.0},
            "complete": False,
            "all_expected_statuses": False,
        }
        on_with_different_latency = {
            **leg_result,
            "latency_ms": {"count": 500, "p50": 20.0, "p95": 40.0, "p99": 60.0},
        }
        with (
            patch.object(cpu_pair.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(worker_bytes))),
            patch.dict(os.environ, {"SOURCE_GIT_SHA": "b" * 40}),
            patch.object(cpu_pair, "_warmup", return_value=(8, 8, 8, executor_stub)),
            patch.object(cpu_pair, "_leg", side_effect=[partial_off, on_with_different_latency]) as leg_call,
        ):
            underquota_report = cpu_pair._worker_callback({
                "pair_payload_sha256": cpu_pair.hashlib.sha256(worker_bytes).hexdigest(),
                "binding": {
                    "source_git_sha": "b" * 40,
                    "app_target_sha": "b" * 40,
                    "source_binding": {"schema": 1},
                    "source_binding_sha256": "c" * 64,
                    "external_run_id": "12345",
                },
            })
        self.assertEqual(leg_call.call_count, 2)
        self.assertFalse(underquota_report["capture_complete"])
        self.assertFalse(underquota_report["all_expected_statuses"])
        self.assertFalse(underquota_report["passed"])
        self.assertEqual(underquota_report["status"], "incomplete")
        self.assertEqual(underquota_report["off"]["submitted"], 416)
        self.assertEqual(underquota_report["on"]["completed"], 500)
        self.assertEqual(underquota_report["quality_gate"]["status"], "unmeasured")
        self.assertIsNone(underquota_report["quality_gate"]["request_p95_delta_percent"])
        self.assertEqual(underquota_report["on"]["latency_ms"]["p95"], 40.0)
        underquota_public = cpu_pair._public_report({"result": underquota_report})
        self.assertEqual(underquota_public["result"]["off"]["status_counts"], {"200": 416})
        self.assertEqual(underquota_public["result"]["off"]["error_kinds"], {"none": 416})
        self.assertEqual(underquota_public["result"]["off"]["successful"], 416)
        self.assertEqual(underquota_public["result"]["off"]["error_count"], 0)
        self.assertTrue(underquota_public["result"]["off"]["drained_before_deadline"])
        profile_rows = [
            {
                "service": "api", "expected_targets": 2, "observed_targets": 2,
                "event_count": 2, "total_cpu_us": 1_000, "sample_count": None,
                "timer": "thread_cpu", "observation_unit": "calls",
                "categories": [{"category": "other", "cpu_us": 1_000, "observations": 2}],
            },
            {
                "service": "web", "expected_targets": 1, "observed_targets": 1,
                "event_count": 1, "total_cpu_us": 1_000, "sample_count": 100,
                "timer": "v8_cpu", "observation_unit": "samples",
                "categories": [{"category": "other", "cpu_us": 1_000, "observations": 100}],
            },
        ]
        attribution_report = cpu_pair._public_report({
            "status": "incomplete",
            "result": underquota_report,
            "cpu_profile_attribution": {
                "status": "complete", "reason": "none", "rows": profile_rows,
                "rejections": _profile_rejections(),
            },
        })
        self.assertEqual(attribution_report["status"], "incomplete")
        self.assertFalse(attribution_report["capacity_slo_credit"])
        self.assertFalse(attribution_report["diagnostic_credit"])
        self.assertFalse(attribution_report["result"]["capture_complete"])
        self.assertEqual(attribution_report["cpu_profile_attribution"]["status"], "complete")
        self.assertEqual(len(attribution_report["cpu_profile_attribution"]["rows"]), 2)
        self.assertEqual(
            attribution_report["cpu_profile_attribution"]["rejections"],
            _profile_rejections(),
        )

        timeout_rejections = _profile_rejections("timeout")
        timeout_rejections["service_counts"]["api"]["profile_parser"] = 1
        incomplete_attribution = cpu_pair._public_report({
            "status": "incomplete",
            "cpu_profile_attribution": {
                "status": "incomplete", "reason": "timeout", "rows": [],
                "rejections": timeout_rejections,
            },
        })
        self.assertEqual(
            incomplete_attribution["cpu_profile_attribution"]["reason"], "timeout",
        )
        self.assertEqual(
            incomplete_attribution["cpu_profile_attribution"]["rejections"],
            timeout_rejections,
        )
        self.assertFalse(incomplete_attribution["capacity_slo_credit"])
        self.assertFalse(incomplete_attribution["diagnostic_credit"])
        unknown_reason = cpu_pair._public_report({
            "status": "incomplete",
            "cpu_profile_attribution": {
                "status": "incomplete", "reason": "raw-private-detail", "rows": [],
                "rejections": timeout_rejections,
            },
        })
        self.assertEqual(unknown_reason["cpu_profile_attribution"]["reason"], "other")
        self.assertNotIn("raw-private-detail", json.dumps(unknown_reason))
        malformed_counts = json.loads(json.dumps(timeout_rejections))
        malformed_counts["service_counts"]["api"]["profile_parser"] = 641
        for invalid_rejections in (
            malformed_counts,
            {**timeout_rejections, "untrusted": "private-value"},
        ):
            with self.subTest(invalid_rejections=type(invalid_rejections).__name__):
                with self.assertRaises(cpu_pair.PairError):
                    cpu_pair._public_report({
                        "status": "incomplete",
                        "cpu_profile_attribution": {
                            "status": "incomplete", "reason": "timeout", "rows": [],
                            "rejections": invalid_rejections,
                        },
                    })

        for invalid_off in (
            {**partial_off, "error_kinds": {"TimeoutError": 1, "none": 415}},
            {**partial_off, "status_counts": {"200": 415, "500": 1}},
            {**partial_off, "completed": 415},
            {**partial_off, "successful": 415},
            {**partial_off, "submitted": 0, "completed": 0, "successful": 0,
             "error_kinds": {}, "status_counts": {}, "latency_ms": {"count": 0}},
            {**partial_off, "error_count": 1},
            {**partial_off, "drained_before_deadline": False},
            {**partial_off, "complete": True},
        ):
            self.assertFalse(cpu_pair._clean_underquota_off_can_continue(
                invalid_off, worker_plan, now_ms=worker_plan["on_start_ms"],
            ))
        self.assertFalse(cpu_pair._clean_underquota_off_can_continue(
            partial_off, worker_plan, now_ms=worker_plan["on_start_ms"] + 1,
        ))
        with (
            patch.object(cpu_pair.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(worker_bytes))),
            patch.dict(os.environ, {"SOURCE_GIT_SHA": "b" * 40}),
            patch.object(cpu_pair, "_warmup", return_value=(8, 8, 8, executor_stub)),
            patch.object(cpu_pair, "_leg", side_effect=cpu_pair.PairError("phase drain deadline exceeded")) as leg_call,
        ):
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._worker_callback({
                    "pair_payload_sha256": cpu_pair.hashlib.sha256(worker_bytes).hexdigest(),
                    "binding": {
                        "source_git_sha": "b" * 40,
                        "app_target_sha": "b" * 40,
                        "source_binding": {"schema": 1},
                        "source_binding_sha256": "c" * 64,
                        "external_run_id": "12345",
                    },
                })
        self.assertEqual(leg_call.call_count, 1)

        # The parent validates its early receipt before it launches the
        # namespace child. Bind the accepted receipt to this exact run/source
        # and original SSH-directory inode; wrong bindings fail closed.
        with tempfile.TemporaryDirectory() as temp_dir:
            receipt_dir = Path(temp_dir)
            os.chmod(receipt_dir, 0o700)
            receipt_path = receipt_dir / "ssh-lifecycle.json"
            receipt = {
                "schema": 1,
                "event": "cpu_diagnostic_ssh_lifecycle",
                "source_sha": "b" * 40,
                "run_id": "12345",
                "attempt": "1",
                "config_dir_dev": 27,
                "config_dir_ino": 1234,
                "material_hidden": True,
            }
            cpu_pair._write_report(receipt_path, receipt)
            expected_receipt_binding = {
                "source_sha": "b" * 40,
                "run_id": "12345",
                "attempt": "1",
                "config_dir_dev": 27,
                "config_dir_ino": 1234,
            }
            cpu_pair._validate_ssh_lifecycle_receipt(
                receipt_path, expected=expected_receipt_binding
            )
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._validate_ssh_lifecycle_receipt(
                    receipt_path,
                    expected={**expected_receipt_binding, "attempt": "2"},
                )
            receipt_path.unlink()
            receipt["material_hidden"] = "true"
            cpu_pair._write_report(receipt_path, receipt)
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._validate_ssh_lifecycle_receipt(
                    receipt_path, expected=expected_receipt_binding
                )
            receipt_path.unlink()
            receipt["material_hidden"] = True
            cpu_pair._write_report(receipt_path, receipt)
            hardlink_path = receipt_dir / "receipt-hardlink"
            os.link(receipt_path, hardlink_path)
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._validate_ssh_lifecycle_receipt(
                    receipt_path, expected=expected_receipt_binding
                )
            hardlink_path.unlink()
            receipt_path.unlink()
            target_path = receipt_dir / "receipt-target"
            cpu_pair._write_report(target_path, receipt)
            receipt_path.symlink_to(target_path.name)
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._validate_ssh_lifecycle_receipt(
                    receipt_path, expected=expected_receipt_binding
                )
            receipt_path.unlink()
            target_path.unlink()
            receipt_path.write_bytes(
                b'{"schema":1,"event":"cpu_diagnostic_ssh_lifecycle",'
                b'"source_sha":"' + (b"b" * 40) + b'","run_id":"12345",'
                b'"attempt":"1","config_dir_dev":27,"config_dir_ino":1234,'
                b'"material_hidden":true,"material_hidden":true}\n'
            )
            os.chmod(receipt_path, 0o600)
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._validate_ssh_lifecycle_receipt(
                    receipt_path, expected=expected_receipt_binding
                )

        # A partial unlink fails before any child is launched. The pre-marked
        # hidden state still restores the entire exact secret set.
        with tempfile.TemporaryDirectory() as temp_dir:
            secret_dir = Path(temp_dir) / "ssh"
            secret_dir.mkdir(mode=0o700)
            secrets = {
                "config": bytearray(b"ssh config"),
                "id_ed25519": bytearray(b"private key"),
                "known_hosts": bytearray(b"host key"),
            }
            for name, value in secrets.items():
                (secret_dir / name).write_bytes(value)
                os.chmod(secret_dir / name, 0o600)
            secret_dir_stat = secret_dir.stat()
            lifecycle = {
                "closed": True,
                "directory_dev": secret_dir_stat.st_dev,
                "directory_ino": secret_dir_stat.st_ino,
            }
            hidden_state = {"value": False}

            def partial_remove(*_args: object) -> None:
                (secret_dir / "config").unlink()
                raise cpu_pair.PairError("simulated partial unlink")

            with (
                patch.object(cpu_pair, "_remove_ssh_files", side_effect=partial_remove),
                self.assertRaises(cpu_pair.PairError),
            ):
                cpu_pair._hide_ssh_material(
                    secret_dir, secrets, lifecycle, hidden_state,
                )
            self.assertTrue(hidden_state["value"])
            cpu_pair._restore_hidden_ssh_material(
                secret_dir, secrets, hidden_state, lifecycle
            )
            self.assertFalse(hidden_state["value"])
            for name, expected_bytes in secrets.items():
                restored = secret_dir / name
                self.assertEqual(restored.read_bytes(), bytes(expected_bytes))
                self.assertEqual(restored.stat().st_mode & 0o777, 0o600)

        # The remote plan uses one-shot SSH even if the supplied config is
        # changed later. The actual child is reaped before the lifecycle state
        # permits credential removal.
        with tempfile.TemporaryDirectory() as temp_dir:
            secret_dir = Path(temp_dir) / "external-ssh"
            secret_dir.mkdir(mode=0o700)
            secrets = {
                "config": bytearray(b"ssh config"),
                "id_ed25519": bytearray(b"private key"),
                "known_hosts": bytearray(b"host key"),
            }
            for name, value in secrets.items():
                path = secret_dir / name
                path.write_bytes(value)
                os.chmod(path, 0o600)
            secret_dir_stat = secret_dir.stat()
            lifecycle = {
                "closed": True,
                "mux_off_enforced": False,
                "last_command_returned": False,
                "directory_dev": secret_dir_stat.st_dev,
                "directory_ino": secret_dir_stat.st_ino,
            }
            actual_popen = cpu_pair.subprocess.Popen
            captured: dict[str, object] = {}

            def fake_ssh(command: list[str], **kwargs: object):
                captured["command"] = command
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    "sys.stdout.write('CPU_DIAGNOSTIC_PLAN status=prepared "
                    "targets=3 release_slug=release-123456789012\\n')"
                )
                return actual_popen([cpu_pair.sys.executable, "-c", script], **kwargs)

            with patch.object(cpu_pair.subprocess, "Popen", side_effect=fake_ssh):
                prepared, release_slug, usage = cpu_pair._ssh_plan(
                    SimpleNamespace(), "example.org", "deploy", secret_dir / "config",
                    secret_dir / "id_ed25519", {"operation": "prepare"}, lifecycle,
                )
            self.assertTrue(prepared)
            self.assertEqual(release_slug, "release-123456789012")
            self.assertIsNone(usage)
            self.assertEqual(lifecycle, {
                "closed": True,
                "mux_off_enforced": True,
                "last_command_returned": True,
                "directory_dev": secret_dir_stat.st_dev,
                "directory_ino": secret_dir_stat.st_ino,
                "plan_prepare_status": "prepared",
                "plan_prepare_refusal_class": "none",
                "prepare_transport": {
                    "stage": "complete", "return_code": 0,
                    "stdout_shape": "prepared_marker", "child_state": "reaped",
                },
            })
            command = captured["command"]
            self.assertIsInstance(command, list)
            for option in ("ControlMaster=no", "ControlPersist=no", "ControlPath=none"):
                self.assertIn(option, command)
            cpu_pair._remove_ssh_files(secret_dir, secrets, lifecycle)
            self.assertFalse(secret_dir.exists())

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_dir = Path(temp_dir) / "external-ssh"
            secret_dir.mkdir(mode=0o700)
            config_path = secret_dir / "config"
            key_path = secret_dir / "id_ed25519"
            config_path.write_text("ssh config", encoding="ascii")
            key_path.write_text("private key", encoding="ascii")
            os.chmod(config_path, 0o600)
            os.chmod(key_path, 0o600)
            lifecycle = {"closed": True}
            real_popen = cpu_pair.subprocess.Popen

            def refusal_ssh(_command: list[str], **kwargs: object):
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    "sys.stdout.write('CPU_DIAGNOSTIC_PLAN status=refused class=PlanError\\n'); "
                    "sys.exit(2)"
                )
                return real_popen([cpu_pair.sys.executable, "-c", script], **kwargs)

            with patch.object(cpu_pair.subprocess, "Popen", side_effect=refusal_ssh):
                prepared, release_slug, usage = cpu_pair._ssh_plan(
                    SimpleNamespace(), "example.org", "deploy", config_path,
                    key_path, {"operation": "prepare"}, lifecycle,
                )
            self.assertFalse(prepared)
            self.assertIsNone(release_slug)
            self.assertIsNone(usage)
            self.assertEqual(lifecycle["plan_prepare_status"], "refused")
            self.assertEqual(lifecycle["plan_prepare_refusal_class"], "PlanError")

        with tempfile.TemporaryDirectory() as temp_dir:
            secret_dir = Path(temp_dir) / "external-ssh"
            secret_dir.mkdir(mode=0o700)
            config_path = secret_dir / "config"
            key_path = secret_dir / "id_ed25519"
            config_path.write_text("ssh config", encoding="ascii")
            key_path.write_text("private key", encoding="ascii")
            os.chmod(config_path, 0o600)
            os.chmod(key_path, 0o600)
            lifecycle = {"closed": True}
            real_popen = cpu_pair.subprocess.Popen

            def false_success_ssh(_command: list[str], **kwargs: object):
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    "sys.stdout.write('CPU_DIAGNOSTIC_PLAN status=refused class=PlanError\\n')"
                )
                return real_popen([cpu_pair.sys.executable, "-c", script], **kwargs)

            with patch.object(cpu_pair.subprocess, "Popen", side_effect=false_success_ssh):
                prepared, _release_slug, _usage = cpu_pair._ssh_plan(
                    SimpleNamespace(), "example.org", "deploy", config_path,
                    key_path, {"operation": "prepare"}, lifecycle,
                )
            self.assertFalse(prepared)
            self.assertEqual(lifecycle["plan_prepare_status"], "bad_protocol")

        # If child death is not yet proven, cleanup refuses to unlink secrets.
        with tempfile.TemporaryDirectory() as temp_dir:
            secret_dir = Path(temp_dir) / "external-ssh"
            secret_dir.mkdir(mode=0o700)
            secrets = {
                "config": bytearray(b"ssh config"),
                "id_ed25519": bytearray(b"private key"),
                "known_hosts": bytearray(b"host key"),
            }
            for name, value in secrets.items():
                path = secret_dir / name
                path.write_bytes(value)
                os.chmod(path, 0o600)
            secret_dir_stat = secret_dir.stat()
            lifecycle = {
                "closed": False,
                "directory_dev": secret_dir_stat.st_dev,
                "directory_ino": secret_dir_stat.st_ino,
            }
            process = cpu_pair.subprocess.Popen(
                [cpu_pair.sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=cpu_pair.subprocess.DEVNULL,
                stdout=cpu_pair.subprocess.DEVNULL,
                stderr=cpu_pair.subprocess.DEVNULL,
                start_new_session=True,
            )
            with self.assertRaises(cpu_pair.PairError):
                cpu_pair._remove_ssh_files(secret_dir, secrets, lifecycle)
            self.assertTrue((secret_dir / "id_ed25519").exists())
            cpu_pair._terminate_worker(process)
            lifecycle["closed"] = True
            self.assertIsNotNone(process.poll())
            cpu_pair._remove_ssh_files(secret_dir, secrets, lifecycle)
            self.assertFalse(secret_dir.exists())

    def test_pair_actor_payload_requires_eight_isolated_credentials_on_one_workspace(self) -> None:
        payload = {
            "schema": 1,
            "workload": cpu_pair.WORKLOAD,
            "origin": external_load.EXPECTED_ORIGIN,
            "session_cookie_name": "session",
            "csrf_cookie_name": "csrf",
            "actors": [
                {
                    "tournament_slug": "same-workspace",
                    "session_token": f"s{index:031d}",
                    "csrf_token": f"c{index:042d}.{'a' * 64}",
                }
                for index in range(8)
            ],
        }
        actors = cpu_pair._validate_actor_payload(payload)
        self.assertEqual(len(actors), 8)
        self.assertEqual({actor.tournament_slug for actor in actors}, {"same-workspace"})
        duplicated = {**payload, "actors": [*payload["actors"][:-1], payload["actors"][0]]}
        with self.assertRaises(cpu_pair.PairError):
            cpu_pair._validate_actor_payload(duplicated)

    def test_pair_actor_payload_accepts_only_issued_csrf_token_shape(self) -> None:
        payload = {
            "schema": 1,
            "workload": cpu_pair.WORKLOAD,
            "origin": external_load.EXPECTED_ORIGIN,
            "session_cookie_name": "session",
            "csrf_cookie_name": "csrf",
            "actors": [
                {
                    "tournament_slug": "same-workspace",
                    "session_token": f"s{index:031d}",
                    "csrf_token": f"c{index:042d}.{'b' * 64}",
                }
                for index in range(8)
            ],
        }
        self.assertEqual(len(cpu_pair._validate_actor_payload(payload)), 8)

        malformed_tokens = (
            "c" * 43,
            f"{'c' * 42}.{'b' * 64}",
            f"{'c' * 43}.{'B' * 64}",
            f"{'c' * 43}.{'b' * 63}g",
        )
        for token in malformed_tokens:
            with self.subTest(token_shape=len(token)):
                candidate = {
                    **payload,
                    "actors": [
                        *payload["actors"][:-1],
                        {**payload["actors"][-1], "csrf_token": token},
                    ],
                }
                with self.assertRaises(cpu_pair.PairError):
                    cpu_pair._validate_actor_payload(candidate)

    def test_controller_accepts_fixed_45_second_pair_and_rejects_bad_timing(self) -> None:
        approved = Namespace(
            off_start_ms=51_000,
            off_end_ms=71_000,
            on_start_ms=76_000,
            on_end_ms=96_000,
            workload=diagnostic_plan_tool.WORKLOAD,
        )
        _validate_windows(approved, now_ms=1_000)
        lead_min = Namespace(
            off_start_ms=46_000,
            off_end_ms=66_000,
            on_start_ms=71_000,
            on_end_ms=91_000,
            workload=diagnostic_plan_tool.WORKLOAD,
        )
        _validate_windows(lead_min, now_ms=1_000)
        lead_max = Namespace(
            off_start_ms=61_000,
            off_end_ms=81_000,
            on_start_ms=86_000,
            on_end_ms=106_000,
            workload=diagnostic_plan_tool.WORKLOAD,
        )
        _validate_windows(lead_max, now_ms=1_000)
        with self.assertRaises(PlanError):
            _validate_windows(
                Namespace(**{**vars(approved), "on_end_ms": 112_000}), now_ms=1_000
            )
        with self.assertRaises(PlanError):
            _validate_windows(approved, now_ms=7_000)
        with self.assertRaises(PlanError):
            _validate_windows(
                Namespace(**{**vars(approved), "on_start_ms": 75_000}), now_ms=1_000
            )
        with self.assertRaises(PlanError):
            _validate_windows(
                Namespace(**{**vars(approved), "off_start_ms": 46_000}), now_ms=1_000
            )
        too_far = Namespace(**{**vars(approved), "off_start_ms": 62_000,
                                "off_end_ms": 82_000, "on_start_ms": 87_000,
                                "on_end_ms": 107_000})
        with self.assertRaises(PlanError):
            _validate_windows(too_far, now_ms=1_000)

    def test_controller_reads_private_values_only_from_closed_canonical_stdin(self) -> None:
        request = {
            "schema": 1,
            "run_id": "a" * 32,
            "source_sha": "b" * 40,
            "workload": "authenticated_workspace_read_pair_v1",
            "off_start_ms": 20_000,
            "off_end_ms": 40_000,
            "on_start_ms": 45_000,
            "on_end_ms": 65_000,
        }
        raw = json.dumps(request, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        parsed = _read_request("prepare-stdin", io.BytesIO(raw))
        self.assertEqual(parsed.command, "prepare")
        self.assertEqual(parsed.run_id, request["run_id"])
        for malformed in (
            b'{"schema":1,"schema":1}\n',
            raw[:-1],
            raw.replace(b'"schema":1', b'"schema":true'),
            raw[:-2] + b',"extra":true}\n',
            _canonical_payload({**request, "release_slug": "caller-supplied"}),
        ):
            with self.subTest(malformed=malformed[:32]), self.assertRaises(PlanError):
                _read_request("prepare-stdin", io.BytesIO(malformed))
        with self.assertRaises(PlanError):
            _read_request("cleanup-stdin", io.BytesIO(raw))

        eligible_id = next(
            f"{candidate:032x}" for candidate in range(1, 10_000)
            if diagnostic_plan_tool.is_ssr_response_id_eligible("a" * 32, f"{candidate:032x}")
        )
        cleanup = {
            "schema": 1, "run_id": "a" * 32,
            "client_request_ids": [eligible_id],
            "client_cohort_counts": {
                "submitted_html_count": 1, "valid_response_id_count": 1,
                "missing_response_id_count": 0, "duplicate_response_id_count": 0,
                "malformed_response_id_count": 0, "eligible_response_id_count": 1,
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
        parsed_cleanup = _read_request(
            "cleanup-stdin", io.BytesIO(_canonical_payload(cleanup)),
        )
        self.assertEqual(parsed_cleanup.client_request_ids, [eligible_id])
        self.assertEqual(parsed_cleanup.client_failure_targets, cleanup["client_failure_targets"])
        for invalid_targets in (
            {**cleanup["client_failure_targets"], "records": cleanup["client_failure_targets"]["records"] * 9},
            {**cleanup["client_failure_targets"], "unexpected": True},
            {**cleanup["client_failure_targets"], "records": [{
                **cleanup["client_failure_targets"]["records"][0], "raw_url": "https://secret.invalid",
            }]},
        ):
            malformed = {**cleanup, "client_failure_targets": invalid_targets}
            with self.subTest(invalid_targets=invalid_targets), self.assertRaises(PlanError):
                _read_request("cleanup-stdin", io.BytesIO(_canonical_payload(malformed)))

    def test_profile_rejection_taxonomy_reports_bounded_predicate_counts(self) -> None:
        self.assertEqual(
            set(diagnostic_plan_tool.PROFILE_REJECTION_CODES), cpu_pair.PROFILE_REJECTION_CODES,
        )
        self.assertEqual(
            set(diagnostic_plan_tool.PROFILE_REJECTION_CODES),
            remote_dispatch.CPU_PROFILE_REJECTION_CODES,
        )
        self.assertEqual(
            set(diagnostic_plan_tool.PROFILE_REJECTION_CODES),
            capacity_diagnostic.PROFILE_REJECTION_CODES,
        )
        self.assertEqual(
            diagnostic_plan_tool.PROFILE_CAPTURE_REASONS,
            cpu_pair.PROFILE_CAPTURE_REASONS,
        )
        self.assertEqual(
            diagnostic_plan_tool.PROFILE_CAPTURE_REASONS,
            remote_dispatch.CPU_PROFILE_CAPTURE_REASONS,
        )
        targets = {
            "api": [
                {"service": "api", "pid": 101, "start_ticks": 11, "invocation_id": "c" * 32},
                {"service": "api", "pid": 102, "start_ticks": 12, "invocation_id": "c" * 32},
            ],
            "web": [
                {"service": "web", "pid": 201, "start_ticks": 21, "invocation_id": "d" * 32},
            ],
        }
        plans = {
            service: {
                **_diagnostic_payload(service=service),
                "targets": service_targets,
            }
            for service, service_targets in targets.items()
        }
        plans["api"].update({"workload": diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
                             "off_start_ms": 1_000, "off_end_ms": 21_000,
                             "on_start_ms": 26_000, "on_end_ms": 46_000})
        plans["web"].update({"workload": diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
                             "off_start_ms": 1_000, "off_end_ms": 21_000,
                             "on_start_ms": 26_000, "on_end_ms": 46_000})
        base_rows: list[dict[str, str]] = []
        for service, service_targets in targets.items():
            for target in service_targets:
                message = (
                    "cpu_diagnostic_complete service=api run_id=" + "a" * 32
                    + " timer=thread_cpu start_lag_ms=0 elapsed_ms=20000 total_self_cpu_us=100 "
                    + "functions=other:100:1 top_self= top_cumulative="
                    if service == "api" else
                    "cpu_diagnostic_complete service=web run_id=" + "a" * 32
                    + " timer=v8_cpu start_lag_ms=0 elapsed_ms=20000 sample_interval_us=10000 "
                    + "sample_count=1 sample_classes=idle:0,gc:0,program:0,unmapped_busy:1,"
                    + "known_category:0,unclassified:0 categories=other:100:1 top_samples="
                )
                base_rows.append({
                    "MESSAGE": message, "_PID": str(target["pid"]),
                    "_SYSTEMD_UNIT": f"deadlock-{service}.service",
                    "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                    "_SYSTEMD_CGROUP": f"/system.slice/deadlock-{service}.service",
                    "__REALTIME_TIMESTAMP": "26000000",
                })
        service_rows = {service: [dict(item) for item in values]
                        for service, values in targets.items()}
        ticks = {101: 11, 102: 12, 201: 21}

        def collect(
            rows: list[dict[str, str]], *, capture_reason: str = "complete",
            start_ticks: dict[int, int] | None = None,
            parser_side_effect: BaseException | None = None,
            release_side_effect: BaseException | None = None,
            systemd_side_effect: BaseException | None = None,
        ) -> dict[str, Any]:
            def systemd_unit(service: str, *, timeout_seconds: int = 3) -> dict[str, str]:
                self.assertEqual(timeout_seconds, 3)
                return {
                    "ActiveState": "active",
                    "InvocationID": str(targets[service][0]["invocation_id"]),
                    "MainPID": "100",
                    "ControlGroup": f"/system.slice/deadlock-{service}.service",
                }

            patches = [
                patch.object(
                    diagnostic_plan_tool, "_release_identity",
                    side_effect=release_side_effect,
                    return_value=("b" * 40, "release-bbbbbbbbbbbb")
                    if release_side_effect is None else None,
                ),
                patch.object(
                    diagnostic_plan_tool, "_systemd_unit",
                    side_effect=systemd_side_effect or systemd_unit,
                ),
                patch.object(diagnostic_plan_tool, "_service_targets",
                             side_effect=lambda service, _unit: service_rows[service]),
                patch.object(diagnostic_plan_tool, "_process_start_ticks",
                             side_effect=(start_ticks or ticks).get),
                patch.object(diagnostic_plan_tool, "_journal_rows",
                             return_value=(capture_reason, rows)),
            ]
            if parser_side_effect is not None:
                patches.append(patch.object(
                    diagnostic_plan_tool, "_parse_profile_categories_diagnostic",
                    side_effect=parser_side_effect,
                ))
            with ExitStack() as stack:
                for active_patch in patches:
                    stack.enter_context(active_patch)
                return diagnostic_plan_tool._usage_summary(plans)

        def mutate(index: int, old: str, new: str) -> list[dict[str, str]]:
            rows = json.loads(json.dumps(base_rows))
            rows[index]["MESSAGE"] = rows[index]["MESSAGE"].replace(old, new)
            return rows

        cases = (
            ("malformed", mutate(0, "elapsed_ms=20000", "elapsed_ms=bad"), "api", "malformed_record"),
            ("pid", [{**row} for row in base_rows], "api", "identity_pid"),
            ("invocation", [{**row} for row in base_rows], "api", "identity_invocation"),
            ("unit", [{**row} for row in base_rows], "api", "identity_unit"),
            ("cgroup", [{**row} for row in base_rows], "api", "identity_cgroup"),
            ("timestamp", [{**row} for row in base_rows], "api", "journal_timestamp"),
            ("journal-window", [{**row} for row in base_rows], "api", "journal_window"),
            ("start", mutate(0, "start_lag_ms=0", "start_lag_ms=251"), "api", "profile_start_lag"),
            ("elapsed", mutate(0, "elapsed_ms=20000", "elapsed_ms=19000"), "api", "profile_elapsed"),
            ("end", mutate(0, "start_lag_ms=0 elapsed_ms=20000",
                           "start_lag_ms=250 elapsed_ms=20500"), "api", "profile_end_lag"),
            ("numeric", mutate(0, "total_self_cpu_us=100", "total_self_cpu_us=60000001"), "api", "profile_numeric"),
            ("category", mutate(0, "functions=other:100:1", "functions=raw_name:100:1"), "api", "profile_category"),
            ("function-id", mutate(0, "top_self= top_cumulative=", "top_self=raw_frame:1:1:1 top_cumulative="), "api", "profile_function_detail"),
            ("sample-cap", mutate(2, "sample_count=1", "sample_count=2401"), "web", "profile_numeric"),
            ("sample-class-conservation", mutate(2, "unmapped_busy:1", "unmapped_busy:0"), "web", "profile_numeric"),
            ("aggregate", mutate(0, "total_self_cpu_us=100", "total_self_cpu_us=101"), "api", "profile_aggregate"),
        )
        for label, rows, service, code in cases:
            if label == "pid":
                rows[0]["_PID"] = "999"
            elif label == "invocation":
                rows[0]["_SYSTEMD_INVOCATION_ID"] = "e" * 32
            elif label == "unit":
                rows[0]["_SYSTEMD_UNIT"] = "wrong.service"
            elif label == "cgroup":
                rows[0]["_SYSTEMD_CGROUP"] = "/system.slice/wrong.service"
            elif label == "timestamp":
                rows[0]["__REALTIME_TIMESTAMP"] = "invalid"
            elif label == "journal-window":
                rows[0]["__REALTIME_TIMESTAMP"] = "0"
            with self.subTest(rejection=label):
                summary = collect(rows)
                self.assertEqual(summary["profile_status"], "incomplete")
                self.assertGreater(
                    summary["profile_rejections"]["service_counts"][service][code], 0,
                )
                self.assertNotIn("MESSAGE", json.dumps(summary))
                self.assertNotIn("_PID", json.dumps(summary))

        conflicting_malformed = json.loads(json.dumps(base_rows))
        conflicting_malformed[0]["MESSAGE"] = conflicting_malformed[0]["MESSAGE"].replace(
            "elapsed_ms=20000", "elapsed_ms=bad",
        )
        conflicting_malformed[0]["_SYSTEMD_UNIT"] = "deadlock-web.service"
        conflicting_malformed_summary = collect(conflicting_malformed)
        self.assertEqual(
            conflicting_malformed_summary["profile_rejections"]["service_counts"]["unattributed"]["malformed_record"],
            1,
        )
        self.assertEqual(
            conflicting_malformed_summary["profile_rejections"]["service_counts"]["api"]["malformed_record"],
            0,
        )

        old_workloads = {service: plan["workload"] for service, plan in plans.items()}
        try:
            for plan in plans.values():
                plan["workload"] = diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD
            unexpected_profiles = collect(base_rows)
        finally:
            for service, old_workload in old_workloads.items():
                plans[service]["workload"] = old_workload
        self.assertEqual(unexpected_profiles["profile_status"], "incomplete")
        self.assertEqual(unexpected_profiles["profile_reason"], "invalid_profile")
        self.assertEqual(
            unexpected_profiles["profile_rejections"]["service_counts"]["api"]["unexpected"], 2,
        )
        self.assertEqual(
            unexpected_profiles["profile_rejections"]["service_counts"]["web"]["unexpected"], 1,
        )
        self.assertIsNotNone(
            cpu_pair._validate_profile_rejections(unexpected_profiles["profile_rejections"]),
        )
        self.assertTrue(remote_dispatch._valid_cpu_profile_rejections(
            unexpected_profiles["profile_rejections"], profile_status="incomplete",
        ))

        mismatched_ticks = collect(base_rows, start_ticks={101: 999, 102: 12, 201: 21})
        self.assertEqual(mismatched_ticks["profile_rejections"]["service_counts"]["api"]["identity_start_ticks"], 1)
        release_failure = collect(base_rows, release_side_effect=PlanError("private release failure"))
        self.assertEqual(
            release_failure["profile_rejections"]["service_counts"]["unattributed"]["release_identity"],
            1,
        )
        api_run_id = plans["api"]["run_id"]
        plans["api"]["run_id"] = "f" * 32
        try:
            plan_identity_failure = collect(base_rows)
        finally:
            plans["api"]["run_id"] = api_run_id
        self.assertEqual(
            plan_identity_failure["profile_rejections"]["service_counts"]["web"]["plan_identity"],
            1,
        )
        api_targets = plans["api"]["targets"]
        plans["api"]["targets"] = api_targets[:-1]
        try:
            plan_targets_failure = collect(base_rows)
        finally:
            plans["api"]["targets"] = api_targets
        self.assertEqual(
            plan_targets_failure["profile_rejections"]["service_counts"]["api"]["plan_targets"],
            1,
        )
        systemd_failure = collect(base_rows, systemd_side_effect=PlanError("private unit failure"))
        self.assertEqual(
            systemd_failure["profile_rejections"]["service_counts"]["api"]["systemd_identity"],
            1,
        )
        parser_failure = collect(base_rows, parser_side_effect=RuntimeError("private parser detail"))
        self.assertGreater(
            parser_failure["profile_rejections"]["service_counts"]["api"]["profile_parser"], 0,
        )
        self.assertNotIn("private parser detail", json.dumps(parser_failure))
        missing = collect(base_rows[1:])
        self.assertEqual(missing["profile_rejections"]["service_counts"]["api"]["missing"], 1)
        duplicate = collect([*base_rows, base_rows[0]])
        self.assertEqual(duplicate["profile_rejections"]["service_counts"]["api"]["duplicate"], 1)
        capture_failed = collect(base_rows, capture_reason="timeout")
        self.assertEqual(capture_failed["profile_rejections"]["capture_reason"], "timeout")
        self.assertEqual(
            capture_failed["profile_rejections"]["service_counts"]["unattributed"]["malformed_record"],
            0,
        )

        complete = collect(base_rows)
        self.assertEqual(complete["profile_status"], "complete")
        self.assertTrue(all(
            count == 0
            for counters in complete["profile_rejections"]["service_counts"].values()
            for count in counters.values()
        ))
        self.assertIsNotNone(cpu_pair._validate_profile_rejections(complete["profile_rejections"]))
        self.assertTrue(remote_dispatch._valid_cpu_profile_rejections(
            complete["profile_rejections"], profile_status="complete",
        ))
        aggregate_rejection = collect(
            mutate(0, "total_self_cpu_us=100", "total_self_cpu_us=101"),
        )
        aggregate_rejection.update({"status": "expired_plans_removed", "service_count": 2})
        self.assertEqual(aggregate_rejection["profile_status"], "incomplete")
        self.assertEqual(aggregate_rejection["profile_reason"], "invalid_profile")
        validated_summary = cpu_pair._validate_usage_summary(
            aggregate_rejection,
            expected_workload=diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
        )
        self.assertIsNotNone(validated_summary)
        projected_telemetry = capacity_diagnostic._project_server_telemetry(
            aggregate_rejection,
            include_request_correlation=True,
            include_cpu_profile=True,
            expected_workload=diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
        )
        self.assertEqual(
            projected_telemetry["profile_rejections"]["service_counts"]["api"]["profile_aggregate"],
            1,
        )
        self.assertEqual(projected_telemetry["profile_status"], "incomplete")
        fallback_telemetry = capacity_diagnostic._project_server_telemetry(
            {}, include_cpu_profile=True,
            expected_workload=diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
        )
        self.assertEqual(
            fallback_telemetry["profile_rejections"]["capture_reason"], "summary_validation",
        )
        self.assertEqual(
            fallback_telemetry["profile_rejections"]["service_counts"]["unattributed"]
            ["summary_validation"],
            1,
        )
        rejected_projection = {
            "profile_status": "incomplete", "profile_reason": "invalid_profile",
            "profile_rows": complete["profile_rows"],
            "profile_rejections": json.loads(json.dumps(complete["profile_rejections"])),
        }
        rejected_projection["profile_rejections"]["service_counts"]["api"]["profile_aggregate"] = 1
        self.assertIsNotNone(cpu_pair._validate_profile_projection(
            rejected_projection, expected_workload=diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
        ))
        self.assertTrue(remote_dispatch._valid_cpu_profile_rejections(
            rejected_projection["profile_rejections"], profile_status="incomplete",
        ))
        invalid_complete = json.loads(json.dumps(complete["profile_rejections"]))
        invalid_complete["service_counts"]["api"]["profile_aggregate"] = 1
        self.assertFalse(remote_dispatch._valid_cpu_profile_rejections(
            invalid_complete, profile_status="complete",
        ))
        self.assertIsNone(cpu_pair._validate_profile_projection({
            "profile_status": "complete", "profile_reason": "none",
            "profile_rows": complete["profile_rows"],
            "profile_rejections": invalid_complete,
        }, expected_workload=diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD))
        invalid_bound = json.loads(json.dumps(complete["profile_rejections"]))
        invalid_bound["service_counts"]["api"]["profile_aggregate"] = 641
        self.assertIsNone(cpu_pair._validate_profile_rejections(invalid_bound))
        invalid_type = json.loads(json.dumps(complete["profile_rejections"]))
        invalid_type["service_counts"]["api"]["profile_aggregate"] = True
        self.assertIsNone(cpu_pair._validate_profile_rejections(invalid_type))
        unknown = json.loads(json.dumps(complete["profile_rejections"]))
        unknown["service_counts"]["api"]["private_reason"] = 1
        self.assertIsNone(cpu_pair._validate_profile_rejections(unknown))

    def test_html_ssr_memory_watch_binding_is_a_separate_closed_workload(self) -> None:
        for workload in (
            diagnostic_plan_tool.CAPACITY_WORKLOAD,
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
        ):
            payload = {
                "schema": 1, "run_id": "a" * 32, "source_sha": "b" * 40,
                "workload": workload,
            }
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            parsed = _read_request("memory-watch-stdin", io.BytesIO(raw))
            self.assertEqual(parsed.workload, workload)
        invalid = {
            "schema": 1, "run_id": "a" * 32, "source_sha": "b" * 40,
            "workload": "authenticated_workspace_read_pair_v1",
        }
        with self.assertRaises(PlanError):
            _read_request(
                "memory-watch-stdin",
                io.BytesIO(json.dumps(invalid, sort_keys=True, separators=(",", ":")).encode() + b"\n"),
            )

        targets = {
            "api": [
                {"service": "api", "pid": 101, "start_ticks": 11, "invocation_id": "c" * 32},
                {"service": "api", "pid": 102, "start_ticks": 12, "invocation_id": "c" * 32},
            ],
            "web": [
                {"service": "web", "pid": 201, "start_ticks": 21, "invocation_id": "d" * 32},
            ],
        }
        plans = {
            service: {**_diagnostic_payload(service=service), "targets": service_targets}
            for service, service_targets in targets.items()
        }
        api_journal_command = diagnostic_plan_tool._journal_command(plans["api"], "api")
        web_journal_command = diagnostic_plan_tool._journal_command(plans["web"], "web")
        self.assertIn("--unit=deadlock-api.service", api_journal_command)
        self.assertIn("--unit=deadlock-web.service", web_journal_command)
        self.assertIn("_SYSTEMD_INVOCATION_ID=" + "c" * 32, api_journal_command)
        self.assertIn("_SYSTEMD_INVOCATION_ID=" + "d" * 32, web_journal_command)
        self.assertIn("--grep=cpu_diagnostic_", api_journal_command)
        self.assertIn("--grep=cpu_diagnostic_", web_journal_command)
        journal_rows: list[dict[str, str]] = []
        for service, service_targets in targets.items():
            unit = f"deadlock-{service}.service"
            cgroup = f"/system.slice/{unit}"
            for target in service_targets:
                for phase in ("off", "on"):
                    cpu_ns = 4_000_000_000 if phase == "off" else 4_500_000_000
                    message = (
                        "cpu_diagnostic_usage "
                        f"service={service} run_id={'a' * 32} phase={phase} "
                        f"window_ms=20000 cpu_ns={cpu_ns} cpu_capacity_cpus=2.000000 "
                        "start_lag_ms=10 end_lag_ms=5 timing_complete=true"
                    )
                    journal_rows.append({
                        "MESSAGE": (
                            json.dumps({"message": message}, separators=(",", ":"))
                            if service == "api" else message
                        ),
                        "_PID": str(target["pid"]),
                        "_SYSTEMD_UNIT": unit,
                        "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                        "_SYSTEMD_CGROUP": cgroup,
                        "__REALTIME_TIMESTAMP": "1000000",
                    })
                if service == "api":
                    profile_message = (
                        "cpu_diagnostic_complete service=api "
                        f"run_id={'a' * 32} timer=thread_cpu start_lag_ms=0 elapsed_ms=20000 "
                        "total_self_cpu_us=150 functions="
                        "orm_result:50:1,repo.get_auth_bootstrap:25:1,"
                        "repo.build_auth_bootstrap:25:1,repo.get_current_user:50:1 "
                        "top_self=api.orm.session_execute:20:5:2,api.serialization.pydantic_dump:10:4:1 "
                        "top_cumulative=api.orm.session_execute:60:5:2,api.serialization.pydantic_dump:20:4:1"
                    )
                    journal_rows.append({
                        "MESSAGE": json.dumps(
                            {"message": profile_message}, separators=(",", ":")
                        ),
                        "_PID": str(target["pid"]),
                        "_SYSTEMD_UNIT": unit,
                        "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                        "_SYSTEMD_CGROUP": cgroup,
                        "__REALTIME_TIMESTAMP": "26000000",
                    })
                else:
                    profile_message = (
                        "cpu_diagnostic_complete service=web "
                        f"run_id={'a' * 32} timer=v8_cpu start_lag_ms=0 elapsed_ms=20000 "
                        "sample_interval_us=10000 "
                        "sample_count=5 sample_classes=idle:0,gc:0,program:0,unmapped_busy:0,"
                        "known_category:5,unclassified:0 "
                        "categories=repo.workspace_page:100:3,web_framework:200:2 "
                        "top_samples=web.workspace.page_render:3,web.react.render_stream:1"
                    )
                    journal_rows.append({
                        "MESSAGE": profile_message,
                        "_PID": str(target["pid"]),
                        "_SYSTEMD_UNIT": unit,
                        "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                        "_SYSTEMD_CGROUP": cgroup,
                        "__REALTIME_TIMESTAMP": "26000000",
                    })
                    for phase, timestamp in (("off", "21000000"), ("on", "46000000")):
                        memory_fields = {
                            "service": "web", "run_id": "a" * 32, "phase": phase,
                            "sample_count": "5", "status": "complete",
                            "cgroup_sample_count": "0",
                            "gc_duration_ms": "1.250", "gc_status": "complete", "gc_overflow": "false",
                        }
                        for prefix in ("rss", "heap_total", "heap_used", "heap_limit", "external", "array_buffers"):
                            for suffix in ("min", "max", "mean"):
                                memory_fields[f"{prefix}_{suffix}_bytes"] = "100"
                        for field in (
                            "cgroup_memory_current_start_bytes", "cgroup_memory_current_end_bytes",
                            "cgroup_memory_current_sampled_max_bytes", "cgroup_memory_peak_start_bytes",
                            "cgroup_memory_peak_end_bytes", "cgroup_memory_peak_sampled_max_bytes",
                            "memory_events_low_sampled_delta", "memory_events_high_sampled_delta",
                            "memory_events_max_sampled_delta", "memory_events_oom_sampled_delta",
                            "memory_events_oom_kill_sampled_delta", "memory_events_oom_group_kill_sampled_delta",
                        ):
                            memory_fields[field] = "unknown"
                        memory_fields.update({
                            "sampled_window_start_elapsed_ms": "0",
                            "sampled_window_end_elapsed_ms": "16000",
                            "sampled_window_duration_ms": "16000",
                            "cgroup_memory_status": "unavailable",
                            "cgroup_memory_reason": "hierarchy_unavailable",
                        })
                        for field in ("gc_count", "gc_major_count", "gc_minor_count", "gc_incremental_count", "gc_weakcb_count", "gc_other_count"):
                            memory_fields[field] = "0"
                        memory_message = "cpu_diagnostic_memory " + " ".join(
                            f"{key}={value}" for key, value in memory_fields.items()
                        )
                        journal_rows.append({
                            "MESSAGE": memory_message,
                            "_PID": str(target["pid"]),
                            "_SYSTEMD_UNIT": unit,
                            "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                            "_SYSTEMD_CGROUP": cgroup,
                            "__REALTIME_TIMESTAMP": timestamp,
                        })

        service_rows = {
            service: [{**target} for target in service_targets]
            for service, service_targets in targets.items()
        }

        def systemd_unit(service: str, *, timeout_seconds: int = 3) -> dict[str, str]:
            self.assertEqual(timeout_seconds, 3)
            return {
                "ActiveState": "active",
                "InvocationID": str(targets[service][0]["invocation_id"]),
                "MainPID": "100",
                "ControlGroup": f"/system.slice/deadlock-{service}.service",
            }

        with (
            patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
            patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
            patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
            patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
            patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", journal_rows)),
        ):
            summary = diagnostic_plan_tool._usage_summary(plans)
        self.assertEqual(summary["usage_status"], "complete", summary)
        self.assertEqual(summary["usage_reason"], "none")
        rows = summary["usage_rows"]
        self.assertEqual([(row["service"], row["phase"]) for row in rows], [
            ("api", "off"), ("api", "on"), ("web", "off"), ("web", "on"),
        ])
        self.assertEqual(rows[0]["cpu_ns"], 8_000_000_000)
        self.assertEqual(summary["profile_status"], "complete")
        self.assertEqual(summary["profile_reason"], "none")
        api_profile, web_profile = summary["profile_rows"]
        self.assertEqual(api_profile["timer"], "thread_cpu")
        self.assertEqual(api_profile["observation_unit"], "calls")
        self.assertIsNone(api_profile["sample_count"])
        self.assertEqual(api_profile["total_cpu_us"], 300)
        self.assertEqual(api_profile["function_details"]["mapped_self_cpu_us"], 60)
        self.assertEqual(api_profile["function_details"]["top_self"][0], {
            "function_id": "api.orm.session_execute", "cpu_us": 40,
            "calls": 10, "primitive_calls": 4,
        })
        self.assertEqual(api_profile["function_details"]["top_cumulative"][0]["cpu_us"], 120)
        self.assertNotIn("session.py", repr(api_profile["function_details"]))
        self.assertEqual(web_profile["function_details"]["mapped_sample_count"], 4)
        self.assertEqual(web_profile["sample_class_counts"], {
            "idle": 0, "garbage_collector": 0, "program": 0,
            "unmapped_busy": 0, "known_category": 5, "unclassified": 0,
        })
        self.assertIsNone(diagnostic_plan_tool._parse_web_sample_classes(
            "idle:0,gc:0,program:0,unmapped_busy:0,known_category:4,unclassified:0",
            sample_count=5,
        ))
        self.assertEqual(web_profile["function_details"]["top_samples"][0], {
            "function_id": "web.workspace.page_render", "samples": 3,
        })
        self.assertEqual(
            [row["category"] for row in api_profile["categories"]],
            [
                "orm_result", "repo.build_auth_bootstrap",
                "repo.get_auth_bootstrap", "repo.get_current_user",
            ],
        )
        producer_categories = (
            diagnostic_plan_tool.API_PROFILE_CATEGORIES
            | diagnostic_plan_tool.WEB_PROFILE_CATEGORIES
        )
        self.assertTrue(producer_categories.issubset(remote_dispatch.CPU_PROFILE_CATEGORIES))
        self.assertTrue(producer_categories.issubset(cpu_pair.PROFILE_CATEGORIES))
        self.assertEqual(
            diagnostic_plan_tool.API_PROFILE_FUNCTION_IDS | diagnostic_plan_tool.WEB_PROFILE_FUNCTION_IDS,
            cpu_pair.PROFILE_FUNCTION_IDS,
        )
        self.assertEqual(
            diagnostic_plan_tool.API_PROFILE_FUNCTION_IDS | diagnostic_plan_tool.WEB_PROFILE_FUNCTION_IDS,
            remote_dispatch.CPU_PROFILE_FUNCTION_IDS,
        )
        self.assertNotIn("raw_function_name", remote_dispatch.CPU_PROFILE_CATEGORIES)
        self.assertEqual(web_profile["timer"], "v8_cpu")
        self.assertEqual(web_profile["sample_count"], 5)
        self.assertEqual(web_profile["total_cpu_us"], 300)
        self.assertEqual(
            [row["category"] for row in web_profile["categories"]],
            ["repo.workspace_page", "web_framework"],
        )
        self.assertEqual(summary["memory_status"], "complete", summary)
        self.assertEqual(summary["cgroup_memory_status"], "unknown")
        self.assertEqual([row["phase"] for row in summary["memory_rows"]], ["off", "on"])
        self.assertEqual(summary["memory_rows"][0]["cgroup_memory_status"], "unknown")
        serialized = json.dumps(summary, sort_keys=True)
        self.assertNotIn('"pid"', serialized)
        self.assertNotIn('"start_ticks"', serialized)

        # Exercise the fixed remote projection and the _ssh_plan validator that
        # feeds the capacity telemetry projector.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            summary_path = root / "cleanup-summary.json"
            summary_path.write_text(json.dumps({
                "status": "expired_plans_removed", "service_count": 2, **summary,
            }, sort_keys=True), encoding="ascii")
            fake_sudo = root / "sudo-fixture"
            fake_sudo.write_text(
                "#!/usr/bin/python3\n"
                "import json,sys\n"
                "sys.stdin.read()\n"
                f"value=json.load(open({str(summary_path)!r}, encoding='ascii'))\n"
                "print('CPU_DIAGNOSTIC_PLAN ' + json.dumps(value, sort_keys=True, separators=(',', ':')))\n",
                encoding="ascii",
            )
            fake_sudo.chmod(0o700)
            projected_stdout = io.StringIO()
            with (
                patch.object(
                    remote_dispatch,
                    "_trusted_python_helper",
                    return_value=True,
                ) as trusted_python_helper,
                patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                redirect_stdout(projected_stdout),
            ):
                self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                }), 0)
            trusted_python_helper.assert_called_once_with(
                remote_dispatch.CPU_DIAGNOSTIC_PLAN_HELPER
            )
            denied_stdout = io.StringIO()
            with (
                patch.object(
                    remote_dispatch,
                    "_trusted_python_helper",
                    return_value=False,
                ) as denied_helper,
                patch.object(remote_dispatch.subprocess, "Popen") as denied_popen,
                redirect_stdout(denied_stdout),
            ):
                self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                }), 2)
            denied_helper.assert_called_once_with(
                remote_dispatch.CPU_DIAGNOSTIC_PLAN_HELPER
            )
            denied_popen.assert_not_called()
            self.assertEqual(
                denied_stdout.getvalue(),
                "CPU_DIAGNOSTIC_PLAN status=refused class=UntrustedHelper\n",
            )
            projected_line = projected_stdout.getvalue().strip()
            self.assertTrue(projected_line.startswith("CPU_DIAGNOSTIC_PLAN {"))
            projected_value = json.loads(projected_line.removeprefix("CPU_DIAGNOSTIC_PLAN "))
            validated_cleanup = cpu_pair._validate_usage_summary(projected_value)
            self.assertIsNotNone(validated_cleanup)
            self.assertEqual(len(validated_cleanup["memory_rows"]), 2)
            self.assertEqual(validated_cleanup["memory_rows"][1]["sample_count"], 5)
            self.assertEqual(validated_cleanup["profile_status"], "complete")
            self.assertIsNone(cpu_pair._validate_usage_summary(validated_cleanup))
            revalidated_cleanup = cpu_pair._validate_usage_summary(
                validated_cleanup, allow_projected_memory_rows=True,
            )
            self.assertIsNotNone(revalidated_cleanup)
            self.assertEqual(revalidated_cleanup["profile_status"], "complete")
            mixed_memory_identity = json.loads(json.dumps(validated_cleanup))
            mixed_memory_identity["memory_rows"][0]["run_id"] = "a" * 32
            self.assertIsNone(cpu_pair._validate_usage_summary(
                mixed_memory_identity, allow_projected_memory_rows=True,
            ))
            capacity_telemetry = capacity_diagnostic._project_server_telemetry(
                validated_cleanup, expected_workload=cpu_pair.WORKLOAD,
            )
            self.assertEqual(
                capacity_telemetry["node_memory_status"], "complete", capacity_telemetry,
            )
            self.assertEqual(capacity_telemetry["cgroup_memory_status"], "unknown")
            self.assertEqual(capacity_telemetry["node_memory_rows"][1]["gc_count"], 0)
            profiled_capacity_telemetry = capacity_diagnostic._project_server_telemetry(
                validated_cleanup, include_cpu_profile=True,
                expected_workload=cpu_pair.WORKLOAD,
            )
            self.assertEqual(profiled_capacity_telemetry["profile_status"], "complete")
            self.assertEqual(
                [row["service"] for row in profiled_capacity_telemetry["profile_rows"]],
                ["api", "web"],
            )
            self.assertEqual(
                profiled_capacity_telemetry["profile_rows"][0]["observed_targets"], 2,
            )

            # Exercise the real plan parser/cleanup summary, remote dispatcher
            # projection and capacity runner validator for the typed 120s HTML
            # workload. Legacy 20s memory events use the parser's default cap.
            typed_workload = diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD
            typed_plans = json.loads(json.dumps(plans))
            for service in typed_plans:
                typed_plans[service].update({
                    "workload": typed_workload,
                    "on_end_ms": 146_000,
                    "expires_at_ms": 161_000,
                })
            typed_journal_rows = json.loads(json.dumps(journal_rows))
            for record in typed_journal_rows:
                raw_message = record["MESSAGE"]
                wrapped = None
                if raw_message.startswith("{"):
                    wrapped = json.loads(raw_message)
                    raw_message = wrapped["message"]
                if raw_message.startswith("cpu_diagnostic_usage ") and "phase=on " in raw_message:
                    raw_message = raw_message.replace("window_ms=20000", "window_ms=120000")
                elif raw_message.startswith("cpu_diagnostic_complete "):
                    record["MESSAGE"] = ""
                    continue
                elif raw_message.startswith("cpu_diagnostic_memory ") and "phase=on " in raw_message:
                    raw_message = raw_message.replace(
                        "sampled_window_start_elapsed_ms=0",
                        "sampled_window_start_elapsed_ms=97",
                    ).replace(
                        "sampled_window_end_elapsed_ms=16000",
                        "sampled_window_end_elapsed_ms=120022",
                    ).replace(
                        "sampled_window_duration_ms=16000",
                        "sampled_window_duration_ms=119925",
                    )
                record["MESSAGE"] = (
                    json.dumps({**wrapped, "message": raw_message}, separators=(",", ":"))
                    if wrapped is not None else raw_message
                )
            with (
                patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
                patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
                patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
                patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
                patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", typed_journal_rows)),
            ):
                typed_summary = diagnostic_plan_tool._usage_summary(typed_plans)
            self.assertEqual(typed_summary["memory_status"], "complete", typed_summary)
            self.assertEqual(typed_summary["memory_rows"][1]["sampled_window_duration_ms"], 119_925)

            summary_path.write_text(json.dumps({
                "status": "expired_plans_removed", "service_count": 2, **typed_summary,
            }, sort_keys=True), encoding="ascii")
            typed_stdout = io.StringIO()
            with (
                patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                redirect_stdout(typed_stdout),
            ):
                self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                }), 0)
            typed_dispatched = json.loads(
                typed_stdout.getvalue().strip().removeprefix("CPU_DIAGNOSTIC_PLAN ")
            )
            typed_validated = cpu_pair._validate_usage_summary(
                typed_dispatched, expected_workload=typed_workload,
            )
            self.assertIsNotNone(typed_validated)
            assert typed_validated is not None
            invalid_dispatch_input = json.loads(json.dumps(typed_summary))
            invalid_dispatch_input["profile_rows"][0]["function_details"].update({
                "top_self": [{"function_id": "raw.private.frame", "cpu_us": 1,
                              "calls": 1, "primitive_calls": 1}],
                "mapped_self_cpu_us": 1,
            })
            summary_path.write_text(json.dumps({
                "status": "expired_plans_removed", "service_count": 2,
                **invalid_dispatch_input,
            }, sort_keys=True), encoding="ascii")
            invalid_dispatch_stdout = io.StringIO()
            with (
                patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                redirect_stdout(invalid_dispatch_stdout),
            ):
                self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                }), 2)
            self.assertIn('"stage":"profile_function_details"', invalid_dispatch_stdout.getvalue())
            self.assertNotIn("raw.private.frame", invalid_dispatch_stdout.getvalue())
            summary_path.write_text(json.dumps({
                "status": "expired_plans_removed", "service_count": 2, **typed_summary,
            }, sort_keys=True), encoding="ascii")
            oversized_typed_summary = json.loads(json.dumps(typed_dispatched))
            oversized_typed_summary["memory_rows"][1]["sampled_window_end_elapsed_ms"] = 120_501
            oversized_typed_summary["memory_rows"][1]["sampled_window_duration_ms"] = 120_404
            self.assertIsNone(cpu_pair._validate_usage_summary(
                oversized_typed_summary, expected_workload=typed_workload,
            ))
            over_duration_summary = json.loads(json.dumps(typed_dispatched))
            over_duration_summary["memory_rows"][1]["sampled_window_start_elapsed_ms"] = 0
            over_duration_summary["memory_rows"][1]["sampled_window_end_elapsed_ms"] = 120_001
            over_duration_summary["memory_rows"][1]["sampled_window_duration_ms"] = 120_001
            self.assertIsNone(cpu_pair._validate_usage_summary(
                over_duration_summary, expected_workload=typed_workload,
            ))
            typed_telemetry = capacity_diagnostic._project_server_telemetry(
                typed_validated, expected_workload=typed_workload,
            )
            self.assertEqual(typed_telemetry["node_memory_status"], "complete")
            self.assertEqual(
                typed_telemetry["node_memory_rows"][1]["sampled_window_duration_ms"], 119_925,
            )

            mismatched_typed_plans = json.loads(json.dumps(typed_plans))
            mismatched_typed_plans["web"]["on_end_ms"] += 1
            with (
                patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
                patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
                patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
                patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
                patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", typed_journal_rows)),
            ):
                mismatched_summary = diagnostic_plan_tool._usage_summary(mismatched_typed_plans)
            self.assertEqual(mismatched_summary["usage_reason"], "identity_changed")
            self.assertEqual(mismatched_summary["memory_status"], "incomplete")

            invalid_profile_summary = json.loads(json.dumps(validated_cleanup))
            invalid_profile_summary["profile_rows"][0]["categories"][0]["category"] = "raw.function.name"
            invalid_profile_telemetry = capacity_diagnostic._project_server_telemetry(
                invalid_profile_summary, include_cpu_profile=True,
                expected_workload=cpu_pair.WORKLOAD,
            )
            self.assertEqual(invalid_profile_telemetry["profile_status"], "incomplete")
            self.assertEqual(invalid_profile_telemetry["profile_reason"], "invalid_profile")
            self.assertEqual(
                invalid_profile_telemetry["profile_rejections"]["capture_reason"],
                "summary_validation",
            )
            self.assertEqual(
                invalid_profile_telemetry["profile_rejections"]["service_counts"]
                ["unattributed"]["summary_validation"],
                1,
            )
            invalid_function_summary = json.loads(json.dumps(validated_cleanup))
            invalid_function_summary["profile_rows"][0]["function_details"].update({
                "top_self": [{"function_id": "raw.private.frame", "cpu_us": 1,
                              "calls": 1, "primitive_calls": 1}],
                "top_cumulative": [{"function_id": "raw.private.frame", "cpu_us": 1,
                                    "calls": 1, "primitive_calls": 1}],
                "mapped_self_cpu_us": 1,
            })
            self.assertIsNone(cpu_pair._validate_usage_summary(
                invalid_function_summary, expected_workload=cpu_pair.WORKLOAD,
                allow_projected_memory_rows=True, allow_noop_cleanup=True,
            ))
            invalid_function_telemetry = capacity_diagnostic._project_server_telemetry(
                invalid_function_summary, include_cpu_profile=True,
                expected_workload=cpu_pair.WORKLOAD,
            )
            self.assertEqual(invalid_function_telemetry["profile_status"], "incomplete")
            self.assertEqual(
                invalid_function_telemetry["profile_rejections"]["capture_reason"],
                "summary_validation",
            )
            self.assertNotIn("raw.private.frame", json.dumps(invalid_function_telemetry))

            # No parsed Web memory samples must still produce the closed,
            # incomplete row shape accepted by the remote cleanup projection.
            no_memory_journal = [
                row for row in journal_rows
                if not (
                    isinstance(row.get("MESSAGE"), str)
                    and row["MESSAGE"].startswith("cpu_diagnostic_memory ")
                )
            ]
            with (
                patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
                patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
                patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
                patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
                patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", no_memory_journal)),
            ):
                no_memory_summary = diagnostic_plan_tool._usage_summary(plans)
            self.assertEqual(no_memory_summary["memory_status"], "incomplete")
            self.assertEqual(no_memory_summary["memory_reason"], "incomplete")
            self.assertEqual(no_memory_summary["cgroup_memory_status"], "unknown")
            self.assertEqual(no_memory_summary["cgroup_memory_reason"], "hierarchy_unavailable")
            self.assertEqual(
                [row["phase"] for row in no_memory_summary["memory_rows"]], ["off", "on"]
            )
            for row in no_memory_summary["memory_rows"]:
                self.assertEqual(set(row), remote_dispatch.CPU_MEMORY_ROW_FIELDS)
                self.assertEqual(row["status"], "incomplete")
                self.assertEqual(row["observed_targets"], 0)
                self.assertEqual(row["event_count"], 0)
                self.assertEqual(row["gc_status"], "unavailable")
                self.assertIs(row["gc_overflow"], False)
                self.assertIsNone(row["sample_count"])

            summary_path.write_text(json.dumps({
                "status": "expired_plans_removed", "service_count": 2,
                **no_memory_summary,
            }, sort_keys=True), encoding="ascii")
            no_memory_stdout = io.StringIO()
            with (
                patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                redirect_stdout(no_memory_stdout),
            ):
                self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                }), 0)
            no_memory_value = json.loads(
                no_memory_stdout.getvalue().strip().removeprefix("CPU_DIAGNOSTIC_PLAN ")
            )
            no_memory_cleanup = cpu_pair._validate_usage_summary(no_memory_value)
            self.assertIsNotNone(no_memory_cleanup)
            no_memory_telemetry = capacity_diagnostic._project_server_telemetry(
                no_memory_cleanup, expected_workload=cpu_pair.WORKLOAD,
            )
            self.assertEqual(no_memory_telemetry["node_memory_status"], "incomplete")
            self.assertEqual(no_memory_telemetry["cgroup_memory_status"], "unknown")
            self.assertEqual(len(no_memory_telemetry["node_memory_rows"]), 2)
            self.assertTrue(all(
                row["status"] == "incomplete" and row["sample_count"] is None
                and row["gc_status"] == "incomplete" and row["gc_overflow"] is False
                for row in no_memory_telemetry["node_memory_rows"]
            ))

        with (
            patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
            patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
            patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
            patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
            patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", [*journal_rows, journal_rows[0]])),
        ):
            duplicate = diagnostic_plan_tool._usage_summary(plans)
        self.assertEqual(duplicate["usage_status"], "incomplete")
        self.assertEqual(duplicate["usage_reason"], "duplicate")
        self.assertIsNone(duplicate["usage_rows"][0]["cpu_ns"])

        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        counter_payload = _diagnostic_payload()
        counter_payload["run_id"] = "e" * 32
        counter_plan = parse_plan_payload(
            _canonical_payload(counter_payload), expected_service="api"
        )

        class CapturedLoop:
            callback = None

            def call_later(self, delay: float, callback: object) -> object:
                self.delay = delay
                self.callback = callback
                return SimpleNamespace(cancel=lambda: None)

        loop = CapturedLoop()
        usage_clock = {
            "wall_ns": 1_000_000_000,
            "wall_calls": 0,
            "monotonic_ns": 0,
            "process_ns": 100,
        }

        def usage_wall_ns() -> int:
            usage_clock["wall_calls"] += 1
            if usage_clock["wall_calls"] == 2:
                usage_clock["wall_ns"] = 21_000_000_000
                usage_clock["monotonic_ns"] = 20_000_000_000
                usage_clock["process_ns"] = 3_000_000_100
            return usage_clock["wall_ns"]

        def slow_usage_plan_read(*_args: Any, **_kwargs: Any) -> Any:
            usage_clock["wall_ns"] = 22_000_000_000
            usage_clock["monotonic_ns"] = 21_000_000_000
            usage_clock["process_ns"] = 4_000_000_100
            return counter_plan

        with (
            patch.object(diagnostic_module, "_effective_cpu_capacity", return_value=2.0),
            patch.object(diagnostic_module.time, "time_ns", side_effect=usage_wall_ns),
            patch.object(
                diagnostic_module.time, "monotonic_ns",
                side_effect=lambda: usage_clock["monotonic_ns"],
            ),
            patch.object(
                diagnostic_module.time, "process_time_ns",
                side_effect=lambda: usage_clock["process_ns"],
            ),
            patch.object(
                diagnostic_module, "_read_process_plan_uncached",
                side_effect=slow_usage_plan_read,
            ),
            patch.object(diagnostic_module, "_emit_cpu_diagnostic_message") as usage_event,
        ):
            diagnostic_module._start_cpu_usage_window(counter_plan, "off", loop)
            self.assertAlmostEqual(loop.delay, 20.0)
            self.assertTrue(callable(loop.callback))
            loop.callback()
        usage_message = usage_event.call_args.args[0]
        self.assertIn("cpu_diagnostic_usage service=api", usage_message)
        self.assertIn("cpu_ns=3000000000", usage_message)
        self.assertIn("window_ms=20000", usage_message)
        self.assertIn("end_lag_ms=0", usage_message)
        self.assertIn("timing_complete=true", usage_message)
        self.assertNotIn("pid", usage_message)
        usage_event.assert_called_once_with(usage_message)
        self._assert_api_diagnostic_native_journal_datagram_is_bounded()
        self._assert_api_diagnostic_native_journal_failure_does_not_fallback_or_retry()
        self._assert_api_diagnostic_native_journal_datagram_uses_child_kernel_pid()

    def _assert_api_diagnostic_native_journal_datagram_is_bounded(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        message = (
            "cpu_diagnostic_usage service=api run_id=" + "a" * 32
            + " phase=off window_ms=20000 cpu_ns=100 cpu_capacity_cpus=2.000000 "
            "start_lag_ms=1 end_lag_ms=0 timing_complete=true"
        )
        self.assertIsNotNone(diagnostic_plan_tool.USAGE_MESSAGE_RE.fullmatch(message))

        class FakeSocket:
            def __init__(self, *, result: int | None = None, error: OSError | None = None) -> None:
                self.result = result
                self.error = error
                self.blocking_values: list[bool] = []
                self.payloads: list[tuple[bytes, str]] = []
                self.closed = False

            def setblocking(self, value: bool) -> None:
                self.blocking_values.append(value)

            def sendto(self, payload: bytes, path: str) -> int:
                self.payloads.append((payload, path))
                if self.error is not None:
                    raise self.error
                return len(payload) if self.result is None else self.result

            def close(self) -> None:
                self.closed = True

        sender = FakeSocket()
        with patch.object(diagnostic_module.socket, "socket", return_value=sender):
            self.assertTrue(diagnostic_module._emit_cpu_diagnostic_message(message))
        self.assertEqual(sender.blocking_values, [False])
        self.assertEqual(len(sender.payloads), 1)
        payload, path = sender.payloads[0]
        self.assertEqual(path, diagnostic_module.JOURNAL_SOCKET_PATH)
        self.assertLessEqual(len(payload), diagnostic_module.MAX_CPU_DIAGNOSTIC_DATAGRAM_BYTES)
        wrapped_message = json.dumps({"message": message}, ensure_ascii=True, separators=(",", ":"))
        self.assertIn(b"MESSAGE=" + wrapped_message.encode("ascii") + b"\n", payload)
        self.assertIn(b"PRIORITY=6\n", payload)
        self.assertIn(b"SYSLOG_IDENTIFIER=old-sparky-platform-api\n", payload)
        self.assertNotIn(b"_PID=", payload)
        self.assertNotIn(b"_SYSTEMD_", payload)
        self.assertTrue(sender.closed)

        with patch.object(diagnostic_module.socket, "socket") as create_socket, patch.object(
            diagnostic_module.logging.getLogger("platform.performance.transport"), "warning",
        ) as warning, patch.object(diagnostic_module.json, "dumps") as dumps:
            self.assertFalse(diagnostic_module._emit_cpu_diagnostic_message(message + "\nBAD=1"))
            self.assertFalse(diagnostic_module._emit_cpu_diagnostic_message(
                message + "x" * diagnostic_module.MAX_CPU_DIAGNOSTIC_DATAGRAM_BYTES,
            ))
        create_socket.assert_not_called()
        dumps.assert_not_called()
        self.assertEqual(warning.call_count, 2)
        self.assertEqual(
            [call.args for call in warning.call_args_list],
            [
                ("API CPU diagnostic journal delivery failed reason=%s", "message_rejected"),
                ("API CPU diagnostic journal delivery failed reason=%s", "message_rejected"),
            ],
        )

    def _assert_api_diagnostic_native_journal_failure_does_not_fallback_or_retry(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        message = (
            "cpu_diagnostic_complete service=api run_id=" + "a" * 32
            + " timer=thread_cpu start_lag_ms=0 elapsed_ms=20000 "
            "total_self_cpu_us=1 functions=other:1:1 top_self= top_cumulative="
        )
        self.assertIsNotNone(diagnostic_plan_tool.PROFILE_API_MESSAGE_RE.fullmatch(message))

        class FailedSocket:
            def __init__(self, *, result: int | None = None) -> None:
                self.result = result
                self.send_calls = 0
                self.closed = False

            def setblocking(self, _value: bool) -> None:
                pass

            def sendto(self, _payload: bytes, _path: str) -> int:
                self.send_calls += 1
                if self.result is None:
                    raise BlockingIOError
                return self.result

            def close(self) -> None:
                self.closed = True

        for result in (None, 1):
            with self.subTest(result=result):
                sender = FailedSocket(result=result)
                with patch.object(diagnostic_module.socket, "socket", return_value=sender), patch.object(
                    diagnostic_module.logging.getLogger("platform.performance.transport"), "warning",
                ) as warning, patch.object(diagnostic_module.logger, "info") as inherited_stream:
                    self.assertFalse(diagnostic_module._emit_cpu_diagnostic_message(message))
                self.assertEqual(sender.send_calls, 1)
                self.assertTrue(sender.closed)
                inherited_stream.assert_not_called()
                warning.assert_called_once_with(
                    "API CPU diagnostic journal delivery failed reason=%s", "transport_failed",
                )

    def _assert_api_diagnostic_native_journal_datagram_uses_child_kernel_pid(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        if not (hasattr(os, "fork") and hasattr(socket, "SO_PASSCRED")
                and hasattr(socket, "SCM_CREDENTIALS")):
            self.skipTest("Linux Unix datagram credentials are required")
        with tempfile.TemporaryDirectory() as temporary_dir:
            receiver_path = Path(temporary_dir) / "journal.sock"
            receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)
            receiver.bind(str(receiver_path))
            receiver.settimeout(3)
            message = (
                "cpu_diagnostic_usage service=api run_id=" + "a" * 32
                + " phase=on window_ms=20000 cpu_ns=200 cpu_capacity_cpus=1.000000 "
                "start_lag_ms=0 end_lag_ms=0 timing_complete=true"
            )
            wrapped_message = json.dumps(
                {"message": message}, ensure_ascii=True, separators=(",", ":"),
            )
            with patch.object(diagnostic_module, "JOURNAL_SOCKET_PATH", str(receiver_path)):
                child_pid = os.fork()
                if child_pid == 0:
                    try:
                        result = diagnostic_module._emit_cpu_diagnostic_message(message)
                        os._exit(0 if result else 1)
                    except BaseException:
                        os._exit(2)
                try:
                    payload, ancillary, _flags, _address = receiver.recvmsg(
                        diagnostic_module.MAX_CPU_DIAGNOSTIC_DATAGRAM_BYTES,
                        socket.CMSG_SPACE(struct.calcsize("3i")),
                    )
                    credentials = [
                        struct.unpack("3i", data[:struct.calcsize("3i")])
                        for level, kind, data in ancillary
                        if level == socket.SOL_SOCKET and kind == socket.SCM_CREDENTIALS
                        and len(data) >= struct.calcsize("3i")
                    ]
                    _pid, status = os.waitpid(child_pid, 0)
                    self.assertTrue(os.WIFEXITED(status))
                    self.assertEqual(os.WEXITSTATUS(status), 0)
                    self.assertEqual(len(credentials), 1)
                    self.assertEqual(credentials[0][0], child_pid)
                    self.assertEqual(credentials[0][1], os.getuid())
                    self.assertIn(b"MESSAGE=" + wrapped_message.encode("ascii") + b"\n", payload)
                finally:
                    try:
                        waited, _status = os.waitpid(child_pid, os.WNOHANG)
                        if waited == 0:
                            os.kill(child_pid, signal.SIGKILL)
                            os.waitpid(child_pid, 0)
                    except ChildProcessError:
                        pass
                    except ProcessLookupError:
                        try:
                            os.waitpid(child_pid, 0)
                        except ChildProcessError:
                            pass
                    receiver.close()

    def test_diagnostic_plan_is_closed_per_service_and_phase_bounded(self) -> None:
        plan = parse_plan_payload(_canonical_payload(_diagnostic_payload()), expected_service="api")
        self.assertEqual(plan.phase_at(1_500), "off")
        self.assertIsNone(plan.phase_at(23_000))
        self.assertEqual(plan.phase_at(26_000), "on")
        self.assertEqual(plan.phase_at(45_999), "on")
        self.assertIsNone(plan.phase_at(46_000))

    def test_capacity_plans_bind_api_usage_without_enabling_cprofile(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        scope = {
            "type": "http", "method": "GET",
            "path": "/api/v1/tournaments/safe-slug/workspace",
            "headers": [(b"x-platform-ssr-trace", b"a" * 32)],
        }
        for workload in (
            capacity_diagnostic.WORKLOAD,
            capacity_diagnostic.HTML_WORKLOAD,
            capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
        ):
            with self.subTest(workload=workload):
                payload = _diagnostic_payload()
                payload["workload"] = workload
                if workload == capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD:
                    payload.update({
                        "on_end_ms": 146_000,
                    })
                payload["expires_at_ms"] = diagnostic_plan_tool._plan_expiry_ms(
                    int(payload["on_end_ms"]), workload,
                )
                plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
                self.assertEqual(plan.workload, workload)
                with (
                    patch.object(diagnostic_module, "read_process_plan", return_value=plan),
                    patch.object(diagnostic_module.time, "time_ns", return_value=30_000_000_000),
                    patch.object(diagnostic_module, "_start_cpu_usage_window") as usage_window,
                    patch.object(diagnostic_module, "_active_profile", None),
                    patch("asyncio.get_running_loop", return_value=object()),
                ):
                    bound_plan, phase, activation = ApiCpuDiagnostic.activate_for_scope(scope)
                self.assertIs(bound_plan, plan)
                self.assertEqual(phase, "on")
                self.assertEqual(activation, "plan_active_on")
                usage_window.assert_called_once()
                self.assertEqual(usage_window.call_args.args[:2], (plan, "on"))
                self.assertIsNone(diagnostic_module._active_profile)

    def test_html_cpu_profile_prearms_edge_callbacks_per_api_worker(self) -> None:
        import importlib.util

        class FakeLoop:
            def __init__(self) -> None:
                self.calls: list[tuple[float, object]] = []

            def call_later(self, delay: float, callback):
                self.calls.append((delay, callback))
                return object()

        worker_path = Path(__file__).resolve().parents[1] / "python_packages/platform_infra/performance_diagnostic.py"
        payload = _diagnostic_payload()
        payload.update({
            "run_id": "e" * 32,
            "workload": diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
            "off_start_ms": 100_000,
            "off_end_ms": 120_000,
            "on_start_ms": 125_000,
            "on_end_ms": 145_000,
            "expires_at_ms": 160_000,
        })
        plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
        scope = {
            "type": "http", "method": "GET",
            "path": "/api/v1/tournaments/safe-slug/workspace",
            "headers": [(b"x-platform-ssr-trace", plan.run_id.encode("ascii"))],
        }
        worker_modules = []
        for index in range(2):
            module_name = f"performance_diagnostic_api_worker_{index}"
            module_spec = importlib.util.spec_from_file_location(module_name, worker_path)
            self.assertIsNotNone(module_spec)
            self.assertIsNotNone(module_spec.loader)
            module = importlib.util.module_from_spec(module_spec)
            sys.modules[module_name] = module
            module_spec.loader.exec_module(module)
            worker_modules.append((module_name, module))

        try:
            for worker_index, (_module_name, worker) in enumerate(worker_modules):
                with self.subTest(worker=worker_index):
                    loop = FakeLoop()
                    clock = {"now_ms": 48_000, "monotonic": 100.0}
                    with (
                        patch.object(worker, "read_process_plan", return_value=None),
                        patch.object(worker, "_read_process_plan_for_cpu_prearm", return_value=plan),
                        patch.object(
                            worker.time, "time_ns",
                            side_effect=lambda: clock["now_ms"] * 1_000_000,
                        ),
                        patch("asyncio.get_running_loop", return_value=loop),
                    ):
                        self.assertEqual(
                            worker.ApiCpuDiagnostic.activate_for_scope(scope),
                            (None, None, "prearm_accepted"),
                        )
                    self.assertEqual([delay for delay, _callback in loop.calls], [52.0, 77.0, 77.0])
                    self.assertEqual(worker._profile_windows_scheduled, {plan.run_id})
                    self.assertIn((plan.run_id, "off"), worker._usage_windows_scheduled)
                    self.assertIn((plan.run_id, "on"), worker._usage_windows_scheduled)
                    self.assertIsNone(worker._active_profile)

                    # The prearmed profile callback revalidates the exact plan
                    # and starts cProfile on this worker's own event-loop thread.
                    clock["now_ms"] = plan.on_start_ms
                    with (
                        patch.object(worker, "_read_process_plan_uncached", return_value=plan),
                        patch.object(
                            worker.time, "time_ns",
                            side_effect=lambda: clock["now_ms"] * 1_000_000,
                        ),
                        patch.object(worker.time, "monotonic", side_effect=lambda: clock["monotonic"]),
                        patch.object(worker, "_emit_cpu_diagnostic_message") as emit,
                    ):
                        loop.calls[2][1]()
                        self.assertEqual(worker._active_profile.start_lag_ms, 0)
                        self.assertIsNotNone(worker._active_profile.profile)
                        self.assertEqual(len(loop.calls), 4)
                        self.assertEqual(loop.calls[3][0], 20.0)

                        # The sole stop timer ends the profile at ON's planned
                        # end, and no later request can extend this capture.
                        clock["now_ms"] = plan.on_end_ms
                        clock["monotonic"] = 120.0
                        loop.calls[3][1]()
                        emit.assert_called_once()
                        self.assertIn("start_lag_ms=0", emit.call_args.args[0])
                        self.assertIn("elapsed_ms=20000", emit.call_args.args[0])
                        self.assertIsNone(worker._active_profile)
                    self.assertIn(plan.run_id, worker._consumed_run_ids)
        finally:
            for module_name, _worker in worker_modules:
                sys.modules.pop(module_name, None)

    def test_html_cpu_profile_rejects_late_stale_or_missing_edge_prearm(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        class FakeLoop:
            def __init__(self) -> None:
                self.calls: list[tuple[float, object]] = []

            def call_later(self, delay: float, callback):
                self.calls.append((delay, callback))
                return object()

        for scenario in (
            "late", "stale", "validation_late", "constructor_late",
            "enable_late", "missing",
        ):
            with self.subTest(scenario=scenario):
                payload = _diagnostic_payload()
                payload.update({
                    "run_id": hashlib.sha256(scenario.encode()).hexdigest()[:32],
                    "workload": diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
                    "off_start_ms": 100_000,
                    "off_end_ms": 120_000,
                    "on_start_ms": 125_000,
                    "on_end_ms": 145_000,
                    "expires_at_ms": 160_000,
                })
                plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
                scope = {
                    "type": "http", "method": "GET",
                    "path": "/api/v1/tournaments/safe-slug/workspace",
                    "headers": [(b"x-platform-ssr-trace", plan.run_id.encode("ascii"))],
                }
                loop = FakeLoop()
                clock = {"now_ms": 48_000}
                if scenario == "missing":
                    clock["now_ms"] = plan.on_start_ms + 251
                    with (
                        patch.object(diagnostic_module, "read_process_plan", return_value=plan),
                        patch.object(diagnostic_module, "_start_cpu_usage_window") as usage_start,
                        patch.object(diagnostic_module.time, "time_ns", side_effect=lambda: clock["now_ms"] * 1_000_000),
                        patch("asyncio.get_running_loop", return_value=loop),
                    ):
                        ApiCpuDiagnostic.activate_for_scope(scope)
                    usage_start.assert_called_once()
                    self.assertFalse(loop.calls)
                    self.assertIn(plan.run_id, diagnostic_module._consumed_run_ids)
                    self.assertIsNone(diagnostic_module._active_profile)
                    diagnostic_module._profile_windows_scheduled.discard(plan.run_id)
                    diagnostic_module._consumed_run_ids.discard(plan.run_id)
                    for phase in ("off", "on"):
                        key = (plan.run_id, phase)
                        diagnostic_module._usage_windows_scheduled.discard(key)
                        diagnostic_module._usage_windows_started.discard(key)
                    continue

                prearm_plan = plan
                replacement = None
                if scenario == "stale":
                    replacement_payload = {**payload, "source_sha": "f" * 40}
                    replacement = parse_plan_payload(
                        _canonical_payload(replacement_payload), expected_service="api",
                    )
                with (
                    patch.object(diagnostic_module, "read_process_plan", return_value=None),
                    patch.object(diagnostic_module, "_read_process_plan_for_cpu_prearm", return_value=prearm_plan),
                    patch.object(diagnostic_module.time, "time_ns", side_effect=lambda: clock["now_ms"] * 1_000_000),
                    patch("asyncio.get_running_loop", return_value=loop),
                ):
                    self.assertEqual(
                        ApiCpuDiagnostic.activate_for_scope(scope),
                        (None, None, "prearm_accepted"),
                    )
                clock["now_ms"] = plan.on_start_ms + (251 if scenario == "late" else 0)
                current = replacement if replacement is not None else plan

                def revalidate_plan(*_args, **_kwargs):
                    if scenario == "validation_late":
                        clock["now_ms"] = plan.on_start_ms + 251
                    return current

                profiles = []

                class FakeProfile:
                    def __init__(self) -> None:
                        self.disabled = False

                    def enable(self) -> None:
                        if scenario == "enable_late":
                            clock["now_ms"] = plan.on_start_ms + 251

                    def disable(self) -> None:
                        self.disabled = True

                def create_profile(**_kwargs):
                    profile = FakeProfile()
                    profiles.append(profile)
                    if scenario == "constructor_late":
                        clock["now_ms"] = plan.on_start_ms + 251
                    return profile

                with (
                    patch.object(
                        diagnostic_module, "_read_process_plan_uncached",
                        side_effect=revalidate_plan,
                    ),
                    patch.object(diagnostic_module.time, "time_ns", side_effect=lambda: clock["now_ms"] * 1_000_000),
                    patch.object(
                        diagnostic_module.cProfile, "Profile",
                        side_effect=create_profile,
                    ),
                ):
                    loop.calls[2][1]()
                self.assertNotIn(plan.run_id, diagnostic_module._profile_windows_scheduled)
                self.assertIn(plan.run_id, diagnostic_module._consumed_run_ids)
                self.assertIsNone(diagnostic_module._active_profile)
                if scenario in {"constructor_late", "enable_late"}:
                    self.assertEqual(len(profiles), 1)
                    self.assertEqual(
                        profiles[0].disabled,
                        scenario == "enable_late",
                    )
                with (
                    patch.object(diagnostic_module, "read_process_plan", return_value=plan),
                    patch.object(diagnostic_module, "_start_cpu_usage_window"),
                    patch.object(diagnostic_module.time, "time_ns", side_effect=lambda: clock["now_ms"] * 1_000_000),
                    patch("asyncio.get_running_loop", return_value=loop),
                ):
                    ApiCpuDiagnostic.activate_for_scope(scope)
                self.assertIsNone(diagnostic_module._active_profile)
                diagnostic_module._profile_windows_scheduled.discard(plan.run_id)
                diagnostic_module._consumed_run_ids.discard(plan.run_id)
                for phase in ("off", "on"):
                    key = (plan.run_id, phase)
                    diagnostic_module._usage_windows_scheduled.discard(key)
                    diagnostic_module._usage_windows_started.discard(key)

        # Keep the module-level idempotence sets isolated from the following
        # prearm contract case in this test (and from later test methods).
        scenario_keys = {
            hashlib.sha256(scenario.encode()).hexdigest()[:32]
            for scenario in (
                "late", "stale", "validation_late", "constructor_late",
                "enable_late", "missing",
            )
        }
        diagnostic_module._profile_windows_scheduled.difference_update(scenario_keys)
        diagnostic_module._consumed_run_ids.difference_update(scenario_keys)
        for run_id in scenario_keys:
            for phase in ("off", "on"):
                key = (run_id, phase)
                diagnostic_module._usage_windows_scheduled.discard(key)
                diagnostic_module._usage_windows_started.discard(key)

        class FakeLoop:
            def __init__(self) -> None:
                self.calls: list[tuple[float, object]] = []

            def call_later(self, delay: float, callback):
                self.calls.append((delay, callback))
                return object()

        prearm_payload = _diagnostic_payload()
        prearm_payload.update({
            "run_id": "e" * 32,
            "workload": capacity_diagnostic.HTML_WORKLOAD,
            "off_start_ms": 100_000,
            "off_end_ms": 120_000,
            "on_start_ms": 125_000,
            "on_end_ms": 145_000,
            "expires_at_ms": capacity_diagnostic._plan_expiry_ms(
                capacity_diagnostic.HTML_WORKLOAD, 145_000,
            ),
        })
        prearm_plan = parse_plan_payload(
            _canonical_payload(prearm_payload), expected_service="api",
        )
        prearm_scope = {
            **scope,
            "headers": [(b"x-platform-ssr-trace", prearm_plan.run_id.encode("ascii"))],
        }
        prearm_loop = FakeLoop()
        clock = {"now_ms": 48_000}
        plan_keys = {(prearm_plan.run_id, "off"), (prearm_plan.run_id, "on")}
        diagnostic_module._usage_windows_started.difference_update(plan_keys)
        diagnostic_module._usage_windows_scheduled.difference_update(plan_keys)
        try:
            wrong_marker_scope = {
                **prearm_scope,
                "headers": [(b"x-platform-ssr-trace", b"f" * 32)],
            }
            with (
                patch.object(diagnostic_module, "read_process_plan", return_value=None),
                patch.object(
                    diagnostic_module, "_read_process_plan_for_cpu_prearm",
                    return_value=prearm_plan,
                ),
                patch.object(
                    diagnostic_module.time, "time_ns",
                    side_effect=lambda: clock["now_ms"] * 1_000_000,
                ),
            ):
                self.assertEqual(
                    ApiCpuDiagnostic.activate_for_scope(wrong_marker_scope),
                    (None, None, "run_mismatch"),
                )
            self.assertFalse(prearm_loop.calls)

            with (
                patch.object(diagnostic_module, "read_process_plan", return_value=None),
                patch.object(
                    diagnostic_module, "_read_process_plan_for_cpu_prearm",
                    return_value=prearm_plan,
                ),
                patch.object(
                    diagnostic_module.time, "time_ns",
                    side_effect=lambda: clock["now_ms"] * 1_000_000,
                ),
                patch("asyncio.get_running_loop", return_value=prearm_loop),
            ):
                self.assertEqual(
                    ApiCpuDiagnostic.activate_for_scope(prearm_scope),
                    (None, None, "prearm_accepted"),
                )
            self.assertEqual([delay for delay, _callback in prearm_loop.calls], [52.0, 77.0])
            self.assertEqual(diagnostic_module._usage_windows_scheduled, plan_keys)
            self.assertFalse(plan_keys & diagnostic_module._usage_windows_started)
            self.assertIsNone(diagnostic_module._active_profile)

            clock["now_ms"] = prearm_plan.off_start_ms
            with (
                patch.object(
                    diagnostic_module, "_read_process_plan_uncached",
                    return_value=prearm_plan,
                ),
                patch.object(
                    diagnostic_module.time, "time_ns",
                    side_effect=lambda: clock["now_ms"] * 1_000_000,
                ),
                patch.object(diagnostic_module.time, "process_time_ns", return_value=0),
                patch.object(diagnostic_module.time, "monotonic_ns", return_value=0),
                patch.object(diagnostic_module, "_effective_cpu_capacity", return_value=2.0),
                patch.object(diagnostic_module, "_emit_cpu_diagnostic_message") as emit,
            ):
                # A request at the active edge cannot replace the still-pending
                # prearmed callback with an immediate capture.
                with (
                    patch.object(
                        diagnostic_module, "read_process_plan", return_value=prearm_plan,
                    ),
                    patch("asyncio.get_running_loop", return_value=prearm_loop),
                ):
                    ApiCpuDiagnostic.activate_for_scope(prearm_scope)
                self.assertEqual(len(prearm_loop.calls), 2)
                _delay, off_callback = prearm_loop.calls[0]
                off_callback()
                self.assertIn((prearm_plan.run_id, "off"), diagnostic_module._usage_windows_started)
                # The measured OFF window is reserved once after its callback;
                # subsequent active requests cannot add a duplicate timer.
                with (
                    patch.object(
                        diagnostic_module, "read_process_plan", return_value=prearm_plan,
                    ),
                    patch("asyncio.get_running_loop", return_value=prearm_loop),
                ):
                    ApiCpuDiagnostic.activate_for_scope(prearm_scope)
                self.assertEqual(len(prearm_loop.calls), 3)
                emit.assert_not_called()
                clock["now_ms"] = prearm_plan.off_end_ms
                with patch.object(
                    diagnostic_module, "_read_process_plan_uncached", return_value=None,
                ):
                    _delay, off_finish = prearm_loop.calls[2]
                    off_finish()
                emit.assert_not_called()

            clock["now_ms"] = prearm_plan.on_start_ms
            with (
                patch.object(
                    diagnostic_module, "_read_process_plan_uncached",
                    return_value=prearm_plan,
                ),
                patch.object(
                    diagnostic_module.time, "time_ns",
                    side_effect=lambda: clock["now_ms"] * 1_000_000,
                ),
                patch.object(diagnostic_module.time, "process_time_ns", return_value=0),
                patch.object(diagnostic_module.time, "monotonic_ns", return_value=0),
                patch.object(diagnostic_module, "_effective_cpu_capacity", return_value=2.0),
                patch.object(diagnostic_module, "_emit_cpu_diagnostic_message") as emit,
            ):
                _delay, on_callback = prearm_loop.calls[1]
                on_callback()
                self.assertIn((prearm_plan.run_id, "on"), diagnostic_module._usage_windows_started)
                self.assertEqual(len(prearm_loop.calls), 4)
                emit.assert_not_called()
                # The CPU window ends on its ON edge. The plan has a separate
                # trace-drain grace, which must not extend CPU capture time.
                clock["now_ms"] = prearm_plan.on_end_ms + 250
                with (
                    patch.object(
                        diagnostic_module, "_read_process_plan_uncached",
                        return_value=prearm_plan,
                    ),
                    patch.object(diagnostic_module.time, "monotonic_ns", return_value=20_250_000_000),
                    patch.object(diagnostic_module.time, "process_time_ns", return_value=3_000_000_000),
                ):
                    _delay, on_finish = prearm_loop.calls[3]
                    on_finish()
                    emit.assert_called_once()
                    self.assertIn("end_lag_ms=250", emit.call_args.args[0])
                    self.assertIn("timing_complete=true", emit.call_args.args[0])
                    clock["now_ms"] = prearm_plan.on_end_ms + 251
                    on_finish()
                    emit.assert_called_once()

            replaced_payload = {**prearm_payload, "source_sha": "f" * 40}
            replaced_plan = parse_plan_payload(
                _canonical_payload(replaced_payload), expected_service="api",
            )
            diagnostic_module._usage_windows_started.discard((prearm_plan.run_id, "on"))
            diagnostic_module._schedule_cpu_usage_window(
                prearm_plan, "on", prearm_loop, now_ms=48_000,
            )
            clock["now_ms"] = prearm_plan.on_start_ms
            with (
                patch.object(
                    diagnostic_module, "_read_process_plan_uncached",
                    return_value=replaced_plan,
                ),
                patch.object(
                    diagnostic_module.time, "time_ns",
                    side_effect=lambda: clock["now_ms"] * 1_000_000,
                ),
                patch.object(diagnostic_module, "_start_cpu_usage_window") as start_window,
            ):
                _delay, replaced_callback = prearm_loop.calls[-1]
                replaced_callback()
                start_window.assert_not_called()
            self.assertNotIn((prearm_plan.run_id, "on"), diagnostic_module._usage_windows_scheduled)

            for finish_lag_ms in (1, 7):
                with self.subTest(finish_lag_ms=finish_lag_ms):
                    finish_payload = {
                        **prearm_payload,
                        "run_id": str(finish_lag_ms) * 32,
                    }
                    finish_plan = parse_plan_payload(
                        _canonical_payload(finish_payload), expected_service="api",
                    )
                    finish_key = (finish_plan.run_id, "on")
                    finish_loop = FakeLoop()
                    finish_clock = {"now_ms": finish_plan.on_start_ms}
                    diagnostic_module._usage_windows_started.discard(finish_key)
                    try:
                        with (
                            patch.object(
                                diagnostic_module.time, "time_ns",
                                side_effect=lambda: finish_clock["now_ms"] * 1_000_000,
                            ),
                            patch.object(diagnostic_module.time, "process_time_ns", return_value=0),
                            patch.object(diagnostic_module.time, "monotonic_ns", return_value=0),
                            patch.object(diagnostic_module, "_effective_cpu_capacity", return_value=2.0),
                            patch.object(diagnostic_module, "_emit_cpu_diagnostic_message") as finish_emit,
                        ):
                            diagnostic_module._start_cpu_usage_window(
                                finish_plan, "on", finish_loop,
                            )
                            finish_clock["now_ms"] = finish_plan.on_end_ms + finish_lag_ms
                            with (
                                patch.object(
                                    diagnostic_module, "_read_process_plan_uncached",
                                    return_value=finish_plan,
                                ),
                                patch.object(
                                    diagnostic_module.time, "monotonic_ns",
                                    return_value=(20_000 + finish_lag_ms) * 1_000_000,
                                ),
                                patch.object(
                                    diagnostic_module.time, "process_time_ns",
                                    return_value=3_000_000_000,
                                ),
                            ):
                                finish_loop.calls[0][1]()
                            finish_emit.assert_called_once()
                            self.assertIn(
                                f"end_lag_ms={finish_lag_ms}",
                                finish_emit.call_args.args[0],
                            )
                            self.assertIn(
                                "timing_complete=true", finish_emit.call_args.args[0],
                            )
                    finally:
                        diagnostic_module._usage_windows_started.discard(finish_key)
        finally:
            diagnostic_module._usage_windows_started.difference_update(plan_keys)
            diagnostic_module._usage_windows_scheduled.difference_update(plan_keys)

    def test_capacity_api_usage_summary_requires_both_workers_in_both_phases(self) -> None:
        targets = {
            "api": [
                {"service": "api", "pid": 101, "start_ticks": 11, "invocation_id": "c" * 32},
                {"service": "api", "pid": 102, "start_ticks": 12, "invocation_id": "c" * 32},
            ],
            "web": [
                {"service": "web", "pid": 201, "start_ticks": 21, "invocation_id": "d" * 32},
            ],
        }
        for workload in (capacity_diagnostic.WORKLOAD, capacity_diagnostic.HTML_WORKLOAD):
            with self.subTest(workload=workload):
                plans = {
                    service: {
                        **_diagnostic_payload(service=service),
                        "workload": workload,
                        "targets": service_targets,
                    }
                    for service, service_targets in targets.items()
                }
                records: list[dict[str, str]] = []
                for service, service_targets in targets.items():
                    for target in service_targets:
                        for phase in ("off", "on"):
                            message = (
                                "cpu_diagnostic_usage "
                                f"service={service} run_id={'a' * 32} phase={phase} "
                                "window_ms=20000 cpu_ns=4000000000 "
                                "cpu_capacity_cpus=2.000000 start_lag_ms=10 "
                                "end_lag_ms=5 timing_complete=true"
                            )
                            records.append({
                                "MESSAGE": json.dumps({"message": message}) if service == "api" else message,
                                "_PID": str(target["pid"]),
                                "_SYSTEMD_UNIT": f"deadlock-{service}.service",
                                "_SYSTEMD_INVOCATION_ID": str(target["invocation_id"]),
                                "_SYSTEMD_CGROUP": f"/system.slice/deadlock-{service}.service",
                                "__REALTIME_TIMESTAMP": "1000000" if phase == "off" else "26000000",
                            })
                service_rows = {
                    service: [{**target} for target in service_targets]
                    for service, service_targets in targets.items()
                }

                def systemd_unit(service: str, *, timeout_seconds: int = 3) -> dict[str, str]:
                    self.assertEqual(timeout_seconds, 3)
                    return {
                        "ActiveState": "active",
                        "InvocationID": str(targets[service][0]["invocation_id"]),
                        "MainPID": "100",
                        "ControlGroup": f"/system.slice/deadlock-{service}.service",
                    }

                with (
                    patch.object(diagnostic_plan_tool, "_release_identity", return_value=("b" * 40, "release-bbbbbbbbbbbb")),
                    patch.object(diagnostic_plan_tool, "_systemd_unit", side_effect=systemd_unit),
                    patch.object(diagnostic_plan_tool, "_service_targets", side_effect=lambda service, _unit: service_rows[service]),
                    patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect={101: 11, 102: 12, 201: 21}.get),
                    patch.object(diagnostic_plan_tool, "_journal_rows", return_value=("complete", records)),
                ):
                    summary = diagnostic_plan_tool._usage_summary(plans)

                self.assertEqual(summary["usage_status"], "complete", summary)
                self.assertEqual(len(summary["usage_rows"]), 4)
                self.assertEqual(
                    [row["observed_targets"] for row in summary["usage_rows"]],
                    [2, 2, 1, 1],
                )
                self.assertTrue(all(row["timing_complete"] for row in summary["usage_rows"]))

    def test_cpu_plan_process_environment_is_allowlisted_and_identity_checked(self) -> None:
        marker = b"SENTINEL_PRIVATE_ENV_MUST_NOT_ESCAPE"
        valid_env = (
            b"INVOCATION_ID=" + b"f" * 32 + b"\0"
            b"PLATFORM_RUNTIME_SERVICE=api\0UNRELATED_SECRET=" + marker + b"\0"
        )

        def read_environment(raw: bytes) -> dict[str, bytes]:
            with (
                patch.object(diagnostic_plan_tool.os, "open", return_value=71),
                patch.object(
                    diagnostic_plan_tool.os, "read", side_effect=(raw, b""),
                ),
                patch.object(diagnostic_plan_tool.os, "close"),
            ):
                return diagnostic_plan_tool._read_process_environ(101)

        projected = read_environment(valid_env)
        self.assertEqual(
            projected,
            {
                "INVOCATION_ID": b"f" * 32,
                "PLATFORM_RUNTIME_SERVICE": b"api",
            },
        )
        self.assertNotIn(marker, b"\0".join(projected.values()))

        with self.subTest(identity="duplicate-allowlisted-marker"):
            with self.assertRaisesRegex(PlanError, "identity marker is duplicated"):
                read_environment(
                    b"INVOCATION_ID=" + b"f" * 32 + b"\0"
                    b"INVOCATION_ID=" + b"e" * 32 + b"\0"
                )

        with self.subTest(identity="missing-runtime-marker"):
            self.assertEqual(
                read_environment(b"INVOCATION_ID=" + b"f" * 32 + b"\0"),
                {"INVOCATION_ID": b"f" * 32},
            )

        with patch.object(diagnostic_plan_tool.os, "open", return_value=71), patch.object(
            diagnostic_plan_tool.os, "read", side_effect=OSError("private read detail")
        ), patch.object(diagnostic_plan_tool.os, "close") as close_fd:
            with self.assertRaises(OSError):
                diagnostic_plan_tool._read_process_environ(101)
            close_fd.assert_called_once_with(71)

        with patch.object(diagnostic_plan_tool.os, "open", return_value=71), patch.object(
            diagnostic_plan_tool.os, "read", side_effect=(b"x" * 6, b"")
        ), patch.object(diagnostic_plan_tool.os, "close") as close_fd:
            with self.assertRaisesRegex(PlanError, "environment exceeds bound"):
                diagnostic_plan_tool._read_process_environ(101, maximum=5)
            close_fd.assert_called_once_with(71)

        wrong_role_env = valid_env.replace(
            b"PLATFORM_RUNTIME_SERVICE=api", b"PLATFORM_RUNTIME_SERVICE=web"
        )
        missing_role_env = b"INVOCATION_ID=" + b"f" * 32 + b"\0"
        unit = {
            "ActiveState": "active",
            "InvocationID": "f" * 32,
            "MainPID": "999",
            "ControlGroup": "/system.slice/deadlock-api.service",
        }
        fake_stat = SimpleNamespace(st_uid=os.getuid(), st_dev=1, st_ino=2)
        for environment, refusal in (
            (wrong_role_env, "service process role mismatch"),
            (missing_role_env, "service process role mismatch"),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(diagnostic_plan_tool.Path, "read_text", return_value="101\n"),
                patch.object(diagnostic_plan_tool.Path, "stat", return_value=fake_stat),
                patch.object(diagnostic_plan_tool.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=os.getuid())),
                patch.object(diagnostic_plan_tool.os, "readlink", return_value="/usr/bin/python3"),
                patch.object(diagnostic_plan_tool, "_process_start_ticks", side_effect=(10, 10)),
                patch.object(diagnostic_plan_tool.os, "open", return_value=71),
                patch.object(diagnostic_plan_tool.os, "read", side_effect=(environment, b"")),
                patch.object(diagnostic_plan_tool.os, "close"),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                with self.assertRaisesRegex(PlanError, refusal) as caught:
                    diagnostic_plan_tool._service_targets("api", unit)
            self.assertNotIn(marker.decode("ascii"), str(caught.exception))
            self.assertNotIn(marker.decode("ascii"), stdout.getvalue() + stderr.getvalue())

    def test_cpu_plan_refusal_is_closed_and_cleanup_failure_preserves_primary(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(diagnostic_plan_tool, "_read_request", side_effect=PlanError("private detail")),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(diagnostic_plan_tool.main(["prepare-stdin"]), 2)
        self.assertEqual(stdout.getvalue(), "CPU_DIAGNOSTIC_PLAN status=refused class=PlanError\n")
        self.assertEqual(stderr.getvalue(), "")
        self.assertNotIn("private detail", stdout.getvalue() + stderr.getvalue())

        real_popen = subprocess.Popen

        def invoke_cleanup_child(raw_output: bytes, exit_code: int) -> tuple[int, bytes]:
            def fake_child(_command, **kwargs):
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                script = (
                    "import sys; sys.stdin.buffer.read(); "
                    f"sys.stdout.buffer.write({raw_output!r}); sys.exit({exit_code})"
                )
                return real_popen([sys.executable, "-c", script], **kwargs)

            captured = io.StringIO()
            with (
                patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(remote_dispatch.subprocess, "Popen", side_effect=fake_child),
                redirect_stdout(captured),
            ):
                status = remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                })
            return status, captured.getvalue().encode("ascii")

        private_child_output = b"PRIVATE_SENTINEL\n"
        dispatch_status, failure_line = invoke_cleanup_child(private_child_output, 0)
        self.assertEqual(dispatch_status, 2)
        self.assertTrue(failure_line.endswith(b"\n"))
        self.assertNotIn(b"PRIVATE_SENTINEL", failure_line)
        self.assertLessEqual(len(failure_line), remote_dispatch.CPU_DIAGNOSTIC_FAILURE_CAP)
        failure_detail = cpu_pair._decode_cpu_plan_failure(failure_line)
        self.assertEqual(failure_detail, {
            "schema": 1, "stage": "response_summary", "child_return_code": 0,
            "child_stdout_shape": "single_line", "child_stdout_bytes": len(private_child_output),
        })
        self.assertEqual(remote_dispatch.CPU_DIAGNOSTIC_FAILURE_STAGES, cpu_pair.CPU_PLAN_FAILURE_STAGES)
        self.assertEqual(cpu_pair.CPU_PLAN_FAILURE_STAGES, frozenset({
            "helper_spawn", "helper_io", "helper_timeout", "helper_output_limit",
            "unrecognized_rc2", "inner_exit", "response_framing", "response_parse",
            "response_summary", "usage_rows", "usage_aggregate", "profile_rows",
            "profile_categories", "profile_function_details", "profile_aggregate",
            "memory_rows", "memory_metrics",
            "memory_aggregate", "cgroup_aggregate", "summary_bound",
        }))
        self.assertIsNone(cpu_pair._decode_cpu_plan_failure(
            failure_line.replace(b'"schema":1', b'"schema":true')
        ))
        for raw_output, exit_code, expected_stage in (
            (b"PRIVATE_SENTINEL\n", 2, "unrecognized_rc2"),
            (b"PRIVATE_SENTINEL", 7, "inner_exit"),
            (b"no newline", 0, "response_framing"),
            (b"wrong response prefix\n", 0, "response_summary"),
            (b"CPU_DIAGNOSTIC_PLAN {broken}\n", 0, "response_parse"),
        ):
            status, line = invoke_cleanup_child(raw_output, exit_code)
            self.assertEqual(status, 2)
            parsed = cpu_pair._decode_cpu_plan_failure(line)
            self.assertIsNotNone(parsed)
            self.assertEqual(parsed["stage"], expected_stage)
        output_limit_status, output_limit_line = invoke_cleanup_child(
            b"X" * (remote_dispatch.CPU_DIAGNOSTIC_OUTPUT_CAP + 1), 0,
        )
        self.assertEqual(output_limit_status, 2)
        output_limit_detail = cpu_pair._decode_cpu_plan_failure(output_limit_line)
        self.assertEqual(output_limit_detail["stage"], "helper_output_limit")
        self.assertEqual(
            output_limit_detail["child_stdout_bytes"],
            remote_dispatch.CPU_DIAGNOSTIC_OUTPUT_CAP + 1,
        )
        self.assertNotIn(b"X" * 256, output_limit_line)

        class FakePipe:
            def __init__(self, *, fail_write: bool = False):
                self.fail_write = fail_write

            def write(self, _data):
                if self.fail_write:
                    raise BrokenPipeError
                return 1

            def flush(self):
                return None

            def close(self):
                return None

            def fileno(self):
                return 91

        class FakeSelector:
            def register(self, *_args):
                return None

            def select(self, _timeout):
                return []

            def close(self):
                return None

        class FakeProcess:
            pid = 100

            def __init__(self, *, fail_write: bool = False):
                self.stdin = FakePipe(fail_write=fail_write)
                self.stdout = FakePipe()

            def poll(self):
                return None

        def invoke_fake_process(process, *, monotonic_values=()):
            captured = io.StringIO()
            with (
                patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                patch.object(remote_dispatch.subprocess, "Popen", return_value=process),
                patch.object(remote_dispatch, "_terminate_process_group"),
                patch.object(remote_dispatch.os, "set_blocking"),
                patch.object(remote_dispatch.selectors, "DefaultSelector", FakeSelector),
                patch.object(remote_dispatch.time, "monotonic", side_effect=monotonic_values),
                redirect_stdout(captured),
            ):
                status = remote_dispatch._run_cpu_diagnostic_plan({
                    "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
                })
            return status, captured.getvalue().encode("ascii")

        io_status, io_line = invoke_fake_process(FakeProcess(fail_write=True))
        self.assertEqual(io_status, 2)
        self.assertEqual(cpu_pair._decode_cpu_plan_failure(io_line)["stage"], "helper_io")
        timeout_status, timeout_line = invoke_fake_process(
            FakeProcess(), monotonic_values=(0.0, 31.0),
        )
        self.assertEqual(timeout_status, 2)
        timeout_detail = cpu_pair._decode_cpu_plan_failure(timeout_line)
        self.assertEqual(timeout_detail["stage"], "helper_timeout")
        self.assertIsNone(timeout_detail["child_return_code"])

        spawn_stdout = io.StringIO()
        with (
            patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
            patch.object(remote_dispatch.subprocess, "Popen", side_effect=OSError("PRIVATE_PATH")),
            redirect_stdout(spawn_stdout),
        ):
            self.assertEqual(remote_dispatch._run_cpu_diagnostic_plan({
                "operation": "cleanup", "schema": 1, "run_id": "a" * 32,
            }), 2)
        self.assertEqual(cpu_pair._decode_cpu_plan_failure(
            spawn_stdout.getvalue().encode("ascii")
        ), {
            "schema": 1, "stage": "helper_spawn", "child_return_code": None,
            "child_stdout_shape": "none", "child_stdout_bytes": 0,
        })
        self.assertNotIn("PRIVATE_PATH", spawn_stdout.getvalue())

        with tempfile.TemporaryDirectory() as temporary:
            ssh_dir = Path(temporary)
            config_path = ssh_dir / "config"
            key_path = ssh_dir / "id_ed25519"
            config_path.write_text("synthetic ssh config", encoding="ascii")
            key_path.write_text("synthetic key", encoding="ascii")
            real_ssh_popen = subprocess.Popen

            def run_ssh_result(stdout_bytes: bytes, exit_code: int):
                def fake_ssh(_command, **kwargs):
                    script = (
                        "import sys; sys.stdin.buffer.read(); "
                        f"sys.stdout.buffer.write({stdout_bytes!r}); sys.exit({exit_code})"
                    )
                    return real_ssh_popen([sys.executable, "-c", script], **kwargs)

                lifecycle = {}
                with patch.object(cpu_pair.subprocess, "Popen", side_effect=fake_ssh):
                    result = cpu_pair._ssh_plan(
                        Namespace(), "example.test", "tester", config_path, key_path,
                        {"operation": "cleanup"}, lifecycle,
                        allow_noop_cleanup=True,
                    )
                return result, lifecycle

            parsed_result, parsed_lifecycle = run_ssh_result(
                failure_line, 2,
            )
            self.assertEqual(parsed_result, (False, None, None))
            self.assertEqual(parsed_lifecycle["plan_cleanup_status"], "bad_protocol")
            self.assertEqual(parsed_lifecycle["plan_cleanup_failure_detail"], failure_detail)
            self.assertEqual(parsed_lifecycle["cleanup_transport"]["stdout_shape"], "failure_marker")
            legacy_result, legacy_lifecycle = run_ssh_result(b"", 2)
            self.assertEqual(legacy_result, (False, None, None))
            self.assertEqual(legacy_lifecycle["plan_cleanup_status"], "bad_protocol")
            self.assertIsNone(legacy_lifecycle["plan_cleanup_failure_detail"])
            malformed_result, malformed_lifecycle = run_ssh_result(
                failure_line.replace(b'"stage":"response_summary"', b'"stage":"unknown"'), 2,
            )
            self.assertEqual(malformed_result, (False, None, None))
            self.assertEqual(malformed_lifecycle["plan_cleanup_status"], "bad_protocol")
            self.assertIsNone(malformed_lifecycle["plan_cleanup_failure_detail"])

        failure_report = {
            "status": "incomplete", "plan_cleanup_status": "bad_protocol",
            "plan_cleanup_failure_detail": failure_detail,
        }
        failure_public = cpu_pair._public_report(failure_report)
        self.assertEqual(failure_public["plan_cleanup_failure_detail"], failure_detail)
        with self.assertRaises(cpu_pair.PairError):
            cpu_pair._public_report({
                **failure_report, "status": "complete", "diagnostic_credit": True,
            })

        self.assertEqual(
            capacity_diagnostic._project_cpu_plan_failure_detail(failure_detail),
            failure_detail,
        )
        for section_stage in (
            "response_summary", "usage_rows", "usage_aggregate", "profile_rows",
            "profile_categories", "profile_aggregate", "memory_rows", "memory_metrics",
            "memory_aggregate", "cgroup_aggregate",
        ):
            section_detail = {
                "schema": 1, "stage": section_stage, "child_return_code": 0,
                "child_stdout_shape": "single_line", "child_stdout_bytes": 1,
            }
            section_line = (
                remote_dispatch.CPU_DIAGNOSTIC_FAILURE_PREFIX
                + json.dumps(section_detail, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode("ascii")
            self.assertEqual(cpu_pair._decode_cpu_plan_failure(section_line), section_detail)
        self.assertIsNone(cpu_pair._project_cpu_plan_failure_detail({
            "schema": 1, "stage": "helper_io", "child_return_code": None,
            "child_stdout_shape": "malformed", "child_stdout_bytes": 32_769,
        }))
        self.assertIsNone(capacity_diagnostic._project_cpu_plan_failure_detail({
            **failure_detail, "untrusted": "private",
        }))
        receipt = capacity_diagnostic._parent_failure_receipt(
            error_class="ValueError", stage="remote_plan_prepare",
            source_sha="a" * 40, app_target_sha="b" * 40,
            external_run_id="12345", external_run_attempt="1", run_id="c" * 32,
            profile_digest_value=capacity_diagnostic.profile_digest(8),
            manifest_sha256="d" * 64, manifest_bytes=128, concurrency=8,
            prepare_lifecycle={
                "plan_prepare_status": "prepared", "plan_prepare_refusal_class": "none",
                "prepare_transport": {
                    "stage": "complete", "return_code": 0,
                    "stdout_shape": "prepared_marker", "child_state": "reaped",
                },
            },
            cleanup_lifecycle={
                "plan_cleanup_status": "bad_protocol", "plan_cleanup_refusal_class": "none",
                "plan_cleanup_failure_detail": failure_detail,
                "cleanup_transport": {
                    "stage": "protocol", "return_code": 2,
                    "stdout_shape": "failure_marker", "child_state": "reaped",
                },
            },
            cleanup_ok=False,
        )
        self.assertEqual(receipt["plan_cleanup_failure_detail"], failure_detail)
        self.assertIsNotNone(capacity_diagnostic._project_parent_failure_receipt(receipt))
        invalid_success_receipt = {
            **receipt, "plan_cleanup_status": "complete", "remote_plan_cleanup": "complete",
        }
        self.assertIsNone(capacity_diagnostic._project_parent_failure_receipt(invalid_success_receipt))

        startup_failure = {
            "status": "incomplete", "failure_stage": "unknown", "failure_code": "unknown",
            "plan_prepare_status": "prepared", "plan_cleanup_status": "not_attempted",
        }
        cpu_pair._attach_supervisor_evidence(startup_failure, SimpleNamespace(
            worker_started=True,
            startup_failure_stage="namespace_ready_write",
            namespace_ready_failure_stage="namespace_ready_write",
            namespace_post_ready_failure_stage=None,
            watchdog_startup_failure_stage=None,
            report={"runtime_budget": {
                "phase": "supervisor", "report_error": "NamespaceIntegrityError",
            }},
        ))
        startup_public = cpu_pair._public_report(startup_failure)
        self.assertTrue(startup_public["supervisor_process_started"])
        self.assertEqual(
            startup_public["supervisor_startup_failure_stage"], "namespace_ready_write",
        )
        self.assertEqual(
            startup_public["supervisor_namespace_ready_failure_stage"],
            "namespace_ready_write",
        )
        self.assertEqual(
            startup_public["supervisor_report_error_class"], "NamespaceIntegrityError",
        )
        self.assertEqual(startup_public["supervisor_report_phase"], "supervisor")
        self.assertNotIn("report_error", startup_public)

        failure_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
            {
                "status": "incomplete", "passed": False,
                "namespace_closed": False, "remote_plan_cleanup": "failed",
                "plan_cleanup_status": "bad_protocol",
                "runner_headroom": {"status": "unknown", "reason": "runner_snapshot_unavailable"},
            },
            args=Namespace(
                source_sha="a" * 40, app_target_sha="b" * 40,
                external_run_id="12345", external_run_attempt="1",
                concurrency=8, workload=capacity_diagnostic.WORKLOAD,
            ),
            stage_state={
                "cleanup_lifecycle": {
                    "plan_cleanup_status": "bad_protocol",
                    "plan_cleanup_failure_detail": failure_detail,
                    "cleanup_transport": {
                        "stage": "protocol", "return_code": 2,
                        "stdout_shape": "failure_marker", "child_state": "reaped",
                    },
                },
            },
        )
        self.assertEqual(failure_fingerprint["cleanup"]["failure_detail"], failure_detail)
        self.assertFalse(failure_fingerprint["diagnostic_credit"])

        report = {
            "status": "incomplete",
            "failure_stage": "preflight",
            "failure_code": "ssh_preflight_failed",
            "plan_cleanup_status": "refused",
        }
        cpu_pair._record_plan_cleanup_failure(report)
        self.assertEqual(report["failure_stage"], "preflight")
        self.assertEqual(report["failure_code"], "ssh_preflight_failed")
        self.assertEqual(report["plan_cleanup_failure_code"], "plan_refused")
        public = cpu_pair._public_report(report)
        self.assertEqual(public["plan_cleanup_status"], "refused")
        self.assertEqual(public["plan_cleanup_failure_code"], "plan_refused")
        self.assertEqual(public["failure_code"], "ssh_preflight_failed")

        initial = {
            "schema": 1, "workload": cpu_pair.WORKLOAD,
            "fixture_kind": "cpu_diagnostic_only_v1", "source_sha": "a" * 40,
            "app_target_sha": "a" * 40, "external_run_id": "123", "external_run_attempt": "1",
            "status": "incomplete", "failure_stage": "unknown", "failure_code": "unknown",
            "capacity_slo_credit": False, "diagnostic_credit": False,
            "fixture_manifest_sha256": "b" * 64, "input_handoff_sha256": "c" * 64,
            "source_binding_sha256": None, "plan_cleanup": "unknown",
            "plan_prepare_status": "prepared", "plan_prepare_refusal_class": "none",
            "plan_cleanup_status": "not_attempted", "plan_cleanup_refusal_class": "none",
            "plan_cleanup_failure_code": "none", "namespace_closed": False,
            "ssh_material_safe_to_remove": False, "ssh_material_binding": None,
            "result": None,
        }
        child = {
            "status": "complete", "warmup": {}, "off": {}, "on": {},
            "capture_complete": True, "all_expected_statuses": True,
            "quality_gate": {"status": "passed"},
        }
        cpu_pair._merge_supervisor_report(
            initial, closed=True, valid_child=True,
            worker_result=SimpleNamespace(returncode=0, reason="none"),
            child_report=child, fixture_kind="cpu_diagnostic_only_v1",
            expected_tournaments=1, expected_users=14,
            expected_users_per_tournament=14, actor_payload_bytes=512,
        )
        initial["plan_cleanup"] = "complete"
        initial["plan_cleanup_status"] = "complete"
        sanitized = cpu_pair._public_report(initial)
        self.assertEqual(sanitized["plan_prepare_status"], "prepared")
        self.assertEqual(sanitized["plan_cleanup_status"], "complete")

        failed_worker = {
            **initial,
            "failure_stage": "unknown", "failure_code": "unknown",
            "plan_cleanup_status": "not_attempted",
        }
        cpu_pair._merge_supervisor_report(
            failed_worker, closed=True, valid_child=False,
            worker_result=SimpleNamespace(returncode=1, reason="worker_report_invalid"),
            child_report=None, fixture_kind="cpu_diagnostic_only_v1",
            expected_tournaments=1, expected_users=14,
            expected_users_per_tournament=14, actor_payload_bytes=512,
        )
        failed_worker["plan_cleanup_status"] = "refused"
        cpu_pair._record_plan_cleanup_failure(failed_worker)
        failed_public = cpu_pair._public_report(failed_worker)
        self.assertEqual(failed_public["failure_stage"], "supervisor")
        self.assertEqual(failed_public["failure_code"], "worker_failed")
        self.assertEqual(failed_public["plan_cleanup_failure_code"], "plan_refused")
        self.assertEqual(failed_public["plan_prepare_status"], "prepared")

        # Drive the real CLI parent path: a typed prepare refusal followed by
        # a cleanup refusal must retain the original preflight classification
        # in the final sanitized JSON, without leaking either remote detail.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.chmod(root, 0o700)
            manifest_path = root / "manifest.json"
            manifest_path.write_bytes(b"fixture manifest bytes\n")
            os.chmod(manifest_path, 0o600)
            handoff_path = root / "handoff.json"
            handoff_path.write_text(json.dumps({
                "schema": 1,
                "confirmation": "RUN-PRODUCTION-CPU-DIAGNOSTIC",
                "target_sha": "a" * 40,
                "control_email": "operator@example.test",
                "setup_concurrency": "8",
                "run_id": "123",
                "profile": "external-vote",
                "tournament_count": "1",
                "users_per_tournament": "14",
                "timeout_diagnostics": "false",
                "fixture_kind": "cpu_diagnostic_only_v1",
            }, sort_keys=True, separators=(",", ":")), encoding="ascii")
            os.chmod(handoff_path, 0o600)
            ssh_dir = root / "external-ssh"
            ssh_dir.mkdir(mode=0o700)
            for name, content in (
                ("config", b"ssh config"),
                ("id_ed25519", b"private key"),
                ("known_hosts", b"host key"),
            ):
                path = ssh_dir / name
                path.write_bytes(content)
                os.chmod(path, 0o600)
            report_path = root / "report.json"
            manifest = {
                "runner_sha": "a" * 40,
                "app_target_sha": "a" * 40,
                "source_binding": None,
                "source_binding_sha256": None,
                "origin": "https://old-sparky.com",
                "session_cookie_name": "session",
                "csrf_cookie_name": "csrf",
                "tournaments": [{"slug": "cpu-fixture", "user_count": 14}],
            }
            users = [SimpleNamespace(
                tournament_slug="cpu-fixture",
                session_token=f"s{index:031d}",
                csrf_token=f"c{index:042d}.{'a' * 64}",
            ) for index in range(14)]
            def fake_plan(_args, _host, _user, _config, _key, payload, lifecycle, **_kwargs):
                lifecycle["closed"] = True
                lifecycle["mux_off_enforced"] = True
                lifecycle["last_command_returned"] = True
                if payload["operation"] == "prepare":
                    lifecycle["plan_prepare_status"] = "refused"
                    lifecycle["plan_prepare_refusal_class"] = "PlanError"
                    lifecycle["prepare_transport"] = {
                        "stage": "complete", "return_code": 2,
                        "stdout_shape": "refusal_marker", "child_state": "reaped",
                    }
                else:
                    lifecycle["plan_cleanup_status"] = "refused"
                    lifecycle["plan_cleanup_refusal_class"] = "OSError"
                    lifecycle["cleanup_transport"] = {
                        "stage": "complete", "return_code": 2,
                        "stdout_shape": "refusal_marker", "child_state": "reaped",
                    }
                return False, None, None

            argv = [
                "parent", "--manifest", str(manifest_path),
                "--input-handoff", str(handoff_path), "--report", str(report_path),
                "--source-sha", "a" * 40, "--app-target-sha", "a" * 40,
                "--external-run-id", "123", "--external-run-attempt", "1",
                "--fixture-kind", "cpu_diagnostic_only_v1",
                "--ssh-config", str(ssh_dir / "config"),
                "--ssh-key", str(ssh_dir / "id_ed25519"),
            ]
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(cpu_pair.external_load, "load_manifest_bytes", return_value=(manifest, users)),
                patch.object(cpu_pair, "_ssh_plan", side_effect=fake_plan),
                patch.object(cpu_pair, "_wait_past"),
                patch.object(cpu_pair, "_restore_hidden_ssh_material"),
                patch.dict(os.environ, {"PROD_SSH_HOST": "example.test", "PROD_SSH_USER": "deploy"}),
                redirect_stdout(stdout), redirect_stderr(stderr),
            ):
                self.assertEqual(cpu_pair.main(argv), 2)
            public = json.loads(report_path.read_text(encoding="ascii"))
            self.assertEqual(public["failure_stage"], "preflight")
            self.assertEqual(public["failure_code"], "ssh_preflight_failed")
            self.assertEqual(public["plan_prepare_status"], "refused")
            self.assertEqual(public["plan_prepare_refusal_class"], "PlanError")
            self.assertEqual(public["plan_cleanup_status"], "refused")
            self.assertEqual(public["plan_cleanup_refusal_class"], "OSError")
            self.assertEqual(public["plan_cleanup_failure_code"], "plan_refused")
            self.assertEqual(public["ssh_prepare_transport"], {
                "stage": "complete", "return_code": 2,
                "stdout_shape": "refusal_marker", "child_state": "reaped",
            })
            self.assertEqual(
                cpu_pair._public_ssh_transport({
                    "stage": "transport_failed", "return_code": -9,
                    "stdout_shape": "none", "child_state": "reaped",
                }),
                {
                    "stage": "transport_failed", "return_code": -9,
                    "stdout_shape": "none", "child_state": "reaped",
                },
            )
            self.assertIsNone(cpu_pair._public_ssh_transport({
                "stage": "complete", "return_code": True,
                "stdout_shape": "single_line", "child_state": "reaped",
            })["return_code"])
            self.assertTrue(public["ssh_material_safe_to_remove"])
            lifecycle_path = root / "ssh-lifecycle.json"
            lifecycle_receipt = json.loads(lifecycle_path.read_text(encoding="ascii"))
            self.assertIs(lifecycle_receipt["material_hidden"], False)
            cpu_pair._validate_ssh_lifecycle_receipt(
                lifecycle_path,
                expected={
                    "source_sha": "a" * 40, "run_id": "123", "attempt": "1",
                    "config_dir_dev": ssh_dir.stat().st_dev,
                    "config_dir_ino": ssh_dir.stat().st_ino,
                },
            )
            self.assertFalse(public["capacity_slo_credit"])
            self.assertFalse(public["diagnostic_credit"])
            self.assertNotIn("operator@example.test", report_path.read_text(encoding="ascii"))
            self.assertNotIn("private key", report_path.read_text(encoding="ascii"))
            self.assertNotIn("root plan prepare failed", stdout.getvalue() + stderr.getvalue())

        def cleanup_fixture(
            services: tuple[str, ...], *, summary_raises: bool = False,
            workload: str = cpu_pair.WORKLOAD,
        ) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as temporary_dir:
                plan_dir = Path(temporary_dir)
                for service in services:
                    plan = {
                        "schema": 1,
                        "run_id": "d" * 32,
                        "source_sha": "e" * 40,
                        "release_slug": "release-eeeeeeeeeeee",
                        "workload": workload,
                        "off_start_ms": 1,
                        "off_end_ms": 1,
                        "on_start_ms": 1,
                        "on_end_ms": 1,
                        "expires_at_ms": diagnostic_plan_tool._plan_expiry_ms(1, workload),
                        "targets": [{
                            "service": service,
                            "pid": 123,
                            "start_ticks": 456,
                            "invocation_id": "f" * 32,
                        }],
                    }
                    path = plan_dir / diagnostic_plan_tool.PLAN_NAMES[service]
                    path.write_bytes(diagnostic_plan_tool._canonical_json(plan))
                    os.chmod(path, 0o440)

                def open_plan_dir(*, create: bool) -> int:
                    self.assertFalse(create)
                    return os.open(plan_dir, os.O_RDONLY | os.O_DIRECTORY)

                def read_plan(_directory_fd: int, name: str, maximum: int):
                    self.assertIn(name, diagnostic_plan_tool.PLAN_NAMES.values())
                    self.assertEqual(maximum, diagnostic_plan_tool.MAX_PLAN_BYTES)
                    path = plan_dir / name
                    raw = path.read_bytes()
                    self.assertLessEqual(len(raw), maximum)
                    return raw, os.stat(path, follow_symlinks=False)

                patches = [
                    patch.object(diagnostic_plan_tool.os, "geteuid", return_value=0),
                    patch.object(
                        diagnostic_plan_tool,
                        "_validate_plan_directory",
                        side_effect=open_plan_dir,
                    ),
                    patch.object(
                        diagnostic_plan_tool,
                        "_read_bounded_at",
                        side_effect=read_plan,
                    ),
                    patch.object(
                        diagnostic_plan_tool.grp,
                        "getgrnam",
                        side_effect=lambda name: SimpleNamespace(
                            gr_gid=os.stat(
                                plan_dir
                                / diagnostic_plan_tool.PLAN_NAMES[
                                    name.removeprefix("oldsparky-")
                                ]
                            ).st_gid
                        ),
                    ),
                ]
                if summary_raises:
                    patches.append(
                        patch.object(
                            diagnostic_plan_tool,
                            "_usage_summary",
                            side_effect=RuntimeError("bounded summary unavailable"),
                        )
                    )
                with patches[0], patches[1], patches[2], patches[3]:
                    if summary_raises:
                        with patches[4]:
                            result = diagnostic_plan_tool.cleanup(
                                Namespace(run_id="d" * 32)
                            )
                    else:
                        result = diagnostic_plan_tool.cleanup(
                            Namespace(run_id="d" * 32)
                        )
                self.assertFalse(
                    any(
                        (plan_dir / name).exists()
                        for name in diagnostic_plan_tool.PLAN_NAMES.values()
                    )
                )
                return result

        def cleanup_dispatch_roundtrip(
            cleanup_result: dict[str, object],
            *, expected_dispatch_status: int = 0,
            forbidden_output: bytes | None = None,
            expected_workload: str = cpu_pair.WORKLOAD,
        ) -> dict[str, object] | None:
            """Run producer output through dispatcher and outer closed decoder."""
            with tempfile.TemporaryDirectory() as temporary_dir:
                root = Path(temporary_dir)
                fake_sudo = root / "sudo-fixture"
                helper_line = (
                    "CPU_DIAGNOSTIC_PLAN "
                    + json.dumps({
                        "status": "expired_plans_removed", **cleanup_result,
                    }, sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
                fake_sudo.write_text(
                    f"#!{sys.executable}\n"
                    "import sys\n"
                    "sys.stdin.buffer.read()\n"
                    f"sys.stdout.buffer.write({helper_line.encode('ascii')!r})\n",
                    encoding="ascii",
                )
                fake_sudo.chmod(0o700)
                dispatcher_stdout = io.StringIO()
                with (
                    patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                    patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                    redirect_stdout(dispatcher_stdout),
                ):
                    dispatch_status = remote_dispatch._run_cpu_diagnostic_plan({
                        "operation": "cleanup", "schema": 1, "run_id": "d" * 32,
                    })
                self.assertEqual(
                    dispatch_status, expected_dispatch_status, dispatcher_stdout.getvalue(),
                )
                if expected_dispatch_status != 0:
                    failure_line = dispatcher_stdout.getvalue().encode("ascii")
                    self.assertTrue(failure_line.startswith(b"CPU_DIAGNOSTIC_PLAN_FAILURE "))
                    self.assertTrue(failure_line.endswith(b"\n"))
                    failure_detail = cpu_pair._decode_cpu_plan_failure(failure_line)
                    self.assertIsNotNone(failure_detail)
                    if forbidden_output is not None:
                        self.assertNotIn(forbidden_output, failure_line)
                    return failure_detail
                projected_line = dispatcher_stdout.getvalue().encode("ascii").strip()
                prefix = b"CPU_DIAGNOSTIC_PLAN "
                self.assertTrue(projected_line.startswith(prefix))
                projected = cpu_pair._decode_canonical(
                    projected_line[len(prefix):], cap=cpu_pair.ROOT_USAGE_OUTPUT_CAP,
                )
                validated = cpu_pair._validate_usage_summary(
                    projected, expected_workload=expected_workload,
                    allow_noop_cleanup=True,
                )
                self.assertIsNotNone(validated)
                return validated

        empty_cleanup = cleanup_fixture(())
        empty_validated = cleanup_dispatch_roundtrip(empty_cleanup)
        self.assertEqual(empty_cleanup["service_count"], 0)
        self.assertEqual(empty_validated["service_count"], 0)
        partial_cleanup = cleanup_fixture(("api",))
        self.assertEqual(partial_cleanup["service_count"], 1)
        self.assertEqual(partial_cleanup["usage_status"], "unavailable")
        validated_partial = cleanup_dispatch_roundtrip(partial_cleanup)
        self.assertEqual(validated_partial["service_count"], 1)
        self.assertIsNone(cpu_pair._usage_delta_percentage_points(validated_partial))
        typed_capacity_workload = diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD
        typed_capacity_cleanup = cleanup_fixture(
            ("api", "web"), workload=typed_capacity_workload,
        )
        validated_typed_capacity_cleanup = cleanup_dispatch_roundtrip(
            typed_capacity_cleanup, expected_workload=typed_capacity_workload,
        )
        self.assertEqual(
            validated_typed_capacity_cleanup["workload"], typed_capacity_workload,
        )

        fallback_cleanup = cleanup_fixture(("api", "web"), summary_raises=True)
        self.assertEqual(fallback_cleanup["service_count"], 2)
        self.assertEqual(fallback_cleanup["profile_status"], "incomplete")
        validated_fallback = cleanup_dispatch_roundtrip(fallback_cleanup)
        self.assertEqual(validated_fallback["profile_status"], "incomplete")
        self.assertTrue(
            all(
                row[field] is None
                for row in validated_fallback["profile_rows"]
                for field in (
                    "start_lag_ms_min", "start_lag_ms_max", "elapsed_ms_min",
                    "elapsed_ms_max", "end_lag_ms_min", "end_lag_ms_max",
                )
            )
        )
        partial_pair_as_single = {
            "status": "expired_plans_removed",
            **fallback_cleanup,
            "service_count": 1,
        }
        self.assertTrue(partial_pair_as_single["usage_rows"])
        self.assertIsNone(cpu_pair._validate_usage_summary(partial_pair_as_single))
        failed_partial_cleanup = cleanup_dispatch_roundtrip(
            partial_pair_as_single, expected_dispatch_status=2,
        )
        self.assertEqual(failed_partial_cleanup["stage"], "response_summary")
        self.assertEqual(failed_partial_cleanup["child_return_code"], 0)
        self.assertEqual(failed_partial_cleanup["child_stdout_shape"], "single_line")

        complete_pair_as_single = json.loads(json.dumps(fallback_cleanup))
        complete_pair_as_single["usage_status"] = "complete"
        complete_pair_as_single["usage_reason"] = "none"
        for row in complete_pair_as_single["usage_rows"]:
            row.update({
                "observed_targets": row["expected_targets"],
                "event_count": row["expected_targets"],
                "cpu_ns": 1_000_000_000,
                "window_ms_min": 20_000,
                "window_ms_max": 20_000,
                "start_lag_ms_min": 0,
                "start_lag_ms_max": 0,
                "end_lag_ms_min": 0,
                "end_lag_ms_max": 0,
                "duplicate_count": 0,
                "timing_complete": True,
            })
        complete_pair_as_single["profile_status"] = "complete"
        complete_pair_as_single["profile_reason"] = "none"
        complete_pair_as_single["profile_rejections"] = _profile_rejections("complete")
        for row in complete_pair_as_single["profile_rows"]:
            row.update({
                "observed_targets": row["expected_targets"],
                "event_count": row["expected_targets"],
                "start_lag_ms_min": 0,
                "start_lag_ms_max": 0,
                "elapsed_ms_min": 20_000,
                "elapsed_ms_max": 20_000,
                "end_lag_ms_min": 0,
                "end_lag_ms_max": 0,
                "total_cpu_us": 100,
                "sample_count": 1 if row["service"] == "web" else None,
                "categories": [{
                    "category": "other", "cpu_us": 100, "observations": 1,
                }],
                "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                     "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
            })
        self.assertIsNotNone(cpu_pair._validate_usage_summary({
            "status": "expired_plans_removed",
            **complete_pair_as_single,
            "service_count": 2,
        }))
        complete_pair_as_single["service_count"] = 1
        malformed_complete_single = {
            "status": "expired_plans_removed", **complete_pair_as_single,
        }
        self.assertIsNone(cpu_pair._validate_usage_summary(malformed_complete_single))
        malformed_complete_single["private_detail"] = "PRIVATE_CLEANUP_SENTINEL"
        failed_complete_cleanup = cleanup_dispatch_roundtrip(
            malformed_complete_single, expected_dispatch_status=2,
            forbidden_output=b"PRIVATE_CLEANUP_SENTINEL",
        )
        self.assertEqual(failed_complete_cleanup["stage"], "response_summary")
        self.assertEqual(failed_complete_cleanup["child_return_code"], 0)
        self.assertEqual(failed_complete_cleanup["child_stdout_shape"], "single_line")

    def test_api_release_identity_uses_real_released_platform_layout(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        with tempfile.TemporaryDirectory() as temporary_dir:
            release_root = Path(temporary_dir) / "releases" / "release-bbbbbbbbbbbb"
            module_path = (
                release_root / "python_packages" / "platform_infra"
                / "performance_diagnostic.py"
            )
            module_path.parent.mkdir(parents=True)
            module_path.write_text("# fixture module path\n", encoding="ascii")
            (release_root / "RELEASE.json").write_text(
                json.dumps({
                    "source_git_commit": "b" * 40,
                    "release_slug": "release-bbbbbbbbbbbb",
                }),
                encoding="ascii",
            )
            # A wrong ancestor receipt must not be accepted as a fallback.
            (release_root.parent / "RELEASE.json").write_text(
                json.dumps({
                    "source_git_commit": "c" * 40,
                    "release_slug": "release-cccccccccccc",
                }),
                encoding="ascii",
            )
            release_info = (release_root / "RELEASE.json").stat()
            original_fstat = diagnostic_module.os.fstat

            def fstat_with_uid(fd: int, uid: int):
                observed = original_fstat(fd)
                if (observed.st_dev, observed.st_ino) != (
                    release_info.st_dev,
                    release_info.st_ino,
                ):
                    return observed
                fields = list(observed)
                fields[4] = uid
                return diagnostic_module.os.stat_result(fields)

            with patch.object(diagnostic_module, "__file__", str(module_path)):
                with patch.object(
                    diagnostic_module.os,
                    "fstat",
                    side_effect=lambda fd: fstat_with_uid(fd, 0),
                ):
                    self.assertEqual(
                        diagnostic_module._read_release_identity(),
                        ("b" * 40, "release-bbbbbbbbbbbb"),
                    )
                with patch.object(
                    diagnostic_module.os,
                    "fstat",
                    side_effect=lambda fd: fstat_with_uid(fd, 1),
                ):
                    self.assertIsNone(diagnostic_module._read_release_identity())


    def test_diagnostic_plan_rejects_other_service_duplicate_keys_and_long_window(self) -> None:
        with self.assertRaises(ValueError):
            parse_plan_payload(_canonical_payload(_diagnostic_payload(service="web")), expected_service="api")
        duplicate = b'{"schema":1,"schema":1}\n'
        with self.assertRaises(ValueError):
            parse_plan_payload(duplicate, expected_service="api")
        oversized_window = _diagnostic_payload()
        oversized_window["expires_at_ms"] = 61_001
        with self.assertRaises(ValueError):
            parse_plan_payload(_canonical_payload(oversized_window), expected_service="api")
        mismatched_expiry = _diagnostic_payload()
        mismatched_expiry["expires_at_ms"] = mismatched_expiry["on_end_ms"] + 1
        with self.assertRaises(ValueError):
            parse_plan_payload(_canonical_payload(mismatched_expiry), expected_service="api")

    def test_html_request_perf_capture_requires_typed_plan_on_window_and_matching_ids(self) -> None:
        from python_packages.platform_infra.performance_diagnostic import (
            WORKLOAD_HTML_SSR_CAPACITY_120S,
            WORKLOAD_HTML_SSR_CPU_PROFILE_20S,
        )

        payload = _diagnostic_payload()
        payload["run_id"] = "0123456789abcdef0123456789abcdef"
        payload.update({
            "workload": WORKLOAD_HTML_SSR_CAPACITY_120S,
            "off_start_ms": 1_000,
            "off_end_ms": 21_000,
            "on_start_ms": 26_000,
            "on_end_ms": 146_000,
            "expires_at_ms": 161_000,
        })
        plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
        headers = [
            (b"x-platform-ssr-trace", b"0123456789abcdef0123456789abcdef"),
            (b"x-platform-ssr-request-id", b"00000000000000000000000000000002"),
            (b"x-request-id", b"00000000000000000000000000000002"),
            (b"x-platform-ssr-request-start-ms", b"26001"),
        ]
        for path in (
            "/api/v1/auth/bootstrap",
            "/api/v1/tournaments/safe-slug/workspace",
        ):
            scope = {"type": "http", "method": "GET", "path": path, "headers": headers}
            self.assertEqual(
                authorize_html_request_perf_capture(scope, plan=plan, now_ms=26_001),
                (plan, "on", True),
            )
        for duplicated_name in (
            b"x-platform-ssr-trace", b"x-platform-ssr-request-id",
            b"x-request-id", b"x-platform-ssr-request-start-ms",
        ):
            duplicated = [*headers, (duplicated_name, next(
                value for name, value in headers if name == duplicated_name
            ))]
            with self.subTest(duplicated_header=duplicated_name):
                self.assertEqual(
                    authorize_html_request_perf_capture(
                        {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": duplicated},
                        plan=plan, now_ms=26_001,
                    ),
                    (None, None, False),
                )
        for scope in (
            {"type": "http", "method": "POST", "path": "/api/v1/auth/bootstrap", "headers": headers},
            {"type": "http", "method": "GET", "path": "/api/v1/users/me", "headers": headers},
            {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers[:2] + [(b"x-request-id", b"e" * 32)]},
            {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers[:1] + [(b"x-platform-ssr-trace", b"1")] + headers[1:]},
        ):
            self.assertEqual(
                authorize_html_request_perf_capture(scope, plan=plan, now_ms=26_001),
                (None, None, False),
            )
        self.assertEqual(
            authorize_html_request_perf_capture(
                {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers},
                plan=plan, now_ms=146_000,
            ),
            (plan, "on", True),
        )
        self.assertEqual(
            authorize_html_request_perf_capture(
                {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers},
                plan=plan, now_ms=161_000,
            ),
            (plan, "on", True),
        )
        late_parent_headers = [
            (name, b"146001" if name == b"x-platform-ssr-request-start-ms" else value)
            for name, value in headers
        ]
        late_parent_scope = {
            "type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap",
            "headers": late_parent_headers,
        }
        self.assertEqual(
            authorize_html_request_perf_capture(late_parent_scope, plan=plan, now_ms=146_002),
            (plan, "on", True),
        )
        expiry_parent_headers = [
            (name, b"161000" if name == b"x-platform-ssr-request-start-ms" else value)
            for name, value in headers
        ]
        self.assertEqual(
            authorize_html_request_perf_capture(
                {**late_parent_scope, "headers": expiry_parent_headers}, plan=plan, now_ms=161_000,
            ),
            (plan, "on", True),
        )
        self.assertEqual(
            authorize_html_request_perf_capture(
                {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers},
                plan=plan, now_ms=161_001,
            ),
            (None, None, False),
        )
        for parent_start, now_ms in ((146_003, 146_002), (161_001, 161_001)):
            invalid_parent_headers = [
                (name, str(parent_start).encode("ascii")
                 if name == b"x-platform-ssr-request-start-ms" else value)
                for name, value in headers
            ]
            with self.subTest(parent_start=parent_start, now_ms=now_ms):
                self.assertEqual(
                    authorize_html_request_perf_capture(
                        {**late_parent_scope, "headers": invalid_parent_headers},
                        plan=plan, now_ms=now_ms,
                    ),
                    (None, None, False),
                )
        skew_payload = {
            **payload,
            "off_start_ms": 201_000,
            "off_end_ms": 221_000,
            "on_start_ms": 226_000,
            "on_end_ms": 346_000,
            "expires_at_ms": 361_000,
        }
        skew_plan = parse_plan_payload(
            _canonical_payload(skew_payload), expected_service="api",
        )
        skew_headers = [
            (name, b"200000" if name == b"x-platform-ssr-request-start-ms" else value)
            for name, value in headers
        ]
        skew_scope = {
            "type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap",
            "headers": skew_headers,
        }
        # A request whose trusted proxy receipt precedes ON may still arrive
        # during the real OFF phase. It remains OFF for all ordinary telemetry.
        self.assertEqual(
            authorize_html_request_perf_capture(skew_scope, plan=skew_plan, now_ms=210_000),
            (skew_plan, "off", True),
        )
        before_floor_headers = [
            (name, b"197999" if name == b"x-platform-ssr-request-start-ms" else value)
            for name, value in headers
        ]
        self.assertEqual(
            authorize_html_request_perf_capture(
                {**skew_scope, "headers": before_floor_headers},
                plan=skew_plan, now_ms=226_000,
            ),
            (None, None, False),
        )
        idle_headers = [
            (name, b"222000" if name == b"x-platform-ssr-request-start-ms" else value)
            for name, value in headers
        ]
        self.assertEqual(
            authorize_html_request_perf_capture(
                {**skew_scope, "headers": idle_headers}, plan=skew_plan, now_ms=223_000,
            ),
            (skew_plan, "on", True),
        )
        wrong_run_id = "f" * 32
        wrong_run_request_id = next(
            f"{index:032x}"
            for index in range(1, 10_000)
            if int(hashlib.sha256(
                f"{wrong_run_id}:{index:032x}".encode("ascii")
            ).hexdigest()[:2], 16) & 7 == 0
        )
        wrong_run_headers = [
            (name, wrong_run_id.encode("ascii") if name == b"x-platform-ssr-trace"
             else wrong_run_request_id.encode("ascii")
             if name in {b"x-platform-ssr-request-id", b"x-request-id"} else value)
            for name, value in late_parent_headers
        ]
        self.assertEqual(
            authorize_html_request_perf_capture(
                {**late_parent_scope, "headers": wrong_run_headers}, plan=plan, now_ms=146_002,
            ),
            (None, None, False),
        )
        with patch(
            "python_packages.platform_infra.performance_diagnostic.read_process_plan",
            return_value=plan,
        ) as read_plan:
            self.assertEqual(
                authorize_html_request_perf_capture(
                    {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers},
                    now_ms=146_001,
                ),
                (plan, "on", True),
            )
            read_plan.assert_called_once_with(
                "api", now_ms=146_001, allow_html_request_drain=True,
            )
        ineligible_headers = [
            (name, b"11111111111111111111111111111111"
             if name == b"x-platform-ssr-request-id" or name == b"x-request-id" else value)
            for name, value in headers
        ]
        self.assertEqual(
            authorize_html_request_perf_capture(
                {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": ineligible_headers},
                plan=plan, now_ms=26_001,
            ),
            (None, None, False),
        )
        old = {**payload, "workload": "authenticated_workspace_read_pair_v1"}
        old_plan = parse_plan_payload(_canonical_payload({
            **old, "on_end_ms": 46_000, "expires_at_ms": 46_000,
        }), expected_service="api")
        scope = {"type": "http", "method": "GET", "path": "/api/v1/auth/bootstrap", "headers": headers}
        self.assertEqual(
            authorize_html_request_perf_capture(scope, plan=old_plan, now_ms=26_001),
            (None, None, False),
        )
        self.assertEqual(
            authorize_html_request_perf_capture(
                {**late_parent_scope, "headers": late_parent_headers},
                plan=old_plan,
                now_ms=146_002,
            ),
            (None, None, False),
        )
        profile = {
            **payload,
            "workload": WORKLOAD_HTML_SSR_CPU_PROFILE_20S,
            "on_end_ms": 46_000,
            "expires_at_ms": 61_000,
        }
        profile_plan = parse_plan_payload(_canonical_payload(profile), expected_service="api")
        self.assertEqual(
            authorize_html_request_perf_capture(scope, plan=profile_plan, now_ms=26_001),
            (profile_plan, "on", True),
        )
        standalone = {
            **payload,
            "workload": "authenticated_html_ssr_capacity_v1",
            "on_end_ms": 46_000,
            "expires_at_ms": 61_000,
        }
        standalone_plan = parse_plan_payload(
            _canonical_payload(standalone), expected_service="api",
        )
        self.assertEqual(
            authorize_html_request_perf_capture(scope, plan=standalone_plan, now_ms=26_001),
            (standalone_plan, "on", True),
        )
        self.assertEqual(
            authorize_html_request_perf_capture(scope, plan=standalone_plan, now_ms=61_000),
            (standalone_plan, "on", True),
        )
        self.assertEqual(
            authorize_html_request_perf_capture(scope, plan=standalone_plan, now_ms=61_001),
            (None, None, False),
        )

    def test_ssr_stream_coverage_recognizes_both_caps_and_fails_closed(self) -> None:
        coverage = {
            "records": 0, "selector_overflow": 0,
            "selector_overflow_unattributed": 0, "row_cap_records": 0,
            "row_cap_rows": 0, "truncated_records": 0, "malformed_records": 0,
            "capture_marker_records": 0, "capture_eligible_requests": 0,
            "capture_retained_requests": 0, "capture_lost_requests": 0,
            "capture_rows": 0, "capture_lost_rows": 0,
            "capture_truncated_records": 0, "capture_malformed_records": 0,
            "plan_selected": 0, "header_set": 0, "header_already_sent": 0,
            "header_unavailable": 0, "header_error": 0, "selector_invalid": 0,
            "selector_unmatched": 0, "selector_capacity": 0,
            "outcome_truncated_records": 0,
        }
        run_id = "a" * 32
        record = diagnostic_plan_tool._record_ssr_stream_coverage
        self.assertTrue(record(
            f"ssr_stream_coverage run_id={run_id} selector_overflow=2 "
            "selector_overflow_unattributed=1 status=truncated",
            run_id=run_id, coverage=coverage,
        ))
        self.assertTrue(record(
            f"ssr_stream_coverage run_id={run_id} rows=3200 status=truncated",
            run_id=run_id, coverage=coverage,
        ))
        self.assertTrue(record(
            f"ssr_stream_coverage run_id={run_id} rows=unknown status=truncated",
            run_id=run_id, coverage=coverage,
        ))
        self.assertTrue(record(
            f"ssr_stream_coverage run_id={'b' * 32} unexpected=1 status=truncated",
            run_id=run_id, coverage=coverage,
        ))
        self.assertEqual(coverage, {
            "records": 2, "selector_overflow": 2,
            "selector_overflow_unattributed": 1, "row_cap_records": 1,
            "row_cap_rows": 3200, "truncated_records": 2, "malformed_records": 2,
            "capture_marker_records": 0, "capture_eligible_requests": 0,
            "capture_retained_requests": 0, "capture_lost_requests": 0,
            "capture_rows": 0, "capture_lost_rows": 0,
            "capture_truncated_records": 0, "capture_malformed_records": 0,
            "plan_selected": 0, "header_set": 0, "header_already_sent": 0,
            "header_unavailable": 0, "header_error": 0, "selector_invalid": 0,
            "selector_unmatched": 0, "selector_capacity": 0,
            "outcome_truncated_records": 0,
        })
        good_capture = (
            "ssr_stream_capture_coverage scheme=sha256-runid-requestid-1of8-v1 "
            f"run_id={run_id} eligible=3 retained=3 lost=0 rows=18 lost_rows=0 status=complete "
            "plan_selected=40 header_set=39 header_already_sent=1 header_unavailable=0 "
            "header_error=0 selector_invalid=1 selector_unmatched=2 selector_capacity=3 "
            "outcome_status=complete"
        )
        self.assertTrue(record(good_capture, run_id=run_id, coverage=coverage))
        self.assertEqual(coverage["capture_marker_records"], 1)
        self.assertEqual(coverage["capture_rows"], 18)
        self.assertEqual(coverage["plan_selected"], 40)
        self.assertEqual(coverage["header_set"] + coverage["header_already_sent"], 40)
        self.assertEqual(coverage["selector_capacity"], 3)
        self.assertTrue(record(
            good_capture.replace("plan_selected=40", "plan_selected=41"),
            run_id=run_id, coverage=coverage,
        ))
        self.assertEqual(coverage["capture_malformed_records"], 1)
        self.assertTrue(record(
            "ssr_stream_capture_coverage scheme=sha256-runid-requestid-1of8-v1 "
            f"run_id={run_id} eligible=3 retained=2 lost=1 rows=12 lost_rows=6 status=truncated "
            "plan_selected=2 header_set=1 header_already_sent=0 header_unavailable=1 "
            "header_error=0 selector_invalid=0 selector_unmatched=0 selector_capacity=0 "
            "outcome_status=complete",
            run_id=run_id, coverage=coverage,
        ))
        self.assertEqual(coverage["capture_truncated_records"], 1)
        self.assertTrue(record(
            "ssr_stream_capture_coverage scheme=unknown "
            f"run_id={run_id} eligible=3 retained=2 lost=1 rows=12 lost_rows=6 status=truncated "
            "plan_selected=2 header_set=1 header_already_sent=0 header_unavailable=1 "
            "header_error=0 selector_invalid=0 selector_unmatched=0 selector_capacity=0 "
            "outcome_status=complete",
            run_id=run_id, coverage=coverage,
        ))
        self.assertEqual(coverage["capture_malformed_records"], 2)
        self.assertTrue(record(
            "ssr_stream_capture_coverage", run_id=run_id, coverage=coverage,
        ))
        self.assertEqual(coverage["capture_malformed_records"], 3)
        self.assertFalse(record("ssr_stream request_id=x", run_id=run_id, coverage=coverage))

    def test_ssr_request_correlation_projection_retains_only_closed_aggregates(self) -> None:
        from tools import platform_cpu_diagnostic_plan as correlation

        failure_nginx = {
            "failure_count": 1,
            "records_truncated": False,
            "nginx_source_truncated": False,
            "records": [{
                "ordinal": 1, "phase": "on_worker", "id_status": "valid_unique",
                "window_status": "on_window", "sample_membership": "failure_only",
                "lookup": "missing", "status": None,
                "request_completion": "unknown", "body_bytes": None,
            }],
        }
        correlation_summary_v1 = {
            "schema_version": 1, "phase": "on", "cohort": {}, "join": {},
            "timing_ms": {}, "coverage": {}, "ssr_stream_coverage": {},
        }
        correlation_summary_v2 = {
            **correlation_summary_v1,
            "schema_version": 2,
            "failure_nginx": failure_nginx,
        }
        self.assertTrue(
            remote_dispatch._cpu_request_telemetry_summary_is_closed(
                correlation_summary_v1,
            )
        )
        self.assertTrue(
            remote_dispatch._cpu_request_telemetry_summary_is_closed(
                correlation_summary_v2,
            )
        )
        self.assertFalse(
            remote_dispatch._cpu_request_telemetry_summary_is_closed({
                **correlation_summary_v2, "unexpected": True,
            })
        )
        self.assertTrue(remote_dispatch._cpu_failure_nginx_projection_is_closed(failure_nginx))
        for malformed_failure_nginx in (
            {**failure_nginx, "raw_request_id": "f" * 32},
            {**failure_nginx, "records_truncated": True},
            {
                **failure_nginx,
                "records": [{**failure_nginx["records"][0], "lookup": "unknown"}],
            },
        ):
            self.assertFalse(
                remote_dispatch._cpu_failure_nginx_projection_is_closed(
                    malformed_failure_nginx,
                )
            )

        request_id = "00000000000000000000000000000002"
        event_at = "2026-10-29T12:00:01+00:00"
        context = {
            "run_id": "0123456789abcdef0123456789abcdef", "phase": "on",
            "window_start_utc": "2026-10-29T12:00:00+00:00",
            "window_end_utc": "2026-10-29T12:00:15+00:00",
            "event_at_utc": event_at, "request_id": request_id,
        }
        summary = correlation.summarize_ssr_request_correlation(
            selected_request_ids=[request_id],
            submitted_html_count=1, valid_response_id_count=1,
            eligible_response_id_count=1,
            selection_scheme="sha256-runid-requestid-1of8-v1",
            missing_response_id_count=0, duplicate_response_id_count=0,
            malformed_response_id_count=0,
            run_id="0123456789abcdef0123456789abcdef", phase="on",
            window_start_utc="2026-10-29T12:00:00+00:00",
            window_end_utc="2026-10-29T12:00:15+00:00",
            nginx_rows=[{**context, "request_time_ms": 50.0, "cf_ray": None}],
            ssr_rows=[{**context, "stage": "page_component", "duration_ms": 40.0}],
            stream_rows=[{**context, "stage": "request_start", "elapsed_ms": 0.5}],
            api_rows=[{
                **context, "route_class": "tournament_workspace",
                "total_ms": 20.0, "sql_ms": 4.0, "max_sql_ms": 2.0,
                "pool_checkout_wait_ms": 1.0, "pool_connection_hold_ms": 3.0,
                "compute_ms": 8.0, "sql_count": 2,
            }],
        )
        summary["ssr_stream_coverage"] = {
            "records": 0, "selector_overflow": 0,
            "selector_overflow_unattributed": 0, "row_cap_records": 0,
            "row_cap_rows": 0, "truncated_records": 0,
            "malformed_records": 0, "capture_marker_records": 1,
            "capture_eligible_requests": 1, "capture_retained_requests": 1,
            "capture_lost_requests": 0, "capture_rows": 1,
            "capture_lost_rows": 0, "capture_truncated_records": 0,
            "capture_malformed_records": 0, "capture_status": "complete",
            "plan_selected": 1, "header_set": 1, "header_already_sent": 0,
            "header_unavailable": 0, "header_error": 0, "selector_invalid": 0,
            "selector_unmatched": 0, "selector_capacity": 0,
            "outcome_truncated_records": 0,
            "status": "none",
        }
        projected = capacity_diagnostic._project_request_correlation({
            "status": "complete", "summary": summary,
        })
        self.assertIsNotNone(projected)
        self.assertEqual(projected["summary"]["join"]["matched_api_rows"], 1)
        self.assertEqual(
            projected["summary"]["coverage"]["selection_rank_proof"],
            "all_eligible_ids_selected",
        )
        self.assertEqual(
            projected["summary"]["timing_ms"]["ssr_stage"]["page_component"]["p50_ms"],
            40.0,
        )
        self.assertEqual(
            projected["summary"]["timing_ms"]["ssr_stream_milestone_elapsed_ms"]["request_start"]["p50_ms"],
            0.5,
        )
        self.assertNotIn(request_id, json.dumps(projected))
        self.assertEqual(
            capacity_diagnostic._project_request_correlation({
                "status": "incomplete", "summary": None,
            }),
            {"status": "incomplete", "summary": None},
        )
        with_raw_id = json.loads(json.dumps(projected))
        with_raw_id["summary"]["unexpected_request_id"] = request_id
        self.assertIsNone(capacity_diagnostic._project_request_correlation(with_raw_id))
        for invalid_proof in ("raw_request_ids", ["all_eligible_ids_selected"]):
            with_invalid_proof = json.loads(json.dumps({"status": "complete", "summary": summary}))
            with_invalid_proof["summary"]["coverage"]["selection_rank_proof"] = invalid_proof
            self.assertIsNone(capacity_diagnostic._project_request_correlation(with_invalid_proof))

        # Exercise the exact host producer coverage envelope through the
        # remote dispatcher and the runner's closed cleanup-summary parser.
        run_id = "a" * 32
        collector_calls: list[tuple[str, dict[str, object]]] = []

        def empty_selected_rows(service: str, plan: dict[str, object], **kwargs: object):
            collector_calls.append((service, kwargs))
            return [], "complete"

        def producer_request_telemetry(
            workload: str,
            selected_ids: list[str], cohort_counts: dict[str, object],
            failure_targets: dict[str, object] | None = None,
        ) -> dict[str, object]:
            on_end_ms = 146_000 if workload == diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD else 46_000
            plans = {
                service: {
                    "run_id": run_id,
                    "workload": workload,
                    "on_start_ms": 126_000,
                    "on_end_ms": on_end_ms + 100_000,
                    "expires_at_ms": on_end_ms + 100_000 + 15_000,
                }
                for service in ("api", "web")
            }
            with (
                patch.object(
                    diagnostic_plan_tool, "_bounded_capacity_journal_rows",
                    side_effect=empty_selected_rows,
                ),
                patch.object(
                    diagnostic_plan_tool, "_wait_and_sync_capacity_capture_marker",
                    return_value=True,
                ),
                patch.object(
                    diagnostic_plan_tool, "_bounded_nginx_rows",
                    return_value=([], False),
                ),
            ):
                result = diagnostic_plan_tool._capacity_request_telemetry(
                    plans,
                    selected_request_ids=selected_ids,
                    cohort_counts=cohort_counts,
                    failure_targets=failure_targets,
                )
            self.assertEqual(
                [(service, call["since_ms"]) for service, call in collector_calls],
                [("api", 98_000), ("web", 98_000)],
            )
            self.assertEqual(
                [call["request_ids"] for _, call in collector_calls],
                [set(selected_ids), set(selected_ids)],
            )
            collector_calls.clear()
            return {
                "status": "complete" if result["coverage"]["complete"] else "incomplete",
                "summary": result,
            }

        def cleanup_summary(
            workload: str, request_telemetry: dict[str, object],
        ) -> dict[str, object]:
            on_window_ms = cpu_pair.USAGE_WINDOW_MS_BY_WORKLOAD[workload]
            usage_rows = []
            for service, phase, targets in (
                ("api", "off", 2), ("api", "on", 2),
                ("web", "off", 1), ("web", "on", 1),
            ):
                window_ms = 20_000 if phase == "off" else on_window_ms
                usage_rows.append({
                    "service": service, "phase": phase,
                    "expected_targets": targets, "observed_targets": targets,
                    "event_count": targets, "cpu_ns": targets * window_ms * 1_000,
                    "window_ms_min": window_ms, "window_ms_max": window_ms,
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "duplicate_count": 0, "timing_complete": True,
                })
            profile_rows = []
            profiled = workload in cpu_pair.PROFILE_WORKLOADS
            for service, targets, timer, unit, sample_count, category in (
                ("api", 2, "thread_cpu", "calls", None, "repo.get_current_user"),
                ("web", 1, "v8_cpu", "samples", 1, "repo.workspace_page"),
            ):
                profile_rows.append({
                    "service": service, "expected_targets": targets,
                    "observed_targets": targets if profiled else 0,
                    "event_count": targets if profiled else 0,
                    "timer": timer, "observation_unit": unit,
                    "total_cpu_us": 100 if profiled else 0,
                    "sample_count": sample_count if profiled else (None if service == "api" else 0),
                    "sample_class_counts": (
                        None if service == "api" or not profiled else {
                            "idle": 0, "garbage_collector": 0, "program": 0,
                            "unmapped_busy": 0, "known_category": 1, "unclassified": 0,
                        }
                    ),
                    "start_lag_ms_min": 0 if profiled else None,
                    "start_lag_ms_max": 0 if profiled else None,
                    "elapsed_ms_min": on_window_ms if profiled else None,
                    "elapsed_ms_max": on_window_ms if profiled else None,
                    "end_lag_ms_min": 0 if profiled else None,
                    "end_lag_ms_max": 0 if profiled else None,
                    "categories": ([{
                        "category": category, "cpu_us": 100,
                        "observations": targets if service == "api" else 1,
                    }] if profiled else []),
                    "function_details": {
                        "top_self": [], "top_cumulative": [], "top_samples": [],
                        "mapped_self_cpu_us": 0, "mapped_sample_count": 0,
                    },
                })
            return {
                "status": "expired_plans_removed", "service_count": 2,
                "workload": workload,
                "usage_status": "complete", "usage_reason": "none",
                "usage_rows": usage_rows,
                "profile_status": "complete", "profile_reason": "none",
                "profile_rejections": _profile_rejections(),
                "profile_rows": profile_rows,
                "memory_status": "unavailable", "memory_reason": "unavailable",
                "cgroup_memory_status": "unknown",
                "cgroup_memory_reason": "hierarchy_unavailable", "memory_rows": [],
                "request_telemetry": request_telemetry,
            }

        zero_counts: dict[str, object] = {
            "submitted_html_count": 4_252, "valid_response_id_count": 0,
            "missing_response_id_count": 4_252, "duplicate_response_id_count": 0,
            "malformed_response_id_count": 0, "eligible_response_id_count": 0,
            "retained_sample_count": 0,
            "sample_scheme": "sha256-runid-requestid-1of8-v1",
            "sample_cap_truncated": False,
        }
        sampled_id = next(
            f"{index:032x}"
            for index in range(1, 10_000)
            if diagnostic_plan_tool.is_ssr_response_id_eligible(run_id, f"{index:032x}")
        )
        sampled_counts = {
            **zero_counts,
            "valid_response_id_count": 1,
            "missing_response_id_count": 4_251,
            "eligible_response_id_count": 1,
            "retained_sample_count": 1,
        }

        def dispatch_and_validate(
            workload: str,
            result: dict[str, object], selected_ids: list[str],
            cohort_counts: dict[str, object],
            failure_targets: dict[str, object] | None = None,
        ) -> dict[str, object] | None:
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result_path = root / "cleanup-summary.json"
                result_path.write_text(
                    json.dumps(result, sort_keys=True), encoding="ascii",
                )
                fake_sudo = root / "sudo-fixture"
                fake_sudo.write_text(
                    "#!/usr/bin/python3\n"
                    "import json,sys\n"
                    "sys.stdin.read()\n"
                    f"value=json.load(open({str(result_path)!r}, encoding='ascii'))\n"
                    "print('CPU_DIAGNOSTIC_PLAN ' + json.dumps(value, sort_keys=True, separators=(',', ':')))\n",
                    encoding="ascii",
                )
                fake_sudo.chmod(0o700)
                output = io.StringIO()
                payload = {
                    "operation": "cleanup", "schema": 1, "run_id": run_id,
                    "client_request_ids": selected_ids,
                    "client_cohort_counts": cohort_counts,
                }
                if failure_targets is not None:
                    payload["client_failure_targets"] = failure_targets
                with (
                    patch.object(remote_dispatch, "_trusted_python_helper", return_value=True),
                    patch.object(remote_dispatch, "SUDO", str(fake_sudo)),
                    redirect_stdout(output),
                ):
                    dispatch_status = remote_dispatch._run_cpu_diagnostic_plan(payload)
                if dispatch_status != 0:
                    return None
                projected = json.loads(
                    output.getvalue().strip().removeprefix("CPU_DIAGNOSTIC_PLAN ")
                )
                return cpu_pair._validate_usage_summary(
                    projected, expected_workload=workload,
                )

        for workload in (
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD,
            diagnostic_plan_tool.HTML_CPU_PROFILE_20S_WORKLOAD,
        ):
            for selected_ids, counts in (([], zero_counts), ([sampled_id], sampled_counts)):
                with self.subTest(workload=workload, selected_count=len(selected_ids)):
                    produced = producer_request_telemetry(workload, selected_ids, counts)
                    coverage = produced["summary"]["coverage"]
                    self.assertEqual(coverage["scope"], "selected_sample_only")
                    self.assertEqual(coverage["selection_rank_proof"], "all_eligible_ids_selected")
                    parsed_cleanup = dispatch_and_validate(
                        workload, cleanup_summary(workload, produced), selected_ids, counts,
                    )
                    self.assertIsNotNone(parsed_cleanup)
                    self.assertEqual(
                        parsed_cleanup["request_telemetry"]["summary"]["coverage"], coverage,
                    )
                    for field, invalid in (
                        ("scope", "all_requests"),
                        ("selection_rank_proof", "raw_request_ids"),
                        ("selection_rank_proof", []),
                        (
                            "selection_rank_proof",
                            "producer_asserted_not_verifiable_from_selected_ids",
                        ),
                    ):
                        malformed = json.loads(json.dumps(cleanup_summary(workload, produced)))
                        malformed["request_telemetry"]["summary"]["coverage"][field] = invalid
                        self.assertIsNone(dispatch_and_validate(
                            workload, malformed, selected_ids, counts,
                        ))
                    missing_scope = json.loads(json.dumps(cleanup_summary(workload, produced)))
                    del missing_scope["request_telemetry"]["summary"]["coverage"]["scope"]
                    self.assertIsNone(dispatch_and_validate(
                        workload, missing_scope, selected_ids, counts,
                    ))
                    contradictory_collection = json.loads(json.dumps(
                        cleanup_summary(workload, produced),
                    ))
                    contradictory_coverage = contradictory_collection[
                        "request_telemetry"
                    ]["summary"]["coverage"]
                    contradictory_coverage["source_collection_reason"]["api"] = "byte_cap"
                    contradictory_coverage["source_rows_truncated"]["api"] = True
                    contradictory_coverage["complete"] = True
                    contradictory_coverage["full_cohort"] = True
                    self.assertIsNone(cpu_pair._validate_usage_summary(
                        contradictory_collection, expected_workload=workload,
                    ))
                    self.assertIsNone(dispatch_and_validate(
                        workload, contradictory_collection, selected_ids, counts,
                    ))

        failure_id = "f" * 32
        failure_targets = {
            "failure_count": 1, "records_truncated": False,
            "records": [{
                "ordinal": 1, "phase": "on_worker", "id_status": "valid_unique",
                "window_status": "on_window", "sample_membership": "failure_only",
                "request_id": failure_id,
            }],
        }
        produced_v2 = producer_request_telemetry(
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            [sampled_id], sampled_counts, failure_targets,
        )
        self.assertEqual(produced_v2["summary"]["schema_version"], 2)
        self.assertNotIn(failure_id, json.dumps(produced_v2["summary"]))
        parsed_v2 = dispatch_and_validate(
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD,
            cleanup_summary(diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD, produced_v2),
            [sampled_id], sampled_counts, failure_targets,
        )
        self.assertIsNotNone(parsed_v2)
        self.assertNotIn(failure_id, json.dumps(parsed_v2))
        malformed_v2 = cleanup_summary(
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD, produced_v2,
        )
        malformed_v2["request_telemetry"]["summary"]["schema_version"] = True
        self.assertIsNone(dispatch_and_validate(
            diagnostic_plan_tool.HTML_CAPACITY_WORKLOAD, malformed_v2,
            [sampled_id], sampled_counts, failure_targets,
        ))
        selected_rank_ids: list[str] = []
        for index in range(1, 100_000):
            request_id = f"{index:032x}"
            if diagnostic_plan_tool.is_ssr_response_id_eligible(run_id, request_id):
                selected_rank_ids.append(request_id)
                if len(selected_rank_ids) == diagnostic_plan_tool.CAPACITY_REQUEST_SAMPLE_LIMIT:
                    break
        self.assertEqual(
            len(selected_rank_ids), diagnostic_plan_tool.CAPACITY_REQUEST_SAMPLE_LIMIT,
        )
        over_cap_counts = {
            **zero_counts,
            "submitted_html_count": 1_001,
            "valid_response_id_count": 1_001,
            "missing_response_id_count": 0,
            "eligible_response_id_count": 1_001,
            "retained_sample_count": len(selected_rank_ids),
            "sample_cap_truncated": True,
        }
        over_cap_telemetry = producer_request_telemetry(
            diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD,
            selected_rank_ids, over_cap_counts,
        )
        over_cap_coverage = over_cap_telemetry["summary"]["coverage"]
        self.assertEqual(
            over_cap_coverage["selection_rank_proof"],
            "producer_asserted_not_verifiable_from_selected_ids",
        )
        over_cap_workload = diagnostic_plan_tool.HTML_CAPACITY_120S_WORKLOAD
        self.assertIsNotNone(dispatch_and_validate(
            over_cap_workload,
            cleanup_summary(over_cap_workload, over_cap_telemetry),
            selected_rank_ids,
            over_cap_counts,
        ))
        mismatched_rank = json.loads(json.dumps(cleanup_summary(
            over_cap_workload, over_cap_telemetry,
        )))
        mismatched_rank["request_telemetry"]["summary"]["coverage"][
            "selection_rank_proof"
        ] = "all_eligible_ids_selected"
        self.assertIsNone(dispatch_and_validate(
            over_cap_workload, mismatched_rank, selected_rank_ids, over_cap_counts,
        ))

    async def test_plan_bound_request_perf_capture_overrides_disabled_sampling_safely(self) -> None:
        from python_packages.platform_infra.performance import RequestPerformanceMiddleware

        payload = _diagnostic_payload()
        payload.update({
            "workload": "authenticated_html_ssr_capacity_120s_v1",
            "on_end_ms": 146_000,
            "expires_at_ms": 161_000,
        })
        plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
        sent: list[dict[str, object]] = []

        class App:
            async def __call__(self, scope, receive, send):
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok", "more_body": False})

        scope = {
            "type": "http", "method": "GET",
            "path": "/api/v1/tournaments/private-fixture-slug/workspace",
            "headers": [
                (b"x-platform-ssr-trace", b"a" * 32),
                (b"x-platform-ssr-request-id", b"d" * 32),
                (b"x-request-id", b"d" * 32),
                (b"x-platform-ssr-request-start-ms", b"26001"),
            ],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        with (
            patch("python_packages.platform_infra.performance.ApiCpuDiagnostic.activate_for_scope", return_value=(None, None, "prearm_accepted")),
            patch("python_packages.platform_infra.performance.authorize_html_request_perf_capture", return_value=(plan, "on", True)),
            patch(
                "python_packages.platform_infra.performance.get_settings",
                return_value=SimpleNamespace(
                    platform_perf_log_enabled=False,
                    platform_perf_auth_bootstrap_log_enabled=False,
                    platform_perf_log_mutations=False,
                    platform_perf_slow_request_ms=10_000,
                    platform_perf_slow_db_ms=10_000,
                    platform_perf_sql_count_threshold=100,
                ),
            ),
            patch("python_packages.platform_infra.performance.logger.info") as info,
        ):
            await RequestPerformanceMiddleware(App())(scope, receive, send)
        self.assertEqual(len(sent), 2)
        info.assert_called_once()
        self.assertIn("request_perf request_id=%s", info.call_args.args[0])
        self.assertIn("request_perf_selection=%s", info.call_args.args[0])
        self.assertTrue(info.call_args.args[0].endswith("request_perf_sample_interval=%s%s%s"))
        self.assertIn("diagnostic_plan", info.call_args.args)
        self.assertEqual(info.call_args.args[-1], " diagnostic_activation=prearm_accepted")
        self.assertIn("/api/v1/tournaments/{slug}/workspace", info.call_args.args)
        self.assertNotIn("private-fixture-slug", info.call_args.args)

    def test_failure_targets_add_one_bounded_nginx_scan_and_v2_safe_projection(self) -> None:
        from tools import platform_cpu_diagnostic_plan as collector

        run_id = "0123456789abcdef0123456789abcdef"
        sample_id = next(
            f"{index:032x}" for index in range(1, 10_000)
            if collector.is_ssr_response_id_eligible(run_id, f"{index:032x}")
        )
        failure_only_id = "f" * 32
        start_ms, end_ms = 1_000_000, 1_020_000
        event_time = datetime.fromtimestamp(1_005, tz=timezone.utc).isoformat()
        plans = {
            service: {
                "run_id": run_id,
                "workload": collector.HTML_CAPACITY_WORKLOAD,
                "on_start_ms": start_ms,
                "on_end_ms": end_ms,
                "expires_at_ms": end_ms + 15_000,
            }
            for service in ("api", "web")
        }
        sample_counts = {
            "submitted_html_count": 1, "valid_response_id_count": 1,
            "missing_response_id_count": 0, "duplicate_response_id_count": 0,
            "malformed_response_id_count": 0, "eligible_response_id_count": 1,
            "retained_sample_count": 1,
            "sample_scheme": "sha256-runid-requestid-1of8-v1",
            "sample_cap_truncated": False,
        }
        failure_targets = {
            "failure_count": 1, "records_truncated": False,
            "records": [{
                "ordinal": 1, "phase": "on_worker", "id_status": "valid_unique",
                "window_status": "on_window", "sample_membership": "failure_only",
                "request_id": failure_only_id,
            }],
        }
        raw_nginx_rows = [
            {"request_id": sample_id, "time": event_time, "request_time": "0.020",
             "cf_ray": None, "status": 200, "request_completion": "OK", "bytes": 48},
            {"request_id": failure_only_id, "time": event_time, "request_time": "0.010",
             "cf_ray": None, "status": 200, "request_completion": "", "bytes": 0},
        ]
        journal_calls: list[tuple[str, set[str]]] = []
        nginx_calls: list[set[str]] = []

        def no_journal_rows(service, _plan, **kwargs):
            journal_calls.append((service, set(kwargs["request_ids"])))
            return [], "complete"

        def one_nginx_scan(request_ids, **_kwargs):
            nginx_calls.append(set(request_ids))
            return raw_nginx_rows, False

        with (
            patch.object(collector, "_bounded_capacity_journal_rows", side_effect=no_journal_rows),
            patch.object(collector, "_wait_and_sync_capacity_capture_marker", return_value=True),
            patch.object(collector, "_bounded_nginx_rows", side_effect=one_nginx_scan),
        ):
            summary = collector._capacity_request_telemetry(
                plans, selected_request_ids=[sample_id], cohort_counts=sample_counts,
                failure_targets=failure_targets,
            )

        self.assertEqual(len(nginx_calls), 1)
        self.assertEqual(nginx_calls[0], {sample_id, failure_only_id})
        self.assertEqual(journal_calls, [("api", {sample_id}), ("web", {sample_id})])
        self.assertEqual(summary["schema_version"], 2)
        failure_projection = summary["failure_nginx"]
        self.assertEqual(failure_projection["records"][0]["lookup"], "matched")
        self.assertEqual(failure_projection["records"][0]["status"], 200)
        self.assertEqual(failure_projection["records"][0]["request_completion"], "incomplete")
        self.assertEqual(failure_projection["records"][0]["body_bytes"], 0)
        self.assertNotIn(failure_only_id, json.dumps(summary))
        self.assertNotIn(sample_id, json.dumps(summary))
        self.assertTrue(capacity_diagnostic._failure_nginx_projection_is_closed(failure_projection))
        self.assertEqual(
            collector._project_failure_nginx_targets(
                failure_targets, [], source_truncated=False,
            )["records"][0]["lookup"],
            "missing",
        )
        truncated = collector._project_failure_nginx_targets(
            failure_targets, [], source_truncated=True,
        )
        self.assertEqual(truncated["records"][0]["lookup"], "source_truncated")
        self.assertTrue(capacity_diagnostic._failure_nginx_projection_is_closed(truncated))
        duplicate_log_rows = collector._project_failure_nginx_targets(
            failure_targets, [
                {"request_id": failure_only_id}, {"request_id": failure_only_id},
            ], source_truncated=False,
        )
        self.assertEqual(duplicate_log_rows["records"][0]["lookup"], "ambiguous")
        self.assertTrue(capacity_diagnostic._failure_nginx_projection_is_closed(duplicate_log_rows))
        self.assertIsNotNone(capacity_diagnostic._project_request_correlation({
            "status": "incomplete", "summary": summary,
        }))
        invalid_v2 = json.loads(json.dumps({"status": "incomplete", "summary": summary}))
        invalid_v2["summary"]["failure_nginx"]["records"][0]["request_id"] = failure_only_id
        self.assertIsNone(capacity_diagnostic._project_request_correlation(invalid_v2))
        invalid_v2_bytes = json.loads(json.dumps({"status": "incomplete", "summary": summary}))
        invalid_v2_bytes["summary"]["failure_nginx"]["records"][0]["body_bytes"] = 10**12 + 1
        self.assertIsNone(capacity_diagnostic._project_request_correlation(invalid_v2_bytes))
        invalid_v2_version = json.loads(json.dumps({"status": "incomplete", "summary": summary}))
        invalid_v2_version["summary"]["schema_version"] = True
        self.assertIsNone(capacity_diagnostic._project_request_correlation(invalid_v2_version))

        failed = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:10+00:00",
            ssr_request_id=sample_id, ssr_request_id_malformed=False,
        )
        failure_only = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:11+00:00",
            ssr_request_id=failure_only_id, ssr_request_id_malformed=False,
        )
        missing = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:12+00:00",
            ssr_request_id=None, ssr_request_id_malformed=False,
        )
        malformed = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:13+00:00",
            ssr_request_id="bad", ssr_request_id_malformed=True,
        )
        duplicate = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:14+00:00",
            ssr_request_id="3" * 32, ssr_request_id_malformed=False,
        )
        duplicate_success = SimpleNamespace(
            error_kind=None, ok=True, started_at_utc="1970-01-01T00:00:15+00:00",
            ssr_request_id="3" * 32, ssr_request_id_malformed=False,
        )
        outside = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:09+00:00",
            ssr_request_id="4" * 32, ssr_request_id_malformed=False,
        )
        off = SimpleNamespace(
            error_kind="response_failure", ok=False, started_at_utc="1970-01-01T00:00:08+00:00",
            ssr_request_id="5" * 32, ssr_request_id_malformed=False,
        )
        targets = capacity_diagnostic._failure_correlation_targets(
            off_results=[off],
            on_results=[failed, failure_only, missing, malformed, duplicate,
                         duplicate_success, outside],
            start_ms=10_000, end_ms=20_000, sampled_ids=[sample_id],
        )
        self.assertEqual(
            [(item["id_status"], item["window_status"], item["sample_membership"])
             for item in targets["records"]],
            [
                ("valid_unique", "off_probe", "unavailable"),
                ("valid_unique", "on_window", "regular_sample"),
                ("valid_unique", "on_window", "failure_only"),
                ("missing", "on_window", "unavailable"),
                ("malformed", "on_window", "unavailable"),
                ("ambiguous", "on_window", "unavailable"),
                ("valid_unique", "outside_window", "unavailable"),
            ],
        )
        self.assertTrue(capacity_diagnostic._failure_correlation_targets_are_closed(
            targets, sampled_ids=[sample_id], phase_records=[
                {"phase": "off_probe"}, *({"phase": "on_worker"} for _ in range(6)),
            ],
        ))
        missing_id_target = {
            "failure_count": 1, "records_truncated": False,
            "records": [{**targets["records"][3], "ordinal": 1}],
        }
        unavailable_projection = collector._project_failure_nginx_targets(
            missing_id_target, [], source_truncated=False,
        )
        self.assertEqual(unavailable_projection["records"][0]["id_status"], "missing")
        self.assertEqual(unavailable_projection["records"][0]["lookup"], "not_attempted")
        many_failures = [
            SimpleNamespace(
                error_kind="response_failure", ok=False,
                started_at_utc="1970-01-01T00:00:11+00:00",
                ssr_request_id=None, ssr_request_id_malformed=False,
            )
            for _ in range(10)
        ]
        bounded_targets = capacity_diagnostic._failure_correlation_targets(
            on_results=many_failures, start_ms=10_000, end_ms=20_000,
            sampled_ids=[],
        )
        self.assertEqual(bounded_targets["failure_count"], 10)
        self.assertEqual(len(bounded_targets["records"]), 8)
        self.assertTrue(bounded_targets["records_truncated"])

    def test_diagnostic_request_selector_is_exact_and_requires_internal_trace(self) -> None:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/tournaments/safe-slug/workspace",
            "headers": [(b"x-platform-ssr-trace", b"d" * 32)],
        }
        with patch(
            "python_packages.platform_infra.performance_diagnostic.read_process_plan",
            return_value=None,
        ) as read_plan, patch(
            "python_packages.platform_infra.performance_diagnostic._read_process_plan_for_cpu_prearm",
            return_value=None,
        ) as read_prearm:
            plan, phase, activation = ApiCpuDiagnostic.activate_for_scope(scope)
            self.assertIsNone(plan)
            self.assertIsNone(phase)
            self.assertEqual(activation, "no_valid_plan")
            read_plan.assert_called_once_with("api")
            read_prearm.assert_called_once_with()
        for method, path, headers in (
            ("POST", "/api/v1/tournaments/safe-slug/workspace", [(b"x-platform-ssr-trace", b"1")]),
            ("GET", "/api/v1/tournaments/safe-slug/workspace", []),
            ("GET", "/api/v1/tournaments/safe-slug", [(b"x-platform-ssr-trace", b"1")]),
            ("GET", "/api/v1/tournaments/safe-slug/workspace", [(b"x-platform-ssr-trace", b"1")]),
        ):
            rejected_scope = {**scope, "method": method, "path": path, "headers": headers}
            with patch(
                "python_packages.platform_infra.performance_diagnostic.read_process_plan",
                return_value=None,
            ) as read_plan:
                self.assertEqual(
                    ApiCpuDiagnostic.activate_for_scope(rejected_scope),
                    (None, None, "trace_absent") if method == "GET" and path.endswith("workspace") and not headers
                    else (None, None, "trace_invalid") if method == "GET" and path.endswith("workspace")
                    else (None, None, None),
                )
                read_plan.assert_not_called()

        outside_plan_payload = _diagnostic_payload()
        outside_plan_payload["run_id"] = "d" * 32
        outside_plan = parse_plan_payload(
            _canonical_payload(outside_plan_payload), expected_service="api",
        )
        with (
            patch(
                "python_packages.platform_infra.performance_diagnostic.read_process_plan",
                return_value=outside_plan,
            ),
            patch.object(DiagnosticPlan, "phase_at", return_value=None),
        ):
            self.assertEqual(
                ApiCpuDiagnostic.activate_for_scope(scope),
                (None, None, "outside_phase"),
            )

    def test_profile_summary_exports_only_allowlisted_names_and_fixed_categories(self) -> None:
        import cProfile
        import pstats
        from pydantic import BaseModel
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        profile = cProfile.Profile(timer=time.thread_time_ns, timeunit=1e-9)
        profile.enable()
        sum(range(1000))
        profile.disable()
        rows, total_cpu_us, details = diagnostic_module._profile_summary(profile)
        self.assertGreater(total_cpu_us, 0)
        self.assertLessEqual(len(rows), 10)
        self.assertTrue(all(name == "other" or name in {
            "serialization_validation", "orm_result", "db_driver",
            "async_event_loop", "crypto",
        } or name.startswith("repo.") for name, _, _ in rows))
        self.assertEqual(details["top_samples"], [])
        self.assertEqual(details["mapped_self_cpu_us"], sum(
            int(item["cpu_us"]) for item in details["top_self"]
        ))

        class ProfileModel(BaseModel):
            value: int

        pydantic_profile = cProfile.Profile(timer=time.thread_time_ns, timeunit=1e-9)
        pydantic_profile.enable()
        for _ in range(3):
            model = ProfileModel.model_validate({"value": 4})
            model.model_dump()
            ProfileModel.model_validate_json('{"value":4}')
            model.model_dump_json()
        pydantic_profile.disable()
        pydantic_stats = pstats.Stats(pydantic_profile).stats
        expected_descriptors = set(diagnostic_module.API_PROFILE_BUILTIN_FUNCTIONS)
        observed_descriptors = {
            function for (filename, _line, function) in pydantic_stats
            if filename == "~"
        }
        self.assertTrue(expected_descriptors <= observed_descriptors)
        self.assertTrue(all(
            int(pydantic_stats[("~", 0, descriptor)][1]) >= 3
            for descriptor in expected_descriptors
        ))
        _categories, _pydantic_cpu_us, pydantic_details = diagnostic_module._profile_summary(
            pydantic_profile,
        )
        mapped_ids = {row["function_id"] for row in pydantic_details["top_self"]}
        self.assertIn("api.serialization.pydantic_validate", mapped_ids)
        self.assertIn("api.serialization.pydantic_dump", mapped_ids)

    def test_profile_function_projection_preserves_cpu_and_hides_unmapped_frames(self) -> None:
        from types import SimpleNamespace
        import pstats
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        stats = {
            ("/venv/lib/python3.12/site-packages/sqlalchemy/orm/session.py", 10, "_execute_internal"):
                (2, 3, 0.003, 0.009, {}),
            ("/venv/lib/python3.12/site-packages/pydantic/main.py", 20, "model_validate"):
                (1, 2, 0.002, 0.004, {}),
            ("/venv/lib/python3.12/site-packages/pydantic/main.py", 21, "model_dump"):
                (1, 2, 0.002, 0.004, {}),
            ("~", 0, "<method 'validate_python' of 'pydantic_core._pydantic_core.SchemaValidator' objects>"):
                (1, 2, 0.001, 0.003, {}),
            ("~", 0, "<method 'validate_json' of 'pydantic_core._pydantic_core.SchemaValidator' objects>"):
                (2, 3, 0.0015, 0.0045, {}),
            ("~", 0, "<method 'to_python' of 'pydantic_core._pydantic_core.SchemaSerializer' objects>"):
                (3, 4, 0.002, 0.005, {}),
            ("~", 0, "<method 'to_json' of 'pydantic_core._pydantic_core.SchemaSerializer' objects>"):
                (1, 1, 0.0005, 0.0008, {}),
            ("~", 0, "<method 'private' of 'pydantic_core._pydantic_core.SchemaValidator' objects>"):
                (1, 1, 0.0007, 0.001, {}),
            ("/private/customer-secret.py", 30, "customer_secret_function"):
                (1, 1, 0.004, 0.004, {}),
        }
        with patch.object(pstats, "Stats", return_value=SimpleNamespace(stats=stats)):
            categories, total_self_us, details = diagnostic_module._profile_summary(object())
        self.assertEqual(total_self_us, 16_700)
        self.assertEqual(sum(cpu_us for _category, cpu_us, _calls in categories), total_self_us)
        self.assertEqual(details["mapped_self_cpu_us"], 12_000)
        category_cpu = {name: cpu_us for name, cpu_us, _calls in categories}
        self.assertEqual(category_cpu["serialization_validation"], 9_000)
        self.assertEqual(category_cpu["other"], 4_700)
        self.assertEqual(details["top_self"], [
            {"function_id": "api.serialization.pydantic_dump", "cpu_us": 4500,
             "calls": 7, "primitive_calls": 5},
            {"function_id": "api.serialization.pydantic_validate", "cpu_us": 4500,
             "calls": 7, "primitive_calls": 4},
            {"function_id": "api.orm.session_execute", "cpu_us": 3000,
             "calls": 3, "primitive_calls": 2},
        ])
        self.assertEqual(details["top_cumulative"][0], {
            "function_id": "api.serialization.pydantic_validate", "cpu_us": 11_500,
            "calls": 7, "primitive_calls": 4,
        })
        self.assertEqual(details["top_cumulative"][1], {
            "function_id": "api.serialization.pydantic_dump", "cpu_us": 9_800,
            "calls": 7, "primitive_calls": 5,
        })
        self.assertNotIn("customer_secret_function", repr(details))
        self.assertNotIn("customer-secret.py", repr(details))
        self.assertNotIn("pydantic_core._pydantic_core", repr(details))

    async def test_api_cpu_capture_is_one_use_and_stops_on_worker_loop(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        payload = _diagnostic_payload()
        payload["run_id"] = "d" * 32
        plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/tournaments/safe-slug/workspace",
            "headers": [(b"x-platform-ssr-trace", b"d" * 32)],
        }
        clock = {"now_ms": plan.on_start_ms}
        with patch(
            "python_packages.platform_infra.performance_diagnostic.read_process_plan",
            return_value=plan,
        ), patch(
            "python_packages.platform_infra.performance_diagnostic.time.time_ns",
            side_effect=lambda: clock["now_ms"] * 1_000_000,
        ), patch.object(
            diagnostic_module, "_emit_cpu_diagnostic_message",
        ) as emit_event, patch.object(
            diagnostic_module, "_read_process_plan_uncached", return_value=plan,
        ) as revalidate:
            bound_plan, phase, activation = ApiCpuDiagnostic.activate_for_scope(scope)
            self.assertIs(bound_plan, plan)
            self.assertEqual(phase, "on")
            self.assertEqual(activation, "plan_active_on")
            active = diagnostic_module._active_profile
            self.assertIsNotNone(active)
            self.assertIsNotNone(active.profile)
            self.assertIsNotNone(active.stop_handle)
            sum(range(5_000))
            second_plan, second_phase, second_activation = ApiCpuDiagnostic.activate_for_scope(scope)
            self.assertIs(second_plan, plan)
            self.assertEqual(second_phase, "on")
            self.assertEqual(second_activation, "plan_active_on")
            self.assertIs(diagnostic_module._active_profile, active)
            clock["now_ms"] = plan.on_end_ms
            active.stop()
            self.assertTrue(active.stopped)
            self.assertIsNone(diagnostic_module._active_profile)
        self.assertEqual(emit_event.call_count, 1)
        self.assertTrue(emit_event.call_args.args[0].startswith("cpu_diagnostic_complete service=api "))
        self.assertIn("top_self= top_cumulative=", emit_event.call_args.args[0])
        self.assertEqual(revalidate.call_args.kwargs["phase_at_ms"], plan.on_end_ms - 1)

    def test_api_cpu_profile_completion_requires_live_plan_and_on_time_stop(self) -> None:
        import python_packages.platform_infra.performance_diagnostic as diagnostic_module

        payload = _diagnostic_payload()
        plan = parse_plan_payload(_canonical_payload(payload), expected_service="api")
        replacement = parse_plan_payload(
            _canonical_payload({**payload, "source_sha": "f" * 40}),
            expected_service="api",
        )
        old_active = diagnostic_module._active_profile
        try:
            for scenario in (
                "valid", "replaced", "expired", "unreadable", "late",
                "slow_replacement", "slow_summary",
            ):
                with self.subTest(scenario=scenario):
                    diagnostic = ApiCpuDiagnostic(plan)
                    diagnostic.profile = SimpleNamespace(disable=lambda: None)
                    diagnostic.started_monotonic = 1.0
                    diagnostic_module._active_profile = diagnostic
                    clock = {
                        "now_ms": plan.on_end_ms + (251 if scenario == "late" else 0),
                        "monotonic": 21.0,
                    }
                    current_plan = {
                        "valid": plan,
                        "replaced": replacement,
                        "expired": None,
                        "unreadable": None,
                        "late": plan,
                        "slow_replacement": replacement,
                        "slow_summary": plan,
                    }[scenario]

                    def read_current_plan(*_args, **_kwargs):
                        if scenario == "slow_replacement":
                            clock["now_ms"] += 500
                        if scenario == "unreadable":
                            raise OSError("unavailable")
                        return current_plan

                    def summarize_profile(*_args, **_kwargs):
                        if scenario == "slow_summary":
                            clock["monotonic"] += 0.5
                        return [], 0, {
                            "top_self": [], "top_cumulative": [], "top_samples": [],
                            "mapped_self_cpu_us": 0,
                        }

                    with (
                        patch.object(
                            diagnostic_module.time, "time_ns",
                            side_effect=lambda: clock["now_ms"] * 1_000_000,
                        ),
                        patch.object(
                            diagnostic_module.time, "monotonic",
                            side_effect=lambda: clock["monotonic"],
                        ),
                        patch.object(
                            diagnostic_module, "_read_process_plan_uncached",
                            side_effect=read_current_plan,
                        ) as read_plan,
                        patch.object(
                            diagnostic_module, "_profile_summary",
                            side_effect=summarize_profile,
                        ),
                        patch.object(diagnostic_module, "_emit_cpu_diagnostic_message") as emit,
                    ):
                        diagnostic.stop()

                    self.assertTrue(diagnostic.stopped)
                    self.assertIsNone(diagnostic_module._active_profile)
                    self.assertEqual(emit.call_count, int(scenario in {"valid", "slow_summary"}))
                    self.assertEqual(read_plan.call_count, int(scenario != "late"))
                    if scenario == "slow_replacement":
                        self.assertEqual(
                            read_plan.call_args.kwargs["now_ms"], plan.on_end_ms,
                        )
                    if scenario == "slow_summary":
                        self.assertIn("elapsed_ms=20000", emit.call_args.args[0])
        finally:
            diagnostic_module._active_profile = old_active

    async def test_profiler_is_disabled_without_explicit_output_directory(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(ReadyVoteCpuProfiler.from_environment())

    async def test_signal_session_writes_worker_profile_and_text_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            profiler = ReadyVoteCpuProfiler(Path(temporary_dir))
            await profiler.start()
            profiler.arm()
            sum(range(10_000))
            with patch(
                "python_packages.platform_infra.cpu_profile.os.replace",
                wraps=os.replace,
            ) as atomic_replace:
                profiler.flush()
            await profiler.stop()

            self.assertIsNotNone(profiler._start_time_ticks)
            self.assertEqual(atomic_replace.call_count, 2)
            replace_sources = [Path(call.args[0]) for call in atomic_replace.call_args_list]
            replace_targets = [Path(call.args[1]) for call in atomic_replace.call_args_list]
            self.assertEqual(
                sorted(path.suffixes[-2:] for path in replace_sources),
                [[".pstats", ".tmp"], [".txt", ".tmp"]],
            )
            self.assertEqual(
                sorted(path.suffix for path in replace_targets),
                [".pstats", ".txt"],
            )
            self.assertTrue(all(path.parent == Path(temporary_dir) for path in replace_sources))
            self.assertEqual(
                sorted(path.name for path in Path(temporary_dir).iterdir()),
                [
                    f"ready-vote-cprofile-{os.getpid()}-{profiler._start_time_ticks}.pstats",
                    f"ready-vote-cprofile-{os.getpid()}-{profiler._start_time_ticks}.txt",
                ],
            )
            self.assertIn(
                "sum",
                Path(
                    temporary_dir,
                    f"ready-vote-cprofile-{os.getpid()}-{profiler._start_time_ticks}.txt",
                ).read_text(),
            )

    async def test_stop_before_arm_does_not_write_empty_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            profiler = ReadyVoteCpuProfiler(Path(temporary_dir))
            await profiler.start()
            await profiler.stop()
            self.assertEqual(list(Path(temporary_dir).iterdir()), [])

    def test_ssr_capacity_request_cohort_keeps_drained_failures_and_marks_bad_edges(self) -> None:
        run_id = "0123456789abcdef0123456789abcdef"
        eligible_on_time_id = "00000000000000000000000000000002"
        eligible_drained_id = "00000000000000000000000000000005"
        ineligible_id = "00000000000000000000000000000001"
        results = [
            SimpleNamespace(
                started_at_utc="2026-10-29T12:00:00.000+00:00",
                finished_at_utc="2026-10-29T12:00:01.000+00:00",
                cf_ray="edge-a", ssr_request_id=eligible_on_time_id,
            ),
            SimpleNamespace(
                started_at_utc="2026-10-29T12:00:09.000+00:00",
                finished_at_utc="2026-10-29T12:00:12.500+00:00",
                cf_ray="edge-b", ssr_request_id=eligible_drained_id,
                status=503, ok=False,
            ),
            SimpleNamespace(
                started_at_utc="2026-10-29T12:00:09.500+00:00",
                finished_at_utc=None, cf_ray=None, ssr_request_id=None,
                status=0, ok=False,
            ),
            SimpleNamespace(
                started_at_utc="2026-10-29T12:00:09.750+00:00",
                finished_at_utc="2026-10-29T12:00:09.850+00:00",
                cf_ray="edge-c", ssr_request_id=ineligible_id,
            ),
            SimpleNamespace(
                started_at_utc="2026-10-29T12:00:10.000+00:00",
                finished_at_utc="2026-10-29T12:00:10.100+00:00",
                cf_ray="edge-outside", ssr_request_id="00000000000000000000000000000006",
            ),
        ]
        window_start_ms = int(datetime.fromisoformat("2026-10-29T12:00:00+00:00").timestamp() * 1000)
        selected, evidence = capacity_diagnostic._phase_request_window_evidence(
            results, start_ms=window_start_ms, end_ms=window_start_ms + 10_000,
            run_id=run_id,
        )
        self.assertEqual(len(selected), 4)
        self.assertEqual(evidence["started_in_window_count"], 4)
        self.assertEqual(evidence["started_outside_window_count"], 1)
        self.assertEqual(evidence["completed_by_window_end_count"], 2)
        self.assertEqual(evidence["drain_completed_after_window_count"], 1)
        self.assertEqual(evidence["missing_finish_timestamp_count"], 1)
        self.assertEqual(evidence["ssr_request_id_singleton_count"], 3)
        self.assertEqual(evidence["ssr_request_id_missing_count"], 1)
        self.assertEqual(
            evidence["started_in_window_count"],
            evidence["ssr_request_id_singleton_count"]
            + evidence["ssr_request_id_missing_count"]
            + evidence["ssr_request_id_duplicate_count"]
            + evidence["ssr_request_id_malformed_count"],
        )
        self.assertEqual(evidence["eligible_response_id_count"], 2)
        self.assertEqual(evidence["status"], "incomplete")
        ids = capacity_diagnostic._selected_ssr_join_request_ids(
            selected, run_id,
        )
        self.assertEqual(ids, [eligible_on_time_id, eligible_drained_id])

    def test_composite_projection_preserves_typed_phase_failure_and_fingerprint(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        manifest_sha = "c" * 64
        manifest_bytes = 4096
        run_id = "d" * 32
        phase_workload = capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
        phase_digest = capacity_diagnostic.profile_digest(32, phase_workload)
        failure = capacity_diagnostic._parent_failure_receipt(
            error_class="ValueError", stage="remote_plan_prepare",
            source_sha=source_sha, app_target_sha=app_sha,
            external_run_id="41018394289", external_run_attempt="1",
            run_id=run_id, profile_digest_value=phase_digest,
            manifest_sha256=manifest_sha, manifest_bytes=manifest_bytes,
            concurrency=32,
            prepare_lifecycle={
                "plan_prepare_status": "refused",
                "plan_prepare_refusal_class": "ValueError",
                "prepare_transport": {
                    "stage": "complete", "return_code": 2,
                    "stdout_shape": "refusal_marker", "child_state": "reaped",
                },
            },
            cleanup_lifecycle={
                "plan_cleanup_status": "not_attempted",
                "plan_cleanup_refusal_class": "none",
                "cleanup_transport": {
                    "stage": "not_started", "return_code": None,
                    "stdout_shape": "none", "child_state": "not_started",
                },
            },
            cleanup_ok=False, workload=phase_workload,
        )
        composite = {
            "schema": capacity_diagnostic.SCHEMA,
            "report_complete": True,
            "workload": capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            "fixture_kind": capacity_diagnostic.HTML_COMPOSITE_FIXTURE_KIND,
            "status": "incomplete", "passed": False,
            "matrix_credit": False, "slo_credit": False, "diagnostic_credit": False,
            "source_sha": source_sha, "app_target_sha": app_sha,
            "external_run_id": "41018394289", "external_run_attempt": "1",
            "run_id": "e" * 32,
            "profile_digest": capacity_diagnostic.profile_digest(
                32, capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            "fixture_manifest_sha256": manifest_sha,
            "fixture_manifest_bytes": manifest_bytes,
            "fixture_tournaments": capacity_diagnostic.FIXTURE_TOURNAMENTS,
            "fixture_users": capacity_diagnostic.FIXTURE_USERS,
            "actors": capacity_diagnostic.FIXTURE_USERS,
            "concurrency": 32, "max_inflight": 32,
            "load_model": "closed_loop_best_effort",
            "phase_windows_ms": [120_000, 20_000],
            "phase_workloads": [
                capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
                capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD,
            ],
            "phase_gap_ms": 5_000,
            "phase_run_ids": [run_id],
            "phase_profile_digests": [phase_digest],
            "same_fixture_manifest": False,
            "capacity_phase": failure,
            "cpu_profile_phase": None,
            "capacity_quantiles_scope": "capacity_phase_on_window_only",
            "profile_latency_scope": "excluded",
            "remote_plan_cleanup": "incomplete",
            "namespace_closed": False,
            "maximum_wall_seconds": 600,
            "wall_elapsed_seconds": 14.0,
            "wall_budget_exceeded": False,
        }
        projected = capacity_diagnostic._project_capacity_report(composite)
        self.assertIsNotNone(projected)
        self.assertEqual(projected["capacity_phase"]["stage"], "remote_plan_prepare")
        self.assertEqual(projected["capacity_phase"]["plan_prepare_status"], "refused")
        self.assertEqual(projected["capacity_phase"]["fixture_manifest_sha256"], manifest_sha)
        self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
            composite, source_sha=source_sha, app_target_sha=app_sha,
            run_id="41018394289", attempt="1", manifest_sha256=manifest_sha,
            workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
        ), "FAIL")

        manifest_raw = b"composite diagnostic manifest fixture\n"
        actual_manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        sanitizer_report = {
            **composite,
            "fixture_manifest_sha256": actual_manifest_sha,
            "capacity_phase": {**failure, "fixture_manifest_sha256": actual_manifest_sha},
        }
        manifest = {"runner_sha": source_sha, "app_target_sha": app_sha}
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            input_path, output_path = root / "input.json", root / "output.json"
            capacity_diagnostic._write_report(input_path, sanitizer_report)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, []),
            ):
                decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=input_path, output_path=output_path,
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id="41018394289", attempt="1",
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                )
            self.assertEqual(decision, "FAIL")
            sanitized = json.loads(output_path.read_text(encoding="ascii"))
            self.assertEqual(sanitized["capacity_phase"]["plan_prepare_status"], "refused")
            self.assertFalse(sanitized["passed"])
            self.assertFalse(sanitized["matrix_credit"])
            self.assertFalse(sanitized["slo_credit"])
            self.assertFalse(sanitized["diagnostic_credit"])

        fingerprint = capacity_diagnostic._parent_failure_fingerprint(
            composite,
            args=Namespace(
                concurrency=32, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id="41018394289", external_run_attempt="1",
                workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            stage_state={"parent_phase": "composite_capacity"},
        )
        self.assertEqual(fingerprint["event"], "ssr_capacity_composite_parent_fingerprint")
        self.assertEqual(fingerprint["capacity_phase"]["kind"], "parent_failure_receipt")
        self.assertEqual(fingerprint["capacity_phase"]["stage"], "remote_plan_prepare")
        self.assertEqual(fingerprint["capacity_phase"]["plan_prepare_status"], "refused")
        self.assertEqual(fingerprint["source_sha"], source_sha)
        self.assertEqual(fingerprint["app_target_sha"], app_sha)
        self.assertEqual(fingerprint["external_run_id"], "41018394289")
        self.assertEqual(fingerprint["external_run_attempt"], "1")
        self.assertEqual(fingerprint["workload"], capacity_diagnostic.HTML_COMPOSITE_WORKLOAD)
        self.assertEqual(fingerprint["fixture_kind"], capacity_diagnostic.HTML_COMPOSITE_FIXTURE_KIND)
        self.assertEqual(fingerprint["run_id"], composite["run_id"])
        self.assertEqual(fingerprint["profile_digest"], composite["profile_digest"])
        self.assertEqual(fingerprint["fixture_manifest_sha256"], manifest_sha)
        self.assertEqual(fingerprint["fixture_manifest_bytes"], manifest_bytes)
        self.assertEqual(fingerprint["concurrency"], 32)
        self.assertEqual(fingerprint["phase_run_ids"], [run_id])
        self.assertEqual(fingerprint["phase_profile_digests"], [phase_digest])
        self.assertEqual(fingerprint["capacity_phase"]["run_id"], run_id)
        self.assertEqual(fingerprint["capacity_phase"]["profile_digest"], phase_digest)
        self.assertEqual(fingerprint["capacity_phase"]["fixture_manifest_sha256"], manifest_sha)
        self.assertEqual(fingerprint["capacity_phase"]["fixture_manifest_bytes"], manifest_bytes)
        self.assertEqual(fingerprint["capacity_phase"]["concurrency"], 32)
        self.assertFalse(fingerprint["passed"])
        self.assertFalse(fingerprint["matrix_credit"])
        self.assertFalse(fingerprint["slo_credit"])
        self.assertFalse(fingerprint["diagnostic_credit"])
        fingerprint_json = json.dumps(fingerprint, sort_keys=True)
        self.assertNotIn("example.test", fingerprint_json)
        self.assertNotIn("/tmp/", fingerprint_json)
        self.assertNotIn("fixture-user", fingerprint_json)

        for bad_fingerprint_outcome in (
            {**composite, "source_sha": "f" * 40},
            {**composite, "app_target_sha": "f" * 40},
            {**composite, "external_run_attempt": "2"},
            {**composite, "fixture_manifest_bytes": manifest_bytes + 1},
            {**composite, "concurrency": 16},
        ):
            unbound = capacity_diagnostic._parent_failure_fingerprint(
                bad_fingerprint_outcome,
                args=Namespace(
                    concurrency=32, source_sha=source_sha, app_target_sha=app_sha,
                    external_run_id="41018394289", external_run_attempt="1",
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                ),
                stage_state={},
            )
            self.assertFalse(unbound["binding_valid"])
            self.assertIsNone(unbound["source_sha"])
            self.assertIsNone(unbound["app_target_sha"])
            self.assertIsNone(unbound["external_run_id"])
            self.assertIsNone(unbound["external_run_attempt"])
            self.assertIsNone(unbound["run_id"])
            self.assertEqual(unbound["capacity_phase"]["kind"], "missing_or_invalid")
            self.assertEqual(unbound["cpu_profile_phase"]["kind"], "missing_or_invalid")
        wrong_invocation = capacity_diagnostic._parent_failure_fingerprint(
            composite,
            args=Namespace(
                concurrency=32, source_sha=source_sha, app_target_sha="f" * 40,
                external_run_id="41018394289", external_run_attempt="1",
                workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            stage_state={},
        )
        self.assertFalse(wrong_invocation["binding_valid"])
        self.assertIsNone(wrong_invocation["app_target_sha"])
        self.assertEqual(wrong_invocation["capacity_phase"]["kind"], "missing_or_invalid")

        for bad_phase in (
            {**failure, "source_sha": "f" * 40},
            {**failure, "app_target_sha": "f" * 40},
            {**failure, "external_run_attempt": "2"},
            {**failure, "fixture_manifest_sha256": "f" * 64},
            {**failure, "concurrency": 16},
            {**failure, "workload": capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD},
        ):
            invalid = {**composite, "capacity_phase": bad_phase}
            self.assertIsNone(capacity_diagnostic._project_capacity_report(invalid))
        self.assertIsNone(capacity_diagnostic._project_capacity_report({
            **composite, "phase_run_ids": ["f" * 32],
        }))
        self.assertIsNone(capacity_diagnostic._project_capacity_report({
            **composite, "same_fixture_manifest": True,
        }))

        no_manifest_failure = {
            **failure, "stage": "manifest_read",
            "fixture_manifest_sha256": None, "fixture_manifest_bytes": None,
        }
        no_manifest = {
            **composite, "capacity_phase": no_manifest_failure,
            "same_fixture_manifest": False,
        }
        self.assertIsNotNone(capacity_diagnostic._project_capacity_report(no_manifest))
        invalid_missing_manifest = {
            **no_manifest, "capacity_phase": {**no_manifest_failure, "stage": "binding"},
        }
        self.assertIsNone(capacity_diagnostic._project_capacity_report(invalid_missing_manifest))

        outer_failure = capacity_diagnostic._parent_failure_receipt(
            error_class="ValueError", stage="composite_capacity",
            source_sha=source_sha, app_target_sha=app_sha,
            external_run_id="41018394289", external_run_attempt="1",
            run_id="e" * 32,
            profile_digest_value=capacity_diagnostic.profile_digest(
                32, capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            manifest_sha256=manifest_sha, manifest_bytes=manifest_bytes,
            concurrency=32, prepare_lifecycle={}, cleanup_lifecycle={},
            cleanup_ok=False, workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
        )
        self.assertIsNotNone(capacity_diagnostic._project_parent_failure_receipt(outer_failure))
        self.assertEqual(outer_failure["stage"], "composite_capacity")
        outer_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
            outer_failure,
            args=Namespace(
                concurrency=32, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id="41018394289", external_run_attempt="1",
                workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            stage_state={},
        )
        self.assertEqual(outer_fingerprint["parent_phase"], "composite_capacity")
        self.assertEqual(outer_fingerprint["parent_error_class"], "ValueError")
        self.assertFalse(outer_fingerprint["diagnostic_credit"])

    def test_composite_parent_producer_round_trips_failure_and_reports_closed_rejection_path(self) -> None:
        source_sha, app_sha = "a" * 40, "b" * 40
        external_run_id, attempt = "41018394289", "1"
        manifest_raw = b"producer-to-sanitizer composite fixture\n"
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        manifest = {
            "runner_sha": source_sha,
            "app_target_sha": app_sha,
            "tournaments": [{"user_count": capacity_diagnostic.FIXTURE_USERS}],
        }
        actors = [None] * capacity_diagnostic.FIXTURE_USERS
        composite_state: dict[str, Any] = {}
        phase_report = capacity_diagnostic._parent_failure_receipt(
            error_class="ValueError", stage="remote_plan_prepare",
            source_sha=source_sha, app_target_sha=app_sha,
            external_run_id=external_run_id, external_run_attempt=attempt,
            run_id="d" * 32,
            profile_digest_value=capacity_diagnostic.profile_digest(
                32, capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
            ),
            manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            concurrency=32, prepare_lifecycle={}, cleanup_lifecycle={},
            cleanup_ok=False,
            workload=capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
        )
        args = Namespace(
            manifest="manifest.json", report="report.json", source_sha=source_sha,
            app_target_sha=app_sha, external_run_id=external_run_id,
            external_run_attempt=attempt, concurrency=32,
            workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
        )
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            args.report = str(root / "producer-report.json")
            def phase_with_observer(phase_args: Any, phase_state: dict[str, Any]) -> dict[str, Any]:
                phase_state["memory_observer_failure"] = {
                    "failure_stage": "first_row_read",
                    "error_class": "TimeoutError",
                    "remote_failure_stage": "helper_read",
                    "remote_failure_reason": "read_error",
                    "raw_output": "do-not-retain-private observer data",
                }
                return phase_report

            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=phase_with_observer),
            ):
                produced = capacity_diagnostic._parent_composite_run(args, composite_state)
            self.assertEqual(produced["status"], "incomplete")
            self.assertFalse(produced["passed"])
            self.assertFalse(produced["namespace_closed"])
            self.assertFalse(produced["diagnostic_credit"])
            fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                produced, args=args, stage_state=composite_state,
            )
            self.assertEqual(fingerprint["memory_observer_failure"], {
                "stage": "first_row_read", "error_class": "TimeoutError",
                "remote_stage": "helper_read", "remote_reason": "read_error",
            })
            self.assertNotIn("raw_output", json.dumps(fingerprint))
            self.assertNotIn("private observer data", json.dumps(fingerprint))
            fingerprint_path = root / "failure-fingerprint.json"
            capacity_diagnostic._write_parent_failure_fingerprint(
                fingerprint_path, fingerprint,
            )
            fingerprint_artifact = json.loads(
                fingerprint_path.read_text(encoding="ascii"),
            )
            self.assertEqual(
                fingerprint_artifact["memory_observer_failure"],
                fingerprint["memory_observer_failure"],
            )
            capacity_diagnostic._write_report(Path(args.report), produced)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=root / "sanitized.json",
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                )
            self.assertEqual(decision, "FAIL")
            sanitized = json.loads((root / "sanitized.json").read_text(encoding="ascii"))
            self.assertEqual(sanitized["capacity_phase"]["stage"], "remote_plan_prepare")
            self.assertFalse(sanitized["matrix_credit"])
            self.assertFalse(sanitized["slo_credit"])
            self.assertFalse(sanitized["diagnostic_credit"])

            malformed = {**produced, "remote_plan_cleanup": "private-detail-not-allowed"}
            malformed_path = root / "malformed-report.json"
            capacity_diagnostic._write_report(malformed_path, malformed)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                with self.assertRaises(capacity_diagnostic._CapacitySanitizationError) as caught:
                    capacity_diagnostic.sanitize_capacity_report(
                        input_path=malformed_path, output_path=root / "rejected.json",
                        manifest_path=root / "manifest.json", source_sha=source_sha,
                        app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
            payload = caught.exception.payload
            self.assertEqual(payload["section"], "composite_report")
            self.assertEqual(payload["field"], "remote_plan_cleanup")
            self.assertEqual(payload["reason"], "report_projection_rejected")
            self.assertEqual(payload["projection_reason"], "invalid_value")
            self.assertEqual(payload["value_type"], "string")
            self.assertFalse(payload["diagnostic_credit"])
            serialized = json.dumps(payload, sort_keys=True)
            self.assertNotIn("private-detail-not-allowed", serialized)
            self.assertNotIn(source_sha, serialized)
            self.assertNotIn(app_sha, serialized)

            cli_stdout = io.StringIO()
            published_path = root / "sanitizer-failure.json"
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                redirect_stdout(cli_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "sanitize-report", "--input", str(malformed_path),
                    "--output", str(root / "cli-rejected.json"),
                    "--manifest", str(root / "manifest.json"),
                    "--source-sha", source_sha, "--app-target-sha", app_sha,
                    "--external-run-id", external_run_id,
                    "--external-run-attempt", attempt,
                    "--workload", capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    "--diagnostic-output", str(published_path),
                ]), 2)
            published = json.loads(published_path.read_text(encoding="ascii"))
            self.assertEqual(set(published), {
                "schema", "event", "workload", "source_sha", "app_target_sha",
                "external_run_id", "external_run_attempt", "status", "stage",
                "reason", "section", "field", "present", "value_type",
                "binding_status", "matrix_credit", "slo_credit", "diagnostic_credit",
                "projection_reason",
            })
            self.assertEqual(published["event"], "ssr_capacity_sanitizer_rejection")
            self.assertEqual(published["workload"], capacity_diagnostic.HTML_COMPOSITE_WORKLOAD)
            self.assertEqual(published["source_sha"], source_sha)
            self.assertEqual(published["app_target_sha"], app_sha)
            self.assertEqual(published["external_run_id"], external_run_id)
            self.assertEqual(published["external_run_attempt"], attempt)
            self.assertEqual(published["section"], "composite_report")
            self.assertEqual(published["field"], "remote_plan_cleanup")
            self.assertEqual(published["projection_reason"], "invalid_value")
            self.assertFalse(published["matrix_credit"])
            self.assertFalse(published["slo_credit"])
            self.assertFalse(published["diagnostic_credit"])
            self.assertEqual(stat.S_IMODE(published_path.stat().st_mode), 0o600)
            self.assertNotIn("private-detail-not-allowed", json.dumps(published))
            self.assertNotIn("private-detail-not-allowed", cli_stdout.getvalue())
            for private_identity in (
                produced["run_id"], produced["profile_digest"],
                phase_report["run_id"], phase_report["profile_digest"],
            ):
                self.assertNotIn(private_identity, json.dumps(published))
                self.assertNotIn(private_identity, cli_stdout.getvalue())

            unknown_root = root / "unknown-field-case"
            unknown_root.mkdir(mode=0o700)
            unexpected = {
                **produced,
                "private-unexpected-field-name": "private-unexpected-field-value",
            }
            unexpected_path = unknown_root / "producer-report.json"
            capacity_diagnostic._write_report(unexpected_path, unexpected)
            unknown_diagnostic = unknown_root / "sanitizer-failure.json"
            unknown_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                redirect_stdout(unknown_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "sanitize-report", "--input", str(unexpected_path),
                    "--output", str(unknown_root / "rejected.json"),
                    "--manifest", str(unknown_root / "manifest.json"),
                    "--source-sha", source_sha, "--app-target-sha", app_sha,
                    "--external-run-id", external_run_id,
                    "--external-run-attempt", attempt,
                    "--workload", capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    "--diagnostic-output", str(unknown_diagnostic),
                ]), 2)
            unknown_payload = json.loads(unknown_diagnostic.read_text(encoding="ascii"))
            self.assertEqual(unknown_payload["field"], "field_set")
            self.assertEqual(unknown_payload["projection_reason"], "field_set_mismatch")
            self.assertEqual(unknown_payload["missing_known_field_count"], 0)
            self.assertEqual(unknown_payload["unexpected_field_count"], 1)
            self.assertNotIn("private-unexpected-field-name", json.dumps(unknown_payload))
            self.assertNotIn("private-unexpected-field-value", json.dumps(unknown_payload))
            self.assertNotIn("private-unexpected-field-name", unknown_stdout.getvalue())
            self.assertFalse((unknown_root / "rejected.json").exists())

    def test_composite_fingerprint_projects_only_closed_worker_failure_reasons(self) -> None:
        source_sha, app_sha = "a" * 40, "b" * 40
        workload = capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
        binding = {
            "run_id": "c" * 32, "source_sha": source_sha,
            "app_target_sha": app_sha,
            "profile_digest": capacity_diagnostic.profile_digest(32, workload),
            "external_run_id": "41018394289", "external_run_attempt": "1",
        }
        manifest_raw = b"worker control-projection fixture\n"
        manifest = {
            "runner_sha": source_sha, "app_target_sha": app_sha,
            "tournaments": [{"slug": "test-slug", "user_count": 14}],
            "origin": "https://example.test", "session_cookie_name": "session",
            "csrf_cookie_name": "csrf",
        }
        actors = [SimpleNamespace(tournament_slug="test-slug") for _ in range(14)]
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            control_path = root / capacity_diagnostic.CONTROL_BASENAME
            manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
            off_start = time.time_ns() // 1_000_000 + 30_000
            capacity_config = {
                "schema": 1, "workload": workload,
                "fixture_kind": capacity_diagnostic.HTML_FIXTURE_KIND,
                "manifest_path": str(root / "manifest.json"),
                "manifest_sha256": manifest_sha, "manifest_bytes": len(manifest_raw),
                "control_path": str(control_path), "binding": binding,
                "concurrency": 32, "off_start_ms": off_start,
                "off_end_ms": off_start + 20_000,
                "on_start_ms": off_start + 25_000,
                "on_end_ms": off_start + 145_000,
            }
            control_now = time.monotonic_ns()
            control_payload = {
                "schema": 1, **binding, "decision": "continue", "reason": "none",
                "sequence": 0, "updated_monotonic_ns": control_now,
            }
            capacity_control.write_control(
                control_path, control_payload, expected=binding,
                now_monotonic_ns=control_now,
            )
            wrote_stale = {"done": False}
            stale_write_lock = threading.Lock()

            def warmup_result(*_args: Any, **_kwargs: Any) -> Any:
                with stale_write_lock:
                    if not wrote_stale["done"]:
                        stale_now = time.monotonic_ns() - 2_000_000_000
                        capacity_control.write_control(
                            control_path,
                            {**control_payload, "updated_monotonic_ns": stale_now},
                            expected=binding, now_monotonic_ns=stale_now,
                        )
                        wrote_stale["done"] = True
                return external_load.RequestResult(
                    "warmup", "GET", "/fixture", 200, 1.0, True, 1,
                    html_content_type_ok=True, html_page_marker_ok=True,
                    html_content_encoding="identity",
                    html_marker_flags={
                        key: True for key in capacity_diagnostic.WARMUP_MARKER_FIELDS
                    },
                )

            config = {
                "capacity_diagnostic": capacity_config,
                "worker_report_path": str(root / "worker-report.json"),
            }
            config_path = root / "worker-config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with (
                patch.dict(os.environ, {"SOURCE_GIT_SHA": source_sha}),
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(external_load, "_page_request", side_effect=warmup_result),
                patch.object(capacity_diagnostic.load_runtime, "_set_parent_death_signal"),
            ):
                return_code = capacity_diagnostic.load_runtime.worker_entry(
                    lambda worker_config: capacity_diagnostic._worker_callback(worker_config),
                    config_path=config_path,
                )
            self.assertEqual(return_code, 1)
            worker_payload = json.loads(
                (root / "worker-report.json").read_text(encoding="utf-8"),
            )
            self.assertEqual(worker_payload["resource_abort_reason"], "control_file_invalid")
            self.assertEqual(worker_payload["control_failure_reason"], "stale")
            self.assertEqual(worker_payload["submitted"], 0)
            self.assertEqual(worker_payload["off_probe"]["submitted"], 0)
            self.assertTrue(capacity_diagnostic._worker_report_matches(
                worker_payload, capacity_config,
            ))

    def test_composite_parent_producer_round_trips_complete_pair(self) -> None:
        source_sha, app_sha = "a" * 40, "b" * 40
        external_run_id, attempt = "41018394289", "1"
        manifest_raw = b"complete producer-to-sanitizer fixture\n"
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        manifest = {
            "runner_sha": source_sha, "app_target_sha": app_sha,
            "tournaments": [{"user_count": capacity_diagnostic.FIXTURE_USERS}],
        }
        actors = [None] * capacity_diagnostic.FIXTURE_USERS

        def phase_report(workload: str, run_id: str) -> dict[str, Any]:
            window_ms = capacity_diagnostic.ON_WINDOW_MS_BY_WORKLOAD[workload]
            profile_digest = capacity_diagnostic.profile_digest(32, workload)
            window_start, window_end = 100_000, 100_000 + window_ms
            request_id = next(
                f"{index:032x}"
                for index in range(1, 10_000)
                if diagnostic_plan_tool.is_ssr_response_id_eligible(
                    run_id, f"{index:032x}",
                )
            )
            event_at = "2026-10-29T12:00:01+00:00"
            window_start_utc = "2026-10-29T12:00:00+00:00"
            window_end_utc = "2026-10-29T12:00:15+00:00"
            correlation_summary = diagnostic_plan_tool.summarize_ssr_request_correlation(
                selected_request_ids=[request_id],
                submitted_html_count=1, valid_response_id_count=1,
                eligible_response_id_count=1,
                selection_scheme="sha256-runid-requestid-1of8-v1",
                missing_response_id_count=0, duplicate_response_id_count=0,
                malformed_response_id_count=0, run_id=run_id, phase="on",
                window_start_utc=window_start_utc, window_end_utc=window_end_utc,
                nginx_rows=[{
                    "run_id": run_id, "phase": "on", "window_start_utc": window_start_utc,
                    "window_end_utc": window_end_utc, "event_at_utc": event_at,
                    "request_id": request_id, "request_time_ms": 50.0, "cf_ray": None,
                }],
                ssr_rows=[{
                    "run_id": run_id, "phase": "on", "window_start_utc": window_start_utc,
                    "window_end_utc": window_end_utc, "event_at_utc": event_at,
                    "request_id": request_id, "stage": "page_component", "duration_ms": 40.0,
                }],
                stream_rows=[{
                    "run_id": run_id, "phase": "on", "window_start_utc": window_start_utc,
                    "window_end_utc": window_end_utc, "event_at_utc": event_at,
                    "request_id": request_id, "stage": "request_start", "elapsed_ms": 0.5,
                }],
                api_rows=[{
                    "run_id": run_id, "phase": "on", "window_start_utc": window_start_utc,
                    "window_end_utc": window_end_utc, "event_at_utc": event_at,
                    "request_id": request_id, "route_class": "tournament_workspace",
                    "total_ms": 20.0, "sql_ms": 4.0, "max_sql_ms": 2.0,
                    "pool_checkout_wait_ms": 1.0, "pool_connection_hold_ms": 3.0,
                    "compute_ms": 8.0, "sql_count": 2,
                }],
            )
            correlation_summary["ssr_stream_coverage"] = {
                "records": 0, "selector_overflow": 0,
                "selector_overflow_unattributed": 0, "row_cap_records": 0,
                "row_cap_rows": 0, "truncated_records": 0,
                "malformed_records": 0, "capture_marker_records": 1,
                "capture_eligible_requests": 1, "capture_retained_requests": 1,
                "capture_lost_requests": 0, "capture_rows": 1,
                "capture_lost_rows": 0, "capture_truncated_records": 0,
                "capture_malformed_records": 0, "capture_status": "complete",
                "plan_selected": 1, "header_set": 1, "header_already_sent": 0,
                "header_unavailable": 0, "header_error": 0, "selector_invalid": 0,
                "selector_unmatched": 0, "selector_capacity": 0,
                "outcome_truncated_records": 0,
                "status": "none",
            }
            cpu_rows = []
            for service, phase, targets in (
                ("api", "off", 2), ("api", "on", 2),
                ("web", "off", 1), ("web", "on", 1),
            ):
                row_window = 20_000 if phase == "off" else window_ms
                cpu_rows.append({
                    "service": service, "phase": phase,
                    "expected_targets": targets, "observed_targets": targets,
                    "event_count": targets, "cpu_ns": targets * row_window * 1_000,
                    "window_ms_min": row_window, "window_ms_max": row_window,
                    "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                    "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                    "timing_complete": True,
                })
            node_integer_fields = {
                "sample_count", "rss_min_bytes", "rss_max_bytes", "rss_mean_bytes",
                "heap_total_min_bytes", "heap_total_max_bytes", "heap_total_mean_bytes",
                "heap_used_min_bytes", "heap_used_max_bytes", "heap_used_mean_bytes",
                "heap_limit_min_bytes", "heap_limit_max_bytes", "heap_limit_mean_bytes",
                "external_min_bytes", "external_max_bytes", "external_mean_bytes",
                "array_buffers_min_bytes", "array_buffers_max_bytes", "array_buffers_mean_bytes",
                "sampled_window_start_elapsed_ms", "sampled_window_end_elapsed_ms",
                "sampled_window_duration_ms", "cgroup_sample_count",
                "cgroup_memory_current_start_bytes", "cgroup_memory_current_end_bytes",
                "cgroup_memory_current_sampled_max_bytes", "cgroup_memory_peak_start_bytes",
                "cgroup_memory_peak_end_bytes", "cgroup_memory_peak_sampled_max_bytes",
                "memory_events_low_sampled_delta", "memory_events_high_sampled_delta",
                "memory_events_max_sampled_delta", "memory_events_oom_sampled_delta",
                "memory_events_oom_kill_sampled_delta", "memory_events_oom_group_kill_sampled_delta",
                "gc_count", "gc_major_count", "gc_minor_count", "gc_incremental_count",
                "gc_weakcb_count", "gc_other_count",
            }
            node_rows = []
            for phase in ("off", "on"):
                row = {field: 1 for field in node_integer_fields}
                row.update({
                    "service": "web", "phase": phase, "status": "complete",
                    "gc_duration_ms": 0, "gc_status": "complete",
                    "cgroup_memory_status": "complete", "cgroup_memory_reason": "none",
                    "gc_overflow": False,
                })
                row.update({
                    "sample_count": 5, "sampled_window_start_elapsed_ms": 0,
                    "sampled_window_end_elapsed_ms": 20_000 if phase == "off" else window_ms,
                    "sampled_window_duration_ms": 20_000 if phase == "off" else window_ms,
                    "cgroup_sample_count": 5,
                })
                node_rows.append(row)
            telemetry = {
                "schema": 1, "cpu_status": "complete", "cpu_reason": "none",
                "cpu_rows": cpu_rows,
                "node_memory_status": "complete", "node_memory_reason": "none",
                "cgroup_memory_status": "complete", "cgroup_memory_reason": "none",
                "node_memory_rows": node_rows,
                "request_correlation": {"status": "complete", "summary": correlation_summary},
            }
            if workload == capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD:
                telemetry.update({
                    "profile_status": "complete", "profile_reason": "none",
                    "profile_rejections": _profile_rejections(),
                    "profile_rows": [
                        {
                            "service": "api", "expected_targets": 2,
                            "observed_targets": 2, "event_count": 2,
                            "timer": "thread_cpu", "observation_unit": "calls",
                            "total_cpu_us": 2_000_000, "sample_count": None,
                            "sample_class_counts": None,
                            "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                            "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                            "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                            "categories": [{
                                "category": "repo.get_current_user", "cpu_us": 50_000,
                                "observations": 100,
                            }],
                            "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                                 "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                        },
                        {
                            "service": "web", "expected_targets": 1,
                            "observed_targets": 1, "event_count": 1,
                            "timer": "v8_cpu", "observation_unit": "samples",
                            "total_cpu_us": 1_000_000, "sample_count": 100,
                            "sample_class_counts": {
                                "idle": 0, "garbage_collector": 0, "program": 0,
                                "unmapped_busy": 100, "known_category": 0, "unclassified": 0,
                            },
                            "start_lag_ms_min": 0, "start_lag_ms_max": 0,
                            "elapsed_ms_min": 20_000, "elapsed_ms_max": 20_000,
                            "end_lag_ms_min": 0, "end_lag_ms_max": 0,
                            "categories": [{
                                "category": "other", "cpu_us": 1_000_000,
                                "observations": 100,
                            }],
                            "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                                 "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
                        },
                    ],
                })
            failure_evidence = {
                "failure_count": 0,
                "by_phase": {
                    phase: {"failure_count": 0, "error_class_counts": {}, "observed_status_counts": {}}
                    for phase in ("off_probe", "on_worker")
                },
                "records": [], "records_truncated": False,
            }
            phase_request_evidence = {
                "schema": 1, "window_start_ms": window_start, "window_end_ms": window_end,
                "request_start_basis": "client_actual_started_at_utc",
                "submitted_results": 1, "started_in_window_count": 1,
                "started_outside_window_count": 0, "missing_start_timestamp_count": 0,
                "missing_finish_timestamp_count": 0, "completed_by_window_end_count": 1,
                "drain_completed_after_window_count": 0, "cf_ray_present_count": 1,
                "cf_ray_missing_count": 0, "ssr_request_id_singleton_count": 1,
                "ssr_request_id_missing_count": 0, "ssr_request_id_duplicate_count": 0,
                "ssr_request_id_malformed_count": 0, "eligible_response_id_count": 1,
                "retained_sample_count": 1,
                "sample_scheme": capacity_diagnostic.SSR_JOIN_SAMPLE_SCHEME,
                "sample_cap_truncated": False, "status": "complete",
            }
            worker = {
                "status": "complete", "submitted": 1, "completed": 1,
                "http_status_counts": {"200": 1}, "error_counts": {},
                "failure_evidence": failure_evidence,
                "actual_on_request_started_at_utc": None,
                "actual_on_request_finished_at_utc": None,
                "failure_evidence_status": "available",
                "latency_ms": {"sample_count": 1, "p50": 1.0, "p95": 1.0, "p99": 1.0, "max": 1.0},
                "request_window_evidence": phase_request_evidence,
                "resource_abort_reason": None,
                "on_window_start_ms": window_start, "on_window_end_ms": window_end,
                "observed_duration_ms": window_ms,
                "off_probe": {"submitted": 32, "completed": 32, "http_status": 200},
                "max_inflight": 32, "fixture_manifest_bytes": len(manifest_raw),
                "response_bytes_total": 100,
                "process_cpu_windows": [
                    {"window": name, "status": "complete",
                     "cpu_ns": expected * 100_000,
                     "elapsed_ns": expected * 1_000_000,
                     "cores": 0.1}
                    for name, expected in (("off", 20_000), ("on", window_ms))
                ],
            }
            return {
                **capacity_diagnostic.profile_payload(32, workload),
                "report_complete": True, "status": "complete", "passed": True,
                "matrix_credit": False, "slo_credit": False, "diagnostic_credit": False,
                "source_sha": source_sha, "app_target_sha": app_sha,
                "external_run_id": external_run_id, "external_run_attempt": attempt,
                "run_id": run_id, "profile_digest": profile_digest,
                "fixture_manifest_sha256": manifest_sha,
                "fixture_manifest_bytes": len(manifest_raw),
                "namespace_closed": True, "worker": worker,
                "memory_guard": {
                    "status": "complete", "samples": 5,
                    "current_min_bytes": 100, "current_max_bytes": 200,
                    "memory_peak_lifetime_max_bytes": 300,
                    "memory_events_sampled_max_delta": {
                        key: 0 for key in ("low", "high", "max", "oom", "oom_kill", "oom_group_kill")
                    },
                    "target_identity_status": "complete", "terminal_decision": "complete",
                    "terminal_reason": "none", "ssh_material_restored": True,
                },
                "runner_headroom": {
                    "schema": 1, "status": "complete", "reason": "none",
                    "runner_environment": "github-hosted",
                    "identity": {
                        key: True for key in (
                            "outer_pid_namespace_matches_pid1", "outer_mount_namespace_matches_pid1",
                            "outer_cgroup_namespace_matches_pid1", "target_cgroup_namespace_matches_outer",
                            "target_mount_namespace_is_isolated", "target_pid_namespace_is_isolated",
                            "global_cgroup2_mount", "workload_membership_matches_outer",
                        )
                    },
                    "sample_count": 3, "window_seconds": window_ms / 1000,
                    "effective_cpu_capacity_cores": 4.0, "max_cgroup_cpu_usage_cores": 1.0,
                    "max_visible_throttled_periods_delta": 0, "window_scope": "on_window",
                    "window_start_offset_ms": 0, "window_end_offset_ms": window_ms,
                },
                "server_telemetry": telemetry,
                "server_capacity_claim": None,
                "server_capacity_claim_reason": "resource_correlation_not_provided",
                "generator_cpu_evidence": "measured", "remote_plan_cleanup": "complete",
            }

        capacity = phase_report(capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD, "1" * 32)
        profile = phase_report(capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD, "2" * 32)
        args = Namespace(
            manifest="manifest.json", report="unused.json", source_sha=source_sha,
            app_target_sha=app_sha, external_run_id=external_run_id,
            external_run_attempt=attempt, concurrency=32,
            workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
        )
        control_capacity = json.loads(json.dumps(capacity))
        control_capacity["status"] = "incomplete"
        control_capacity["passed"] = False
        control_capacity["worker"]["status"] = "incomplete"
        control_capacity["worker"]["resource_abort_reason"] = "control_file_invalid"
        control_capacity["worker"]["control_failure_reason"] = "snapshot_replaced"
        self.assertIsNotNone(capacity_diagnostic._project_capacity_report(control_capacity))
        with tempfile.TemporaryDirectory() as temporary_dir:
            control_root = Path(temporary_dir)
            args.report = str(control_root / "control-producer-report.json")
            control_state: dict[str, Any] = {}
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", return_value=control_capacity),
            ):
                control_produced = capacity_diagnostic._parent_composite_run(args, control_state)
            self.assertEqual(control_produced["status"], "incomplete")
            self.assertIsNone(control_produced["cpu_profile_phase"])
            self.assertIsNotNone(
                capacity_diagnostic._project_composite_capacity_report(control_produced),
            )
            capacity_diagnostic._write_report(Path(args.report), control_produced)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=control_root / "control-sanitized.json",
                    manifest_path=control_root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                ), "FAIL")
            control_sanitized = json.loads(
                (control_root / "control-sanitized.json").read_text(encoding="ascii"),
            )
            self.assertEqual(
                control_sanitized["capacity_phase"]["worker"]["control_failure_reason"],
                "snapshot_replaced",
            )
            control_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                control_produced, args=args, stage_state=control_state,
            )
            self.assertEqual(
                control_fingerprint["capacity_phase"]["control_failure_reason"],
                "snapshot_replaced",
            )
            fingerprint_path = control_root / "failure-fingerprint.json"
            capacity_diagnostic._write_parent_failure_fingerprint(
                fingerprint_path, control_fingerprint,
            )
            self.assertEqual(
                json.loads(fingerprint_path.read_text(encoding="ascii"))
                ["capacity_phase"]["control_failure_reason"],
                "snapshot_replaced",
            )
            malformed_control = json.loads(json.dumps(control_produced))
            malformed_control["capacity_phase"]["worker"]["control_failure_reason"] = (
                "secret-control-reason-value"
            )
            self.assertIsNone(
                capacity_diagnostic._project_composite_capacity_report(malformed_control),
            )
            malformed_path = control_root / "malformed-control-report.json"
            capacity_diagnostic._write_report(malformed_path, malformed_control)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                with self.assertRaises(
                    capacity_diagnostic._CapacitySanitizationError,
                ) as caught:
                    capacity_diagnostic.sanitize_capacity_report(
                        input_path=malformed_path,
                        output_path=control_root / "malformed-sanitized.json",
                        manifest_path=control_root / "manifest.json",
                        source_sha=source_sha, app_target_sha=app_sha,
                        run_id=external_run_id, attempt=attempt,
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
            self.assertNotIn(
                "secret-control-reason-value",
                json.dumps(caught.exception.payload, sort_keys=True),
            )
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            args.report = str(root / "producer-report.json")
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=[capacity, profile]),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                produced = capacity_diagnostic._parent_composite_run(args, {})
            self.assertEqual(produced["status"], "complete")
            self.assertTrue(produced["passed"])
            capacity_diagnostic._write_report(Path(args.report), produced)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=root / "sanitized.json",
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                )
            self.assertEqual(decision, "PASS")
            sanitized = json.loads((root / "sanitized.json").read_text(encoding="ascii"))
            self.assertEqual(sanitized["phase_run_ids"], ["1" * 32, "2" * 32])
            self.assertTrue(sanitized["namespace_closed"])
            self.assertTrue(sanitized["capacity_phase"]["passed"])
            self.assertTrue(sanitized["cpu_profile_phase"]["attribution_only"])
            self.assertFalse(sanitized["cpu_profile_phase"]["performance_credit"])
            self.assertFalse(sanitized["matrix_credit"])
            self.assertFalse(sanitized["slo_credit"])
            self.assertFalse(sanitized["diagnostic_credit"])
            marker_body = (
                b'<span data-testid="tournament-detail-lifecycle" '
                b'data-ssr-workspace-ready="false"></span>'
                b'<span class="header-profile-avatar"></span>'
                b'<section class="route-loading-shell"></section>'
            )
            content_type_ok, marker_ok, marker_flags, marker_parse_outcome = (
                external_load._authenticated_html_marker_details(
                    "", marker_body, content_type_is_html=True,
                )
            )
            marker_result = external_load.RequestResult(
                "on", "GET", "/private/marker-failure-path", 200, 100.0,
                False, len(marker_body), html_content_type_ok=content_type_ok,
                html_page_marker_ok=marker_ok, html_content_encoding="identity",
                html_marker_flags=marker_flags,
                html_marker_parse_outcome=marker_parse_outcome,
                error_kind="page_marker_missing", observed_status=200,
                started_at_utc="2026-10-29T12:00:01+00:00",
                finished_at_utc="2026-10-29T12:00:02+00:00",
            )
            marker_profile = json.loads(json.dumps(profile))
            marker_profile["status"] = "incomplete"
            marker_profile["passed"] = False
            marker_profile["worker"]["status"] = "failed"
            marker_profile["worker"]["error_counts"] = {"page_marker_missing": 1}
            marker_profile["worker"]["failure_evidence"] = capacity_diagnostic._failure_evidence(
                on_results=[marker_result],
            )
            marker_profile["worker"]["latency_ms"].update({
                "sample_count": 1, "p50": 100.0, "p95": 100.0,
                "p99": 100.0, "max": 100.0,
            })
            args.report = str(root / "producer-marker-failure-report.json")
            marker_state: dict[str, Any] = {}
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=[capacity, marker_profile]),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                marker_produced = capacity_diagnostic._parent_composite_run(args, marker_state)
            self.assertEqual(marker_produced["status"], "incomplete")
            self.assertFalse(marker_produced["passed"])
            self.assertFalse(marker_produced["matrix_credit"])
            self.assertFalse(marker_produced["slo_credit"])
            self.assertFalse(marker_produced["diagnostic_credit"])
            capacity_diagnostic._write_report(Path(args.report), marker_produced)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                marker_decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=root / "sanitized-marker-failure.json",
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                )
            self.assertEqual(marker_decision, "FAIL")
            marker_sanitized = json.loads(
                (root / "sanitized-marker-failure.json").read_text(encoding="ascii"),
            )
            self.assertEqual(marker_sanitized["status"], "incomplete")
            self.assertEqual(
                marker_sanitized["cpu_profile_phase"]["worker"]["error_counts"],
                {"page_marker_missing": 1},
            )
            self.assertEqual(
                marker_sanitized["cpu_profile_phase"]["worker"]["failure_evidence"]
                ["records"][0]["html_marker_diagnostics"],
                {
                    "response_bytes": len(marker_body), "content_type": "html",
                    "content_encoding": "identity", "parse_outcome": "parsed",
                    "markers": {
                        "authenticated_header": True, "detail_fallback": True,
                        "lifecycle": True, "workspace_ready": False,
                    },
                },
            )
            marker_json = json.dumps(marker_sanitized)
            self.assertNotIn("/private/marker-failure-path", marker_json)
            self.assertNotIn(marker_body.decode("ascii"), marker_json)
            self.assertFalse(marker_sanitized["cpu_profile_phase"]["performance_credit"])
            self.assertFalse(marker_sanitized["matrix_credit"])
            self.assertFalse(marker_sanitized["slo_credit"])
            self.assertFalse(marker_sanitized["diagnostic_credit"])
            valid_phase_identity = capacity_diagnostic._composite_phase_identity_binding(
                marker_produced, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id=external_run_id, external_run_attempt=attempt,
                manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            )
            self.assertEqual(valid_phase_identity["status"], "validated")
            self.assertEqual(valid_phase_identity["cpu_profile_phase"]["run_id"], "2" * 32)
            self.assertEqual(valid_phase_identity["cpu_profile_phase"]["window_ms"], 20_000)
            wrong_capacity_outer_id = json.loads(json.dumps(marker_produced))
            wrong_capacity_outer_id["phase_run_ids"][0] = "a" * 32
            capacity_identity_rejected = capacity_diagnostic._composite_phase_identity_binding(
                wrong_capacity_outer_id, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id=external_run_id, external_run_attempt=attempt,
                manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            )
            self.assertEqual(capacity_identity_rejected["status"], "partial")
            self.assertIsNone(capacity_identity_rejected["capacity_phase"])
            self.assertEqual(capacity_identity_rejected["cpu_profile_phase"]["run_id"], "2" * 32)
            wrong_profile_outer_digest = json.loads(json.dumps(marker_produced))
            wrong_profile_outer_digest["phase_profile_digests"][1] = "f" * 64
            profile_identity_rejected = capacity_diagnostic._composite_phase_identity_binding(
                wrong_profile_outer_digest, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id=external_run_id, external_run_attempt=attempt,
                manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            )
            self.assertEqual(profile_identity_rejected["status"], "partial")
            self.assertEqual(profile_identity_rejected["capacity_phase"]["run_id"], "1" * 32)
            self.assertIsNone(profile_identity_rejected["cpu_profile_phase"])
            malformed_outer_ids = json.loads(json.dumps(marker_produced))
            malformed_outer_ids["phase_run_ids"] = ["not-a-run-id"]
            self.assertEqual(
                capacity_diagnostic._composite_phase_identity_binding(
                    malformed_outer_ids, source_sha=source_sha, app_target_sha=app_sha,
                    external_run_id=external_run_id, external_run_attempt=attempt,
                    manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
                )["status"],
                "unavailable",
            )

            invalid_marker_profile = json.loads(json.dumps(marker_profile))
            invalid_marker_profile["worker"]["failure_evidence"]["records"][0][
                "html_marker_diagnostics"]["response_bytes"] = "invalid-size-type"
            args.report = str(root / "producer-invalid-marker-report.json")
            invalid_marker_state: dict[str, Any] = {}
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=[capacity, invalid_marker_profile]),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                invalid_marker_produced = capacity_diagnostic._parent_composite_run(
                    args, invalid_marker_state,
                )
            self.assertEqual(invalid_marker_produced["status"], "incomplete")
            invalid_marker_path = Path(args.report)
            capacity_diagnostic._write_report(invalid_marker_path, invalid_marker_produced)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                with self.assertRaises(
                    capacity_diagnostic._CapacitySanitizationError,
                ) as caught_marker:
                    capacity_diagnostic.sanitize_capacity_report(
                        input_path=invalid_marker_path,
                        output_path=root / "rejected-invalid-marker.json",
                        manifest_path=root / "manifest.json", source_sha=source_sha,
                        app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
            rejection = caught_marker.exception.payload
            self.assertEqual(rejection["field"], "cpu_profile_phase")
            self.assertEqual(rejection["projection_reason"], "phase_projection_rejected")
            self.assertEqual(rejection["phase_projection_detail"], {
                "phase": "cpu_profile_phase", "field": "worker.failure_evidence",
                "reason": "failure_evidence_rejected", "value_type": "object", "present": True,
            })
            self.assertEqual(rejection["phase_identity_binding"]["status"], "validated")
            self.assertEqual(
                rejection["phase_identity_binding"]["cpu_profile_phase"]["run_id"],
                "2" * 32,
            )
            self.assertEqual(
                rejection["phase_identity_binding"]["cpu_profile_phase"]["window_ms"],
                20_000,
            )
            rejection_json = json.dumps(rejection)
            self.assertNotIn("invalid-size-type", rejection_json)
            self.assertNotIn("/private/marker-failure-path", rejection_json)
            fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                invalid_marker_produced, args=args, stage_state=invalid_marker_state,
            )
            self.assertFalse(fingerprint["binding_valid"])
            self.assertEqual(fingerprint["phase_identity_binding"]["status"], "validated")
            self.assertEqual(
                fingerprint["phase_identity_binding"]["cpu_profile_phase"]["window_ms"],
                20_000,
            )
            self.assertFalse(fingerprint["passed"])
            self.assertFalse(fingerprint["matrix_credit"])
            self.assertFalse(fingerprint["slo_credit"])
            self.assertFalse(fingerprint["diagnostic_credit"])
            profile_source_mismatch = json.loads(json.dumps(invalid_marker_produced))
            profile_source_mismatch["cpu_profile_phase"]["source_sha"] = "f" * 40
            partial_phase_identity = capacity_diagnostic._composite_phase_identity_binding(
                profile_source_mismatch, source_sha=source_sha, app_target_sha=app_sha,
                external_run_id=external_run_id, external_run_attempt=attempt,
                manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            )
            self.assertEqual(partial_phase_identity["status"], "partial")
            self.assertIsNotNone(partial_phase_identity["capacity_phase"])
            self.assertIsNone(partial_phase_identity["cpu_profile_phase"])
            self.assertEqual(
                capacity_diagnostic._composite_phase_identity_binding(
                    invalid_marker_produced, source_sha="f" * 40,
                    app_target_sha=app_sha, external_run_id=external_run_id,
                    external_run_attempt=attempt, manifest_sha256=manifest_sha,
                    manifest_bytes=len(manifest_raw),
                )["status"],
                "unavailable",
            )
            args.report = str(root / "producer-report.json")
            complete_cli_output = root / "sanitized-by-cli.json"
            complete_diagnostic = root / "should-not-exist.json"
            complete_stdout = io.StringIO()
            with (
                patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, manifest, actors),
                ),
                redirect_stdout(complete_stdout),
            ):
                self.assertEqual(capacity_diagnostic.main([
                    "sanitize-report", "--input", args.report,
                    "--output", str(complete_cli_output),
                    "--manifest", str(root / "manifest.json"),
                    "--source-sha", source_sha, "--app-target-sha", app_sha,
                    "--external-run-id", external_run_id,
                    "--external-run-attempt", attempt,
                    "--workload", capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    "--diagnostic-output", str(complete_diagnostic),
                ]), 0)
            self.assertEqual(complete_stdout.getvalue(), "PASS\n")
            self.assertTrue(complete_cli_output.is_file())
            self.assertFalse(complete_diagnostic.exists())

            for annotation_index, invalid_annotation in enumerate((
                {**profile, "attribution_only": 1},
                {**profile, "performance_credit": True},
                {**profile, "capacity_quantile_member": 0},
                {**profile, "private-unexpected-field-name": "private-value"},
                {key: value for key, value in profile.items()
                 if key != "performance_credit"},
                {key: value for key, value in profile.items()
                 if key not in {"attribution_only", "performance_credit", "capacity_quantile_member"}},
            )):
                with self.subTest(annotation_index=annotation_index):
                    self.assertIsNone(capacity_diagnostic._project_composite_phase(
                        invalid_annotation,
                        expected_workload=capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD,
                    ))
            annotation_detail = capacity_diagnostic._composite_projection_failure_detail({
                **produced, "cpu_profile_phase": {**profile, "performance_credit": True},
            })
            self.assertEqual(annotation_detail["field"], "cpu_profile_phase")
            self.assertEqual(annotation_detail["projection_reason"], "profile_annotation_mismatch")
            self.assertIsNone(capacity_diagnostic._project_composite_phase(
                {**capacity, "attribution_only": True,
                 "performance_credit": False, "capacity_quantile_member": False},
                expected_workload=capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
            ))

            profile_failure = capacity_diagnostic._parent_failure_receipt(
                error_class="ValueError", stage="remote_plan_prepare",
                source_sha=source_sha, app_target_sha=app_sha,
                external_run_id=external_run_id, external_run_attempt=attempt,
                run_id="3" * 32,
                profile_digest_value=capacity_diagnostic.profile_digest(
                    32, capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD,
                ),
                manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
                concurrency=32, prepare_lifecycle={}, cleanup_lifecycle={},
                cleanup_ok=False,
                workload=capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD,
            )
            args.report = str(root / "producer-incomplete-profile.json")
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=[capacity, profile_failure]),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                produced_incomplete = capacity_diagnostic._parent_composite_run(args, {})
            self.assertEqual(produced_incomplete["status"], "incomplete")
            self.assertIs(produced_incomplete["cpu_profile_phase"]["attribution_only"], True)
            capacity_diagnostic._write_report(Path(args.report), produced_incomplete)
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                incomplete_decision = capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=root / "sanitized-incomplete.json",
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                )
            self.assertEqual(incomplete_decision, "FAIL")
            sanitized_incomplete = json.loads(
                (root / "sanitized-incomplete.json").read_text(encoding="ascii"),
            )
            self.assertEqual(sanitized_incomplete["status"], "incomplete")
            self.assertEqual(sanitized_incomplete["cpu_profile_phase"]["stage"], "remote_plan_prepare")
            self.assertNotIn("attribution_only", sanitized_incomplete["cpu_profile_phase"])
            self.assertFalse(sanitized_incomplete["matrix_credit"])
            self.assertFalse(sanitized_incomplete["slo_credit"])
            self.assertFalse(sanitized_incomplete["diagnostic_credit"])

            correlation_gap_capacity = json.loads(json.dumps(capacity))
            selected_request_ids: list[str] = []
            for index in range(1, 20_000):
                request_id = f"{index:032x}"
                if diagnostic_plan_tool.is_ssr_response_id_eligible(
                    correlation_gap_capacity["run_id"], request_id,
                ):
                    selected_request_ids.append(request_id)
                    if len(selected_request_ids) == 500:
                        break
            self.assertEqual(len(selected_request_ids), 500)
            correlation_window_start = "2026-10-29T12:00:00+00:00"
            correlation_window_end = "2026-10-29T12:02:00+00:00"
            correlation_event_at = "2026-10-29T12:00:01+00:00"

            def correlated_row(request_id: str) -> dict[str, Any]:
                return {
                    "run_id": correlation_gap_capacity["run_id"], "phase": "on",
                    "window_start_utc": correlation_window_start,
                    "window_end_utc": correlation_window_end,
                    "event_at_utc": correlation_event_at, "request_id": request_id,
                }

            correlation_gap = diagnostic_plan_tool.summarize_ssr_request_correlation(
                selected_request_ids=selected_request_ids,
                submitted_html_count=4_067, valid_response_id_count=4_067,
                eligible_response_id_count=500,
                selection_scheme="sha256-runid-requestid-1of8-v1",
                missing_response_id_count=0, duplicate_response_id_count=0,
                malformed_response_id_count=0,
                run_id=correlation_gap_capacity["run_id"], phase="on",
                window_start_utc=correlation_window_start,
                window_end_utc=correlation_window_end,
                nginx_rows=[
                    {**correlated_row(request_id), "request_time_ms": 50.0, "cf_ray": None}
                    for request_id in selected_request_ids
                ],
                ssr_rows=[
                    {**correlated_row(request_id), "stage": "page_component", "duration_ms": 40.0}
                    for request_id in selected_request_ids
                ],
                stream_rows=[
                    {**correlated_row(request_id), "stage": "request_start", "elapsed_ms": 0.5}
                    for request_id in selected_request_ids
                ],
                # One selected API event is absent; the other 499 are joined.
                api_rows=[
                    {**correlated_row(request_id), "route_class": "tournament_workspace",
                     "total_ms": 20.0, "sql_ms": 4.0, "max_sql_ms": 2.0,
                     "pool_checkout_wait_ms": 1.0, "pool_connection_hold_ms": 3.0,
                     "compute_ms": 8.0, "sql_count": 2}
                    for request_id in selected_request_ids[:-1]
                ],
                source_collection_reason={"api": "complete", "web": "complete"},
            )
            correlation_gap["ssr_stream_coverage"] = {
                **capacity["server_telemetry"]["request_correlation"]["summary"]
                ["ssr_stream_coverage"],
            }
            correlation_gap_capacity["server_telemetry"]["request_correlation"] = {
                "status": "incomplete", "summary": correlation_gap,
            }
            correlation_gap_capacity["status"] = "incomplete"
            correlation_gap_capacity["passed"] = False
            correlation_gap_capacity["worker"]["submitted"] = 4_067
            correlation_gap_capacity["worker"]["completed"] = 4_067
            correlation_gap_capacity["worker"]["http_status_counts"] = {"200": 4_067}
            correlation_gap_capacity["worker"]["latency_ms"] = {
                "sample_count": 4_067, "p50": 949.411, "p95": 1_333.597,
                "p99": 1_999.994, "max": 2_297.31,
            }
            correlation_gap_capacity["worker"]["resource_abort_reason"] = "window_complete"
            correlation_gap_capacity["worker"]["request_window_evidence"].update({
                "submitted_results": 4_067, "started_in_window_count": 4_067,
                "completed_by_window_end_count": 4_035,
                "drain_completed_after_window_count": 32,
                "cf_ray_present_count": 4_067, "cf_ray_missing_count": 0,
                "ssr_request_id_singleton_count": 4_067,
                "eligible_response_id_count": 500, "retained_sample_count": 500,
            })
            self.assertIsNotNone(
                capacity_diagnostic._project_capacity_report(correlation_gap_capacity),
            )
            self.assertTrue(
                capacity_diagnostic._capacity_phase_allows_profile_attribution(
                    capacity_diagnostic._project_capacity_report(correlation_gap_capacity),
                ),
            )

            # The continuation accepts only the normal end-of-window sentinel.
            # A real abort, failed HTTP response, incomplete collection, or
            # damaged ID sample still refuses the profile phase.
            for invalid_capacity in (
                {**correlation_gap_capacity,
                 "worker": {**correlation_gap_capacity["worker"],
                            "resource_abort_reason": "memory_event"}},
                {**correlation_gap_capacity,
                 "worker": {**correlation_gap_capacity["worker"],
                            "http_status_counts": {"200": 4_066, "503": 1}}},
                {**correlation_gap_capacity,
                 "worker": {**correlation_gap_capacity["worker"],
                            "request_window_evidence": {
                                **correlation_gap_capacity["worker"]["request_window_evidence"],
                                "status": "incomplete",
                            }}},
                {**correlation_gap_capacity,
                 "server_telemetry": {
                     **correlation_gap_capacity["server_telemetry"],
                     "request_correlation": {
                         "status": "incomplete",
                         "summary": {
                             **correlation_gap,
                             "cohort": {
                                 **correlation_gap["cohort"],
                                 "selected_sample_malformed_ids": 1,
                             },
                         },
                     },
                 }},
                {**correlation_gap_capacity,
                 "server_telemetry": {
                     **correlation_gap_capacity["server_telemetry"],
                     "request_correlation": {
                         "status": "incomplete",
                         "summary": {
                             **correlation_gap,
                             "coverage": {
                                 **correlation_gap["coverage"],
                                 "source_rows_truncated": {
                                     "nginx": False, "ssr": False,
                                     "stream": False, "api": True,
                                 },
                             },
                         },
                     },
                 }},
            ):
                with self.subTest(resource_abort_reason=invalid_capacity["worker"].get(
                        "resource_abort_reason")):
                    self.assertFalse(
                        capacity_diagnostic._capacity_phase_allows_profile_attribution(
                            invalid_capacity,
                        ),
                    )
            args.report = str(root / "producer-correlation-gap.json")
            profile_calls: list[str] = []

            def run_phase(phase_args: Namespace, _state: dict[str, Any]) -> dict[str, Any]:
                profile_calls.append(phase_args.workload)
                return (correlation_gap_capacity
                        if phase_args.workload == capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
                        else profile)

            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=run_phase),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                correlation_gap_report = capacity_diagnostic._parent_composite_run(args, {})
            self.assertEqual(profile_calls, [
                capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD,
                capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD,
            ])
            self.assertEqual(correlation_gap_report["status"], "incomplete")
            self.assertFalse(correlation_gap_report["passed"])
            self.assertTrue(correlation_gap_report["namespace_closed"])
            self.assertEqual(correlation_gap_report["remote_plan_cleanup"], "complete")
            self.assertIsNotNone(
                capacity_diagnostic._project_composite_capacity_report(correlation_gap_report),
            )
            capacity_diagnostic._write_report(Path(args.report), correlation_gap_report)
            correlation_gap_output = root / "sanitized-correlation-gap.json"
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=correlation_gap_output,
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                ), "FAIL")
            sanitized_correlation_gap = json.loads(
                correlation_gap_output.read_text(encoding="ascii"),
            )
            self.assertEqual(sanitized_correlation_gap["status"], "incomplete")
            self.assertFalse(sanitized_correlation_gap["passed"])
            self.assertFalse(sanitized_correlation_gap["matrix_credit"])
            self.assertFalse(sanitized_correlation_gap["slo_credit"])
            self.assertFalse(sanitized_correlation_gap["diagnostic_credit"])

            # A bounded rejection counter survives the full composite report,
            # sanitizer, and failure-fingerprint path without granting credit.
            rejected_profile = json.loads(json.dumps(profile))
            rejected_profile["status"] = "incomplete"
            rejected_profile["passed"] = False
            telemetry = rejected_profile["server_telemetry"]
            telemetry["profile_status"] = "incomplete"
            telemetry["profile_reason"] = "invalid_profile"
            telemetry["profile_rejections"] = _profile_rejections()
            telemetry["profile_rejections"]["service_counts"]["api"]["profile_aggregate"] = 1
            telemetry["profile_rows"][0].update({
                "observed_targets": 1, "event_count": 1, "total_cpu_us": None,
                "start_lag_ms_min": None, "start_lag_ms_max": None,
                "elapsed_ms_min": None, "elapsed_ms_max": None,
                "end_lag_ms_min": None, "end_lag_ms_max": None,
                "categories": [],
                "function_details": {"top_self": [], "top_cumulative": [], "top_samples": [],
                                     "mapped_self_cpu_us": 0, "mapped_sample_count": 0},
            })
            args.report = str(root / "producer-profile-rejection.json")
            rejection_state: dict[str, Any] = {}
            with (
                patch.object(capacity_diagnostic, "_read_manifest", return_value=(manifest_raw, manifest, actors)),
                patch.object(capacity_diagnostic, "_parent_run_once", side_effect=[capacity, rejected_profile]),
                patch.object(capacity_diagnostic, "_composite_wait_for_profile_gap", return_value=True),
            ):
                rejection_report = capacity_diagnostic._parent_composite_run(args, rejection_state)
            self.assertEqual(rejection_report["status"], "incomplete")
            projected_rejection = capacity_diagnostic._project_composite_capacity_report(rejection_report)
            self.assertIsNotNone(projected_rejection)
            capacity_diagnostic._write_report(Path(args.report), rejection_report)
            rejection_output = root / "sanitized-profile-rejection.json"
            with patch.object(
                capacity_diagnostic, "_read_manifest",
                return_value=(manifest_raw, manifest, actors),
            ):
                self.assertEqual(capacity_diagnostic.sanitize_capacity_report(
                    input_path=Path(args.report), output_path=rejection_output,
                    manifest_path=root / "manifest.json", source_sha=source_sha,
                    app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                ), "FAIL")
            sanitized_rejection = json.loads(rejection_output.read_text(encoding="ascii"))
            self.assertEqual(
                sanitized_rejection["cpu_profile_phase"]["server_telemetry"]
                ["profile_rejections"]["service_counts"]["api"]["profile_aggregate"],
                1,
            )
            self.assertFalse(sanitized_rejection["matrix_credit"])
            self.assertFalse(sanitized_rejection["slo_credit"])
            self.assertFalse(sanitized_rejection["diagnostic_credit"])
            rejection_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                rejection_report, args=args, stage_state=rejection_state,
            )
            self.assertEqual(
                rejection_fingerprint["cpu_profile_phase"]["profile_rejections"]
                ["service_counts"]["api"]["profile_aggregate"],
                1,
            )

    def test_composite_projection_accepts_completed_pair_and_profile_failure(self) -> None:
        source_sha = "a" * 40
        app_sha = "b" * 40
        manifest_raw = b"composite diagnostic manifest fixture\n"
        manifest_sha = hashlib.sha256(manifest_raw).hexdigest()
        external_run_id = "41018394289"
        attempt = "1"
        capacity_run_id, profile_run_id = "1" * 32, "2" * 32
        capacity_workload = capacity_diagnostic.HTML_CAPACITY_120S_WORKLOAD
        profile_workload = capacity_diagnostic.HTML_CPU_PROFILE_20S_WORKLOAD
        capacity_digest = capacity_diagnostic.profile_digest(32, capacity_workload)
        profile_digest = capacity_diagnostic.profile_digest(32, profile_workload)
        phase_common = {
            "source_sha": source_sha, "app_target_sha": app_sha,
            "external_run_id": external_run_id, "external_run_attempt": attempt,
            "fixture_manifest_sha256": manifest_sha,
            "fixture_manifest_bytes": len(manifest_raw), "concurrency": 32,
            "namespace_closed": True, "remote_plan_cleanup": "complete",
            "status": "complete", "passed": True,
        }
        capacity_phase = {
            **phase_common, "workload": capacity_workload,
            "run_id": capacity_run_id, "profile_digest": capacity_digest,
            "worker": {
                "request_window_evidence": {
                    "schema": 1, "window_start_ms": 10,
                    "window_end_ms": 120_010,
                    "request_start_basis": "client_actual_started_at_utc",
                    "submitted_results": 1, "started_in_window_count": 1,
                    "started_outside_window_count": 0,
                    "missing_start_timestamp_count": 0,
                    "missing_finish_timestamp_count": 0,
                    "completed_by_window_end_count": 1,
                    "drain_completed_after_window_count": 0,
                    "cf_ray_present_count": 1, "cf_ray_missing_count": 0,
                    "ssr_request_id_singleton_count": 1,
                    "ssr_request_id_missing_count": 0,
                    "ssr_request_id_duplicate_count": 0,
                    "ssr_request_id_malformed_count": 0,
                    "eligible_response_id_count": 1, "retained_sample_count": 1,
                    "sample_scheme": capacity_diagnostic.SSR_JOIN_SAMPLE_SCHEME,
                    "sample_cap_truncated": False, "status": "complete",
                },
                "on_window_start_ms": 10, "on_window_end_ms": 120_010,
            },
        }
        profile_phase = {
            **phase_common, "workload": profile_workload,
            "run_id": profile_run_id, "profile_digest": profile_digest,
            "server_telemetry": {
                "profile_status": "complete", "profile_reason": "none",
                "profile_rejections": _profile_rejections(),
            },
        }
        composite = {
            "schema": capacity_diagnostic.SCHEMA, "report_complete": True,
            "workload": capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            "fixture_kind": capacity_diagnostic.HTML_COMPOSITE_FIXTURE_KIND,
            "status": "complete", "passed": True,
            "matrix_credit": False, "slo_credit": False, "diagnostic_credit": False,
            "source_sha": source_sha, "app_target_sha": app_sha,
            "external_run_id": external_run_id, "external_run_attempt": attempt,
            "run_id": "3" * 32,
            "profile_digest": capacity_diagnostic.profile_digest(
                32, capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ),
            "fixture_manifest_sha256": manifest_sha,
            "fixture_manifest_bytes": len(manifest_raw),
            "fixture_tournaments": capacity_diagnostic.FIXTURE_TOURNAMENTS,
            "fixture_users": capacity_diagnostic.FIXTURE_USERS,
            "actors": capacity_diagnostic.FIXTURE_USERS,
            "concurrency": 32, "max_inflight": 32,
            "load_model": "closed_loop_best_effort",
            "phase_windows_ms": [120_000, 20_000],
            "phase_workloads": [capacity_workload, profile_workload],
            "phase_gap_ms": 5_000,
            "phase_run_ids": [capacity_run_id, profile_run_id],
            "phase_profile_digests": [capacity_digest, profile_digest],
            "same_fixture_manifest": True,
            # The nested inputs are placeholders because this test isolates the
            # parent projection/join; the phase projector below supplies its
            # independently bound, already-projected phase values.
            "capacity_phase": {"test_input": "capacity"},
            "cpu_profile_phase": {"test_input": "profile"},
            "capacity_quantiles_scope": "capacity_phase_on_window_only",
            "profile_latency_scope": "excluded",
            "remote_plan_cleanup": "complete", "namespace_closed": True,
            "maximum_wall_seconds": 600, "wall_elapsed_seconds": 150.0,
            "wall_budget_exceeded": False,
        }

        def project_phase(_value: Any, *, expected_workload: str) -> dict[str, Any] | None:
            if expected_workload == capacity_workload:
                return dict(capacity_phase)
            if expected_workload == profile_workload:
                return dict(profile_phase)
            return None

        with patch.object(capacity_diagnostic, "_project_composite_phase", side_effect=project_phase):
            projected = capacity_diagnostic._project_capacity_report(composite)
            self.assertIsNotNone(projected)
            self.assertEqual(projected["status"], "complete")
            self.assertTrue(projected["namespace_closed"])
            self.assertTrue(projected["capacity_phase"]["passed"])
            self.assertFalse(projected["cpu_profile_phase"]["performance_credit"])
            self.assertFalse(projected["cpu_profile_phase"]["capacity_quantile_member"])
            complete_fingerprint = capacity_diagnostic._parent_failure_fingerprint(
                composite,
                args=Namespace(
                    concurrency=32, source_sha=source_sha, app_target_sha=app_sha,
                    external_run_id=external_run_id, external_run_attempt=attempt,
                    workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                ),
                stage_state={},
            )
            self.assertTrue(complete_fingerprint["binding_valid"])
            self.assertEqual(complete_fingerprint["cpu_profile_phase"]["kind"], "phase_report")
            self.assertEqual(complete_fingerprint["phase_run_ids"], [capacity_run_id, profile_run_id])
            over_budget = {
                **composite,
                "status": "incomplete",
                "passed": False,
                "wall_elapsed_seconds": 600.0,
                "wall_budget_exceeded": True,
            }
            with patch.object(
                capacity_diagnostic, "_project_composite_phase", side_effect=project_phase,
            ):
                projected_over_budget = capacity_diagnostic._project_capacity_report(over_budget)
            self.assertIsNotNone(projected_over_budget)
            self.assertEqual(projected_over_budget["status"], "incomplete")
            self.assertFalse(projected_over_budget["passed"])
            self.assertTrue(projected_over_budget["namespace_closed"])
            self.assertTrue(projected_over_budget["wall_budget_exceeded"])
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                projected_over_budget, source_sha=source_sha, app_target_sha=app_sha,
                run_id=external_run_id, attempt=attempt, manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ), "FAIL")
            for malformed_overrun in (
                {**over_budget, "status": "complete"},
                {**over_budget, "passed": True},
                {**over_budget, "wall_elapsed_seconds": 599.0},
            ):
                with patch.object(
                    capacity_diagnostic, "_project_composite_phase", side_effect=project_phase,
                ):
                    self.assertIsNone(
                        capacity_diagnostic._project_capacity_report(malformed_overrun),
                    )
            with tempfile.TemporaryDirectory() as temporary_dir:
                root = Path(temporary_dir)
                input_path, output_path = root / "input.json", root / "output.json"
                capacity_diagnostic._write_report(input_path, composite)
                with patch.object(
                    capacity_diagnostic, "_read_manifest",
                    return_value=(manifest_raw, {"runner_sha": source_sha, "app_target_sha": app_sha}, []),
                ):
                    decision = capacity_diagnostic.sanitize_capacity_report(
                        input_path=input_path, output_path=output_path,
                        manifest_path=root / "manifest.json", source_sha=source_sha,
                        app_target_sha=app_sha, run_id=external_run_id, attempt=attempt,
                        workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
                    )
                self.assertEqual(decision, "PASS")
                sanitized = json.loads(output_path.read_text(encoding="ascii"))
                self.assertEqual(sanitized["phase_run_ids"], [capacity_run_id, profile_run_id])
                self.assertFalse(sanitized["matrix_credit"])
                self.assertFalse(sanitized["slo_credit"])
                self.assertFalse(sanitized["diagnostic_credit"])

        profile_failure = capacity_diagnostic._parent_failure_receipt(
            error_class="ValueError", stage="remote_plan_prepare",
            source_sha=source_sha, app_target_sha=app_sha,
            external_run_id=external_run_id, external_run_attempt=attempt,
            run_id=profile_run_id, profile_digest_value=profile_digest,
            manifest_sha256=manifest_sha, manifest_bytes=len(manifest_raw),
            concurrency=32, prepare_lifecycle={}, cleanup_lifecycle={},
            cleanup_ok=False, workload=profile_workload,
        )
        profile_failed_composite = {
            **composite, "status": "incomplete", "passed": False,
            "remote_plan_cleanup": "incomplete", "namespace_closed": False,
            "capacity_phase": {"test_input": "capacity"},
            "cpu_profile_phase": profile_failure,
        }
        project_phase = capacity_diagnostic._project_composite_phase
        with patch.object(capacity_diagnostic, "_project_composite_phase", side_effect=(
            lambda _value, *, expected_workload: dict(capacity_phase)
            if expected_workload == capacity_workload
            else project_phase(
                profile_failure, expected_workload=expected_workload,
            )
        )):
            projected_failure = capacity_diagnostic._project_capacity_report(profile_failed_composite)
            self.assertIsNotNone(projected_failure)
            self.assertEqual(projected_failure["cpu_profile_phase"]["workload"], profile_workload)
            self.assertEqual(projected_failure["cpu_profile_phase"]["stage"], "remote_plan_prepare")
            self.assertTrue(projected_failure["capacity_phase"]["namespace_closed"])
            self.assertFalse(projected_failure["namespace_closed"])
            self.assertEqual(capacity_diagnostic.evaluate_capacity_report(
                profile_failed_composite, source_sha=source_sha, app_target_sha=app_sha,
                run_id=external_run_id, attempt=attempt, manifest_sha256=manifest_sha,
                workload=capacity_diagnostic.HTML_COMPOSITE_WORKLOAD,
            ), "FAIL")
