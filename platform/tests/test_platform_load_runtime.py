from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from collections.abc import Callable
from unittest.mock import patch

from tools.platform_load_runtime import (
    LoadRuntimeBudget,
    LoadRuntimeBudgetExceeded,
    NamespaceCapabilityError,
    NamespaceIntegrityError,
    ProgressCheckpoint,
    WORKER_REPORT_SCHEMA,
    _closed_failure_report,
    _await_namespace_ready,
    _captured_chain_closed,
    _namespace_command,
    _namespace_closed,
    _reap_captured_chain,
    _read_closed_report,
    _read_progress_checkpoint,
    _read_process_starttime,
    _read_process_state,
    _reap_after_signal,
    _verify_expected_parent,
    probe_pid_namespace_capability,
    run_supervised,
    write_closed_progress_artifact,
    worker_entry,
)
from tools.platform_load_namespace import _kill_tree


WORKER_SCRIPT = textwrap.dedent(
    """
    import json, os, signal, subprocess, sys, time
    from pathlib import Path

    config = json.loads(Path(os.environ['PLATFORM_LOAD_WORKER_CONFIG']).read_text())
    report = Path(config['worker_report_path'])
    mode = config.get('mode', 'success')
    if mode == 'success':
        report.write_text(json.dumps({
            'worker_report_schema': 2,
            'report_complete': True,
            'namespace_closed': False,
            'passed': True,
            'acceptance': {'passed': True, 'decision': 'PASS'},
        }) + '\\n')
        raise SystemExit(0)
    if mode == 'failed-report':
        report.write_text(json.dumps({
            'worker_report_schema': 2,
            'report_complete': True,
            'namespace_closed': False,
            'passed': False,
            'partial_work': True,
            'inflight_unknown': False,
            'acceptance': {'passed': False, 'decision': 'LOAD RUN FAILED'},
        }) + '\\n')
        raise SystemExit(1)
    if mode == 'malformed':
        report.write_text('{not-json')
        raise SystemExit(0)
    if mode == 'descendant':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(config['started_file']).write_text('started')
        heartbeat_file = Path(config['heartbeat_file'])
        child = subprocess.Popen([
            sys.executable, '-c',
            "from pathlib import Path; import signal,sys,time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "path=Path(sys.argv[1])\\n"
            "while True:\\n"
            "    path.write_text(str(time.monotonic_ns())); time.sleep(0.02)",
            str(heartbeat_file),
        ])
        deadline = time.monotonic() + 10
        while not heartbeat_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(60)
    if mode in ('double-fork', 'setsid'):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(config['started_file']).write_text('started')
        heartbeat_file = Path(config['heartbeat_file'])
        if mode == 'setsid':
            child_code = (
                "import os,sys,time; os.setsid(); "
                "path=__import__('pathlib').Path(sys.argv[1])\\n"
                "while True:\\n"
                "    path.write_text(str(time.monotonic_ns())); time.sleep(0.02)"
            )
        else:
            child_code = (
                "import os,sys,time; "
                "first=os.fork(); "
                "first and os._exit(0); os.setsid(); "
                "second=os.fork(); "
                "second and os._exit(0); "
                "path=__import__('pathlib').Path(sys.argv[1])\\n"
                "while True:\\n"
                "    path.write_text(str(time.monotonic_ns())); time.sleep(0.02)"
            )
        subprocess.Popen([sys.executable, '-c', child_code, str(heartbeat_file)])
        deadline = time.monotonic() + 10
        while not heartbeat_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(60)
    if mode == 'pdeath-heartbeat':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(config['started_file']).write_text('started')
        Path(config['worker_pid_file']).write_text(str(os.getpid()))
        heartbeat_file = Path(config['heartbeat_file'])
        while True:
            heartbeat_file.write_text(str(time.monotonic_ns()))
            time.sleep(0.02)
    if mode == 'partial-report':
        Path(config['worker_report_path']).write_text(
            json.dumps({'worker_report_schema': 2, 'report_complete': False, 'namespace_closed': False})
        )
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(60)
    if mode == 'hang':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if 'started_file' in config:
            Path(config['started_file']).write_text('started', encoding='ascii')
    if mode == 'external-term':
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(config['started_file']).write_text('started', encoding='ascii')
        time.sleep(60)
    time.sleep(60)
    """
)


