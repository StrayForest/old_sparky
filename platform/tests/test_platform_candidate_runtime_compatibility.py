"""Pure contracts for the baseline runtime schema-compatibility runner."""

from __future__ import annotations

from argparse import Namespace
from contextlib import ExitStack, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from typing import Any
from unittest import mock


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_ROOT / "tools"))

import platform_candidate_acceptance as acceptance  # noqa: E402


class CandidateRuntimeDatabaseBindingTests(unittest.TestCase):
    def test_binding_changes_with_service_identity_or_database_oid(self) -> None:
        args = Namespace(github_run_id="123456", github_run_attempt="2")
        context = acceptance._database_binding_context(args, "a" * 64)
        state = {
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": 54321,
        }
        expected = acceptance.candidate_baseline.compute_database_binding_sha256(
            **context,
            database_oid=54321,
        )

        self.assertEqual(acceptance._database_state_binding(state, context), expected)
        self.assertNotEqual(
            acceptance._database_state_binding({**state, "database_oid": 54322}, context),
            expected,
        )
        other_service = acceptance._database_binding_context(args, "b" * 64)
        self.assertNotEqual(acceptance._database_state_binding(state, other_service), expected)

    def test_database_probe_rejects_an_unbound_database_or_multiple_heads(self) -> None:
        valid = {
            "database_name": "platformdb_test",
            "database_oid": 54321,
            "database_schema": "platform",
            "version_rows": ["20261115_0056"],
        }
        def completed(value: dict[str, object]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["python"], returncode=0,
                stdout=json.dumps(value, sort_keys=True, separators=(",", ":")),
            )
        with mock.patch.object(acceptance.subprocess, "run", return_value=completed(valid)):
            self.assertEqual(
                acceptance._candidate_database_state(Path("/python"), cwd=Path("/app"), env={}),
                valid,
            )
        for invalid in (
            {**valid, "database_name": "platformdb"},
            {**valid, "database_schema": "public"},
            {**valid, "database_oid": True},
            {**valid, "version_rows": ["20261115_0056", "20261220_0057"]},
        ):
            with self.subTest(invalid=invalid), mock.patch.object(
                acceptance.subprocess, "run", return_value=completed(invalid)
            ), self.assertRaises(acceptance.CandidateError):
                acceptance._candidate_database_state(Path("/python"), cwd=Path("/app"), env={})


