from __future__ import annotations

import hashlib
import json
import io
import asyncio
import importlib
import os
import re
import runpy
import selectors
import signal
import shutil
import stat
import subprocess
import sys
import time
import unittest
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from tools.platform_test_catalog import (
    BACKEND_CONTOURS,
    BACKEND_PRIVILEGED_SHARDS,
    CONTOUR_METADATA,
    CONTOUR_TIMEOUT_SECONDS,
    EXPECTED_SNAPSHOT,
    INTENTIONAL_SKIP_IDS,
    TEST_ENVIRONMENT_REQUIREMENTS,
    TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS,
    TestCase as CatalogTestCase,
    VERIFICATION_CONTOUR,
    cases_for_contour,
    cases_for_backend_privileged_shard,
    discover_test_cases,
    test_id_digest,
    test_environment_requirement_issues,
    test_executable_requirement_issues,
    test_execution_requirement_issues,
)
from tools.platform_load import (
    LoadProfileError,
    get_profile,
    load_profiles,
    profile_digest,
    run_profile_worker,
    validate_profile,
)
from tools.platform_migration_support import (
    MIGRATION_DIAGNOSTIC_ENV,
    _MIGRATION_DIAGNOSTIC_MAX_BYTES,
    MIGRATION_SUBPROCESS_TIMEOUT_SECONDS,
    MigrationCommandError,
    MigrationCommandTimeout,
    record_migration_progress,
    run_migration_subprocess,
    validate_disposable_migration_target,
)
from tools.platform_verify import (
    CI_GATE_IDS,
    DETERMINISTIC_GATE_IDS,
    GATES_BY_ID,
    RELEASE_RUNTIME_TEST_IDS,
    VerificationError,
    _PILLOW_REVIEWED_SOURCES,
    _check_dependency_audit,
    _check_pillow_scope,
    _cleanup_timed_out_backend_privileged_resources,
    _create_private_migration_diagnostic,
    _privileged_runner_python,
    _preflight_backend_test_environment,
    _run,
    _validated_privileged_environment,
    _verification_contract_commands,
    dispatch,
    impact_plan,
    dispatch_ci,
    registry_payload,
)
from tools.platform_test_runner import (
    ContourTimeout,
    TimingRunner,
    TestTiming,
    TestResourceConfigurationError,
    _clear_integration_auth_rate_limit_keys,
    _summary,
    _integration_preflight_error,
    _require_integration_resources_ready,
    _require_redis_db15_ready,
    _production_host_marker_issues,
    _teardown_privileged_redis_resource,
    _write_progress_json,
    main as test_runner_main,
    _preflight_execution_environment,
    _select_cases,
    validate_test_resource_configuration,
    verify_backend_components,
)
from tools.platform_verification_lock import (
    LOCK_FILE_MODE,
    LOCK_PATH,
    VerificationLockError,
    default_lock_path,
    provision_verification_lock,
    verification_resource_lock,
)

from tools.platform_verify_contract import (
    ALLOWED_ACTION_OWNERS,
    MAX_WORKFLOW_YAML_BYTES,
    WEB_IMAGE_INVENTORY_CONFIG,
    WEB_IMAGE_INVENTORY_SPEC,
    WEB_HERMETIC_RUNNER,
    WEB_PACKAGE,
    PRODUCTION_WORKFLOW,
    SECURITY_WORKFLOW,
    _workflow_job_block,
    _production_secret_scope_issues,
    _backend_workflow_issues,
    actionlint_workflow_issues,
    action_pin_issues,
    collect_issues,
    _ci_dependency_issues,
    early_change_order_workflow_issues,
    expired_e_fallback_consumer_issues,
    extract_gate_invocations,
    host_tools_pin_verification_issues,
    release_runtime_workflow_issues,
    security_status_permission_issues,
    source_bound_backup_dispatch_issues,
    workflow_level_permission_issues,
    workflow_yaml_size_issues,
)
from tools.platform_ci_classifier import classify as classify_ci_route

EXPECTED_LOCAL_CI_EXECUTION_ORDER = (
    "docs",
    "python-quality",
    "security",
    "verification-contract",
    "migration",
    "backend",
    "web-quality",
    "web-hermetic",
)


def _trusted_runuser() -> str:
    candidates = (
        shutil.which("runuser"),
        "/usr/sbin/runuser",
        "/usr/bin/runuser",
        "/sbin/runuser",
    )
    for candidate in candidates:
        if not candidate or not Path(candidate).is_absolute():
            continue
        path = Path(candidate)
        try:
            info = path.lstat()
        except OSError:
            continue
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and info.st_gid == 0
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) & 0o022 == 0
            and os.access(path, os.X_OK)
        ):
            return str(path)
    raise AssertionError("trusted runuser binary is required for privileged contour tests")


def _write_backend_component_fixture(root: Path) -> None:
    """Write complete synthetic component evidence for aggregate tamper tests."""

    all_cases = discover_test_cases()
    components = tuple(
        (contour, shard)
        for contour in BACKEND_CONTOURS
        for shard in (
            BACKEND_PRIVILEGED_SHARDS if contour == "backend-privileged" else (None,)
        )
    )
    for contour, shard in components:
        cases = sorted(
            cases_for_backend_privileged_shard(shard, all_cases)
            if shard is not None
            else cases_for_contour(contour, all_cases),
            key=lambda case: case.test_id,
        )
        expected_ids = [case.test_id for case in cases]
        component_key = f"{contour}:{shard}" if shard is not None else contour
        component_root = root / component_key.replace(":", "-")
        component_root.mkdir(parents=True, exist_ok=True)
        (component_root / "manifest.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "contour": contour,
                    **({"shard": shard} if shard is not None else {}),
                    "aggregate": False,
                    "serial": bool(CONTOUR_METADATA[contour]["serial_resources"]),
                    "tests": [
                        {
                            "id": case.test_id,
                            "module": case.module,
                            "class": case.class_name,
                            "method": case.method_name,
                            "line": case.line,
                            "async": case.is_async,
                            "owner": case.contour,
                        }
                        for case in cases
                    ],
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        (component_root / "summary.json").write_text(
            json.dumps(
                {
                    "schema": 1,
                    "contour": contour,
                    **({"shard": shard} if shard is not None else {}),
                    "status": "passed",
                    "tests_selected": len(expected_ids),
                    "tests_run": len(expected_ids),
                    "failures": 0,
                    "errors": 0,
                    "expected_failures": 0,
                    "unexpected_successes": 0,
                    "skipped": [],
                    "skipped_count": 0,
                    "skip_reasons": {},
                    "expected_ids": expected_ids,
                    "executed_ids": expected_ids,
                    "missing_ids": [],
                    "duplicate_ids": [],
                    "unexpected_ids": [],
                    "unexpected_skips": [],
                    "execution_complete": True,
                    "elapsed_ms": float(len(expected_ids)),
                    "timeout_seconds": CONTOUR_TIMEOUT_SECONDS[contour],
                    "test_id_digest": test_id_digest(expected_ids),
                    "timings": [
                        {
                            "test_id": test_id,
                            "duration_ms": 1.0,
                            "outcome": "passed",
                        }
                        for test_id in expected_ids
                    ],
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )


_LOCK_HOLDER_TIMEOUT, _LOCK_HOLDER_DIAGNOSTIC_BYTES = 2.0, 4096
@contextmanager
def _lock_holder(command: list[str], *, cwd: Path, env: dict[str, str] | None = None):
    process = selector = None
    diagnostics = {"stdout": bytearray(), "stderr": bytearray()}
    pending = bytearray()
    state = SimpleNamespace(ready_line=None)
    def read_ready() -> None:
        for key, _ in selector.select(0):
            stream = key.fileobj
            name = str(key.data)
            try:
                chunk = os.read(stream.fileno(), 4096)
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                selector.unregister(stream)
                continue
            buffer = diagnostics[name]
            buffer.extend(chunk[: max(0, _LOCK_HOLDER_DIAGNOSTIC_BYTES - len(buffer))])
            if name != "stdout" or state.ready_line is not None:
                continue
            pending.extend(chunk)
            while b"\n" in pending and state.ready_line is None:
                line, _, remainder = pending.partition(b"\n")
                pending[:] = remainder
                line = line.rstrip(b"\r")
                if line == b"ready" or line.startswith(b"ready:"):
                    state.ready_line = line
            if len(pending) > _LOCK_HOLDER_DIAGNOSTIC_BYTES:
                pending[:] = pending[-_LOCK_HOLDER_DIAGNOSTIC_BYTES:]
    def cleanup() -> None:
        if process is None:
            return
        try:
            try:
                process.stdin.write(b"release\n")
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError, AttributeError):
                pass
            finally:
                process.stdin.close()
            try:
                process.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=0.15)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
            if process.returncode != 0:
                raise RuntimeError(f"lock-holder exited {process.returncode}")
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        finally:
            if selector is not None:
                selector.close()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            start_new_session=True,
        )
        selector = selectors.DefaultSelector()
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, name)
        deadline = time.monotonic() + _LOCK_HOLDER_TIMEOUT
        while state.ready_line is None and time.monotonic() < deadline:
            read_ready()
            if process.poll() is not None:
                break
            remaining = deadline - time.monotonic()
            selector.select(max(0, min(0.05, remaining)))
        read_ready()
        if state.ready_line is None:
            raise RuntimeError(
                f"lock-holder did not publish ready: stderr={bytes(diagnostics['stderr'])!r}"
            )
        yield state
    except BaseException as exc:
        try:
            cleanup()
        except BaseException as cleanup_error:
            exc.add_note(f"lock-holder cleanup failed: {cleanup_error}")
        raise
    else:
        cleanup()