class LoadRuntimeBudgetTests(unittest.TestCase):
    def test_absolute_budget_bounds_io_and_distinguishes_runner_budget(self) -> None:
        now = [10.0]

        def clock() -> float:
            return now[0]

        budget = LoadRuntimeBudget(
            10,
            max_runner_minutes=1,
            clock=clock,
            sleeper=lambda seconds: now.__setitem__(0, now[0] + seconds),
        )
        self.assertEqual(budget.bound_timeout(30, "connect"), 10.0)
        now[0] = 20.0
        with self.assertRaises(LoadRuntimeBudgetExceeded) as raised:
            budget.check("body", operation="read")
        self.assertEqual(raised.exception.reason, "max_duration_seconds")

        runner = LoadRuntimeBudget(
            20,
            max_runner_minutes=0.2,
            clock=clock,
            started_at_monotonic=0.0,
            runner_started_at_monotonic=0.0,
        )
        now[0] = 13.0
        with self.assertRaises(LoadRuntimeBudgetExceeded) as runner_error:
            runner.check("future", operation="wait")
        self.assertEqual(runner_error.exception.reason, "max_runner_minutes")

    def test_progress_checkpoint_is_source_bound_closed_and_privacy_limited(self) -> None:
        context = {
            "source_git_sha": "a" * 40,
            "app_target_sha": "b" * 40,
            "source_binding_sha256": "c" * 64,
            "profile_id": "authenticated-page-load-v1",
            "profile_digest": "d" * 64,
            "external_run_id": "123456789",
            "max_logical_actions": 2,
            "max_http_attempts": 4,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkpoint_path = root / "progress.json"
            checkpoint = ProgressCheckpoint(checkpoint_path, context, create=True)
            checkpoint.emit("namespace_probe")
            checkpoint.emit("namespace_handshake")
            checkpoint.emit("worker_start")
            checkpoint.emit("fixture_validation")
            checkpoint.emit("http", inflight_unknown=True)
            starting_sequence = checkpoint.sequence
            with patch("tools.platform_load_runtime.PROGRESS_WRITE_INTERVAL_COMPLETIONS", 1):
                checkpoint.record_http_result([503, 200])
            self.assertGreater(checkpoint.sequence, starting_sequence)
            checkpoint.emit("teardown", inflight_unknown=True)
            snapshot = checkpoint.closed_snapshot(
                namespace_closed=True,
                descendants_reaped=True,
                partial_work=True,
            )
            self.assertEqual(snapshot["logical_completed"], 1)
            self.assertEqual(snapshot["http_attempts_completed"], 2)
            self.assertEqual(snapshot["status_counts"], {"200": 1, "503": 1})
            self.assertTrue(snapshot["inflight_unknown"])
            self.assertEqual(snapshot["phase"], "teardown")
            self.assertEqual(snapshot["last_active_phase"], "http")
            self.assertIsNotNone(snapshot["http_checkpoint_age_seconds"])
            self.assertFalse(snapshot["authoritative"])
            self.assertFalse(snapshot["dispatchable"])
            self.assertFalse(snapshot["final_credit"])

            with self.assertRaises(ValueError):
                checkpoint.closed_snapshot(
                    namespace_closed=False,
                    descendants_reaped=True,
                    partial_work=True,
                )
            with self.assertRaises(ValueError):
                _read_progress_checkpoint(
                    checkpoint_path,
                    context={**context, "external_run_id": "987654321"},
                )
            checkpoint_link = root / "linked-progress.json"
            checkpoint_link.symlink_to(checkpoint_path)
            with self.assertRaises(ValueError):
                ProgressCheckpoint(checkpoint_link, context)

            artifact = root / "report.progress.json"
            write_closed_progress_artifact(artifact, snapshot)
            self.assertEqual(artifact.stat().st_mode & 0o777, 0o600)
            public = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(set(public), set(snapshot))
            self.assertNotIn("user_id", public)
            self.assertNotIn("path", public)
            with self.assertRaises(FileExistsError):
                write_closed_progress_artifact(artifact, snapshot)

            malformed = dict(snapshot)
            malformed["actor_email"] = "private@example.invalid"
            with self.assertRaises(ValueError):
                write_closed_progress_artifact(root / "bad.json", malformed)

    def test_timeout_checkpoint_survives_missing_report_only_after_namespace_reap(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "worker.py"
            script.write_text(WORKER_SCRIPT)
            checkpoint_path = root / "progress.json"
            context = {
                "source_git_sha": "a" * 40,
                "app_target_sha": "a" * 40,
                "source_binding_sha256": "b" * 64,
                "profile_id": "authenticated-page-load-v1",
                "profile_digest": "c" * 64,
                "external_run_id": "123456789",
                "max_logical_actions": 20_000,
                "max_http_attempts": 20_000,
            }
            result = self._supervise(
                script,
                root / "final.json",
                root / "child.json",
                mode="hang",
                duration=3.0,
                progress_checkpoint_path=str(checkpoint_path),
                progress_context=context,
            )
            self.assertEqual(result.reason, "max_duration_seconds")
            self.assertTrue(result.namespace_closed)
            self.assertTrue(result.descendants_reaped)
            self.assertFalse(result.report["acceptance"]["passed"])
            self.assertEqual(
                result.report["runtime_supervisor"]["report_error"],
                "missing_or_symlink_report",
            )
            checkpoint = _read_progress_checkpoint(checkpoint_path, context=context)
            self.assertEqual(checkpoint["phase"], "teardown")
            self.assertEqual(checkpoint["last_active_phase"], "worker_start")
            self.assertEqual(checkpoint["logical_completed"], 0)
            self.assertEqual(checkpoint["http_attempts_completed"], 0)
            self.assertTrue(checkpoint["inflight_unknown"])

    def _supervise(
        self,
        worker_script: Path,
        final_report: Path,
        worker_report: Path,
        **config: object,
    ):
        config.setdefault(
            "binding",
            {
                "source_git_sha": "a" * 40,
                "app_target_sha": "a" * 40,
                "source_binding": None,
                "source_binding_sha256": None,
                "external_run_id": "1",
            },
        )
        return run_supervised(
            worker_command=(sys.executable, str(worker_script)),
            report_path=final_report,
            worker_report_path=worker_report,
            max_duration_seconds=float(config.pop('duration', 3.0)),
            max_runner_minutes=float(config.pop('runner_minutes', 1.0)),
            worker_config=config,
            term_grace_seconds=0.05,
            poll_seconds=0.01,
        )

    def test_namespace_preflight_rejects_before_any_filesystem_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_parent = root / "new-report-parent"
            report_path = report_parent / "final.json"
            worker_report_path = report_parent / "child.json"
            stale_parent = root / "existing"
            stale_parent.mkdir()
            stale_report = stale_parent / "stale.json"
            stale_report.write_text("keep-me", encoding="ascii")

            with patch(
                "tools.platform_load_runtime.require_pid_namespace_capability",
                side_effect=NamespaceCapabilityError("runner_must_be_nonroot"),
            ):
                result = run_supervised(
                    worker_command=("/usr/bin/python3", "/checkout/worker.py"),
                    report_path=report_path,
                    worker_report_path=worker_report_path,
                    max_duration_seconds=10,
                    max_runner_minutes=1,
                    worker_config={},
                )

            self.assertEqual(result.reason, "namespace_unavailable")
            self.assertFalse(result.namespace_closed)
            self.assertFalse(report_parent.exists())
            self.assertFalse(report_path.exists())
            self.assertFalse(worker_report_path.exists())
            self.assertEqual(stale_report.read_text(encoding="ascii"), "keep-me")

    def test_namespace_worker_restores_only_validated_bindings_after_env_reset(self) -> None:
        from tools import platform_load_namespace as namespace
        from tools.platform_load import get_profile, run_profile
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        import base64
        import hashlib
        from tests.test_platform_noop_source_binding import _validated_source_binding_handoff

        source_sha = "a" * 40
        external_run_id = "123456789"
        source_binding = _validated_source_binding_handoff()
        app_target_sha = str(source_binding["app_target_sha"])
        binding_bytes = json.dumps(
            source_binding,
            ensure_ascii=True,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("ascii")
        binding_base64 = base64.b64encode(binding_bytes).decode("ascii")
        binding_sha256 = hashlib.sha256(binding_bytes).hexdigest()
        worker_binding = {
            "source_git_sha": source_sha,
            "app_target_sha": app_target_sha,
            "source_binding": source_binding,
            "source_binding_sha256": binding_sha256,
            "external_run_id": external_run_id,
        }
        valid_payload: dict[str, object] = {
            "worker_command": ["/usr/bin/python3", "/checkout/worker.py"],
            "runner_uid": os.getuid(),
            "runner_gid": os.getgid(),
            "binding": worker_binding,
            # A config must never act as a general environment restoration
            # channel across sudo's deliberate environment reset.
            "environment": {"UNRELATED_SENTINEL": "must-not-be-restored"},
        }

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "worker.config"

            def write_config(payload: dict[str, object], *, mode: int = 0o600) -> None:
                config_path.write_text(json.dumps(payload), encoding="utf-8")
                config_path.chmod(mode)

            write_config(valid_payload)
            config_info = config_path.stat(follow_symlinks=False)
            self.assertEqual(config_info.st_uid, os.getuid())
            self.assertEqual(config_info.st_mode & 0o777, 0o600)
            self.assertEqual(config_info.st_nlink, 1)
            self.assertTrue(config_path.is_file())

            class WorkerExecReached(Exception):
                pass

            def capture_worker_exec(_path: str, _argv: list[str]) -> None:
                self.assertEqual(
                    dict(os.environ),
                    {
                        "PLATFORM_LOAD_WORKER_CONFIG": str(config_path),
                        "SOURCE_GIT_SHA": source_sha,
                        "GITHUB_RUN_ID": external_run_id,
                        "APP_TARGET_SHA": app_target_sha,
                        "SOURCE_BINDING_BASE64": binding_base64,
                        "SOURCE_BINDING_SHA256": binding_sha256,
                    },
                )
                raise WorkerExecReached

            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(namespace, "_set_parent_death_signal"),
                patch.object(namespace, "_assert_namespace_worker_identity"),
                patch.object(namespace.os, "write"),
                patch.object(namespace.os, "read", return_value=b"ACK\n"),
                patch.object(namespace.os, "dup2"),
                patch.object(namespace.os, "execv", side_effect=capture_worker_exec) as execv,
            ):
                with self.assertRaises(WorkerExecReached):
                    namespace._namespace_worker(config_path)
            execv.assert_called_once_with(
                "/usr/bin/python3",
                ["/usr/bin/python3", "/checkout/worker.py"],
            )

            # Prove run_profile validates the receipt-derived runner/app pair
            # before the namespace helper receives the closed private config.
            expected_supervisor_result = SimpleNamespace(
                report={"acceptance": {"decision": "TEST ONLY", "passed": False}},
                reason="worker_failed",
                partial_work=False,
                inflight_unknown=False,
                signal=None,
                returncode=1,
                namespace_closed=True,
                descendants_reaped=True,
            )
            with tempfile.TemporaryDirectory() as run_directory:
                report_path = Path(run_directory) / "report.json"
                with (
                    patch.dict(
                        os.environ,
                        {
                            "SOURCE_GIT_SHA": source_sha,
                            "GITHUB_RUN_ID": external_run_id,
                            "APP_TARGET_SHA": app_target_sha,
                            "SOURCE_BINDING_BASE64": binding_base64,
                            "SOURCE_BINDING_SHA256": binding_sha256,
                        },
                        clear=True,
                    ),
                    patch(
                        "tools.platform_load_runtime.require_pid_namespace_capability"
                    ),
                    patch(
                        "tools.platform_load_runtime.run_supervised",
                        return_value=expected_supervisor_result,
                    ) as supervised,
                    redirect_stdout(StringIO()),
                ):
                    status = run_profile(
                        get_profile("authenticated-page-load-v1"),
                        Path(run_directory) / "manifest.json",
                        report_path,
                    )
                self.assertEqual(status, 1)
                self.assertEqual(
                    supervised.call_args.kwargs["worker_config"]["binding"],
                    worker_binding,
                )

            lifecycle_binding = {
                **worker_binding, "external_run_attempt": "2", "fixture_manifest_sha256": "e" * 64,
            }
            lifecycle_config = {
                **valid_payload, "profile_id": "tournament-lifecycle-10k-v1", "binding": lifecycle_binding,
            }
            with patch.dict(os.environ, {}, clear=True):
                namespace._restore_worker_binding_environment(lifecycle_config)
                self.assertEqual(os.environ["GITHUB_RUN_ATTEMPT"], "2")
                self.assertEqual(os.environ["FIXTURE_MANIFEST_SHA256"], "e" * 64)
                namespace._restore_worker_binding_environment(valid_payload)
                self.assertNotIn("GITHUB_RUN_ATTEMPT", os.environ)
                self.assertNotIn("FIXTURE_MANIFEST_SHA256", os.environ)
            invalid_payloads: list[dict[str, object]] = [
                {**valid_payload, "binding": lifecycle_binding},
                {**lifecycle_config, "binding": worker_binding},
                {**lifecycle_config, "timeout_diagnostics_run_id": external_run_id},
                *[
                    {**lifecycle_config, "binding": {**lifecycle_binding, key: value}}
                    for key, value in (
                        ("external_run_attempt", "0"), ("external_run_attempt", True),
                        ("external_run_attempt", "1234567890"), ("fixture_manifest_sha256", "E" * 64),
                        ("fixture_manifest_sha256", "0" * 63),
                    )
                ],
            ]
            missing_binding = dict(valid_payload)
            missing_binding.pop("binding")
            invalid_payloads.append(missing_binding)
            invalid_sha = dict(valid_payload)
            invalid_sha["binding"] = {
                "source_git_sha": source_sha.upper(),
                "external_run_id": external_run_id,
            }
            invalid_payloads.append(invalid_sha)
            invalid_run_id = dict(valid_payload)
            invalid_run_id["binding"] = {**worker_binding, "external_run_id": "0"}
            invalid_payloads.append(invalid_run_id)
            extra_binding = dict(valid_payload)
            extra_binding["binding"] = {
                **worker_binding,
                "arbitrary_environment": {"UNRELATED_SENTINEL": "restore-me"},
            }
            invalid_payloads.append(extra_binding)
            missing_binding_digest = dict(valid_payload)
            missing_binding_digest["binding"] = {
                key: value for key, value in worker_binding.items()
                if key != "source_binding_sha256"
            }
            invalid_payloads.append(missing_binding_digest)
            mismatched_app = dict(valid_payload)
            mismatched_app["binding"] = {
                **worker_binding,
                "app_target_sha": "d" * 40,
            }
            invalid_payloads.append(mismatched_app)
            forged_nested_binding = dict(valid_payload)
            forged_nested_binding["binding"] = {
                **worker_binding,
                "source_binding": {**source_binding, "unexpected": "extra"},
            }
            forged_bytes = json.dumps(
                forged_nested_binding["binding"]["source_binding"],
                ensure_ascii=True,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")
            forged_nested_binding["binding"]["source_binding_sha256"] = hashlib.sha256(
                forged_bytes
            ).hexdigest()
            invalid_payloads.append(forged_nested_binding)

            for payload in invalid_payloads:
                with self.subTest(binding=payload.get("binding")):
                    write_config(payload)
                    with (
                        patch.dict(os.environ, {}, clear=True),
                        patch.object(namespace, "_set_parent_death_signal"),
                        patch.object(namespace, "_assert_namespace_worker_identity"),
                        patch.object(namespace.os, "write") as write,
                        patch.object(namespace, "_write_namespace_failure_marker") as failure_marker,
                        patch.object(namespace.os, "execv") as rejected_exec,
                    ):
                        with self.assertRaises(NamespaceIntegrityError):
                            namespace._namespace_worker(config_path)
                    write.assert_not_called()
                    failure_marker.assert_called_once()
                    rejected_exec.assert_not_called()

            write_config(valid_payload, mode=0o644)
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(namespace, "_set_parent_death_signal"),
                patch.object(namespace, "_assert_namespace_worker_identity"),
                patch.object(namespace.os, "write") as write,
                patch.object(namespace, "_write_namespace_failure_marker") as failure_marker,
                patch.object(namespace.os, "execv") as rejected_exec,
            ):
                with self.assertRaises(NamespaceIntegrityError):
                    namespace._namespace_worker(config_path)
            write.assert_not_called()
            failure_marker.assert_called_once()
            rejected_exec.assert_not_called()

            write_config(valid_payload)
            os.link(config_path, config_path.with_name("worker.config.link"))
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(namespace, "_set_parent_death_signal"),
                patch.object(namespace, "_assert_namespace_worker_identity"),
                patch.object(namespace.os, "write") as write,
                patch.object(namespace, "_write_namespace_failure_marker") as failure_marker,
                patch.object(namespace.os, "execv") as rejected_exec,
            ):
                with self.assertRaises(NamespaceIntegrityError):
                    namespace._namespace_worker(config_path)
            write.assert_not_called()
            failure_marker.assert_called_once()
            rejected_exec.assert_not_called()
            config_path.with_name("worker.config.link").unlink()

            # A same-source run carries no receipt; stale binding variables
            # are explicitly removed after sudo's environment reset.
            same_source_payload = dict(valid_payload)
            same_source_payload["binding"] = {
                "source_git_sha": source_sha,
                "app_target_sha": source_sha,
                "source_binding": None,
                "source_binding_sha256": None,
                "external_run_id": external_run_id,
            }
            write_config(same_source_payload)

            def capture_same_source_exec(_path: str, _argv: list[str]) -> None:
                self.assertEqual(
                    dict(os.environ),
                    {
                        "PLATFORM_LOAD_WORKER_CONFIG": str(config_path),
                        "SOURCE_GIT_SHA": source_sha,
                        "GITHUB_RUN_ID": external_run_id,
                        "APP_TARGET_SHA": source_sha,
                    },
                )
                raise WorkerExecReached

            with (
                patch.dict(
                    os.environ,
                    {
                        "SOURCE_BINDING_BASE64": "stale-untrusted-value",
                        "SOURCE_BINDING_SHA256": "stale-untrusted-value",
                    },
                    clear=True,
                ),
                patch.object(namespace, "_set_parent_death_signal"),
                patch.object(namespace, "_assert_namespace_worker_identity"),
                patch.object(namespace.os, "write"),
                patch.object(namespace.os, "read", return_value=b"ACK\n"),
                patch.object(namespace.os, "dup2"),
                patch.object(namespace.os, "execv", side_effect=capture_same_source_exec),
            ):
                with self.assertRaises(WorkerExecReached):
                    namespace._namespace_worker(config_path)

            config_path.unlink()
            config_path.symlink_to(Path(directory) / "regular-target")
            config_path.with_name("regular-target").write_text(
                json.dumps(valid_payload), encoding="utf-8"
            )
            config_path.with_name("regular-target").chmod(0o600)
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(namespace, "_set_parent_death_signal"),
                patch.object(namespace, "_assert_namespace_worker_identity"),
                patch.object(namespace.os, "write") as write,
                patch.object(namespace, "_write_namespace_failure_marker") as failure_marker,
                patch.object(namespace.os, "execv") as rejected_exec,
            ):
                with self.assertRaises(NamespaceIntegrityError):
                    namespace._namespace_worker(config_path)
            write.assert_not_called()
            failure_marker.assert_called_once()
            rejected_exec.assert_not_called()

    def test_containment_canary_passes_validated_same_source_binding(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace

        workflow_path = (
            Path(__file__).resolve().parents[2]
            / ".github/workflows/platform-load-containment-canary.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn('SOURCE_GIT_SHA="$GITHUB_SHA" GITHUB_RUN_ID="$GITHUB_RUN_ID"', workflow)
        step = workflow.split(
            "      - name: Run capability probe and synthetic descendant canary\n", 1
        )[1]
        command = "/usr/bin/python3 - <<'PY'\n"
        script = textwrap.dedent(step.split(command, 1)[1].split("\n          PY", 1)[0])
        source_sha = "a" * 40
        external_run_id = "123456789"
        expected_binding = {
            "source_git_sha": source_sha,
            "app_target_sha": source_sha,
            "source_binding": None,
            "source_binding_sha256": None,
            "external_run_id": external_run_id,
        }
        probe = {
            "available": True,
            "protocol": "stdio",
            "unshare": "/usr/bin/unshare",
        }
        calls: list[dict[str, object]] = []

        def run_supervised(**kwargs: object) -> SimpleNamespace:
            worker_config = kwargs["worker_config"]
            assert isinstance(worker_config, dict)
            calls.append(worker_config)
            heartbeat = Path(str(worker_config["heartbeat"]))
            identities = Path(str(worker_config["identities"]))
            heartbeat.write_text("stopped", encoding="ascii")
            roles = (
                "worker-pid1",
                "setsid-intermediate",
                "double-fork-grandchild",
                "nested-descendant",
            )
            identities.write_text(
                "".join(
                    json.dumps({"role": role, "pid": 2147483647, "starttime": 1})
                    + "\n"
                    for role in roles
                ),
                encoding="ascii",
            )
            return SimpleNamespace(
                reason="max_duration_seconds",
                namespace_closed=True,
                returncode=-15,
                namespace_init_pid=2147483646,
                descendants_reaped=True,
                report={
                    "runtime_supervisor": {"reason": "max_duration_seconds"},
                    "runtime_budget": {"within_duration_budget": True},
                },
            )

        def execute(
            environment: dict[str, str],
        ) -> tuple[int | None, str, list[dict[str, object]], int]:
            calls.clear()
            output = StringIO()
            exit_code: int | None = None
            namespace = {"__name__": "__main__"}
            try:
                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch(
                        "tools.platform_load_runtime.probe_pid_namespace_capability",
                        return_value=probe,
                    ) as capability_probe,
                    patch(
                        "tools.platform_load_runtime.run_supervised",
                        side_effect=run_supervised,
                    ),
                    redirect_stdout(output),
                ):
                    try:
                        exec(compile(script, str(workflow_path), "exec"), namespace)
                    except SystemExit as exc:
                        exit_code = exc.code if isinstance(exc.code, int) else 1
                return exit_code, output.getvalue(), list(calls), capability_probe.call_count
            finally:
                del namespace

        code, stdout, configs, probe_calls = execute(
            {"SOURCE_GIT_SHA": source_sha, "GITHUB_RUN_ID": external_run_id}
        )
        self.assertIsNone(code)
        self.assertEqual(len(configs), 1)
        self.assertEqual(configs[0]["binding"], expected_binding)
        self.assertEqual(probe_calls, 1)
        result = json.loads(stdout)
        self.assertEqual(result["reason"], "max_duration_seconds")
        self.assertIs(result["namespace_closed"], True)

        for invalid_environment in (
            {"GITHUB_RUN_ID": external_run_id},
            {"SOURCE_GIT_SHA": source_sha, "GITHUB_RUN_ID": "0"},
            {"SOURCE_GIT_SHA": source_sha.upper(), "GITHUB_RUN_ID": external_run_id},
        ):
            with self.subTest(environment=invalid_environment):
                code, stdout, configs, probe_calls = execute(invalid_environment)
                self.assertNotEqual(code, 0)
                self.assertEqual(stdout, "")
                self.assertEqual(configs, [])
                self.assertEqual(probe_calls, 0)

    def test_run_profile_preflight_uses_pure_error_channel(self) -> None:
        from tools.platform_load import run_profile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_parent = root / "existing-report-parent"
            report_parent.mkdir()
            report_path = report_parent / "final.json"
            report_path.write_text("keep-me", encoding="ascii")
            with patch(
                "tools.platform_load_runtime.require_pid_namespace_capability",
                side_effect=NamespaceCapabilityError("runner_must_be_nonroot"),
            ):
                status = run_profile({}, root / "manifest.json", report_path)
            self.assertEqual(status, 2)
            self.assertTrue(report_path.parent.exists())
            self.assertEqual(report_path.read_text(encoding="ascii"), "keep-me")

    def test_reap_grace_is_bounded_by_absolute_deadline(self) -> None:
        from unittest.mock import Mock

        now = [100.0]
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("fake", 0)

        def monotonic() -> float:
            return now[0]

        def advance(seconds: float) -> None:
            now[0] += seconds

        with (
            patch("tools.platform_load_runtime.time.monotonic", side_effect=monotonic),
            patch("tools.platform_load_runtime.time.sleep", side_effect=advance),
        ):
            result, killed = _reap_after_signal(
                process,
                grace_seconds=10,
                poll_seconds=1,
                deadline=101.0,
            )

        self.assertIsNone(result)
        self.assertTrue(killed)
        self.assertEqual(now[0], 101.0)
        process.kill.assert_called_once()

    def _run_fake_success_with_deadline_hook(
        self,
        *,
        delay_report_read: bool = False,
        delay_report_publish: bool = False,
        on_namespace_init: Callable[[int, int], None] | None = None,
        on_namespace_exit: Callable[[int, int], None] | None = None,
        lifecycle_events: list[str] | None = None,
    ) -> tuple[object, dict[str, object]]:
        """Exercise final report gates without requiring a root-owned namespace."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            final_report = root / "final.json"
            worker_report = root / "child.json"
            worker_payload = {
                "worker_report_schema": 2,
                "report_complete": True,
                "namespace_closed": False,
                "passed": True,
                "acceptance": {"passed": True, "decision": "PASS"},
            }
            now = [1000.0]

            class FakeStream:
                def write(self, _value: object) -> None:
                    return None

                def flush(self) -> None:
                    return None

                def close(self) -> None:
                    return None

            class FakeProcess:
                pid = 1001
                returncode = 0
                stdin = FakeStream()
                stdout = FakeStream()

                def poll(self) -> int:
                    return 0

                def wait(self, *args: object, **kwargs: object) -> int:
                    return 0

                def send_signal(self, _signum: int) -> None:
                    return None

                def kill(self) -> None:
                    return None

            process = FakeProcess()

            def monotonic() -> float:
                return now[0]

            def read_report(_path: Path) -> tuple[dict[str, object], None]:
                if delay_report_read:
                    now[0] = 1002.0
                return dict(worker_payload), None

            from tools import platform_load_runtime as runtime

            real_write = runtime._write_json_atomic

            def write_report(path: Path, payload: object) -> None:
                real_write(path, payload)  # type: ignore[arg-type]
                if delay_report_publish and Path(path).name == "final.json":
                    now[0] = 1002.0

            def reap_namespace(*_args: object, **_kwargs: object) -> bool:
                if lifecycle_events is not None:
                    lifecycle_events.append("reap")
                return True

            with (
                patch("tools.platform_load_runtime.require_pid_namespace_capability"),
                patch("tools.platform_load_runtime._runner_identity", return_value=(65534, 65534)),
                patch("tools.platform_load_runtime._set_child_subreaper", return_value=None),
                patch("tools.platform_load_runtime._read_process_starttime", return_value=1),
                patch("tools.platform_load_runtime._capture_namespace_pid", return_value=1002),
                patch("tools.platform_load_runtime._read_process_descendants", return_value=()),
                patch("tools.platform_load_runtime._await_namespace_ready", return_value=True),
                patch("tools.platform_load_runtime._namespace_closed", return_value=True),
                patch("tools.platform_load_runtime._reap_namespace_init", side_effect=reap_namespace),
                patch("tools.platform_load_runtime._reap_captured_chain", return_value=True),
                patch("tools.platform_load_runtime._pidfd_is_live", return_value=False),
                patch("tools.platform_load_runtime.os.pidfd_open", return_value=11),
                patch("tools.platform_load_runtime.time.monotonic", side_effect=monotonic),
                patch("tools.platform_load_runtime.subprocess.Popen", return_value=process),
                patch("tools.platform_load_runtime._read_closed_report", side_effect=read_report),
                patch("tools.platform_load_runtime._write_json_atomic", side_effect=write_report),
            ):
                result = run_supervised(
                    worker_command=("/usr/bin/python3", "/checkout/worker.py"),
                    report_path=final_report,
                    worker_report_path=worker_report,
                    # Keep enough authored wall time for the hosted sudo
                    # reparent/reap reserve while still letting the hooks
                    # advance the final report gates beyond the deadline.
                    max_duration_seconds=2,
                    max_runner_minutes=1,
                    worker_config={
                        "binding": {
                            "source_git_sha": "a" * 40,
                            "app_target_sha": "a" * 40,
                            "source_binding": None,
                            "source_binding_sha256": None,
                            "external_run_id": "1",
                        },
                    },
                    term_grace_seconds=0.05,
                    poll_seconds=0.01,
                    on_namespace_init=on_namespace_init,
                    on_namespace_exit=on_namespace_exit,
                )
            return result, json.loads(final_report.read_text(encoding="utf-8"))

    def test_report_read_overrun_cannot_publish_success_envelope(self) -> None:
        result, payload = self._run_fake_success_with_deadline_hook(delay_report_read=True)
        self.assertEqual(result.reason, "max_duration_seconds")
        self.assertFalse(payload["passed"])
        self.assertNotEqual(payload["runtime_supervisor"]["reason"], "none")
        self.assertEqual(
            payload["runtime_supervisor"]["report_error"],
            "wall_deadline_during_report_read",
        )

    def test_report_publication_overrun_cannot_publish_success_envelope(self) -> None:
        result, payload = self._run_fake_success_with_deadline_hook(delay_report_publish=True)
        self.assertEqual(result.reason, "max_duration_seconds")
        self.assertFalse(payload["passed"])
        self.assertNotEqual(payload["runtime_supervisor"]["reason"], "none")
        self.assertEqual(
            payload["runtime_supervisor"]["report_error"],
            "wall_deadline_during_report_publication",
        )

    def test_namespace_init_diagnostic_hook_receives_captured_identity(self) -> None:
        observed: list[tuple[int, int]] = []
        closed: list[tuple[int, int]] = []
        lifecycle_events: list[str] = []

        def on_exit(pid: int, starttime: int) -> None:
            closed.append((pid, starttime))
            lifecycle_events.append("snapshot")

        result, payload = self._run_fake_success_with_deadline_hook(
            on_namespace_init=lambda pid, starttime: observed.append((pid, starttime)),
            on_namespace_exit=on_exit,
            lifecycle_events=lifecycle_events,
        )
        self.assertEqual(observed, [(1002, 1)])
        self.assertEqual(closed, [(1002, 1)])
        self.assertEqual(lifecycle_events, ["snapshot", "reap"])
        self.assertTrue(payload["namespace_closed"])
        self.assertTrue(result.namespace_closed)

    def test_success_report_publishes_only_after_child_exit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            from tools.platform_load_runtime import _read_process_children

            capture_calls = [0]

            def delayed_capture(pid: int) -> tuple[int, ...]:
                capture_calls[0] += 1
                if capture_calls[0] == 1:
                    return ()
                return _read_process_children(pid)

            with patch(
                'tools.platform_load_runtime._read_process_children',
                side_effect=delayed_capture,
            ):
                result = self._supervise(
                    script,
                    root / 'final.json',
                    root / 'child.json',
                    mode='success',
                )
            self.assertEqual(result.returncode, 0)
            self.assertGreaterEqual(capture_calls[0], 2)
            self.assertIsNotNone(result.namespace_init_pid)
            self.assertTrue(result.namespace_closed)
            self.assertTrue(result.report['report_complete'])
            self.assertTrue((root / 'final.json').is_file())

    def test_completed_failed_measurement_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            result = self._supervise(
                script,
                root / 'final.json',
                root / 'child.json',
                mode='failed-report',
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.report['acceptance']['decision'], 'LOAD RUN FAILED')
            self.assertTrue(result.report['partial_work'])

            config_path = root / "worker-config.json"
            child_report_path = root / "worker-exception-report.json"
            config_path.write_text(
                json.dumps({"worker_report_path": str(child_report_path)}),
                encoding="utf-8",
            )
            trusted_module_path = Path(__file__).resolve().parents[1] / "tools/platform_load.py"
            trusted_failure = compile(
                "raise ValueError('private worker detail must not escape')\n",
                str(trusted_module_path),
                "exec",
            )

            def raising_worker(_config: object) -> dict[str, object]:
                exec(trusted_failure, {})
                return {}

            with patch("tools.platform_load_runtime._set_parent_death_signal"):
                worker_exit = worker_entry(raising_worker, config_path=config_path)
            self.assertEqual(worker_exit, 1)
            child_payload = json.loads(child_report_path.read_text(encoding="utf-8"))
            self.assertEqual(
                child_payload["worker_failure"],
                {
                    "schema": 1,
                    "stage": "worker_callback",
                    "exception_class": "value_error",
                    "module": "load",
                    "line": 1,
                    "traceback_truncated": False,
                },
            )
            self.assertNotIn("private worker detail", child_report_path.read_text(encoding="utf-8"))

            from tools.platform_load_runtime import _close_reaped_worker_report

            parent_payload = _close_reaped_worker_report(child_payload, returncode=1)
            self.assertEqual(parent_payload["acceptance"]["decision"], "LOAD RUN FAILED")
            self.assertFalse(parent_payload["acceptance"]["contract_ok"])
            self.assertTrue(parent_payload["namespace_closed"])
            self.assertTrue(parent_payload["partial_work"])
            self.assertTrue(parent_payload["inflight_unknown"])
            self.assertEqual(parent_payload["runtime_supervisor"]["reason"], "none")
            self.assertEqual(parent_payload["runtime_supervisor"]["returncode"], 1)
            self.assertEqual(parent_payload["worker_failure"], child_payload["worker_failure"])

    def test_malformed_child_report_becomes_closed_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            result = self._supervise(script, root / 'final.json', root / 'child.json', mode='malformed')
            self.assertFalse(result.report['passed'])
            self.assertEqual(result.report['runtime_supervisor']['report_error'], 'report_malformed')
            self.assertTrue(result.report['inflight_unknown'])

    def test_measurement_deadline_kills_hung_dns_connect_header_body_and_future(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            # These historical phase labels provide separate report paths only;
            # WORKER_SCRIPT is a synthetic sleeper, not a DNS/connect/header/body
            # integration fixture. The test-only deadline leaves room for the
            # five-second namespace probe, worker startup, and bounded teardown.
            for phase in ('dns', 'connect', 'header', 'body', 'future'):
                report = root / f'{phase}.json'
                worker_started = root / f'{phase}.started'
                result = self._supervise(
                    script,
                    report,
                    root / f'{phase}.child.json',
                    mode='hang',
                    started_file=str(worker_started),
                    duration=10.0,
                )
                diagnostic = (
                    f"{phase}: reason={result.reason!r}, "
                    f"worker_started={result.worker_started!r}, "
                    f"returncode={result.returncode!r}, "
                    f"runtime_phase={result.report.get('runtime_budget', {}).get('phase')!r}"
                )
                self.assertTrue(worker_started.is_file(), diagnostic)
                self.assertTrue(result.worker_started, diagnostic)
                self.assertEqual(result.reason, 'max_duration_seconds', diagnostic)
                self.assertIsNotNone(result.returncode, diagnostic)
                self.assertLess(result.returncode, 0, diagnostic)
                self.assertTrue(result.report['partial_work'], diagnostic)
                self.assertTrue(result.report['inflight_unknown'], diagnostic)
                self.assertTrue(result.namespace_closed, diagnostic)
                self.assertTrue(
                    result.report['runtime_supervisor']['descendants_reaped'], diagnostic
                )

    def test_whole_runner_deadline_is_reachable_independently(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            result = self._supervise(
                script,
                root / 'runner.json',
                root / 'runner.child.json',
                mode='hang',
                duration=10,
                runner_minutes=0.05,
            )
            self.assertEqual(result.reason, 'max_runner_minutes')
            self.assertIn(
                result.report.get('runtime_supervisor', {}).get('watchdog_error'),
                (None, 'pidfd_signal_eperm_trusted_mediator_skipped'),
                f"watchdog signal diagnostic: {result.report.get('runtime_supervisor')}",
            )
            self.assertLess(result.returncode or 0, 0)
            self.assertTrue(result.namespace_closed)
            self.assertTrue(result.report['runtime_supervisor']['descendants_reaped'])
            self.assertEqual(
                result.report['acceptance']['decision'],
                'LOAD RUNTIME BUDGET EXCEEDED',
            )
            self.assertFalse(result.report['runtime_budget']['within_runner_budget'])
            self.assertTrue(result.report['runtime_budget']['within_duration_budget'])

    def test_sigterm_ignoring_descendant_is_killed_with_the_pid_namespace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            heartbeat_file = root / 'descendant.heartbeat'
            started_file = root / 'worker.started'
            result = self._supervise(
                script,
                root / 'final.json',
                root / 'child.json',
                mode='descendant',
                heartbeat_file=str(heartbeat_file),
                started_file=str(started_file),
                duration=2.0,
            )
            # The namespace wrapper owns the descendant kill boundary; TERM
            # may close the wrapper itself while --kill-child reclaims PID 1.
            self.assertIn(
                result.report.get('runtime_supervisor', {}).get('watchdog_error'),
                (None, 'pidfd_signal_eperm_trusted_mediator_skipped'),
                f"watchdog signal diagnostic: {result.report.get('runtime_supervisor')}",
            )
            self.assertIn(result.returncode, (-signal.SIGTERM, -signal.SIGKILL))
            self.assertTrue(result.namespace_closed)
            self.assertTrue(started_file.exists(), 'worker never entered descendant mode')
            self.assertTrue(heartbeat_file.exists(), 'descendant heartbeat was never created')
            heartbeat_before = heartbeat_file.read_text()
            time.sleep(0.15)
            self.assertEqual(
                heartbeat_before,
                heartbeat_file.read_text(),
                'descendant survived PID-namespace teardown',
            )

    def _assert_namespace_kills_escape_attempt(self, mode: str) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            heartbeat_file = root / f'{mode}.heartbeat'
            started_file = root / f'{mode}.started'
            result = self._supervise(
                script,
                root / f'{mode}.final.json',
                root / f'{mode}.child.json',
                mode=mode,
                heartbeat_file=str(heartbeat_file),
                started_file=str(started_file),
                duration=2.0,
            )
            self.assertEqual(result.reason, 'max_duration_seconds')
            self.assertTrue(result.namespace_closed)
            self.assertTrue(started_file.exists())
            self.assertTrue(heartbeat_file.exists())
            heartbeat_before = heartbeat_file.read_text()
            time.sleep(0.15)
            self.assertEqual(heartbeat_before, heartbeat_file.read_text(), mode)

    def test_double_fork_and_setsid_cannot_escape_namespace(self) -> None:
        for mode in ('double-fork', 'setsid'):
            with self.subTest(mode=mode):
                self._assert_namespace_kills_escape_attempt(mode)

    def test_forced_kill_preserves_timeout_when_child_report_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            result = self._supervise(
                script,
                root / 'final.json',
                root / 'child.json',
                mode='partial-report',
                duration=3.0,
            )
            self.assertEqual(result.reason, 'max_duration_seconds')
            self.assertEqual(
                result.report['runtime_supervisor']['reason'],
                'max_duration_seconds',
            )
            self.assertEqual(
                result.report['runtime_supervisor']['report_error'],
                'report_not_complete',
            )
            self.assertEqual(
                result.report['acceptance']['decision'],
                'LOAD RUNTIME BUDGET EXCEEDED',
            )

    def test_pdeathsig_reclaims_namespace_when_supervisor_is_sigkilled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            supervisor = root / 'supervisor.py'
            supervisor.write_text(
                textwrap.dedent(
                    f"""
                    import sys
                    import os
                    sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
                    from pathlib import Path
                    from tools import platform_load_runtime as runtime
                    if os.getuid() == 0:
                        # Model the hosted runner's non-root worker while the
                        # local test process remains the documented UID0
                        # fail-closed environment.  The config/report paths
                        # stay runner-readable after atomic writes.
                        os.chown({str(root)!r}, 65534, 65534)
                        runtime._runner_identity = lambda: (65534, 65534)
                        real_write = runtime._write_json_atomic
                        def write_runner_owned(path, payload):
                            real_write(path, payload)
                            os.chown(path, 65534, 65534)
                            os.chown(path.parent, 65534, 65534)
                        runtime._write_json_atomic = write_runner_owned
                    runtime.run_supervised(
                        worker_command=(sys.executable, {str(script)!r}),
                        report_path=Path({str(root / 'final.json')!r}),
                        worker_report_path=Path({str(root / 'child.json')!r}),
                        max_duration_seconds=30,
                        max_runner_minutes=1,
                        worker_config={{
                            'binding': {{
                                'source_git_sha': 'a' * 40,
                                'app_target_sha': 'a' * 40,
                                'source_binding': None,
                                'source_binding_sha256': None,
                                'external_run_id': '1',
                            }},
                            'mode': 'pdeath-heartbeat',
                            'started_file': {str(root / 'worker.started')!r},
                            'heartbeat_file': {str(root / 'pdeath.heartbeat')!r},
                            'worker_pid_file': {str(root / 'worker.pid')!r},
                        }},
                        term_grace_seconds=0.05,
                        poll_seconds=0.01,
                    )
                    """
                )
            )
            process = subprocess.Popen([sys.executable, str(supervisor)])
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and (
                    not (root / 'worker.started').exists()
                    or not (root / 'pdeath.heartbeat').exists()
                ):
                    time.sleep(0.01)
                if not (root / 'pdeath.heartbeat').exists():
                    try:
                        final_report = json.loads((root / 'final.json').read_text())
                    except (OSError, ValueError):
                        final_report = {}
                    self.fail(
                        "parent-death worker did not start its heartbeat: "
                        f"worker_started={(root / 'worker.started').exists()}, "
                        f"supervisor_returncode={process.poll()!r}, "
                        f"runtime_supervisor={final_report.get('runtime_supervisor')}"
                    )
                os.kill(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
                time.sleep(0.25)
                stopped_at = (root / 'pdeath.heartbeat').read_text()
                time.sleep(0.15)
                self.assertEqual(stopped_at, (root / 'pdeath.heartbeat').read_text())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)

    def test_namespace_probe_is_explicit_and_has_no_unsafe_fallback(self) -> None:
        with patch.dict('os.environ', {'PLATFORM_LOAD_UNSHARE': '/definitely/missing'}, clear=False):
            result = probe_pid_namespace_capability()
        reason = result.get('reason')
        returncode = result.get('returncode')
        diagnostic = (
            f"mandatory PID namespace probe unavailable: reason={reason!r}, "
            f"returncode={returncode!r}"
        )
        # The path override is intentionally ignored. Root callers fail closed
        # before probing, while supported hosted non-root runners prove the
        # exact sudo/setpriv/unshare chain and return the canonical contract.
        if os.getuid() == 0:
            self.assertFalse(result['available'])
            self.assertEqual(result['reason'], 'runner_must_be_nonroot')
        else:
            self.assertTrue(result['available'], diagnostic)
            self.assertEqual(result['protocol'], 'stdio')
            self.assertEqual(result['unshare'], '/usr/bin/unshare')

    def test_watchdog_signals_pidfds_and_discards_reused_pid(self) -> None:
        from tools import platform_load_namespace as namespace

        starttimes = {200: iter((20, 21)), 100: iter((10, 10))}
        with (
            patch.object(namespace, "_read_process_descendants", return_value=(200,)),
            patch.object(
                namespace,
                "_read_process_starttime",
                side_effect=lambda pid: next(starttimes[pid]),
            ),
            patch.object(namespace.os, "pidfd_open", side_effect={200: 12, 100: 11}.get),
            patch.object(namespace.os, "close") as close,
            patch.object(namespace.signal, "pidfd_send_signal") as send,
            patch.object(namespace.os, "kill") as numeric_kill,
        ):
            _kill_tree(100, signal.SIGKILL)

        send.assert_called_once_with(11, signal.SIGKILL)
        self.assertEqual(
            [call.args for call in close.call_args_list],
            [(12,), (11,)],
        )
        numeric_kill.assert_not_called()

    def test_watchdog_pidfd_permission_denial_emits_fixed_status_and_fails_closed(self) -> None:
        from tools import platform_load_namespace as namespace

        with (
            patch.object(namespace, "_read_process_descendants", return_value=()),
            patch.object(namespace, "_read_process_starttime", return_value=10),
            patch.object(namespace.os, "pidfd_open", return_value=11),
            patch.object(namespace.os, "close") as close,
            patch.object(
                namespace.signal,
                "pidfd_send_signal",
                side_effect=PermissionError(errno.EPERM, "operation not permitted"),
            ),
            patch.object(namespace.os, "write") as write,
            patch.object(namespace.os, "kill") as numeric_kill,
            patch.object(namespace, "_is_trusted_root_mediator", return_value=True),
        ):
            with self.assertRaisesRegex(
                NamespaceIntegrityError,
                "watchdog_pidfd_signal_eperm",
            ):
                namespace._kill_tree_with_diagnostic(100, signal.SIGKILL, 17)

        close.assert_called_once_with(11)
        write.assert_called_once_with(17, b"\x02")
        numeric_kill.assert_not_called()

    def test_watchdog_skips_only_verified_trusted_mediator_permission_denial(self) -> None:
        from tools import platform_load_namespace as namespace

        with patch.object(namespace, "_read_process_starttime", return_value=10):
            with patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tsudo\nUid:\t1001\t0\t0\t0\nNSpid:\t1234\n",
            ):
                self.assertTrue(namespace._is_trusted_root_mediator(100, 10))
            with patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tpython\nUid:\t1001\t0\t0\t0\nNSpid:\t1234\n",
            ):
                self.assertFalse(namespace._is_trusted_root_mediator(100, 10))
            with patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tsudo\nUid:\t1001\t1001\t1001\t1001\nNSpid:\t1234\n",
            ):
                self.assertFalse(namespace._is_trusted_root_mediator(100, 10))
            with patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tsudo\nUid:\t1001\t0\t0\t0\nNSpid:\t1234\t1\n",
            ):
                self.assertFalse(namespace._is_trusted_root_mediator(100, 10))
            with patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tsudo\nUid:\t1001\t0\t0\t0\nNSpid:\t1234\t5678\n",
            ):
                self.assertFalse(namespace._is_trusted_root_mediator(100, 10))
            with patch.object(
                namespace.Path,
                "read_text",
                side_effect=PermissionError("proc status hidden"),
            ):
                self.assertFalse(namespace._is_trusted_root_mediator(100, 10))
        with (
            patch.object(namespace, "_read_process_starttime", side_effect=(10, 11)),
            patch.object(
                namespace.Path,
                "read_text",
                return_value="Name:\tsudo\nUid:\t1001\t0\t0\t0\nNSpid:\t1234\n",
            ),
        ):
            self.assertFalse(namespace._is_trusted_root_mediator(100, 10))

        with (
            patch.object(namespace, "_read_process_descendants", return_value=()),
            patch.object(namespace, "_read_process_starttime", return_value=10),
            patch.object(namespace.os, "pidfd_open", return_value=11),
            patch.object(namespace.os, "close") as close,
            patch.object(
                namespace.signal,
                "pidfd_send_signal",
                side_effect=PermissionError(errno.EPERM, "operation not permitted"),
            ),
            patch.object(namespace.os, "write") as write,
            patch.object(namespace.os, "kill") as numeric_kill,
            patch.object(namespace, "_is_trusted_root_mediator", return_value=True),
        ):
            namespace._kill_tree_with_diagnostic(
                100,
                signal.SIGTERM,
                17,
                allow_trusted_root_mediator_eperm=True,
            )

        close.assert_called_once_with(11)
        write.assert_called_once_with(17, b"\x01")
        numeric_kill.assert_not_called()

    def test_watchdog_fails_closed_without_pidfd_signal_api(self) -> None:
        from tools import platform_load_namespace as namespace

        with (
            patch.object(namespace.signal, "pidfd_send_signal", None),
            patch.object(namespace.os, "pidfd_open") as pidfd_open,
        ):
            with self.assertRaisesRegex(
                NamespaceIntegrityError,
                "pidfd signalling is unavailable",
            ):
                _kill_tree(100, signal.SIGKILL)
            probe = probe_pid_namespace_capability(timeout_seconds=0.1)
            pidfd_open.assert_not_called()
        self.assertFalse(probe["available"])
        self.assertEqual(probe["reason"], "pidfd_signal_unavailable")

    def test_namespace_command_is_exact_root_drop_without_user_namespace(self) -> None:
        command = _namespace_command(
            worker_command=("/usr/bin/python3", "/checkout/worker.py"),
            config_path=Path("/tmp/config.json"),
            helper_path=Path("/checkout/platform_load_namespace.py"),
            expected_uid=1234,
            expected_gid=1234,
        )
        self.assertEqual(command[:6], [
            "/usr/bin/sudo", "-n", "/usr/bin/setpriv", "--pdeathsig", "SIGKILL", "--",
        ])
        self.assertEqual(command[6:12], [
            "/usr/bin/unshare", "--pid", "--fork", "--mount-proc", "--kill-child=SIGKILL", "--",
        ])
        self.assertNotIn("--user", command)
        self.assertNotIn("--map-root-user", command)
        inner = command.index("--reuid=1234")
        self.assertEqual(command[inner:inner + 13], [
            "--reuid=1234", "--regid=1234", "--clear-groups", "--no-new-privs",
            "--inh-caps=-all", "--ambient-caps=-all", "--bounding-set=-all",
            "--pdeathsig=SIGKILL", "--", "/usr/bin/python3",
            "/checkout/platform_load_namespace.py", "--mode", "namespace-worker",
        ])
        watchdog_source = (
            Path(__file__).resolve().parents[1] / "tools/platform_load_namespace.py"
        )
        source = watchdog_source.read_text(encoding="utf-8")
        self.assertIn("SYSTEM_SETPRIV", source)
        self.assertIn('"--pdeathsig"', source)

    def test_report_schema_requires_namespace_closed_and_timeout_reason_is_primary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.json"
            path.write_text(json.dumps({
                "worker_report_schema": WORKER_REPORT_SCHEMA,
                "report_complete": True,
            }))
            payload, error = _read_closed_report(path)
            self.assertIsNone(payload)
            self.assertEqual(error, "namespace_closed_missing_or_invalid")
        payload = _closed_failure_report(
            reason="max_duration_seconds",
            signal_number=signal.SIGKILL,
            returncode=-signal.SIGKILL,
            partial_work=True,
            inflight_unknown=True,
            report_error="report_not_complete",
            namespace_closed=False,
        )
        self.assertEqual(payload["runtime_supervisor"]["reason"], "max_duration_seconds")
        self.assertEqual(payload["runtime_supervisor"]["report_error"], "report_not_complete")
        containment = _closed_failure_report(
            reason="namespace_unclosed",
            signal_number=signal.SIGKILL,
            returncode=-signal.SIGKILL,
            partial_work=True,
            inflight_unknown=True,
            report_error="missing_or_symlink_report",
            namespace_closed=False,
        )
        self.assertEqual(containment["runtime_supervisor"]["reason"], "namespace_unclosed")
        self.assertEqual(containment["runtime_supervisor"]["report_error"], "missing_or_symlink_report")

    def test_reaped_zombie_is_closed_after_procfs_race(self) -> None:
        from unittest.mock import Mock

        process = Mock()
        process.pid = 1234
        process.poll.return_value = 0
        with (
            patch("tools.platform_load_runtime._pidfd_is_valid", return_value=True),
            patch("tools.platform_load_runtime._pidfd_is_live", return_value=False),
            patch(
                "tools.platform_load_runtime._read_process_starttime",
                side_effect=NamespaceIntegrityError("already reaped"),
            ),
            patch("tools.platform_load_runtime._read_process_state", return_value=None),
        ):
            self.assertTrue(
                _namespace_closed(
                    process,
                    pidfd=10,
                    starttime=1,
                    namespace_pid=1235,
                    namespace_pidfd=11,
                    namespace_starttime=2,
                    namespace_reaped=True,
                )
            )
        with (
            patch("tools.platform_load_runtime._pidfd_is_valid", return_value=True),
            patch("tools.platform_load_runtime._pidfd_is_live", return_value=False),
            patch(
                "tools.platform_load_runtime._read_process_starttime",
                side_effect=NamespaceIntegrityError("already reaped"),
            ),
        ):
            self.assertTrue(_captured_chain_closed({1234: (1, 10)}))

        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child_pidfd = os.pidfd_open(child.pid, 0)
        try:
            child_starttime = _read_process_starttime(child.pid)
            self.assertTrue(
                _reap_captured_chain(
                    {child.pid: (child_starttime, child_pidfd)},
                    timeout_seconds=1.0,
                    poll_seconds=0.01,
                )
            )
            self.assertIsNone(_read_process_state(child.pid))
        finally:
            os.close(child_pidfd)
            if child.poll() is None:
                child.wait(timeout=1)

    def test_namespace_handshake_rejects_wrapper_early_exit(self) -> None:
        from unittest.mock import Mock

        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        stream = os.fdopen(read_fd, "rb")
        process = Mock()
        process.poll.return_value = 125
        try:
            self.assertFalse(
                _await_namespace_ready(
                    stream,
                    process,
                    deadline=time.monotonic() + 0.2,
                )
            )
        finally:
            stream.close()

    def test_namespace_handshake_rejects_malformed_ready_without_overread(self) -> None:
        from unittest.mock import Mock

        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"NOPE\n")
        os.close(write_fd)
        stream = os.fdopen(read_fd, "rb")
        process = Mock()
        process.poll.return_value = None
        try:
            self.assertFalse(
                _await_namespace_ready(
                    stream,
                    process,
                    deadline=time.monotonic() + 0.2,
                )
            )
        finally:
            stream.close()

    def test_startup_failure_markers_are_closed_and_fd_safe(self) -> None:
        from types import SimpleNamespace
        from tools import platform_load_namespace as namespace
        from tools.platform_load_runtime import (
            NAMESPACE_STARTUP_FAILURE_PREFIX,
            NAMESPACE_STARTUP_STAGE_CODES,
            _read_post_ready_startup_failure,
        )

        read_fd, write_fd = os.pipe()
        inheritable_states: list[bool] = []
        original_set_inheritable = os.set_inheritable

        def set_inheritable(descriptor: int, inheritable: bool) -> None:
            original_set_inheritable(descriptor, inheritable)
            inheritable_states.append(os.get_inheritable(descriptor))

        try:
            with (
                patch.object(namespace.os, "dup", return_value=write_fd),
                patch.object(namespace.os, "set_inheritable", side_effect=set_inheritable),
                patch.object(
                    namespace, "_set_parent_death_signal",
                    side_effect=NamespaceCapabilityError("private startup failure"),
                ),
            ):
                with self.assertRaises(namespace._NamespaceBootstrapFailure) as raised:
                    namespace._namespace_worker(Path("/unused/config"))
            write_fd = -1
            self.assertEqual(raised.exception.startup_stage, "namespace_pdeathsig")
            self.assertEqual(inheritable_states, [False])
            marker = os.read(read_fd, 16)
            self.assertEqual(
                marker,
                NAMESPACE_STARTUP_FAILURE_PREFIX
                + NAMESPACE_STARTUP_STAGE_CODES["namespace_pdeathsig"],
            )

            post_read, post_write = os.pipe()
            real_write = os.write

            def write_only_failure_channel(descriptor: int, data: bytes) -> int:
                if descriptor == 1:
                    return len(data)
                return real_write(descriptor, data)

            try:
                with (
                    patch.object(namespace.os, "dup", return_value=post_write),
                    patch.object(namespace, "_set_parent_death_signal"),
                    patch.object(namespace, "_config", return_value={"worker_command": ["/unused"]}),
                    patch.object(namespace.os, "write", side_effect=write_only_failure_channel),
                    patch.object(namespace.os, "read", return_value=b"ACK\n"),
                    patch.object(namespace.os, "dup2"),
                    patch.object(
                        namespace, "_restore_worker_binding_environment",
                        side_effect=NamespaceIntegrityError("private binding failure"),
                    ),
                ):
                    with self.assertRaises(namespace._NamespaceBootstrapFailure) as post_failure:
                        namespace._namespace_worker(Path("/unused/config"))
                post_write = -1
                self.assertEqual(post_failure.exception.startup_stage, "namespace_binding_restore")
                self.assertEqual(
                    os.read(post_read, 16),
                    NAMESPACE_STARTUP_FAILURE_PREFIX
                    + NAMESPACE_STARTUP_STAGE_CODES["namespace_binding_restore"],
                )
            finally:
                os.close(post_read)
                if post_write >= 0:
                    os.close(post_write)

            marker_read, marker_write = os.pipe()
            try:
                os.write(
                    marker_write,
                    NAMESPACE_STARTUP_FAILURE_PREFIX
                    + NAMESPACE_STARTUP_STAGE_CODES["namespace_worker_exec"],
                )
                os.close(marker_write)
                marker_write = -1
                with os.fdopen(marker_read, "rb") as marker_stream:
                    marker_read = -1
                    self.assertEqual(
                        _read_post_ready_startup_failure(marker_stream),
                        "namespace_worker_exec",
                    )
            finally:
                if marker_write >= 0:
                    os.close(marker_write)
                if marker_read >= 0:
                    os.close(marker_read)

            # The outer failure writer runs in its own child process. The
            # pdeathsig failure injection verifies CLOEXEC was set before the
            # safe closed code was written and status 125 was preserved.
            outer_read, outer_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
            parent_fd = os.open(os.devnull, os.O_RDONLY | os.O_CLOEXEC)
            pid = os.fork()
            if pid == 0:
                def fail_after_cloexec() -> None:
                    if os.get_inheritable(outer_write):
                        os.write(outer_write, b"\xff")
                        raise AssertionError("diagnostic fd must be close-on-exec")
                    raise OSError("private pdeathsig failure")

                with patch.object(namespace, "_set_parent_death_signal", side_effect=fail_after_cloexec):
                    namespace._exec_watchdog_child(
                        parent_pidfd=parent_fd, diagnostic_fd=outer_write,
                        command=["/not-executed"],
                    )
                os._exit(0)
            os.close(outer_write)
            outer_write = -1
            os.close(parent_fd)
            _, child_status = os.waitpid(pid, 0)
            self.assertTrue(os.WIFEXITED(child_status))
            self.assertEqual(os.WEXITSTATUS(child_status), 125)
            self.assertEqual(os.read(outer_read, 8), namespace.WATCHDOG_STARTUP_STAGE_CODES[
                "watchdog_pdeathsig"
            ])
            os.close(outer_read)
            outer_read = -1
        finally:
            os.close(read_fd)
            if write_fd >= 0:
                os.close(write_fd)
            if 'outer_read' in locals() and outer_read >= 0:
                os.close(outer_read)
            if 'outer_write' in locals() and outer_write >= 0:
                os.close(outer_write)

        # The helper can write and exit between the parent's spawn and its
        # first poll; the parser must drain the complete marker before using
        # this already-exited status.
        process = SimpleNamespace(poll=lambda: 125)
        marker_read, marker_write = os.pipe()
        try:
            from tools.platform_load_runtime import _await_namespace_ready

            os.write(
                marker_write,
                NAMESPACE_STARTUP_FAILURE_PREFIX
                + NAMESPACE_STARTUP_STAGE_CODES["namespace_config_read"],
            )
            os.close(marker_write)
            marker_write = -1
            stage: list[str] = []
            with os.fdopen(marker_read, "rb") as marker_stream:
                marker_read = -1
                self.assertFalse(_await_namespace_ready(
                    marker_stream, process,
                    deadline=time.monotonic() + 0.2, startup_failure=stage,
                ))
            self.assertEqual(stage, ["namespace_config_read"])
        finally:
            if marker_write >= 0:
                os.close(marker_write)
            if marker_read >= 0:
                os.close(marker_read)

    def test_watchdog_diagnostic_decoder_preserves_kill_precedence(self) -> None:
        from tools.platform_load_runtime import (
            _aggregate_startup_failure_stage,
            _decode_watchdog_startup_diagnostics,
        )

        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\x22"),
            (None, "watchdog_pdeathsig"),
        )
        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\x02\x22"),
            ("pidfd_signal_eperm_unclassified", "watchdog_pdeathsig"),
        )
        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\x01\x22"),
            ("pidfd_signal_eperm_trusted_mediator_skipped", "watchdog_pdeathsig"),
        )
        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\xff"),
            (None, "unknown"),
        )
        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\x22\x23"),
            (None, "unknown"),
        )
        self.assertEqual(
            _decode_watchdog_startup_diagnostics(b"\x01\x02\x22"),
            ("pidfd_signal_eperm_unclassified", "unknown"),
        )
        self.assertEqual(
            _aggregate_startup_failure_stage(
                namespace_ready_stage="namespace_config_read",
                namespace_post_ready_stage=None,
                watchdog_stage="watchdog_supervision",
                returncode=125,
            ),
            "unknown",
        )
        self.assertEqual(
            _aggregate_startup_failure_stage(
                namespace_ready_stage=None,
                namespace_post_ready_stage=None,
                watchdog_stage="watchdog_supervision",
                returncode=125,
            ),
            "watchdog_supervision",
        )
        self.assertEqual(
            _aggregate_startup_failure_stage(
                namespace_ready_stage=None,
                namespace_post_ready_stage=None,
                watchdog_stage=None,
                returncode=125,
            ),
            "exec_chain_exit_125",
        )

    def test_namespace_bootstrap_rejects_pid_reuse_and_closed_pidfd(self) -> None:
        from tools.platform_load_runtime import (
            _read_process_starttime,
            _read_process_state,
            _reap_namespace_init,
        )

        parent_pid = os.getpid()
        parent_starttime = _read_process_starttime(parent_pid)
        parent_pidfd = os.pidfd_open(parent_pid, 0)
        try:
            with self.assertRaises(NamespaceIntegrityError):
                _verify_expected_parent(
                    expected_parent_pid=parent_pid + 1,
                    expected_parent_starttime=parent_starttime,
                    parent_pidfd=parent_pidfd,
                )
            os.close(parent_pidfd)
            with self.assertRaises(NamespaceIntegrityError):
                _verify_expected_parent(
                    expected_parent_pid=parent_pid,
                    expected_parent_starttime=parent_starttime,
                    parent_pidfd=parent_pidfd,
                )
        finally:
            try:
                os.close(parent_pidfd)
            except OSError:
                pass

        child = subprocess.Popen([sys.executable, '-c', 'pass'])
        child_pidfd = os.pidfd_open(child.pid, 0)
        child_starttime = _read_process_starttime(child.pid)
        try:
            self.assertTrue(
                _reap_namespace_init(
                    child.pid,
                    namespace_starttime=child_starttime,
                    namespace_pidfd=child_pidfd,
                    timeout_seconds=1.0,
                    poll_seconds=0.01,
                )
            )
            self.assertIsNone(_read_process_state(child.pid))
        finally:
            os.close(child_pidfd)
            if child.poll() is None:
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=1)
                except ChildProcessError:
                    pass

    def test_external_term_is_reaped_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / 'worker.py'
            script.write_text(WORKER_SCRIPT)
            supervisor = root / 'supervisor.py'
            supervisor.write_text(
                textwrap.dedent(
                    f"""
                    import sys
                    import signal
                    sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r})
                    from pathlib import Path
                    from tools.platform_load_runtime import run_supervised
                    handler_ready = Path({str(root / 'handler-ready')!r})
                    original_signal = signal.signal
                    def observe_signal(signum, handler):
                        previous = original_signal(signum, handler)
                        if signum == signal.SIGTERM and callable(handler):
                            handler_ready.write_text('ready\\n')
                        return previous
                    signal.signal = observe_signal
                    result = run_supervised(
                        worker_command=(sys.executable, {str(script)!r}),
                        report_path=Path({str(root / 'final.json')!r}),
                        worker_report_path=Path({str(root / 'child.json')!r}),
                        max_duration_seconds=10,
                        max_runner_minutes=1,
                        worker_config={{
                            'binding': {{
                                'source_git_sha': 'a' * 40,
                                'app_target_sha': 'a' * 40,
                                'source_binding': None,
                                'source_binding_sha256': None,
                                'external_run_id': '1',
                            }},
                            'mode': 'external-term',
                            'started_file': {str(root / 'worker-started')!r},
                        }},
                        term_grace_seconds=0.05,
                        poll_seconds=0.01,
                    )
                    print(result.reason)
                    """
                )
            )
            process = subprocess.Popen([sys.executable, str(supervisor)], stdout=subprocess.PIPE)
            ready_path = root / 'handler-ready'
            worker_started_path = root / 'worker-started'
            ready_deadline = time.monotonic() + 5
            ready = False
            while time.monotonic() < ready_deadline:
                try:
                    handler_ready = ready_path.read_text() == 'ready\n'
                    worker_started = worker_started_path.read_text() == 'started'
                    if handler_ready and worker_started:
                        ready = True
                        break
                except FileNotFoundError:
                    pass
                if process.poll() is not None:
                    break
                time.sleep(0.01)
            self.assertTrue(ready, 'supervisor handler and worker readiness timed out')
            process.send_signal(signal.SIGTERM)
            stdout, _ = process.communicate(timeout=3)
            self.assertEqual(process.returncode, 0)
            self.assertEqual(stdout.decode().strip(), 'external_signal')
            payload = json.loads((root / 'final.json').read_text())
            self.assertTrue(payload['inflight_unknown'])
            self.assertIs(payload['runtime_supervisor']['descendants_reaped'], True)


if __name__ == '__main__':
    unittest.main()