class CandidateRuntimeCompatibilityDispatchTests(unittest.TestCase):
    def test_candidate_report_rejects_boolean_test_counts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="candidate-report-counts-") as temporary:
            root = Path(temporary)
            fixture_path = root / "fixture-receipt.json"
            report_path = root / "journey-report.json"
            source_sha = "a" * 40
            run_id = "123456789-1"
            release_slug = "release-a123456789abc"
            cleanup = {
                "status": "passed",
                "exact_created_rows_absent": True,
                "session_file_absent": True,
                "absence_counts": dict(acceptance._CANDIDATE_FIXTURE_ABSENCE_COUNTS),
            }
            fixture_path.write_text(json.dumps({
                "schema_version": 1,
                "source_sha": source_sha,
                "marker": run_id,
                "created_counts": dict(acceptance._CANDIDATE_FIXTURE_CREATED_COUNTS),
                "cleanup": cleanup,
            }), encoding="ascii")
            report_path.write_text(json.dumps({
                "schema_version": 1,
                "status": "passed",
                "source_sha": source_sha,
                "release_slug": release_slug,
                "run_id": run_id,
                "test_counts": {"total": 10, "passed": 10, "failed": False, "skipped": 0, "flaky": 0},
                "test_identity_sha256": "b" * 64,
                "journeys": acceptance.REQUIRED_JOURNEYS,
                "cleanup_receipt_sha256": acceptance._sha(fixture_path),
                "public_fixture_manifest_sha256": "c" * 64,
                "public_source_id": "https://old-sparky.com/api/v1/content/patch-index",
            }), encoding="ascii")

            with self.assertRaises(acceptance.CandidateError):
                acceptance._validate_report(
                    report_path,
                    source_sha=source_sha,
                    release_slug=release_slug,
                    run_id=run_id,
                    fixture_receipt=fixture_path,
                    session_file=root / "session.json",
                )

    def test_candidate_redis_urls_are_a_closed_port_set(self) -> None:
        self.assertEqual(
            acceptance._candidate_redis_urls(6379),
            (
                "redis://127.0.0.1:6379/15",
                "redis://127.0.0.1:6379/14",
                "redis://127.0.0.1:6379/13",
            ),
        )
        self.assertEqual(
            acceptance._candidate_redis_urls(6380),
            (
                "redis://127.0.0.1:6380/15",
                "redis://127.0.0.1:6380/14",
                "redis://127.0.0.1:6380/13",
            ),
        )
        for port in (0, 6381, True, "6380"):
            with self.subTest(port_type=type(port).__name__), self.assertRaises(acceptance.CandidateError):
                acceptance._candidate_redis_urls(port)  # type: ignore[arg-type]

    def test_candidate_redis_service_ids_are_distinct_and_exact_loopback_bindings(self) -> None:
        baseline_service_id = "a" * 64
        post_migration_service_id = "b" * 64
        results = (
            subprocess.CompletedProcess(
                args=["docker"],
                returncode=0,
                stdout=f"{baseline_service_id}\ntrue\n127.0.0.1:6379\n",
            ),
            subprocess.CompletedProcess(
                args=["docker"],
                returncode=0,
                stdout=f"{post_migration_service_id}\ntrue\n127.0.0.1:6380\n",
            ),
        )
        with (
            mock.patch.dict(os.environ, {
                acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: baseline_service_id,
                acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: post_migration_service_id,
            }),
            mock.patch.object(acceptance.subprocess, "run", side_effect=results) as inspect,
        ):
            acceptance._validate_candidate_redis_services()

        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(inspect.call_args_list[0].args[0][-1], baseline_service_id)
        self.assertEqual(inspect.call_args_list[1].args[0][-1], post_migration_service_id)
        self.assertTrue(all(call.kwargs["timeout"] == 10 for call in inspect.call_args_list))
        self.assertTrue(all(call.kwargs["stderr"] == subprocess.DEVNULL for call in inspect.call_args_list))

        with (
            mock.patch.dict(os.environ, {
                acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: baseline_service_id,
                acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: baseline_service_id,
            }),
            mock.patch.object(acceptance.subprocess, "run") as inspect,
            self.assertRaises(acceptance.CandidateError) as raised,
        ):
            acceptance._validate_candidate_redis_services()
        self.assertEqual(raised.exception.reason_code, "redis_service_id")
        inspect.assert_not_called()

        with (
            mock.patch.dict(os.environ, {
                acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: baseline_service_id,
                acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: post_migration_service_id,
            }),
            mock.patch.object(
                acceptance.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    args=["docker"],
                    returncode=0,
                    stdout=f"{baseline_service_id}\nfalse\n127.0.0.1:6379\n",
                ),
            ),
            self.assertRaises(acceptance.CandidateError) as raised,
        ):
            acceptance._validate_candidate_redis_services()
        self.assertEqual(raised.exception.reason_code, "redis_service_state")

        with (
            mock.patch.dict(os.environ, {
                acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: baseline_service_id,
                acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: post_migration_service_id,
            }),
            mock.patch.object(
                acceptance.subprocess,
                "run",
                side_effect=(
                    subprocess.CompletedProcess(
                        args=["docker"],
                        returncode=0,
                        stdout=f"{baseline_service_id}\ntrue\n127.0.0.1:6379\n",
                    ),
                    subprocess.CompletedProcess(
                        args=["docker"],
                        returncode=0,
                        stdout=f"{post_migration_service_id}\ntrue\n0.0.0.0:6380\n",
                    ),
                ),
            ),
            self.assertRaises(acceptance.CandidateError) as raised,
        ):
            acceptance._validate_candidate_redis_services()
        self.assertEqual(raised.exception.reason_code, "redis_service_endpoint")

    def test_candidate_redis_preflight_requires_empty_db15_and_valid_identity(self) -> None:
        valid = {"run_id": "c" * 40, "version": "7.2.0", "db": 15, "key_count": 0}

        def completed(value: dict[str, object], *, returncode: int = 0) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                args=["python"],
                returncode=returncode,
                stdout=json.dumps(value, sort_keys=True, separators=(",", ":")),
            )

        with mock.patch.object(acceptance.subprocess, "run", return_value=completed(valid)) as probe:
            state = acceptance._candidate_redis_state(
                Path("/candidate-python"), cwd=Path("/candidate"),
                env={"PLATFORM_REDIS_URL": "redis://127.0.0.1:6380/15"},
            )
        self.assertEqual(state, valid)
        self.assertEqual(probe.call_args.args[0][:2], ["/candidate-python", "-c"])
        self.assertEqual(probe.call_args.kwargs["env"]["PLATFORM_REDIS_URL"], "redis://127.0.0.1:6380/15")
        self.assertEqual(
            acceptance._candidate_redis_identity_digest(valid),
            hashlib.sha256(
                json.dumps(
                    {"db": 15, "run_id": "c" * 40, "version": "7.2.0"},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
        )
        for invalid in (
            {**valid, "db": 14},
            {**valid, "key_count": 1},
            {**valid, "run_id": "not-a-redis-run-id"},
            {**valid, "version": ""},
        ):
            with self.subTest(field=next(key for key in invalid if invalid[key] != valid.get(key))), mock.patch.object(
                acceptance.subprocess, "run", return_value=completed(invalid)
            ), self.assertRaises(acceptance.CandidateError) as raised:
                acceptance._candidate_redis_state(
                    Path("/candidate-python"), cwd=Path("/candidate"), env={},
                )
            self.assertEqual(raised.exception.reason_code, "redis_identity_invalid")

    def test_gateway_reuse_address_does_not_replace_an_active_listener(self) -> None:
        self.assertTrue(acceptance.CandidateGateway.allow_reuse_address)
        self.assertFalse(getattr(acceptance.CandidateGateway, "allow_reuse_port", False))

        active = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        contender = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            active.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            active.bind(("127.0.0.1", 0))
            active.listen(1)
            contender.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                contender.bind(active.getsockname())
        finally:
            contender.close()
            active.close()

    def _invoke_gateway_handler(
        self,
        connection: mock.Mock,
        writer: mock.Mock,
        *,
        end_headers: mock.Mock | None = None,
        error_sender: mock.Mock | None = None,
    ) -> tuple[SimpleNamespace, mock.Mock, str]:
        error_sender = error_sender or mock.Mock()
        handler = SimpleNamespace(
            headers={"Host": "candidate.local.test:8443", "Content-Length": "0"},
            path="/api/health",
            command="GET",
            rfile=io.BytesIO(),
            wfile=writer,
            server=SimpleNamespace(api_port=8010, web_port=3000),
            send_error=error_sender,
            send_response=mock.Mock(),
            send_header=mock.Mock(),
            end_headers=end_headers or mock.Mock(),
            close_connection=False,
        )
        diagnostic = io.StringIO()
        with (
            mock.patch.object(acceptance.http.client, "HTTPConnection", return_value=connection),
            redirect_stderr(diagnostic),
        ):
            acceptance.CandidateHandler._handle(handler)
        return handler, error_sender, diagnostic.getvalue()

    def test_gateway_precommit_upstream_failure_sends_one_502_and_safe_diagnostic(self) -> None:
        connection = mock.Mock()
        connection.request.side_effect = OSError("private upstream detail")
        writer = mock.Mock()
        writer.closed = False

        handler, error_sender, diagnostic = self._invoke_gateway_handler(connection, writer)

        error_sender.assert_called_once_with(502)
        self.assertTrue(handler.close_connection)
        connection.close.assert_called_once_with()
        self.assertEqual(
            diagnostic,
            "candidate-gateway: request_failure phase=upstream_request "
            "error_class=os_error response_attempted=false\n",
        )
        self.assertNotIn("private upstream detail", diagnostic)

    def test_gateway_postcommit_tls_write_failure_closes_without_second_response(self) -> None:
        for failed_write in ("headers", "body"):
            with self.subTest(failed_write=failed_write):
                connection = mock.Mock()
                response = mock.Mock(status=200, reason="OK")
                response.read.return_value = b"payload"
                response.getheaders.return_value = []
                connection.getresponse.return_value = response
                writer = mock.Mock()
                writer.closed = False
                end_headers = mock.Mock()
                if failed_write == "headers":
                    end_headers.side_effect = acceptance.ssl.SSLEOFError("private TLS detail")
                else:
                    writer.write.side_effect = acceptance.ssl.SSLEOFError("private TLS detail")

                handler, error_sender, diagnostic = self._invoke_gateway_handler(
                    connection, writer, end_headers=end_headers
                )

                error_sender.assert_not_called()
                self.assertTrue(handler.close_connection)
                connection.close.assert_called_once_with()
                self.assertEqual(handler.send_response.call_count, 1)
                self.assertEqual(
                    diagnostic,
                    "candidate-gateway: request_failure "
                    f"phase=downstream_{failed_write} error_class=tls_eof response_attempted=true\n",
                )
                self.assertNotIn("private TLS detail", diagnostic)

    def test_gateway_failed_502_write_is_not_retried(self) -> None:
        connection = mock.Mock()
        connection.request.side_effect = OSError("private upstream detail")
        writer = mock.Mock()
        writer.closed = False
        error_sender = mock.Mock(side_effect=OSError("private response detail"))

        handler, error_sender, diagnostic = self._invoke_gateway_handler(
            connection, writer, error_sender=error_sender
        )

        error_sender.assert_called_once_with(502)
        self.assertTrue(handler.close_connection)
        self.assertEqual(
            diagnostic,
            "candidate-gateway: request_failure phase=upstream_request "
            "error_class=os_error response_attempted=false\n"
            "candidate-gateway: request_failure phase=downstream_error "
            "error_class=os_error response_attempted=true\n",
        )
        self.assertNotIn("private", diagnostic)

    def test_workspace_cleanup_removes_owned_readonly_trees_without_following_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="candidate-workspace-cleanup-") as temporary:
            runner_temp = Path(temporary).resolve()
            protected_file = runner_temp / "protected-file"
            protected_file.write_bytes(b"outside file")
            os.chmod(protected_file, 0o444)
            protected_directory = runner_temp / "protected-directory"
            protected_directory.mkdir(mode=0o700)
            protected_child = protected_directory / "sentinel"
            protected_child.write_bytes(b"outside directory")
            os.chmod(protected_directory, 0o555)

            workspace = runner_temp / ".candidate-acceptance-work-readonly"
            workspace.mkdir(mode=0o700)
            runtime = workspace / "liveqa-runtime"
            runtime.mkdir(mode=0o700)
            browser_directory = runtime / "browsers"
            browser_directory.mkdir(mode=0o700)
            runtime_manifest = browser_directory / "runtime-manifest.json"
            runtime_manifest.write_bytes(b"runtime")
            os.chmod(runtime_manifest, 0o444)
            (runtime / "external-file-link").symlink_to(protected_file)
            (runtime / "external-directory-link").symlink_to(protected_directory, target_is_directory=True)
            os.chmod(browser_directory, 0o555)
            os.chmod(runtime, 0o555)
            root_owned_archive = workspace / "gha-123-1-abcdef123456.tar.gz"
            root_owned_archive.write_bytes(b"staged archive")
            os.chmod(root_owned_archive, 0o444)
            root_owned_checksum = workspace / "gha-123-1-abcdef123456.tar.gz.sha256"
            root_owned_checksum.write_bytes(b"staged checksum")
            os.chmod(root_owned_checksum, 0o444)

            with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(runner_temp)}):
                identity = acceptance._candidate_workspace_identity(workspace)
                self.assertIsNotNone(identity)
                mode_checks: list[int] = []
                readonly_file_modes: list[int] = []
                real_rmtree = shutil.rmtree
                real_lstat = os.lstat
                root_owned_entries = {root_owned_archive, root_owned_checksum, runtime / "external-file-link"}

                def lstat_with_root_owned_entries(
                    path: os.PathLike[str] | str,
                    *,
                    dir_fd: int | None = None,
                ) -> object:
                    info = real_lstat(path, dir_fd=dir_fd) if dir_fd is not None else real_lstat(path)
                    if dir_fd is None and Path(path) in root_owned_entries:
                        return SimpleNamespace(
                            st_mode=info.st_mode,
                            st_dev=info.st_dev,
                            st_ino=info.st_ino,
                            st_uid=0,
                            st_nlink=info.st_nlink,
                        )
                    return info

                def inspect_then_remove(path: Path) -> None:
                    for current, _directories, files in os.walk(path, topdown=True, followlinks=False):
                        current_path = Path(current)
                        if current_path.name in {"liveqa-runtime", "browsers"}:
                            mode_checks.append(os.stat(current_path, follow_symlinks=False).st_mode & 0o7777)
                        for name in files:
                            if name == "runtime-manifest.json":
                                readonly_file_modes.append(
                                    os.stat(current_path / name, follow_symlinks=False).st_mode & 0o7777
                                )
                    real_rmtree(path)

                setattr(inspect_then_remove, "avoids_symlink_attacks", True)
                with (
                    mock.patch.object(acceptance.os, "lstat", side_effect=lstat_with_root_owned_entries),
                    mock.patch.object(acceptance.shutil, "rmtree", inspect_then_remove),
                ):
                    outcome = acceptance._remove_candidate_workspace(workspace, expected_identity=identity)

                self.assertIsNone(outcome)
                self.assertFalse(workspace.exists())
                self.assertEqual(mode_checks, [0o755, 0o755])
                self.assertEqual(readonly_file_modes, [0o444])
                self.assertEqual(protected_file.read_bytes(), b"outside file")
                self.assertEqual(os.stat(protected_file, follow_symlinks=False).st_mode & 0o777, 0o444)
                self.assertTrue(protected_directory.is_dir())
                self.assertTrue(protected_child.is_file())
                self.assertEqual(os.stat(protected_directory, follow_symlinks=False).st_mode & 0o777, 0o555)
                self.assertIsNone(
                    acceptance._remove_candidate_workspace(
                        workspace,
                        expected_identity=identity,
                    )
                )
                os.chmod(protected_directory, 0o755)

                hardlink_workspace = runner_temp / ".candidate-acceptance-work-hardlink"
                hardlink_workspace.mkdir(mode=0o700)
                hardlink = hardlink_workspace / "shared-file"
                os.link(protected_file, hardlink)
                hardlink_identity = acceptance._candidate_workspace_identity(hardlink_workspace)
                self.assertEqual(
                    acceptance._remove_candidate_workspace(
                        hardlink_workspace,
                        expected_identity=hardlink_identity,
                    ),
                    "unsafe_entry",
                )
                self.assertTrue(hardlink_workspace.is_dir())
                self.assertEqual(protected_file.read_bytes(), b"outside file")

                replaced_workspace = runner_temp / ".candidate-acceptance-work-replaced"
                replaced_workspace.mkdir(mode=0o700)
                replaced_identity = acceptance._candidate_workspace_identity(replaced_workspace)
                preserved_original = runner_temp / ".candidate-acceptance-work-replaced-original"
                replaced_workspace.rename(preserved_original)
                replaced_workspace.mkdir(mode=0o700)
                self.assertEqual(
                    acceptance._remove_candidate_workspace(
                        replaced_workspace,
                        expected_identity=replaced_identity,
                    ),
                    "identity_mismatch",
                )
                self.assertTrue(replaced_workspace.is_dir())
                self.assertTrue(preserved_original.is_dir())

                symlink_workspace = runner_temp / ".candidate-acceptance-work-symlink"
                symlink_workspace.mkdir(mode=0o700)
                symlink_identity = acceptance._candidate_workspace_identity(symlink_workspace)
                symlink_workspace.rmdir()
                symlink_workspace.symlink_to(protected_directory, target_is_directory=True)
                self.assertEqual(
                    acceptance._remove_candidate_workspace(
                        symlink_workspace,
                        expected_identity=symlink_identity,
                    ),
                    "unsafe_root",
                )
                self.assertTrue(symlink_workspace.is_symlink())
                self.assertTrue(protected_child.is_file())

                foreign_workspace = runner_temp / ".candidate-acceptance-work-foreign"
                foreign_workspace.mkdir(mode=0o700)
                foreign_identity = acceptance._candidate_workspace_identity(foreign_workspace)
                runner_uid = os.geteuid()
                with mock.patch.object(acceptance.os, "geteuid", return_value=runner_uid + 1):
                    outcome = acceptance._remove_candidate_workspace(
                        foreign_workspace,
                        expected_identity=foreign_identity,
                    )
                self.assertEqual(outcome, "unsafe_root")
                self.assertTrue(foreign_workspace.is_dir())

    def _run_acceptance_mock(
        self,
        *,
        target: bool = False,
        authorize_retained: bool = False,
        fail_at: str | None = None,
        fail_second_gateway: bool = False,
        fail_outer_cleanup: bool = False,
        identical_redis_run_id: bool = False,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="candidate-double-acceptance-") as temporary:
            root = Path(temporary)
            output_root = root / "outputs"
            output_root.mkdir(mode=0o700)
            browser_cache = root / (
                "platform-candidate-playwright-browsers" if target else "platform-baseline-playwright-browsers"
            )
            browser_cache.mkdir(mode=0o700)
            baseline_archive = root / "baseline.tar.gz"
            baseline_archive.write_bytes(b"bounded baseline archive fixture")
            candidate_archive = root / "candidate.tar.gz"
            candidate_archive.write_bytes(b"bounded candidate archive fixture")
            baseline_sha256 = hashlib.sha256(baseline_archive.read_bytes()).hexdigest()
            candidate_sha256 = hashlib.sha256(candidate_archive.read_bytes()).hexdigest()
            baseline_head = "20261115_0056"
            candidate_head = "20261220_0057"
            baseline_source = "e" * 40
            candidate_source = "f" * 40
            baseline_slug = "gha-100-1-eeeeeeeeeeee"
            candidate_slug = "gha-200-1-ffffffffffff"
            receipt_path = output_root / "gate-receipt.json"
            proof_path = output_root / "runtime-proof.json"
            args = Namespace(
                role="target" if target else "baseline",
                release_archive=candidate_archive if target else baseline_archive,
                archive_sha256=candidate_sha256 if target else baseline_sha256,
                release_slug=candidate_slug if target else baseline_slug,
                expected_source_sha=candidate_source if target else baseline_source,
                workflow_mode="deploy" if authorize_retained else "baseline-reconcile",
                outer_artifact_id="101",
                outer_artifact_digest="sha256:" + "a" * 64,
                github_run_id="123456",
                github_run_attempt="2",
                classifier_run_id="123455",
                classifier_run_attempt="1",
                security_provenance_digest="b" * 64,
                baseline_runtime_proof_digest="",
                baseline_runtime_proof_required="false",
                receipt_output=receipt_path,
                compatibility_candidate_archive=candidate_archive,
                compatibility_candidate_archive_sha256=candidate_sha256,
                compatibility_candidate_release_slug=candidate_slug,
                compatibility_candidate_source_sha=candidate_source,
                compatibility_candidate_outer_artifact_id="201",
                compatibility_candidate_outer_artifact_digest="sha256:" + "c" * 64,
                runtime_proof_output=proof_path,
            )
            service_id = "9" * 64
            database_binding = acceptance._database_binding_context(args, service_id)
            binding_sha256 = acceptance.candidate_baseline.compute_database_binding_sha256(
                **database_binding,
                database_oid=54321,
            )
            baseline_state = {
                "database_name": "platformdb_test",
                "database_schema": "platform",
                "database_oid": 54321,
                "version_rows": [baseline_head],
            }
            candidate_state = {**baseline_state, "version_rows": [candidate_head]}
            database_states = iter((
                baseline_state,
                baseline_state,
                baseline_state,
                candidate_state,
                candidate_state,
                candidate_state,
            ))
            redis_state_by_port = {
                6379: {"run_id": "1" * 40, "version": "7.2.0", "db": 15, "key_count": 0},
                6380: {
                    "run_id": "1" * 40 if identical_redis_run_id else "2" * 40,
                    "version": "7.2.0",
                    "db": 15,
                    "key_count": 0,
                },
            }
            records: dict[str, Any] = {
                "candidate_stage_roots": [],
                "baseline_stage_roots": [],
                "database_envs": [],
                "redis_envs": [],
                "redis_states": [],
                "worker_envs": [],
                "commands": [],
                "fixture_calls": [],
                "browser_envs": [],
                "events": [],
                "gateway_addresses": [],
                "browser_runs": [],
                "receipt_writes": [],
                "outer_runtime_roots": [],
                "ca_cleanup_calls": 0,
            }

            class FakeGateway:
                allow_reuse_address = acceptance.CandidateGateway.allow_reuse_address
                allow_reuse_port = False
                call_count = 0

                def __init__(self, address: tuple[str, int], *_args: object) -> None:
                    type(self).call_count += 1
                    records["gateway_addresses"].append(address)
                    if fail_second_gateway and type(self).call_count == 2:
                        raise OSError("private fixed-port conflict detail")
                    self.socket = object()

                def serve_forever(self) -> None:
                    return None

                def shutdown(self) -> None:
                    return None

                def server_close(self) -> None:
                    return None

            class FakeTls:
                def load_cert_chain(self, *_args: object) -> None:
                    return None

                def set_servername_callback(self, _callback: object) -> None:
                    return None

                def wrap_socket(self, sock: object, *, server_side: bool) -> object:
                    del server_side
                    return sock

            outer_runtime_root: Path | None = None
            real_rmtree = shutil.rmtree

            def validate_staged_artifact(**kwargs: Any) -> None:
                nonlocal outer_runtime_root
                app = kwargs["app"]
                release_slug = kwargs["release_slug"]
                expected_source = kwargs["expected_source_sha"]
                stage_root = Path(kwargs["root"])
                if expected_source == baseline_source:
                    records["baseline_stage_roots"].append(stage_root)
                else:
                    records["candidate_stage_roots"].append(stage_root)
                    outer_runtime_root = stage_root.parent
                    records["outer_runtime_roots"].append(outer_runtime_root)
                release_root = Path(app) / str(release_slug)
                release_root.mkdir(mode=0o700)
                (release_root / "RELEASE.json").write_text(
                    json.dumps({
                        "source_git_commit": expected_source,
                        "release_slug": release_slug,
                    }),
                    encoding="ascii",
                )
                readonly_runtime = release_root / "liveqa-runtime"
                readonly_runtime.mkdir(mode=0o700)
                readonly_child = readonly_runtime / "browsers"
                readonly_child.mkdir(mode=0o700)
                runtime_manifest = readonly_child / "runtime-manifest.json"
                runtime_manifest.write_bytes(b"readonly runtime fixture")
                os.chmod(runtime_manifest, 0o444)
                os.chmod(readonly_child, 0o555)
                os.chmod(readonly_runtime, 0o555)

            def run_command(argv: list[str], *, cwd: Path, env: dict[str, str], **_kwargs: object) -> None:
                records["commands"].append((tuple(argv), cwd, dict(env)))
                if "platform_candidate_qa_fixtures.py" in " ".join(argv):
                    action = argv[2]
                    port = 6379 if ":6379/15" in env["PLATFORM_REDIS_URL"] else 6380
                    call: dict[str, object] = {"action": action, "redis_port": port}
                    if "--run-id" in argv:
                        call["run_id"] = argv[argv.index("--run-id") + 1]
                    if "--manifest" in argv:
                        manifest = Path(argv[argv.index("--manifest") + 1])
                        manifest.parent.mkdir(parents=True, exist_ok=True)
                        manifest.write_bytes(b"closed fixture manifest")
                        call["manifest"] = manifest
                    if "--receipt" in argv:
                        fixture_receipt = Path(argv[argv.index("--receipt") + 1])
                        if action == "cleanup":
                            fixture_receipt.write_text(
                                json.dumps({
                                    "redis_identity_digest": acceptance._candidate_redis_identity_digest(
                                        redis_state_by_port[port]
                                    ),
                                }),
                                encoding="ascii",
                            )
                        elif action == "prepare":
                            fixture_receipt.write_bytes(b"fixture setup receipt")
                        call["fixture_receipt"] = fixture_receipt
                    records["fixture_calls"].append(call)
                    records["events"].append(action)
                    if action == fail_at:
                        raise acceptance.CandidateError(
                            "fixture failed", stage_code="public_fixture", reason_code="fixture_setup_failed"
                        )

            def wait_http(url: str, *, timeout: int, **_kwargs: object) -> None:
                records["events"].append((url, timeout))
                if url == fail_at:
                    raise acceptance.CandidateError("readiness timed out", reason_code="service_readiness_failed")

            def stop_group(process: object, **_kwargs: object) -> bool:
                records["events"].append(process)
                return True

            def database_probe(_python: Path, *, cwd: Path, env: dict[str, str]) -> dict[str, Any]:
                records["database_envs"].append((cwd, dict(env)))
                return next(database_states)

            def redis_probe(_python: Path, *, cwd: Path, env: dict[str, str]) -> dict[str, Any]:
                records["redis_envs"].append((cwd, dict(env)))
                port = 6379 if ":6379/15" in env["PLATFORM_REDIS_URL"] else 6380
                state = redis_state_by_port[port]
                records["redis_states"].append(dict(state))
                return state

            worker_env_builder = acceptance._candidate_task_worker_env

            def capture_worker_env(source: dict[str, str], *, redis_port: int) -> dict[str, str]:
                worker_env = worker_env_builder(source, redis_port=redis_port)
                records["worker_envs"].append(dict(worker_env))
                return worker_env

            def source_heads(_python: Path, *, cwd: Path, env: dict[str, str]) -> list[str]:
                del env
                return [candidate_head] if candidate_slug in str(cwd) else [baseline_head]

            def make_certificate(directory: Path) -> Path:
                certificate = directory / "candidate.crt"
                (directory / "candidate.key").write_bytes(b"synthetic private key fixture")
                certificate.write_bytes(b"synthetic certificate fixture")
                return certificate

            def capture_report(_path: Path, **_kwargs: Any) -> tuple[dict[str, Any], str]:
                return (
                    {
                        "public_source_id": "fixture-source",
                        "test_counts": {
                            "total": 10,
                            "passed": 10,
                            "failed": 0,
                            "skipped": 0,
                            "flaky": 0,
                        },
                    },
                    "d" * 64,
                )

            original_write = acceptance._write_private_json

            def capture_write(path: Path, payload: dict[str, Any]) -> None:
                original_write(path, payload)
                records["receipt_writes"].append({
                    "path": path,
                    "kind": payload.get("kind"),
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "payload": payload,
                })

            def direct_subprocess_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                records["ca_cleanup_calls"] += 1
                if fail_second_gateway and records["gateway_addresses"] and len(records["gateway_addresses"]) >= 2:
                    raise PermissionError("private CA cleanup path")
                return subprocess.CompletedProcess(argv, 0)

            def browser_run(*_args: object, state: dict[str, bool], env: dict[str, str], **_kwargs: object) -> None:
                records["events"].append("browser")
                records["browser_runs"].append(state.copy())
                records["browser_envs"].append(dict(env))

            def rmtree(path: Path, *args: object, **kwargs: object) -> None:
                if fail_outer_cleanup and outer_runtime_root is not None and Path(path) == outer_runtime_root:
                    raise PermissionError("private runtime cleanup path")
                checked_modes: list[int] = []
                readonly_file_modes: list[int] = []
                for current, _directories, files in os.walk(path, topdown=True, followlinks=False):
                    current_path = Path(current)
                    if current_path.name in {"liveqa-runtime", "browsers"}:
                        checked_modes.append(os.stat(current_path, follow_symlinks=False).st_mode & 0o7777)
                    for name in files:
                        if name == "runtime-manifest.json":
                            readonly_file_modes.append(
                                os.stat(current_path / name, follow_symlinks=False).st_mode & 0o7777
                            )
                records.setdefault("readonly_workspace_modes_at_rmtree", []).append(checked_modes)
                records.setdefault("readonly_file_modes_at_rmtree", []).append(readonly_file_modes)
                real_rmtree(path, *args, **kwargs)
            setattr(rmtree, "avoids_symlink_attacks", True)

            error: acceptance.CandidateError | None = None
            with ExitStack() as stack:
                stack.enter_context(mock.patch.dict(os.environ, {
                    "RUNNER_TEMP": temporary,
                    "PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID": service_id,
                    acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: "a" * 64,
                    acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: "b" * 64,
                    "PLAYWRIGHT_BROWSERS_PATH": str(browser_cache),
                }))
                if authorize_retained:
                    stack.enter_context(mock.patch.object(acceptance, "_retained_fixture_authorized", return_value=True))
                patch_values = (
                    (acceptance, "_validate_candidate_acceptance_ci_identity", mock.Mock()),
                    (acceptance, "_classify_baseline_candidate_archives", mock.Mock(
                        return_value=("single_direct_child", baseline_head, candidate_head)
                    )),
                    (acceptance, "_candidate_postgres_server_address", mock.Mock(return_value="127.0.0.1")),
                    (acceptance, "_validate_candidate_redis_services", mock.Mock()),
                    (
                        acceptance,
                        "_validate_staged_release_artifact",
                        mock.Mock(side_effect=validate_staged_artifact),
                    ),
                    (acceptance, "_candidate_source_heads", mock.Mock(side_effect=source_heads)),
                    (acceptance, "_candidate_database_state", mock.Mock(side_effect=database_probe)),
                    (acceptance, "_candidate_redis_state", mock.Mock(side_effect=redis_probe)),
                    (acceptance, "_candidate_task_worker_env", capture_worker_env),
                    (acceptance, "_run", mock.Mock(side_effect=run_command)),
                    (
                        acceptance,
                        "_install_candidate_chromium_sandbox",
                        mock.Mock(return_value=browser_cache / "chrome_sandbox"),
                    ),
                    (acceptance, "_host_alias", mock.Mock(return_value=b"original hosts")),
                    (acceptance, "_tls_certificate", mock.Mock(side_effect=make_certificate)),
                    (
                        acceptance,
                        "_install_candidate_ca_in_chromium_nss",
                        mock.Mock(return_value=root / "nssdb"),
                    ),
                    (acceptance, "_wait_http", wait_http),
                    (
                        acceptance,
                        "_start_candidate_task_worker",
                        mock.Mock(return_value=("worker", "candidate-worker")),
                    ),
                    (acceptance, "_wait_candidate_task_worker", mock.Mock()),
                    (acceptance, "_run_browser_tests", mock.Mock(side_effect=browser_run)),
                    (acceptance, "_validate_report", mock.Mock(side_effect=capture_report)),
                    (acceptance, "_terminate_candidate_process_group", stop_group),
                    (acceptance, "_terminate_browser_process_group", mock.Mock(return_value=True)),
                    (acceptance, "_sudo_python", mock.Mock()),
                    (acceptance, "_cleanup_candidate_chromium_sandbox", mock.Mock()),
                    (acceptance, "CandidateGateway", FakeGateway),
                    (acceptance.ssl, "SSLContext", mock.Mock(side_effect=lambda *_a: FakeTls())),
                    (acceptance.subprocess, "Popen", mock.Mock(side_effect=["api", "web"] * 2)),
                    (acceptance.subprocess, "run", mock.Mock(side_effect=direct_subprocess_run)),
                    (acceptance.shutil, "rmtree", rmtree),
                    (acceptance, "_write_private_json", mock.Mock(side_effect=capture_write)),
                )
                for owner, name, replacement in patch_values:
                    stack.enter_context(mock.patch.object(owner, name, replacement))
                try:
                    if target:
                        acceptance.run_acceptance(args)
                    else:
                        acceptance.run_baseline_runtime_compatibility(args)
                except acceptance.CandidateError as exc:
                    error = exc

                proof = json.loads(proof_path.read_bytes()) if proof_path.exists() else None
                proof_raw = proof_path.read_bytes() if proof_path.exists() else None
                if outer_runtime_root is not None:
                    records["outer_runtime_root_exists_after_run"] = outer_runtime_root.exists()
                records["error"] = error
                records["proof"] = proof
                records["proof_raw"] = proof_raw
                records["binding_sha256"] = binding_sha256
                records["baseline_receipt_path"] = receipt_path
                records["baseline_receipt_sha256"] = (
                    hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                    if receipt_path.is_file()
                    else None
                )
                records["proof_path"] = proof_path
            return records

    def _assert_retained_fixture_authorization(self, role: str) -> None:
        baseline = {
            "source_sha": "75f96f00966be913eb0dae949021d099e9050e87",
            "release_slug": "gha-53270184348-1-75f96f00966b",
            "artifact_sha256": "0404334be61590b4f77bcd2f145d150b42163fe66b803bd4b5039211fa4fd5d2",
            "release_json_sha256": "66a0ddfcc7ec461a517be14440d79d18b5325483316d683f2b2b06730b03b2bc",
            "outer_artifact_id": "18455270160",
            "outer_artifact_digest": "sha256:2cba4592e4a85ede6fa26688a9a91688d68e0bb1a3ae1cd60191a00b99e75959",
            "run_id": "53270184348",
            "run_attempt": "1",
        }
        candidate = {
            "source_sha": "f" * 40, "release_slug": "gha-60000000000-1-ffffffffffff",
            "artifact_sha256": "b" * 64, "release_json_sha256": "c" * 64,
            "outer_artifact_id": "29000000000", "outer_artifact_digest": "sha256:" + "d" * 64,
            "run_id": "60000000000", "run_attempt": "1",
        }
        origin = candidate if role == "target" else baseline
        args = Namespace(
            role=role, workflow_mode="deploy", github_run_id=candidate["run_id"], github_run_attempt="1",
            release_slug=origin["release_slug"], archive_sha256=origin["artifact_sha256"],
            expected_source_sha=origin["source_sha"], outer_artifact_id=origin["outer_artifact_id"],
            outer_artifact_digest=origin["outer_artifact_digest"],
        )

        def origins_env(previous, current):
            origins = {"schema_version": 1, "candidate": current, "baseline": previous}
            text = json.dumps(origins, sort_keys=True, separators=(",", ":"))
            return {
                "ARCHIVE_ORIGINS": text,
                "EXPECTED_ARCHIVE_ORIGINS_SHA256": hashlib.sha256((text + "\n").encode()).hexdigest(),
            }

        env = {
            **origins_env(baseline, candidate), "WORKFLOW_MODE": "deploy",
            "GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "StrayForest/old_sparky",
            "GITHUB_WORKFLOW": "Platform production deploy", "GITHUB_JOB": f"{role}-candidate-acceptance",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "TARGET_FIRST_PARENT_SHA": "43a80b0511078639d18a9fa8aedf1fe5f2dffd0e",
            "GITHUB_REF": "refs/heads/dev", "GITHUB_ACTOR": "github-actions[bot]",
            "GITHUB_SHA": candidate["source_sha"], "TARGET_SHA": candidate["source_sha"],
            "GITHUB_RUN_ID": candidate["run_id"], "GITHUB_RUN_ATTEMPT": "1",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(acceptance._retained_fixture_authorized(args))
            for key, wrong in (
                ("GITHUB_RUN_ID", "1"), ("GITHUB_RUN_ATTEMPT", "2"), ("GITHUB_JOB", "deploy"),
                ("GITHUB_JOB", "baseline-candidate-acceptance" if role == "target" else "target-candidate-acceptance"),
                ("GITHUB_EVENT_NAME", "push"), ("TARGET_FIRST_PARENT_SHA", ""),
                ("TARGET_FIRST_PARENT_SHA", "e5d3ae282db8038e60f32f97741508d0f487337f"),
                ("TARGET_FIRST_PARENT_SHA", baseline["source_sha"]),
                ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/other"),
                ("GITHUB_ACTOR", "other"), ("GITHUB_SHA", baseline["source_sha"]),
                ("TARGET_SHA", baseline["source_sha"]), ("WORKFLOW_MODE", "recovery-deploy"),
                ("ARCHIVE_ORIGINS", ""), ("EXPECTED_ARCHIVE_ORIGINS_SHA256", "9" * 64),
            ):
                with self.subTest(environment=key), mock.patch.dict(os.environ, {key: wrong}):
                    self.assertFalse(acceptance._retained_fixture_authorized(args))
            for key, wrong in (
                ("workflow_mode", "baseline-reconcile"), ("release_slug", "gha-100-1-aaaaaaaaaaaa"),
                ("expected_source_sha", "a" * 40), ("archive_sha256", "0" * 64),
                ("outer_artifact_id", "1"), ("outer_artifact_digest", "sha256:" + "8" * 64),
            ):
                with self.subTest(argument=key), mock.patch.object(args, key, wrong):
                    self.assertFalse(acceptance._retained_fixture_authorized(args))
            # Recompute the sealer digest so each altered identity must fail independently.
            for key, wrong in (
                ("source_sha", baseline["source_sha"][:12] + "1" * 28),
                ("artifact_sha256", "5" * 64), ("release_json_sha256", "8" * 64),
                ("outer_artifact_id", "9"), ("outer_artifact_digest", "sha256:" + "3" * 64),
                ("run_id", "53174942996"), ("run_attempt", "2"), ("extra", "ignored"),
            ):
                changed = origins_env({**baseline, key: wrong}, candidate)
                with self.subTest(baseline=key), mock.patch.dict(os.environ, changed):
                    self.assertFalse(acceptance._retained_fixture_authorized(args))
            # A matching job and sealed archive still cannot reuse the failed deployment.
            failed = dict(candidate, run_id="53274755443", release_slug="gha-53274755443-1-ffffffffffff")
            with mock.patch.dict(os.environ, {**origins_env(baseline, failed), "GITHUB_RUN_ID": failed["run_id"]}), \
                    mock.patch.object(args, "github_run_id", failed["run_id"]), \
                    mock.patch.object(args, "release_slug", failed["release_slug"] if role == "target" else args.release_slug):
                self.assertFalse(acceptance._retained_fixture_authorized(args))
            other = dict(candidate, run_attempt="2", release_slug="gha-60000000000-2-ffffffffffff")
            with mock.patch.dict(os.environ, origins_env(baseline, other)):
                self.assertFalse(acceptance._retained_fixture_authorized(args))
            # Even a correctly sealed rerun of the successor cannot reuse the exception.
            with mock.patch.dict(os.environ, {**origins_env(baseline, other), "GITHUB_RUN_ATTEMPT": "2"}), \
                    mock.patch.object(args, "github_run_attempt", "2"), \
                    mock.patch.object(args, "release_slug", other["release_slug"] if role == "target" else args.release_slug):
                self.assertFalse(acceptance._retained_fixture_authorized(args))

    def test_double_acceptance_reuses_bound_e_inputs_and_never_replays_e_migration(self) -> None:
        api = "http://127.0.0.1:8010/api/v1/health/ready"
        home = "http://127.0.0.1:3000/"
        ready = [(api, 90), (f"{acceptance.ORIGIN}/_candidate/identity", 15), "fetch-public", "prepare"]
        probes = [*ready, (home, 90), "browser"]
        cleanup = ["worker", "web", "api", "cleanup"]
        # Both the target and each baseline pass must seed before the first SSR read.
        with self.subTest(role="target"):
            target = self._run_acceptance_mock(target=True)
            self.assertIsNone(target["error"])
            self.assertEqual(target["events"][:len(probes)], probes)
        owner_key = "PLATFORM_CANDIDATE_75F9_OWNER"
        for role in ("target", "baseline"):
            with self.subTest(maintenance_role=role):
                self._assert_retained_fixture_authorization(role)
                authorized = self._run_acceptance_mock(target=role == "target", authorize_retained=True)
                self.assertIsNone(authorized["error"])
                for argv, _, env in authorized["commands"]:
                    self.assertNotIn("PLATFORM_CANDIDATE_E5D3_OWNER", env)
                    if "fetch-public" in argv:
                        self.assertEqual(env[owner_key], "53270184348.1.75f96f00966be913eb0dae949021d099e9050e87")
                    else:
                        self.assertNotIn(owner_key, env)
                for env in authorized["browser_envs"] + authorized["worker_envs"]:
                    self.assertNotIn(owner_key, env)
        self.assertTrue(all(owner_key not in env for _, _, env in target["commands"]))
        for fail_at, stage, reason, events in (
            (api, "candidate_services", "service_readiness_failed", [(api, 90), "web", "api"]),
            ("fetch-public", "public_fixture", "fixture_setup_failed", [*ready[:-1], "worker", "web", "api"]),
            ("prepare", "public_fixture", "fixture_setup_failed", [*ready, *cleanup]),
            (home, "candidate_services", "service_readiness_failed", [*ready, (home, 90), *cleanup]),
        ):
            with self.subTest(fail_at=fail_at):
                scenario = self._run_acceptance_mock(target=True, fail_at=fail_at)
                error = scenario["error"]
                self.assertIsInstance(error, acceptance.CandidateError)
                self.assertEqual((error.stage_code, error.reason_code), (stage, reason))
                self.assertFalse(error.cleanup_failed)
                self.assertEqual(scenario["events"], events)
                self.assertEqual(scenario["receipt_writes"], [])

        scenario = self._run_acceptance_mock()

        error = scenario["error"]
        self.assertIsNone(
            error,
            "double acceptance unexpectedly failed: "
            f"stage={getattr(error, 'stage_code', 'untyped')} "
            f"reason={getattr(error, 'reason_code', 'untyped')}",
        )
        proof = scenario["proof"]
        self.assertIsInstance(proof, dict)
        self.assertEqual(set(proof), acceptance.candidate_baseline.RUNTIME_PROOF_KEYS)
        self.assertEqual(scenario["proof_raw"], acceptance._canonical_json_bytes(proof))
        self.assertEqual(proof["kind"], "platform-candidate-baseline-runtime-compatibility")
        self.assertEqual(proof["status"], "passed")
        self.assertEqual(proof["journeys"], acceptance.REQUIRED_JOURNEYS)
        self.assertEqual(proof["pre_migration_head"], "20261115_0056")
        self.assertEqual(proof["post_migration_head"], "20261220_0057")
        self.assertEqual(proof["baseline_head"], "20261115_0056")
        self.assertEqual(proof["candidate_head"], "20261220_0057")
        self.assertEqual(proof["database_binding_sha256"], scenario["binding_sha256"])
        self.assertEqual(proof["database_oid"], 54321)
        self.assertEqual(
            proof["baseline_acceptance_receipt_sha256"],
            scenario["baseline_receipt_sha256"],
        )
        self.assertEqual(
            proof["test_counts"],
            {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
        )
        for field in (
            "baseline_acceptance_receipt_sha256",
            "candidate_migration_receipt_sha256",
            "post_migration_acceptance_receipt_sha256",
            "journey_report_sha256",
            "cleanup_receipt_sha256",
        ):
            self.assertRegex(proof[field], r"^[0-9a-f]{64}$")

        commands = scenario["commands"]
        migrations = [item for item in commands if "-m" in item[0] and "alembic" in item[0]]
        self.assertEqual(len(migrations), 2)
        self.assertEqual(migrations[0][1].name, "gha-100-1-eeeeeeeeeeee")
        self.assertEqual(migrations[1][1].name, "gha-200-1-ffffffffffff")
        self.assertEqual(
            {item[2]["PLATFORM_DATABASE_URL"] for item in migrations},
            {item[1]["PLATFORM_DATABASE_URL"] for item in scenario["database_envs"]},
        )
        self.assertTrue(all(item[2]["PLATFORM_DB_SCHEMA"] == "platform" for item in migrations))
        wheel_installs = [
            item for item in commands if "install" in item[0] and "--requirement" in item[0]
        ]
        self.assertEqual(len(wheel_installs), 3)
        self.assertEqual(
            [item[1].name for item in wheel_installs],
            [
                "gha-200-1-ffffffffffff",
                "gha-100-1-eeeeeeeeeeee",
                "gha-100-1-eeeeeeeeeeee",
            ],
        )
        self.assertTrue(all(
            Path(item[0][item[0].index("--requirement") + 1]).name == "requirements-platform.freeze.txt"
            for item in wheel_installs
        ))
        self.assertEqual(len(scenario["database_envs"]), 6)
        self.assertEqual(len(scenario["redis_envs"]), 2)
        self.assertEqual(
            [env["PLATFORM_REDIS_URL"] for _cwd, env in scenario["redis_envs"]],
            ["redis://127.0.0.1:6379/15", "redis://127.0.0.1:6380/15"],
        )
        self.assertEqual(
            [env["PLATFORM_CELERY_BROKER_URL"] for _cwd, env in scenario["redis_envs"]],
            ["redis://127.0.0.1:6379/14", "redis://127.0.0.1:6380/14"],
        )
        self.assertEqual(
            [env["PLATFORM_CELERY_RESULT_BACKEND"] for _cwd, env in scenario["redis_envs"]],
            ["redis://127.0.0.1:6379/13", "redis://127.0.0.1:6380/13"],
        )
        self.assertEqual(len(scenario["redis_states"]), 2)
        self.assertNotEqual(
            scenario["redis_states"][0]["run_id"],
            scenario["redis_states"][1]["run_id"],
        )
        database_envs = scenario["database_envs"]
        self.assertEqual(database_envs[0][0].name, "gha-100-1-eeeeeeeeeeee")
        self.assertEqual(database_envs[1][0].name, "gha-100-1-eeeeeeeeeeee")
        self.assertEqual(database_envs[2][0].name, "gha-200-1-ffffffffffff")
        self.assertEqual(database_envs[3][0].name, "gha-200-1-ffffffffffff")
        self.assertEqual(database_envs[4][0].name, "gha-100-1-eeeeeeeeeeee")
        self.assertEqual(database_envs[5][0].name, "gha-100-1-eeeeeeeeeeee")

        baseline_stage_roots = scenario["baseline_stage_roots"]
        self.assertEqual(len(baseline_stage_roots), 2)
        self.assertNotEqual(baseline_stage_roots[0], baseline_stage_roots[1])
        acceptance_receipts = [
            receipt
            for receipt in scenario["receipt_writes"]
            if receipt["kind"] == "platform-candidate-acceptance"
        ]
        self.assertEqual(len(acceptance_receipts), 2)
        self.assertEqual(acceptance_receipts[0]["path"], scenario["baseline_receipt_path"])
        self.assertNotEqual(acceptance_receipts[0]["path"], acceptance_receipts[1]["path"])
        self.assertEqual(acceptance_receipts[0]["payload"]["schema_version"], 2)
        self.assertEqual(acceptance_receipts[0]["payload"]["database_oid"], 54321)
        self.assertEqual(
            acceptance_receipts[0]["payload"]["database_binding_sha256"],
            scenario["binding_sha256"],
        )
        self.assertEqual(
            proof["post_migration_acceptance_receipt_sha256"],
            acceptance_receipts[1]["sha256"],
        )
        expected_migration_receipt = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-schema-migration",
            "status": "passed",
            "workflow_run_id": "123456",
            "workflow_run_attempt": "2",
            "job_id": "baseline-candidate-acceptance",
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": 54321,
            "postgres_service_id_sha256": acceptance._database_binding_context(
                Namespace(github_run_id="123456", github_run_attempt="2"),
                "9" * 64,
            )["postgres_service_id_sha256"],
            "database_binding_sha256": scenario["binding_sha256"],
            "candidate_source_sha": "f" * 40,
            "candidate_archive_sha256": hashlib.sha256(
                b"bounded candidate archive fixture"
            ).hexdigest(),
            "pre_migration_head": "20261115_0056",
            "post_migration_head": "20261220_0057",
        }
        self.assertEqual(
            proof["candidate_migration_receipt_sha256"],
            acceptance._canonical_json_sha256(expected_migration_receipt),
        )

        browser_envs = scenario["browser_envs"]
        self.assertEqual(len(browser_envs), 2)
        shared_browser_keys = (
            "PLATFORM_CANDIDATE_ORIGIN",
            "PLATFORM_API_PORT",
            "PLATFORM_WEB_PORT",
            "PLATFORM_DATABASE_URL",
            "PLATFORM_DB_SCHEMA",
        )
        for key in shared_browser_keys:
            self.assertEqual(browser_envs[0][key], browser_envs[1][key])
        self.assertEqual(
            [env["PLATFORM_REDIS_URL"] for env in browser_envs],
            ["redis://127.0.0.1:6379/15", "redis://127.0.0.1:6380/15"],
        )
        self.assertEqual(len(scenario["worker_envs"]), 2)
        self.assertEqual(
            [env["PLATFORM_REDIS_URL"] for env in scenario["worker_envs"]],
            ["redis://127.0.0.1:6379/15", "redis://127.0.0.1:6380/15"],
        )
        self.assertEqual(
            [env["PLATFORM_CELERY_BROKER_URL"] for env in scenario["worker_envs"]],
            ["redis://127.0.0.1:6379/14", "redis://127.0.0.1:6380/14"],
        )
        self.assertEqual(
            [env["PLATFORM_CELERY_RESULT_BACKEND"] for env in scenario["worker_envs"]],
            ["redis://127.0.0.1:6379/13", "redis://127.0.0.1:6380/13"],
        )
        self.assertEqual(scenario["gateway_addresses"], [("127.0.0.1", 8443)] * 2)
        self.assertEqual(
            [step for step in scenario["events"] if isinstance(step, tuple) or step in probes],
            probes * 2,
        )

        fixture_calls = scenario["fixture_calls"]
        public_fetches = [call for call in fixture_calls if call["action"] == "fetch-public"]
        self.assertEqual(len(public_fetches), 2)
        self.assertEqual([call["redis_port"] for call in public_fetches], [6379, 6380])
        self.assertEqual(public_fetches[0]["run_id"], public_fetches[1]["run_id"])
        self.assertNotEqual(public_fetches[0]["manifest"], public_fetches[1]["manifest"])
        prepared_fixture_receipts = [
            call["fixture_receipt"] for call in fixture_calls if call["action"] == "prepare"
        ]
        self.assertEqual(len(prepared_fixture_receipts), 2)
        self.assertNotEqual(prepared_fixture_receipts[0], prepared_fixture_receipts[1])
        self.assertEqual(len(scenario["browser_runs"]), 2)
        self.assertEqual(len(scenario["readonly_workspace_modes_at_rmtree"]), 3)
        self.assertTrue(
            all(all(mode == 0o755 for mode in modes) for modes in scenario["readonly_workspace_modes_at_rmtree"])
        )
        self.assertTrue(
            all(modes == [0o444] for modes in scenario["readonly_file_modes_at_rmtree"])
        )
        self.assertFalse(scenario["outer_runtime_root_exists_after_run"])

    def test_double_acceptance_preserves_gateway_failure_when_both_cleanups_fail(self) -> None:
        scenario = self._run_acceptance_mock(
            fail_second_gateway=True,
            fail_outer_cleanup=True,
        )

        error = scenario["error"]
        self.assertIsInstance(error, acceptance.CandidateError)
        self.assertEqual(error.stage_code, "candidate_gateway")
        self.assertEqual(error.reason_code, "gateway_setup_failed")
        self.assertTrue(error.cleanup_failed)
        diagnostic = acceptance._safe_candidate_error_line(error)
        self.assertEqual(
            diagnostic,
            "candidate-acceptance: failed stage=candidate_gateway "
            "reason=gateway_setup_failed cleanup=cleanup_failed "
            "cleanup_component=ca cleanup_outcome=cleanup_failed",
        )
        self.assertNotIn("private fixed-port conflict detail", diagnostic)
        self.assertNotIn("private CA cleanup path", diagnostic)
        self.assertNotIn("private runtime cleanup path", diagnostic)
        self.assertEqual(len(scenario["browser_runs"]), 1)

    def test_runtime_rejects_reused_redis_server_id_before_e_or_migration(self) -> None:
        scenario = self._run_acceptance_mock(identical_redis_run_id=True)

        error = scenario["error"]
        self.assertIsInstance(error, acceptance.CandidateError)
        self.assertEqual(error.stage_code, "candidate_services")
        self.assertEqual(error.reason_code, "redis_identity_invalid")
        self.assertEqual(scenario["browser_runs"], [])
        self.assertEqual(scenario["fixture_calls"], [])
        migrations = [
            item for item in scenario["commands"]
            if "-m" in item[0] and "alembic" in item[0]
        ]
        self.assertEqual(migrations, [])

    def test_unexpected_error_class_is_closed_and_contains_no_exception_detail(self) -> None:
        cases = (
            (OSError("private path detail"), "os_error"),
            (subprocess.CalledProcessError(1, ["private-command-path"]), "subprocess_error"),
            (json.JSONDecodeError("private json detail", "secret payload", 0), "json_error"),
            (RuntimeError("private runtime detail"), "other_error"),
        )
        for error, error_class in cases:
            with self.subTest(error_class=error_class):
                line = acceptance._safe_candidate_error_line(error)
                self.assertEqual(
                    line,
                    "candidate-acceptance: failed stage=candidate_acceptance "
                    f"reason=unexpected_error error_class={error_class}",
                )
                self.assertNotIn("private", line)
                self.assertNotIn("secret payload", line)

        unexpected_cleanup_error = RuntimeError("private runtime detail")
        acceptance._mark_candidate_cleanup_failure(
            unexpected_cleanup_error, "workspace", "remove_failed",
        )
        self.assertEqual(
            acceptance._safe_candidate_error_line(unexpected_cleanup_error),
            "candidate-acceptance: failed stage=candidate_acceptance "
            "reason=unexpected_error error_class=other_error cleanup=cleanup_failed "
            "cleanup_component=workspace cleanup_outcome=remove_failed",
        )
        invalid_cleanup_error = RuntimeError("private cleanup detail")
        acceptance._mark_candidate_cleanup_failure(
            invalid_cleanup_error, "private-path", "private-detail",
        )
        self.assertEqual(
            acceptance._safe_candidate_error_line(invalid_cleanup_error),
            "candidate-acceptance: failed stage=candidate_acceptance "
            "reason=unexpected_error error_class=other_error cleanup=cleanup_failed",
        )

    def test_same_head_keeps_the_existing_single_pass_acceptance_path(self) -> None:
        args = Namespace(role="baseline")
        with (
            mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
            mock.patch.object(
                acceptance,
                "_classify_baseline_candidate_archives",
                return_value=("same_head", "20261115_0056", "20261115_0056"),
            ),
            mock.patch.object(acceptance, "run_acceptance") as run_acceptance,
        ):
            acceptance.run_baseline_runtime_compatibility(args)
        run_acceptance.assert_called_once_with(args)

    def test_unsupported_revision_delta_fails_before_acceptance_or_migration(self) -> None:
        args = Namespace(role="baseline")
        failure = acceptance.CandidateError(
            "unsupported change",
            stage_code="database_migration",
            reason_code="migration_head_mismatch",
        )
        with (
            mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
            mock.patch.object(
                acceptance,
                "_classify_baseline_candidate_archives",
                side_effect=failure,
            ),
            mock.patch.object(acceptance, "run_acceptance") as run_acceptance,
            self.assertRaises(acceptance.CandidateError),
        ):
            acceptance.run_baseline_runtime_compatibility(args)
        run_acceptance.assert_not_called()

    def test_direct_child_migrates_with_p_then_replays_e_without_migration(self) -> None:
        with tempfile.TemporaryDirectory(prefix="candidate-runtime-proof-") as temporary:
            root = Path(temporary)
            output_root = root / "outputs"
            output_root.mkdir(mode=0o700)
            baseline_receipt_path = output_root / "gate-receipt.json"
            proof_path = output_root / "runtime-proof.json"
            args = Namespace(
                role="baseline",
                receipt_output=baseline_receipt_path,
                runtime_proof_output=proof_path,
                github_run_id="123456",
                github_run_attempt="2",
                expected_source_sha="e" * 40,
                archive_sha256="b" * 64,
                release_slug="gha-100-1-eeeeeeeeeeee",
                outer_artifact_id="101",
                outer_artifact_digest="sha256:" + "c" * 64,
                compatibility_candidate_archive=root / "candidate.tar.gz",
                compatibility_candidate_archive_sha256="d" * 64,
                compatibility_candidate_source_sha="f" * 40,
                compatibility_candidate_release_slug="gha-200-1-ffffffffffff",
                compatibility_candidate_outer_artifact_id="201",
                compatibility_candidate_outer_artifact_digest="sha256:" + "a" * 64,
            )
            service_id = "9" * 64
            binding_context = acceptance._database_binding_context(args, service_id)
            binding_sha256 = acceptance.candidate_baseline.compute_database_binding_sha256(
                **binding_context,
                database_oid=54321,
            )
            baseline_redis_state = {
                "run_id": "1" * 40,
                "version": "7.2.0",
                "db": 15,
                "key_count": 0,
            }
            post_migration_redis_state = {
                "run_id": "2" * 40,
                "version": "7.2.0",
                "db": 15,
                "key_count": 0,
            }
            pre_state = {
                "database_name": "platformdb_test",
                "database_schema": "platform",
                "database_oid": 54321,
                "version_rows": ["20261115_0056"],
            }
            post_state = {**pre_state, "version_rows": ["20261220_0057"]}
            first_result = {
                "receipt": {"test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}},
                "source_head": "20261115_0056",
                "database_oid": 54321,
                "database_binding_sha256": binding_sha256,
                "journey_report_sha256": "1" * 64,
                "cleanup_receipt_sha256": "2" * 64,
                "redis_identity_digest": acceptance._candidate_redis_identity_digest(baseline_redis_state),
            }
            second_result = {
                "receipt": {"test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}},
                "source_head": None,
                "database_oid": 54321,
                "database_binding_sha256": binding_sha256,
                "journey_report_sha256": "3" * 64,
                "cleanup_receipt_sha256": "4" * 64,
                "redis_identity_digest": acceptance._candidate_redis_identity_digest(post_migration_redis_state),
            }

            def acceptance_side_effect(_args: Namespace, **kwargs: object) -> dict[str, object]:
                if kwargs.get("migration_mode") == "preserve":
                    receipt_path = kwargs["receipt_output_override"]
                    assert isinstance(receipt_path, Path)
                    receipt_path.write_bytes(b'{"status":"passed"}\n')
                    return second_result
                baseline_receipt_path.write_bytes(b'{"schema_version":2,"status":"passed"}\n')
                return first_result

            with (
                mock.patch.dict(os.environ, {
                    "RUNNER_TEMP": temporary,
                    "PLATFORM_CANDIDATE_POSTGRES_SERVICE_ID": service_id,
                    acceptance._CANDIDATE_REDIS_BASELINE_SERVICE_ID_ENV: "a" * 64,
                    acceptance._CANDIDATE_REDIS_POST_MIGRATION_SERVICE_ID_ENV: "b" * 64,
                }),
                mock.patch.object(acceptance, "_validate_candidate_acceptance_ci_identity"),
                mock.patch.object(
                    acceptance,
                    "_classify_baseline_candidate_archives",
                    return_value=("single_direct_child", "20261115_0056", "20261220_0057"),
                ),
                mock.patch.object(acceptance, "_candidate_postgres_server_address", return_value="172.20.0.2"),
                mock.patch.object(acceptance, "_validate_candidate_redis_services"),
                mock.patch.object(
                    acceptance,
                    "_stage_compatibility_candidate",
                    return_value=(root / "candidate", root / "candidate/venv", ["20261220_0057"]),
                ),
                mock.patch.object(acceptance, "_candidate_database_state", side_effect=[pre_state, post_state]),
                mock.patch.object(
                    acceptance,
                    "_candidate_redis_state",
                    side_effect=[baseline_redis_state, post_migration_redis_state],
                ),
                mock.patch.object(acceptance, "_run") as run_command,
                mock.patch.object(acceptance, "run_acceptance", side_effect=acceptance_side_effect) as run_gate,
            ):
                acceptance.run_baseline_runtime_compatibility(args)

            self.assertEqual(run_command.call_count, 1)
            migration_command = run_command.call_args.args[0]
            self.assertEqual(
                migration_command[-5:],
                [str(root / "candidate/venv/bin/python"), "-m", "alembic", "upgrade", "head"],
            )
            self.assertEqual(run_gate.call_count, 2)
            self.assertEqual(run_gate.call_args_list[0].kwargs["redis_port"], 6379)
            self.assertEqual(run_gate.call_args_list[1].kwargs["redis_port"], 6380)
            self.assertEqual(run_gate.call_args_list[1].kwargs["migration_mode"], "preserve")
            self.assertEqual(run_gate.call_args_list[1].kwargs["expected_schema_head"], "20261220_0057")
            proof = json.loads(proof_path.read_bytes())
            self.assertEqual(proof["baseline_head"], "20261115_0056")
            self.assertEqual(proof["pre_migration_head"], "20261115_0056")
            self.assertEqual(proof["candidate_head"], "20261220_0057")
            self.assertEqual(proof["post_migration_head"], "20261220_0057")
            self.assertEqual(proof["database_binding_sha256"], binding_sha256)
            self.assertEqual(proof["test_counts"], {"total": 10, "passed": 10, "failed": 0, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