class PlatformVerificationContractTests(unittest.TestCase):
    def test_pillow_audit_requires_exact_lock_coverage_and_one_reviewed_finding(self) -> None:
        before = datetime(2027, 1, 2, 23, 59, 59, tzinfo=timezone.utc)
        expiry = datetime(2027, 1, 3, tzinfo=timezone.utc)
        finding = {
            "id": "CVE-2026-137940",
            "aliases": ["GHSA-rr9w-vmjp-9cg9"],
            "fix_versions": [],
        }
        pillow = {"name": "pillow", "version": "13.0.0", "vulns": [finding]}
        other = {"name": "other-pkg", "version": "1", "vulns": []}
        clean = {**pillow, "vulns": []}
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            lock = Path(directory) / "requirements-ci.lock.txt"
            report = Path(directory) / "report.json"
            pins = (
                f"other_pkg==1 --hash=sha256:{'a' * 64}\n"
                "pillow==13.0.0 --hash=sha256:"
                "42d63be3af4f9b951b199b0a9d23365d37ab14687e6d77b74940432c8515c4ca\n"
            )
            lock.write_text(pins, encoding="utf-8")

            def check(dependencies: list, status: int = 1) -> None:
                report.write_text(json.dumps({"dependencies": dependencies, "fixes": []}))
                _check_dependency_audit(lock, report, status, before)

            check([clean, other], 0)
            self.assertNotIn("WARNING", output.getvalue())
            with self.assertRaisesRegex(VerificationError, "expired"):
                _check_dependency_audit(lock, report, 0, expiry)
            check([other, pillow])
            with self.assertRaisesRegex(VerificationError, "expired"):
                _check_dependency_audit(lock, report, 1, expiry)
            self.assertIn("WARNING: requirements-ci.lock.txt", output.getvalue())
            self.assertIn("2027-01-03T00:00:00Z", output.getvalue())
            self.assertIn("CVE-2026-137940", output.getvalue())
            for dependencies, status in (
                ([clean, other], 1),
                ([pillow, other], 0),
                ([pillow], 1),
                ([pillow, other, other], 1),
                ([pillow, other, {**other, "name": "extra"}], 1),
                ([pillow, {**other, "version": "2"}], 1),
                ([pillow, {"name": "other-pkg", "skip_reason": "unavailable"}], 1),
                ([clean, {**other, "vulns": [finding]}], 1),
                ([other, {**pillow, "vulns": [finding, finding]}], 1),
                ([other, {**pillow, "version": "13.0.1"}], 1),
            ):
                with self.subTest(dependencies=dependencies, status=status), self.assertRaises(VerificationError):
                    check(dependencies, status)
            for changed in (
                {"id": "CVE-2026-OTHER"},
                {"aliases": ["GHSA-rr9w-vmjp-9cg9", "other"]},
                {"aliases": None},
                {"fix_versions": ["13.1.0"]},
            ):
                with self.subTest(changed=changed), self.assertRaises(VerificationError):
                    check([other, {**pillow, "vulns": [{**finding, **changed}]}])
            for invalid in ("", "{}", '{"dependencies":[],"fixes":[],"fixes":[]}'):
                report.write_text(invalid)
                with self.subTest(invalid=invalid), self.assertRaises(VerificationError):
                    _check_dependency_audit(lock, report, 0, before)
            for invalid in (
                pins.replace("13.0.0", "13.0.1"), pins + pins,
                pins.replace("--hash=", ""), pins.replace("42d63be3", "aaaaaaaa"),
            ):
                lock.write_text(invalid)
                with self.subTest(pins=invalid), self.assertRaises(VerificationError):
                    check([other, clean], 0)

    def test_pillow_scope_expires_even_without_findings_and_tracks_reviewed_usage(self) -> None:
        before = datetime(2027, 1, 2, 23, 59, 59, tzinfo=timezone.utc)
        expiry = datetime(2027, 1, 3, tzinfo=timezone.utc)
        platform = Path(__file__).resolve().parents[1]
        metadata = {
            "info": {"name": "pillow", "version": "13.0.0"},
            "releases": {"13.0.0": [{"filename": "pillow.whl"}]},
        }
        with tempfile.TemporaryDirectory() as directory, patch("tools.platform_verify.urlopen") as fetch:
            root = Path(directory)
            subprocess.run(["git", "init", "--quiet", directory], check=True)
            for name in (*_PILLOW_REVIEWED_SOURCES, "requirements-platform.txt"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(platform / name, root / name)
            with self.assertRaisesRegex(VerificationError, "expired"):
                _check_pillow_scope(root, expiry)
            fetch.assert_not_called()
            fetch.return_value = io.BytesIO(json.dumps(metadata).encode())
            _check_pillow_scope(root, before)
            fetch.assert_called_once_with("https://pypi.org/pypi/pillow/json", timeout=15)
            for response in (
                {},
                {**metadata, "releases": {"13.0.0": "not a list"}},
                {**metadata, "releases": {**metadata["releases"], "13.1.0": [{}]}},
            ):
                fetch.return_value = io.BytesIO(json.dumps(response).encode())
                with self.assertRaises(VerificationError):
                    _check_pillow_scope(root, before)
            fetch.side_effect = TimeoutError
            with self.assertRaisesRegex(VerificationError, "Cannot verify"):
                _check_pillow_scope(root, before)
            fetch.side_effect = AssertionError("Invalid sources must fail before network access")
            source = root / "tools/new_usage.py"
            for usage in ("import PIL", "from PIL import ImageMath", "import _imagingmath"):
                source.write_text(usage)
                with self.subTest(usage=usage), self.assertRaisesRegex(VerificationError, "New Pillow usage"):
                    _check_pillow_scope(root, before)
            source.unlink()
            source.write_text("import PIL")
            subprocess.run(["git", "add", "tools/new_usage.py"], cwd=root, check=True)
            source.unlink()
            with self.assertRaisesRegex(VerificationError, "Cannot verify"):
                _check_pillow_scope(root, before)
            handler = root / "python_packages/platform_infra/media/image_processor.py"
            handler.write_text(handler.read_text().replace('"JPEG", "PNG", "WEBP"', '"TIFF"'))
            with self.assertRaisesRegex(VerificationError, "Reviewed Pillow usage changed"):
                _check_pillow_scope(root, before)

    def test_security_audits_each_hash_lock_before_bandit_and_secret_scan(self) -> None:
        with (
            patch("tools.platform_verify._check_pillow_scope") as scope,
            patch("tools.platform_verify._run", return_value=0) as run,
        ):
            self.assertEqual(dispatch("security"), 0)
        scope.assert_called_once()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            "security/dependency-audit", "security/dependency-audit-runtime",
            "security/bandit", "security/secrets",
        ])
        for call, lock in zip(run.call_args_list[:2], ("requirements-ci.lock.txt", "requirements-platform.lock.txt")):
            command = call.args[1]
            self.assertEqual(command[1:5], ["-m", "pip_audit", "-r", lock])
            self.assertEqual(command[5:7], ["-s", "pypi"])
            self.assertIn("--strict", command)
            self.assertIn("--require-hashes", command)
            self.assertNotIn("--ignore-vuln", command)
            self.assertEqual(call.kwargs["env"]["PIP_IGNORE_INSTALLED"], "1")
            lock_path, report = call.kwargs["dependency_audit"]
            self.assertEqual(lock_path.name, lock)
            self.assertEqual(command[-2:], ["--output", str(report)])
            self.assertFalse(report.parent.exists())

    def test_destructive_local_test_runner_blocks_canonical_production_host(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            current = root / "current"
            releases = root / "releases" / "release-a"
            releases.mkdir(parents=True)
            current.symlink_to(releases, target_is_directory=True)
            units = root / "systemd"
            units.mkdir()
            (units / "deadlock-api.service").write_text("[Service]\n", encoding="utf-8")

            self.assertEqual(
                _production_host_marker_issues(
                    current_path=current,
                    unit_directory=units,
                ),
                ["local destructive tests are blocked on the installed production host"],
            )
            current.unlink()
            self.assertEqual(
                _production_host_marker_issues(
                    current_path=current,
                    unit_directory=units,
                ),
                [],
            )

    def test_privileged_redis_cleanup_refuses_production_marker_before_client(self) -> None:
        with (
            patch(
                "tools.platform_test_runner._production_host_marker_issues",
                return_value=["local destructive tests are blocked on the installed production host"],
            ),
            patch("redis.asyncio.from_url") as from_url,
        ):
            with self.assertRaisesRegex(RuntimeError, "production host"):
                _teardown_privileged_redis_resource(
                    {
                        "platform_environment": "test",
                        "platform_database_url": "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test",
                        "platform_db_schema": "platform",
                        "platform_redis_url": "redis://127.0.0.1:6379/15",
                    }
                )
        from_url.assert_not_called()

    @contextmanager
    def synthetic_nonproduction_host(self):
        """Keep fake-resource tests on the real guard with controlled marker paths."""

        with tempfile.TemporaryDirectory(prefix="platform-test-host-marker-") as temporary_dir:
            root = Path(temporary_dir)
            current_path = root / "current"
            unit_directory = root / "systemd"
            unit_directory.mkdir()
            real_probe = _production_host_marker_issues
            with patch(
                "tools.platform_test_runner._production_host_marker_issues",
                side_effect=lambda: real_probe(
                    current_path=current_path,
                    unit_directory=unit_directory,
                ),
            ):
                yield

    def test_hosted_test_environment_blocks_before_privileged_resources(self) -> None:
        test_id = next(iter(TEST_ENVIRONMENT_REQUIREMENTS))
        required_environment = dict(TEST_ENVIRONMENT_REQUIREMENTS[test_id])
        self.assertEqual(
            registry_payload()["backend_test_catalog"]["test_environment_requirements"][test_id],
            required_environment,
        )
        execution_requirements = registry_payload()["backend_test_catalog"][
            "test_execution_requirements"
        ]
        self.assertEqual(
            set(execution_requirements),
            set(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS),
        )
        registered_ids = {case.test_id for case in discover_test_cases()}
        self.assertEqual(len(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS), 12)
        self.assertLessEqual(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS, registered_ids)
        negative_probe_id = (
            "tests.test_platform_load_runtime.LoadRuntimeBudgetTests."
            "test_namespace_probe_is_explicit_and_has_no_unsafe_fallback"
        )
        self.assertNotIn(negative_probe_id, execution_requirements)
        self.assertEqual(
            test_environment_requirement_issues([test_id], required_environment),
            [],
        )
        synthetic_restore_id = (
            "tests.test_platform_backup_restore_drill.PlatformBackupRestoreDrillTests."
            "test_synthetic_pg16_restore_diagnostic_under_root"
        )
        hosted_runner_environment = {
            "GITHUB_ACTIONS": "true",
            "RUNNER_OS": "Linux",
            "RUNNER_ENVIRONMENT": "github-hosted",
        }
        self.assertEqual(
            registry_payload()["backend_test_catalog"]["test_environment_requirements"][
                synthetic_restore_id
            ],
            hosted_runner_environment,
        )
        self.assertEqual(
            test_environment_requirement_issues(
                [synthetic_restore_id], hosted_runner_environment
            ),
            [],
        )
        self.assertEqual(
            test_environment_requirement_issues(
                [synthetic_restore_id], {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux"}
            ),
            [synthetic_restore_id + " requires RUNNER_ENVIRONMENT=github-hosted"],
        )

        pid_namespace_id = sorted(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS)[0]
        self.assertEqual(
            test_execution_requirement_issues(
                [pid_namespace_id],
                uid=1000,
                gid=1000,
                system="linux",
                namespace_probe=lambda: "/usr/bin/unshare",
            ),
            [],
        )
        self.assertEqual(
            test_execution_requirement_issues(
                [pid_namespace_id],
                uid=1000,
                gid=1000,
                system="linux",
                namespace_probe=lambda: (_ for _ in ()).throw(RuntimeError("unavailable")),
            ),
            [
                f"{pid_namespace_id} requires a non-root Linux runner with PID namespace capability"
            ],
        )
        root_probe_calls: list[bool] = []
        self.assertEqual(
            test_execution_requirement_issues(
                [pid_namespace_id],
                uid=0,
                gid=0,
                system="linux",
                namespace_probe=lambda: root_probe_calls.append(True) or "/usr/bin/unshare",
            ),
            [
                f"{pid_namespace_id} requires a non-root Linux runner with PID namespace capability"
            ],
        )
        self.assertEqual(root_probe_calls, [])

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(VerificationError, "LOCAL GATE BLOCKED"):
                _preflight_backend_test_environment("backend-privileged", ())
            _preflight_backend_test_environment(
                "backend-privileged",
                ("--focused", "tests.synthetic.Unrelated.test_case"),
            )
            _preflight_execution_environment(
                (
                    CatalogTestCase(
                        test_id="tests.synthetic.Unrelated.test_case",
                        module="test_synthetic_unrelated",
                        class_name="Unrelated",
                        method_name="test_case",
                        line=1,
                        is_async=False,
                        contour="backend-privileged",
                    ),
                )
            )
            self.assertEqual(
                test_environment_requirement_issues(
                    [test_id],
                    {"GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux"},
                ),
                [
                    test_id
                    + " requires RUNNER_ENVIRONMENT=github-hosted"
                ],
            )

            with (
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify._validated_privileged_environment") as env,
                patch("tools.platform_verify._run") as run,
            ):
                with self.assertRaisesRegex(VerificationError, "LOCAL GATE BLOCKED"):
                    dispatch("backend-privileged")
                env.assert_not_called()
                run.assert_not_called()

            with (
                self.synthetic_nonproduction_host(),
                patch("tools.platform_test_runner._require_root_identity") as root,
                patch("tools.platform_test_runner._require_test_environment") as env,
                patch("tools.platform_test_runner.verification_resource_lock") as lock,
            ):
                with self.assertRaisesRegex(SystemExit, "LOCAL GATE BLOCKED"):
                    test_runner_main(["--contour", "backend-privileged"])
                root.assert_called_once_with("backend-privileged")
                env.assert_not_called()
                lock.assert_not_called()

            root_owned_id = sorted(TEST_NONROOT_PID_NAMESPACE_REQUIREMENTS)[0]
            root_owned_case = CatalogTestCase(
                test_id=root_owned_id,
                module="test_platform_load_runtime",
                class_name="LoadRuntimeBudgetTests",
                method_name=root_owned_id.rsplit(".", 1)[1],
                line=1,
                is_async=False,
                contour="performance-contract",
            )
            unrelated_performance_case = CatalogTestCase(
                test_id="tests.test_platform_external_load.ExternalLoadTests.test_unrelated",
                module="test_platform_external_load",
                class_name="ExternalLoadTests",
                method_name="test_unrelated",
                line=1,
                is_async=False,
                contour="performance-contract",
            )
            with patch("tools.platform_verify.os.getuid", return_value=0), patch(
                "tools.platform_verify.os.getgid", return_value=0
            ), patch("tools.platform_verify._run") as run:
                with self.assertRaisesRegex(VerificationError, "LOCAL GATE BLOCKED"):
                    dispatch("performance-contract", ("--focused", root_owned_id))
                run.assert_not_called()
                _preflight_backend_test_environment(
                    "performance-contract",
                    ("--focused", unrelated_performance_case.test_id),
                )

            with (
                patch.dict(os.environ, {}, clear=True),
                patch("tools.platform_test_runner.os.getuid", return_value=0),
                patch("tools.platform_test_runner.os.getgid", return_value=0),
                patch("tools.platform_test_runner._require_test_environment") as env,
                patch("tools.platform_test_runner.verification_resource_lock") as lock,
            ):
                with self.assertRaisesRegex(SystemExit, "LOCAL GATE BLOCKED"):
                    test_runner_main(
                        ["--contour", "performance-contract", "--focused", root_owned_id]
                    )
                env.assert_not_called()
                lock.assert_not_called()
                with self.assertRaisesRegex(SystemExit, "LOCAL GATE BLOCKED"):
                    _preflight_execution_environment((root_owned_case,))
                _preflight_execution_environment((unrelated_performance_case,))

    def test_required_nginx_executable_is_registered_and_blocks_privileged_dispatch(self) -> None:
        module = "test_platform_nginx_public_gate"
        self.assertEqual(
            registry_payload()["backend_test_catalog"]["test_executable_requirements"][module],
            ["nginx"],
        )
        test_id = next(
            case.test_id
            for case in discover_test_cases()
            if case.module == module
        )
        missing = f"tests.{module} requires executable nginx"
        with patch("tools.platform_test_catalog.shutil.which", return_value=None):
            self.assertEqual(test_executable_requirement_issues([test_id]), [missing])
            with (
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify._validated_privileged_environment") as env,
                patch("tools.platform_verify._run") as run,
            ):
                with self.assertRaisesRegex(VerificationError, "LOCAL GATE BLOCKED"):
                    dispatch("backend-privileged", ("--focused", test_id))
                env.assert_not_called()
                run.assert_not_called()
        with patch("tools.platform_test_catalog.shutil.which", return_value="/usr/sbin/nginx"):
            self.assertEqual(test_executable_requirement_issues([test_id]), [])

    def test_rendered_candidate_nginx_gate_requires_nginx_and_openssl(self) -> None:
        module = "test_platform_candidate_nginx_rendered_integration"
        requirements = registry_payload()["backend_test_catalog"]["test_executable_requirements"][module]
        self.assertEqual(requirements, ["nginx", "openssl"])
        test_id = next(
            case.test_id
            for case in discover_test_cases()
            if case.module == module
        )
        with patch("tools.platform_test_catalog.shutil.which", side_effect=[None, "/usr/bin/openssl"]):
            self.assertEqual(
                test_executable_requirement_issues([test_id]),
                [f"tests.{module} requires executable nginx"],
            )
        with patch("tools.platform_test_catalog.shutil.which", side_effect=["/usr/sbin/nginx", None]):
            self.assertEqual(
                test_executable_requirement_issues([test_id]),
                [f"tests.{module} requires executable openssl"],
            )
        with patch(
            "tools.platform_test_catalog.shutil.which",
            side_effect=["/usr/sbin/nginx", "/usr/bin/openssl"],
        ):
            self.assertEqual(test_executable_requirement_issues([test_id]), [])

    def test_failed_subtests_record_one_parent_execution_without_hiding_failures(self) -> None:
        class FailingSubtests(unittest.TestCase):
            def test_two_subtests(self) -> None:
                for exit_code in (4, 124):
                    with self.subTest(exit_code=exit_code):
                        self.assertEqual(exit_code, 0)

        class MixedSubtestOutcomes(unittest.TestCase):
            def test_failure_and_error(self) -> None:
                with self.subTest(kind="failure"):
                    self.fail("subtest failure remains visible")
                with self.subTest(kind="error"):
                    raise RuntimeError("subtest error remains visible")

        class LateParentError(unittest.TestCase):
            def test_late_parent_error(self) -> None:
                raise RuntimeError("late parent error remains visible")

        def run_case(
            test_case_type: type[unittest.TestCase], method_name: str
        ) -> tuple[unittest.TestResult, dict[str, object], str]:
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(test_case_type)
            runner = TimingRunner(stream=io.StringIO(), verbosity=0)
            result = runner.run(suite)
            parent_id = test_case_type(method_name).id()
            case = CatalogTestCase(
                test_id=parent_id,
                module="tests.synthetic_subtests",
                class_name=test_case_type.__name__,
                method_name=method_name,
                line=0,
                is_async=False,
                contour=VERIFICATION_CONTOUR,
            )
            summary = _summary(
                contour=VERIFICATION_CONTOUR,
                cases=(case,),
                result=result,
                elapsed_ms=1.0,
                status="failed",
            )
            return result, summary, parent_id

        scenarios = (
            (FailingSubtests, "test_two_subtests", 2, 0, "failed"),
            (MixedSubtestOutcomes, "test_failure_and_error", 1, 1, "error"),
            (LateParentError, "test_late_parent_error", 0, 1, "error"),
        )
        for test_case_type, method_name, failure_count, error_count, outcome in scenarios:
            with self.subTest(scenario=test_case_type.__name__):
                result, summary, parent_id = run_case(test_case_type, method_name)
                self.assertEqual(result.testsRun, 1)
                self.assertEqual(len(result.failures), failure_count)
                self.assertEqual(len(result.errors), error_count)
                self.assertFalse(result.wasSuccessful())
                self.assertEqual(summary["executed_ids"], [parent_id])
                self.assertEqual(summary["missing_ids"], [])
                self.assertEqual(summary["duplicate_ids"], [])
                self.assertTrue(summary["execution_complete"])
                self.assertEqual(summary["failures"], failure_count)
                self.assertEqual(summary["errors"], error_count)
                first_failure_ms = summary["first_failure_elapsed_ms"]
                self.assertIsInstance(first_failure_ms, (int, float))
                self.assertGreaterEqual(first_failure_ms, 0)
                timings = summary["timings"]
                self.assertEqual(len(timings), 1)
                self.assertEqual(timings[0]["test_id"], parent_id)
                self.assertEqual(timings[0]["outcome"], outcome)

        with tempfile.TemporaryDirectory(prefix="platform-runner-progress-") as temp_dir:
            progress_path = Path(temp_dir) / "progress.json"
            observed_checkpoint: dict[str, object] = {}

            class ProgressCases(unittest.TestCase):
                def test_a_completed(self) -> None:
                    pass

                def test_b_active(self) -> None:
                    checkpoint = json.loads(progress_path.read_text(encoding="utf-8"))
                    observed_checkpoint.update(checkpoint)
                    raise ContourTimeout("backend-privileged", 1200)

            progress_cases = tuple(
                sorted(
                    (ProgressCases("test_a_completed"), ProgressCases("test_b_active")),
                    key=lambda case: case.id(),
                )
            )
            progress_runner = TimingRunner(stream=io.StringIO(), verbosity=0)
            progress_runner.progress_path = progress_path
            progress_runner.progress_contour = "backend-privileged"
            progress_runner.progress_expected_ids = tuple(case.id() for case in progress_cases)
            progress_result = progress_runner.run(unittest.TestSuite(progress_cases))

            self.assertEqual(observed_checkpoint["status"], "diagnostic_only")
            self.assertIs(observed_checkpoint["execution_complete"], False)
            self.assertEqual(observed_checkpoint["active_test_id"], progress_cases[1].id())
            self.assertEqual(
                [entry["test_id"] for entry in observed_checkpoint["completed_timings"]],
                [progress_cases[0].id()],
            )
            self.assertTrue(progress_result.timed_out)
            self.assertFalse(progress_result.wasSuccessful())
            final_checkpoint = json.loads(progress_path.read_text(encoding="utf-8"))
            self.assertIsNone(final_checkpoint["active_test_id"])
            self.assertEqual(
                [entry["test_id"] for entry in final_checkpoint["completed_timings"]],
                [case.id() for case in progress_cases],
            )
            self.assertEqual(stat.S_IMODE(progress_path.stat().st_mode), 0o600)

            duplicate_id = progress_cases[0].id()
            existing_duration = next(
                entry["duration_ms"]
                for entry in final_checkpoint["completed_timings"]
                if entry["test_id"] == duplicate_id
            )
            progress_result.timings.extend(
                (
                    TestTiming(duplicate_id, 5.0, "passed"),
                    TestTiming(duplicate_id, 19.0, "error"),
                )
            )
            progress_result._write_progress_checkpoint()
            projected = json.loads(progress_path.read_text(encoding="utf-8"))
            projected_timings = projected["completed_timings"]
            self.assertEqual(
                [entry["test_id"] for entry in projected_timings],
                [progress_cases[1].id(), duplicate_id],
            )
            collapsed = next(
                entry for entry in projected_timings if entry["test_id"] == duplicate_id
            )
            self.assertEqual(collapsed["duration_ms"], max(existing_duration, 5.0, 19.0))
            self.assertEqual(collapsed["outcome"], "error")

    @staticmethod
    def _test_settings(**overrides: object) -> SimpleNamespace:
        values: dict[str, object] = {
            "platform_environment": "test",
            "platform_db_schema": "platform",
            "platform_database_url": (
                "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/"
                "platformdb_test"
            ),
            "platform_redis_url": "redis://127.0.0.1:6379/15",
        }
        values.update(overrides)
        return SimpleNamespace(**values)

    def test_test_resource_validator_rejects_ambiguous_targets(self) -> None:
        safe = validate_test_resource_configuration(self._test_settings())
        self.assertEqual(safe.database_host, "127.0.0.1")
        self.assertEqual(safe.database_name, "platformdb_test")
        self.assertEqual(safe.database_schema, "platform")
        self.assertEqual(safe.redis_host, "127.0.0.1")
        self.assertEqual(safe.redis_database, "15")

        invalid_settings = (
            {"platform_environment": "Test"},
            {"platform_db_schema": "public"},
            {"platform_database_url": "postgresql://u:p@localhost:5432/platformdb_test"},
            {"platform_database_url": "postgresql://u:p@192.0.2.10:5432/platformdb_test"},
            {
                "platform_database_url": (
                    "postgresql://u:p@127.0.0.1:5432/platformdb_test?dbname=platformdb_test"
                )
            },
            {
                "platform_database_url": (
                    "postgresql://u:p@127.0.0.1,127.0.0.1:5432/platformdb_test"
                )
            },
            {"platform_redis_url": "redis://localhost:6379/15"},
            {"platform_redis_url": "redis://127.0.0.1:6379/0"},
            {"platform_redis_url": "redis://127.0.0.1:6379/15?db=0"},
            {"platform_redis_url": None},
        )
        for overrides in invalid_settings:
            with self.subTest(overrides=overrides):
                with self.assertRaises(TestResourceConfigurationError):
                    validate_test_resource_configuration(self._test_settings(**overrides))

        class FakeRedis:
            def __init__(self) -> None:
                self.keys = {b"platform:other-cache:keep"}
                self.patterns: list[str] = []
                self.closed = False

            async def ping(self) -> bool:
                return True

            async def scan(self, *, cursor: int, match: str, count: int):
                if match != "platform:auth-rate:v1:*" or count != 200:
                    raise AssertionError("cleanup used an unexpected Redis scan scope")
                self.patterns.append(match)
                matching = sorted(
                    key for key in self.keys if key.startswith(b"platform:auth-rate:v1:")
                )
                return 0, matching

            async def unlink(self, *keys: bytes) -> int:
                removed = 0
                for key in keys:
                    if key in self.keys:
                        self.keys.remove(key)
                        removed += 1
                return removed

            async def aclose(self) -> None:
                self.closed = True

        safe_environment = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
            ),
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }
        fake_redis = FakeRedis()

        for invalid in (
            {"PLATFORM_ENVIRONMENT": "production"},
            {"PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/0"},
        ):
            with self.subTest(invalid=invalid):
                environment = dict(safe_environment)
                environment.update(invalid)
                imported: list[str] = []
                real_import = __import__

                def recording_import(name: str, *args: object, **kwargs: object) -> object:
                    imported.append(name)
                    return real_import(name, *args, **kwargs)

                with (
                    patch.dict(os.environ, environment, clear=True),
                    patch("builtins.__import__", side_effect=recording_import),
                    self.assertRaises(RuntimeError),
                ):
                    _clear_integration_auth_rate_limit_keys()
                self.assertFalse(any(name.startswith("redis") for name in imported))

        events: list[str] = []

        def first_body() -> None:
            fake_redis.keys.update(
                {
                    b"platform:auth-rate:v1:register:actor-a:1",
                    b"platform:auth-rate:v1:register:actor-b:1",
                }
            )
            self.assertEqual(
                sum(key.startswith(b"platform:auth-rate:v1:") for key in fake_redis.keys),
                2,
            )
            events.append("first-body")

        def assert_case_cleanup_ran() -> None:
            self.assertTrue(
                any(key.startswith(b"platform:auth-rate:v1:") for key in fake_redis.keys)
            )
            events.append("first-cleanup")

        class FirstCase(unittest.TestCase):
            def runTest(self) -> None:
                first_body()

        first_case = FirstCase()
        first_case.addCleanup(assert_case_cleanup_ran)

        def second_body() -> None:
            self.assertFalse(
                any(key.startswith(b"platform:auth-rate:v1:") for key in fake_redis.keys)
            )
            events.append("second-body")

        class SecondCase(unittest.TestCase):
            def runTest(self) -> None:
                second_body()

        second_case = SecondCase()

        def between_case_cleanup() -> None:
            events.append("between-case-cleanup")
            _clear_integration_auth_rate_limit_keys()

        test_runner = TimingRunner(stream=io.StringIO(), verbosity=0)
        test_runner.between_case_cleanup = between_case_cleanup
        with (
            patch.dict(os.environ, safe_environment, clear=True),
            patch("redis.asyncio.from_url", return_value=fake_redis) as redis_factory,
        ):
            result = test_runner.run(unittest.TestSuite((first_case, second_case)))
        self.assertEqual(
            events,
            [
                "first-body",
                "first-cleanup",
                "between-case-cleanup",
                "second-body",
                "between-case-cleanup",
            ],
        )
        self.assertEqual(result.testsRun, 2)
        self.assertEqual(result.between_case_cleanup_failures, 0)
        self.assertTrue(result.wasSuccessful())
        self.assertEqual(redis_factory.call_count, 2)
        self.assertTrue(
            all(
                call.args[0] == safe_environment["PLATFORM_REDIS_URL"]
                for call in redis_factory.call_args_list
            )
        )
        self.assertEqual(
            fake_redis.patterns,
            ["platform:auth-rate:v1:*"] * 4,
        )
        self.assertEqual(fake_redis.keys, {b"platform:other-cache:keep"})
        self.assertTrue(fake_redis.closed)

        failing_redis = FakeRedis()

        async def fail_scan(*, cursor: int, match: str, count: int):
            raise OSError("private Redis failure detail")

        failing_redis.scan = fail_scan
        with (
            patch.dict(os.environ, safe_environment, clear=True),
            patch("redis.asyncio.from_url", return_value=failing_redis),
            self.assertRaises(OSError),
        ):
            _clear_integration_auth_rate_limit_keys()
        self.assertTrue(failing_redis.closed)

        failing_events: list[str] = []
        failing_case = unittest.FunctionTestCase(lambda: failing_events.append("case"))
        skipped_case = unittest.FunctionTestCase(lambda: failing_events.append("unexpected"))

        def fail_closed_cleanup() -> None:
            failing_events.append("between-case-cleanup")
            raise RuntimeError("sanitized by the result hook")

        failure_runner = TimingRunner(stream=io.StringIO(), verbosity=0)
        failure_runner.between_case_cleanup = fail_closed_cleanup
        failure_result = failure_runner.run(unittest.TestSuite((failing_case, skipped_case)))
        self.assertEqual(failing_events, ["case", "between-case-cleanup"])
        self.assertEqual(failure_result.testsRun, 1)
        self.assertEqual(failure_result.between_case_cleanup_failures, 1)
        self.assertFalse(failure_result.wasSuccessful())

        runner_environment = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
            ),
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }

        def run_profile(contour: str, *, fail_cleanup: bool = False) -> tuple[int, list[str], int]:
            profile_events: list[str] = []
            tests: list[unittest.TestCase] = []
            catalog_cases: list[CatalogTestCase] = []
            test_count = 2 if fail_cleanup else 1
            for index in range(test_count):
                def record_case(position: int = index) -> None:
                    profile_events.append(f"case-{position}")

                synthetic_test = unittest.FunctionTestCase(
                    record_case,
                    description=f"{contour}-case-{index}",
                )
                tests.append(synthetic_test)
                catalog_cases.append(
                    CatalogTestCase(
                        test_id=synthetic_test.id(),
                        module="synthetic_runner_contract",
                        class_name="SyntheticCase",
                        method_name=f"case_{index}",
                        line=index + 1,
                        is_async=False,
                        contour="backend-unit" if contour == "backend" else contour,
                    )
                )

            def cleanup_rate_limits() -> None:
                profile_events.append("cleanup")
                if fail_cleanup:
                    raise RuntimeError("synthetic cleanup failure")

            with (
                self.synthetic_nonproduction_host(),
                patch.dict(os.environ, runner_environment, clear=True),
                patch("tools.platform_test_runner._require_root_identity"),
                patch("tools.platform_test_runner._privileged_preflight"),
                patch("tools.platform_test_runner.verification_resource_lock", return_value=nullcontext()),
                patch("tools.platform_test_runner._require_integration_resources_ready") as resource_preflight,
                patch("tools.platform_test_runner._select_cases", return_value=tuple(catalog_cases)),
                patch(
                    "tools.platform_test_runner._load_suite",
                    return_value=unittest.TestSuite(tests),
                ),
                patch(
                    "tools.platform_test_runner._clear_integration_auth_rate_limit_keys",
                    side_effect=cleanup_rate_limits,
                ),
                patch("tools.platform_test_runner._teardown_test_resources"),
                patch("builtins.print"),
            ):
                status = test_runner_main(["--contour", contour, "--quiet"])
            return status, profile_events, resource_preflight.call_count

        for contour in ("backend", "backend-integration"):
            with self.subTest(contour=contour):
                status, profile_events, preflight_count = run_profile(contour)
                self.assertEqual(status, 0)
                self.assertEqual(profile_events, ["case-0", "cleanup"])
                self.assertEqual(preflight_count, 1)

        unrelated_status, unrelated_events, unrelated_preflight = run_profile("backend-unit")
        self.assertEqual(unrelated_status, 0)
        self.assertEqual(unrelated_events, ["case-0"])
        self.assertEqual(unrelated_preflight, 0)

        failure_status, failure_events, failure_preflight = run_profile(
            "backend", fail_cleanup=True
        )
        self.assertEqual(failure_status, 1)
        self.assertEqual(failure_events, ["case-0", "cleanup"])
        self.assertEqual(failure_preflight, 1)

    def test_migration_target_validator_is_loopback_test_only(self) -> None:
        target = validate_disposable_migration_target(
            self._test_settings().platform_database_url,
            environment="test",
            schema="platform",
        )
        self.assertEqual(target.database_name, "platformdb_test")
        self.assertEqual(target.schema, "platform")
        for database_url, environment, schema in (
            (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb",
                "production",
                "platform",
            ),
            (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test",
                "test",
                "public",
            ),
            (
                "postgresql+asyncpg://u:p@localhost:5432/platformdb_test",
                "test",
                "platform",
            ),
        ):
            with self.subTest(database_url=database_url, environment=environment, schema=schema):
                with self.assertRaisesRegex(RuntimeError, "migration target"):
                    validate_disposable_migration_target(
                        database_url,
                        environment=environment,
                        schema=schema,
                    )

    def test_migration_subprocess_failures_are_typed_and_bounded(self) -> None:
        with self.assertRaises(MigrationCommandError):
            result = run_migration_subprocess(
                [sys.executable, "-c", "raise SystemExit(7)"],
                label="migration test failure",
                check=True,
            )
            if result.returncode == 0:
                self.fail("migration failure fixture unexpectedly succeeded")
        with self.assertRaises(MigrationCommandTimeout) as timeout:
            run_migration_subprocess(
                [sys.executable, "-c", "import time; time.sleep(1)"],
                label="migration test timeout",
                timeout_seconds=0.01,
            )
        self.assertEqual(timeout.exception.timeout_seconds, 0.01)
        diagnostic_directory, diagnostic_file = _create_private_migration_diagnostic()
        try:
            directory_stat = diagnostic_directory.stat(follow_symlinks=False)
            report_stat = diagnostic_file.stat(follow_symlinks=False)
            self.assertEqual(stat.S_IMODE(directory_stat.st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(report_stat.st_mode), 0o600)
            self.assertTrue(stat.S_ISREG(report_stat.st_mode))
            self.assertEqual(report_stat.st_nlink, 1)
            with patch.dict(
                os.environ,
                {MIGRATION_DIAGNOSTIC_ENV: str(diagnostic_file)},
            ):
                record_migration_progress("alembic-connection-opened")
                record_migration_progress("not-an-allowlisted-stage")
            self.assertRegex(
                diagnostic_file.read_text(encoding="ascii"),
                r"^stage=alembic-connection-opened monotonic_ns=\d+\n$",
            )
            linked_file = diagnostic_directory / "linked-progress.log"
            linked_file.symlink_to(diagnostic_file)
            with patch.dict(
                os.environ,
                {MIGRATION_DIAGNOSTIC_ENV: str(linked_file)},
            ):
                record_migration_progress("alembic-migrations-started")
            hard_link = diagnostic_directory / "hard-linked-progress.log"
            os.link(diagnostic_file, hard_link)
            with patch.dict(
                os.environ,
                {MIGRATION_DIAGNOSTIC_ENV: str(hard_link)},
            ):
                record_migration_progress("alembic-migrations-started")
            self.assertEqual(
                diagnostic_file.read_text(encoding="ascii").count("stage="),
                1,
            )
            bounded_file = diagnostic_directory / "bounded-progress.log"
            bounded_descriptor = os.open(
                bounded_file,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                os.write(bounded_descriptor, b"x" * _MIGRATION_DIAGNOSTIC_MAX_BYTES)
            finally:
                os.close(bounded_descriptor)
            with patch.dict(
                os.environ,
                {MIGRATION_DIAGNOSTIC_ENV: str(bounded_file)},
            ):
                record_migration_progress("alembic-migrations-started")
            self.assertEqual(
                bounded_file.stat().st_size,
                _MIGRATION_DIAGNOSTIC_MAX_BYTES,
            )
        finally:
            diagnostic_file.unlink(missing_ok=True)
            (diagnostic_directory / "linked-progress.log").unlink(missing_ok=True)
            (diagnostic_directory / "hard-linked-progress.log").unlink(missing_ok=True)
            (diagnostic_directory / "bounded-progress.log").unlink(missing_ok=True)
            diagnostic_directory.rmdir()

        from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

        class SyncConnectionSentinel:
            pass

        sync_connection = SyncConnectionSentinel()
        engine = create_async_engine("postgresql+asyncpg://test:test@127.0.0.1/test")
        sync_connect = patch.object(
            engine.sync_engine,
            "connect",
            return_value=sync_connection,
        )
        async_run_sync = patch.object(
            AsyncConnection,
            "run_sync",
            new=unittest.mock.AsyncMock(return_value=None),
        )
        async_close = patch.object(
            AsyncConnection,
            "close",
            new=unittest.mock.AsyncMock(return_value=None),
        )
        async_dispose = patch.object(
            AsyncEngine,
            "dispose",
            new=unittest.mock.AsyncMock(return_value=None),
        )
        alembic_config = SimpleNamespace(
            config_file_name=None,
            config_ini_section="alembic",
            get_main_option=lambda _key: "postgresql+asyncpg://test:test@127.0.0.1/test",
            get_section=lambda _section, _defaults: {},
            set_main_option=lambda _key, _value: None,
        )
        alembic_context = SimpleNamespace(
            config=alembic_config,
            is_offline_mode=lambda: True,
            configure=lambda **_kwargs: None,
            begin_transaction=nullcontext,
            run_migrations=lambda: None,
        )
        with (
            patch.object(importlib.import_module("alembic"), "context", alembic_context),
            patch(
                "python_packages.platform_infra.config.get_settings",
                return_value=SimpleNamespace(platform_database_url="postgresql+asyncpg://test:test@127.0.0.1/test"),
            ),
            patch("python_packages.platform_infra.config.validate_platform_settings"),
            sync_connect as sync_connect_mock,
            async_run_sync as async_run_sync_mock,
            async_close as async_close_mock,
            async_dispose as async_dispose_mock,
        ):
            migration_env = runpy.run_path(
                str(Path(__file__).parents[1] / "alembic" / "env.py")
            )
            migration_globals = migration_env["run_async_migrations"].__globals__
            migration_globals["async_engine_from_config"] = lambda *_args, **_kwargs: engine
            migration_globals["record_migration_progress"] = lambda _stage: None
            asyncio.run(migration_env["run_async_migrations"]())
        sync_connect_mock.assert_called_once_with()
        async_run_sync_mock.assert_awaited_once()
        async_close_mock.assert_awaited_once()
        async_dispose_mock.assert_awaited_once()

        captured: dict[str, object] = {}

        def capture_migration_run(
            label: str,
            command: list[str],
            **kwargs: object,
        ) -> int:
            captured.update(label=label, command=command, **kwargs)
            return 124

        with (
            patch.dict(
                os.environ,
                {MIGRATION_DIAGNOSTIC_ENV: "/tmp/untrusted-caller-progress.log"},
            ),
            patch(
                "tools.platform_verify._create_private_migration_diagnostic",
                side_effect=OSError("synthetic private report setup failure"),
            ),
            patch("tools.platform_verify._run", side_effect=capture_migration_run),
        ):
            status = dispatch("migration")
        self.assertEqual(status, 124)
        self.assertEqual(captured["label"], "migration")
        self.assertEqual(captured["timeout_seconds"], MIGRATION_SUBPROCESS_TIMEOUT_SECONDS)
        self.assertNotIn(MIGRATION_DIAGNOSTIC_ENV, captured["env"])

    def test_verifier_timeout_reaps_only_its_owned_process_group(self) -> None:
        with tempfile.TemporaryDirectory(prefix="platform-verifier-timeout-") as temp_dir:
            temp_root = Path(temp_dir)
            marker = f"verifier-timeout-{os.getpid()}-{time.monotonic_ns()}"
            child_pid_path = temp_root / "grandchild.pid"
            parent_pid_path = temp_root / "child.pid"
            progress_report = temp_root / "migration-progress.log"
            progress_descriptor = os.open(
                progress_report,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            os.close(progress_descriptor)
            child_code = (
                "import signal,sys,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            )
            parent_code = "\n".join(
                (
                    "import os,pathlib,subprocess,sys,time; "
                    "from tools.platform_migration_support import record_migration_progress; "
                    "record_migration_progress('schema-reset-completed')",
                    f"pathlib.Path({str(parent_pid_path)!r}).write_text(str(os.getpid()))",
                    "child=subprocess.Popen([sys.executable, '-c', "
                    f"{child_code!r}, {marker!r}])",
                    f"pathlib.Path({str(child_pid_path)!r}).with_suffix('.tmp').write_text(str(child.pid)); "
                    f"pathlib.Path({str(child_pid_path)!r}).with_suffix('.tmp').replace({str(child_pid_path)!r})",
                    "time.sleep(60)",
                )
            )
            sentinel = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                close_fds=True,
                start_new_session=True,
            )
            child_pid: int | None = None

            def child_identity(pid: int) -> tuple[str, bytes] | None:
                proc_root = Path("/proc") / str(pid)
                try:
                    state = proc_root.joinpath("stat").read_text().split()[2]
                    command_line = proc_root.joinpath("cmdline").read_bytes()
                except (OSError, IndexError):
                    return None
                return state, command_line

            try:
                stdout = io.StringIO()
                stderr = io.StringIO()
                cleanup_observations: list[bool] = []
                timeout_lifecycle: list[str] = []

                real_popen = subprocess.Popen

                def wait_for_synthetic_group_ready(
                    command: object,
                    *args: object,
                    **kwargs: object,
                ) -> subprocess.Popen[bytes]:
                    process = real_popen(command, *args, **kwargs)  # type: ignore[arg-type]
                    if command != [sys.executable, "-c", parent_code]:
                        return process
                    deadline = time.monotonic() + 3.0
                    try:
                        while time.monotonic() < deadline:
                            if parent_pid_path.is_file() and child_pid_path.is_file():
                                return process
                            if process.poll() is not None:
                                break
                            time.sleep(0.01)
                    except BaseException:
                        if kwargs.get("start_new_session"):
                            try:
                                os.killpg(process.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        process.wait()
                        raise

                    if kwargs.get("start_new_session"):
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                        try:
                            process.wait(timeout=0.1)
                        except subprocess.TimeoutExpired:
                            pass
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        process.wait()
                    else:
                        process.kill()
                        process.wait()
                    self.fail("synthetic timeout process group did not publish both readiness markers")

                self.assertTrue(parent_code)

                def verify_timeout_cleanup_order() -> None:
                    timeout_lifecycle.append("resource_cleanup")
                    self.assertTrue(parent_pid_path.is_file())
                    owned_process_pid = int(parent_pid_path.read_text(encoding="ascii"))
                    identity = child_identity(owned_process_pid)
                    cleanup_observations.append(
                        identity is None
                        or identity[0] == "Z"
                        or marker.encode() not in identity[1]
                    )
                    cleanup_observations.append(sentinel.poll() is None)

                def verify_timeout_diagnostic_after_reap() -> None:
                    self.assertTrue(parent_pid_path.is_file())
                    owned_process_pid = int(parent_pid_path.read_text(encoding="ascii"))
                    identity = child_identity(owned_process_pid)
                    self.assertTrue(
                        identity is None or identity[0] == "Z",
                        "timeout diagnostic ran before the owned process group was reaped",
                    )
                    self.assertIsNone(sentinel.poll(), "diagnostic touched an unrelated process")
                    timeout_lifecycle.append("diagnostic")

                with (
                    patch("tools.platform_verify.subprocess.Popen", side_effect=wait_for_synthetic_group_ready),
                    redirect_stdout(stdout),
                    redirect_stderr(stderr),
                ):
                    status = _run(
                        "timeout process group contract",
                        [sys.executable, "-c", parent_code],
                        env={
                            **os.environ,
                            MIGRATION_DIAGNOSTIC_ENV: str(
                                temp_root / "migration-progress.log"
                            ),
                        },
                        timeout_seconds=0.2,
                        timeout_cleanup=verify_timeout_cleanup_order,
                        timeout_diagnostic=verify_timeout_diagnostic_after_reap,
                    )
                self.assertEqual(status, 124)
                self.assertIn("[GATE START] timeout process group contract", stdout.getvalue())
                self.assertIn(
                    "[GATE TIMEOUT RESOURCE CLEANUP] timeout process group contract status=passed\n",
                    stdout.getvalue(),
                )
                self.assertEqual(
                    stderr.getvalue(),
                    "[GATE TIMEOUT] timeout process group contract exceeded 0.2s\n",
                )
                self.assertEqual(cleanup_observations, [True, True])
                self.assertEqual(timeout_lifecycle, ["diagnostic", "resource_cleanup"])
                self.assertTrue(progress_report.is_file())
                self.assertEqual(
                    stat.S_IMODE(progress_report.stat().st_mode),
                    0o600,
                )
                self.assertRegex(
                    progress_report.read_text(encoding="ascii"),
                    r"^stage=schema-reset-completed monotonic_ns=\d+\n$",
                )
                self.assertIsNone(sentinel.poll(), "an unrelated session was signalled")
                self.assertTrue(child_pid_path.is_file(), "timed-out parent did not start child")
                child_pid = int(child_pid_path.read_text(encoding="ascii"))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    identity = child_identity(child_pid)
                    if identity is None or identity[0] == "Z":
                        break
                    time.sleep(0.02)
                identity = child_identity(child_pid)
                self.assertTrue(
                    identity is None or identity[0] == "Z",
                    "ordinary grandchild survived verifier process-group timeout cleanup",
                )
                success_stdout = io.StringIO()
                with redirect_stdout(success_stdout):
                    success_status = _run(
                        "success status contract",
                        [sys.executable, "-c", "pass"],
                        timeout_seconds=2,
                    )
                self.assertEqual(success_status, 0)
                self.assertIn("[GATE PASS] success status contract", success_stdout.getvalue())

                failed_cleanup_stdout = io.StringIO()
                failed_cleanup_stderr = io.StringIO()

                def fail_timeout_cleanup() -> None:
                    raise RuntimeError("private synthetic cleanup failure")

                with redirect_stdout(failed_cleanup_stdout), redirect_stderr(failed_cleanup_stderr):
                    failed_cleanup_status = _run(
                        "timeout cleanup failure contract",
                        [sys.executable, "-c", "import time; time.sleep(60)"],
                        timeout_seconds=0.05,
                        timeout_cleanup=fail_timeout_cleanup,
                    )
                self.assertEqual(failed_cleanup_status, 124)
                self.assertIn(
                    "[GATE TIMEOUT RESOURCE CLEANUP FAIL] "
                    "timeout cleanup failure contract class=RuntimeError\n",
                    failed_cleanup_stderr.getvalue(),
                )
                self.assertIn(
                    "[GATE TIMEOUT] timeout cleanup failure contract exceeded 0.05s\n",
                    failed_cleanup_stderr.getvalue(),
                )
                self.assertNotIn("private synthetic cleanup failure", failed_cleanup_stderr.getvalue())
            finally:
                if child_pid is not None:
                    identity = child_identity(child_pid)
                    if identity is not None and marker.encode() in identity[1] and identity[0] != "Z":
                        os.kill(child_pid, signal.SIGKILL)
                sentinel.kill()
                sentinel.wait()

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = _run(
                "nonzero status contract",
                [sys.executable, "-c", "raise SystemExit(7)"],
                timeout_seconds=2,
            )
        self.assertEqual(status, 7)
        self.assertIn("[GATE FAIL] nonzero status contract (exit 7)", stderr.getvalue())

    def test_verifier_term_cleans_owned_group_and_preserves_signal_status(self) -> None:
        with tempfile.TemporaryDirectory(prefix="platform-verifier-term-") as temp_dir:
            temp_root = Path(temp_dir)
            marker = f"verifier-term-{os.getpid()}-{time.monotonic_ns()}"
            child_pid_path = temp_root / "grandchild.pid"
            child_code = (
                "import signal,sys,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            )
            command_code = "\n".join(
                (
                    "import pathlib,subprocess,sys,time",
                    "child=subprocess.Popen([sys.executable, '-c', "
                    f"{child_code!r}, {marker!r}])",
                    f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid))",
                    "time.sleep(60)",
                )
            )
            verifier_code = (
                "import sys; from tools.platform_verify import _run; "
                "sys.exit(_run('parent SIGTERM contract', "
                f"[sys.executable, '-c', {command_code!r}], timeout_seconds=30))"
            )
            verifier = subprocess.Popen(
                [sys.executable, "-c", verifier_code],
                cwd=Path.cwd(),
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            sentinel = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                close_fds=True,
                start_new_session=True,
            )
            child_pid: int | None = None

            def child_identity(pid: int) -> tuple[str, bytes] | None:
                proc_root = Path("/proc") / str(pid)
                try:
                    state = proc_root.joinpath("stat").read_text().split()[2]
                    command_line = proc_root.joinpath("cmdline").read_bytes()
                except (OSError, IndexError):
                    return None
                return state, command_line

            try:
                deadline = time.monotonic() + 3.0
                while not child_pid_path.exists() and time.monotonic() < deadline:
                    if verifier.poll() is not None:
                        self.fail("verifier exited before the nested child started")
                    time.sleep(0.02)
                self.assertTrue(child_pid_path.is_file(), "verifier did not start nested child")
                child_pid = int(child_pid_path.read_text(encoding="ascii"))
                identity = child_identity(child_pid)
                self.assertIsNotNone(identity, "nested child disappeared before cancellation")
                assert identity is not None
                self.assertIn(marker.encode(), identity[1])

                os.kill(verifier.pid, signal.SIGTERM)
                self.assertEqual(verifier.wait(timeout=5), 128 + signal.SIGTERM)
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    identity = child_identity(child_pid)
                    if identity is None or identity[0] == "Z":
                        break
                    time.sleep(0.02)
                identity = child_identity(child_pid)
                self.assertTrue(
                    identity is None or identity[0] == "Z",
                    "nested child survived parent SIGTERM cleanup",
                )
                self.assertIsNone(sentinel.poll(), "an unrelated session was signalled")
            finally:
                if verifier.poll() is None:
                    verifier.kill()
                    verifier.wait()
                if child_pid is not None:
                    identity = child_identity(child_pid)
                    if identity is not None and marker.encode() in identity[1] and identity[0] != "Z":
                        os.kill(child_pid, signal.SIGKILL)
                sentinel.kill()
                sentinel.wait()

    def test_verifier_term_after_child_exit_cleans_before_reap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="platform-verifier-late-term-") as temp_dir:
            temp_root = Path(temp_dir)
            marker = f"verifier-late-term-{os.getpid()}-{time.monotonic_ns()}"
            child_pid_path = temp_root / "grandchild.pid"
            child_code = (
                "import signal,sys,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            )
            command_code = "\n".join(
                (
                    "import pathlib,subprocess,sys",
                    "child=subprocess.Popen([sys.executable, '-c', "
                    f"{child_code!r}, {marker!r}])",
                    f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid))",
                )
            )
            verifier_code = "\n".join(
                (
                    "import os,signal,sys",
                    "import tools.platform_verify as verifier_module",
                    "wait_for_exit=verifier_module._wait_for_owned_process_exit",
                    "def inject_term_before_reap(process, timeout):",
                    "    wait_for_exit(process, timeout)",
                    "    os.kill(os.getpid(), signal.SIGTERM)",
                    "verifier_module._wait_for_owned_process_exit=inject_term_before_reap",
                    "sys.exit(verifier_module._run('late parent SIGTERM contract', "
                    f"[sys.executable, '-c', {command_code!r}], timeout_seconds=5))",
                )
            )
            verifier = subprocess.Popen(
                [sys.executable, "-c", verifier_code],
                cwd=Path.cwd(),
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            sentinel = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                close_fds=True,
                start_new_session=True,
            )
            child_pid: int | None = None

            def child_identity(pid: int) -> tuple[str, bytes] | None:
                proc_root = Path("/proc") / str(pid)
                try:
                    state = proc_root.joinpath("stat").read_text().split()[2]
                    command_line = proc_root.joinpath("cmdline").read_bytes()
                except (OSError, IndexError):
                    return None
                return state, command_line

            try:
                self.assertEqual(verifier.wait(timeout=5), 128 + signal.SIGTERM)
                self.assertTrue(child_pid_path.is_file(), "gate child did not start its descendant")
                child_pid = int(child_pid_path.read_text(encoding="ascii"))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    identity = child_identity(child_pid)
                    if identity is None or identity[0] == "Z":
                        break
                    time.sleep(0.02)
                identity = child_identity(child_pid)
                self.assertTrue(
                    identity is None or identity[0] == "Z",
                    "descendant survived cancellation after direct-child exit",
                )
                self.assertIsNone(sentinel.poll(), "an unrelated session was signalled")
            finally:
                if verifier.poll() is None:
                    verifier.kill()
                    verifier.wait()
                if child_pid is not None:
                    identity = child_identity(child_pid)
                    if identity is not None and marker.encode() in identity[1] and identity[0] != "Z":
                        os.kill(child_pid, signal.SIGKILL)
                sentinel.kill()
                sentinel.wait()
        self.assertEqual(MIGRATION_SUBPROCESS_TIMEOUT_SECONDS, 180.0)

    @patch(
        "tools.platform_test_catalog.test_executable_requirement_issues",
        return_value=[],
    )
    def test_invalid_resource_config_fails_before_client_imports(
        self, _executable_preflight
    ) -> None:
        unsafe_environment = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": "postgresql+asyncpg://u:p@remote.invalid:5432/platformdb_test",
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }
        imported: list[str] = []
        real_import = __import__

        def recording_import(name: str, *args: object, **kwargs: object) -> object:
            imported.append(name)
            return real_import(name, *args, **kwargs)

        with (
            patch.dict(os.environ, unsafe_environment, clear=True),
            patch("builtins.__import__", side_effect=recording_import),
        ):
            with self.assertRaises(SystemExit):
                _require_integration_resources_ready()
            with self.assertRaises(SystemExit):
                _require_redis_db15_ready(contour="backend-privileged")
        self.assertFalse(any(name == "sqlalchemy" or name.startswith("redis") for name in imported))

        self.assertTrue(CONTOUR_METADATA["backend-privileged"]["requires_redis"])
        workflow = (
            Path(__file__).resolve().parents[2]
            / ".github/workflows/platform-security.yml"
        ).read_text(encoding="utf-8")
        privileged_job = re.search(
            r"^  backend-privileged:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(privileged_job)
        assert privileged_job is not None
        self.assertRegex(privileged_job.group("body"), r"(?m)^\s+redis:\n")
        self.assertIn("image: redis:7", privileged_job.group("body"))
        self.assertIn("- 6379:6379", privileged_job.group("body"))
        self.assertIn('--health-cmd="redis-cli ping"', privileged_job.group("body"))
        privileged_body = privileged_job.group("body")
        self.assertIn("Run synthetic restore diagnostic first on feature dispatches", privileged_body)
        self.assertNotIn("platform-backup-scratch-diagnostic", privileged_body)
        self.assertNotIn("Require focused scratch restore diagnostic", privileged_body)
        workflow_data = yaml.safe_load(workflow)
        workflow_triggers = workflow_data.get("on", workflow_data.get(True, {}))
        dispatch_inputs = workflow_triggers["workflow_dispatch"]["inputs"]
        self.assertEqual(
            dispatch_inputs["scratch_backend"],
            {
                "description": "Synthetic PG16 restore diagnostic backend (standard non-dev dispatch only)",
                "required": True,
                "default": "tmpfs_v1",
                "type": "choice",
                "options": ["tmpfs_v1", "disk_ext4_image_v1"],
            },
        )
        privileged_steps = workflow_data["jobs"]["backend-privileged"]["steps"]
        focused_step = next(
            step for step in privileged_steps
            if step.get("name") == "Run synthetic restore diagnostic first on feature dispatches"
        )
        self.assertIn("matrix.shard == 'rollback-restore'", focused_step["if"])
        self.assertIn("--shard rollback-restore", focused_step["run"])
        self.assertEqual(
            workflow_data["jobs"]["backend-privileged"]["strategy"]["matrix"]["shard"],
            list(BACKEND_PRIVILEGED_SHARDS),
        )
        self.assertIn(
            "--focused tests.test_platform_backup_restore_drill.PlatformBackupRestoreDrillTests.test_synthetic_pg16_restore_diagnostic_under_root",
            focused_step["run"],
        )
        backend_expression = (
            "${{ github.event_name == 'workflow_dispatch' && inputs.proof_mode == 'standard' "
            "&& github.ref != 'refs/heads/dev' && inputs.scratch_backend == 'disk_ext4_image_v1' "
            "&& 'disk_ext4_image_v1' || 'tmpfs_v1' }}"
        )
        self.assertEqual(focused_step["env"]["PLATFORM_SCRATCH_BACKEND"], backend_expression)
        self.assertIn('PLATFORM_SCRATCH_BACKEND="$PLATFORM_SCRATCH_BACKEND"', focused_step["run"])

        def effective_backend(event: str, proof_mode: str, ref: str, requested: str) -> str:
            if (
                event == "workflow_dispatch"
                and proof_mode == "standard"
                and ref != "refs/heads/dev"
                and requested == "disk_ext4_image_v1"
            ):
                return "disk_ext4_image_v1"
            return "tmpfs_v1"

        for event, proof_mode, ref, requested, expected_backend in (
            ("workflow_dispatch", "standard", "refs/heads/feature/probe", "disk_ext4_image_v1", "disk_ext4_image_v1"),
            ("workflow_dispatch", "standard", "refs/heads/feature/probe", "tmpfs_v1", "tmpfs_v1"),
            ("workflow_dispatch", "standard", "refs/heads/dev", "disk_ext4_image_v1", "tmpfs_v1"),
            ("workflow_dispatch", "baseline-runtime", "refs/heads/feature/probe", "disk_ext4_image_v1", "tmpfs_v1"),
            ("push", "standard", "refs/heads/dev", "disk_ext4_image_v1", "tmpfs_v1"),
            ("pull_request", "standard", "refs/pull/12/merge", "disk_ext4_image_v1", "tmpfs_v1"),
        ):
            with self.subTest(event=event, proof_mode=proof_mode, ref=ref):
                self.assertEqual(
                    effective_backend(event, proof_mode, ref, requested), expected_backend
                )
        self.assertNotIn("continue-on-error", focused_step)
        focused_cleanup = next(
            step for step in privileged_steps
            if step.get("name") == "Remove only the focused synthetic reports before its full shard"
        )
        self.assertEqual(focused_cleanup["if"], "${{ steps.synthetic_restore_first.outcome == 'success' }}")
        self.assertIn(
            "synthetic-restore-diagnostic.json",
            focused_cleanup["run"],
        )
        self.assertIn(
            "synthetic-restore-diagnostic-failure.json",
            focused_cleanup["run"],
        )
        self.assertLess(privileged_steps.index(focused_step), privileged_steps.index(focused_cleanup))
        full_step = next(
            step for step in privileged_steps
            if step.get("name") == "Run serial privileged catalog shard exactly once as root"
        )
        self.assertLess(privileged_steps.index(focused_cleanup), privileged_steps.index(full_step))
        self.assertIn("success()", full_step["if"])
        self.assertIn("steps.synthetic_restore_first.outcome != 'failure'", full_step["if"])
        self.assertIn("platform_verify.py backend-privileged", full_step["run"])
        self.assertEqual(full_step["env"]["PLATFORM_SCRATCH_BACKEND"], backend_expression)
        self.assertIn('PLATFORM_SCRATCH_BACKEND="$PLATFORM_SCRATCH_BACKEND"', full_step["run"])
        self.assertIn("--shard '$BACKEND_PRIVILEGED_SHARD'", full_step["run"])
        self.assertIn("backend-privileged-$BACKEND_PRIVILEGED_SHARD/manifest.json", full_step["run"])
        self.assertIn("backend-privileged-$BACKEND_PRIVILEGED_SHARD/summary.json", full_step["run"])
        self.assertIn("Upload backend privileged shard manifests", privileged_body)
        self.assertNotIn("continue-on-error", full_step)
        self.assertEqual(
            sum(step.get("name") == "Upload backend privileged shard manifests and synthetic restore diagnostics" for step in privileged_steps),
            1,
        )
        upload_step = next(
            step for step in privileged_steps
            if step.get("name") == "Upload backend privileged shard manifests and synthetic restore diagnostics"
        )
        self.assertEqual(upload_step["if"], "${{ always() }}")
        self.assertGreater(privileged_steps.index(upload_step), privileged_steps.index(full_step))
        restore_test = next(
            case for case in discover_test_cases()
            if case.module == "test_platform_backup_restore_drill"
            and case.method_name == "test_isolated_restore_signal_cleanup_under_root"
        )
        self.assertEqual(restore_test.contour, "backend-privileged")
        self.assertNotIn(restore_test.test_id, INTENTIONAL_SKIP_IDS)
        self.assertIn("backend-privileged", workflow)
        self.assertIn("Verify every backend component result and catalog union", workflow)
        self.assertIn("--component-dir", workflow)
        duplicate_full_gate = workflow.replace(
            "            .venv_platform/bin/python tools/platform_verify.py backend-privileged \\\n",
            "            .venv_platform/bin/python tools/platform_verify.py backend-privileged \\\n"
            "            .venv_platform/bin/python tools/platform_verify.py backend-privileged \\\n",
            1,
        )
        self.assertTrue(
            any(
                "backend job backend-privileged must invoke backend-privileged exactly once" in issue
                for issue in _backend_workflow_issues(duplicate_full_gate)
            )
        )
        resumable_full_gate = workflow.replace(
            "      - name: Run serial privileged catalog shard exactly once as root\n",
            "      - name: Run serial privileged catalog shard exactly once as root\n"
            "        continue-on-error: true\n",
            1,
        )
        self.assertTrue(
            any(
                "backend job backend-privileged must not continue on error" in issue
                for issue in _backend_workflow_issues(resumable_full_gate)
            )
        )
        safe_environment = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
            ),
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }

        class FakeRedis:
            def __init__(self) -> None:
                self.keys = {b"purge-test-key"}
                self.ping_count = 0
                self.closed = False

            async def ping(self) -> bool:
                self.ping_count += 1
                return True

            async def flushdb(self) -> bool:
                self.keys.clear()
                return True

            async def dbsize(self) -> int:
                return len(self.keys)

            async def aclose(self) -> None:
                self.closed = True

        fake_redis = FakeRedis()
        with (
            self.synthetic_nonproduction_host(),
            patch.dict(os.environ, safe_environment, clear=True),
            patch(
                "redis.asyncio.from_url",
                return_value=fake_redis,
            ) as from_url,
        ):
            _require_redis_db15_ready(contour="backend-privileged")
            _teardown_privileged_redis_resource()
        self.assertEqual(from_url.call_count, 2)
        self.assertEqual(
            from_url.call_args_list[0].args,
            ("redis://127.0.0.1:6379/15",),
        )
        self.assertEqual(from_url.call_args_list[0].kwargs, {"decode_responses": False})
        self.assertEqual(fake_redis.ping_count, 2)
        self.assertEqual(fake_redis.keys, set())
        self.assertTrue(fake_redis.closed)

        invalid_redis_environment = {
            **safe_environment,
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/0",
        }
        imported.clear()
        with (
            self.synthetic_nonproduction_host(),
            patch.dict(os.environ, invalid_redis_environment, clear=True),
            patch("builtins.__import__", side_effect=recording_import),
        ):
            with self.assertRaises(SystemExit):
                _require_redis_db15_ready(contour="backend-privileged")
            with self.assertRaises(RuntimeError):
                _teardown_privileged_redis_resource()
        self.assertFalse(any(name.startswith("redis") for name in imported))

        # The verifier resolves dotenv once and passes the same validated
        # mapping to both the child and post-timeout Redis cleanup. A file
        # value takes precedence over an inherited value, matching the shell
        # runner, while invalid file content blocks before process creation.
        with tempfile.TemporaryDirectory(prefix="platform-privileged-env-") as temp_dir:
            env_path = Path(temp_dir) / ".env.platform"
            env_path.write_text(
                "PLATFORM_ENVIRONMENT=test\n"
                "PLATFORM_DB_SCHEMA=platform\n"
                "PLATFORM_DATABASE_URL=postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test\n"
                "PLATFORM_REDIS_URL=redis://127.0.0.1:6379/15\n",
                encoding="utf-8",
            )
            env_path.chmod(0o600)
            inherited = {
                "PLATFORM_ENV_FILE": str(env_path),
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_DATABASE_URL": (
                    "postgresql+asyncpg://u:p@remote.invalid:5432/platformdb_test"
                ),
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/0",
                "GITHUB_ACTIONS": "true",
                "RUNNER_OS": "Linux",
                "RUNNER_ENVIRONMENT": "github-hosted",
            }
            checkout_root = Path(temp_dir) / "checkout"
            pinned_python = checkout_root / ".venv_platform/bin/python"
            pinned_python.parent.mkdir(parents=True)
            pinned_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            pinned_python.chmod(0o755)

            def fake_tool(name: str) -> str:
                return str(checkout_root / "tools" / name)

            observed: dict[str, object] = {}
            progress_capture = {"mode": "none"}

            def capture_run(label: str, command: object, **kwargs: object) -> int:
                observed["label"] = label
                observed["command"] = command
                observed["kwargs"] = kwargs
                callback = kwargs.get("timeout_cleanup")
                self.assertTrue(callable(callback))
                diagnostic = kwargs.get("timeout_diagnostic")
                mode = progress_capture["mode"]
                if mode != "none":
                    self.assertIsInstance(command, list)
                    assert isinstance(command, list)
                    self.assertIn("--progress", command)
                    progress_path = Path(command[command.index("--progress") + 1])
                    if "--summary" in command:
                        orphan_temp = progress_path.parent / f".{progress_path.name}.orphan.tmp"
                        orphan_temp.write_text("partial", encoding="ascii")
                        orphan_temp.chmod(0o600)
                        unrelated_sibling = progress_path.parent / "keep-unrelated.txt"
                        unrelated_sibling.write_text("keep", encoding="ascii")
                        unrelated_sibling.chmod(0o600)
                        observed["orphan_temp"] = orphan_temp
                        observed["unrelated_sibling"] = unrelated_sibling
                    cases = sorted(
                        cases_for_contour("backend-privileged"),
                        key=lambda case: case.test_id,
                    )
                    expected_ids = [case.test_id for case in cases]
                    active_test_id = expected_ids[1]
                    if mode == "invalid":
                        active_test_id = expected_ids[0]
                    _write_progress_json(
                        progress_path,
                        {
                            "schema": 1,
                            "contour": "backend-privileged",
                            "status": "diagnostic_only",
                            "execution_complete": False,
                            "selected_count": len(expected_ids),
                            "expected_ids": expected_ids,
                            "completed_timings": [
                                {
                                    "test_id": expected_ids[0],
                                    "duration_ms": 12.5,
                                    "outcome": "passed",
                                }
                            ],
                            "active_test_id": active_test_id,
                        },
                    )
                    observed["progress_path"] = progress_path
                    self.assertTrue(callable(diagnostic))
                    diagnostic()
                    callback()
                    return 124
                callback()
                return 0

            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ) as cleanup,
            ):
                self.assertEqual(dispatch("release-runtime"), 0)
            kwargs = observed["kwargs"]
            assert isinstance(kwargs, dict)
            child_env = kwargs["env"]
            self.assertIsInstance(child_env, dict)
            assert isinstance(child_env, dict)
            self.assertEqual(
                child_env["PLATFORM_DATABASE_URL"],
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test",
            )
            self.assertEqual(
                observed["command"],
                [
                    str(pinned_python),
                    fake_tool("platform_test_runner.py"),
                    "--contour",
                    "backend-privileged",
                    "--component-id",
                    "release-runtime",
                    "--focused",
                    *RELEASE_RUNTIME_TEST_IDS,
                ],
            )
            self.assertEqual(kwargs["timeout_seconds"], 600)
            cleanup.assert_called_once_with(
                {
                    "platform_environment": "test",
                    "platform_database_url": (
                        "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
                    ),
                    "platform_db_schema": "platform",
                    "platform_redis_url": "redis://127.0.0.1:6379/15",
                }
            )
            observed.clear()
            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ) as cleanup,
            ):
                self.assertEqual(dispatch("backend-privileged"), 0)
            command = observed["command"]
            self.assertEqual(
                command[:4],
                [
                    str(pinned_python),
                    fake_tool("platform_test_runner.py"),
                    "--contour",
                    "backend-privileged",
                ],
            )
            self.assertEqual(command[4], "--progress")
            self.assertEqual(len(command), 6)
            backend_kwargs = observed["kwargs"]
            assert isinstance(backend_kwargs, dict)
            self.assertEqual(backend_kwargs["env"]["PLATFORM_DATABASE_URL"], safe_environment["PLATFORM_DATABASE_URL"])
            cleanup.assert_called_once_with(
                {
                    "platform_environment": "test",
                    "platform_database_url": safe_environment["PLATFORM_DATABASE_URL"],
                    "platform_db_schema": "platform",
                    "platform_redis_url": "redis://127.0.0.1:6379/15",
                }
            )

            observed.clear()
            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ) as cleanup,
            ):
                self.assertEqual(
                    dispatch(
                        "backend-privileged",
                        ["--", "--focused", "tests.synthetic.Owner.test_case"],
                    ),
                    0,
                )
            command = observed["command"]
            self.assertEqual(command[0], str(pinned_python))
            self.assertEqual(
                command[4:6],
                ["--focused", "tests.synthetic.Owner.test_case"],
            )
            self.assertEqual(command[6], "--progress")
            self.assertEqual(len(command), 8)
            backend_kwargs = observed["kwargs"]
            assert isinstance(backend_kwargs, dict)
            self.assertEqual(backend_kwargs["timeout_seconds"], CONTOUR_TIMEOUT_SECONDS["backend-privileged"])
            cleanup.assert_called_once()

            progress_capture["mode"] = "valid"
            timeout_stderr = io.StringIO()
            with (
                redirect_stderr(timeout_stderr),
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ) as cleanup,
            ):
                self.assertEqual(dispatch("backend-privileged"), 124)
            progress_command = observed["command"]
            assert isinstance(progress_command, list)
            progress_path = Path(
                progress_command[progress_command.index("--progress") + 1]
            )
            progress_cases = sorted(
                cases_for_contour("backend-privileged"),
                key=lambda case: case.test_id,
            )
            self.assertIn(
                f"selected={len(progress_cases)} completed=1 "
                f"active_test_id={progress_cases[1].test_id} "
                f"last_completed_test_id={progress_cases[0].test_id}",
                timeout_stderr.getvalue(),
            )
            self.assertNotIn("duration_ms", timeout_stderr.getvalue())
            self.assertFalse(progress_path.exists())
            self.assertFalse(progress_path.parent.exists())
            cleanup.assert_called_once()

            progress_capture["mode"] = "invalid"
            unavailable_stderr = io.StringIO()
            with (
                redirect_stderr(unavailable_stderr),
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ),
            ):
                self.assertEqual(dispatch("backend-privileged"), 124)
            invalid_progress_path = observed["progress_path"]
            self.assertIsInstance(invalid_progress_path, Path)
            assert isinstance(invalid_progress_path, Path)
            self.assertIn(
                "backend-privileged progress=unavailable",
                unavailable_stderr.getvalue(),
            )
            self.assertFalse(invalid_progress_path.exists())
            self.assertFalse(invalid_progress_path.parent.exists())

            progress_capture["mode"] = "valid"
            explicit_summary = (
                checkout_root / "ci-backend" / "backend-privileged" / "summary.json"
            )
            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ),
            ):
                self.assertEqual(
                    dispatch(
                        "backend-privileged",
                        ["--summary", str(explicit_summary)],
                    ),
                    124,
                )
            explicit_progress_path = observed["progress_path"]
            self.assertIsInstance(explicit_progress_path, Path)
            assert isinstance(explicit_progress_path, Path)
            self.assertTrue(explicit_progress_path.is_file())
            self.assertEqual(
                stat.S_IMODE(explicit_progress_path.stat().st_mode),
                0o600,
            )
            self.assertEqual(
                json.loads(explicit_progress_path.read_text(encoding="utf-8"))["status"],
                "diagnostic_only",
            )
            orphan_temp = observed["orphan_temp"]
            unrelated_sibling = observed["unrelated_sibling"]
            self.assertIsInstance(orphan_temp, Path)
            self.assertIsInstance(unrelated_sibling, Path)
            assert isinstance(orphan_temp, Path)
            assert isinstance(unrelated_sibling, Path)
            self.assertFalse(orphan_temp.exists())
            self.assertTrue(unrelated_sibling.is_file())

            progress_capture["mode"] = "invalid"
            invalid_summary = (
                checkout_root / "ci-backend" / "backend-privileged" / "invalid-summary.json"
            )
            with (
                redirect_stderr(io.StringIO()),
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run", side_effect=capture_run),
                patch(
                    "tools.platform_test_catalog.test_executable_requirement_issues",
                    return_value=[],
                ),
                patch(
                    "tools.platform_verify._cleanup_timed_out_backend_privileged_resources"
                ),
            ):
                self.assertEqual(
                    dispatch(
                        "backend-privileged",
                        ["--summary", str(invalid_summary)],
                    ),
                    124,
                )
            invalid_explicit_path = observed["progress_path"]
            invalid_orphan_temp = observed["orphan_temp"]
            self.assertIsInstance(invalid_explicit_path, Path)
            self.assertIsInstance(invalid_orphan_temp, Path)
            assert isinstance(invalid_explicit_path, Path)
            assert isinstance(invalid_orphan_temp, Path)
            self.assertFalse(invalid_explicit_path.exists())
            self.assertFalse(invalid_orphan_temp.exists())
            self.assertTrue(unrelated_sibling.is_file())

            pinned_python.chmod(0o600)
            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run") as child_run,
            ):
                with self.assertRaisesRegex(VerificationError, "Python runtime is unavailable"):
                    dispatch("backend-privileged")
            child_run.assert_not_called()
            pinned_python.chmod(0o755)

            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._tool", side_effect=fake_tool),
                patch("tools.platform_verify._run") as child_run,
            ):
                with self.assertRaises(VerificationError):
                    dispatch("backend-privileged", ["--unknown"])
            child_run.assert_not_called()

            with (
                patch.dict(
                    os.environ,
                    {
                        "PLATFORM_ENV_FILE": str(env_path),
                        "PLATFORM_TEST_AGGREGATE_ONLY": "1",
                        "PLATFORM_PYTHON_BIN": "",
                        **safe_environment,
                    },
                    clear=True,
                ),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
                patch("tools.platform_verify._run") as child_run,
            ):
                aggregate_env, aggregate_settings = _validated_privileged_environment()
                self.assertEqual(aggregate_env["PLATFORM_PYTHON_BIN"], "/usr/bin/python3")
                self.assertEqual(_privileged_runner_python(aggregate_env), "/usr/bin/python3")
                self.assertEqual(
                    aggregate_settings["platform_redis_url"],
                    "redis://127.0.0.1:6379/15",
                )
            ci_venv = checkout_root / ".cache" / "platform-ci-venv"
            ci_python = ci_venv / "bin" / "python"
            ci_python.parent.mkdir(parents=True)
            ci_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            ci_python.chmod(0o755)
            with (
                patch.dict(
                    os.environ,
                    {
                        "PLATFORM_ENV_FILE": str(env_path),
                        "PLATFORM_CI_VENV_DIR": ".cache/platform-ci-venv",
                        "PLATFORM_PYTHON_BIN": "/untrusted/ignored/python",
                        **safe_environment,
                    },
                    clear=True,
                ),
                patch("tools.platform_verify.PLATFORM_ROOT", checkout_root),
            ):
                ci_env, _ = _validated_privileged_environment()
                self.assertEqual(ci_env["PLATFORM_CI_VENV_DIR"], str(ci_venv))
                self.assertEqual(ci_env["PLATFORM_PYTHON_BIN"], str(ci_python))
                self.assertEqual(_privileged_runner_python(ci_env), str(ci_python))
            external_venv = Path(tempfile.mkdtemp(prefix="platform-ci-venv-outside-"))
            escaping_link = checkout_root / ".cache" / "escaping-ci-venv"
            escaping_link.symlink_to(external_venv, target_is_directory=True)
            with patch.dict(
                os.environ,
                {
                    "PLATFORM_ENV_FILE": str(env_path),
                    "PLATFORM_CI_VENV_DIR": ".cache/escaping-ci-venv",
                    **safe_environment,
                },
                clear=True,
            ), patch("tools.platform_verify.PLATFORM_ROOT", checkout_root):
                with self.assertRaisesRegex(
                    VerificationError,
                    "PLATFORM_CI_VENV_DIR must resolve to an existing venv under the platform root",
                ):
                    _validated_privileged_environment()
            external_venv_python = external_venv / "bin" / "python"
            with self.assertRaisesRegex(
                VerificationError, "pinned test Python runtime is unavailable"
            ):
                _privileged_runner_python(
                    {"PLATFORM_PYTHON_BIN": str(external_venv_python)}
                )
            escaping_link.unlink()
            external_venv.rmdir()
            with (
                patch.dict(
                    os.environ,
                    {"PLATFORM_ENV_FILE": str(env_path)},
                    clear=True,
                ),
                patch("tools.platform_verify.os.geteuid", return_value=1000),
                patch("tools.platform_verify._run") as child_run,
            ):
                with self.assertRaisesRegex(VerificationError, "root test user"):
                    dispatch("release-runtime")
            child_run.assert_not_called()

            env_path.write_text(
                "PLATFORM_ENVIRONMENT=test\n"
                "PLATFORM_DB_SCHEMA=platform\n"
                "PLATFORM_DATABASE_URL=postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test\n"
                "PLATFORM_REDIS_URL=redis://127.0.0.1:6379/0\n",
                encoding="utf-8",
            )
            with (
                patch.dict(os.environ, inherited, clear=True),
                patch("tools.platform_verify._require_backend_privileged_root"),
                patch("tools.platform_verify._run") as child_run,
            ):
                with self.assertRaises(VerificationError):
                    dispatch("release-runtime")
            child_run.assert_not_called()

        safe_resource_settings = {
            "platform_environment": "test",
            "platform_database_url": safe_environment["PLATFORM_DATABASE_URL"],
            "platform_db_schema": "platform",
            "platform_redis_url": "redis://127.0.0.1:6379/15",
        }
        invalid_resource_settings = {
            **safe_resource_settings,
            "platform_redis_url": "redis://127.0.0.1:6379/0",
        }
        imported.clear()
        with (
            self.synthetic_nonproduction_host(),
            patch.dict(os.environ, safe_environment, clear=True),
            patch("builtins.__import__", side_effect=recording_import),
        ):
            with self.assertRaises(RuntimeError):
                _teardown_privileged_redis_resource(invalid_resource_settings)
        self.assertFalse(any(name.startswith("redis") for name in imported))

        lock_events: list[str] = []

        @contextmanager
        def parent_resource_lock(contour: str):
            lock_events.append(f"lock:{contour}:enter")
            try:
                yield
            finally:
                lock_events.append(f"lock:{contour}:exit")

        with (
            patch.dict(os.environ, safe_environment, clear=True),
            patch(
                "tools.platform_verification_lock.verification_resource_lock",
                side_effect=parent_resource_lock,
            ) as parent_lock,
            patch(
                "tools.platform_test_runner._teardown_privileged_redis_resource",
                side_effect=lambda _settings: lock_events.append("redis-db15-teardown"),
            ) as parent_teardown,
        ):
            _cleanup_timed_out_backend_privileged_resources(safe_resource_settings)
        parent_lock.assert_called_once_with("backend-privileged")
        parent_teardown.assert_called_once_with(safe_resource_settings)
        self.assertEqual(
            lock_events,
            [
                "lock:backend-privileged:enter",
                "redis-db15-teardown",
                "lock:backend-privileged:exit",
            ],
        )

        lock_events.clear()
        imported.clear()
        with (
            patch.dict(os.environ, invalid_redis_environment, clear=True),
            patch(
                "tools.platform_verification_lock.verification_resource_lock",
                side_effect=parent_resource_lock,
            ),
            patch("builtins.__import__", side_effect=recording_import),
        ):
            with self.assertRaises(RuntimeError):
                _cleanup_timed_out_backend_privileged_resources(
                    invalid_resource_settings
                )
        self.assertEqual(lock_events, ["lock:backend-privileged:enter", "lock:backend-privileged:exit"])
        self.assertFalse(any(name.startswith("redis") for name in imported))

        with (
            self.synthetic_nonproduction_host(),
            patch.dict(os.environ, safe_environment, clear=True),
            patch(
                "tools.platform_test_runner.verification_resource_lock",
                return_value=nullcontext(),
            ) as resource_lock,
            patch("tools.platform_test_runner._select_cases", return_value=()),
            patch(
                "tools.platform_test_runner._load_suite",
                return_value=unittest.TestSuite(),
            ),
            patch("tools.platform_test_runner._require_root_identity"),
            patch("tools.platform_test_runner._require_redis_db15_ready") as runner_preflight,
            patch("tools.platform_test_runner._teardown_privileged_redis_resource") as runner_cleanup,
            patch("builtins.print"),
        ):
            self.assertEqual(
                test_runner_main(["--contour", "backend-privileged", "--focused", "probe"]),
                0,
            )
        resource_lock.assert_called_once_with("backend-privileged")
        runner_preflight.assert_called_once_with(contour="backend-privileged")
        runner_cleanup.assert_called_once_with()

    def test_db_free_contour_validates_without_resource_calls(self) -> None:
        safe_environment = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test",
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }
        with (
            patch.dict(os.environ, safe_environment, clear=True),
            patch("tools.platform_test_runner._require_integration_resources_ready") as preflight,
            patch("tools.platform_test_runner._teardown_test_resources") as teardown,
            patch("builtins.print"),
        ):
            self.assertEqual(
                test_runner_main(["--contour", "backend-unit", "--list"]),
                0,
            )
        preflight.assert_not_called()
        teardown.assert_not_called()

        class ProgressCase(unittest.TestCase):
            def test_visible_progress(self) -> None:
                self.assertTrue(True)

        progress_test = ProgressCase("test_visible_progress")
        catalog_case = CatalogTestCase(
            test_id=progress_test.id(),
            module=ProgressCase.__module__,
            class_name="ProgressCase",
            method_name="test_visible_progress",
            line=1,
            is_async=False,
            contour=VERIFICATION_CONTOUR,
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, safe_environment, clear=True),
            patch("tools.platform_test_runner._select_cases", return_value=(catalog_case,)),
            patch(
                "tools.platform_test_runner._load_suite",
                return_value=unittest.TestSuite((progress_test,)),
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            self.assertEqual(
                test_runner_main(
                    ["--contour", "verification-contract", "--focused", catalog_case.test_id]
                ),
                0,
            )
        self.assertIn("test_visible_progress", stderr.getvalue())

    def test_privileged_contour_blocks_non_root_before_loading_tests_or_resources(self) -> None:
        """A non-root privileged launch must fail before unittest/resource imports."""

        repo_root = Path(__file__).resolve().parents[2]
        # This contract launches a non-root child; the private task scratch
        # parent would hide the fixture despite these directory modes.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            root = Path(directory)
            # Keep this probe runnable when the test itself is root-owned (for
            # example in a local container): the non-root child must be able to
            # traverse an accessible synthetic checkout, while the catalog
            # still sees the complete AST test inventory.
            synthetic_platform = root / "platform"
            synthetic_tools = synthetic_platform / "tools"
            synthetic_tests = synthetic_platform / "tests"
            synthetic_tools.mkdir(parents=True)
            synthetic_tests.mkdir()
            for name in (
                "platform_test_catalog.py",
                "platform_test_runner.py",
                "platform_verification_lock.py",
            ):
                destination = synthetic_tools / name
                shutil.copy2(repo_root / "platform/tools" / name, destination)
                destination.chmod(0o755)
            for source in (repo_root / "platform/tests").glob("test_*.py"):
                destination = synthetic_tests / source.name
                shutil.copy2(source, destination)
                destination.chmod(0o644)
            root.chmod(0o755)
            synthetic_platform.chmod(0o755)
            synthetic_tools.chmod(0o755)
            synthetic_tests.chmod(0o755)

            marker_dir = root / "markers"
            marker_dir.mkdir(mode=0o733)
            marker_dir.chmod(0o733)
            marker = marker_dir / "imported"
            probe = root / "probe.py"
            runner = synthetic_tools / "platform_test_runner.py"
            probe.write_text(
                "import builtins\n"
                "from pathlib import Path\n"
                "import runpy\n"
                "import sys\n"
                f"marker = Path({str(marker)!r})\n"
                "real_import = builtins.__import__\n"
                "def record_import(name, *args, **kwargs):\n"
                "    if name == 'tests' or name.startswith('tests.') or name.split('.')[0] in {'sqlalchemy', 'redis', 'asyncpg', 'psycopg', 'platform_verify'}:\n"
                "        marker.write_text(name, encoding='utf-8')\n"
                "    return real_import(name, *args, **kwargs)\n"
                "builtins.__import__ = record_import\n"
                "import tools.platform_verification_lock as verification_lock\n"
                f"verification_lock.LOCK_PATH = Path({str(root / 'missing-global.lock')!r})\n"
                f"sys.argv = [{str(runner)!r}, '--contour', 'backend-privileged', '--quiet']\n"
                "runpy.run_path(str(sys.argv[0]), run_name='__main__')\n",
                encoding="utf-8",
            )
            probe.chmod(0o644)

            environment = {
                **os.environ,
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_DATABASE_URL": (
                    "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
                ),
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
                "PYTHONPATH": os.pathsep.join((str(root), str(synthetic_platform))),
                "XDG_RUNTIME_DIR": "",
            }
            if os.geteuid() == 0:
                launcher = [
                    _trusted_runuser(),
                    "-u",
                    "nobody",
                    "--",
                    "/usr/bin/python3",
                    str(probe),
                ]
            else:
                launcher = [sys.executable, str(probe)]
            blocked = subprocess.run(
                launcher,
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertIn("backend-privileged requires the root test user", blocked.stderr)
            self.assertFalse(
                marker.exists(),
                "non-root preflight imported tests/resources: "
                + (marker.read_text() if marker.exists() else "<unknown>"),
            )
            for contour in ("backend", "backend-integration", "backend-privileged"):
                with self.subTest(contour=contour):
                    with (
                        patch("tools.platform_test_runner.os.geteuid", return_value=1234),
                        patch("tools.platform_test_runner._require_test_environment") as validator,
                        patch("tools.platform_test_runner.verification_resource_lock") as lock,
                    ):
                        with self.assertRaisesRegex(
                            SystemExit,
                            rf"LOCAL GATE BLOCKED: {contour} requires the root test user",
                        ):
                            test_runner_main(["--contour", contour, "--list"])
                    validator.assert_not_called()
                    lock.assert_not_called()

    def test_aggregate_only_workflow_env_reaches_runner_boundary(self) -> None:
        """The aggregate job must provide every value the pure validator requires."""

        repo_root = Path(__file__).resolve().parents[2]
        workflow = (repo_root / ".github/workflows/platform-security.yml").read_text(
            encoding="utf-8"
        )
        aggregate_block = re.search(
            r"^  backend:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(aggregate_block)
        assert aggregate_block is not None
        aggregate_env = {
            name: value.strip().strip('"')
            for name, value in re.findall(
                r"^      (PLATFORM_(?:ENVIRONMENT|DATABASE_URL|DB_SCHEMA|REDIS_URL)):\s*(.+)$",
                aggregate_block.group("body"),
                re.MULTILINE,
            )
        }
        self.assertEqual(
            aggregate_env,
            {
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DATABASE_URL": (
                    "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/"
                    "platformdb_test"
                ),
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
            },
        )

        runner = repo_root / "platform/tools/platform_run_tests.sh"
        with tempfile.TemporaryDirectory() as directory:
            missing_env_file = str(Path(directory) / "missing.env")
            base_environment = os.environ.copy()
            base_environment.update(
                {
                    **aggregate_env,
                    "PLATFORM_ENV_FILE": missing_env_file,
                    "PLATFORM_PYTHON_BIN": "/usr/bin/python3",
                    "PLATFORM_TEST_AGGREGATE_ONLY": "1",
                }
            )
            command = [
                str(runner),
                "--contour",
                "backend",
                "--component-dir",
                str(Path(directory) / "missing-components"),
            ]
            valid = subprocess.run(
                command,
                cwd=repo_root / "platform",
                env=base_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertNotEqual(valid.returncode, 0)
            self.assertIn("backend component result directory is unavailable", valid.stderr)

            for missing_name in ("PLATFORM_DB_SCHEMA", "PLATFORM_REDIS_URL"):
                with self.subTest(missing_name=missing_name):
                    incomplete_environment = dict(base_environment)
                    incomplete_environment.pop(missing_name)
                    blocked = subprocess.run(
                        command,
                        cwd=repo_root / "platform",
                        env=incomplete_environment,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=20,
                    )
                    self.assertNotEqual(blocked.returncode, 0)
                    self.assertIn("LOCAL GATE BLOCKED", blocked.stderr)
                    self.assertIn(missing_name, blocked.stderr)

    def test_canonical_test_runner_honors_explicit_ci_venv_dir(self) -> None:
        """The documented locked CI venv reaches the canonical shell runner."""

        source_platform_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(
            prefix="platform-ci-venv-runner-", dir="/tmp"
        ) as directory:
            temp_root = Path(directory)
            platform_root = temp_root / "platform"
            tools_root = platform_root / "tools"
            tools_root.mkdir(parents=True)
            for name in ("platform_run_tests.sh", "platform_runtime_common.sh"):
                shutil.copy2(source_platform_root / "tools" / name, tools_root / name)
            runner = tools_root / "platform_run_tests.sh"
            ci_venv = platform_root / "ci-venv"
            fake_python = ci_venv / "bin" / "python"
            fake_python.parent.mkdir(parents=True)
            fake_python.write_text(
                "#!/bin/sh\nprintf '%s\\n' \"$0\" >> \"$PLATFORM_TEST_PYTHON_LOG\"\n"
                "exit 0\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            log_path = temp_root / "python-invocations.txt"
            env = os.environ.copy()
            # This contract deliberately tests the explicit CI-venv path;
            # isolate it from an outer aggregate-only gate invocation.
            env.pop("PLATFORM_TEST_AGGREGATE_ONLY", None)
            env.update(
                {
                    "PLATFORM_ENVIRONMENT": "test",
                    "PLATFORM_DATABASE_URL": (
                        "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/"
                        "platformdb_test"
                    ),
                    "PLATFORM_DB_SCHEMA": "platform",
                    "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
                    "PLATFORM_ENV_FILE": str(temp_root / "missing.env"),
                    "PLATFORM_CI_VENV_DIR": str(ci_venv.relative_to(platform_root)),
                    "PLATFORM_PYTHON_BIN": "/untrusted/ignored/python",
                    "PLATFORM_TEST_PYTHON_LOG": str(log_path),
                }
            )
            result = subprocess.run(
                [str(runner), "--contour", "backend", "--component-dir", str(temp_root / "components")],
                cwd=platform_root,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            invocations = log_path.read_text(encoding="utf-8").splitlines()
            self.assertGreaterEqual(len(invocations), 2)
            self.assertTrue(all(path == str(fake_python) for path in invocations))

            missing_venv = platform_root / "missing-python-venv"
            missing_venv.mkdir()
            blocked_env = dict(env)
            blocked_env["PLATFORM_CI_VENV_DIR"] = str(
                missing_venv.relative_to(platform_root)
            )
            blocked = subprocess.run(
                [str(runner), "--contour", "backend"],
                cwd=platform_root,
                env=blocked_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertEqual(blocked.returncode, 127)
            self.assertIn("LOCAL GATE BLOCKED: pinned CI Python runtime is unavailable", blocked.stderr)

    def test_shared_resource_lock_excludes_migration_and_integration(self) -> None:
        """A local migration cannot reset resources during integration tests."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o755)
            lock_path = root / "platformdb-test.lock"
            lock_path.touch(mode=LOCK_FILE_MODE)
            lock_path.chmod(LOCK_FILE_MODE)
            if os.geteuid() != 0:
                # A non-root test process cannot manufacture the root-owned
                # production identity.  Prove the validator fails on owner
                # before attempting to exercise flock instead of weakening it.
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(VerificationLockError, "wrong owner"):
                        with verification_resource_lock("backend-integration"):
                            pass
                return
            holder_code = """
from pathlib import Path
import sys
import tools.platform_verification_lock as lock
lock.LOCK_PATH = Path(sys.argv[1])
with lock.verification_resource_lock("backend-integration"):
    print("ready", flush=True)
    sys.stdin.readline()
"""
            with _lock_holder(
                [sys.executable, "-c", holder_code, str(lock_path)],
                cwd=Path(__file__).resolve().parents[1],
            ):
                contender_code = """
from pathlib import Path
import sys
import tools.platform_verification_lock as lock
lock.LOCK_PATH = Path(sys.argv[1])
try:
    with lock.verification_resource_lock("migration"):
        raise SystemExit("migration unexpectedly entered integration contour")
except lock.VerificationLockError as exc:
    print(exc)
    raise SystemExit(75)
"""
                contender = subprocess.run(
                    [sys.executable, "-c", contender_code, str(lock_path)],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(contender.returncode, 75, contender.stderr)
                self.assertIn("contention", contender.stdout)
                self.assertEqual(lock_path.read_text(encoding="utf-8"), "")
            for command, error in (
                ([str(root / "missing")], FileNotFoundError),
                ([sys.executable, "-c", "print('rea', flush=True)"], RuntimeError),
            ):
                with self.subTest(command=command[0]):
                    with self.assertRaises(error), _lock_holder(command, cwd=root):
                        pass
            ignored_term = "import signal,sys,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); sys.stdin.readline(); time.sleep(60)"
            with self.assertRaises(AssertionError), _lock_holder(
                [sys.executable, "-c", ignored_term], cwd=root
            ):
                raise AssertionError("body failure")

    def test_shared_resource_lock_rejects_wrong_mode_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o755)
            lock_path = root / "platformdb-test.lock"
            lock_path.touch(mode=0o600)
            if os.geteuid() != 0:
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(VerificationLockError, "wrong owner"):
                        with verification_resource_lock("migration"):
                            pass
                return
            with self.assertRaisesRegex(VerificationLockError, "mode is unsafe"):
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with verification_resource_lock("migration"):
                        pass
            lock_path.chmod(LOCK_FILE_MODE)
            link = root / "unsafe.lock"
            link.symlink_to(lock_path)
            with patch("tools.platform_verification_lock.LOCK_PATH", link):
                with self.assertRaises(VerificationLockError):
                    with verification_resource_lock("migration"):
                        pass

    def test_global_lock_serializes_root_and_non_root_on_same_inode(self) -> None:
        # The lock holder runs as nobody and needs to traverse this fixture.
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            root = Path(directory)
            root.chmod(0o755)
            lock_path = root / "platformdb-test.lock"
            lock_path.touch(mode=LOCK_FILE_MODE)
            lock_path.chmod(LOCK_FILE_MODE)
            if os.geteuid() != 0:
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(VerificationLockError, "wrong owner"):
                        with verification_resource_lock("backend-integration"):
                            pass
                return
            module_dir = root / "module"
            module_dir.mkdir(mode=0o755)
            module_dir.chmod(0o755)
            package_dir = module_dir / "tools"
            package_dir.mkdir(mode=0o755)
            package_dir.chmod(0o755)
            init_file = package_dir / "__init__.py"
            init_file.write_text("", encoding="utf-8")
            init_file.chmod(0o644)
            lock_module = package_dir / "platform_verification_lock.py"
            lock_module.write_bytes(
                Path(__file__).resolve().parents[1].joinpath(
                    "tools/platform_verification_lock.py"
                ).read_bytes()
            )
            lock_module.chmod(0o644)
            holder_code = """
from pathlib import Path
import sys
import tools.platform_verification_lock as lock
lock.LOCK_PATH = Path(sys.argv[1])
with lock.verification_resource_lock("backend-integration"):
    info = lock.os.stat(lock.LOCK_PATH, follow_symlinks=False)
    print(f"ready:{info.st_dev}:{info.st_ino}", flush=True)
    sys.stdin.readline()
"""
            with _lock_holder(
                [
                    _trusted_runuser(),
                    "-u",
                    "nobody",
                    "--",
                    "/usr/bin/python3",
                    "-c",
                    holder_code,
                    str(lock_path),
                ],
                cwd=module_dir,
                env={"PYTHONPATH": str(module_dir), "PATH": os.environ.get("PATH", "")},
            ) as holder:
                ready = holder.ready_line.decode("utf-8")
                self.assertTrue(ready.startswith("ready:"), ready)
                _tag, holder_device, holder_inode = ready.split(":")
                contender_code = """
from pathlib import Path
import sys
import tools.platform_verification_lock as lock
lock.LOCK_PATH = Path(sys.argv[1])
try:
    with lock.verification_resource_lock("migration"):
        raise SystemExit("root unexpectedly entered non-root contour")
except lock.VerificationLockError as exc:
    print(exc)
    raise SystemExit(75)
"""
                contender = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        contender_code,
                        str(lock_path),
                    ],
                    cwd=module_dir,
                    env={"PYTHONPATH": str(module_dir), "PATH": os.environ.get("PATH", "")},
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                self.assertEqual(contender.returncode, 75, contender.stderr)
                self.assertIn("contention", contender.stdout)
                current = os.stat(lock_path)
                self.assertEqual(int(holder_device), current.st_dev)
                self.assertEqual(int(holder_inode), current.st_ino)

    def test_global_lock_fails_closed_on_missing_or_unsafe_parent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            root.chmod(0o755)
            missing = root / "missing" / "platformdb-test.lock"
            if os.geteuid() != 0:
                parent = root / "non-root-parent"
                parent.mkdir(mode=0o755)
                parent.chmod(0o755)
                lock_path = parent / "platformdb-test.lock"
                lock_path.touch(mode=LOCK_FILE_MODE)
                lock_path.chmod(LOCK_FILE_MODE)
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(VerificationLockError, "wrong owner"):
                        with verification_resource_lock("migration"):
                            pass
                return
            with patch("tools.platform_verification_lock.LOCK_PATH", missing):
                with self.assertRaisesRegex(VerificationLockError, "LOCAL GATE BLOCKED"):
                    with verification_resource_lock("migration"):
                        pass

            parent = root / "secure-parent"
            parent.mkdir(mode=0o755)
            parent.chmod(0o755)
            lock_path = parent / "platformdb-test.lock"
            lock_path.touch(mode=LOCK_FILE_MODE)
            lock_path.chmod(LOCK_FILE_MODE)
            parent.chmod(0o775)
            with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                with self.assertRaisesRegex(VerificationLockError, "writable"):
                    with verification_resource_lock("migration"):
                        pass
            parent.chmod(0o755)
            if os.geteuid() == 0:
                os.chown(parent, 65534, 65534)
                with patch("tools.platform_verification_lock.LOCK_PATH", lock_path):
                    with self.assertRaisesRegex(VerificationLockError, "wrong owner"):
                        with verification_resource_lock("migration"):
                            pass
                os.chown(parent, 0, 0)
            link = root / "parent-link"
            link.symlink_to(parent, target_is_directory=True)
            linked_lock = link / "platformdb-test.lock"
            with patch("tools.platform_verification_lock.LOCK_PATH", linked_lock):
                with self.assertRaisesRegex(VerificationLockError, "not a directory"):
                    with verification_resource_lock("migration"):
                        pass

            # A parent replacement between the path check and open is a
            # security failure even when the leaf itself still looks valid.
            stable = root / "stable"
            stable.mkdir(mode=0o755)
            stable.chmod(0o755)
            stable_lock = stable / "platformdb-test.lock"
            stable_lock.touch(mode=LOCK_FILE_MODE)
            stable_lock.chmod(LOCK_FILE_MODE)
            with (
                patch("tools.platform_verification_lock.LOCK_PATH", stable_lock),
                patch(
                    "tools.platform_verification_lock._parent_chain",
                    side_effect=[((stable, 1, 2),), ((stable, 1, 3),)],
                ),
            ):
                with self.assertRaisesRegex(VerificationLockError, "identity changed"):
                    with verification_resource_lock("migration"):
                        pass

    def test_verification_lock_is_fixed_and_ignores_sudo_inheritance(self) -> None:
        with patch.dict(
            os.environ,
            {
                "XDG_RUNTIME_DIR": "/runner-controlled/runtime",
                "RUNNER_TEMP": "/runner-controlled/temp",
                "PLATFORM_VERIFICATION_RUNTIME_DIR": "/runner-controlled/override",
            },
            clear=False,
        ):
            self.assertEqual(default_lock_path(), LOCK_PATH)
            self.assertEqual(default_lock_path().parent, Path("/run/lock/oldsparky-platform-verification"))

    def test_root_provisioning_has_explicit_identity_and_mode(self) -> None:
        if os.geteuid() != 0:
            with self.assertRaisesRegex(VerificationLockError, "requires root"):
                provision_verification_lock()
            return
        path = provision_verification_lock()
        info = os.stat(path, follow_symlinks=False)
        parent = os.stat(path.parent, follow_symlinks=False)
        self.assertEqual(info.st_uid, 0)
        self.assertEqual(info.st_nlink, 1)
        self.assertEqual(info.st_mode & 0o777, LOCK_FILE_MODE)
        self.assertEqual(parent.st_uid, 0)
        self.assertEqual(parent.st_mode & 0o777, 0o755)

    def test_ci_root_contours_provision_effective_user_runtime_lock_root(self) -> None:
        workflow = (
            Path(__file__).resolve().parents[2] / ".github/workflows/platform-security.yml"
        ).read_text(encoding="utf-8")
        self.assertEqual(workflow.count("name: Provision fixed root-owned global verification lock"), 4)
        self.assertEqual(workflow.count("platform/tools/platform_verification_lock.py\" --provision"), 4)
        self.assertNotIn("RUNNER_TEMP/platform-verification-runtime", workflow)
        self.assertNotIn("PLATFORM_VERIFICATION_RUNTIME_DIR", workflow)
        self.assertNotIn("sudo install -d", workflow)
        self.assertNotIn("sudo -EH env XDG_RUNTIME_DIR= bash -lc", workflow)
        workflow_data = yaml.safe_load(workflow)
        self.assertEqual(workflow_data["jobs"]["backend-static"]["runs-on"], "ubuntu-latest")
        backend_static_checkout = next(
            step
            for step in workflow_data["jobs"]["backend-static"]["steps"]
            if step.get("uses", "").startswith("actions/checkout@")
        )
        self.assertEqual(
            backend_static_checkout.get("with", {}).get("fetch-depth"),
            0,
            "DB-free backend contracts require immutable pinned Git objects",
        )
        self.assertEqual(workflow_data["jobs"]["backend-integration"]["runs-on"], "ubuntu-latest")
        self.assertEqual(workflow_data["jobs"]["release-runtime"]["runs-on"], "ubuntu-latest")
        self.assertEqual(workflow_data["jobs"]["release-runtime-real"]["runs-on"], "ubuntu-latest")
        self.assertEqual(workflow_data["jobs"]["backend-privileged"]["runs-on"], "ubuntu-24.04")
        nginx_prerequisite = next(
            step
            for step in workflow_data["jobs"]["backend-privileged"]["steps"]
            if step.get("name") == "Install required Nginx integration-test executables"
        )
        self.assertIn(
            "python3 platform/tools/platform_playwright_apt_scope.py -- --install-ubuntu-packages nginx-core openssl",
            nginx_prerequisite["run"],
        )
        self.assertNotIn("sudo apt-get", nginx_prerequisite["run"])
        web_hermetic = workflow_data["jobs"]["web-hermetic"]
        web_build = workflow_data["jobs"]["web-hermetic-build"]
        web_core = workflow_data["jobs"]["web-hermetic-core"]
        web_smoke = workflow_data["jobs"]["web-hermetic-smoke"]
        self.assertEqual(web_hermetic["runs-on"], "ubuntu-24.04")
        self.assertEqual(web_hermetic["needs"][-3:], ["web-hermetic-build", "web-hermetic-core", "web-hermetic-smoke"])
        self.assertEqual(web_build["runs-on"], "ubuntu-24.04")
        self.assertEqual(web_core["runs-on"], "ubuntu-24.04")
        self.assertEqual(web_smoke["runs-on"], "ubuntu-24.04")
        self.assertEqual(
            web_build["steps"][3]["run"],
            "python3 tools/platform_verify.py web-hermetic",
        )
        self.assertEqual(web_build["steps"][3]["env"]["PLATFORM_WEB_HERMETIC_CI_MODE"], "build")
        self.assertIn("postgres", web_core["services"])
        self.assertIn("redis", web_core["services"])
        self.assertEqual(
            next(step for step in web_core["steps"] if step.get("name") == "Run serial auth lifecycle and isolated browser contours")["run"],
            "python3 tools/platform_verify.py web-hermetic",
        )
        self.assertEqual(set(web_smoke["strategy"]["matrix"]["include"][0]), {"shard", "projects"})
        self.assertEqual(
            [(row["shard"], row["projects"]) for row in web_smoke["strategy"]["matrix"]["include"]],
            [("desktop-mobile", "desktop,mobile-layout"), ("wide-tablet", "wide-1300,tablet-820")],
        )
        self.assertNotIn("services", web_smoke)
        self.assertIn("services", web_core)
        web_steps = web_core["steps"]
        webkit_dependency_step = next(
            step for step in web_steps
            if step.get("name") == "Install WebKit system dependencies for the pinned Playwright runner"
        )
        self.assertEqual(
            " ".join(webkit_dependency_step["run"].split()),
            "python3 platform/tools/platform_playwright_apt_scope.py -- platform/tools/platform_node.sh platform/apps/platform_web/node_modules/@playwright/test/cli.js install-deps webkit",
        )
        self.assertLess(
            next(i for i, step in enumerate(web_steps) if step.get("name") == "Install locked web dependencies"),
            web_steps.index(webkit_dependency_step),
        )
        self.assertLess(
            web_steps.index(webkit_dependency_step),
            next(i for i, step in enumerate(web_steps) if step.get("name") == "Run serial auth lifecycle and isolated browser contours"),
        )
        self.assertIn("platform-web-build-${{ github.run_id }}-${{ github.run_attempt }}", " ".join(str(step) for step in web_core["steps"]))
        self.assertIn("platform-web-build-${{ github.run_id }}-${{ github.run_attempt }}", " ".join(str(step) for step in web_smoke["steps"]))
        chromium_dependency_step = next(
            step for step in web_smoke["steps"] if step.get("name") == "Install pinned Chromium system dependencies"
        )
        self.assertEqual(
            " ".join(chromium_dependency_step["run"].split()),
            "python3 platform/tools/platform_playwright_apt_scope.py -- platform/tools/platform_node.sh platform/apps/platform_web/node_modules/@playwright/test/cli.js install-deps chromium",
        )
        self.assertEqual(
            next(step for step in web_smoke["steps"] if step.get("name") == "Run exact smoke project pair on isolated runner")["run"],
            "python3 tools/platform_verify.py web-hermetic",
        )
        self.assertEqual(
            next(step for step in web_smoke["steps"] if step.get("name") == "Run exact smoke project pair on isolated runner")["env"]["PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS"],
            "${{ matrix.projects }}",
        )
        web_ci = (Path(__file__).resolve().parents[1] / "tools" / "platform_web_hermetic_ci.sh").read_text(encoding="utf-8")
        self.assertIn('IFS=, read -r -a projects <<< "${PLATFORM_WEB_HERMETIC_EXPECTED_PROJECTS:-}"', web_ci)
        self.assertIn("smoke projects must come from the fixed runner environment", web_ci)
        self.assertIn('RUN_ID="oldsparky-web-hermetic-ci-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-1}-${BASHPID}"', web_ci)
        candidate_contract = '"$TOOLS_DIR/platform_node.sh" "$WEB_ROOT/tests/candidate-release/candidate-qa-reporter-contract.cjs"'
        self.assertEqual(web_ci.count(candidate_contract), 1)
        self.assertIn('if [[ "$MODE" == "build" || "$MODE" == "core" ]]; then\n  ' + candidate_contract + '\nfi', web_ci)
        self.assertLess(web_ci.index(candidate_contract), web_ci.index('case "$MODE" in'))
        self.assertLess(web_ci.index(candidate_contract), web_ci.index('timed build "$TOOLS_DIR/platform_web_npm.sh" run build'))
        self.assertLess(web_ci.index(candidate_contract), web_ci.index('"$TOOLS_DIR/platform_web_hermetic_artifact.py" verify'))
        self.assertLess(web_ci.index(candidate_contract), web_ci.index('"$TOOLS_DIR/platform_web_hermetic_browsers.py"'))
        self.assertIn('PLATFORM_WEB_HERMETIC_STATIC_DIR="$BUILD_DIR/static"', web_ci)
        smoke_spec = (Path(__file__).resolve().parents[1] / "apps" / "platform_web" / "tests" / "smoke" / "frontend-audit-regressions.spec.ts").read_text(encoding="utf-8")
        self.assertIn('process.env.PLATFORM_WEB_HERMETIC_STATIC_DIR', smoke_spec)
        self.assertIn('resolve(process.cwd(), ".next/static")', smoke_spec)
        aggregate = next(step for step in web_hermetic["steps"] if step.get("name") == "Require every Web build, core and smoke shard to succeed")
        self.assertEqual(
            aggregate["env"],
            {
                "BUILD_RESULT": "${{ needs.web-hermetic-build.result }}",
                "CORE_RESULT": "${{ needs.web-hermetic-core.result }}",
                "SMOKE_RESULT": "${{ needs.web-hermetic-smoke.result }}",
            },
        )
        integration_steps = workflow_data["jobs"]["backend-integration"]["steps"]
        self.assertEqual(
            workflow_data["jobs"]["backend-integration"]["env"],
            {
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DATABASE_URL": "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_SECRET_KEY": "ci-only-secret-key-with-at-least-32-characters",
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
                "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/13",
                "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/14",
            },
        )
        for step_name in (
            "Migrate isolated CI database",
            "Run serial backend integration contour exactly once",
        ):
            step = next(item for item in integration_steps if item.get("name") == step_name)
            command = step["run"]
            self.assertIn("sudo -n env -i", command)
            self.assertNotIn("sudo -E", command)
            self.assertNotIn("bash -lc", command)
            for env_reference in (
                'PLATFORM_ENVIRONMENT="$PLATFORM_ENVIRONMENT"',
                'PLATFORM_DB_SCHEMA="$PLATFORM_DB_SCHEMA"',
                'PLATFORM_DATABASE_URL="${PLATFORM_DATABASE_URL}"',
                'PLATFORM_SECRET_KEY="${PLATFORM_SECRET_KEY}"',
                'PLATFORM_REDIS_URL="$PLATFORM_REDIS_URL"',
                'PLATFORM_CELERY_BROKER_URL="$PLATFORM_CELERY_BROKER_URL"',
                'PLATFORM_CELERY_RESULT_BACKEND="$PLATFORM_CELERY_RESULT_BACKEND"',
            ):
                self.assertIn(env_reference, command)
        self.assertEqual(
            workflow_data["jobs"]["release-runtime"]["env"],
            {
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DATABASE_URL": "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_SECRET_KEY": "ci-only-release-runtime-test-secret",
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
                "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/13",
                "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/14",
            },
        )
        release_runtime_step = next(
            item
            for item in workflow_data["jobs"]["release-runtime"]["steps"]
            if item.get("name") == "Run conditional canonical release runtime gate"
        )
        release_runtime_command = release_runtime_step["run"]
        self.assertIn("sudo -n env -i", release_runtime_command)
        self.assertNotIn("sudo -E", release_runtime_command)
        self.assertNotIn("bash -lc", release_runtime_command)
        for env_reference in (
            'PLATFORM_ENVIRONMENT="$PLATFORM_ENVIRONMENT"',
            'PLATFORM_DB_SCHEMA="$PLATFORM_DB_SCHEMA"',
            'PLATFORM_DATABASE_URL="${PLATFORM_DATABASE_URL}"',
            'PLATFORM_SECRET_KEY="${PLATFORM_SECRET_KEY}"',
            'PLATFORM_REDIS_URL="$PLATFORM_REDIS_URL"',
            'PLATFORM_CELERY_BROKER_URL="$PLATFORM_CELERY_BROKER_URL"',
            'PLATFORM_CELERY_RESULT_BACKEND="$PLATFORM_CELERY_RESULT_BACKEND"',
        ):
            self.assertIn(env_reference, release_runtime_command)
        real_runtime_steps = workflow_data["jobs"]["release-runtime-real"]["steps"]
        setup_python_index = next(
            index
            for index, step in enumerate(real_runtime_steps)
            if step.get("uses", "").startswith("actions/setup-python@")
        )
        setup_python_step = real_runtime_steps[setup_python_index]
        self.assertEqual(setup_python_step["with"]["python-version"], "3.12")
        resolve_python_index = next(
            index
            for index, step in enumerate(real_runtime_steps)
            if step.get("name") == "Resolve trusted setup-python 3.12 for the root runtime build"
        )
        self.assertGreater(resolve_python_index, setup_python_index)
        resolve_python_run = real_runtime_steps[resolve_python_index]["run"]
        self.assertIn("$RUNNER_TOOL_CACHE", resolve_python_run)
        self.assertIn("Python/3.12.*/*/bin/python3.12", resolve_python_run)
        self.assertIn('python_contract" == "3.12 linux x86_64"', resolve_python_run)
        self.assertIn('PLATFORM_RELEASE_PYTHON=%s', resolve_python_run)
        builder_step = next(
            step for step in real_runtime_steps
            if step.get("name") == "Run canonical immutable release builder on trusted dev"
        )
        self.assertIn('root_python_prefix="$release_root/python-runtime"', builder_step["run"])
        self.assertIn('sudo -n /bin/cp -a "$runtime_python_prefix/."', builder_step["run"])
        self.assertIn('sudo -n /bin/chown -R root:root "$root_python_prefix"', builder_step["run"])
        self.assertIn('sudo -n /usr/bin/find "$root_python_prefix" ! -type l -perm /022', builder_step["run"])
        self.assertIn('-exec /usr/bin/chmod go-w -- {} +', builder_step["run"])
        self.assertIn('! -type l -perm /022 -print -quit', builder_step["run"])
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture_root = Path(temp_dir)
            source_prefix = fixture_root / "setup-python"
            copied_prefix = fixture_root / "protected-python"
            (source_prefix / "bin").mkdir(parents=True)
            (source_prefix / "lib").mkdir(mode=0o777)
            (source_prefix / "bin" / "python3.12").write_text("fixture interpreter\n")
            (source_prefix / "bin" / "python3.12").chmod(0o777)
            (source_prefix / "bin" / "python3").symlink_to("python3.12")
            (source_prefix / "lib" / "module.pyc").write_bytes(b"fixture bytecode")
            (source_prefix / "lib" / "module.pyc").chmod(0o666)
            (source_prefix / "share").mkdir(mode=0o777)
            (source_prefix / "share" / "external-link").symlink_to(fixture_root / "outside")
            (fixture_root / "outside").write_text("outside target\n")
            copied_prefix.mkdir(mode=0o700)
            subprocess.run(
                ["cp", "-a", f"{source_prefix}/.", str(copied_prefix)],
                check=True,
                capture_output=True,
                text=True,
            )
            containment_check = "\n".join(
                (
                    "set -euo pipefail",
                    'prefix="$1"',
                    'targets="$(find "$prefix" -type l -print0 | xargs -0 -r -n1 readlink -f --)"',
                    "while IFS= read -r target; do",
                    '  case "$target" in "$prefix"/*) ;; *) exit 31 ;; esac',
                    'done <<<"$targets"',
                    'chmod 0700 "$prefix"',
                    'find "$prefix" ! -type l -perm /022 -exec chmod go-w -- {} +',
                    '[[ -z "$(find "$prefix" ! -type l -perm /022 -print -quit)" ]] ',
                )
            )
            rejected_external_link = subprocess.run(
                ["bash", "-c", containment_check, "runtime-trust-fixture", str(copied_prefix)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(rejected_external_link.returncode, 31)
            (copied_prefix / "share" / "external-link").unlink()
            accepted_internal_links = subprocess.run(
                ["bash", "-c", containment_check, "runtime-trust-fixture", str(copied_prefix)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(accepted_internal_links.stdout, "")
            self.assertEqual(stat.S_IMODE((copied_prefix / "bin" / "python3.12").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((copied_prefix / "lib" / "module.pyc").stat().st_mode), 0o644)
            self.assertEqual(os.readlink(copied_prefix / "bin" / "python3"), "python3.12")
        self.assertIn('LD_LIBRARY_PATH="$root_python_prefix/lib"', builder_step["run"])
        self.assertIn('libpython3.12.so.1.0', builder_step["run"])
        self.assertIn('import ctypes, sqlite3, ssl', builder_step["run"])
        self.assertIn('LD_LIBRARY_PATH="${runtime_python%/bin/python3.12}/lib"', builder_step["run"])
        self.assertIn('root_runtime_python_real="$(sudo -n /usr/bin/readlink -f', builder_step["run"])
        self.assertIn('runtime_symlink_targets="$(sudo -n /usr/bin/find', builder_step["run"])
        self.assertIn('sys.prefix, sys.base_prefix, paths["stdlib"], paths["platstdlib"]', builder_step["run"])
        self.assertIn('"$root_python_prefix"/*)', builder_step["run"])
        self.assertIn('PLATFORM_RELEASE_PYTHON="$root_runtime_python"', builder_step["run"])
        self.assertIn('"$root_runtime_python" -m venv', builder_step["run"])
        privileged_job = workflow_data["jobs"]["backend-privileged"]
        privileged_steps = privileged_job["steps"]
        setup_node_index = next(
            index for index, step in enumerate(privileged_steps)
            if step.get("uses", "").startswith("actions/setup-node@")
        )
        setup_node_step = privileged_steps[setup_node_index]
        self.assertEqual(
            setup_node_step["uses"].split("@", 1)[1].split()[0],
            "249970729cb0ef3589644e2896645e5dc5ba9c38",
        )
        self.assertEqual(setup_node_step["with"]["node-version"], "26.3.1")
        self.assertEqual(
            privileged_job["env"],
            {
                "PLATFORM_ENVIRONMENT": "test",
                "PLATFORM_DATABASE_URL": "postgresql+asyncpg://platform_user:platform_password@127.0.0.1:5432/platformdb_test",
                "PLATFORM_DB_SCHEMA": "platform",
                "PLATFORM_SECRET_KEY": "example-ci-privileged-test-secret-no-production-credentials",
                "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
                "PLATFORM_CELERY_BROKER_URL": "redis://127.0.0.1:6379/13",
                "PLATFORM_CELERY_RESULT_BACKEND": "redis://127.0.0.1:6379/14",
                "BACKEND_PRIVILEGED_SHARD": "${{ matrix.shard }}",
            },
        )
        for step_name in (
            "Run serial privileged catalog shard exactly once as root",
        ):
            step = next(
                item
                for item in privileged_steps
                if item.get("name") == step_name
            )
            self.assertGreater(
                next(index for index, item in enumerate(privileged_steps) if item is step),
                setup_node_index,
            )
            command = step["run"]
            self.assertIn("sudo -n env -i", command)
            self.assertIn("/bin/bash -c", command)
            self.assertNotIn("sudo -E", command)
            self.assertNotIn("bash -lc", command)
            for identity in (
                'GITHUB_ACTIONS="$GITHUB_ACTIONS"',
                'RUNNER_OS="$RUNNER_OS"',
                'RUNNER_ENVIRONMENT="$RUNNER_ENVIRONMENT"',
                'PLATFORM_NODE_BIN="$(command -v node)"',
                'test -x "$PLATFORM_NODE_BIN"',
                'PLATFORM_NODE_BIN="$PLATFORM_NODE_BIN"',
            ):
                self.assertIn(identity, command)
            for env_reference in (
                'PLATFORM_ENVIRONMENT="$PLATFORM_ENVIRONMENT"',
                'PLATFORM_DB_SCHEMA="$PLATFORM_DB_SCHEMA"',
                'PLATFORM_DATABASE_URL="${PLATFORM_DATABASE_URL}"',
                'PLATFORM_SECRET_KEY="${PLATFORM_SECRET_KEY}"',
                'PLATFORM_REDIS_URL="$PLATFORM_REDIS_URL"',
                'PLATFORM_CELERY_BROKER_URL="$PLATFORM_CELERY_BROKER_URL"',
                'PLATFORM_CELERY_RESULT_BACKEND="$PLATFORM_CELERY_RESULT_BACKEND"',
            ):
                self.assertIn(env_reference, command)
        verification_block = re.search(
            r"^  verification-contract:\n(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(verification_block)
        assert verification_block is not None
        self.assertNotIn("Provision fixed root-owned global verification lock", verification_block.group("body"))

    def test_registry_exposes_deterministic_and_workflow_only_contours(self) -> None:
        conditional = {
            gate_id
            for gate_id in DETERMINISTIC_GATE_IDS
            if GATES_BY_ID[gate_id].conditional
        }
        self.assertEqual(set(CI_GATE_IDS), set(DETERMINISTIC_GATE_IDS) - conditional)
        self.assertEqual(set(CI_GATE_IDS), set(EXPECTED_LOCAL_CI_EXECUTION_ORDER))
        self.assertEqual(len(CI_GATE_IDS), len(EXPECTED_LOCAL_CI_EXECUTION_ORDER))
        self.assertEqual(
            len(EXPECTED_LOCAL_CI_EXECUTION_ORDER),
            len(set(EXPECTED_LOCAL_CI_EXECUTION_ORDER)),
        )
        self.assertIn("backend", CI_GATE_IDS)
        self.assertIn("verification-contract", CI_GATE_IDS)
        self.assertTrue(GATES_BY_ID["release-runtime"].conditional)
        self.assertFalse(GATES_BY_ID["release-runtime"].ci_required)
        self.assertFalse(GATES_BY_ID["external-load"].deterministic)
        self.assertFalse(GATES_BY_ID["external-load"].local_safe)
        self.assertEqual(registry_payload()["ci_gate_ids"], list(CI_GATE_IDS))
        self.assertFalse(registry_payload()["impact_planning"]["skip_authority"])
        self.assertTrue(GATES_BY_ID["draft-edge"].deterministic)
        self.assertTrue(GATES_BY_ID["draft-edge"].local_safe)
        self.assertTrue(GATES_BY_ID["draft-edge"].conditional)
        self.assertFalse(GATES_BY_ID["draft-edge"].ci_required)

    def test_impact_planner_routes_liveqa_producers_consumers_and_unknown_paths_broadly(self) -> None:
        live_qa = impact_plan(["platform/tools/platform_live_qa_runtime_install.py"])
        self.assertEqual(live_qa["status"], "routed")
        self.assertEqual(
            set(live_qa["owner_contours"]),
            {"backend-privileged", "backend-tool-contract"},
        )
        self.assertTrue(
            {
                "test_platform_live_qa_runtime_install",
                "test_platform_live_qa_wrappers",
                "test_platform_live_qa_mailbox_helper",
                "test_platform_maintenance_qa_evidence",
                "test_platform_remote_workflow_guards",
            }.issubset(set(live_qa["owner_modules"]))
        )
        self.assertFalse(live_qa["skip_authority"])

        report_consumer = impact_plan(["platform/tools/platform_live_user_qa_report.py"])
        self.assertIn("backend-tool-contract", report_consumer["owner_contours"])
        self.assertIn("test_platform_maintenance_qa_evidence", report_consumer["owner_modules"])
        schema_producer = impact_plan(["platform/tools/platform_maintenance_qa_evidence.py"])
        self.assertIn("test_platform_maintenance_qa_evidence", schema_producer["owner_modules"])
        self.assertIn("test_platform_live_qa_wrappers", schema_producer["owner_modules"])
        workflow_consumer = impact_plan([".github/workflows/platform-live-user-qa.yml"])
        self.assertIn("backend-privileged", workflow_consumer["owner_contours"])
        self.assertIn("test_platform_maintenance_qa_evidence", workflow_consumer["owner_modules"])

        for source_path in (
            "platform/tools/platform_test_runner.py",
            "platform/tools/platform_verify.py",
            "platform/tools/platform_verify_contract.py",
            "platform/tools/platform_test_catalog.py",
            "platform/tools/platform_production_classifier_artifact.py",
        ):
            with self.subTest(source_path=source_path):
                owner_plan = impact_plan([source_path])
                self.assertIn("verification-contract", owner_plan["owner_contours"])
                self.assertIn(
                    "test_platform_verification_contract",
                    owner_plan["owner_modules"],
                )
        classifier_plan = impact_plan(["platform/tools/platform_ci_classifier.py"])
        self.assertIn("test_platform_ci_classifier", classifier_plan["owner_modules"])
        security_plan = impact_plan([".github/workflows/platform-security.yml"])
        self.assertTrue(
            {
                "test_platform_ci_classifier",
                "test_platform_verification_contract",
            }.issubset(set(security_plan["owner_modules"]))
        )
        docs_plan = impact_plan(["platform/docs/test-suite-governance.md"])
        self.assertIn("docs", docs_plan["required_gates"])
        self.assertIn("test_platform_verification_contract", docs_plan["owner_modules"])

        draft = impact_plan(["platform/apps/platform_draft/worker.js"])
        self.assertEqual(draft["status"], "routed")
        self.assertEqual(draft["required_gates"], ["draft-edge"])
        self.assertFalse(draft["skip_authority"])
        draft_docs = impact_plan(["platform/apps/platform_draft/README.md"])
        self.assertEqual(draft_docs["required_gates"], ["docs", "draft-edge"])
        hero_assets = impact_plan(["platform/tools/sync_draft_hero_assets.py"])
        self.assertEqual(hero_assets["required_gates"], ["draft-edge", "python-quality"])
        draft_workflow = impact_plan([".github/workflows/platform-draft-cloudflare.yml"])
        self.assertEqual(draft_workflow["required_gates"], ["draft-edge", "verification-contract"])

        docs_checker_plan = impact_plan(["platform/tools/platform_docs_check.py"])
        self.assertEqual(docs_checker_plan["status"], "routed")
        self.assertIn("docs", docs_checker_plan["required_gates"])
        self.assertIn("backend-tool-contract", docs_checker_plan["owner_contours"])
        self.assertIn("test_platform_docs", docs_checker_plan["owner_modules"])

        for source_path, test_module in (
            ("platform/tools/platform_orchestrator.py", "test_platform_orchestrator"),
            ("platform/tools/platform_orchestrator_tasks.py", "test_platform_orchestrator_tasks"),
            ("platform/tools/platform_orchestrator_branches.py", "test_platform_orchestrator_branches"),
            ("platform/tools/platform_orchestrator_metrics.py", "test_platform_orchestrator_metrics"),
            ("platform/tools/platform_orchestrator_policy.py", "test_platform_orchestrator_policy"),
            ("platform/tools/platform_orchestrator_state.py", "test_platform_orchestrator_state"),
        ):
            with self.subTest(source_path=source_path):
                plan = impact_plan([source_path])
                self.assertEqual(plan["status"], "routed")
                self.assertIn("backend", plan["required_gates"])
                self.assertIn("backend-tool-contract", plan["owner_contours"])
                self.assertIn(test_module, plan["owner_modules"])

        deployment_runbook_plan = impact_plan(
            ["platform/docs/deployment-runbook.md"]
        )
        self.assertEqual(deployment_runbook_plan["status"], "routed")
        self.assertEqual(deployment_runbook_plan["required_gates"], sorted(CI_GATE_IDS))
        self.assertEqual(
            deployment_runbook_plan["owner_contours"],
            sorted(BACKEND_CONTOURS),
        )
        self.assertFalse(deployment_runbook_plan["skip_authority"])

        p12_recovery_workflow = ".github/workflows/platform-production-release-recover.yml"
        p12_recovery_advisory = impact_plan([p12_recovery_workflow])
        self.assertEqual(p12_recovery_advisory["status"], "broad_ci_required")
        self.assertEqual(p12_recovery_advisory["required_gates"], list(CI_GATE_IDS))
        self.assertEqual(len(p12_recovery_advisory["advisories"]), 1)
        advisory = p12_recovery_advisory["advisories"][0]
        self.assertEqual(advisory["path"], p12_recovery_workflow)
        self.assertEqual(advisory["contour"], "backend-tool-contract")
        self.assertEqual(
            set(advisory["selectors"]),
            {
                "tests.test_platform_secret_artifact_boundary.SecretArtifactBoundaryTests.test_owned_secret_jobs_are_fresh_and_do_not_load_candidate_code",
                "tests.test_platform_p12_sidecar_disposition.P12SidecarDispositionTests",
                "tests.test_platform_p12_sidecar_disposition.P12SidecarDispositionTests.test_p12_recovery_route_stays_signed_non_deployable_and_cumulative_noop",
            },
        )
        self.assertIn("Advisory only", advisory["note"])
        self.assertIn("never reduce canonical CI", advisory["note"])
        self.assertIn("backend-privileged hosted coverage", advisory["note"])
        self.assertFalse(p12_recovery_advisory["skip_authority"])
        mixed_p12_recovery = impact_plan(
            [p12_recovery_workflow, "platform/tools/platform_verify.py"]
        )
        self.assertEqual(len(mixed_p12_recovery["advisories"]), 1)
        unknown_mixed_p12 = impact_plan(
            [p12_recovery_workflow, "platform/tools/new_unmapped_consumer.py"]
        )
        self.assertEqual(unknown_mixed_p12["status"], "broad_ci_required")
        self.assertEqual(unknown_mixed_p12["required_gates"], list(CI_GATE_IDS))
        self.assertEqual(len(unknown_mixed_p12["advisories"]), 1)
        self.assertFalse(unknown_mixed_p12["skip_authority"])

        test_owner = impact_plan(["platform/tests/test_platform_live_qa_wrappers.py"])
        self.assertEqual(test_owner["owner_contours"], ["backend-privileged"])
        self.assertIn("backend", test_owner["required_gates"])
        self.assertIn("test_platform_live_qa_wrappers", test_owner["owner_modules"])
        for module, contour in (
            ("test_platform_retained_tournament_lifecycle", "backend-tool-contract"),
            ("test_platform_external_load_workflow_contract", "backend-tool-contract"),
            ("test_platform_load_runtime", "performance-contract"),
        ):
            lifecycle_owner = impact_plan([f"platform/tests/{module}.py"])
            self.assertEqual(lifecycle_owner["owner_contours"], [contour])
            self.assertFalse(lifecycle_owner["skip_authority"])

        unknown = impact_plan(["platform/tools/new_unmapped_consumer.py"])
        self.assertEqual(unknown["status"], "broad_ci_required")
        self.assertEqual(unknown["required_gates"], list(CI_GATE_IDS))
        self.assertFalse(unknown["skip_authority"])
        self.assertIn("full canonical CI", unknown["reason"])
        malformed = impact_plan(["platform/../secrets.env"])
        self.assertEqual(malformed["status"], "broad_ci_required")
        self.assertEqual(malformed["required_gates"], list(CI_GATE_IDS))

        verification_cases = cases_for_contour(
            VERIFICATION_CONTOUR,
            discover_test_cases(),
        )
        self.assertEqual(
            sum(case.module == "test_platform_ci_classifier" for case in verification_cases),
            int(EXPECTED_SNAPSHOT["verification_classifier_test_count"]),
        )
        with patch("tools.platform_verify._run", return_value=0) as run:
            self.assertEqual(dispatch(VERIFICATION_CONTOUR), 0)

        self.assertIsNone(
            _integration_preflight_error(
                migration_heads=["test-head"],
                role_slugs={
                    "authenticated_user",
                    "player",
                    "organizer",
                    "moderator",
                    "editor",
                    "admin",
                    "superadmin",
                },
                expected_head="test-head",
            )
        )

        safe_environment = {
            "PLATFORM_PYTHON_BIN": "/venv/bin/python",
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_DB_SCHEMA": "platform",
            "PLATFORM_DATABASE_URL": (
                "postgresql+asyncpg://u:p@127.0.0.1:5432/platformdb_test"
            ),
            "PLATFORM_REDIS_URL": "redis://127.0.0.1:6379/15",
        }
        safe_settings = {
            "platform_environment": "test",
            "platform_db_schema": "platform",
            "platform_database_url": safe_environment["PLATFORM_DATABASE_URL"],
            "platform_redis_url": safe_environment["PLATFORM_REDIS_URL"],
        }
        aggregate_order: list[str] = []

        def record_gate(gate_id: str) -> int:
            aggregate_order.append(gate_id)
            return 0

        def record_upgrade(label: str, command: list[str], **kwargs: object) -> int:
            aggregate_order.append("schema-upgrade")
            self.assertEqual(label, "ci-backend-database-bootstrap")
            self.assertEqual(
                command,
                ["/venv/bin/python", "-m", "alembic", "upgrade", "head"],
            )
            self.assertEqual(kwargs["env"], safe_environment)
            self.assertEqual(kwargs["timeout_seconds"], MIGRATION_SUBPROCESS_TIMEOUT_SECONDS)
            return 0

        with (
            patch("tools.platform_verify.dispatch", side_effect=record_gate),
            patch(
                "tools.platform_verify._validated_privileged_environment",
                return_value=(safe_environment, safe_settings),
            ),
            patch("tools.platform_verify._privileged_runner_python", return_value="/venv/bin/python"),
            patch("tools.platform_verify._run", side_effect=record_upgrade),
            patch("tools.platform_verification_lock.verification_resource_lock", return_value=nullcontext()),
        ):
            self.assertEqual(dispatch_ci(), 0)
        self.assertEqual(
            aggregate_order,
            [
                "docs",
                "python-quality",
                "security",
                "verification-contract",
                "migration",
                "schema-upgrade",
                "backend",
                "web-quality",
                "web-hermetic",
            ],
        )

        early_failure_order: list[str] = []
        with (
            patch(
                "tools.platform_verify.dispatch",
                side_effect=lambda gate_id: early_failure_order.append(gate_id) or 19,
            ),
            patch("tools.platform_verify._prepare_ci_backend_database") as prepare_database,
        ):
            self.assertEqual(dispatch_ci(), 19)
        self.assertEqual(early_failure_order, ["docs"])
        prepare_database.assert_not_called()

        failed_order: list[str] = []

        def record_failed_gate(gate_id: str) -> int:
            failed_order.append(gate_id)
            return 0

        with (
            patch("tools.platform_verify.dispatch", side_effect=record_failed_gate),
            patch(
                "tools.platform_verify._validated_privileged_environment",
                return_value=(safe_environment, safe_settings),
            ),
            patch("tools.platform_verify._privileged_runner_python", return_value="/venv/bin/python"),
            patch("tools.platform_verify._run", return_value=17) as failed_upgrade,
            patch("tools.platform_verification_lock.verification_resource_lock", return_value=nullcontext()),
        ):
            self.assertEqual(dispatch_ci(), 17)
        self.assertEqual(
            failed_order,
            ["docs", "python-quality", "security", "verification-contract", "migration"],
        )
        failed_upgrade.assert_called_once()

        unsafe_settings = {
            **safe_settings,
            "platform_environment": "production",
            "platform_database_url": "postgresql://u:p@127.0.0.1:5432/platformdb",
        }
        unsafe_order: list[str] = []

        with (
            patch("tools.platform_verify.dispatch", side_effect=lambda gate_id: unsafe_order.append(gate_id) or 0),
            patch(
                "tools.platform_verify._validated_privileged_environment",
                return_value=(safe_environment, unsafe_settings),
            ),
            patch("tools.platform_verify._run") as unsafe_upgrade,
            self.assertRaises(VerificationError),
        ):
            dispatch_ci()
        self.assertEqual(
            unsafe_order,
            ["docs", "python-quality", "security", "verification-contract", "migration"],
        )
        unsafe_upgrade.assert_not_called()
        missing_seed = _integration_preflight_error(
            migration_heads=["test-head"],
            role_slugs={"admin"},
            expected_head="test-head",
        )
        self.assertIsNotNone(missing_seed)
        self.assertIn("missing required seed roles", str(missing_seed))
        self.assertIn("authenticated_user", str(missing_seed))
        self.assertIn("run the migration gate", str(missing_seed))
        self.assertIn("`alembic upgrade head`", str(missing_seed))
        self.assertIn("disposable platformdb_test", str(missing_seed))
        contract_command, test_command, candidate_fixture_contract = _verification_contract_commands()
        actionlint_command = [
            sys.executable,
            str(Path(__file__).resolve().parents[1] / "tools/platform_actionlint.py"),
        ]
        self.assertEqual(
            [call.args[1] for call in run.call_args_list],
            [contract_command, actionlint_command, test_command, candidate_fixture_contract],
        )

    def test_production_contours_are_not_dispatchable_as_local_gates(self) -> None:
        with self.assertRaises(VerificationError):
            dispatch("external-load")

    def test_workflow_yaml_size_guard_counts_raw_bytes(self) -> None:
        limit = 500_000
        self.assertEqual(MAX_WORKFLOW_YAML_BYTES, limit)
        with tempfile.TemporaryDirectory() as temporary_root:
            workflow_root = Path(temporary_root)
            (workflow_root / "below.yml").write_bytes(b"x" * (limit - 1))
            (workflow_root / "exact-utf8.yaml").write_bytes(
                b"x" * (limit - 2) + "é".encode("utf-8")
            )
            (workflow_root / "exact-crlf.yml").write_bytes(
                b"x" * (limit - 2) + b"\r\n"
            )
            (workflow_root / "above-ascii.yml").write_bytes(b"x" * (limit + 1))
            (workflow_root / "above-utf8.yml").write_bytes(
                b"x" * (limit - 1) + "é".encode("utf-8")
            )
            (workflow_root / "above-crlf.yaml").write_bytes(
                b"x" * (limit - 1) + b"\r\n"
            )
            (workflow_root / "ignored.txt").write_bytes(b"x" * (limit + 1))
            nested_root = workflow_root / "nested"
            nested_root.mkdir()
            (nested_root / "ignored.yml").write_bytes(b"x" * (limit + 1))

            self.assertEqual(
                workflow_yaml_size_issues(workflow_root),
                [
                    "above-ascii.yml workflow YAML is 500001 raw bytes; maximum is 500000",
                    "above-crlf.yaml workflow YAML is 500001 raw bytes; maximum is 500000",
                    "above-utf8.yml workflow YAML is 500001 raw bytes; maximum is 500000",
                ],
            )
        blocked = ["fixture.yml workflow YAML is 500001 raw bytes; maximum is 500000"]
        with (
            patch(
                "tools.platform_verify_contract.workflow_yaml_size_issues",
                return_value=blocked,
            ),
            patch("tools.platform_verify_contract.action_pin_issues") as action_pins,
        ):
            self.assertEqual(collect_issues(), blocked)
            action_pins.assert_not_called()

    def test_contract_self_test_is_clean(self) -> None:
        self.assertEqual(ALLOWED_ACTION_OWNERS, frozenset({"actions"}))
        self.assertEqual(action_pin_issues(), [])
        self.assertEqual(workflow_level_permission_issues(), [])
        repository_root = Path(__file__).resolve().parents[2]
        deployment_workflow = (
            repository_root / ".github/workflows/platform-production-deploy.yml"
        ).read_text(encoding="utf-8")
        materializer = (
            repository_root / "platform/tools/platform_candidate_baseline_materializer.sh"
        ).read_text(encoding="utf-8")
        fallback_helper = (
            repository_root / "platform/tools/platform_baseline_artifact_expiry_fallback.py"
        ).read_text(encoding="utf-8")
        self.assertEqual(
            expired_e_fallback_consumer_issues(
                workflow_text=deployment_workflow,
                materializer_text=materializer,
                fallback_text=fallback_helper,
            ),
            [],
        )
        missing_materializer_output = materializer.replace(
            ' --github-output "$GITHUB_OUTPUT"', "", 1
        )
        self.assertTrue(
            any(
                "materializer must bind all three fallback calls" in issue
                for issue in expired_e_fallback_consumer_issues(
                    workflow_text=deployment_workflow,
                    materializer_text=missing_materializer_output,
                    fallback_text=fallback_helper,
                )
            )
        )
        missing_archive_origins = deployment_workflow.replace(
            '"--origins-json", origins_json', '"--active-json", origins_json', 1
        )
        self.assertTrue(
            any(
                "archive consumer must retain its exact archive-and-origins mode" in issue
                for issue in expired_e_fallback_consumer_issues(
                    workflow_text=missing_archive_origins,
                    materializer_text=materializer,
                    fallback_text=fallback_helper,
                )
            )
        )
        missing_active_output_guard = fallback_helper.replace(
            "            if args.github_output is None:\n", "", 1
        )
        self.assertTrue(
            any(
                "CLI must keep its two closed output modes" in issue
                for issue in expired_e_fallback_consumer_issues(
                    workflow_text=deployment_workflow,
                    materializer_text=materializer,
                    fallback_text=missing_active_output_guard,
                )
            )
        )
        archive_mode_accepts_no_output = fallback_helper.replace(
            "or args.github_output is not None:", "or args.github_output is False:", 1
        )
        self.assertTrue(
            any(
                "CLI must keep its two closed output modes" in issue
                for issue in expired_e_fallback_consumer_issues(
                    workflow_text=deployment_workflow,
                    materializer_text=materializer,
                    fallback_text=archive_mode_accepts_no_output,
                )
            )
        )
        p3_paths = [
            "platform/tools/platform_baseline_artifact_expiry_fallback.py",
            "platform/tools/platform_verify_contract.py",
            "platform/tests/test_platform_verification_contract.py",
            "platform/tests/test_platform_release_build_contract.py",
            "platform/docs/test-suite-governance.md",
        ]
        p3_route = classify_ci_route(
            p3_paths,
            event="push",
            target_sha="c" * 40,
            branch="dev",
        )
        self.assertEqual(p3_route["class"], "full")
        self.assertTrue(p3_route["deployable"])
        self.assertFalse(p3_route["fallback"])

        fallback_cli = importlib.import_module(
            "tools.platform_baseline_artifact_expiry_fallback"
        )
        active_identity = {
            "schema": 1,
            "source_sha": fallback_cli.E_SHA,
            "release_slug": fallback_cli.E_SLUG,
            "release_json_sha256": fallback_cli.E_RELEASE_JSON,
            "current_link_dev": 1,
            "current_link_ino": 2,
            "release_dev": 3,
            "release_ino": 4,
            "pending_operation": False,
        }
        active_json = json.dumps(active_identity, sort_keys=True, separators=(",", ":"))
        with tempfile.TemporaryDirectory() as temporary_root:
            output_path = Path(temporary_root) / "github-output"
            archive_path = Path(temporary_root) / "baseline.tar.gz"
            valid_argv = [
                "platform_baseline_artifact_expiry_fallback.py",
                "--root",
                str(Path(temporary_root) / "unused-root"),
                "--active-json",
                active_json,
                "--github-output",
                str(output_path),
            ]
            with (
                patch.object(sys, "argv", valid_argv),
                patch.object(
                    fallback_cli,
                    "verify_expired_fallback",
                    return_value={"archive_path": str(archive_path)},
                ) as verify_active,
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(fallback_cli._main(), 0)
            verify_active.assert_called_once()
            output_text = output_path.read_text(encoding="utf-8")
            self.assertCountEqual(
                output_text.splitlines(),
                [
                    f"baseline_archive_path={archive_path}",
                    f"baseline_archive_sha256={fallback_cli.E_INNER}",
                    f"baseline_outer_artifact_id={fallback_cli.E_ARTIFACT}",
                    f"baseline_outer_artifact_digest={fallback_cli.E_OUTER}",
                    f"baseline_run_id={fallback_cli.E_RUN}",
                    f"baseline_run_attempt={fallback_cli.E_ATTEMPT}",
                    f"source_sha={fallback_cli.E_SHA}",
                    f"release_slug={fallback_cli.E_SLUG}",
                    f"release_json_sha256={fallback_cli.E_RELEASE_JSON}",
                ],
            )

            missing_output_argv = [
                "platform_baseline_artifact_expiry_fallback.py",
                "--root",
                str(Path(temporary_root) / "unused-root"),
                "--active-json",
                active_json,
            ]
            missing_output_stderr = io.StringIO()
            with (
                patch.object(sys, "argv", missing_output_argv),
                patch.object(fallback_cli, "_api_status") as api_status,
                patch.object(fallback_cli, "verify_expired_fallback") as verify_missing,
                redirect_stdout(io.StringIO()),
                redirect_stderr(missing_output_stderr),
            ):
                self.assertEqual(fallback_cli._main(), 1)
            api_status.assert_not_called()
            verify_missing.assert_not_called()
            self.assertIn(
                "EXPIRED_E_FALLBACK status=blocked reason=expired_fallback_invocation_invalid",
                missing_output_stderr.getvalue(),
            )

        actionlint_config = (
            Path(__file__).resolve().parents[2] / ".github/actionlint.yaml"
        ).read_text(encoding="utf-8")
        self.assertEqual(actionlint_config.count("ignore:"), 3)
        exact_queue_pattern = 'unexpected key "queue" for "concurrency" section\\. expected one of "cancel-in-progress", "group"'
        self.assertEqual(actionlint_config.count(exact_queue_pattern), 3)
        autodeploy = (
            Path(__file__).resolve().parents[2]
            / ".github/workflows/platform-production-autodeploy.yml"
        ).read_text(encoding="utf-8")
        self.assertEqual(source_bound_backup_dispatch_issues(autodeploy), [])
        wrong_child_output_id = autodeploy.replace(
            "        id: dispatch-child\n",
            "        id: unexpected-child\n",
            1,
        )
        self.assertTrue(
            any(
                "production dispatch step must use only the exact child-output id" in issue
                for issue in source_bound_backup_dispatch_issues(wrong_child_output_id)
            )
        )
        missing_returned_child_id = autodeploy.replace(
            "--return-dispatch-id \"$dispatch_response\"",
            "--confirm-dispatch-response \"$dispatch_response\"",
            1,
        )
        self.assertTrue(
            any(
                "production dispatch must guard before POST and validate the returned child ID" in issue
                for issue in source_bound_backup_dispatch_issues(missing_returned_child_id)
            )
        )
        uncertain_report_claims_no_child = autodeploy.replace(
            "Dispatch outcome may be uncertain. Reconcile the exact-SHA workflow-run list before any retry.",
            "no child was dispatched after an uncertain response.",
            1,
        )
        self.assertTrue(
            any(
                "auto-deploy summary must report only the returned child ID or an uncertain outcome" in issue
                for issue in source_bound_backup_dispatch_issues(uncertain_report_claims_no_child)
            )
        )
        backup_job_start = autodeploy.index("  backup-proof:\n")
        guard_start = autodeploy.index(
            "      - name: Verify exact source-bound restore-verified backup",
            backup_job_start,
        )
        guard_end = autodeploy.index("\n  host-readiness:", guard_start)
        dispatch_start = autodeploy.index(
            "      - name: Dispatch production deployment or baseline reconciliation"
        )
        guard = autodeploy[guard_start:guard_end]
        mutations = [
            autodeploy.replace(guard, "", 1),
            autodeploy.replace(
                "        if: ${{ needs.dispatch.outputs.backup_required != 'false' }}\n        shell: bash\n        env:\n          GH_TOKEN: ${{ github.token }}\n          GITHUB_REPOSITORY: ${{ github.repository }}\n          GITHUB_API_URL: ${{ github.api_url }}\n          SOURCE_SECURITY_RUN_ID:",
                "        if: ${{ always() }}\n        shell: bash\n        env:\n          GH_TOKEN: ${{ github.token }}\n          GITHUB_REPOSITORY: ${{ github.repository }}\n          GITHUB_API_URL: ${{ github.api_url }}\n          SOURCE_SECURITY_RUN_ID:",
                1,
            ),
            autodeploy.replace(
                "      backup_required: ${{ steps.gate.outputs.backup_required }}\n",
                "",
                1,
            ),
            autodeploy.replace(
                "      no_backup_noop_only: ${{ steps.gate.outputs.no_backup_noop_only }}\n",
                "",
                1,
            ),
            autodeploy.replace(
                "        if: ${{ needs.dispatch.outputs.backup_required != 'false' }}\n",
                "        if: ${{ always() }}\n",
                1,
            ),
            autodeploy.replace(
                '          [[ "$BACKUP_REQUIRED" == "true" || "$BACKUP_REQUIRED" == "false" ]]',
                '          [[ "$BACKUP_REQUIRED" == "false" ]]',
                1,
            ),
            autodeploy.replace(
                '          set -euo pipefail\n          /usr/bin/python3 -I "$BACKUP_GUARD_TOOL"',
                '          set +e\n          /usr/bin/python3 -I "$BACKUP_GUARD_TOOL" || true',
                1,
            ),
            autodeploy.replace(
                '          "${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml/dispatches"',
                '          "${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/actions/workflows/platform-production-deploy.yml/dispatches"\n          --request POST',
                1,
            ),
            autodeploy.replace(guard, "", 1).replace(
                "      - name: Dispatch production deployment or baseline reconciliation",
                "      - name: Verify exact source-bound restore-verified backup\n        run: true\n\n"
                "      - name: Dispatch production deployment or baseline reconciliation",
                1,
            ),
            autodeploy.replace(
                '/usr/bin/python3 -I "$BACKUP_GUARD_TOOL"',
                '/usr/bin/python3 -I "$BACKUP_GUARD_TOOL" || echo ignored failure',
                1,
            ),
            autodeploy.replace(
                '/usr/bin/python3 -I "$BACKUP_GUARD_TOOL"',
                '/usr/bin/python3 -I "$BACKUP_GUARD_TOOL"; status=$?; echo "$status"; exit 0',
                1,
            ),
            autodeploy.replace(
                '      - name: Verify exact source-bound restore-verified backup\n',
                '      - name: Verify exact source-bound restore-verified backup\n'
                '        continue-on-error: ${{ github.event_name == \'push\' }}\n',
                1,
            ),
            autodeploy.replace(
                '          SOURCE_SECURITY_RUN_ATTEMPT: ${{ github.event.workflow_run.run_attempt }}\n',
                '          SOURCE_SECURITY_RUN_ATTEMPT: ${{ github.event.workflow_run.run_attempt }}\n'
                '          SOURCE_RUN_COMPLETED_AT: ${{ github.event.workflow_run.completed_at }}\n',
                1,
            ),
            autodeploy.replace(
                "      - backup-proof\n      - host-readiness\n",
                "      - host-readiness\n",
                1,
            ),
            autodeploy.replace(
                "      needs.backup-proof.result == 'success' &&\n",
                "",
                1,
            ),
            autodeploy.replace(
                "      needs.dispatch.outputs.deploy == 'true' &&\n      needs.backup-proof.result == 'success' &&\n",
                "      needs.backup-proof.result == 'success' &&\n",
                1,
            ),
            autodeploy.replace(
                "      needs.host-readiness.result == 'success'\n",
                "      true\n",
                1,
            ),
            autodeploy.replace(
                "    needs:\n      - dispatch\n    if: >-\n      needs.dispatch.result == 'success' &&\n      needs.dispatch.outputs.deploy == 'true'\n    runs-on: ubuntu-latest\n    timeout-minutes: 180",
                "    needs:\n      - dispatch\n      - host-readiness\n    if: >-\n      needs.dispatch.result == 'success' &&\n      needs.dispatch.outputs.deploy == 'true'\n    runs-on: ubuntu-latest\n    timeout-minutes: 180",
                1,
            ),
            autodeploy.replace(
                "  host-readiness:\n    name: Wait for exact host-tools generation readiness\n    needs:\n      - dispatch\n",
                "  host-readiness:\n    name: Wait for exact host-tools generation readiness\n    needs:\n      - dispatch\n      - backup-proof\n",
                1,
            ),
            autodeploy.replace(
                "  backup-proof:\n    name: Verify exact source-bound restore-verified backup\n    needs:\n      - dispatch\n",
                "  backup-proof:\n    name: Verify exact source-bound restore-verified backup\n    needs:\n      - dispatch\n    continue-on-error: true\n",
                1,
            ),
            autodeploy.replace(
                "      - name: Checkout exact source for source-bound backup verification\n"
                "        uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n"
                "        with:\n"
                "          ref: ${{ github.event.workflow_run.head_sha }}\n",
                "      - name: Checkout exact source for source-bound backup verification\n"
                "        uses: actions/checkout@d23441a48e516b6c34aea4fa41551a30e30af803 # v6.1.0\n"
                "        with:\n"
                "          ref: ${{ github.event.workflow_run.head_branch }}\n",
                1,
            ),
            "jobs:\n  malformed: [\n",
        ]
        exemption_start = autodeploy.index("      - name: Confirm exact no-backup exemption")
        exemption_end = autodeploy.index("\n      - name:", exemption_start + 1)
        exemption = autodeploy[exemption_start:exemption_end]
        mutations.append(
            autodeploy.replace(
                exemption,
                exemption.replace('"$ROUTE_DOCS_ONLY" == "true"', '"$ROUTE_DOCS_ONLY" == "false"', 1),
                1,
            )
        )
        for index, malformed in enumerate(mutations):
            with self.subTest(mutation=index):
                self.assertTrue(source_bound_backup_dispatch_issues(malformed))
        ensure_start = autodeploy.index(
            "      - name: Start or reuse the exact source-bound backup create\n"
        )
        ensure_end = autodeploy.index("\n      - name:", ensure_start + 1)
        ensure_step = autodeploy[ensure_start:ensure_end]
        for label, replacement in (
            (
                "extra source environment",
                ensure_step.replace(
                    "          TARGET_SHA: ${{ github.event.workflow_run.head_sha }}\n",
                    "          TARGET_SHA: ${{ github.event.workflow_run.head_sha }}\n"
                    "          SOURCE_RUN_COMPLETED_AT: ${{ github.event.workflow_run.completed_at }}\n",
                    1,
                ),
            ),
            (
                "unconditional route",
                ensure_step.replace("steps.gate.outputs.deploy == 'true'", "always()", 1),
            ),
            (
                "masked failure",
                ensure_step.replace(
                    "        id: ensure-backup-create\n",
                    "        id: ensure-backup-create\n        continue-on-error: true\n",
                    1,
                ),
            ),
            (
                "alternate create command",
                ensure_step.replace("ensure-create", "ensure-create || true", 1),
            ),
        ):
            altered = autodeploy.replace(ensure_step, replacement, 1)
            with self.subTest(backup_create_step=label):
                self.assertTrue(
                    any(
                        "source dispatch backup create-or-reuse must use exact route gate" in issue
                        for issue in source_bound_backup_dispatch_issues(altered)
                    )
                )
        duplicated_ensure_step = autodeploy.replace(
            ensure_step,
            ensure_step + ensure_step,
            1,
        )
        self.assertTrue(
            any(
                "exactly one gated backup create-or-reuse step" in issue
                for issue in source_bound_backup_dispatch_issues(duplicated_ensure_step)
            )
        )
        writable_dispatch_permissions = autodeploy.replace(
            "    permissions:\n      actions: write\n      contents: read\n      statuses: read\n",
            "    permissions:\n      actions: write\n      contents: read\n      statuses: write\n",
            1,
        )
        self.assertTrue(
            any(
                "exact workflow-dispatch and provenance permissions" in issue
                for issue in source_bound_backup_dispatch_issues(writable_dispatch_permissions)
            )
        )
        dispatch_end = autodeploy.index("\n      - name: Auto-deploy dispatch summary", dispatch_start)
        dispatch_step = autodeploy[dispatch_start:dispatch_end]
        moved_dispatch = autodeploy[:dispatch_start] + autodeploy[dispatch_end:]
        moved_dispatch = moved_dispatch.replace(
            "jobs:\n",
            "jobs:\n  unrelated-dispatch:\n    runs-on: ubuntu-latest\n    steps:\n"
            + dispatch_step
            + "\n",
            1,
        )
        self.assertTrue(
            any(
                "final backup proof and production dispatch must share" in issue
                for issue in source_bound_backup_dispatch_issues(moved_dispatch)
            )
        )
        workflow_text = SECURITY_WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(_backend_workflow_issues(workflow_text), [])
        self.assertEqual(early_change_order_workflow_issues(workflow_text), [])
        verification_start = workflow_text.index("\n  verification-contract:")
        changed_verification_job = workflow_text[:verification_start] + workflow_text[
            verification_start:
        ].replace(
            "artifact-ids: ${{ needs.classifier.outputs.route_artifact_id }}",
            "artifact-ids: 12345",
            1,
        )
        self.assertTrue(
            any(
                "verification-contract classifier artifact download is not source-bound"
                in issue
                for issue in early_change_order_workflow_issues(changed_verification_job)
            )
        )
        privileged_match = re.search(
            r"^  backend-privileged:\n(?P<block>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow_text,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(privileged_match)
        assert privileged_match is not None
        privileged_block = "  backend-privileged:\n" + privileged_match.group("block")
        privileged_start = privileged_match.start()
        privileged_end = privileged_match.end()
        missing_privileged_redis = (
            workflow_text[:privileged_start]
            + privileged_block.replace("    services:\n      redis:\n", "", 1)
            + workflow_text[privileged_end:]
        )
        self.assertTrue(
            any(
                "backend-privileged must declare only its isolated Redis service" in issue
                for issue in _backend_workflow_issues(missing_privileged_redis)
            )
        )
        privileged_with_postgres = (
            workflow_text[:privileged_start]
            + privileged_block.replace(
                "    services:\n      redis:\n",
                "    services:\n      postgres:\n        image: postgres:16\n      redis:\n",
                1,
            )
            + workflow_text[privileged_end:]
        )
        self.assertTrue(
            any(
                "backend-privileged must declare only its isolated Redis service" in issue
                for issue in _backend_workflow_issues(privileged_with_postgres)
            )
        )
        self.assertEqual(
            security_status_permission_issues(workflow_text),
            [],
        )
        self.assertEqual(host_tools_pin_verification_issues(workflow_text), [])
        missing_c_bootstrap_route_output = workflow_text.replace(
            "      host_tools_c_bootstrap_only: ${{ steps.classify.outputs.host_tools_c_bootstrap_only }}\n",
            "",
            1,
        )
        self.assertTrue(
            any(
                "classifier must publish the trusted exact C bootstrap route as a job output"
                in issue
                for issue in host_tools_pin_verification_issues(
                    missing_c_bootstrap_route_output
                )
            )
        )
        self.assertEqual(actionlint_workflow_issues(workflow_text), [])
        for job_id, gate_id in (
            ("python-quality", "python-quality"),
            ("security", "security"),
            ("docs", "docs"),
            ("web-quality", "web-quality"),
            ("web-hermetic", "web-hermetic"),
        ):
            self.assertIn(
                f"contains(fromJSON(needs.classifier.outputs.expected_gates), '{gate_id}')",
                _workflow_job_block(workflow_text, job_id),
            )
        self.assertIn("web-pr-only", _workflow_job_block(workflow_text, "host-tools-pin-preflight"))
        missing_actionlint_attestation = workflow_text.replace(
            "--repo rhysd/actionlint \\\n",
            "--repo other/tool \\\n",
            1,
        )
        self.assertTrue(
            any(
                "pinned offline upstream release attestation identity" in issue
                for issue in actionlint_workflow_issues(missing_actionlint_attestation)
            )
        )
        missing_actionlint_signer = workflow_text.replace(
            "--signer-workflow rhysd/actionlint/.github/workflows/release.yaml",
            "--signer-workflow rhysd/actionlint/.github/workflows/other.yaml",
            1,
        )
        self.assertTrue(
            any(
                "pinned offline upstream release attestation identity" in issue
                for issue in actionlint_workflow_issues(missing_actionlint_signer)
            )
        )
        missing_offline_bundle = workflow_text.replace(
            "--bundle .github/attestations/actionlint-1.7.12-linux-amd64.jsonl \\\n",
            "--bundle /tmp/unpinned-bundle.jsonl \\\n",
            1,
        )
        self.assertTrue(
            any(
                "pinned offline upstream release attestation identity" in issue
                for issue in actionlint_workflow_issues(missing_offline_bundle)
            )
        )
        missing_offline_trusted_root = workflow_text.replace(
            "--custom-trusted-root .github/attestations/sigstore-trusted-root.jsonl \\\n",
            "--custom-trusted-root /tmp/unpinned-root.jsonl \\\n",
            1,
        )
        self.assertTrue(
            any(
                "pinned offline upstream release attestation identity" in issue
                for issue in actionlint_workflow_issues(missing_offline_trusted_root)
            )
        )
        tokenized_offline_verification = workflow_text.replace(
            '          install_root="$RUNNER_TEMP/platform-actionlint-1.7.12"\n',
            '          export GH_TOKEN=unexpected\n'
            '          install_root="$RUNNER_TEMP/platform-actionlint-1.7.12"\n',
            1,
        )
        self.assertTrue(
            any(
                "must not use a network token" in issue
                for issue in actionlint_workflow_issues(tokenized_offline_verification)
            )
        )
        missing_actionlint_checksum = workflow_text.replace(
            "sha256sum --check --status", "sha256sum --check", 1
        )
        self.assertTrue(
            any(
                "checksum verification" in issue
                for issue in actionlint_workflow_issues(missing_actionlint_checksum)
            )
        )
        actionlint_tool = Path(__file__).resolve().parents[1] / "tools/platform_actionlint.py"
        blocked_environment = os.environ.copy()
        blocked_environment.pop("ACTIONLINT_BIN", None)
        blocked_environment["PATH"] = ""
        blocked = subprocess.run(
            [sys.executable, str(actionlint_tool)],
            capture_output=True,
            text=True,
            check=False,
            env=blocked_environment,
            timeout=20,
        )
        self.assertEqual(blocked.returncode, 2, blocked.stdout + blocked.stderr)
        self.assertIn("LOCAL GATE BLOCKED", blocked.stderr)
        missing_pin_resolver = workflow_text.replace(
            "platform/tools/platform_host_tools_pin.py resolve",
            "platform/tools/platform_host_tools_pin.py inspect",
            1,
        )
        self.assertTrue(
            any(
                "host-tools-pin-preflight must run the canonical resolver exactly once" in issue
                for issue in host_tools_pin_verification_issues(missing_pin_resolver)
            )
        )
        missing_c_bootstrap_fallback_guard = workflow_text.replace(
            "needs.classifier.outputs.fallback == 'false' }}",
            "needs.classifier.outputs.fallback == 'true' }}",
            1,
        )
        self.assertTrue(
            any(
                "C bootstrap validator is missing no-fallback C route" in issue
                for issue in host_tools_pin_verification_issues(
                    missing_c_bootstrap_fallback_guard
                )
            )
        )
        c_bootstrap_with_activation_output = workflow_text.replace(
            "--expected-gates \"$EXPECTED_GATES\"\n",
            "--expected-gates \"$EXPECTED_GATES\" > \"$RUNNER_TEMP/host-tools-sha\"\n",
            1,
        )
        self.assertTrue(
            any(
                "must not emit activation or resolved-pin output" in issue
                for issue in host_tools_pin_verification_issues(
                    c_bootstrap_with_activation_output
                )
            )
        )
        strict_resolver_unconditional_skip = workflow_text.replace(
            "if: ${{ !(github.event_name == 'push'",
            "if: ${{ true || !(github.event_name == 'push'",
            1,
        )
        self.assertTrue(
            any(
                "strict host-tools resolver must remain active outside the exact C bootstrap route" in issue
                for issue in host_tools_pin_verification_issues(
                    strict_resolver_unconditional_skip
                )
            )
        )
        preflight_start = workflow_text.index("  host-tools-pin-preflight:\n")
        fetch_depth_start = workflow_text.index("          fetch-depth: 0\n", preflight_start)
        missing_pin_history = (
            workflow_text[:fetch_depth_start]
            + workflow_text[fetch_depth_start:].replace(
                "          fetch-depth: 0\n",
                "          fetch-depth: 1\n",
                1,
            )
        )
        self.assertTrue(
            any(
                "full target history" in issue
                for issue in host_tools_pin_verification_issues(missing_pin_history)
            )
        )
        missing_early_dependency = workflow_text.replace(
            "needs.host-tools-pin-preflight.result == 'success' &&",
            "",
            1,
        )
        self.assertTrue(
            any(
                "backend-static must explicitly require successful host-tools-pin-preflight" in issue
                for issue in host_tools_pin_verification_issues(missing_early_dependency)
            )
        )
        self.assertEqual(release_runtime_workflow_issues(workflow_text), [])
        runtime_match = re.search(
            r"^  release-runtime:\n(?P<block>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            workflow_text,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(runtime_match)
        assert runtime_match is not None
        runtime_block = runtime_match.group("block")
        self.assertIn("image: redis:7", runtime_block)
        missing_runtime_redis = workflow_text.replace(
            runtime_block,
            runtime_block.replace("    services:\n      redis:\n", "", 1),
            1,
        )
        self.assertTrue(
            any(
                "release-runtime fixture must declare isolated Redis DB 15" in issue
                for issue in release_runtime_workflow_issues(missing_runtime_redis)
            )
        )
        runtime_with_postgres = workflow_text.replace(
            runtime_block,
            runtime_block.replace(
                "    services:\n      redis:\n",
                "    services:\n      postgres:\n        image: postgres:16\n      redis:\n",
                1,
            ),
            1,
        )
        self.assertTrue(
            any(
                "release-runtime fixture must declare isolated Redis DB 15" in issue
                for issue in release_runtime_workflow_issues(runtime_with_postgres)
            )
        )
        missing_manual_route = workflow_text.replace(
            "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') &&",
            "(github.event_name == 'push') &&",
            1,
        )
        self.assertTrue(
            any(
                "manual route condition" in issue
                for issue in release_runtime_workflow_issues(missing_manual_route)
            )
        )
        real_job_start = workflow_text.index("  release-runtime-real:\n")
        next_job = re.search(
            r"^  [A-Za-z0-9_-]+:\n",
            workflow_text[real_job_start + len("  release-runtime-real:\n"):],
            re.MULTILINE,
        )
        real_job_end = (
            real_job_start + len("  release-runtime-real:\n") + next_job.start()
            if next_job is not None
            else len(workflow_text)
        )
        real_job_block = workflow_text[real_job_start:real_job_end]
        self.assertIn("github.ref == 'refs/heads/dev'", real_job_block)
        missing_dev_route = (
            workflow_text[:real_job_start]
            + real_job_block.replace(
                "github.ref == 'refs/heads/dev'",
                "github.ref == 'refs/heads/main'",
            )
            + workflow_text[real_job_end:]
        )
        self.assertNotIn("github.ref == 'refs/heads/dev'", real_job_block.replace(
            "github.ref == 'refs/heads/dev'",
            "github.ref == 'refs/heads/main'",
        ))
        self.assertTrue(
            any(
                "canonical dev ref condition" in issue
                for issue in release_runtime_workflow_issues(missing_dev_route)
            )
        )
        untrusted_pr_route = workflow_text.replace(
            "github.event.pull_request.head.repo.full_name == github.repository",
            "github.event.pull_request.head.repo.full_name != github.repository",
            1,
        )
        self.assertTrue(
            any(
                "same-repository dev PR head repository" in issue
                for issue in release_runtime_workflow_issues(untrusted_pr_route)
            )
        )
        repeated_real_job = real_job_block.replace(
            "needs.classifier.outputs.fallback == 'true' ||",
            "needs.classifier.outputs.fallback == 'true' ||\n      needs.classifier.outputs.deployable == 'true' ||",
            1,
        )
        repeated_ordinary_build = (
            workflow_text[:real_job_start]
            + repeated_real_job
            + workflow_text[real_job_end:]
        )
        self.assertTrue(
            any(
                "must not repeat the ordinary deployable push build" in issue
                for issue in release_runtime_workflow_issues(repeated_ordinary_build)
            )
        )
        missing_full_builder = workflow_text.replace(
            "$build_root/platform/tools/platform_build_release.sh",
            "$build_root/platform/tools/platform_build_live_qa_runtime.py",
            1,
        )
        self.assertTrue(
            any(
                "canonical release builder" in issue
                for issue in release_runtime_workflow_issues(missing_full_builder)
            )
        )
        release_publishing = workflow_text.replace(
            "      - name: Remove exact release size projection temporary directory",
            "      - name: Unapproved release artifact upload\n"
            "        uses: actions/upload-artifact@" + "a" * 40 + "\n"
            "      - name: Remove exact release size projection temporary directory",
            1,
        )
        self.assertTrue(
            any(
                "may publish only" in issue
                for issue in release_runtime_workflow_issues(release_publishing)
            )
        )
        reuse_upload_step = (
            "      - name: Upload canonical immutable release reuse input\n"
            "        if: ${{ success() && github.event_name == 'push' && github.ref == 'refs/heads/dev' }}\n"
            "        uses: actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f # v6.0.0\n"
            "        with:\n"
            "          name: platform-release-reuse-${{ github.run_id }}-${{ github.run_attempt }}\n"
            "          path: |\n"
            "            ${{ steps.real-runtime-build.outputs.reuse_archive_path }}\n"
            "            ${{ steps.real-runtime-build.outputs.reuse_checksum_path }}\n"
            "            ${{ steps.reuse-manifest.outputs.manifest_path }}\n"
            "          if-no-files-found: error\n"
            "          compression-level: 0\n"
            "          retention-days: 14\n"
        )
        self.assertEqual(workflow_text.count(reuse_upload_step), 1)
        for label, replacement in (
            (
                "unbound artifact name",
                reuse_upload_step.replace(
                    "platform-release-reuse-${{ github.run_id }}-${{ github.run_attempt }}",
                    "platform-release-reuse-latest",
                    1,
                ),
            ),
            (
                "arbitrary archive payload",
                reuse_upload_step.replace(
                    "${{ steps.real-runtime-build.outputs.reuse_archive_path }}",
                    "${{ github.workspace }}/release.tar.gz",
                    1,
                ),
            ),
            (
                "missing checksum",
                reuse_upload_step.replace(
                    "            ${{ steps.real-runtime-build.outputs.reuse_checksum_path }}\n",
                    "",
                    1,
                ),
            ),
            (
                "unbound manifest path",
                reuse_upload_step.replace(
                    "${{ steps.reuse-manifest.outputs.manifest_path }}",
                    "${{ github.workspace }}/reuse-manifest.json",
                    1,
                ),
            ),
            (
                "pull request upload",
                reuse_upload_step.replace(
                    "github.event_name == 'push' && github.ref == 'refs/heads/dev'",
                    "github.event_name == 'pull_request'",
                    1,
                ),
            ),
            (
                "missing success guard",
                reuse_upload_step.replace("success() && ", "", 1),
            ),
            (
                "compressed input",
                reuse_upload_step.replace("compression-level: 0", "compression-level: 6", 1),
            ),
            (
                "extended retention",
                reuse_upload_step.replace("retention-days: 14", "retention-days: 90", 1),
            ),
        ):
            altered = workflow_text.replace(reuse_upload_step, replacement, 1)
            with self.subTest(release_reuse_upload=label):
                self.assertTrue(
                    any(
                        "may publish only" in issue
                        for issue in release_runtime_workflow_issues(altered)
                    )
                )
        duplicated_reuse_upload = workflow_text.replace(
            reuse_upload_step,
            reuse_upload_step + reuse_upload_step,
            1,
        )
        self.assertTrue(
            any(
                "may publish only" in issue
                for issue in release_runtime_workflow_issues(duplicated_reuse_upload)
            )
        )
        upload_before_manifest = workflow_text.replace(
            reuse_upload_step + "\n",
            "",
            1,
        ).replace(
            "      - name: Create source-bound canonical release reuse manifest",
            reuse_upload_step + "\n      - name: Create source-bound canonical release reuse manifest",
            1,
        )
        self.assertTrue(
            any(
                "must follow the unique canonical builder and manifest proof" in issue
                for issue in release_runtime_workflow_issues(upload_before_manifest)
            )
        )
        obsolete_security_repack = workflow_text.replace(
            "      - name: Upload canonical immutable release reuse input",
            "      - name: Prove production-slug archive equivalence\n"
            "        run: platform_release_reuse.py compare\n"
            "      - name: Upload canonical immutable release reuse input",
            1,
        )
        self.assertTrue(
            any(
                "must not repeat production-slug packaging or equivalence" in issue
                for issue in release_runtime_workflow_issues(obsolete_security_repack)
            )
        )
        projection_upload_step = (
            "      - name: Upload evidence-only release size projection\n"
            "        if: ${{ success() }}\n"
            "        uses: actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f # v6.0.0\n"
            "        with:\n"
            "          name: platform-release-size-${{ github.run_id }}-${{ github.run_attempt }}\n"
            "          path: ${{ steps.real-runtime-build.outputs.projection_path }}\n"
            "          if-no-files-found: error\n"
            "          retention-days: 14\n"
        )
        self.assertEqual(workflow_text.count(projection_upload_step), 1)
        for label, replacement in (
            (
                "projection path",
                projection_upload_step.replace(
                    "path: ${{ steps.real-runtime-build.outputs.projection_path }}",
                    "path: ${{ github.workspace }}/release.tar.gz",
                    1,
                ),
            ),
            (
                "wildcard path",
                projection_upload_step.replace(
                    "path: ${{ steps.real-runtime-build.outputs.projection_path }}",
                    "path: ${{ steps.real-runtime-build.outputs.projection_path }}/**",
                    1,
                ),
            ),
            (
                "run-bound name",
                projection_upload_step.replace(
                    "platform-release-size-${{ github.run_id }}-${{ github.run_attempt }}",
                    "platform-release-size-latest",
                    1,
                ),
            ),
            (
                "unapproved action ref",
                projection_upload_step.replace(
                    "actions/upload-artifact@b7c566a772e6b6bfb58ed0dc250532a479d7789f # v6.0.0",
                    "actions/upload-artifact@v6.0.0",
                    1,
                ),
            ),
            (
                "missing-file policy",
                projection_upload_step.replace(
                    "if-no-files-found: error",
                    "if-no-files-found: warn",
                    1,
                ),
            ),
            (
                "retention",
                projection_upload_step.replace("retention-days: 14", "retention-days: 90", 1),
            ),
            ("missing upload", ""),
        ):
            altered = workflow_text.replace(projection_upload_step, replacement, 1)
            with self.subTest(release_projection_upload=label):
                self.assertTrue(
                    any(
                        "may publish only" in issue
                        for issue in release_runtime_workflow_issues(altered)
                    )
                )
        release_attestation = workflow_text.replace(
            "      - name: Remove exact release size projection temporary directory",
            "      - name: Unapproved release attestation\n"
            "        uses: actions/attest-build-provenance@" + "a" * 40 + "\n"
            "      - name: Remove exact release size projection temporary directory",
            1,
        )
        self.assertTrue(
            any(
                "must not publish" in issue
                for issue in release_runtime_workflow_issues(release_attestation)
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            action_file = Path(directory) / "action.yml"
            action_file.write_text(
                "\n".join(
                    (
                        "runs:",
                        "  using: composite",
                        "  steps:",
                        "    - uses: ./local-action",
                        "    - uses: actions/checkout@" + "a" * 40,
                        "    - uses: actions/setup-python@v6",
                        "    - uses: unapproved/action@" + "b" * 40,
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            action_issues = action_pin_issues([action_file])
            self.assertEqual(len(action_issues), 2)
            self.assertTrue(any("40-character commit SHA" in item for item in action_issues))
            self.assertTrue(any("owner 'unapproved'" in item for item in action_issues))
        production_text = PRODUCTION_WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(_production_secret_scope_issues(production_text), [])
        shared_verifier_path = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "platform_host_tools_installed_check.py"
        )
        shared_verifier_source = shared_verifier_path.read_text(encoding="utf-8")
        release_builder_path = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "platform_build_release.sh"
        )
        release_builder_source = release_builder_path.read_text(encoding="utf-8")
        batch_contract_mutations = (
            (
                "stat batch command",
                shared_verifier_source.replace(
                    '"%F:%u:%g:%h:%a:%n"',
                    '"%F:%u:%g:%h:%a"',
                    1,
                ),
            ),
            (
                "digest batch stage",
                shared_verifier_source.replace(
                    'stage="member_digest",\n        timeout=60,',
                    'stage="root_digest",\n        timeout=60,',
                    1,
                ),
            ),
            (
                "exact metadata comparison",
                shared_verifier_source.replace(
                    "if metadata != expected_metadata:",
                    "if metadata == expected_metadata:",
                    1,
                ),
            ),
            (
                "exact digest comparison",
                shared_verifier_source.replace(
                    "if actual_digests != expected_digests:",
                    "if actual_digests == expected_digests:",
                    1,
                ),
            ),
            (
                "manifest root recheck",
                shared_verifier_source.replace(
                    '(f"{generation}/manifest.json", manifest_hash, "444"),',
                    "",
                    1,
                ),
            ),
            (
                "capabilities root recheck",
                shared_verifier_source.replace(
                    '(f"{generation}/capabilities.txt", capabilities_hash, "444"),',
                    "",
                    1,
                ),
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            fixture_root = Path(directory)
            fixture_tools = fixture_root / "tools"
            fixture_tools.mkdir()
            fixture_helper = fixture_tools / "platform_host_tools_installed_check.py"
            fixture_release_builder = fixture_tools / "platform_build_release.sh"
            fixture_release_builder.write_text(release_builder_source, encoding="utf-8")
            for label, altered_source in batch_contract_mutations:
                with self.subTest(host_tools_batch_contract=label):
                    self.assertNotEqual(altered_source, shared_verifier_source)
                    fixture_helper.write_text(altered_source, encoding="utf-8")
                    with patch(
                        "tools.platform_verify_contract.PLATFORM_ROOT",
                        fixture_root,
                    ):
                        issues = _production_secret_scope_issues(production_text)
                    self.assertTrue(
                        any("shared host verifier" in issue for issue in issues),
                        issues,
                    )
        build_block = _workflow_job_block(production_text, "build-deploy-release")
        host_gated_build = build_block.replace(
            "      - validate-classifier\n",
            "      - validate-classifier\n      - host-capability-preflight\n",
            1,
        ).replace(
            "      needs.validate-classifier.result == 'success' &&\n",
            "      needs.validate-classifier.result == 'success' &&\n"
            "      needs.host-capability-preflight.result == 'success' &&\n",
            1,
        )
        with self.subTest(release_parallel_build="host-gated candidate rejected"):
            self.assertTrue(
                any(
                    "normal deploy builder must have no host-capability or baseline-proof ancestor" in issue
                    for issue in _production_secret_scope_issues(
                        production_text.replace(build_block, host_gated_build, 1)
                    )
                )
            )
        classifier_block = _workflow_job_block(production_text, "validate-classifier")
        transitive_host_gate = classifier_block.replace(
            "    needs: validate-dispatch\n",
            "    needs:\n      - validate-dispatch\n      - host-capability-preflight\n",
            1,
        )
        with self.subTest(release_parallel_build="transitive host gate rejected"):
            self.assertTrue(
                any(
                    "normal deploy builder must have no host-capability or baseline-proof ancestor" in issue
                    for issue in _production_secret_scope_issues(
                        production_text.replace(classifier_block, transitive_host_gate, 1)
                    )
                )
            )
        noop_block = _workflow_job_block(production_text, "publish-noop-source-receipt")
        noop_without_host_need = noop_block.replace("      - host-capability-preflight\n", "", 1)
        with self.subTest(release_noop_baseline="direct host output requires need"):
            self.assertTrue(
                any(
                    "no-op source receipt must depend on host capability" in issue
                    for issue in _production_secret_scope_issues(
                        production_text.replace(noop_block, noop_without_host_need, 1)
                    )
                )
            )
        deploy_step_name = "      - name: Run production preflight or deployment\n"
        workflow_with_optional_deploy = production_text.replace(
            deploy_step_name, deploy_step_name + "        continue-on-error: true\n", 1
        )
        with self.subTest(release_production_failure="deploy cannot be best-effort"):
            self.assertTrue(
                any(
                    "production step must propagate failure: Run production preflight or deployment" in issue
                    for issue in _production_secret_scope_issues(workflow_with_optional_deploy)
                )
            )
        receipt_optional_expression = (
            "continue-on-error: ${{ inputs.mode == 'recovery-deploy' || "
            "(inputs.mode == 'baseline-reconcile' "
            "&& steps.production_deploy.outputs.deployed_source_sha == '') }}"
        )
        for receipt_name in (
            "Create exact actual-deployment mode receipt",
            "Upload exact actual-deployment mode receipt",
        ):
            receipt_start = production_text.index(f"      - name: {receipt_name}\n")
            receipt_end = production_text.index("\n      - name:", receipt_start + 1)
            receipt_step = production_text[receipt_start:receipt_end]
            for label, invalid_expression in (
                ("all modes best-effort", "continue-on-error: true"),
                (
                    "deploy best-effort",
                    "continue-on-error: ${{ inputs.mode == 'deploy' }}",
                ),
                (
                    "app-bearing baseline best-effort",
                    receipt_optional_expression.replace("deployed_source_sha == ''", "deployed_source_sha != ''", 1),
                ),
            ):
                invalid_receipt_step = receipt_step.replace(
                    receipt_optional_expression,
                    invalid_expression,
                    1,
                )
                altered = production_text.replace(receipt_step, invalid_receipt_step, 1)
                with self.subTest(actual_deployment_receipt=receipt_name, mode=label):
                    self.assertTrue(
                        any(
                            f"{receipt_name} must fail closed for deploy and app-bearing baseline reconciliation" in issue
                            for issue in _production_secret_scope_issues(altered)
                        )
                    )
        reconciliation_start = production_text.index(
            "      - name: Upload opened-release reconciliation evidence\n"
        )
        reconciliation_end = production_text.index("\n      - name:", reconciliation_start + 1)
        reconciliation_step = production_text[reconciliation_start:reconciliation_end]
        reconciliation_best_effort = reconciliation_step.replace(
            "      - name: Upload opened-release reconciliation evidence\n",
            "      - name: Upload opened-release reconciliation evidence\n        continue-on-error: true\n",
            1,
        )
        with self.subTest(reconciliation_evidence="upload failure must fail deploy"):
            self.assertTrue(
                any(
                    "production step must propagate failure: Upload opened-release reconciliation evidence" in issue
                    for issue in _production_secret_scope_issues(
                        production_text.replace(reconciliation_step, reconciliation_best_effort, 1)
                    )
                )
            )
        successful_status_start = production_text.index("      - name: Mark production deployment successful\n")
        successful_status_end = production_text.index("\n      - name:", successful_status_start + 1)
        successful_status_step = production_text[successful_status_start:successful_status_end]
        early_success = production_text.replace(successful_status_step, "", 1).replace(
            "      - name: Create exact actual-deployment mode receipt\n",
            successful_status_step + "\n      - name: Create exact actual-deployment mode receipt\n",
            1,
        )
        with self.subTest(reconciliation_evidence="success status follows durable evidence"):
            self.assertTrue(
                any(
                    "production success status must follow receipt uploads and private receipt cleanup" in issue
                    for issue in _production_secret_scope_issues(early_success)
                )
            )
        timing_upload = "      - name: Upload private release timing evidence\n        if: ${{ always() }}\n        continue-on-error: true\n"
        with self.subTest(release_timing_failure="evidence remains best-effort"):
            self.assertTrue(
                any(
                    "Upload private release timing evidence must remain diagnostic" in issue
                    for issue in _production_secret_scope_issues(
                        production_text.replace(
                            timing_upload,
                            timing_upload.replace("        continue-on-error: true\n", "", 1),
                            1,
                        )
                    )
                )
            )
        host_start = production_text.index("  host-capability-preflight:")
        host_end = production_text.index("  build-release:", host_start)
        host_block = production_text[host_start:host_end]
        wrong_source_ref = host_block.replace(
            "ref: ${{ env.TARGET_SHA }}", "ref: refs/heads/dev", 1
        )
        with self.subTest(host_verifier_checkout="wrong source ref"):
            self.assertTrue(
                any(
                    "checkout the exact target" in issue
                    for issue in _production_secret_scope_issues(
                        production_text[:host_start] + wrong_source_ref + production_text[host_end:]
                    )
                )
            )
        missing_dispatch_binding = host_block.replace(
            "needs.validate-dispatch.result == 'success'", "needs.validate-dispatch.result == 'skipped'", 1
        )
        with self.subTest(host_verifier_checkout="missing provenance dependency"):
            self.assertTrue(
                any(
                    "exact dispatch provenance" in issue
                    for issue in _production_secret_scope_issues(
                        production_text[:host_start] + missing_dispatch_binding + production_text[host_end:]
                    )
                )
            )
        missing_shared_verifier = host_block.replace(
            '"$GITHUB_WORKSPACE/target-source/platform/tools/platform_host_tools_installed_check.py"',
            '"$GITHUB_WORKSPACE/target-source/platform/tools/other.py"',
            1,
        )
        with self.subTest(host_verifier_checkout="missing shared verifier"):
            self.assertTrue(
                any(
                    "shared verifier" in issue
                    for issue in _production_secret_scope_issues(
                        production_text[:host_start] + missing_shared_verifier + production_text[host_end:]
                    )
                )
            )
        capability_audit_issue = "exact v3/v4 capability layout"
        for marker in (
            'source_sha != sys.argv[8] or version != sys.argv[9]',
            'if version == "production-host-tools-v3":',
            'elif version == "production-host-tools-v4":',
            'capabilities_path.read_text(encoding="ascii") != expected_capabilities',
        ):
            with self.subTest(host_tools_capability_contract=marker):
                altered = production_text.replace(marker, "", 1)
                self.assertTrue(
                    any(
                        capability_audit_issue in issue
                        for issue in _production_secret_scope_issues(altered)
                    )
                )
        cpu_append = '              capabilities += ("cpu_diagnostic_plan_control",)\n'
        moved_cpu_append = production_text.replace(cpu_append, "", 1).replace(
            '          else:\n              raise SystemExit("host-tools toolset version is unsupported")\n'
            '          expected_paths = files | {"capabilities.txt"}',
            '          else:\n              raise SystemExit("host-tools toolset version is unsupported")\n'
            '          capabilities += ("cpu_diagnostic_plan_control",)\n'
            '          expected_paths = files | {"capabilities.txt"}',
            1,
        )
        with self.subTest(host_tools_capability_contract="CPU capability moved outside v4"):
            self.assertNotEqual(moved_cpu_append, production_text)
            self.assertTrue(
                any(
                    "CPU diagnostic capability must be added only in the exact v4 branch" in issue
                    for issue in _production_secret_scope_issues(moved_cpu_append)
                )
            )
        missing_legacy_source_binding = production_text.replace(
            '"retained_load_source_binding", ', "", 1
        )
        with self.subTest(host_tools_capability_contract="legacy source-binding capability removed"):
            self.assertTrue(
                any(
                    "exact legacy v3 capability tuple" in issue
                    for issue in _production_secret_scope_issues(missing_legacy_source_binding)
                )
            )
        cpu_in_legacy_capabilities = production_text.replace(
            '              "retained_load_source_binding", "python_isolated", "python_bytecode_disabled",\n          )',
            '              "retained_load_source_binding", "python_isolated", "python_bytecode_disabled", "cpu_diagnostic_plan_control",\n          )',
            1,
        )
        with self.subTest(host_tools_capability_contract="CPU capability added to legacy tuple"):
            self.assertTrue(
                any(
                    "exact legacy v3 capability tuple" in issue
                    for issue in _production_secret_scope_issues(cpu_in_legacy_capabilities)
                )
            )
        version_plumbing_issue = "trusted pinned toolset version"
        for marker in (
            "host_tools_toolset_version: ${{ steps.build-host-tools-bundle.outputs.host_tools_toolset_version }}",
            "printf 'host_tools_toolset_version=%s\\n' \"$host_tools_toolset_version\" >> \"$GITHUB_OUTPUT\"",
            "host_tools_toolset_version: ${{ needs.build-host-tools.outputs.host_tools_toolset_version }}",
            "HOST_TOOLS_TOOLSET_VERSION: ${{ needs.build-host-tools.outputs.host_tools_toolset_version }}",
            "HOST_TOOLS_TOOLSET_VERSION: ${{ needs.host-capability-preflight.outputs.host_tools_toolset_version }}",
        ):
            with self.subTest(host_tools_version_plumbing=marker):
                altered = production_text.replace(marker, "", 1)
                self.assertTrue(
                    any(
                        version_plumbing_issue in issue
                        for issue in _production_secret_scope_issues(altered)
                    )
                )
        self.assertEqual(collect_issues(), [])
        with tempfile.TemporaryDirectory() as directory:
            temporary_root = Path(directory)
            package_path = temporary_root / "package.json"
            package = json.loads(WEB_PACKAGE.read_text(encoding="utf-8"))
            package["scripts"]["test:image-inventory:webkit"] = (
                "../../tools/platform_node.sh ./node_modules/@playwright/test/cli.js "
                "test --config=playwright.live.config.ts --project=live-webkit-mobile"
            )
            package_path.write_text(json.dumps(package), encoding="utf-8")
            with patch("tools.platform_verify_contract.WEB_PACKAGE", package_path):
                package_issues = collect_issues()
            self.assertTrue(
                any(
                    "dedicated hermetic WebKit project" in issue
                    for issue in package_issues
                )
            )

            config_path = temporary_root / "image-inventory.config.ts"
            config_path.write_text(
                WEB_IMAGE_INVENTORY_CONFIG.read_text(encoding="utf-8").replace(
                    'name: "webkit-mobile"', 'name: "live-webkit-mobile"', 1
                ),
                encoding="utf-8",
            )
            with patch(
                "tools.platform_verify_contract.WEB_IMAGE_INVENTORY_CONFIG",
                config_path,
            ):
                config_issues = collect_issues()
            self.assertTrue(
                any(
                    "isolated WebKit fixture" in issue for issue in config_issues
                )
            )

            config_with_server_path = temporary_root / "image-inventory-server.config.ts"
            config_with_server_path.write_text(
                WEB_IMAGE_INVENTORY_CONFIG.read_text(encoding="utf-8")
                + "\nwebServer: [],\n",
                encoding="utf-8",
            )
            with patch(
                "tools.platform_verify_contract.WEB_IMAGE_INVENTORY_CONFIG",
                config_with_server_path,
            ):
                config_server_issues = collect_issues()
            self.assertTrue(
                any(
                    "must not start a web or API server" in issue
                    for issue in config_server_issues
                )
            )

            spec_path = temporary_root / "live-image-inventory.spec.ts"
            spec_path.write_text(
                WEB_IMAGE_INVENTORY_SPEC.read_text(encoding="utf-8")
                + '\nconst forbiddenOrigin = "https://old-sparky.com";\n',
                encoding="utf-8",
            )
            with patch(
                "tools.platform_verify_contract.WEB_IMAGE_INVENTORY_SPEC", spec_path
            ):
                spec_issues = collect_issues()
            self.assertTrue(
                any(
                    "synthetic image/API routes" in issue for issue in spec_issues
                )
            )

            spec_with_live_gate_path = temporary_root / "live-gate-image-inventory.spec.ts"
            spec_with_live_gate_path.write_text(
                WEB_IMAGE_INVENTORY_SPEC.read_text(encoding="utf-8")
                + '\nconst liveGate = "PLAYWRIGHT_LIVE_BASE_URL";\n',
                encoding="utf-8",
            )
            with patch(
                "tools.platform_verify_contract.WEB_IMAGE_INVENTORY_SPEC",
                spec_with_live_gate_path,
            ):
                live_gate_issues = collect_issues()
            self.assertTrue(
                any(
                    "synthetic image/API routes" in issue
                    for issue in live_gate_issues
                )
            )

            runner_path = temporary_root / "web-hermetic.sh"
            runner = WEB_HERMETIC_RUNNER.read_text(encoding="utf-8")
            runner_without_build_dir = runner.replace(
                'PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \\\n  "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit',
                '  "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit',
                1,
            )
            self.assertNotEqual(runner_without_build_dir, runner)
            runner_path.write_text(runner_without_build_dir, encoding="utf-8")
            with patch(
                "tools.platform_verify_contract.WEB_HERMETIC_RUNNER", runner_path
            ):
                runner_issues = collect_issues()
            self.assertTrue(
                any(
                    "isolated WebKit inventory" in issue for issue in runner_issues
                )
            )

            runner_without_browser_root = runner.replace(
                'PLAYWRIGHT_BROWSERS_PATH="$BUILD_DIR/browsers" \\\nPLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \\\n  "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit',
                'PLATFORM_WEB_HERMETIC_BUILD_DIR="$BUILD_DIR" \\\n  "$TOOLS_DIR/platform_web_npm.sh" run test:image-inventory:webkit',
                1,
            )
            self.assertNotEqual(runner_without_browser_root, runner)
            runner_path.write_text(runner_without_browser_root, encoding="utf-8")
            with patch(
                "tools.platform_verify_contract.WEB_HERMETIC_RUNNER", runner_path
            ):
                browser_root_issues = collect_issues()
            self.assertTrue(
                any(
                    "isolated WebKit inventory" in issue
                    for issue in browser_root_issues
                )
            )
        synthetic_setup_job = SECURITY_WORKFLOW.read_text(encoding="utf-8") + """
  synthetic-python:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/setup-python@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
        with:
          python-version: "3.12"
          cache: pip
          cache-dependency-path: platform/requirements-ci.lock.txt
"""
        dependency_issues = _ci_dependency_issues(synthetic_setup_job)
        self.assertTrue(
            any(
                "Python CI job synthetic-python must invoke the canonical installer exactly once"
                in issue
                for issue in dependency_issues
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            component_dir = Path(directory)
            _write_backend_component_fixture(component_dir)
            aggregate = verify_backend_components(component_dir)
            self.assertEqual(aggregate["status"], "passed")
            expected_backend_count = int(EXPECTED_SNAPSHOT["backend_test_count"])
            self.assertEqual(aggregate["tests_selected"], expected_backend_count)
            self.assertEqual(aggregate["tests_run"], expected_backend_count)
            expected_ids = aggregate["expected_ids"]
            self.assertEqual(aggregate["executed_ids"], expected_ids)
            self.assertEqual(len(aggregate["timings"]), expected_backend_count)
            restore_id = next(
                case.test_id for case in discover_test_cases()
                if case.module == "test_platform_backup_restore_drill"
                and case.method_name == "test_isolated_restore_signal_cleanup_under_root"
            )
            restore_timing = next(item for item in aggregate["timings"] if item["test_id"] == restore_id)
            self.assertEqual(restore_timing["outcome"], "passed")
            self.assertNotIn(restore_id, aggregate["skipped"])

        mailbox_skip_id = (
            "tests.test_platform_live_qa_mailbox_helper.MailboxHelperTests."
            "test_live_shared_env_metadata_matches_reviewed_contour_when_present"
        )
        mailbox_skip_reason = "production shared env path is absent"
        self.assertEqual(
            INTENTIONAL_SKIP_IDS,
            {mailbox_skip_id: mailbox_skip_reason},
        )
        mailbox_case = next(case for case in discover_test_cases() if case.test_id == mailbox_skip_id)
        self.assertEqual(mailbox_case.contour, "backend-privileged")
        with tempfile.TemporaryDirectory() as directory:
            component_dir = Path(directory)
            _write_backend_component_fixture(component_dir)
            summary_path = component_dir / "backend-privileged-remaining" / "summary.json"
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            summary["skipped"] = [mailbox_skip_id]
            summary["skipped_count"] = 1
            summary["skip_reasons"] = {mailbox_skip_id: mailbox_skip_reason}
            timing = next(item for item in summary["timings"] if item["test_id"] == mailbox_skip_id)
            timing["outcome"] = "skipped"
            summary_path.write_text(json.dumps(summary), encoding="utf-8")
            aggregate = verify_backend_components(component_dir)
            self.assertEqual(aggregate["status"], "passed")
            self.assertEqual(aggregate["skipped"], [mailbox_skip_id])

        mutations = (
            "duplicate executed ID",
            "out-of-order executed IDs",
            "unexpected executed ID",
            "missing executed ID",
            "empty timings",
            "invalid timing duration",
            "tests_run mismatch",
            "unapproved isolated restore skip",
            "out-of-order manifest IDs",
            "duplicate manifest artifact",
        )
        for mutation in mutations:
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as directory:
                component_dir = Path(directory)
                _write_backend_component_fixture(component_dir)
                summary_path = (
                    component_dir / "backend-unit" / "summary.json"
                )
                summary = json.loads(summary_path.read_text(encoding="utf-8"))
                if mutation == "duplicate executed ID":
                    summary["executed_ids"] = [
                        summary["expected_ids"][0],
                        *summary["expected_ids"],
                    ]
                elif mutation == "out-of-order executed IDs":
                    summary["executed_ids"][0:2] = summary["executed_ids"][0:2][::-1]
                elif mutation == "unexpected executed ID":
                    summary["executed_ids"][0] = "tests.unexpected.TestCase.test_not_catalogued"
                elif mutation == "missing executed ID":
                    summary["executed_ids"] = summary["executed_ids"][:-1]
                elif mutation == "empty timings":
                    summary["timings"] = []
                elif mutation == "invalid timing duration":
                    summary["timings"][0]["duration_ms"] = -1
                elif mutation == "tests_run mismatch":
                    summary["tests_run"] -= 1
                elif mutation == "unapproved isolated restore skip":
                    restore_id = next(
                        case.test_id for case in discover_test_cases()
                        if case.module == "test_platform_backup_restore_drill"
                        and case.method_name == "test_isolated_restore_signal_cleanup_under_root"
                    )
                    summary_path = (
                        component_dir / "backend-privileged-rollback-restore" / "summary.json"
                    )
                    summary = json.loads(summary_path.read_text(encoding="utf-8"))
                    self.assertIn(restore_id, summary["expected_ids"])
                    self.assertIn(restore_id, summary["executed_ids"])
                    summary["skipped"] = [restore_id]
                    summary["skipped_count"] = 1
                    summary["skip_reasons"] = {
                        restore_id: "isolated restore unexpectedly skipped"
                    }
                    timing = next(item for item in summary["timings"] if item["test_id"] == restore_id)
                    timing["outcome"] = "skipped"
                    summary_path.write_text(json.dumps(summary), encoding="utf-8")
                elif mutation == "out-of-order manifest IDs":
                    manifest_path = component_dir / "backend-unit" / "manifest.json"
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                    manifest["tests"][0:2] = manifest["tests"][0:2][::-1]
                    manifest_path.write_text(
                        json.dumps(manifest), encoding="utf-8"
                    )
                else:
                    manifest_path = component_dir / "backend-unit" / "manifest.json"
                    duplicate_path = component_dir / "duplicate" / "manifest.json"
                    duplicate_path.parent.mkdir(parents=True, exist_ok=True)
                    duplicate_path.write_text(
                        manifest_path.read_text(encoding="utf-8"),
                        encoding="utf-8",
                    )
                if mutation not in {"out-of-order manifest IDs", "duplicate manifest artifact"}:
                    summary_path.write_text(json.dumps(summary), encoding="utf-8")
                with self.assertRaises(ValueError):
                    verify_backend_components(component_dir)

    def test_backend_and_unknown_workflow_gate_extraction(self) -> None:
        text = """
          run: python3 platform/tools/platform_verify.py backend
          run: python3 platform/tools/platform_verify.py no-such-gate
          run: python3 tools/platform_early_change_checks.py --contour verification-contract \\
            --manifest route.json
        """
        self.assertEqual(
            extract_gate_invocations(text),
            ["backend", "no-such-gate", "verification-contract"],
        )
        runtime_ids = set(RELEASE_RUNTIME_TEST_IDS)
        self.assertEqual(len(runtime_ids), 14)
        remaining_ids = {
            case.test_id
            for case in cases_for_backend_privileged_shard(
                "remaining", discover_test_cases()
            )
        }
        other_ids = {
            case.test_id
            for shard in BACKEND_PRIVILEGED_SHARDS if shard != "remaining"
            for case in cases_for_backend_privileged_shard(shard, discover_test_cases())
        }
        self.assertTrue(runtime_ids <= remaining_ids)
        self.assertFalse(runtime_ids & other_ids)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLATFORM_RUNTIME_DUPLICATE_OWNER", None)
            full_remaining = _select_cases(
                "backend-privileged", (), "remaining"
            )
        self.assertTrue(runtime_ids <= {case.test_id for case in full_remaining})
        with patch.dict(
            os.environ,
            {
                "PLATFORM_RUNTIME_DUPLICATE_OWNER": "release-runtime",
                "GITHUB_ACTIONS": "true",
                "GITHUB_EVENT_NAME": "push",
                "GITHUB_REF": "refs/heads/dev",
                "GITHUB_SHA": "a" * 40,
                "RUNNER_OS": "Linux",
                "RUNNER_ENVIRONMENT": "github-hosted",
            },
        ):
            split_remaining = _select_cases(
                "backend-privileged", (), "remaining"
            )
            for shard in BACKEND_PRIVILEGED_SHARDS:
                if shard != "remaining":
                    with self.subTest(shard=shard), self.assertRaises(SystemExit):
                        _select_cases("backend-privileged", (), shard)
        self.assertEqual(
            {case.test_id for case in full_remaining}
            - {case.test_id for case in split_remaining},
            runtime_ids,
        )

        workflow = yaml.safe_load(SECURITY_WORKFLOW.read_text(encoding="utf-8"))
        shard_env = next(
            step.get("env", {})
            for step in workflow["jobs"]["backend-privileged"]["steps"]
            if step.get("name") == "Run serial privileged catalog shard exactly once as root"
        )
        owner_predicate = shard_env["PLATFORM_RUNTIME_DUPLICATE_OWNER"]
        self.assertIn("matrix.shard == 'remaining'", owner_predicate)
        required_predicate = workflow["jobs"]["backend"]["env"]["PLATFORM_BACKEND_RUNTIME_REQUIRED"]
        for expression in (
            "needs.classifier.outputs.runtime_sensitive == 'true'",
            "needs.classifier.outputs.fallback == 'true'",
            "github.event_name == 'push'",
            "github.ref == 'refs/heads/dev'",
            "needs.classifier.outputs.class == 'full'",
            "needs.classifier.outputs.deployable == 'true'",
        ):
            self.assertIn(expression, owner_predicate)
            self.assertIn(expression, required_predicate)
        self.assertIn("release-runtime", workflow["jobs"]["backend"]["needs"])
        backend_aggregate_run = workflow["jobs"]["backend"]["steps"][3]["run"]
        self.assertIn("platform_verify.py backend", backend_aggregate_run)
        self.assertNotIn("${aggregate_args[@]}", backend_aggregate_run)
        self.assertIn("--manifest ci-backend/release-runtime/manifest.json", SECURITY_WORKFLOW.read_text(encoding="utf-8"))

        source_sha = "b" * 40
        with tempfile.TemporaryDirectory() as directory:
            component_dir = Path(directory)
            _write_backend_component_fixture(component_dir)
            full_aggregate = verify_backend_components(component_dir)
            self.assertEqual(full_aggregate["status"], "passed")
            self.assertEqual(
                full_aggregate["tests_run"],
                int(EXPECTED_SNAPSHOT["backend_test_count"]),
            )
            privileged_components = {f"backend-privileged:{name}" for name in BACKEND_PRIVILEGED_SHARDS}
            self.assertTrue(privileged_components <= set(full_aggregate["components"]))
            shard_manifest = component_dir / "backend-privileged-recovery-first" / "manifest.json"
            original = shard_manifest.read_bytes()
            shard_manifest.unlink()
            with self.assertRaisesRegex(ValueError, "missing backend component manifests"):
                verify_backend_components(component_dir)
            shard_manifest.write_bytes(original)
            extra = component_dir / "extra"
            extra.mkdir()
            extra_manifest = extra / "manifest.json"
            extra_manifest.write_bytes(original)
            with self.assertRaisesRegex(ValueError, "duplicate backend component manifest"):
                verify_backend_components(component_dir)
            extra_manifest.write_text(json.dumps({**json.loads(original), "shard": "unknown"}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unexpected backend component manifest"):
                verify_backend_components(component_dir)
            extra_manifest.unlink()
            remaining_root = component_dir / "backend-privileged-remaining"
            remaining_manifest_path = remaining_root / "manifest.json"
            remaining_summary_path = remaining_root / "summary.json"
            remaining_manifest = json.loads(remaining_manifest_path.read_text(encoding="utf-8"))
            remaining_summary = json.loads(remaining_summary_path.read_text(encoding="utf-8"))
            runtime_ids = set(RELEASE_RUNTIME_TEST_IDS)
            remaining_manifest["tests"] = [
                entry for entry in remaining_manifest["tests"] if entry["id"] not in runtime_ids
            ]
            remaining_ids = [entry["id"] for entry in remaining_manifest["tests"]]
            remaining_manifest_path.write_text(json.dumps(remaining_manifest), encoding="utf-8")
            remaining_timings = [
                timing for timing in remaining_summary["timings"]
                if timing["test_id"] not in runtime_ids
            ]
            remaining_summary.update(
                tests_selected=len(remaining_ids),
                tests_run=len(remaining_ids),
                expected_ids=remaining_ids,
                executed_ids=remaining_ids,
                test_id_digest=test_id_digest(remaining_ids),
                timings=remaining_timings,
            )
            remaining_summary_path.write_text(json.dumps(remaining_summary), encoding="utf-8")

            runtime_root = component_dir / "release-runtime"
            runtime_root.mkdir()
            all_cases = {case.test_id: case for case in discover_test_cases()}
            runtime_cases = [all_cases[test_id] for test_id in sorted(runtime_ids)]
            runtime_manifest = {
                "schema": 1,
                "contour": "backend-privileged",
                "component": "release-runtime",
                "source_sha": source_sha,
                "aggregate": False,
                "serial": True,
                "tests": [
                    {
                        "id": case.test_id,
                        "module": case.module,
                        "class": case.class_name,
                        "method": case.method_name,
                        "line": case.line,
                        "async": case.is_async,
                        "owner": case.contour,
                    }
                    for case in runtime_cases
                ],
            }
            (runtime_root / "manifest.json").write_text(json.dumps(runtime_manifest), encoding="utf-8")
            runtime_summary = {
                "schema": 1,
                "contour": "backend-privileged",
                "component": "release-runtime",
                "source_sha": source_sha,
                "status": "passed",
                "tests_selected": len(runtime_ids),
                "tests_run": len(runtime_ids),
                "failures": 0,
                "errors": 0,
                "expected_failures": 0,
                "unexpected_successes": 0,
                "skipped": [],
                "skipped_count": 0,
                "skip_reasons": {},
                "expected_ids": sorted(runtime_ids),
                "executed_ids": sorted(runtime_ids),
                "missing_ids": [],
                "duplicate_ids": [],
                "unexpected_ids": [],
                "unexpected_skips": [],
                "execution_complete": True,
                "elapsed_ms": 14.0,
                "timeout_seconds": CONTOUR_TIMEOUT_SECONDS["backend-privileged"],
                "test_id_digest": test_id_digest(sorted(runtime_ids)),
                "timings": [
                    {
                        "test_id": test_id,
                        "duration_ms": 1.0,
                        "outcome": "passed",
                    }
                    for test_id in sorted(runtime_ids)
                ],
            }
            (runtime_root / "summary.json").write_text(json.dumps(runtime_summary), encoding="utf-8")
            with patch.dict(os.environ, {"GITHUB_SHA": source_sha}):
                aggregate = verify_backend_components(component_dir, runtime_required=True)
            self.assertEqual(aggregate["status"], "passed")
            self.assertEqual(aggregate["tests_selected"], int(EXPECTED_SNAPSHOT["backend_test_count"]))
            self.assertEqual(aggregate["tests_run"], aggregate["tests_selected"])
            self.assertEqual(aggregate["components"][-1], "release-runtime")
            self.assertEqual(aggregate["executed_ids"], full_aggregate["executed_ids"])
            self.assertEqual(aggregate["expected_ids"], full_aggregate["expected_ids"])
            self.assertEqual(len(aggregate["timings"]), aggregate["tests_selected"])
            (runtime_root / "manifest.json").unlink()
            with patch.dict(os.environ, {"GITHUB_SHA": source_sha}):
                with self.assertRaisesRegex(ValueError, "missing backend component manifests"):
                    verify_backend_components(component_dir, runtime_required=True)

    def test_load_profiles_are_unique_and_have_stable_digests(self) -> None:
        profiles = load_profiles()
        self.assertEqual(
            set(profiles),
            {
                "ready-vote-slo-v2",
                "tournament-lifecycle-10k-v1",
                "ready-vote-transport-pair-v1",
                "ready-vote-capacity-ramp-v2",
                "ready-vote-saturation-ramp-v4",
                "ready-vote-stress-15k-v2",
                "ready-vote-stress-20k-v2",
                "ready-vote-spike-v1",
                "read-mix-human-v2",
                "read-mix-stress-v2",
                "read-mix-concurrency-ramp-v1",
                "authenticated-page-load-v1",
                "authenticated-page-load-v2",
            },
        )
        lifecycle = get_profile("tournament-lifecycle-10k-v1")
        self.assertEqual(lifecycle["mode"], "external-tournament-lifecycle")
        self.assertEqual(lifecycle["fixture"], {
            "tournament_count": 20, "users_per_tournament": 500, "setup_concurrency": 20, "max_total_users": 10000,
        })
        self.assertEqual(lifecycle["traffic"]["retry"]["max_retries"], 0)
        profile = get_profile("ready-vote-slo-v2")
        self.assertEqual(profile_digest(profile), profile_digest(dict(reversed(profile.items()))))
        canonical = '{"label":"тест","traffic":{"rate":2,"stages":[1,2]}}'.encode("utf-8")
        for sample in (
            {"traffic": {"stages": [1, 2], "rate": 2}, "label": "тест"},
            {"label": "тест", "traffic": {"rate": 2, "stages": [1, 2]}},
        ):
            with self.subTest(sample=sample):
                self.assertEqual(profile_digest(sample), hashlib.sha256(canonical).hexdigest())
        changed = {"label": "тест", "traffic": {"rate": 3, "stages": [1, 2]}}
        changed_canonical = '{"label":"тест","traffic":{"rate":3,"stages":[1,2]}}'.encode("utf-8")
        self.assertEqual(profile_digest(changed), hashlib.sha256(changed_canonical).hexdigest())
        self.assertNotEqual(profile_digest(changed), hashlib.sha256(canonical).hexdigest())
        self.assertEqual(profile["execution"]["generator"], "GitHub-hosted external runner")
        self.assertEqual(profile["acceptance"]["kind"], "slo")
        self.assertEqual(
            profile["acceptance"]["accepted_request_latency"],
            {"p50_ms": 250, "p90_ms": 400, "p95_ms": 600, "p99_ms": 1000},
        )
        self.assertEqual(
            get_profile("authenticated-page-load-v1").get(
                "client_transport", "urllib-http1-close"
            ),
            "urllib-http1-close",
        )
        self.assertEqual(
            get_profile("authenticated-page-load-v2")["client_transport"],
            "http1-keepalive",
        )

    def test_stress_and_capacity_profiles_have_distinct_semantics(self) -> None:
        stress = get_profile("ready-vote-stress-15k-v2")
        capacity = get_profile("ready-vote-capacity-ramp-v2")
        self.assertEqual(stress["acceptance"]["kind"], "stress")
        self.assertNotIn("logical_final_failure_percent", stress["acceptance"])
        self.assertEqual(capacity["acceptance"]["kind"], "capacity")
        self.assertEqual(len(capacity["traffic"]["phases"]), 7)
        self.assertEqual(
            capacity["acceptance"]["capacity"]["target_logical_actions_per_second"],
            [20, 30, 40, 50, 60, 70, 80],
        )
        saturation_v4 = get_profile("ready-vote-saturation-ramp-v4")
        self.assertEqual(
            [phase["target_logical_actions_per_second"] for phase in saturation_v4["traffic"]["phases"]],
            [120, 125, 130, 135],
        )
        read_ramp = get_profile("read-mix-concurrency-ramp-v1")
        self.assertEqual(
            read_ramp["traffic"]["concurrency_stages"],
            [16, 32, 48, 64, 80, 96, 112, 128],
        )

    def test_load_profile_rejects_missing_cleanup_contract(self) -> None:
        profile = get_profile("ready-vote-slo-v2")
        invalid = dict(profile)
        invalid["correctness"] = dict(profile["correctness"])
        invalid["correctness"]["cleanup_required"] = False
        with self.assertRaises(LoadProfileError):
            validate_profile(invalid)

    def test_profile_dispatcher_records_contract_and_source_sha(self) -> None:
        profile = get_profile("ready-vote-slo-v2")
        fake_report = {
            "schema": 1,
            "mode": "ready-vote",
            "acceptance": {"passed": True},
            "raw_http": {"requests": 2},
            "logical": {"actions": 1},
            "phases": {"primary": {"logical": {"actions": 1}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "report.json"
            with (
                patch(
                    "tools.platform_external_load.load_manifest",
                    return_value=({}, [object()]),
                ),
                patch(
                    "tools.platform_external_load.run_load",
                    return_value=fake_report,
                ),
                patch(
                    "tools.platform_load._source_git_sha",
                    return_value="a" * 40,
                ),
                patch.dict(
                    os.environ,
                    {"SOURCE_GIT_SHA": "a" * 40, "GITHUB_RUN_ID": "123"},
                ),
            ):
                self.assertEqual(
                    run_profile_worker(
                        profile,
                        Path(directory) / "manifest.json",
                        report_path,
                    ),
                    0,
                )
            report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["source_git_sha"], "a" * 40)
        self.assertTrue(report["authoritative"])
        self.assertTrue(report["dispatchable"])
        self.assertEqual(report["load_contract"]["profile_id"], "ready-vote-slo-v2")
        self.assertEqual(report["load_contract"]["http_attempts"], 2)


if __name__ == "__main__":
    unittest.main()
