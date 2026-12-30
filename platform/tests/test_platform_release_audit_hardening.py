from __future__ import annotations

import asyncio
import base64
import contextlib
import ast
import fcntl
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import yaml

from tests import platform_test_lock_support as lock_support
from tests.test_platform_secret_job_isolation import _assert_maintenance_boundary, _maintenance_sources


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = PLATFORM_ROOT / "tools"
SYSTEMD_DIR = PLATFORM_ROOT / "deploy" / "systemd"
WORKFLOW_DIR = PLATFORM_ROOT.parent / ".github" / "workflows"

sys.path.insert(0, str(TOOLS_DIR))
import platform_safe_env_exec as safe_env  # noqa: E402
from tools import platform_nginx_error_summary  # noqa: E402
from tools import platform_maintenance_qa_evidence  # noqa: E402
from tools import platform_media_migration_diagnostics_summary  # noqa: E402
from tools import platform_web_runtime_diagnostics_summary  # noqa: E402
from tools import platform_install_nginx  # noqa: E402
from tools import platform_release_migration_guard  # noqa: E402


class SafeEnvironmentTests(unittest.TestCase):
    def test_shell_syntax_is_data_not_execution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            env_path = Path(temporary) / "runtime.env"
            marker = Path(temporary) / "executed"
            literal = f"$(touch {marker})"
            env_path.write_text(
                "PLATFORM_ENVIRONMENT=production\n"
                f"PLATFORM_SECRET_KEY='{literal}'\n",
                encoding="utf-8",
            )
            env_path.chmod(0o600)

            values = safe_env.load_env_file(env_path)

            self.assertEqual(values["PLATFORM_SECRET_KEY"], literal)
            self.assertFalse(marker.exists())

    def test_duplicate_platform_key_is_rejected(self) -> None:
        with self.assertRaises(safe_env.SafeEnvError):
            safe_env.parse_dotenv(
                b"PLATFORM_ENVIRONMENT=test\nPLATFORM_ENVIRONMENT=production\n"
            )


class ReleaseHardeningContractTests(unittest.TestCase):
    def read_tool(self, name: str) -> str:
        return (TOOLS_DIR / name).read_text(encoding="utf-8")

    @contextlib.contextmanager
    def isolated_release_lock(self, root: Path):
        """Yield a unique root-owned test lock, never the production pathname."""

        test_lock = lock_support.create_test_lock("audit")
        lock_path = test_lock.path
        try:
            tools = root / "release-tools"
            tools.mkdir()
            helper = tools / "platform_release_lock.sh"
            helper_text = self.read_tool("platform_release_lock.sh").replace(
                "/run/lock/oldsparky-platform-release.lock", str(lock_path)
            )
            helper.write_text(helper_text, encoding="utf-8")
            helper.chmod(0o755)
            guard = tools / "platform_release_lock_exec.sh"
            guard_text = self.read_tool(guard.name).replace(
                "/run/lock/oldsparky-platform-release.lock", str(lock_path)
            )
            guard.write_text(guard_text, encoding="utf-8")
            guard.chmod(0o755)
            yield lock_path, helper, guard
        finally:
            test_lock.cleanup()

    def test_runtime_loader_never_sources_env_file(self) -> None:
        runtime_common = self.read_tool("platform_runtime_common.sh")
        self.assertNotIn('source "$PLATFORM_ENV_FILE"', runtime_common)
        self.assertIn("platform_safe_env_exec.py", runtime_common)
        self.assertIn("export-b64", runtime_common)

    def test_deploy_smoke_uses_strict_parser_and_clears_ambient_platform_env(self) -> None:
        smoke = self.read_tool("platform_deploy_smoke.py")
        self.assertIn("platform_safe_env_exec.py", smoke)
        self.assertIn("_SAFE_ENV.load_env_file", smoke)
        self.assertIn("_clear_ambient_platform_environment", smoke)
        self.assertIn('key.startswith(("PLATFORM_", "NEXT_PUBLIC_PLATFORM_"))', smoke)
        self.assertTrue((TOOLS_DIR / "platform_deploy_smoke_impl.py").is_file())

    def test_production_migration_requires_release_transaction_and_quiesces(self) -> None:
        alembic = self.read_tool("platform_run_alembic.sh")
        self.assertIn('"$1" == "upgrade"', alembic)
        self.assertIn('"$2" == "head"', alembic)
        self.assertIn("platform_release_lock.sh", alembic)
        self.assertIn("migration-pending", alembic)
        stop_at = alembic.index("systemctl stop deadlock-api deadlock-worker deadlock-web")
        exec_at = alembic.index('"$PLATFORM_PYTHON_BIN" -m alembic')
        self.assertLess(stop_at, exec_at)
        self.assertIn('SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"', alembic)
        self.assertIn('30s "$SYSTEMCTL_BIN"', alembic)
        self.assertIn('[[ "$status" -eq 3 && "$output" == "inactive" ]]', alembic)
        self.assertIn('if ! read_inactive_state "$service"', alembic)
        self.assertIn('stat -c \'%F:%u:%g:%h:%a\'', alembic)
        self.assertIn("systemctl path metadata is unsafe", alembic)
        self.assertIn('ALEMBIC_TIMEOUT_BIN="/usr/bin/timeout"', alembic)
        self.assertIn('"${ALEMBIC_OPERATION_TIMEOUT_SECONDS}s"', alembic)

    def test_production_alembic_stop_and_state_failures_are_before_python(self) -> None:
        alembic = self.read_tool("platform_run_alembic.sh")
        stop = alembic.index("run_systemctl stop deadlock-api deadlock-worker deadlock-web")
        inactive = alembic.index("read_inactive_state", stop)
        python = alembic.index('"$PLATFORM_PYTHON_BIN" -m alembic')
        self.assertLess(stop, inactive)
        self.assertLess(inactive, python)
        self.assertIn('[[ "$status" -eq 3 && "$output" == "inactive" ]]', alembic)
        self.assertIn('SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"', alembic)
        self.assertIn('"$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5s 30s', alembic)
        self.assertIn('ALEMBIC_TIMEOUT_BIN="/usr/bin/timeout"', alembic)
        self.assertIn('"${ALEMBIC_OPERATION_TIMEOUT_SECONDS}s"', alembic)
        # rc=1/124 from stop and rc=1/4/124 or non-canonical output from
        # is-active all remain failures; none may reach Alembic.
        self.assertIn("run_systemctl stop", alembic)
        self.assertNotIn("\n  systemctl stop deadlock-api deadlock-worker deadlock-web", alembic)

    def test_current_only_preflight_rejects_stale_systemd_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = Path(temporary) / "platform-app"
            release = app / "releases" / "current-release"
            shared = app / "shared"
            release.mkdir(parents=True)
            shared.mkdir()
            (app / "current").symlink_to(release)
            (shared / ".release-systemd-state.json").write_text("stale\n", encoding="ascii")
            marker = Path(temporary) / "preflight-failure.txt"
            preflight = Path(temporary) / "platform_release_preflight.sh"
            source = (TOOLS_DIR / "platform_release_preflight.sh").read_text(encoding="utf-8")
            self.assertIn("fail() {\n  exit 1\n}", source)
            preflight.write_text(
                source.replace(
                    "fail() {\n  exit 1\n}",
                    f"fail() {{\n  printf '%s\\n' \"$*\" > {str(marker)!r}\n  exit 1\n}}",
                    1,
                ),
                encoding="utf-8",
            )
            preflight.chmod(0o755)
            result = subprocess.run(
                [
                    str(preflight),
                    "--app-dir",
                    str(app),
                    "--allow-no-previous",
                ],
                env={**os.environ, "PLATFORM_APP_DIR": str(app)},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(
                marker.read_text(encoding="utf-8").strip(),
                "--allow-no-previous requires no systemd receipt.",
            )

    def test_preflight_bad_current_pointer_emits_canonical_failure(self) -> None:
        source = (TOOLS_DIR / "platform_release_preflight.sh").read_text(
            encoding="utf-8"
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for kind in ("regular", "symlink-to-regular"):
                with self.subTest(kind=kind):
                    app = root / kind / "platform-app"
                    app.mkdir(parents=True)
                    (app / "shared").mkdir()
                    if kind == "regular":
                        (app / "current").write_text("not a pointer\n", encoding="ascii")
                    else:
                        target = app / "not-a-release"
                        target.write_text("not a release\n", encoding="ascii")
                        (app / "current").symlink_to(target)
                    preflight = app / "platform_release_preflight.sh"
                    preflight.write_text(source, encoding="utf-8")
                    preflight.chmod(0o755)
                    result = subprocess.run(
                        [
                            str(preflight),
                            "--app-dir",
                            str(app),
                            "--allow-no-previous",
                        ],
                        env={**os.environ, "PLATFORM_APP_DIR": str(app)},
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 127)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(
                        "RELEASE_PREFLIGHT schema=1 status=failed class=preflight",
                        result.stderr,
                    )

    def test_production_alembic_rejects_adversarial_commands_before_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tools = root / "tools"
            tools.mkdir()
            for name in (
                "platform_run_alembic.sh",
                "platform_runtime_common.sh",
                "platform_safe_env_exec.py",
            ):
                shutil.copy2(TOOLS_DIR / name, tools / name)
            script = tools / "platform_run_alembic.sh"
            script.chmod(0o755)
            env_file = root / "production.env"
            env_file.write_text("PLATFORM_ENVIRONMENT=production\n", encoding="utf-8")
            env_file.chmod(0o600)
            marker = root / "python-invoked"
            fake_python = root / "python"
            fake_python.write_text(
                "#!/usr/bin/env bash\n"
                f"touch {marker}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            command_env = {
                **os.environ,
                "PLATFORM_ENV_FILE": str(env_file),
                "PLATFORM_PYTHON_BIN": str(fake_python),
            }
            adversarial = (
                ("downgrade", "-1"),
                ("downgrade", "base"),
                ("current",),
                ("history",),
                ("upgrade", "head", "--sql"),
                ("--sql", "upgrade", "head"),
                ("upgrade", "HEAD"),
                ("upgrade", "head\n"),
                ("--", "upgrade", "head"),
            )
            for args in adversarial:
                with self.subTest(args=args):
                    result = subprocess.run(
                        [str(script), *args],
                        cwd=root,
                        env=command_env,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("exact command: upgrade head", result.stderr)
                    self.assertFalse(marker.exists())

            test_env_file = root / "test.env"
            test_env_file.write_text("PLATFORM_ENVIRONMENT=test\n", encoding="utf-8")
            test_env_file.chmod(0o600)
            command_env["PLATFORM_ENV_FILE"] = str(test_env_file)
            result = subprocess.run(
                [str(script), "current"],
                cwd=root,
                env=command_env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 99, result.stderr)
            self.assertTrue(marker.exists())

    def test_deploy_quiesces_before_stage_and_migration(self) -> None:
        deploy = self.read_tool("platform_release_deploy.sh")
        installer = self.read_tool("platform_release_install.sh")
        abort_workflow = (
            WORKFLOW_DIR / "platform-production-release-abort.yml"
        ).read_text(encoding="utf-8")
        quiesce_call = deploy.index(
            "quiesce_runtime_writers", deploy.index('if [[ "$RESUME" -eq 0 ]]')
        )
        stage = deploy.index('"$INSTALL_TOOL" --stage-only')
        migration = deploy.index(
            'run_candidate_controller "$TOOLS_DIR/platform_run_alembic.sh" upgrade head'
        )
        lock_call = deploy.rindex("acquire_release_lock\n")
        preflight = deploy.index(
            "run_release_preflight_quiet --diagnostic-fd 3"
        )
        deferred_revision_check = deploy.index(
            "--defer-active-alembic-revision-check", preflight
        )
        self.assertLess(lock_call, preflight)
        self.assertLess(preflight, deferred_revision_check)
        self.assertLess(deferred_revision_check, quiesce_call)
        self.assertLess(quiesce_call, stage)
        self.assertLess(stage, migration)
        self.assertIn("release_preflight", deploy[stage:migration])
        self.assertIn("PLATFORM_ENABLE_SYSTEMD_UNITS=0", deploy)
        self.assertNotIn("PLATFORM_RELEASE_LOCK_FD=\"$RELEASE_LOCK_FD\"", deploy)
        self.assertIn("same pathname-form flock", deploy)
        self.assertNotIn("PLATFORM_RELEASE_LOCK_FD", installer)
        self.assertIn("no numeric descriptor is inherited or accepted", installer)
        release_lock_helper = self.read_tool("platform_release_lock.sh")
        self.assertIn(
            "/run/lock/oldsparky-platform-release.lock", release_lock_helper
        )
        for script in (
            deploy,
            installer,
            self.read_tool("platform_release_rollback.sh"),
            self.read_tool("platform_release_restore_runtime.sh"),
        ):
            self.assertIn("platform_release_lock.sh", script)
        self.assertLess(
            deploy.index("platform_release_lock_open"),
            deploy.index('APP_DIR="$(readlink -f'),
        )
        self.assertLess(
            installer.index("platform_release_lock_open"),
            installer.index('if [[ -e "$APP_DIR" || -L "$APP_DIR" ]]'),
        )
        recover_workflow = (
            WORKFLOW_DIR / "platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("Transfer exact attested recovery bundle", recover_workflow)
        self.assertIn('"$bootstrap_tool" install', recover_workflow)
        self.assertIn('recovery_capability="$recovery_action"', recover_workflow)
        self.assertIn('--capability "$recovery_capability"', recover_workflow)
        self.assertIn(
            '[[ "$recovery_action" == recover_pending || '
            '"$recovery_action" == retire_committed_systemd_sidecar || '
            '"$recovery_action" == quarantine_populated_quiesce || '
            '"$recovery_action" == prune_task_releases || '
            '"$recovery_action" == prune_quarantined_candidate ]]',
            recover_workflow,
        )
        self.assertIn("generation_name=\"$bundle_sha\"", recover_workflow)
        self.assertIn("trusted_generation=\"$runtime/shared/.release-recovery/generations/$generation_name\"", recover_workflow)
        self.assertIn("platform_recover_pending.sh", recover_workflow)
        self.assertIn("validate-generation", recover_workflow)
        self.assertIn("set +e", recover_workflow)
        self.assertNotIn("$runtime/current/tools", recover_workflow)
        self.assertNotIn("platform_release_rollback.sh", recover_workflow)
        self.assertNotIn("exec 9<", recover_workflow)
        self.assertNotIn("flock -n 9", recover_workflow)
        self.assertNotIn("PLATFORM_RELEASE_LOCK_FD=9", recover_workflow)
        self.assertIn("ABORT-LEGACY-RELEASE", abort_workflow)
        self.assertIn("platform_recovery_bootstrap.py", abort_workflow)
        self.assertIn("abort_retained_only", abort_workflow)
        self.assertIn("legacy bridge accepts one exact v2 receipt schema", abort_workflow)
        self.assertIn("current_before", abort_workflow)
        self.assertNotIn("platform_release_deploy", abort_workflow)
        self.assertNotIn(
            'systemctl restart deadlock-api deadlock-worker deadlock-web',
            abort_workflow,
        )
        self.assertNotIn(
            'for service in deadlock-api deadlock-worker deadlock-web; do\n'
            '            systemctl is-active --quiet "$service"',
            abort_workflow,
        )

    def test_test_environment_cannot_bypass_canonical_release_lock(self) -> None:
        """A test-looking environment must not redirect a production guard."""

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.isolated_release_lock(root) as (lock_path, _helper, guard):
                app_dir = root / "platform-app"
                (app_dir / "shared").mkdir(parents=True, mode=0o700)
                (app_dir / "releases").mkdir(mode=0o700)
                release = app_dir / "releases" / "release-under-test"
                release.mkdir(mode=0o700)
                (release / "RELEASE.json").write_text("{}\n", encoding="utf-8")
                (app_dir / "current").symlink_to("releases/release-under-test")
                marker = root / "production-body-ran"
                attacker_lock = app_dir / "attacker.lock"
                runner = root / "run-bypass-regression.sh"
                runner.write_text(
                "#!/usr/bin/env bash\n"
                "set -Eeuo pipefail\n"
                "app_dir=$1\nguard=$2\n"
                "marker=$3\nattacker_lock=$4\nlock_path=$5\n"
                "export PLATFORM_ENVIRONMENT=test PLATFORM_TESTING=1\n"
                "export PLATFORM_TEST_RELEASE_LOCK_PATH=\"$attacker_lock\"\n"
                "set +e\n"
                "/usr/bin/flock -n --close \"$lock_path\" "
                "/bin/bash -c '\n"
                "  set +e\n"
                "  \"$1\" --app-dir \"$2\" -- /usr/bin/touch \"$3\"\n"
                "  status=$?\n"
                "  [[ ! -e \"$3\" ]] || exit 42\n"
                "  exit \"$status\"\n"
                "' bash \"$guard\" \"$app_dir\" \"$marker\"\n"
                "status=$?\n"
                "[[ ! -e \"$marker\" ]] || exit 42\n"
                "exit \"$status\"\n",
                encoding="utf-8",
                )
                runner.chmod(0o755)
                result = subprocess.run(
                    [
                        str(runner),
                        str(app_dir),
                        str(guard),
                        str(marker),
                        str(attacker_lock),
                        str(lock_path),
                    ],
                cwd=root,
                env={
                    **os.environ,
                    "PLATFORM_ENVIRONMENT": "test",
                    "PLATFORM_TESTING": "1",
                },
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                )
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertFalse(marker.exists(), result.stderr)
                self.assertFalse((root / "9").exists(), result.stderr)

    def test_shared_flock_is_not_accepted_as_release_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.isolated_release_lock(root) as (lock_path, helper, _guard):
                runner = root / "run-shared-lock-regression.sh"
                runner.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -Eeuo pipefail\n"
                    "helper=$1\nlock_path=$2\n"
                    "/usr/bin/flock -n -s --close \"$lock_path\" "
                    "/bin/bash -c '\n"
                    "  set -Eeuo pipefail\n"
                    "  source \"$1\"\n"
                    "  if platform_release_lock_supervisor_holds; then exit 42; fi\n"
                    "' bash \"$helper\"\n",
                    encoding="utf-8",
                )
                runner.chmod(0o755)
                result = subprocess.run(
                    [str(runner), str(helper), str(lock_path)],
                    cwd=root,
                    env={
                        **os.environ,
                        "PLATFORM_ENVIRONMENT": "test",
                        "PLATFORM_TESTING": "1",
                    },
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((root / "9").exists(), result.stderr)

    def test_pathname_supervisor_body_has_no_release_fd(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_scope = self.isolated_release_lock(root)
            lock_path, helper, _guard = lock_scope.__enter__()
            self.addCleanup(lock_scope.__exit__, None, None, None)
            runner = root / "run-fd-regression.sh"
            runner.write_text(
                "#!/usr/bin/env bash\n"
                "set -Eeuo pipefail\n"
                "helper=$1\n"
                "/usr/bin/env -u PLATFORM_RELEASE_LOCK_FD \\\n"
                "  \"$helper\" --run /bin/bash -c '\n"
                "    set -Eeuo pipefail\n"
                "    for fd in /proc/$$/fd/*; do\n"
                "      target=$(readlink \"$fd\" 2>/dev/null || true)\n"
                "      [[ \"$target\" == /run/lock/oldsparky-platform-release.lock ]] && exit 43\n"
                "    done\n"
                "    source \"$1\"\n"
                "    platform_release_lock_open\n"
                "    platform_release_lock_supervisor_holds\n"
                "  ' bash \"$helper\"\n",
                encoding="utf-8",
            )
            runner.write_text(
                runner.read_text(encoding="utf-8").replace(
                    "/run/lock/oldsparky-platform-release.lock", str(lock_path)
                ),
                encoding="utf-8",
            )
            runner.chmod(0o755)
            result = subprocess.run(
                [
                    str(runner),
                    str(helper),
                ],
                cwd=root,
                env={**os.environ, "PLATFORM_ENVIRONMENT": "test", "PLATFORM_TESTING": "1"},
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((root / "9").exists(), result.stderr)

    def test_cloudflare_timer_joins_release_lock(self) -> None:
        unit = (SYSTEMD_DIR / "deadlock-cloudflare-ips.service").read_text(
            encoding="utf-8"
        )
        self.assertIn("platform_release_lock_exec.sh", unit)
        self.assertIn("platform_update_cloudflare_ips.py --apply --reload", unit)

    def test_cloudflare_refresh_has_bounded_validation_and_service_timeout(self) -> None:
        updater = self.read_tool("platform_update_cloudflare_ips.py")
        self.assertIn("FETCH_TIMEOUT_MAX_SECONDS = 30.0", updater)
        self.assertIn("SUBPROCESS_TIMEOUT_SECONDS = 30.0", updater)
        self.assertIn("MAX_SUBPROCESS_CALLS = 4", updater)
        self.assertIn("OPERATION_BUDGET_SECONDS", updater)
        self.assertIn("SERVICE_TIMEOUT_SECONDS", updater)
        self.assertIn("timeout=timeout", updater)
        self.assertIn('SYSTEMCTL_BIN = "/usr/bin/systemctl"', updater)
        unit = (SYSTEMD_DIR / "deadlock-cloudflare-ips.service").read_text(
            encoding="utf-8"
        )
        self.assertIn("TimeoutStartSec=210s", unit)

    def test_active_path_subprocesses_and_deploy_marker_are_bounded(self) -> None:
        smoke = self.read_tool("platform_deploy_smoke_impl.py")
        self.assertIn("SYSTEMCTL_TIMEOUT_SECONDS = 30.0", smoke)
        self.assertIn("RUNUSER_TIMEOUT_SECONDS = 30.0", smoke)
        self.assertIn("timeout=SYSTEMCTL_TIMEOUT_SECONDS", smoke)
        self.assertIn("timeout=RUNUSER_TIMEOUT_SECONDS", smoke)
        self.assertIn("DATABASE_CONNECT_TIMEOUT_SECONDS = 30.0", smoke)
        self.assertIn("DATABASE_COMMAND_TIMEOUT_SECONDS = 30.0", smoke)
        self.assertIn("timeout=DATABASE_COMMAND_TIMEOUT_SECONDS", smoke)
        self.assertIn("await asyncio.wait_for", smoke)
        self.assertIn("connection.close()", smoke)
        edge = self.read_tool("platform_validate_edge_policy.py")
        self.assertIn("UFW_COMMAND_TIMEOUT_SECONDS = 30.0", edge)
        self.assertIn("timeout=UFW_COMMAND_TIMEOUT_SECONDS", edge)
        recovery = self.read_tool("platform_recovery_bootstrap.py")
        self.assertIn("RECOVERY_SUBPROCESS_TIMEOUT_SECONDS = 120.0", recovery)
        self.assertIn("start_new_session=True", recovery)
        self.assertIn("os.killpg", recovery)
        dispatcher = self.read_tool("platform_workflow_remote_dispatch.py")
        for value in (
            "DEPLOY_OPERATION_TIMEOUT_SECONDS = 1950.0",
            "CLEANUP_OPERATION_TIMEOUT_SECONDS = 300.0",
            "ARTIFACT_PREP_OPERATION_TIMEOUT_SECONDS = 120.0",
            "LIVE_USER_QA_OPERATION_TIMEOUT_SECONDS = 2400.0",
            "LIVE_LAUNCH_OPERATION_TIMEOUT_SECONDS = 2400.0",
            "start_new_session=True",
            "os.killpg",
            "timeout_seconds=ARTIFACT_PREP_OPERATION_TIMEOUT_SECONDS",
        ):
            self.assertIn(value, dispatcher)
        live_qa_guard = self.read_tool("platform_live_qa_guard.py")
        self.assertIn("LIVE_QA_RUNTIME_PROBE_TIMEOUT_SECONDS = 45.0", live_qa_guard)
        self.assertIn("LIVE_QA_CHILD_CAPTURE_TIMEOUT_SECONDS = 300.0", live_qa_guard)
        self.assertIn("PUBLIC_BROWSER_QA_TIMEOUT_SECONDS = 1500.0", live_qa_guard)
        self.assertIn("LIVE_USER_BROWSER_TIMEOUT_SECONDS = 1500.0", live_qa_guard)
        health = self.read_tool("platform_health_monitor.py")
        self.assertIn("HEALTH_OPERATION_BUDGET_SECONDS", health)
        self.assertIn(
            "HEALTH_SERVICE_TIMEOUT_SECONDS = HEALTH_OPERATION_BUDGET_SECONDS + 35.0",
            health,
        )
        workflow = (WORKFLOW_DIR / "platform-production-deploy.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("timeout --foreground 300s ssh", workflow)
        self.assertIn("timeout --foreground 300s scp", workflow)
        self.assertIn("timeout --foreground 2100s ssh", workflow)
        self.assertIn("ServerAliveInterval=15", workflow)
        self.assertIn("ServerAliveCountMax=3", workflow)
        self.assertIn("/usr/bin/timeout --foreground --signal=TERM --kill-after=5s 60s", workflow)
        self.assertIn("timeout --foreground --signal=TERM --kill-after=5s 30s", workflow)
        self.assertIn("if [[ -z \"$public_line\" ]]; then", workflow)
        self.assertIn(
            "exit 1\n          fi\n          printf '%s\\n' \"$public_line\"",
            workflow,
        )
        for recovery_workflow in (
            WORKFLOW_DIR / "platform-production-recovery-bootstrap-abort.yml",
            WORKFLOW_DIR / "platform-production-release-recover.yml",
        ):
            recovery_source = recovery_workflow.read_text(encoding="utf-8")
            self.assertIn("timeout --foreground 300s ssh", recovery_source)
            self.assertIn("timeout --foreground 300s scp", recovery_source)

        alembic = self.read_tool("platform_run_alembic.sh")
        self.assertIn("PLATFORM_ALEMBIC_OPERATION_GUARDED", alembic)
        self.assertIn('"${ALEMBIC_OPERATION_TIMEOUT_SECONDS}s"', alembic)
        recovery_db = self.read_tool("platform_tournament_list_read_model_recovery.py")
        for value in (
            "RECOVERY_DB_CONNECT_TIMEOUT_SECONDS = 30.0",
            "RECOVERY_DB_COMMAND_TIMEOUT_SECONDS = 30.0",
            '"statement_timeout": RECOVERY_DB_STATEMENT_TIMEOUT_MS',
            '"lock_timeout": RECOVERY_DB_LOCK_TIMEOUT_MS',
        ):
            self.assertIn(value, recovery_db)
        preflight = self.read_tool("platform_release_preflight.sh")
        self.assertIn('DB_OPERATION_TIMEOUT_SECONDS="30"', preflight)
        self.assertIn("PLATFORM_DB_STATEMENT_TIMEOUT_MS=\"30000\"", preflight)
        self.assertIn('"${DB_OPERATION_TIMEOUT_SECONDS}s"', preflight)
        alembic_env = (PLATFORM_ROOT / "alembic/env.py").read_text(encoding="utf-8")
        for value in (
            "ALEMBIC_DB_CONNECT_TIMEOUT_SECONDS = 30.0",
            "ALEMBIC_DB_COMMAND_TIMEOUT_SECONDS = 30.0",
            "ALEMBIC_DB_STATEMENT_TIMEOUT_MS = 30_000",
            "ALEMBIC_DB_LOCK_TIMEOUT_MS = 30_000",
            '"statement_timeout": _bounded_milliseconds(',
            '"lock_timeout": _bounded_milliseconds(',
            "connect_args=alembic_asyncpg_connect_args()",
        ):
            self.assertIn(value, alembic_env)
        self.assertIn("ALEMBIC_DB_TIMEOUT_MAX_SECONDS = 30.0", alembic_env)
        self.assertIn("ALEMBIC_DB_TIMEOUT_MAX_MS = 30_000", alembic_env)
        tree = ast.parse(alembic_env)
        timeout_functions = [
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name in {"_bounded_seconds", "_bounded_milliseconds"}
        ]
        namespace = {
            "os": os,
            "math": __import__("math"),
            "ALEMBIC_DB_TIMEOUT_MAX_SECONDS": 30.0,
            "ALEMBIC_DB_TIMEOUT_MAX_MS": 30_000,
        }
        exec(compile(ast.Module(body=timeout_functions, type_ignores=[]), str(PLATFORM_ROOT / "alembic/env.py"), "exec"), namespace)
        with mock.patch.dict(os.environ, {"PLATFORM_ALEMBIC_DB_CONNECT_TIMEOUT_SECONDS": "30.001"}, clear=True):
            with self.assertRaises(RuntimeError):
                namespace["_bounded_seconds"](
                    "PLATFORM_ALEMBIC_DB_CONNECT_TIMEOUT_SECONDS", default=30.0
                )
        with mock.patch.dict(os.environ, {"PLATFORM_ALEMBIC_DB_CONNECT_TIMEOUT_SECONDS": "30"}, clear=True):
            self.assertEqual(
                namespace["_bounded_seconds"](
                    "PLATFORM_ALEMBIC_DB_CONNECT_TIMEOUT_SECONDS", default=30.0
                ),
                30.0,
            )
        with mock.patch.dict(os.environ, {"PLATFORM_ALEMBIC_DB_STATEMENT_TIMEOUT_MS": "30001"}, clear=True):
            with self.assertRaises(RuntimeError):
                namespace["_bounded_milliseconds"](
                    "PLATFORM_ALEMBIC_DB_STATEMENT_TIMEOUT_MS", default=30_000
                )
        with mock.patch.dict(os.environ, {"PLATFORM_ALEMBIC_DB_STATEMENT_TIMEOUT_MS": "30000"}, clear=True):
            self.assertEqual(
                namespace["_bounded_milliseconds"](
                    "PLATFORM_ALEMBIC_DB_STATEMENT_TIMEOUT_MS", default=30_000
                ),
                "30000ms",
            )

    def test_production_supervisor_nginx_validation_is_bounded_and_absolute(self) -> None:
        supervisor = self.read_tool("platform_production_deploy_supervisor.sh")
        self.assertIn('NGINX_BIN="/usr/sbin/nginx"', supervisor)
        self.assertIn('NGINX_TIMEOUT_BIN="/usr/bin/timeout"', supervisor)
        self.assertIn('"${NGINX_CONFIG_TIMEOUT_SECONDS}s"', supervisor)
        self.assertIn("run_nginx_config_test", supervisor)
        self.assertNotIn("nginx -t >/dev/null", supervisor)

    def test_production_supervisor_systemctl_calls_are_bounded_and_strict(self) -> None:
        supervisor = self.read_tool("platform_production_deploy_supervisor.sh")
        self.assertIn('SYSTEMCTL_BIN="/usr/bin/systemctl"', supervisor)
        self.assertIn('SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"', supervisor)
        self.assertIn('"${SYSTEMCTL_TIMEOUT_SECONDS}s" "$SYSTEMCTL_BIN"', supervisor)
        self.assertIn("service_is_active", supervisor)
        self.assertIn("0:active", supervisor)
        self.assertIn("3:inactive", supervisor)
        self.assertNotRegex(supervisor, r"(?m)^\s+systemctl\s+(restart|is-active|show)\b")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake_systemctl = root / "systemctl"
            fake_systemctl.write_text(
                "#!/usr/bin/env bash\n"
                "sleep 5\n",
                encoding="ascii",
            )
            fake_systemctl.chmod(0o755)
            start = supervisor.index("run_systemctl()")
            end = supervisor.index("\n}\n", start) + 3
            active_start = supervisor.index("service_is_active()")
            active_end = supervisor.index("\n}\n", active_start) + 3
            probe = (
                "set -u\n"
                f'SYSTEMCTL_BIN={str(fake_systemctl)!r}\n'
                'SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"\n'
                "SYSTEMCTL_TIMEOUT_SECONDS=0.1\n"
                f"{supervisor[start:end]}\n"
                f"{supervisor[active_start:active_end]}\n"
                "service_is_active deadlock-api\n"
                "printf '%s\\n' \"$?\"\n"
            )
            result = subprocess.run(
                ["bash", "-c", probe],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "4")

    def test_platform_logging_systemctl_calls_are_bounded_and_strict(self) -> None:
        logging = self.read_tool("platform_install_logging.sh")
        self.assertIn('SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"', logging)
        self.assertIn('"${SYSTEMCTL_TIMEOUT_SECONDS}s" "$SYSTEMCTL_BIN"', logging)
        self.assertIn("reload_if_active", logging)
        self.assertIn("0:active", logging)
        self.assertIn("3:inactive", logging)
        self.assertNotRegex(logging, r"(?m)^\s+systemctl\s+(is-active|try-reload-or-restart)\b")

    def test_runtime_node_is_exactly_pinned(self) -> None:
        web_unit = (SYSTEMD_DIR / "deadlock-web.service").read_text(
            encoding="utf-8"
        )
        node_helper = self.read_tool("platform_node.sh")
        security_workflow = (WORKFLOW_DIR / "platform-security.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("node-v26.3.1/bin/node", web_unit)
        self.assertIn('REQUIRED_NODE_VERSION="26.3.1"', node_helper)
        self.assertIn('node-version: "26.3.1"', security_workflow)

    def test_systemd_installer_reconciles_retired_units(self) -> None:
        installer = self.read_tool("platform_install_systemd_units.sh")
        self.assertIn("RETIRED_UNITS", installer)
        self.assertIn('rm -f -- "$unit_path"', installer)
        self.assertIn("run_systemctl disable", installer)
        self.assertIn("read_active_state", installer)
        self.assertIn("read_enabled_state", installer)
        self.assertIn("0:active", installer)
        self.assertIn("3:inactive", installer)
        self.assertIn("0:enabled", installer)
        self.assertIn("1:disabled", installer)
        self.assertIn("schema=2", installer)
        self.assertIn("phase=cleanup-pending", installer)
        self.assertIn("RETIRED_SOURCE_DIGEST", installer)
        self.assertIn("RETIRED_BACKUP_IDENTITY", installer)
        self.assertIn("retired_sync_path", installer)
        self.assertIn("os.fsync", installer)
        self.assertIn("retired_reject_orphans", installer)
        self.assertIn("retired_validate_backup_entries", installer)
        self.assertIn("retired_cleanup_pending", installer)
        self.assertIn("retired_reconcile_status_temps", installer)
        self.assertIn("RETIRED_PHASE_INTENDED", installer)
        self.assertIn("RETIRED_DURABLE_PHASE", installer)
        self.assertIn("RETIRED_PHASE_WRITE_FAILED", installer)
        self.assertIn("phase-status-write", installer)
        self.assertIn("phase-status-fsync", installer)
        mutation_start = installer.index(
            'if [[ "${RETIRED_ACTIVE_BEFORE[$unit_name]}" == "active" ]]'
        )
        self.assertLess(installer.index("prepare_retired_transaction"), mutation_start)
        self.assertLess(installer.index("write_retired_rollback_status"), mutation_start)
        self.assertNotIn("is-active --quiet", installer)
        self.assertNotIn("is-enabled --quiet", installer)

    def test_systemd_installer_retired_cleanup_is_bounded_and_transactional(self) -> None:
        installer_source = self.read_tool("platform_install_systemd_units.sh")
        # Keep the production guard tied to /etc/systemd/system; this isolated
        # subprocess replaces only that literal so the fake destination can
        # exercise the same cleanup transaction without widening production
        # path authority.
        installer_source = installer_source.replace(
            'if [[ "$SYSTEMD_DEST_DIR" == "/etc/systemd/system" && "$ENABLE_SYSTEMD_UNITS" == "1" ]]; then',
            'if [[ "$ENABLE_SYSTEMD_UNITS" == "1" ]]; then',
            1,
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tools = root / "platform" / "tools"
            units = root / "platform" / "deploy" / "systemd"
            destination = root / "etc" / "systemd" / "system"
            app_dir = root / "app"
            tools.mkdir(parents=True)
            units.mkdir(parents=True)
            destination.mkdir(parents=True)
            app_dir.mkdir()
            timeout_wrapper = root / "timeout-wrapper"
            timeout_wrapper.write_text(
                "#!/usr/bin/env bash\n"
                "set -u\n"
                "log=${FAKE_TIMEOUT_LOG:-}\n"
                "args=(\"$@\")\n"
                "if [[ \"${FAKE_STOP_TIMEOUT:-0}\" == 1 || \"${FAKE_DISABLE_TIMEOUT:-0}\" == 1 ]]; then\n"
                "  args[2]=\"${FAKE_TEST_TIMEOUT_SECONDS:-1}s\"\n"
                "fi\n"
                "if [[ -n \"$log\" ]]; then\n"
                "  { printf 'start command='; printf '%q ' \"${args[@]}\"; printf '\\n'; } >> \"$log\"\n"
                "fi\n"
                "/usr/bin/timeout \"${args[@]}\"\n"
                "status=$?\n"
                "if [[ -n \"$log\" ]]; then\n"
                "  { printf 'exit=%s command=' \"$status\"; printf '%q ' \"${args[@]}\"; printf '\\n'; } >> \"$log\"\n"
                "fi\n"
                "exit \"$status\"\n",
                encoding="ascii",
            )
            timeout_wrapper.chmod(0o755)
            installer_source = installer_source.replace(
                'SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"',
                f'SYSTEMCTL_TIMEOUT_BIN="{timeout_wrapper}"',
                1,
            )
            installer = tools / "platform_install_systemd_units.sh"
            installer.write_text(installer_source, encoding="utf-8")
            installer.chmod(0o755)
            for unit in SYSTEMD_DIR.glob("deadlock-*.service"):
                shutil.copy2(unit, units / unit.name)
            for unit in SYSTEMD_DIR.glob("deadlock-*.timer"):
                shutil.copy2(unit, units / unit.name)
            for name in ("platform_install_logging.sh", "platform_prepare_service_user.sh"):
                stub = tools / name
                stub.write_text("#!/usr/bin/env bash\nset -eu\nexit 0\n", encoding="ascii")
                stub.chmod(0o755)
            fake_systemctl = root / "systemctl"
            reload_count = root / "daemon-reload-count"
            fake_systemctl.write_text(
                "#!/usr/bin/env bash\n"
                "set -eu\n"
                "action=${1:-}\n"
                "printf '%s\\n' \"$action\" >> \"${FAKE_SYSTEMCTL_LOG}\"\n"
                "case \"$action\" in\n"
                "  is-active)\n"
                "    if [[ -n \"${FAKE_ACTIVE_RC:-}\" ]]; then printf '%s\\n' inactive; exit \"$FAKE_ACTIVE_RC\"; fi\n"
                "    state=inactive; test ! -e \"$FAKE_ACTIVE_STATE\" || state=$(cat \"$FAKE_ACTIVE_STATE\"); printf '%s\\n' \"$state\"; [[ \"$state\" == active ]] && exit 0 || exit 3\n"
                "    ;;\n"
                "  is-enabled)\n"
                "    if [[ -n \"${FAKE_ENABLED_RC:-}\" ]]; then printf '%s\\n' disabled; exit \"$FAKE_ENABLED_RC\"; fi\n"
                "    state=disabled; test ! -e \"$FAKE_ENABLED_STATE\" || state=$(cat \"$FAKE_ENABLED_STATE\"); printf '%s\\n' \"$state\"; [[ \"$state\" == enabled ]] && exit 0 || exit 1\n"
                "    ;;\n"
                "  daemon-reload) count=0; test ! -e \"$FAKE_RELOAD_COUNT\" || count=$(cat \"$FAKE_RELOAD_COUNT\"); count=$((count + 1)); printf '%s' \"$count\" > \"$FAKE_RELOAD_COUNT\"; if [[ \"${FAKE_PAUSE_RELOAD_COUNT:-0}\" == \"$count\" ]]; then touch \"$FAKE_PAUSE_MARKER\"; sleep 5; fi; test \"$count\" != \"${FAKE_FAIL_RELOAD_AT:-0}\" ;;\n"
                "  stop)\n"
                "    [[ \"${FAKE_STOP_TIMEOUT:-0}\" != 1 ]] || sleep 5\n"
                "    [[ \"${FAKE_STOP_RC:-0}\" -eq 0 ]] || exit \"$FAKE_STOP_RC\"\n"
                "    [[ \"${FAKE_PAUSE_BEFORE_ACTION:-}\" != stop ]] || { touch \"$FAKE_PAUSE_MARKER\"; sleep 5; }\n"
                "    printf '%s' inactive > \"$FAKE_ACTIVE_STATE\"; if [[ \"${FAKE_PAUSE_ACTION:-}\" == stop ]]; then touch \"$FAKE_PAUSE_MARKER\"; sleep 5; fi; exit 0\n"
                "    ;;\n"
                "  disable)\n"
                "    [[ \"${FAKE_DISABLE_TIMEOUT:-0}\" != 1 ]] || sleep 5\n"
                "    [[ \"${FAKE_DISABLE_RC:-0}\" -eq 0 ]] || exit \"$FAKE_DISABLE_RC\"\n"
                "    printf '%s' disabled > \"$FAKE_ENABLED_STATE\"; if [[ \"${FAKE_PAUSE_ACTION:-}\" == disable ]]; then touch \"$FAKE_PAUSE_MARKER\"; sleep 5; fi; exit 0\n"
                "    ;;\n"
                "  start) [[ \"${FAKE_RESTORE_FAIL_ACTION:-}\" != start || -e \"${FAKE_RESTORE_FAIL_MARKER:-/nonexistent}\" ]] || { touch \"$FAKE_RESTORE_FAIL_MARKER\"; exit 4; }; printf '%s' active > \"$FAKE_ACTIVE_STATE\"; exit 0 ;;\n"
                "  enable) [[ \"${FAKE_RESTORE_FAIL_ACTION:-}\" != enable || -e \"${FAKE_RESTORE_FAIL_MARKER:-/nonexistent}\" ]] || { touch \"$FAKE_RESTORE_FAIL_MARKER\"; exit 4; }; printf '%s' enabled > \"$FAKE_ENABLED_STATE\"; exit 0 ;;\n"
                "  restart) exit 0 ;;\n"
                "  *) exit 0 ;;\n"
                "esac\n",
                encoding="ascii",
            )
            fake_systemctl.chmod(0o755)

            def run_case(
                *, reset_state: bool = True, create_retired: bool = True,
                kill_point: str | None = None, **overrides: str
            ) -> tuple[subprocess.CompletedProcess[str], Path]:
                retired = destination / "deadlock-retired.service"
                if create_retired:
                    retired.write_text("[Unit]\nDescription=retired\n", encoding="ascii")
                    retired.chmod(0o644)
                environment = {
                    **os.environ,
                    "PLATFORM_SYSTEMD_DIR": str(destination),
                    "PLATFORM_APP_DIR": str(app_dir),
                    "PLATFORM_SYSTEMCTL_BIN": str(fake_systemctl),
                    "PLATFORM_ENABLE_SYSTEMD_UNITS": "1",
                    "FAKE_RELOAD_COUNT": str(reload_count),
                    "FAKE_ACTIVE_STATE": str(root / "active-state"),
                    "FAKE_ENABLED_STATE": str(root / "enabled-state"),
                    "FAKE_SYSTEMCTL_LOG": str(root / "systemctl.log"),
                    "FAKE_TIMEOUT_LOG": str(root / "timeout.log"),
                    **overrides,
                }
                pause_marker = root / "pause-marker"
                pause_marker.unlink(missing_ok=True)
                if kill_point == "record":
                    environment["FAKE_PAUSE_BEFORE_ACTION"] = "stop"
                    environment["FAKE_PAUSE_MARKER"] = str(pause_marker)
                elif kill_point in {"stop", "disable"}:
                    environment["FAKE_PAUSE_ACTION"] = kill_point
                    environment["FAKE_PAUSE_MARKER"] = str(pause_marker)
                elif kill_point == "remove":
                    environment["FAKE_PAUSE_RELOAD_COUNT"] = "2"
                    environment["FAKE_PAUSE_MARKER"] = str(pause_marker)
                elif kill_point == "new-reload":
                    environment["FAKE_PAUSE_RELOAD_COUNT"] = "1"
                    environment["FAKE_PAUSE_MARKER"] = str(pause_marker)
                elif kill_point in {
                    "cleanup-phase-record",
                    "backup-unlink",
                    "backup-rmdir",
                    "status-clear",
                    "status-temp-write",
                    "status-temp-rename",
                    "restore-temp-write",
                    "restore-temp-rename",
                }:
                    environment["PLATFORM_TEST_RETIRED_PAUSE_POINT"] = kill_point
                    environment["PLATFORM_TEST_RETIRED_PAUSE_MARKER"] = str(pause_marker)
                if reset_state:
                    reload_count.unlink(missing_ok=True)
                    for state_path in (
                        Path(environment["FAKE_ACTIVE_STATE"]),
                        Path(environment["FAKE_ENABLED_STATE"]),
                        Path(environment["FAKE_SYSTEMCTL_LOG"]),
                    ):
                        state_path.unlink(missing_ok=True)
                    if "FAKE_INITIAL_ACTIVE" in overrides:
                        Path(environment["FAKE_ACTIVE_STATE"]).write_text(
                            overrides["FAKE_INITIAL_ACTIVE"], encoding="ascii"
                        )
                    if "FAKE_INITIAL_ENABLED" in overrides:
                        Path(environment["FAKE_ENABLED_STATE"]).write_text(
                            overrides["FAKE_INITIAL_ENABLED"], encoding="ascii"
                        )
                if kill_point is None:
                    result = subprocess.run(
                        [str(installer)],
                        cwd=root,
                        env=environment,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                        timeout=20,
                    )
                else:
                    process = subprocess.Popen(
                        [str(installer)],
                        cwd=root,
                        env=environment,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        start_new_session=True,
                    )

                    def kill_process_group() -> None:
                        # The installer, timeout wrapper and fake systemctl
                        # share this session.  Kill only that exact group so
                        # a deliberately interrupted transaction cannot leak
                        # a sleeping child into the retry.
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass

                    def reap_killed_process() -> tuple[str, str]:
                        try:
                            return process.communicate(timeout=10)
                        except subprocess.TimeoutExpired:
                            kill_process_group()
                            return process.communicate(timeout=10)

                    deadline = time.monotonic() + 10
                    while not pause_marker.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    if not pause_marker.exists():
                        kill_process_group()
                        stdout, stderr = reap_killed_process()
                        self.fail(f"installer did not reach kill point {kill_point}: {stderr}")
                    kill_process_group()
                    stdout, stderr = reap_killed_process()
                    result = subprocess.CompletedProcess(
                        [str(installer)], -9, stdout, stderr
                    )
                return result, retired

            for variable, value in (
                ("FAKE_ACTIVE_RC", "4"),
                ("FAKE_ACTIVE_RC", "124"),
                ("FAKE_ENABLED_RC", "4"),
                ("FAKE_ENABLED_RC", "124"),
            ):
                with self.subTest(variable=variable, value=value):
                    result, retired = run_case(**{variable: value})
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(retired.exists(), result.stderr)

            result, retired = run_case(
                FAKE_FAIL_RELOAD_AT="1",
                FAKE_INITIAL_ACTIVE="active",
                FAKE_INITIAL_ENABLED="enabled",
            )
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertTrue(retired.exists(), result.stderr)
            self.assertEqual((root / "active-state").read_text(encoding="ascii"), "active")
            self.assertEqual((root / "enabled-state").read_text(encoding="ascii"), "enabled")

            result, retired = run_case(
                FAKE_FAIL_RELOAD_AT="2",
                FAKE_INITIAL_ACTIVE="active",
                FAKE_INITIAL_ENABLED="enabled",
            )
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertTrue(retired.exists(), result.stderr)
            self.assertEqual((root / "active-state").read_text(encoding="ascii"), "active")
            self.assertEqual((root / "enabled-state").read_text(encoding="ascii"), "enabled")

            result, retired = run_case(
                FAKE_INITIAL_ACTIVE="active", FAKE_INITIAL_ENABLED="enabled"
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(retired.exists(), result.stderr)
            log = (root / "systemctl.log").read_text(encoding="ascii").splitlines()
            self.assertIn("stop", log)
            self.assertIn("disable", log)
            self.assertGreaterEqual(log.count("is-active"), 2)
            self.assertGreaterEqual(log.count("is-enabled"), 2)

            for failure in (
                {"FAKE_INITIAL_ACTIVE": "active", "FAKE_STOP_RC": "4"},
                {"FAKE_INITIAL_ACTIVE": "active", "FAKE_STOP_TIMEOUT": "1"},
                {"FAKE_INITIAL_ENABLED": "enabled", "FAKE_DISABLE_RC": "4"},
                {"FAKE_INITIAL_ENABLED": "enabled", "FAKE_DISABLE_TIMEOUT": "1"},
            ):
                with self.subTest(retired_failure=failure):
                    result, retired = run_case(**failure)
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(retired.exists(), result.stderr)

            result, retired = run_case()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(retired.exists(), result.stderr)
            durable_status = destination / ".oldsparky-retired-rollback-status"

            # A phase receipt is only authoritative after its replacement has
            # been atomically renamed and fsynced.  Inject failure on each
            # side of that boundary: the EXIT rollback must restore the
            # retired file and exact active/enabled states, and must retain
            # the active receipt plus backup for a retry.
            for phase_failure in ("phase-status-write", "phase-status-fsync"):
                with self.subTest(phase_failure=phase_failure):
                    phase_failure_marker = root / f"{phase_failure}.marker"
                    phase_failure_marker.unlink(missing_ok=True)
                    result, retired = run_case(
                        FAKE_INITIAL_ACTIVE="active",
                        FAKE_INITIAL_ENABLED="enabled",
                        PLATFORM_TEST_RETIRED_FAIL_POINT=phase_failure,
                        PLATFORM_TEST_RETIRED_FAIL_MARKER=str(phase_failure_marker),
                    )
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(retired.exists(), result.stderr)
                    self.assertTrue(durable_status.exists(), result.stderr)
                    self.assertIn(
                        "phase=active\n",
                        durable_status.read_text(encoding="ascii"),
                    )
                    self.assertTrue(
                        list(destination.glob(".oldsparky-retired.*")),
                        result.stderr,
                    )
                    self.assertEqual(
                        (root / "active-state").read_text(encoding="ascii"),
                        "active",
                    )
                    self.assertEqual(
                        (root / "enabled-state").read_text(encoding="ascii"),
                        "enabled",
                    )
                    retry, retired = run_case(
                        reset_state=False,
                        create_retired=False,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(retired.exists(), retry.stderr)
                    self.assertFalse(durable_status.exists(), retry.stderr)
                    self.assertFalse(
                        list(destination.glob(".oldsparky-retired.*")),
                        retry.stderr,
                    )

            rollback_marker = root / "retired-rollback-failed"
            result, retired = run_case(
                FAKE_FAIL_RELOAD_AT="1",
                FAKE_INITIAL_ACTIVE="active",
                FAKE_INITIAL_ENABLED="enabled",
                FAKE_RESTORE_FAIL_ACTION="start",
                FAKE_RESTORE_FAIL_MARKER=str(rollback_marker),
            )
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertTrue(retired.exists(), result.stderr)
            self.assertTrue(durable_status.exists(), result.stderr)
            result, retired = run_case(
                reset_state=False,
                create_retired=False,
                FAKE_FAIL_RELOAD_AT="0",
                FAKE_RESTORE_FAIL_ACTION="start",
                FAKE_RESTORE_FAIL_MARKER=str(rollback_marker),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(retired.exists(), result.stderr)
            self.assertFalse(durable_status.exists(), result.stderr)

            # A SIGKILL is deliberately injected at every durable transaction
            # boundary.  Retry must use the exact record/backup to restore the
            # retired file and both systemd states before beginning a fresh
            # install; no EXIT trap is available to help the killed process.
            for kill_point in ("record", "stop", "disable", "remove", "new-reload"):
                with self.subTest(kill_point=kill_point):
                    result, retired = run_case(
                        kill_point=kill_point,
                        FAKE_INITIAL_ACTIVE="active",
                        FAKE_INITIAL_ENABLED="enabled",
                    )
                    self.assertEqual(result.returncode, -9, result.stderr)
                    self.assertTrue(durable_status.exists(), result.stderr)
                    retry, retired = run_case(
                        reset_state=False,
                        create_retired=False,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(retired.exists(), retry.stderr)
                    self.assertFalse(durable_status.exists(), retry.stderr)

            for kill_point in (
                "cleanup-phase-record",
                "backup-unlink",
                "backup-rmdir",
                "status-clear",
                "status-temp-write",
                "status-temp-rename",
            ):
                with self.subTest(cleanup_kill_point=kill_point):
                    result, retired = run_case(
                        kill_point=kill_point,
                        FAKE_INITIAL_ACTIVE="active",
                        FAKE_INITIAL_ENABLED="enabled",
                    )
                    self.assertEqual(result.returncode, -9, result.stderr)
                    retry, retired = run_case(
                        reset_state=False,
                        create_retired=False,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(retired.exists(), retry.stderr)
                    self.assertFalse(durable_status.exists(), retry.stderr)

            for kill_point in ("restore-temp-write", "restore-temp-rename"):
                with self.subTest(restore_kill_point=kill_point):
                    result, retired = run_case(
                        kill_point=kill_point,
                        FAKE_FAIL_RELOAD_AT="1",
                        FAKE_INITIAL_ACTIVE="active",
                        FAKE_INITIAL_ENABLED="enabled",
                    )
                    self.assertEqual(result.returncode, -9, result.stderr)
                    self.assertTrue(durable_status.exists(), result.stderr)
                    retry, retired = run_case(
                        reset_state=False,
                        create_retired=False,
                    )
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertFalse(retired.exists(), retry.stderr)
                    self.assertFalse(durable_status.exists(), retry.stderr)

            timeout_log = (root / "timeout.log").read_text(encoding="ascii")
            timeout_lines = timeout_log.splitlines()
            self.assertTrue(
                any(line.startswith("start command=") for line in timeout_lines),
                timeout_log,
            )
            self.assertTrue(
                any(
                    line.startswith("exit=0 command=") and "30s" in line
                    for line in timeout_lines
                ),
                timeout_log,
            )
            self.assertTrue(
                any(
                    line.startswith("exit=124 command=") and "1s" in line
                    for line in timeout_lines
                ),
                timeout_log,
            )

    def test_release_systemctl_mutations_use_trusted_bounded_wrapper(self) -> None:
        for name in (
            "platform_install_systemd_units.sh",
            "platform_release_restore_runtime.sh",
            "platform_recover_pending.sh",
        ):
            text = self.read_tool(name)
            with self.subTest(tool=name):
                self.assertIn('SYSTEMCTL_TIMEOUT_BIN="/usr/bin/timeout"', text)
                self.assertIn(
                    '"$SYSTEMCTL_TIMEOUT_BIN" --signal=TERM --kill-after=5s 30s',
                    text,
                )
                self.assertIn("run_systemctl", text)
        recovery = self.read_tool("platform_recover_pending.sh")
        self.assertIn("inactive:3:inactive", recovery)
        self.assertNotIn("inactive) ! run_systemctl", recovery)

    def test_nginx_reload_uses_bounded_timeout_and_fails_closed(self) -> None:
        source = self.read_tool("platform_install_nginx.py")
        self.assertIn("SYSTEMCTL_RELOAD_TIMEOUT_SECONDS = 30.0", source)
        self.assertIn("NGINX_CONFIG_TIMEOUT_SECONDS = 30.0", source)
        self.assertEqual(source.count("timeout=OPENSSL_TIMEOUT_SECONDS"), 4)
        self.assertEqual(source.count("timeout=NGINX_CONFIG_TIMEOUT_SECONDS"), 2)
        self.assertEqual(source.count("timeout=SYSTEMCTL_RELOAD_TIMEOUT_SECONDS"), 2)
        captured: dict[str, object] = {}

        def timed_out(command: list[str], **kwargs: object) -> object:
            captured["command"] = command
            captured.update(kwargs)
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        with mock.patch.object(platform_install_nginx.subprocess, "run", side_effect=timed_out):
            with self.assertRaisesRegex(RuntimeError, "Command timed out safely after 30s"):
                platform_install_nginx.run_checked(
                    ["systemctl", "reload", "nginx.service"],
                    timeout=platform_install_nginx.SYSTEMCTL_RELOAD_TIMEOUT_SECONDS,
                )
        self.assertEqual(captured["command"], ["systemctl", "reload", "nginx.service"])
        self.assertEqual(captured["timeout"], 30.0)

    def test_recovery_nginx_config_checks_are_bounded_and_fail_closed(self) -> None:
        for name in ("platform_recover_pending.sh", "platform_release_restore_runtime.sh"):
            source = self.read_tool(name)
            with self.subTest(tool=name):
                self.assertIn('NGINX_TIMEOUT_BIN="/usr/bin/timeout"', source)
                self.assertIn('NGINX_CONFIG_TIMEOUT_SECONDS=30', source)
                self.assertIn("run_nginx_config_test", source)
                self.assertIn('"${NGINX_CONFIG_TIMEOUT_SECONDS}s"', source)

    def test_production_logging_avoids_duplicate_access_and_worker_info_streams(self) -> None:
        api_runner = self.read_tool("platform_run_api.sh")
        worker_runner = self.read_tool("platform_run_worker.sh")
        self.assertIn("PLATFORM_GUNICORN_ACCESS_LOG", api_runner)
        self.assertIn("PLATFORM_WORKER_LOG_LEVEL", worker_runner)

    def test_standalone_cache_path_is_prepared_and_smoked_without_old_path(self) -> None:
        preparer = self.read_tool("platform_prepare_service_user.sh")
        build = self.read_tool("platform_build_release.sh")
        smoke = self.read_tool("platform_deploy_smoke_impl.py")
        standalone_path = (
            "apps/platform_web/.next/standalone/.next/cache"
        )
        old_path = "apps/platform_web/.next/cache"

        self.assertIn(f'WEB_CACHE_DIR="$APP_DIR/current/{standalone_path}"', preparer)
        self.assertIn('runuser -u oldsparky-web -- test -w "$WEB_CACHE_DIR"', preparer)
        self.assertIn('if [[ -L "$WEB_CACHE_DIR" ]]', preparer)
        self.assertLess(
            preparer.index('if [[ -L "$WEB_CACHE_DIR" ]]'),
            preparer.index('install -d -o oldsparky-web -g oldsparky-web -m 0750 "$WEB_CACHE_DIR"'),
        )
        self.assertIn("rm -rf .next/standalone/.next/cache", build)
        self.assertIn(
            'git -C "$REPO_ROOT" archive --format=tar "$SOURCE_GIT_COMMIT" platform',
            build,
        )
        self.assertIn("WEB_RUNTIME_CACHE_RELATIVE", smoke)
        self.assertIn("release_standalone_cache_sandbox", smoke)
        self.assertIn("mode != 0o750", smoke)
        self.assertIn('"systemctl",', smoke)
        self.assertIn('"runuser",', smoke)
        self.assertNotIn(f'WEB_CACHE_DIR="$APP_DIR/current/{old_path}"', preparer)

    def test_nginx_outage_diagnostics_are_bounded_and_summary_only(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-web-runtime-diagnostics.yml"
        ).read_text(encoding="utf-8")

        self.assertIn("nginx_properties", workflow)
        self.assertIn("nginx_error_summary", workflow)
        self.assertIn("web_journal_summary", workflow)
        self.assertIn("journalctl -u deadlock-web", workflow)
        self.assertIn("-n 600", workflow)
        self.assertIn("nginx_error_log=/var/log/nginx/error.log", workflow)
        self.assertIn('tail -n 300 -- "$nginx_error_log"', workflow)
        self.assertIn("platform_nginx_error_summary.py", workflow)
        self.assertIn("platform_web_runtime_diagnostics_summary.py", workflow)
        self.assertIn('"kind":"web_runtime_diagnostics"', workflow)
        locked_start = workflow.index("<<'LOCKED'\n") + len("<<'LOCKED'\n")
        locked_end = workflow.index("\n          LOCKED\n", locked_start)
        locked_script = workflow[locked_start:locked_end]
        self.assertIn("nginx_error_log=/var/log/nginx/error.log", locked_script)
        self.assertIn('test -f "$nginx_error_log"', locked_script)
        keyscan_start = workflow.index(
            "      - name: Configure pinned production SSH"
        )
        collection_start = workflow.index(
            "      - name: Collect exact-window read-only evidence"
        )
        cleanup_start = workflow.index("      - name: Remove production SSH material")
        upload_start = workflow.index("      - name: Upload aggregate diagnostic evidence")
        self.assertNotIn('"status":"unavailable"', workflow)
        self.assertIn("collect_command_output", workflow)
        self.assertIn("producer_status", workflow)
        self.assertIn("producer failed with status", workflow)
        self.assertNotIn("|| true", workflow[collection_start:cleanup_start])
        self.assertIn('test -f "$nginx_error_log"', workflow)
        self.assertNotIn('cat "$nginx_error_log"', workflow)

        collect_start = workflow.index("  collect:")
        collect_end = workflow.index("\n  ", collect_start + 3)
        collect_job = workflow[collect_start:collect_end]
        self.assertNotRegex(collect_job, r"secrets\.PROD_SSH_(?:HOST|USER|KEY)")

        keyscan = workflow[keyscan_start:collection_start]
        self.assertIn("PROD_SSH_HOST:", keyscan)
        self.assertIn("PROD_SSH_KEY:", keyscan)
        self.assertNotIn("PROD_SSH_USER:", keyscan)

        collection = workflow[collection_start:cleanup_start]
        cleanup = workflow[cleanup_start:upload_start]
        self.assertIn("PROD_SSH_HOST:", collection)
        self.assertIn("PROD_SSH_USER:", collection)
        self.assertNotIn("PROD_SSH_KEY:", collection)
        self.assertIn('"$ssh_dir/id_ed25519"', cleanup)
        self.assertIn('"$ssh_dir/control.sock"', cleanup)
        self.assertIn('test ! -e "$ssh_dir/control.sock"', cleanup)
        self.assertIn('test ! -L "$ssh_dir"', cleanup)
        self.assertIn("SSH_DIR=", cleanup)
        upload = workflow[upload_start:]
        self.assertIn("id: cleanup_ssh", cleanup)
        self.assertIn(
            "if: ${{ always() && steps.cleanup_ssh.outcome == 'success' }}",
            upload,
        )
        self.assertIn("if-no-files-found: error", upload)
        self.assertNotIn("PROD_SSH_", upload)
        self.assertNotIn("secrets.", upload)
        self.assertNotIn("SSH_DIR", upload)

        self.assertNotIn("systemctl status deadlock-web", workflow)
        self.assertNotIn("web_cgroup_status", workflow)
        self.assertNotIn("active_release=", workflow)
        self.assertNotIn("sed -E", workflow[collection_start:cleanup_start])

        parsed = yaml.safe_load(workflow)
        collection_step = next(
            step
            for step in parsed["jobs"]["collect"]["steps"]
            if step.get("name") == "Collect exact-window read-only evidence"
        )
        command = collection_step["run"]
        fake_ssh = textwrap.dedent(
            """\
            #!/bin/bash
            : > "$FAKE_SSH_MARKER"
            cat "$FAKE_SSH_STDOUT"
            cat "$FAKE_SSH_STDERR" >&2
            exit "$FAKE_SSH_STATUS"
            """
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            ssh = bin_dir / "ssh"
            ssh.write_text(fake_ssh, encoding="utf-8")
            ssh.chmod(0o700)
            ssh_dir = root / "ssh"
            ssh_dir.mkdir(mode=0o700)
            (ssh_dir / "id_ed25519").write_text("synthetic-key\n", encoding="utf-8")
            (ssh_dir / "known_hosts").write_text("synthetic-host-key\n", encoding="utf-8")
            run_temp = root / "runner-temp"
            run_temp.mkdir(mode=0o700)
            stdout_path = root / "ssh.stdout"
            stderr_path = root / "ssh.stderr"
            base_env = {
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
                "RUNNER_TEMP": str(run_temp),
                "SSH_DIR": str(ssh_dir),
                "PROD_SSH_HOST": "synthetic.invalid",
                "PROD_SSH_USER": "runner",
                "EXPECTED_SHA": "a" * 40,
                "SINCE_UTC": "2026-10-11T10:00:00Z",
                "UNTIL_UTC": "2026-10-11T10:05:00Z",
                "FAKE_SSH_STDOUT": str(stdout_path),
                "FAKE_SSH_STDERR": str(stderr_path),
                "GITHUB_ENV": str(root / "github-env"),
            }
            remote_ok = (
                b'{"schema":1,"kind":"web_runtime_diagnostics"}\n'
                b"safe-summary\n"
                b"WEB_RUNTIME_COLLECTION_RESULT schema=1 stage=nginx_error_log_tail status=0 producer_status=0\n"
                b"WEB_RUNTIME_REMOTE_RESULT schema=1 stage=release_lock status=0\n"
            )

            def run_case(
                name: str,
                stdout: bytes,
                stderr: bytes = b"",
                ssh_status: int = 0,
                *,
                setup_failure: bool = False,
            ) -> tuple[subprocess.CompletedProcess[str], dict[str, object] | None, Path]:
                case_dir = root / name
                case_dir.mkdir()
                case_env = dict(base_env)
                case_env["RUNNER_TEMP"] = str(case_dir)
                case_env["FAKE_SSH_STATUS"] = str(ssh_status)
                ssh_marker = case_dir / "ssh-called"
                case_env["FAKE_SSH_MARKER"] = str(ssh_marker)
                stdout_path.write_bytes(stdout)
                stderr_path.write_bytes(stderr)
                if setup_failure:
                    (case_dir / "platform-production-web-runtime-diagnostics.txt").mkdir()
                result = subprocess.run(
                    ["bash", "-e", "-o", "pipefail", "-c", command],
                    cwd=root,
                    env=case_env,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                artifact_path = case_dir / "platform-production-web-runtime-diagnostics-artifact.txt"
                payload = None
                if artifact_path.is_file():
                    try:
                        payload = json.loads(artifact_path.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        pass
                self.assertFalse((case_dir / "platform-production-web-runtime-diagnostics-ssh-error.log").exists())
                self.assertFalse((case_dir / "platform-production-web-runtime-diagnostics.txt").is_file())
                if payload is not None:
                    encoded = json.dumps(payload, sort_keys=True)
                    self.assertNotIn("PRIVATE_SENTINEL", encoded)
                    self.assertEqual(artifact_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(ssh_marker.exists(), not setup_failure)
                return result, payload, artifact_path

            result, payload, artifact_path = run_case("success", remote_ok)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(payload)
            self.assertIn("safe-summary", artifact_path.read_text(encoding="utf-8"))
            self.assertNotIn("WEB_RUNTIME_", artifact_path.read_text(encoding="utf-8"))

            producer_failure = (
                b"WEB_RUNTIME_COLLECTION_RESULT schema=1 stage=deadlock_web_journalctl status=23 producer_status=23\n"
                b"WEB_RUNTIME_REMOTE_RESULT schema=1 stage=release_lock status=23\n"
            )
            result, payload, _ = run_case(
                "producer-failure",
                producer_failure,
                b"deadlock-web journalctl producer failed with status 23. PRIVATE_SENTINEL\n",
                23,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["collection_stage"], "deadlock_web_journalctl")
            self.assertEqual(payload["producer_status"], 23)
            self.assertEqual(payload["stderr_class"], "unclassified")

            auth_failure = b"Permission denied (publickey).\n"
            result, payload, _ = run_case("auth-failure", b"", auth_failure, 255)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["ssh_exit_code"], 255)
            self.assertEqual(payload["stderr_class"], "authentication_denied")
            result, payload, _ = run_case("unknown-255", b"", b"opaque PRIVATE_SENTINEL\n", 255)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["stderr_class"], "unclassified")

            malformed = remote_ok.replace(b"stage=release_lock", b"stage=unexpected")
            result, payload, _ = run_case("malformed-marker", malformed)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["remote_marker_status"], "missing_or_invalid")
            result, payload, _ = run_case("missing-marker", b"safe but unmarked\n")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["remote_marker_status"], "missing_or_invalid")

            result, payload, _ = run_case("oversized-capture", b"x" * (1024 * 1024 + 1))
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(payload["capture_size_exceeded"])

            result, payload, _ = run_case("setup-failure", b"", setup_failure=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(payload["runner_stage"], "runner_capture_setup")
            self.assertIsNone(payload["ssh_exit_code"])

    def test_runtime_diagnostic_summary_is_fixed_and_redacts_adversarial_lines(self) -> None:
        lines = (
            b'2026-09-11T10:00:00+00:00 web[1]: error request="GET /private?token=secret" '
            b'client=192.0.2.4 host=private.example command=/bin/sh -c secret\n',
            b"2026-09-11T10:00:01+00:00 web[1]: SIGTERM shutdown\n",
            b"2026-09-11T10:00:02+00:00 kernel: Out of memory: Killed process 42\n",
        )

        journal = platform_web_runtime_diagnostics_summary.summarize_log_lines(
            lines, kind="web_journal"
        )
        kernel = platform_web_runtime_diagnostics_summary.summarize_log_lines(
            lines, kind="kernel_oom"
        )
        properties = platform_web_runtime_diagnostics_summary.summarize_properties(
            (
                b"ActiveState=active\n",
                b"Result=success\n",
                b"ExecMainStatus=143\n",
                b"RestartUSec=5s\n",
                b"ExecMainStartTimestamp=Thu 2026-09-11 10:00:00 UTC\n",
                b"ExecMainExitTimestamp=https://private.example/?at=2027-01-01T00:00:00Z\n",
                b"Environment=PLATFORM_SECRET_KEY=do-not-return\n",
                b"ExecStart=/private/command-line\n",
            ),
            service="web",
        )

        encoded = json.dumps(
            {"journal": journal, "kernel": kernel, "properties": properties},
            sort_keys=True,
        )
        for secret in (
            "192.0.2.4",
            "private.example",
            "/private",
            "token=secret",
            "do-not-return",
            "/private/command-line",
            "2027-01-01T00:00:00Z",
        ):
            self.assertNotIn(secret, encoded)
        self.assertEqual(journal["class_counts"]["error"], 1)
        self.assertEqual(journal["class_counts"]["shutdown"], 1)
        self.assertEqual(kernel["class_counts"]["oom"], 1)
        self.assertEqual(properties["status"], "ok")
        self.assertEqual(properties["properties"]["ActiveState"], "active")
        self.assertEqual(properties["properties"]["ExecMainStatus"], 143)
        self.assertEqual(properties["properties"]["RestartUSec"], "5s")
        self.assertIsNone(properties["properties"]["ExecMainExitTimestamp"])
        self.assertEqual(
            platform_web_runtime_diagnostics_summary.summarize_log_lines(
                (), kind="web_journal"
            )["status"],
            "empty",
        )
        self.assertEqual(platform_nginx_error_summary.summarize_lines(())["status"], "empty")
        url_only = platform_web_runtime_diagnostics_summary.summarize_log_lines(
            (b'web error request="GET https://private.example/2027-01-01T00:00:00Z?query=secret"\n',),
            kind="web_journal",
        )
        self.assertIsNone(url_only["first_timestamp"])

    def test_nginx_error_summary_never_returns_request_or_client_data(self) -> None:
        lines = (
            b'2026/09/11 10:00:00 [error] 1#1: *1 connect() failed '
            b'(111: Connection refused) while connecting to upstream, '
            b'client: 192.0.2.1, server: old-sparky.com, '
            b'request: "GET /private?token=do-not-return HTTP/1.1", '
            b'upstream: "http://127.0.0.1:3000/private", '
            b'host: "old-sparky.com"\n',
            b'2026/09/11 10:00:01 [warn] 1#1: *2 upstream timed out, '
            b'client: 198.51.100.7, request: "GET /secret"\n',
        )

        payload = platform_nginx_error_summary.summarize_lines(lines)
        encoded = json.dumps(payload, sort_keys=True)

        self.assertEqual(payload["line_count"], 2)
        self.assertEqual(
            payload["error_class_counts"],
            {
                "client_closed": 0,
                "client_timeout": 0,
                "other": 0,
                "upstream_connect_failed": 1,
                "upstream_invalid_response": 0,
                "upstream_premature_close": 0,
                "upstream_reset": 0,
                "upstream_timeout": 1,
                "worker_process": 0,
            },
        )
        self.assertNotIn("192.0.2.1", encoded)
        self.assertNotIn("old-sparky.com", encoded)
        self.assertNotIn("/private", encoded)
        self.assertNotIn("do-not-return", encoded)
        self.assertEqual(
            platform_nginx_error_summary._severity(b"[request-token] arbitrary"),
            "unknown",
        )

    def test_nginx_error_summary_enforces_a_hard_line_bound(self) -> None:
        payload = platform_nginx_error_summary.summarize_lines(
            (b"2026/09/11 10:00:00 [error] other\n" for _ in range(301))
        )

        self.assertEqual(payload["line_count"], 300)
        self.assertTrue(payload["truncated"])

        giant_line = io.BytesIO(b"x" * (platform_nginx_error_summary.MAX_INPUT_BYTES * 2))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(platform_nginx_error_summary.main([], stream=giant_line), 0)
        bounded = json.loads(output.getvalue())
        self.assertEqual(bounded["line_count"], 1)
        self.assertEqual(bounded["overlong_lines"], 1)
        self.assertLessEqual(
            giant_line.tell(), platform_nginx_error_summary.MAX_INPUT_BYTES
        )

    def test_operator_rollback_cannot_complete_without_restart_and_smoke(self) -> None:
        rollback = self.read_tool("platform_release_rollback.sh")
        self.assertIn("Production rollback requires restart, readiness and smoke", rollback)
        self.assertIn('"$APP_DIR" == "/opt/oldsparky/platform"', rollback)
        self.assertIn("rollback-runtime-pending", rollback)
        self.assertIn("smoke-passed", rollback)

    def test_mutating_diagnostics_are_manual_or_post_deploy_and_sha_locked(self) -> None:
        content = (
            WORKFLOW_DIR / "platform-production-content-diagnostics.yml"
        ).read_text(encoding="utf-8")
        diagnostics = (WORKFLOW_DIR / "platform-production-diagnostics.yml").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("\n  push:\n", content)
        self.assertNotIn("\n  push:\n", diagnostics)
        for workflow in (content, diagnostics):
            self.assertIn("platform_release_lock_exec.sh", workflow)
            self.assertIn("--expected-sha", workflow)

        content_refresh_at = content.index("tools/platform_refresh_home_content.sh")
        content_sample_at = content.index("tools/platform_public_content_diagnostic.py")
        self.assertLess(content_refresh_at, content_sample_at)
        self.assertIn('source "$runtime/current/tools/platform_runtime_common.sh"', content)
        self.assertIn('sample_line_count="$(grep -c \'^PUBLIC_CONTENT_SAMPLE_JSON \'', content)
        content_diagnostic_tool = (
            PLATFORM_ROOT / "tools" / "platform_public_content_diagnostic.py"
        ).read_text(encoding="utf-8")
        for marker in (
            "PATCH_READ_CONCURRENCY = 4",
            "READ_ROUNDS = 3",
            "PATCH_DETAIL_KEY_PREFIX + patch_id",
            "coordinated_refreshes",
            "hero_metadata_pending",
            "russian_abilities",
            "response_bytes_total",
            "trust_env=False",
            "asyncio.TaskGroup()",
            "asyncio.run(",
            "PLATFORM_PUBLIC_CONTENT_EXPECTED_HOME_PATCH_IDS",
        ):
            self.assertIn(marker, content_diagnostic_tool)
        self.assertIn("expected_home_patch_ids", content)
        self.assertIn("expected_hero_patch_ids", content)
        self.assertIn("declare -A expected_home_seen=()", content)
        self.assertIn("duplicate home patch ID", content)
        self.assertIn("duplicate hero patch ID", content)
        self.assertIn(
            '-- /bin/bash -s -- "$expected_home_patch_ids" "$expected_hero_patch_ids"',
            content,
        )
        self.assertNotIn("1846651706696737", content_diagnostic_tool)
        self.assertNotIn('"content": payload', content_diagnostic_tool)
        self.assertNotIn("print(payload)", content_diagnostic_tool)

        for path in (*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml")):
            workflow = path.read_text(encoding="utf-8")
            if path.name == "platform-maintenance.yml":
                maintenance = _maintenance_sources()
                self.assertEqual(workflow, maintenance["callee"])
                _assert_maintenance_boundary(self, maintenance)
                # The production runner executes only the reviewed raw controller
                # from this caller's exact commit, without a checkout or redirects.
                required = (
                    'source = os.environ["GITHUB_SHA"]',
                    'http.client.HTTPSConnection("api.github.com", timeout=15)',
                    'connection.request("GET", "/repos/StrayForest/old_sparky/contents/platform/tools/'
                    'platform_maintenance.py?ref=" + source,',
                    '"Accept": "application/vnd.github.raw+json"',
                    "raw = response.read(65537)",
                    "if response.status != 200:",
                    "if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != expected:",
                    'exec(compile(raw, "platform_maintenance.py", "exec"))',
                )
                for marker in required:
                    self.assertEqual(workflow.count(marker), 1, marker)
                positions = [workflow.index(marker) for marker in required]
                self.assertEqual(positions, sorted(positions))
            elif "platform/tools/" in workflow:
                if path.name == "platform-production-backup.yml":
                    # The helper bytes are rederived from the exact source
                    # checkout and compared with the downloaded bundle; the
                    # workflow-branch tree is never treated as that source.
                    self.assertRegex(
                        workflow,
                        r"(?m)^\s+uses:\s*actions/checkout@[0-9a-f]{40}",
                        path.name,
                    )
                    self.assertIn("ref: ${{ inputs.source_sha }}", workflow)
                    self.assertIn('rev-parse HEAD)" = "$SOURCE_SHA"', workflow)
                    self.assertIn('run.get("event") != "push"', workflow)
                    self.assertIn('run.get("head_branch") != "dev"', workflow)
                    self.assertIn('run.get("head_sha") != source_sha', workflow)
                    self.assertNotIn("gh attestation verify", workflow)
                    self.assertIn('row.get("digest", "")', workflow)
                    self.assertIn('sha256sum "$artifact_dir/outer.zip"', workflow)
                    self.assertIn('manifest.get("source_sha") != source_sha', workflow)
                else:
                    self.assertRegex(workflow, r"actions/checkout@[0-9a-f]{40}", path.name)
                    self.assertIn("persist-credentials: false", workflow, path.name)

        profile_fixture = (
            WORKFLOW_DIR / "platform-production-profile-review-fixture.yml"
        ).read_text(encoding="utf-8")
        self.assertNotIn("continue-on-error: true", profile_fixture)
        self.assertIn("id: create_fixture", profile_fixture)
        self.assertIn('report.get("status") != "passed"', profile_fixture)
        self.assertIn('report.get("success") is not True', profile_fixture)
        self.assertIn('report.get("process_exit_code") != 0', profile_fixture)
        self.assertIn("steps.create_fixture.outcome == 'success'", profile_fixture)
        self.assertIn("if: ${{ always() }}", profile_fixture)
        retained_abort = (
            WORKFLOW_DIR / "platform-production-retained-load-abort.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("trap 'rm -f -- \"$raw_log\"' EXIT", retained_abort)

        for name, marker in (
            ("platform-patch-translation-qa.yml", "platform-patch-translation-warmup"),
            ("platform-production-content-diagnostics.yml", "platform-content-diagnostics"),
        ):
            workflow = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            verify_at = workflow.index("Verify exact completed production deployment provenance")
            pending_at = workflow.index("Mark ", verify_at + 1)
            self.assertLess(verify_at, pending_at, name)
            self.assertIn('"path": ".github/workflows/platform-production-deploy.yml"', workflow, name)
            self.assertIn('"event": "workflow_dispatch"', workflow, name)
            self.assertIn('"conclusion": "success"', workflow, name)
            self.assertIn('status.get("context") == "platform-production-deploy"', workflow, name)
            self.assertIn('status.get("target_url") == os.environ["SOURCE_RUN_URL"]', workflow, name)
            self.assertIn('output.write("deploy_ready=false\\n")', workflow, name)
            self.assertIn('output.write("deploy_ready=true\\n")', workflow, name)
            self.assertIn(
                "steps.verify_deploy_provenance.outputs.deploy_ready == 'true'",
                workflow,
                name,
            )
            self.assertIn(f'context\\":\\"{marker}', workflow, name)

        self.assertEqual(diagnostics.count("home_content.refresh_home_content()"), 1)
        self.assertIn('print("PRODUCTION_PATCH_ID=" + patch_id)', diagnostics)
        self.assertIn('sed -n \'s/^PRODUCTION_PATCH_ID=//p\'', diagnostics)
        deploy = (WORKFLOW_DIR / "platform-production-deploy.yml").read_text(
            encoding="utf-8"
        )
        production_start = deploy.index("  production:")
        self.assertIn("inputs.mode == 'deploy'", deploy[production_start:])
        marker_at = deploy.index("Mark production deployment successful")
        self.assertIn('context\\":\\"platform-production-deploy', deploy[marker_at:])
        self.assertIn('description\\":\\"Production deployment and live smoke passed', deploy[marker_at:])

    def test_content_diagnostics_failure_phase_is_closed_and_private(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-content-diagnostics.yml"
        ).read_text(encoding="utf-8")
        function_start = workflow.index("validate_content_failure_phase() {")
        function_end = workflow.index("\n          }\n", function_start) + len("\n          }\n")
        function_source = textwrap.dedent(workflow[function_start:function_end])

        def validate(markers: list[str]) -> subprocess.CompletedProcess[str]:
            with tempfile.TemporaryDirectory() as temporary:
                remote_log = Path(temporary) / "remote.log"
                remote_log.write_text("\n".join(markers) + "\n", encoding="ascii")
                return subprocess.run(
                    [
                        "bash",
                        "-c",
                        function_source + '\nvalidate_content_failure_phase "$1"',
                        "content-phase-contract",
                        str(remote_log),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )

        youtube_passed = (
            "CONTENT_DIAGNOSTIC_PHASE schema=1 stage=youtube_probe "
            "status=passed exit_class=none"
        )
        forced_refresh_failed = (
            "CONTENT_DIAGNOSTIC_PHASE schema=1 stage=forced_home_refresh "
            "status=failed exit_class=command"
        )
        valid = validate([youtube_passed, forced_refresh_failed])
        self.assertEqual(valid.returncode, 0)
        self.assertEqual(valid.stdout, forced_refresh_failed + "\n")
        self.assertEqual(valid.stderr, "")

        for invalid_markers in (
            [youtube_passed, forced_refresh_failed, forced_refresh_failed],
            [youtube_passed, forced_refresh_failed + " detail=secret"],
            [forced_refresh_failed],
            [
                youtube_passed,
                forced_refresh_failed,
                "CONTENT_DIAGNOSTIC_PHASE schema=1 stage=unknown status=failed exit_class=command",
            ],
            [
                "CONTENT_DIAGNOSTIC_PHASE schema=1 stage=youtube_probe "
                "status=failed exit_class=command",
                forced_refresh_failed,
            ],
            [youtube_passed],
            [],
        ):
            with self.subTest(markers=invalid_markers):
                result = validate(invalid_markers)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

        marker = "CONTENT_DIAGNOSTIC_PHASE schema=1 stage="
        self.assertIn("trap content_diagnostic_error ERR", workflow)
        self.assertIn("exit_class=command", workflow)
        self.assertEqual(
            workflow.count("CURRENT_CONTENT_STAGE="), 9,
            "only four fixed stage starts, four clears and one initial clear are expected",
        )
        for stage in (
            "youtube_probe",
            "forced_home_refresh",
            "local_home_shape",
            "public_content_sample",
        ):
            self.assertIn(f"CURRENT_CONTENT_STAGE={stage}", workflow)
            self.assertIn(f"stage={stage} status=passed exit_class=none", workflow)
        self.assertIn(marker, workflow)
        self.assertLess(
            workflow.index('printf \'%s\\n\' "$phase_line"'),
            workflow.index('rm -f -- "$remote_log" "$remote_error"', workflow.index("validate_content_failure_phase")),
        )
        self.assertIn("exit 1", workflow[workflow.index("if (( remote_status != 0 )); then"):])

    def test_all_production_ssh_workflows_pin_host_identity(self) -> None:
        workflow_names = ('platform-live-launch.yml', 'platform-live-user-qa.yml', 'platform-media-migration-diagnostics.yml', 'platform-patch-translation-qa.yml', 'platform-production-as12-proof.yml', 'platform-production-content-diagnostics.yml', 'platform-production-deploy.yml', 'platform-production-diagnostics.yml', 'platform-production-external-load.yml', 'platform-production-release-abort.yml', 'platform-production-retained-load-cleanup.yml', 'platform-production-retained-load-abort.yml', 'platform-production-storage-diagnostics.yml', 'platform-production-web-runtime-diagnostics.yml')
        expected_fingerprint = "SHA256:1SvoVPU2QXAxj3TlwX3DO/7wGPdl3WcKXPIM87xSQ+Y"
        for name in workflow_names:
            workflow = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            self.assertIn(expected_fingerprint, workflow, name)
            self.assertTrue(
                "StrictHostKeyChecking yes" in workflow
                or "StrictHostKeyChecking=yes" in workflow,
                name,
            )
            self.assertIn("ssh-keygen -lf", workflow, name)
            self.assertNotIn(
                'ssh-keyscan -T 10 -H "$PROD_SSH_HOST" >> ~/.ssh/known_hosts',
                workflow,
                name,
            )

    def test_all_workflow_ssh_secrets_are_scoped_to_trusted_run_steps(self) -> None:
        maintenance = _maintenance_sources()
        _assert_maintenance_boundary(self, maintenance)
        secret_names = {"PROD_SSH_HOST", "PROD_SSH_USER", "PROD_SSH_KEY"}
        secret_assignment = re.compile(
            r"^\s+(?P<name>PROD_SSH_(?:HOST|USER|KEY)):\s*"
            r"\$\{\{\s*secrets\.(?P=name)\s*\}\}\s*$",
            re.MULTILINE,
        )
        job_pattern = re.compile(
            r"^  (?P<name>[A-Za-z0-9_-]+):\n"
            r"(?P<body>.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            re.MULTILINE | re.DOTALL,
        )
        step_start = re.compile(r"^      - ", re.MULTILINE)
        ssh_cleanup_target = re.compile(
            r"(?m)^\s*\"(?:\$(?:ssh_dir|SSH_DIR)/|\$HOME/\.ssh/|~\/\.ssh\/)(?:"
            r"id_ed25519|old_sparky_prod|known_hosts(?:\.scan)?|config|"
            r"control(?:\.sock|-master(?:\.sock)?)"
            r")\"\s*\\?\s*$"
        )
        ssh_directory_cleanup = re.compile(
            r'(?m)^\s*rm -rf -- "\$(?:ssh_dir|SSH_DIR)"'
            r'(?:\s*\|\|\s*cleanup_status=\$\?)?\s*$'
        )
        workflow_paths = sorted(
            (*WORKFLOW_DIR.glob("*.yml"), *WORKFLOW_DIR.glob("*.yaml"))
        )
        self.assertTrue(workflow_paths)
        cpu_pair_source = (TOOLS_DIR / "platform_cpu_diagnostic_pair.py").read_text(
            encoding="utf-8"
        )
        for required_cpu_cleanup_contract in (
            'if ssh_lifecycle.get("closed") is not True:',
            'ssh_lifecycle.get("mux_off_enforced") is True',
            'ssh_lifecycle.get("last_command_returned") is True',
            'report["ssh_material_safe_to_remove"] = True',
            '"material_hidden": ssh_hidden.get("value") is True',
        ):
            self.assertIn(required_cpu_cleanup_contract, cpu_pair_source)
        expression_count = 0
        standard_cleanup_dirs = {
            "platform-cloudflare-range-alert.yml": "platform-cloudflare-range-alert-ssh",
            "platform-live-user-qa.yml": "platform-live-user-qa-ssh",
            "platform-media-migration-diagnostics.yml": "platform-media-migration-diagnostics-ssh",
            "platform-patch-translation-qa.yml": "platform-patch-translation-qa-ssh",
            "platform-production-backup.yml": "platform-production-backup-ssh",
            "platform-production-content-diagnostics.yml": "platform-production-content-diagnostics-ssh",
            "platform-production-deploy.yml": "platform-production-deploy-ssh",
            "platform-production-diagnostics.yml": "platform-production-diagnostics-ssh",
            "platform-production-release-abort.yml": "platform-production-release-abort-ssh",
            "platform-production-release-recover.yml": "platform-production-release-recovery-ssh",
            "platform-production-service-recovery.yml": "platform-production-service-recovery-ssh",
        }

        for path in workflow_paths:
            workflow_expression_count = 0
            source = path.read_text(encoding="utf-8")
            self.assertFalse(
                re.search(r"^  PROD_SSH_(?:HOST|USER|KEY):", source, re.MULTILINE),
                f"{path.name} has workflow-level SSH secrets",
            )
            jobs = tuple(job_pattern.finditer(source))
            self.assertTrue(jobs, path.name)

            for job_match in jobs:
                job_name = job_match.group("name")
                job = job_match.group("body")
                ssh_material_created = False
                ssh_material_cleanup_seen = False
                if path.name == "platform-production-deploy.yml" and job_name == "maintenance":
                    # The verified local workflow call forwards exactly three
                    # named expressions. It has no executable runner of its own.
                    self.assertEqual(source, maintenance["deploy"])
                    forwarded = [match.group("name") for match in secret_assignment.finditer(job)]
                    self.assertCountEqual(forwarded, secret_names)
                    workflow_expression_count += len(forwarded)
                job_env = re.search(
                    r"^    env:\n(?P<body>.*?)(?=^    steps:\n|\Z)",
                    job,
                    re.MULTILINE | re.DOTALL,
                )
                if job_env is not None:
                    self.assertIsNone(
                        secret_assignment.search(job_env.group("body")),
                        f"{path.name}:{job_name} has job-level SSH secrets",
                    )
                    self.assertNotRegex(
                        job_env.group("body"),
                        r"secrets\.PROD_SSH_(?:HOST|USER|KEY)",
                        f"{path.name}:{job_name} has a job-level SSH secret expression",
                    )

                starts = [match.start() for match in step_start.finditer(job)]
                steps = tuple(
                    job[start:end]
                    for start, end in zip(starts, (*starts[1:], len(job)))
                )
                for step_index, step in enumerate(steps):
                    location = f"{path.name}:{job_name}:{step_index}"
                    step_secrets = {
                        match.group("name")
                        for match in secret_assignment.finditer(step)
                    }
                    if path.name == "platform-maintenance.yml" and job_name == "guard" and step_index == 0:
                        self.assertEqual(source, maintenance["callee"])
                        self.assertFalse(step_secrets, location)
                        self.assertIn("id: guard", step)
                        for name in secret_names:
                            binding = name + ": ${{ inputs.phase == 'activate' && secrets." + name + " || '' }}"
                            self.assertEqual(step.count(binding), 1, location)
                            step_secrets.add(name)
                    uses_match = re.search(
                        r"^        uses:\s*([^\s#]+)", step, re.MULTILINE
                    )
                    uses = "" if uses_match is None else uses_match.group(1)
                    run_match = re.search(
                        r"^        run:\s*\|?\s*$", step, re.MULTILINE
                    )
                    run = "" if run_match is None else step[run_match.end() :]

                    if uses.startswith("actions/checkout@"):
                        self.assertRegex(
                            step,
                            r"(?m)^\s+persist-credentials:\s*false\s*$",
                            f"{location} must disable checkout credentials",
                        )
                    if uses.startswith(("actions/checkout@", "actions/download-artifact@")):
                        self.assertFalse(
                            ssh_material_created,
                            f"{location} must not run while production SSH material is present",
                        )
                    if uses.startswith(("actions/checkout@", "actions/download-artifact@")):
                        self.assertFalse(
                            ssh_material_created,
                            f"{location} must not run while a private SSH key is present",
                        )
                        self.assertFalse(
                            secret_names.intersection(step_secrets), location
                        )
                        self.assertNotIn("secrets.PROD_SSH_", step, location)
                    if uses and ssh_material_cleanup_seen:
                        bounded_cpu_summary = (
                            path.name == "platform-production-external-load.yml"
                            and job_name == "cpu-diagnostic-pair"
                            and (
                                "name: Publish only the bounded diagnostic summary" in step
                                or "name: Publish only the bounded SSR capacity summary" in step
                            )
                        )
                        bounded_ssr_rejection = (
                            path.name == "platform-production-external-load.yml"
                            and job_name == "cpu-diagnostic-pair"
                            and "name: Publish bounded SSR sanitizer rejection details" in step
                        )
                        if bounded_cpu_summary:
                            sanitizer_step_id = (
                                "sanitize-cpu-report"
                                if "name: Publish only the bounded diagnostic summary" in step
                                else "sanitize-ssr-capacity"
                            )
                            condition = re.search(
                                r"(?m)^\s+if:\s*(.+)$", step
                            )
                            self.assertIsNotNone(condition, location)
                            self.assertEqual(
                                condition.group(1).strip(),
                                "${{ always() && steps."
                                f"{sanitizer_step_id}.outcome == 'success' " + "}}",
                                f"{location} must upload only a successfully sanitized report",
                            )
                            report_path = (
                                "${{ runner.temp }}/cpu-diagnostic-report/cpu-diagnostic.json"
                                if sanitizer_step_id == "sanitize-cpu-report"
                                else "${{ runner.temp }}/ssr-capacity-report/ssr-capacity.json"
                            )
                            self.assertIn(
                                report_path,
                                step,
                                location,
                            )
                            self.assertNotRegex(
                                step,
                                r"(?:PROD_SSH_(?:HOST|USER|KEY)|SSH_DIR|id_ed25519|known_hosts|old_sparky_prod|report\.json|ssh-lifecycle)",
                                f"{location} must not publish raw diagnostics or SSH material",
                            )
                        elif bounded_ssr_rejection:
                            condition = re.search(
                                r"(?m)^\s+if:\s*(.+)$", step
                            )
                            self.assertIsNotNone(condition, location)
                            self.assertEqual(
                                condition.group(1).strip(),
                                "${{ always() && inputs.ssr_capacity_diagnostic_only == true "
                                "&& steps.remove-diagnostic-ssh-material.outcome == 'success' "
                                "&& steps.remove-ssr-capacity-ssh.outcome == 'success' "
                                "&& steps.sanitize-ssr-capacity.outcome == 'failure' }}",
                                f"{location} must upload only the bounded rejection after both SSH cleanups",
                            )
                            self.assertRegex(
                                step,
                                r"(?m)^\s+id:\s*publish-ssr-sanitizer-rejection\s*$",
                                location,
                            )
                            self.assertIn(
                                "${{ runner.temp }}/ssr-capacity-report/sanitizer-failure.json",
                                step,
                                location,
                            )
                            self.assertRegex(
                                step,
                                r"(?m)^\s+if-no-files-found:\s*ignore\s*$",
                                location,
                            )
                            self.assertRegex(
                                step,
                                r"(?m)^\s+retention-days:\s*1\s*$",
                                location,
                            )
                            self.assertNotRegex(
                                step,
                                r"(?:PROD_SSH_(?:HOST|USER|KEY)|SSH_DIR|id_ed25519|known_hosts|old_sparky_prod|report\.json|failure-fingerprint\.json)",
                                f"{location} must not publish raw diagnostics or SSH material",
                            )
                        else:
                            cleanup_step_id = (
                                "remove-diagnostic-ssh-material"
                                if path.name == "platform-production-external-load.yml"
                                and job_name == "cpu-diagnostic-pair"
                                else "cleanup_ssh"
                            )
                            self.assertRegex(
                                step,
                                rf"steps\.{re.escape(cleanup_step_id)}\.outcome\s*==\s*['\"]success['\"]",
                                f"{location} must not run after an unsuccessful SSH cleanup",
                            )
                            self.assertNotRegex(
                                step,
                                r"(?:PROD_SSH_(?:HOST|USER|KEY)|SSH_DIR|id_ed25519|known_hosts|old_sparky_prod)",
                                f"{location} must not inherit cleaned production SSH material",
                            )
                    if "run_checked_out_client" in run:
                        self.assertFalse(
                            secret_names.intersection(step_secrets), location
                        )
                        self.assertNotIn("secrets.PROD_SSH_", step, location)

                    if re.search(
                        r"printf .*PROD_SSH_KEY.*>.*(?:id_ed25519|old_sparky_prod)",
                        run,
                        re.DOTALL,
                    ):
                        ssh_material_created = True
                        ssh_material_cleanup_seen = False
                    has_ssh_cleanup = (
                        ssh_cleanup_target.search(run) is not None
                        or ssh_directory_cleanup.search(run) is not None
                        or (
                            re.search(r'rm -f -- .*"\$ssh_dir/id_ed25519"', run)
                            and 'test ! -e "$ssh_dir"' in run
                        )
                    )
                    cpu_report_bound_cleanup = (
                        path.name == "platform-production-external-load.yml"
                        and job_name == "cpu-diagnostic-pair"
                        and "Remove diagnostic SSH material" in step
                    )
                    if cpu_report_bound_cleanup:
                        always_guarded = re.search(
                            r"(?m)^\s+if:\s*(?:\$\{\{\s*)?.*always\(\)",
                            step,
                        )
                        self.assertIsNotNone(always_guarded, location)
                        for required_cleanup_contract in (
                            "read_private_json(lifecycle_path, 2_048)",
                            "read_private_json(report_path, 64_000)",
                            'report.get("ssh_material_safe_to_remove") is not True',
                            "if not isinstance(lifecycle, dict) or set(lifecycle) != {",
                            '"schema", "event", "source_sha", "run_id", "attempt",',
                            '"config_dir_dev", "config_dir_ino", "material_hidden",',
                            'type(lifecycle.get("material_hidden")) is not bool',
                            'lifecycle.get("source_sha") != source_sha',
                            'lifecycle.get("run_id") != run_id',
                            'lifecycle.get("attempt") != attempt',
                            'binding.get("source_sha") != source_sha',
                            'binding.get("run_id") != run_id',
                            'binding.get("attempt") != attempt',
                            'set(os.listdir(directory_fd)) != {',
                            '"config", "id_ed25519", "known_hosts"}',
                            'member.st_uid != os.geteuid()',
                            'member.st_gid != os.getegid()',
                            "member.st_nlink != 1",
                            "stat.S_IMODE(member.st_mode) != 0o600",
                            "os.open(name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW",
                            "os.unlink(name, dir_fd=directory_fd)",
                            "os.rmdir(ssh_dir)",
                        ):
                            self.assertIn(required_cleanup_contract, run, location)
                        ssh_material_created = False
                        ssh_material_cleanup_seen = True
                    if has_ssh_cleanup and "test ! -e" in run:
                        always_guarded = re.search(
                            r"(?m)^\s+if:\s*(?:\$\{\{\s*)?.*always\(\)",
                            step,
                        )
                        trap_guarded = "trap " in run and " EXIT" in run
                        self.assertTrue(
                            always_guarded or trap_guarded,
                            f"{location} must clean production SSH material on every exit",
                        )
                        ssh_material_created = False
                        ssh_material_cleanup_seen = True

                    for secret_name in secret_names:
                        if re.search(rf"\${{{secret_name}}}|\${secret_name}\b", run):
                            self.assertIn(secret_name, step_secrets, location)
                    workflow_expression_count += len(step_secrets)

                self.assertFalse(
                    ssh_material_created,
                    f"{path.name}:{job_name} must clean production SSH material before job exit",
                )

            self.assertEqual(
                len(re.findall(r"secrets\.PROD_SSH_(?:HOST|USER|KEY)", source)),
                workflow_expression_count,
                f"{path.name} has an out-of-scope SSH secret expression",
            )
            expression_count += workflow_expression_count

        for workflow_name, directory_name in standard_cleanup_dirs.items():
            source = (WORKFLOW_DIR / workflow_name).read_text(encoding="utf-8")
            cleanup_start = source.index("      - name: Remove production SSH material")
            next_step = source.find("\n      - name:", cleanup_start + 1)
            cleanup = source[cleanup_start:] if next_step == -1 else source[cleanup_start:next_step]
            self.assertIn(
                f'ssh_dir="$RUNNER_TEMP/{directory_name}"',
                cleanup,
                workflow_name,
            )
            self.assertIn(
                f'test "$ssh_dir" = "$RUNNER_TEMP/{directory_name}"',
                cleanup,
                workflow_name,
            )
            self.assertIn("if: ${{ always() }}", cleanup, workflow_name)
            self.assertNotIn("continue-on-error: true", cleanup, workflow_name)
            self.assertIn('test -d "$ssh_dir" && test ! -L "$ssh_dir"', cleanup, workflow_name)
            self.assertIn('rm -f -- \\', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/id_ed25519"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/known_hosts"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/known_hosts.scan"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/config"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/control.sock"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/control-master"', cleanup, workflow_name)
            self.assertIn('"$ssh_dir/control-master.sock"', cleanup, workflow_name)
            self.assertIn('rmdir -- "$ssh_dir"', cleanup, workflow_name)
            self.assertNotIn('rm -rf -- "$ssh_dir"', cleanup, workflow_name)
            self.assertIn("printf '%s\\n' 'SSH_DIR=' >> \"$GITHUB_ENV\"", cleanup)
            self.assertIn('test -z "${SSH_DIR:-}"', cleanup, workflow_name)

        self.assertGreater(expression_count, 0)

    def test_storage_diagnostics_are_read_only(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("expected_sha", workflow)
        self.assertIn('test "$GITHUB_REF" = "refs/heads/dev"', workflow)
        self.assertIn("run-retention-preview", workflow)
        self.assertNotIn('"$python_bin" "$current/tools/platform_storage_maintenance.py" --json', workflow)
        self.assertIn("--check-latest --max-age-hours 24 --json", workflow)
        self.assertIn('CURRENT_STAGE=backup_check', workflow)
        self.assertIn('summary_tool" --mode backup --phase check', workflow)
        self.assertIn('"previous_release_id"', workflow)
        self.assertIn('"previous_source_sha"', workflow)
        self.assertIn('CURRENT_STAGE=identity_recheck', workflow)
        self.assertIn('release_pointer_changed', workflow)
        self.assertIn('systemctl show deadlock-maintenance.timer', workflow)
        self.assertIn("LastTriggerUSec,NextElapseUSecRealtime", workflow)
        self.assertIn('"unit_source_match"', workflow)
        self.assertIn('"dropin_identity": "none" if not dropins else "unexpected_present"', workflow)
        self.assertIn('timer_dir="$(mktemp -d)"', workflow)
        self.assertIn('chmod 700 "$timer_dir"', workflow)
        self.assertIn('ulimit -f 16;', workflow)
        self.assertIn('timer_size <= 16384', workflow)
        self.assertIn('3<"$timer_file"', workflow)
        self.assertNotIn('timer_output=', workflow)
        self.assertIn("timeout --foreground 5s systemctl show", workflow)
        self.assertIn(
            "df -B1 --output=size,used,avail,pcent -- \"$path\"", workflow
        )
        self.assertIn(
            "df --output=iused,iavail,ipcent -- \"$path\"", workflow
        )
        self.assertIn("journalctl --disk-usage", workflow)
        self.assertIn("du -x -s -B1 -- \"$path\"", workflow)
        self.assertIn("platform_storage_evidence_summary.py", workflow)
        self.assertIn("backup_failure_run_id", workflow)
        self.assertIn("backup_failure_run_attempt", workflow)
        self.assertIn("backup_failure_source_sha", workflow)
        self.assertIn('filename = f"backup-failure-{run_id}-{attempt}.json"', workflow)
        self.assertIn("ulimit -f 2048", workflow)
        self.assertIn("os.open(filename, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, dir_fd=shared_fd)", workflow)
        self.assertIn('stat.S_IMODE(named.st_mode) != 0o600', workflow)
        self.assertIn('not stat.S_ISREG(named.st_mode)', workflow)
        self.assertIn('or named.st_nlink != 1', workflow)
        self.assertIn('or record.get("source_sha") != source_sha', workflow)
        self.assertIn('"payload_b64"', workflow)
        self.assertIn("BACKUP_FAILURE_RECEIPT_PATH", workflow)
        self.assertIn('"payload_b64" in encoded', workflow)
        self.assertIn("backup_failure_receipt_payload", workflow)
        self.assertIn('"state": "missing"', workflow)
        self.assertIn('"state": "unavailable"', workflow)
        self.assertIn('"state": "read"', workflow)
        self.assertIn("platform-production-backup-failure-helper-", workflow)
        self.assertIn('platform_release_lock.sh" --run', workflow)
        self.assertIn('python_bin="$runtime/shared/venv/bin/python"', workflow)
        self.assertIn('platform_health_monitor.py" \\\n            --disk-min-free-gib 5 --disk-max-used-percent 90', workflow)
        self.assertIn('CURRENT_STAGE=strict_readiness', workflow)
        self.assertIn('"kind": "health_monitor_state"', workflow)
        self.assertIn('"status": "unavailable", "reason": "report_invalid"', workflow)
        parsed_workflow = yaml.safe_load(workflow)
        collection_step = next(
            step
            for step in parsed_workflow["jobs"]["collect"]["steps"]
            if step.get("id") == "collect_storage"
        )
        shell_syntax = subprocess.run(
            ["bash", "-n"],
            input=collection_step["run"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(shell_syntax.returncode, 0, shell_syntax.stderr)
        remote_script = re.search(
            r"<<'REMOTE'\n(?P<source>.*?)\n[ ]*REMOTE(?:\n|$)",
            collection_step["run"],
            re.DOTALL,
        )
        self.assertIsNotNone(remote_script)
        remote_source = remote_script.group("source")
        health_summary_match = re.search(
            r"<<'HEALTH_SUMMARY'\n(?P<source>.*?)\n[ ]*HEALTH_SUMMARY(?:\n|$)",
            remote_source,
            re.DOTALL,
        )
        self.assertIsNotNone(health_summary_match)
        health_summary_source = textwrap.dedent(health_summary_match.group("source"))
        health_check_match = re.search(
            r"<<'HEALTH_CHECK'\n(?P<source>.*?)\n[ ]*HEALTH_CHECK(?:\n|$)",
            remote_source,
            re.DOTALL,
        )
        self.assertIsNotNone(health_check_match)
        health_check_source = textwrap.dedent(health_check_match.group("source"))
        self.assertIn("umask 077", health_check_source)
        self.assertIn("verify_release_identity || exit 20", health_check_source)
        self.assertIn("verify_release_identity || exit 27", health_check_source)
        self.assertIn(
            '"$python_bin" -I -B "$release_dir/tools/platform_health_monitor.py"',
            health_check_source,
        )
        self.assertNotIn(
            '/usr/bin/python3 -I -B "$release_dir/tools/platform_health_monitor.py"',
            health_check_source,
        )
        expected_health_checks = {
            "service:deadlock-api", "service:deadlock-worker",
            "service:deadlock-web", "service:nginx", "api_ready",
            "disk", "memory", "backup", "certificate",
        }

        def run_health_summary(report: dict[str, object], command_status: int = 0) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as temporary:
                report_path = Path(temporary) / "health.json"
                report_path.write_text(json.dumps(report), encoding="utf-8")
                report_path.chmod(0o600)
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-", str(report_path), str(command_status)],
                    input=health_summary_source,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("health-private-sentinel", result.stdout)
                return json.loads(result.stdout)

        def run_health_summary_bytes(payload: bytes, command_status: int = 0) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as temporary:
                report_path = Path(temporary) / "health.json"
                report_path.write_bytes(payload)
                report_path.chmod(0o600)
                result = subprocess.run(
                    [sys.executable, "-I", "-B", "-", str(report_path), str(command_status)],
                    input=health_summary_source,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn("health-private-sentinel", result.stdout)
                return json.loads(result.stdout)

        checks = [
            {"name": name, "ok": True, "detail": {"private": "health-private-sentinel"}}
            for name in sorted(expected_health_checks)
        ]
        healthy_report = {
            "event": "platform_health_monitor",
            "timestamp": "2026-11-28T05:00:00+00:00",
            "ok": True,
            "failed": [],
            "checks": checks,
        }
        healthy_summary = run_health_summary(healthy_report)
        self.assertEqual(healthy_summary["status"], "ok")
        self.assertEqual(set(healthy_summary["checks"]), expected_health_checks)
        self.assertEqual(
            set(healthy_summary), {"schema", "kind", "status", "checks", "failed_count"}
        )
        failed_report = json.loads(json.dumps(healthy_report))
        failed_report["checks"][3]["ok"] = False
        failed_report["failed"] = [failed_report["checks"][3]["name"]]
        failed_report["ok"] = False
        failed_summary = run_health_summary(failed_report, 1)
        self.assertEqual(failed_summary["status"], "failed")
        self.assertEqual(failed_summary["checks"][failed_report["failed"][0]], False)
        unknown_report = json.loads(json.dumps(healthy_report))
        unknown_report["checks"][0]["name"] = "service:unknown"
        self.assertEqual(run_health_summary(unknown_report)["status"], "unavailable")
        duplicate_report = json.loads(json.dumps(healthy_report))
        duplicate_report["checks"][0] = dict(duplicate_report["checks"][1])
        self.assertEqual(run_health_summary(duplicate_report)["status"], "unavailable")
        wrong_status_report = json.loads(json.dumps(healthy_report))
        wrong_status_report["ok"] = False
        self.assertEqual(run_health_summary(wrong_status_report)["status"], "unavailable")
        self.assertEqual(
            run_health_summary_bytes(b'{"private":"health-private-sentinel"}')["status"],
            "unavailable",
        )
        oversized_report = json.loads(json.dumps(healthy_report))
        oversized_report["checks"][0]["detail"] = {"private": "x" * 70000}
        self.assertEqual(
            run_health_summary_bytes(json.dumps(oversized_report).encode())["status"],
            "unavailable",
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "platform"
            release_id = "gha-health-fixture"
            source_sha = "a" * 40
            release = runtime / "releases" / release_id
            tools = release / "tools"
            tools.mkdir(parents=True)
            shared_python = runtime / "shared" / "venv" / "bin" / "python"
            shared_python.parent.mkdir(parents=True)
            shared_python.symlink_to(sys.executable)
            current = runtime / "current"
            current.symlink_to(release, target_is_directory=True)
            (release / "RELEASE.json").write_text(
                json.dumps({"release_slug": release_id, "source_git_commit": source_sha}),
                encoding="utf-8",
            )
            report_path = root / "private" / "health.json"
            report_path.parent.mkdir(mode=0o700)
            lock_wrapper = tools / "platform_release_lock.sh"
            lock_wrapper.write_text(
                "#!/bin/sh\n[ \"$1\" = --run ] || exit 2\nshift\nexec \"$@\"\n",
                encoding="utf-8",
            )
            lock_wrapper.chmod(0o700)
            report_json = json.dumps(healthy_report, separators=(",", ":"))
            monitor = tools / "platform_health_monitor.py"
            monitor.write_text(
                "import os, pathlib, sys\n"
                "expected = ['--disk-min-free-gib', '5', '--disk-max-used-percent', '90']\n"
                "if sys.argv[1:] != expected: raise SystemExit(81)\n"
                f"print({report_json!r})\n"
                "if os.environ.get('HEALTH_TEST_DRIFT') == '1':\n"
                " current = pathlib.Path(os.environ['HEALTH_TEST_CURRENT'])\n"
                " alternate = pathlib.Path(os.environ['HEALTH_TEST_ALTERNATE'])\n"
                " current.unlink(); current.symlink_to(alternate, target_is_directory=True)\n",
                encoding="utf-8",
            )
            monitor.chmod(0o644)

            def run_health_script(*, drift: bool) -> subprocess.CompletedProcess[str]:
                environment = os.environ.copy()
                environment["HEALTH_TEST_DRIFT"] = "1" if drift else "0"
                environment["HEALTH_TEST_CURRENT"] = str(current)
                environment["HEALTH_TEST_ALTERNATE"] = str(root / "alternate-release")
                return subprocess.run(
                    [
                        str(lock_wrapper), "--run", "/bin/bash", "-s", "--",
                        str(runtime), release_id, source_sha, str(report_path), str(shared_python),
                    ],
                    input=health_check_source,
                    text=True,
                    capture_output=True,
                    env=environment,
                    check=False,
                )

            success = run_health_script(drift=False)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertEqual(success.stdout, "")
            self.assertNotIn("health-private-sentinel", success.stderr)
            self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)
            self.assertIn("health-private-sentinel", report_path.read_text(encoding="utf-8"))
            report_path.unlink()
            alternate = runtime / "releases" / "gha-health-alternate"
            (alternate / "tools").mkdir(parents=True)
            (alternate / "RELEASE.json").write_text(
                json.dumps({"release_slug": alternate.name, "source_git_commit": "b" * 40}),
                encoding="utf-8",
            )
            drifted = run_health_script(drift=True)
            self.assertEqual(drifted.returncode, 27)
            self.assertEqual(drifted.stdout, "")
            self.assertNotIn("health-private-sentinel", drifted.stderr)

        receipt_reader = remote_source.index('if [[ -n "$backup_failure_run_id" ]]; then')
        deferred_retention_exit = remote_source.index(
            'if (( retention_failure_code != 0 )); then'
        )
        self.assertLess(receipt_reader, deferred_retention_exit)
        self.assertEqual(
            remote_source.count('retention_failure_code="$failure_code"'),
            3,
        )
        self.assertNotIn('exit "$failure_code"', remote_source[receipt_reader:])
        self.assertIn('exit "$retention_failure_code"', remote_source[deferred_retention_exit:])
        embedded = re.search(
            r'cat > "\$backup_failure_helper" <<\'BACKUP_FAILURE_HELPER\'\n'
            r"(?P<source>.*?)\n[ ]*BACKUP_FAILURE_HELPER(?:\n|$)",
            collection_step["run"],
            re.DOTALL,
        )
        self.assertIsNotNone(embedded)
        self.assertEqual(
            embedded.group("source") + "\n",
            (PLATFORM_ROOT / "tools/platform_backup_failure_receipt.py").read_text(encoding="utf-8"),
        )
        self.assertIn("id: cleanup_ssh", workflow)
        cleanup_start = workflow.index("      - name: Remove production SSH material")
        cleanup_end = workflow.index("      - name: Upload storage diagnostic evidence", cleanup_start)
        cleanup = workflow[cleanup_start:cleanup_end]
        self.assertIn("if: ${{ always() }}", cleanup)
        self.assertIn("CLEANUP_BACKUP_FAILURE_FILES", cleanup)
        self.assertIn("os.O_NOFOLLOW", cleanup)
        self.assertIn("os.fstat(descriptor)", cleanup)
        self.assertIn("os.unlink(name, dir_fd=directory_fd)", cleanup)
        self.assertIn("backup failure temporary file remains after cleanup", cleanup)
        self.assertNotIn("actions/checkout@", workflow)
        self.assertNotIn("rm -f -- \"$runtime/shared/backup-failure", workflow)
        self.assertNotIn("systemctl restart", workflow)
        self.assertNotIn("df -hT", workflow)
        self.assertNotIn("findmnt", workflow)
        self.assertNotIn("fuser", workflow)
        self.assertNotIn("lslocks", workflow)
        self.assertNotIn("--apply", workflow)
        self.assertNotIn("platform_storage_maintenance.py --backup-only", workflow)
        self.assertNotIn("systemctl start deadlock-maintenance", workflow)
        self.assertNotIn("systemctl restart", workflow)
        self.assertNotIn("rm -rf", workflow)
        self.assertNotIn('exec 9>"$retained_load_lock"', workflow)

        self.assertIn("os.O_NOFOLLOW", workflow)
        self.assertIn("os.fstat(descriptor)", workflow)
        self.assertIn("named = lock_path.lstat()", workflow)
        self.assertIn("CURRENT_STAGE=retention_dry_run", workflow)
        self.assertIn('run-retention-preview "$maintenance_unit_source"', workflow)
        self.assertIn('systemctl show deadlock-maintenance.service', workflow)
        self.assertIn(
            'maintenance_unit_source="$runtime/releases/$current_id/deploy/systemd/deadlock-maintenance.service"',
            workflow,
        )
        self.assertNotIn(
            'maintenance_unit_source="$current/deploy/systemd/deadlock-maintenance.service"',
            workflow,
        )
        self.assertNotIn('"$python_bin" "$current/tools/platform_storage_maintenance.py" --json', workflow)
        release_preview = workflow.index("CURRENT_STAGE=release_retention_preview")
        liveqa_preview = workflow.index("CURRENT_STAGE=liveqa_cache_preview")
        aggregate_retention = workflow.index("CURRENT_STAGE=retention_dry_run")
        self.assertLess(release_preview, liveqa_preview)
        self.assertLess(liveqa_preview, aggregate_retention)
        self.assertIn('timeout --foreground 180s "$python_bin" -I -B -', workflow)
        self.assertIn('"$runtime" "$current_id" "$previous_id"', workflow)
        self.assertIn("MAX_CANDIDATES = 32", workflow)
        self.assertIn("module.build_retention_plan(\n                  runtime,\n                  keep=2,\n                  min_age_days=0,", workflow)
        self.assertIn("module.prune_runtime_cache(\n                  apply=False,\n                  keep=1,\n                  app_dir=runtime,", workflow)
        self.assertIn('"kind": "release_retention_preview"', workflow)
        self.assertIn('"kind": "liveqa_cache_preview"', workflow)
        self.assertIn('retention_rc=$?', workflow)
        self.assertIn('outcome":"threshold"', workflow)
        self.assertIn('outcome":"bounded_error_class"', workflow)
        self.assertIn("report_ready=true", workflow)
        self.assertIn("remote_exit_code=$?", workflow)
        upload = workflow.index("- name: Upload storage diagnostic evidence")
        preserve_failure = workflow.index("- name: Preserve remote collection failure status")
        self.assertLess(upload, preserve_failure)
        self.assertIn("steps.collect_storage.outputs.report_ready == 'true'", workflow)
        self.assertIn("if-no-files-found: error", workflow)
        self.assertNotIn('cat "$ssh_error"', workflow)

        release_marker = (
            'release_identity="$(/usr/bin/python3 -I - "$runtime" "$expected_sha" '
            "<<'PY'\n"
        )
        release_start = workflow.index(release_marker) + len(release_marker)
        release_end = workflow.index("\n          PY\n          )\" \\\n", release_start)
        release_reader = textwrap.dedent(workflow[release_start:release_end])
        timer_marker = (
            'timer_summary="$(/usr/bin/python3 -I - "$current" 3<"$timer_file" '
            "<<'PY'\n"
        )
        timer_start = workflow.index(timer_marker) + len(timer_marker)
        timer_end = workflow.index("\n          PY\n          )\" \\\n", timer_start)
        timer_reader = textwrap.dedent(workflow[timer_start:timer_end])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "platform"
            releases = runtime / "releases"
            releases.mkdir(parents=True)
            current_release = releases / "release-current"
            previous_release = releases / "release-previous"
            current_release.mkdir()
            previous_release.mkdir()
            current_sha = "a" * 40
            previous_sha = "b" * 40
            (current_release / "RELEASE.json").write_text(
                json.dumps(
                    {"release_slug": current_release.name, "source_git_commit": current_sha}
                ),
                encoding="utf-8",
            )
            (previous_release / "RELEASE.json").write_text(
                json.dumps(
                    {"release_slug": previous_release.name, "source_git_commit": previous_sha}
                ),
                encoding="utf-8",
            )
            (runtime / "current").symlink_to(Path("releases") / current_release.name)
            (runtime / "previous").symlink_to(Path("releases") / previous_release.name)
            identity = subprocess.run(
                [sys.executable, "-I", "-", str(runtime), current_sha],
                input=release_reader,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(identity.returncode, 0, identity.stderr)
            self.assertEqual(
                identity.stdout.strip(),
                "\t".join(
                    (
                        current_release.name,
                        current_sha,
                        previous_release.name,
                        previous_sha,
                    )
                ),
            )
            (current_release / "RELEASE.json").write_text(
                '{"release_slug":"release-current","release_slug":"forged",'
                f'"source_git_commit":"{current_sha}"}}',
                encoding="utf-8",
            )
            duplicate_identity = subprocess.run(
                [sys.executable, "-I", "-", str(runtime), current_sha],
                input=release_reader,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(duplicate_identity.returncode, 2)
            self.assertEqual(duplicate_identity.stdout, "")

            installed_timer = root / "deadlock-maintenance.timer"
            source_timer = runtime / "deploy/systemd/deadlock-maintenance.timer"
            source_timer.parent.mkdir(parents=True)
            timer_bytes = b"[Timer]\nOnCalendar=*-*-* 04:15:00\n"
            source_timer.write_bytes(timer_bytes)
            installed_timer.write_bytes(timer_bytes)
            timer_reader = timer_reader.replace(
                'Path("/etc/systemd/system/deadlock-maintenance.timer")',
                f"Path({str(installed_timer)!r})",
            )
            def run_timer(raw_input: str) -> subprocess.CompletedProcess[str]:
                try:
                    os.fstat(3)
                    owns_fd3 = False
                except OSError:
                    reserved_fd3 = os.open(os.devnull, os.O_RDONLY)
                    if reserved_fd3 != 3:
                        os.close(reserved_fd3)
                        raise AssertionError("expected to reserve child fd 3")
                    owns_fd3 = True
                try:
                    with tempfile.TemporaryFile() as timer_stream:
                        timer_stream.write(raw_input.encode("utf-8"))
                        timer_stream.seek(0)
                        descriptor = timer_stream.fileno()
                        if descriptor <= 3:
                            raise AssertionError("timer fixture must use a non-standard fd")

                        def bind_timer_to_fd3() -> None:
                            os.dup2(descriptor, 3)
                            os.close(descriptor)

                        return subprocess.run(
                            [sys.executable, "-I", "-", str(runtime), str(descriptor)],
                            input=timer_reader,
                            text=True,
                            capture_output=True,
                            check=False,
                            pass_fds=(descriptor, 3),
                            preexec_fn=bind_timer_to_fd3,
                        )
                finally:
                    if owns_fd3:
                        os.close(3)

            timer_input = "\n".join(
                (
                    "LoadState=loaded",
                    "ActiveState=active",
                    "SubState=waiting",
                    "UnitFileState=enabled",
                    "LastTriggerUSec=Fri 2026-10-09 04:40:00 EEST",
                    "NextElapseUSecRealtime=Sat 2026-10-10 04:15:00 EEST",
                    f"FragmentPath={installed_timer}",
                    "DropInPaths=",
                )
            )
            timer_result = run_timer(timer_input)
            self.assertEqual(timer_result.returncode, 0, timer_result.stderr)
            timer_summary = json.loads(timer_result.stdout)
            self.assertTrue(timer_summary["unit_source_match"])
            self.assertEqual(timer_summary["last_trigger_utc"], "2026-10-09T01:40:00Z")
            self.assertEqual(timer_summary["next_trigger_utc"], "2026-10-10T01:15:00Z")
            self.assertEqual(timer_summary["dropin_identity"], "none")
            self.assertNotIn(str(installed_timer), timer_result.stdout)

            unexpected_dropin = timer_input.replace(
                "DropInPaths=", "DropInPaths=/etc/systemd/system/deadlock-maintenance.timer.d/override.conf"
            )
            changed_timer = run_timer(unexpected_dropin)
            self.assertEqual(changed_timer.returncode, 0, changed_timer.stderr)
            changed_summary = json.loads(changed_timer.stdout)
            self.assertEqual(changed_summary["dropin_count"], 1)
            self.assertEqual(changed_summary["dropin_identity"], "unexpected_present")
            self.assertNotIn("override.conf", changed_timer.stdout)

            # OpenSSH sends a shell command string, not an argv vector: joining
            # empty local arguments drops their positional boundaries remotely.
            # Run this workflow step with a stub that models that serialization,
            # then execute the exact extracted remote argument/bootstrap prefix.
            ssh_bin = Path(temporary) / "bin"
            ssh_bin.mkdir()
            fake_ssh = ssh_bin / "ssh"
            fake_ssh.write_text(
                textwrap.dedent(
                    r"""
                    #!/usr/bin/python3
                    import os
                    import shlex
                    import subprocess
                    import sys

                    argv = sys.argv[1:]
                    destination = os.environ["FAKE_SSH_DESTINATION"]
                    index = argv.index(destination)
                    # OpenSSH constructs a single remote command string from argv.
                    remote_command = " ".join(argv[index + 1 :])
                    remote_argv = shlex.split(remote_command)
                    script = sys.stdin.read()
                    marker = "runtime=/opt/oldsparky/platform\n"
                    args = remote_argv[3:]
                    if len(args) == 4 and args[1:] == ["-", "-", "-"]:
                        state = "empty"
                    else:
                        state = "bound" if len(args) == 4 else "missing"
                    command_ok = remote_argv[:3] == ["bash", "-s", "--"]
                    marker_ok = marker in script
                    with open(os.environ["FAKE_SSH_TRACE"], "w", encoding="ascii") as stream:
                        stream.write(
                            f"argument_count={len(args)}\nstate={state}\n"
                            f"command_ok={command_ok}\nmarker_ok={marker_ok}\n"
                        )
                    if not marker_ok or not command_ok:
                        raise SystemExit(96)
                    prefix = script.split(marker, 1)[0]
                    harness = r'''if [[ -z "$backup_failure_run_id" \
                      && -z "$backup_failure_run_attempt" \
                      && -z "$backup_failure_source_sha" ]]; then
                      status_json=$(printf '{"schema":1,"kind":"collection_status","status":"ok","stage":"%s","exit_code":0}' empty_tuple)
                      printf '%s\n' "$status_json"
                    elif [[ "$backup_failure_run_id" == 39248154270 \
                      && "$backup_failure_run_attempt" == 2 \
                      && "$backup_failure_source_sha" == \
                        bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb ]]; then
                      receipt_json=$(printf '{"schema":1,"kind":"backup_failure_receipt_payload","state":"missing"}')
                      status_json=$(printf '{"schema":1,"kind":"collection_status","status":"ok","stage":"%s","exit_code":0}' bound_tuple)
                      printf '%s\n' "$receipt_json"
                      printf '%s\n' "$status_json"
                    else
                      report_failure identity invalid_test_binding 1
                    fi
                    '''
                    completed = subprocess.run(
                        ["/bin/bash", "-s", "--", *args],
                        input=(prefix + harness).encode(),
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        check=False,
                    )
                    sys.stdout.buffer.write(completed.stdout)
                    sys.exit(completed.returncode)
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)

            def run_ssh_transport_case(
                case_name: str,
                run_id: str,
                run_attempt: str,
                source_sha: str,
                expected_stage: str,
                expected_state: str,
            ) -> None:
                case_dir = Path(temporary) / case_name
                case_dir.mkdir()
                case_temp = case_dir / "runner-temp"
                case_temp.mkdir(mode=0o700)
                case_ssh = case_dir / "ssh"
                case_ssh.mkdir(mode=0o700)
                (case_ssh / "config").write_text("Host *\\n", encoding="ascii")
                (case_ssh / "id_ed25519").write_text("test-only\\n", encoding="ascii")
                github_env = case_dir / "github-env"
                github_output = case_dir / "github-output"
                trace = case_dir / "ssh-trace"
                child_env = {
                    **os.environ,
                    "PATH": f"{ssh_bin}:{os.environ['PATH']}",
                    "RUNNER_TEMP": str(case_temp),
                    "GITHUB_ENV": str(github_env),
                    "GITHUB_OUTPUT": str(github_output),
                    "GITHUB_RUN_ID": "39300000000",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "EXPECTED_SHA": "d" * 40,
                    "BACKUP_FAILURE_RUN_ID": run_id,
                    "BACKUP_FAILURE_RUN_ATTEMPT": run_attempt,
                    "BACKUP_FAILURE_SOURCE_SHA": source_sha,
                    "SSH_DIR": str(case_ssh),
                    "PROD_SSH_HOST": "synthetic.invalid",
                    "PROD_SSH_USER": "runner",
                    "FAKE_SSH_DESTINATION": "runner@synthetic.invalid",
                    "FAKE_SSH_TRACE": str(trace),
                }
                completed = subprocess.run(
                    ["bash", "-c", collection_step["run"]],
                    cwd=case_dir,
                    env=child_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                self.assertTrue(trace.exists(), completed.stderr)
                self.assertEqual(
                    trace.read_text(encoding="ascii"),
                    f"argument_count=4\nstate={expected_state}\ncommand_ok=True\nmarker_ok=True\n",
                )
                report = case_temp / "platform-production-storage-diagnostics-artifact.txt"
                rows = [
                    json.loads(line)
                    for line in report.read_text(encoding="ascii").splitlines()
                ]
                self.assertTrue(
                    any(
                        row.get("kind") == "collection_status"
                        and row.get("stage") == expected_stage
                        for row in rows
                    ),
                    rows,
                )
                self.assertTrue(
                    any(
                        row.get("kind") == "collection_transport"
                        and row.get("exit_code") == 0
                        for row in rows
                    ),
                    rows,
                )

            run_ssh_transport_case("empty-tuple", "", "", "", "empty_tuple", "empty")
            run_ssh_transport_case(
                "populated-tuple", "39248154270", "2", "b" * 40, "bound_tuple", "bound"
            )

    @unittest.skipUnless(os.geteuid() == 0, "lock probe fixture requires root")
    def test_storage_diagnostics_backup_receipt_reader_is_bound_and_private(self) -> None:
        workflow = yaml.safe_load(
            (WORKFLOW_DIR / "platform-production-storage-diagnostics.yml").read_text(
                encoding="utf-8"
            )
        )
        run = next(
            step["run"]
            for step in workflow["jobs"]["collect"]["steps"]
            if step.get("id") == "collect_storage"
        )
        reader_match = re.search(
            r"(?ms)^[ \t]*/usr/bin/python3 -I - \"\$runtime/shared\".*?<<'PY'\n(?P<script>.*?)^PY$",
            run,
        )
        self.assertIsNotNone(reader_match)
        reader = reader_match.group("script")
        remote_match = re.search(
            r"<<'REMOTE'\n(?P<script>.*?)\n[ ]*REMOTE(?:\n|$)", run, re.DOTALL
        )
        self.assertIsNotNone(remote_match)
        remote = remote_match.group("script")
        retention_start = remote.index('retention_status="$(printf')
        retention_end = remote.index(
            "printf '{\"schema\":1,\"kind\":\"collection_status\"",
            retention_start,
        )
        retention_section = remote[retention_start:retention_end]
        sanitizer_match = re.search(
            r"(?ms)^\s*/usr/bin/python3 -I - .*?<<'SANITIZE_BACKUP_FAILURE'\n"
            r"(?P<script>.*?)^SANITIZE_BACKUP_FAILURE$",
            run,
        )
        self.assertIsNotNone(sanitizer_match)
        sanitizer = sanitizer_match.group("script")
        run_id, attempt, source_sha = "39248154270", "1", "a" * 40
        binding = {"run_id": run_id, "attempt": attempt, "source_sha": source_sha}

        with tempfile.TemporaryDirectory() as temporary:
            shared = Path(temporary) / "shared"
            shared.mkdir(mode=0o755)
            os.chmod(shared, 0o755)

            def collect() -> dict[str, object]:
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        reader,
                        str(shared),
                        run_id,
                        attempt,
                        source_sha,
                        str(os.geteuid()),
                        str(os.getegid()),
                    ],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                return json.loads(completed.stdout)

            receipt_path = shared / f"backup-failure-{run_id}-{attempt}.json"
            self.assertEqual(collect()["state"], "missing")
            receipt_path.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "event": "platform_backup_failure",
                        "operation": "create",
                        **binding,
                    }
                ),
                encoding="ascii",
            )
            os.chmod(receipt_path, 0o600)
            payload = collect()
            self.assertEqual(payload["state"], "read")
            self.assertEqual(base64.b64decode(payload["payload_b64"]), receipt_path.read_bytes())

            receipt_path.unlink()
            receipt_path.symlink_to(Path(temporary) / "missing-target")
            self.assertEqual(collect()["state"], "unavailable")

            receipt_path.unlink()
            receipt_path.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "event": "platform_backup_failure",
                        "operation": "create",
                        **(binding | {"source_sha": "b" * 40}),
                    }
                ),
                encoding="ascii",
            )
            os.chmod(receipt_path, 0o600)
            self.assertEqual(collect()["state"], "unavailable")

            def run_retention_and_sanitize(
                case_name: str, receipt_bytes: bytes | None
            ) -> tuple[int, list[dict[str, object]]]:
                case_runtime = Path(temporary) / case_name
                case_shared = case_runtime / "shared"
                releases = case_runtime / "releases"
                current_id = "current-release"
                previous_id = "previous-release"
                (releases / current_id).mkdir(parents=True)
                (releases / previous_id).mkdir()
                case_shared.mkdir(mode=0o755)
                os.chmod(case_shared, 0o755)
                (case_runtime / "current").symlink_to(releases / current_id)
                (case_runtime / "previous").symlink_to(releases / previous_id)
                case_receipt = case_shared / f"backup-failure-{run_id}-{attempt}.json"
                if receipt_bytes is not None:
                    case_receipt.write_bytes(receipt_bytes)
                    case_receipt.chmod(0o600)
                remote_report = Path(temporary) / f"{case_name}-remote.txt"
                remote_report.touch(mode=0o600)
                remote_report.chmod(0o600)
                shell = "\n".join(
                    (
                        "set -Eeuo pipefail",
                        "retention_classification='{" + '"status":"unhealthy"' + "}'",
                        "retention_rc=0",
                        f"backup_failure_run_id={run_id}",
                        f"backup_failure_run_attempt={attempt}",
                        f"backup_failure_source_sha={source_sha}",
                        f"runtime={case_runtime}",
                        'current="$runtime/current"',
                        f"current_id={current_id}",
                        f"previous_id={previous_id}",
                        retention_section,
                    )
                )
                remote_result = subprocess.run(
                    ["bash", "-c", shell], capture_output=True, text=True, timeout=10
                )
                remote_report.write_text(remote_result.stdout, encoding="ascii")
                receipt_temp = Path(temporary) / f"{case_name}-receipt.json"
                helper = TOOLS_DIR / "platform_backup_failure_receipt.py"
                sanitize_result = subprocess.run(
                    [
                        sys.executable, "-I", "-c", sanitizer,
                        str(remote_report), str(helper), str(receipt_temp),
                        run_id, attempt, source_sha, str(remote_result.returncode),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(sanitize_result.returncode, 0, sanitize_result.stderr)
                rows = [json.loads(line) for line in remote_report.read_text().splitlines()]
                self.assertNotIn("payload_b64", remote_report.read_text())
                return remote_result.returncode, rows

            valid_receipt = {
                "schema": 1,
                "event": "platform_backup_failure",
                **binding,
                "operation": "create",
                "bundle_sha256": "b" * 64,
                "stage": "backup_create",
                "public_summary_error": "none",
                "public_summary_normalizer_diagnostic": {
                    "schema": 1,
                    "status": "not_run",
                    "normalizer_exit_code": None,
                    "stdout_bytes": None,
                    "stdout_sha256": None,
                    "stdout_class": "not_run",
                    "stderr_bytes": None,
                    "stderr_sha256": None,
                    "stderr_class": "not_run",
                    "exception_class": "none",
                    "collector_error_class": "none",
                },
                "exit_code": 1,
                "report_state": "typed_failure",
                "report_error_class": "storage",
                "restore_diagnostic": None,
                "scratch_unit_diagnostic": None,
                "scratch_admission_diagnostic": None,
                "backup_disk_diagnostic": None,
                "scratch_host_guard_diagnostic": None,
                "scratch_first_fault": None,
                "scratch_resource_attribution": None,
                "scratch_phase_attribution": None,
                "scratch_cleanup_status": None,
                "report_bytes": 31,
                "report_sha256": "c" * 64,
                "stderr_state": "read",
                "stderr_exception_class": "none",
                "stderr_bytes": 17,
                "stderr_sha256": "d" * 64,
            }
            cases = (
                ("present-valid", json.dumps(valid_receipt).encode("ascii"), "available"),
                ("missing", None, "unavailable"),
                ("present-invalid", json.dumps({**binding, "event": "platform_backup_failure", "operation": "create"}).encode("ascii"), "unavailable"),
            )
            for case_name, receipt_bytes, expected_diagnostic_status in cases:
                with self.subTest(case=case_name):
                    remote_exit, rows = run_retention_and_sanitize(case_name, receipt_bytes)
                    self.assertEqual(remote_exit, 1)
                    failure = next(row for row in rows if row.get("kind") == "collection_failure")
                    self.assertEqual(failure["stage"], "retention_threshold")
                    diagnostic = next(
                        row for row in rows if row.get("kind") == "backup_failure_diagnostic"
                    )
                    self.assertEqual(diagnostic["status"], expected_diagnostic_status)
                    if case_name == "present-valid":
                        self.assertEqual(diagnostic["stage"], "backup_create")

    def test_storage_diagnostic_lock_probe_output_reaches_canonical_summary(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        marker = (
            'lock_state="$(/usr/bin/python3 -I - "$retained_load_lock" '
            '2>/dev/null <<\'PY\'\n'
        )
        start = workflow.index(marker) + len(marker)
        end = workflow.index("\n          PY\n          )\"", start)
        probe = textwrap.dedent(workflow[start:end])
        self.assertEqual(probe.count('lock_root = Path("/run/lock")'), 1)
        probe = probe.replace(
            'lock_root = Path("/run/lock")', "lock_root = lock_path.parent"
        )
        summary_tool = TOOLS_DIR / "platform_storage_evidence_summary.py"

        with tempfile.TemporaryDirectory() as temporary:
            lock_root = Path(temporary)
            lock_root.chmod(0o700)
            lock_path = lock_root / "oldsparky-retained-load.lock"
            lock_path.write_bytes(b"retained-load-lock-fixture")
            lock_path.chmod(0o600)
            os.chown(lock_path, 0, 0)
            identity = (lock_path.stat().st_dev, lock_path.stat().st_ino)
            original_bytes = lock_path.read_bytes()

            def run_probe() -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-I", "-", str(lock_path)],
                    input=probe,
                    text=True,
                    capture_output=True,
                    check=False,
                )

            unlocked = run_probe()
            self.assertEqual(unlocked.returncode, 0, unlocked.stderr)
            self.assertEqual(unlocked.stdout.strip(), "state=unlocked")
            summarized_unlocked = subprocess.run(
                [sys.executable, "-I", str(summary_tool), "--mode", "lock"],
                input=unlocked.stdout,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(summarized_unlocked.returncode, 0, summarized_unlocked.stderr)
            self.assertFalse(json.loads(summarized_unlocked.stdout)["lock_held"])

            descriptor = os.open(lock_path, os.O_RDWR)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = run_probe()
            finally:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
            self.assertEqual(held.returncode, 0, held.stderr)
            self.assertEqual(held.stdout.strip(), "state=held")
            summarized_held = subprocess.run(
                [sys.executable, "-I", str(summary_tool), "--mode", "lock"],
                input=held.stdout,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(summarized_held.returncode, 0, summarized_held.stderr)
            self.assertTrue(json.loads(summarized_held.stdout)["lock_held"])
            self.assertEqual(
                (lock_path.stat().st_dev, lock_path.stat().st_ino), identity
            )
            self.assertEqual(lock_path.read_bytes(), original_bytes)

    def test_storage_diagnostic_retention_classifier_is_closed_and_threshold_aware(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        marker = (
            'retention_classification="$(/usr/bin/python3 -I - "$retention_file" '
            '2>/dev/null <<\'PY\'\n'
        )
        start = workflow.index(marker) + len(marker)
        end = workflow.index("\n          PY\n          )\"", start)
        classifier = textwrap.dedent(workflow[start:end])

        cases = (
            (
                {
                    "ok": False,
                    "mode": "dry-run",
                    "disk_after": {"free_bytes": 1024, "used_percent": 99.5},
                    "limits": {"minimum_free_bytes": 5 * 1024**3, "maximum_used_percent": 90},
                    "private": "/home/operator/report.json",
                },
                "unhealthy",
                "disk_threshold",
            ),
            (
                {"ok": False, "status": "failed", "error_class": "lock", "private": "token"},
                "failed",
                "lock",
            ),
            (
                {
                    "ok": True,
                    "mode": "dry-run",
                    "disk_after": {"free_bytes": 8 * 1024**3, "used_percent": 70},
                    "limits": {
                        "minimum_free_bytes": 5 * 1024**3,
                        "maximum_used_percent": 90,
                    },
                },
                "ok",
                "none",
            ),
            (
                {
                    "ok": False,
                    "mode": "dry-run",
                    "disk_after": {"free_bytes": 8 * 1024**3, "used_percent": 70},
                    "limits": {
                        "minimum_free_bytes": 5 * 1024**3,
                        "maximum_used_percent": 90,
                    },
                },
                "failed",
                "inconsistent_result",
            ),
            (
                {
                    "ok": True,
                    "mode": "dry-run",
                    "disk_after": {"free_bytes": 1024, "used_percent": 99.5},
                    "limits": {
                        "minimum_free_bytes": 5 * 1024**3,
                        "maximum_used_percent": 90,
                    },
                },
                "failed",
                "inconsistent_result",
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, (payload, expected_status, expected_error) in enumerate(cases):
                report = root / f"retention-{index}.json"
                report.write_text(json.dumps(payload), encoding="utf-8")
                completed = subprocess.run(
                    [sys.executable, "-I", "-", str(report)],
                    input=classifier,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, completed.stderr)
                result = json.loads(completed.stdout)
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["error_class"], expected_error)
                self.assertNotIn("private", completed.stdout)
                self.assertNotIn("token", completed.stdout)
            invalid = root / "retention-invalid.json"
            invalid.write_text(
                json.dumps({"ok": False, "status": "failed", "error_class": "secret-token"}),
                encoding="utf-8",
            )
            rejected = subprocess.run(
                [sys.executable, "-I", "-", str(invalid)],
                input=classifier,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(rejected.returncode, 2)
            self.assertEqual(rejected.stdout, "")

    def test_storage_diagnostic_expected_unhealthy_exit_is_summarized_before_failure(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        remote_start = workflow.index(
            "          set -Eeuo pipefail\n          CURRENT_STAGE=identity\n"
        )
        remote_end = workflow.index("\n          REMOTE\n", remote_start)
        remote_script = textwrap.dedent(workflow[remote_start:remote_end])
        trap_line = next(
            line for line in remote_script.splitlines() if line.startswith("trap ")
        )
        caller_start = workflow.index('          retention_preview_file="$(mktemp)"\n')
        caller_end = workflow.index(
            "          printf '{\"schema\":1,\"kind\":\"collection_status\"",
            caller_start,
        )
        caller = textwrap.dedent(workflow[caller_start:caller_end])
        summary_tool = TOOLS_DIR / "platform_storage_evidence_summary.py"
        unhealthy_report = {
            "schema": 1,
            "ok": False,
            "mode": "dry-run",
            "disk_after": {"free_bytes": 1024, "used_percent": 99.5},
            "limits": {
                "minimum_free_bytes": 5 * 1024**3,
                "maximum_used_percent": 90,
            },
            "private": "must-not-appear-in-evidence",
        }

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "platform"
            releases = runtime / "releases"
            active_release = releases / "release-current"
            previous_release = releases / "release-previous"
            active_tools = active_release / "tools"
            active_tools.mkdir(parents=True)
            (previous_release / "tools").mkdir(parents=True)
            runtime.mkdir(exist_ok=True)
            releases.mkdir(exist_ok=True)
            (runtime / "current").symlink_to(active_release, target_is_directory=True)
            (runtime / "previous").symlink_to(previous_release, target_is_directory=True)
            producer = active_tools / "platform_storage_maintenance.py"
            release_helper = active_tools / "platform_release_retention.py"
            liveqa_helper = active_tools / "platform_live_qa_guard.py"
            maintenance_validator = active_tools / "platform_maintenance_qa_evidence.py"
            source_unit = active_release / "deploy/systemd/deadlock-maintenance.service"
            source_unit.parent.mkdir(parents=True)
            source_unit_bytes = (
                PLATFORM_ROOT / "deploy/systemd/deadlock-maintenance.service"
            ).read_bytes()
            source_unit.write_bytes(source_unit_bytes)
            installed_unit_fixture = root / "installed-deadlock-maintenance.service"
            installed_unit_fixture.write_bytes(source_unit_bytes)
            systemctl_bin = root / "bin"
            systemctl_bin.mkdir()
            expected_argv = platform_maintenance_qa_evidence.EXPECTED_MAINTENANCE_ARGV
            exec_start = (
                "{ path=" + expected_argv[0]
                + " ; argv[]=" + " ".join(expected_argv)
                + " ; ignore_errors=no ; start_time= ; stop_time= ; pid=0"
                + " ; code=(null) ; status=0/0 }"
            )
            loaded_properties = (
                "FragmentPath=/etc/systemd/system/deadlock-maintenance.service\n"
                "DropInPaths=\nNeedDaemonReload=no\nActiveState=inactive\n"
                "SubState=dead\nMainPID=0\n"
                f"ExecStart={exec_start}\n"
                "CPUQuotaPerSecUSec=500ms\nMemoryMax=536870912\n"
                "TimeoutStartUSec=30min\n"
            )
            fake_systemctl = systemctl_bin / "systemctl"
            fake_systemctl.write_text(
                "#!/usr/bin/env python3\n"
                "import os, sys\n"
                f"value = {loaded_properties!r}\n"
                "if os.environ.get('TEST_UNIT_VARIANT') == 'loaded-mismatch':\n"
                "    value = value.replace('gha-38000614899-1-7e5769ba3f85', 'gha-00000000000-1-000000000000')\n"
                "print(value, end='')\n",
                encoding="utf-8",
            )
            fake_systemctl.chmod(0o755)
            cache_candidate = root / "private-cache-candidate"
            cache_candidate.mkdir()
            (cache_candidate / "payload.bin").write_bytes(b"safe test fixture")
            cache_metadata = cache_candidate.lstat()
            cache_fingerprint = (
                cache_metadata.st_dev,
                cache_metadata.st_ino,
                cache_metadata.st_size,
                cache_metadata.st_mtime_ns,
                cache_metadata.st_ctime_ns,
            )

            release_module = textwrap.dedent(
                """
                import datetime
                from pathlib import Path
                from types import SimpleNamespace

                def build_retention_plan(app_dir, *, keep, min_age_days):
                    assert Path(app_dir).name == 'platform'
                    assert keep == 2 and min_age_days == 0
                    candidate = SimpleNamespace(
                        path=Path('/private/release-candidate'),
                        modified_at=datetime.datetime(
                            2026, 10, 17, tzinfo=datetime.timezone.utc
                        ),
                        size_bytes=23,
                        device=11,
                        inode=22,
                    )
                    protected = [
                        SimpleNamespace(path=Path('release-current')),
                        SimpleNamespace(path=Path('release-previous')),
                    ]
                    return SimpleNamespace(
                        candidates=[candidate], protected=protected,
                        retained=protected, reclaimable_bytes=23,
                    )
                """
            )
            liveqa_module = textwrap.dedent(
                f"""
                from pathlib import Path
                from types import SimpleNamespace

                MAX_ZIP_MEMBER_BYTES = 1048576
                MAX_ZIP_UNCOMPRESSED_BYTES = 1048576

                def _walk_nofollow(root):
                    return [root / 'payload.bin']

                def prune_runtime_cache(*, apply, keep, app_dir):
                    assert Path(app_dir).name == 'platform'
                    assert apply is False and keep == 1
                    candidate = SimpleNamespace(
                        path=Path({str(cache_candidate)!r}),
                        commit='a' * 40,
                        fingerprint={cache_fingerprint!r},
                    )
                    return SimpleNamespace(
                        protected=[object()], retained=[], candidates=[candidate],
                        tombstones=[],
                    )
                """
            )
            maintenance_validator.write_text(
                textwrap.dedent(
                    f"""
                    import importlib.util
                    import subprocess
                    import sys
                    from pathlib import Path

                    sys.path.insert(0, {str(TOOLS_DIR)!r})
                    module_path = Path({str(TOOLS_DIR / 'platform_maintenance_qa_evidence.py')!r})
                    spec = importlib.util.spec_from_file_location("maintenance_evidence", module_path)
                    evidence = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(evidence)
                    _, source_path, installed_path = sys.argv[1:]
                    properties = sys.stdin.read(evidence.MAX_UNIT_BYTES + 1)
                    if len(properties.encode("utf-8")) > evidence.MAX_UNIT_BYTES:
                        raise SystemExit(1)
                    source_bytes = Path(source_path).read_bytes()
                    installed_bytes = Path({str(installed_unit_fixture)!r}).read_bytes()
                    evidence._validate_maintenance_unit_bytes(
                        source_bytes, installed_bytes, installed_path, properties
                    )
                    argv = list(evidence.maintenance_preview_argv())
                    if ("--apply" in argv or "--json" not in argv
                        or "--protected-release" not in argv
                        or "--protected-backup-manifest" in argv
                        or argv[argv.index("--backup-keep") + 1] != "1"):
                        raise SystemExit(1)
                    argv[0] = sys.executable
                    argv[1] = {str(producer)!r}
                    completed = subprocess.run(argv, capture_output=True, check=False)
                    sys.stdout.buffer.write(completed.stdout)
                    raise SystemExit(completed.returncode)
                    """
                ),
                encoding="utf-8",
            )
            maintenance_validator.chmod(0o600)

            def run_caller(
                output: str,
                *,
                release_source: str = release_module,
                liveqa_source: str = liveqa_module,
                unit_variant: str = "valid",
                source_mismatch: bool = False,
            ) -> subprocess.CompletedProcess[str]:
                installed_bytes = source_unit_bytes
                if source_mismatch:
                    installed_bytes = source_unit_bytes.replace(b"CPUQuota=50%", b"CPUQuota=51%")
                installed_unit_fixture.write_bytes(installed_bytes)
                producer.write_text(
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    "Path(os.environ['TEST_ARGV_CAPTURE']).write_text(json.dumps(sys.argv[1:]))\n"
                    f"print({output!r})\n"
                    "sys.exit(1)\n",
                    encoding="utf-8",
                )
                release_helper.write_text(release_source, encoding="utf-8")
                liveqa_helper.write_text(liveqa_source, encoding="utf-8")
                release_helper.chmod(0o600)
                liveqa_helper.chmod(0o600)
                prefix = "\n".join(
                    (
                        "set -Eeuo pipefail",
                        "CURRENT_STAGE=identity",
                        trap_line,
                        f"python_bin={shlex.quote(sys.executable)}",
                        f"runtime={shlex.quote(str(runtime))}",
                        f"current={shlex.quote(str(runtime / 'current'))}",
                        "current_id=release-current",
                        "previous_id=release-previous",
                        f"summary_tool={shlex.quote(str(summary_tool))}",
                        "",
                    )
                )
                return subprocess.run(
                    ["bash", "-c", prefix + caller],
                    text=True,
                    capture_output=True,
                    check=False,
                    env={
                        **os.environ,
                        "PATH": f"{systemctl_bin}:{os.environ['PATH']}",
                        "TEST_UNIT_VARIANT": unit_variant,
                        "TEST_ARGV_CAPTURE": str(root / "maintenance-argv.json"),
                    },
                )

            pointer_snapshot = (
                os.readlink(runtime / "current"),
                os.readlink(runtime / "previous"),
            )
            cache_snapshot = (
                cache_candidate.stat().st_ino,
                cache_candidate.stat().st_mtime_ns,
                (cache_candidate / "payload.bin").stat().st_ino,
                (cache_candidate / "payload.bin").stat().st_size,
            )
            unhealthy = run_caller(json.dumps(unhealthy_report))
            self.assertEqual(unhealthy.returncode, 1, unhealthy.stderr)
            preview_argv = json.loads((root / "maintenance-argv.json").read_text())
            self.assertIn("--json", preview_argv)
            self.assertNotIn("--apply", preview_argv)
            self.assertNotIn("--protected-backup-manifest", preview_argv)
            self.assertNotIn("/opt/oldsparky/platform/shared/backup-retention/protected-dump-files.json", preview_argv)
            self.assertIn("--backup-keep", preview_argv)
            self.assertEqual(preview_argv[preview_argv.index("--backup-keep") + 1], "1")
            self.assertEqual(
                [preview_argv[index + 1] for index, value in enumerate(preview_argv[:-1]) if value == "--protected-release"],
                [
                    "gha-38000614899-1-7e5769ba3f85",
                    "gha-37760797674-1-80e457e57081",
                    "gha-38182702358-1-f1154c7dba4f",
                ],
            )
            self.assertEqual(
                pointer_snapshot,
                (
                    os.readlink(runtime / "current"),
                    os.readlink(runtime / "previous"),
                ),
            )
            self.assertEqual(
                cache_snapshot,
                (
                    cache_candidate.stat().st_ino,
                    cache_candidate.stat().st_mtime_ns,
                    (cache_candidate / "payload.bin").stat().st_ino,
                    (cache_candidate / "payload.bin").stat().st_size,
                ),
            )
            records = [json.loads(line) for line in unhealthy.stdout.splitlines()]
            summary = next(
                item for item in records if item.get("kind") == "storage_retention"
            )
            result = next(
                item
                for item in records
                if item.get("kind") == "storage_retention_result"
            )
            failure = next(
                item for item in records if item.get("kind") == "collection_failure"
            )
            self.assertEqual(summary["status"], "ok")
            self.assertFalse(summary["ok"])
            self.assertEqual(summary["mode"], "dry-run")
            self.assertEqual(result["status"], "unhealthy")
            self.assertEqual(result["error_class"], "disk_threshold")
            self.assertEqual(failure["stage"], "retention_threshold")
            argv_capture = root / "maintenance-argv.json"
            argv_capture.unlink(missing_ok=True)
            loaded_mismatch = run_caller(
                json.dumps(unhealthy_report), unit_variant="loaded-mismatch"
            )
            self.assertNotEqual(loaded_mismatch.returncode, 0)
            self.assertFalse(argv_capture.exists())
            source_mismatch = run_caller(
                json.dumps(unhealthy_report), source_mismatch=True
            )
            self.assertNotEqual(source_mismatch.returncode, 0)
            self.assertFalse(argv_capture.exists())
            installed_unit_fixture.write_bytes(source_unit_bytes)
            self.assertEqual(failure["exit_code"], 1)
            self.assertNotIn("must-not-appear-in-evidence", unhealthy.stdout)
            previews = {
                item["kind"]: item
                for item in records
                if item.get("kind")
                in {"release_retention_preview", "liveqa_cache_preview"}
            }
            self.assertEqual(
                set(previews),
                {"release_retention_preview", "liveqa_cache_preview"},
                unhealthy.stdout,
            )
            release_preview_record = previews["release_retention_preview"]
            self.assertEqual(
                set(release_preview_record),
                {
                    "schema", "kind", "status", "error_class", "keep",
                    "min_age_days", "current_release_id", "previous_release_id",
                    "protected_release_ids", "retained_count", "candidate_count",
                    "reclaimable_bytes", "truncated", "candidates",
                },
            )
            self.assertEqual(release_preview_record["status"], "complete")
            self.assertEqual(release_preview_record["keep"], 2)
            self.assertEqual(release_preview_record["min_age_days"], 0)
            self.assertEqual(
                release_preview_record["current_release_id"], "release-current"
            )
            self.assertEqual(
                release_preview_record["previous_release_id"], "release-previous"
            )
            self.assertEqual(release_preview_record["candidate_count"], 1)
            self.assertEqual(release_preview_record["reclaimable_bytes"], 23)
            self.assertEqual(
                release_preview_record["candidates"],
                [
                    {
                        "release_id": "release-candidate",
                        "modified_at_utc": "2026-10-17T00:00:00Z",
                        "size_bytes": 23,
                        "device": 11,
                        "inode": 22,
                    }
                ],
            )
            liveqa_preview_record = previews["liveqa_cache_preview"]
            self.assertEqual(
                set(liveqa_preview_record),
                {
                    "schema", "kind", "status", "error_class", "keep",
                    "protected_count", "retained_count", "candidate_count",
                    "tombstone_count", "candidate_logical_bytes",
                    "tombstone_logical_bytes", "truncated", "candidates",
                    "tombstones",
                },
            )
            self.assertEqual(liveqa_preview_record["status"], "complete", liveqa_preview_record)
            self.assertEqual(liveqa_preview_record["keep"], 1)
            self.assertEqual(liveqa_preview_record["protected_count"], 1)
            self.assertEqual(liveqa_preview_record["candidate_count"], 1)
            self.assertEqual(
                liveqa_preview_record["candidate_logical_bytes"],
                len(b"safe test fixture"),
            )
            self.assertEqual(
                liveqa_preview_record["candidates"][0]["cache_id"],
                cache_candidate.name,
            )
            self.assertEqual(liveqa_preview_record["candidates"][0]["commit"], "a" * 40)
            self.assertNotIn(str(root), unhealthy.stdout)
            self.assertNotIn(str(cache_candidate), unhealthy.stdout)
            self.assertNotIn("/private/release-candidate", unhealthy.stdout)

            bounded_release_source = release_module.replace(
                "candidates=[candidate], protected=protected,",
                "candidates=[candidate] * 33, protected=protected,",
            )
            bounded_liveqa_source = liveqa_module.replace(
                "protected=[object()], retained=[], candidates=[candidate],",
                "protected=[object()], retained=[], candidates=[candidate] * 33,",
            )
            bounded = run_caller(
                json.dumps(unhealthy_report),
                release_source=bounded_release_source,
                liveqa_source=bounded_liveqa_source,
            )
            bounded_records = [
                json.loads(line) for line in bounded.stdout.splitlines()
            ]
            bounded_release = next(
                item for item in bounded_records
                if item.get("kind") == "release_retention_preview"
            )
            bounded_liveqa = next(
                item for item in bounded_records
                if item.get("kind") == "liveqa_cache_preview"
            )
            self.assertEqual(bounded_release["status"], "incomplete")
            self.assertTrue(bounded_release["truncated"])
            self.assertEqual(bounded_release["candidate_count"], 33)
            self.assertEqual(len(bounded_release["candidates"]), 32)
            self.assertEqual(bounded_liveqa["status"], "incomplete")
            self.assertTrue(bounded_liveqa["truncated"])
            self.assertEqual(bounded_liveqa["candidate_count"], 33)
            self.assertEqual(len(bounded_liveqa["candidates"]), 32)

            sentinel = "private-helper-error-must-stay-private"
            failing_release = release_module.replace(
                "def build_retention_plan(app_dir, *, keep, min_age_days):",
                "def build_retention_plan(app_dir, *, keep, min_age_days):\n    raise RuntimeError(" + repr(sentinel) + ")",
            )
            release_failure = run_caller(
                json.dumps(unhealthy_report), release_source=failing_release
            )
            release_failure_records = [
                json.loads(line) for line in release_failure.stdout.splitlines()
            ]
            release_failed_preview = next(
                item for item in release_failure_records
                if item.get("kind") == "release_retention_preview"
            )
            liveqa_success_preview = next(
                item for item in release_failure_records
                if item.get("kind") == "liveqa_cache_preview"
            )
            self.assertEqual(release_failed_preview["status"], "unavailable")
            self.assertEqual(release_failed_preview["error_class"], "guard_refusal")
            self.assertEqual(liveqa_success_preview["status"], "complete")
            self.assertNotIn(sentinel, release_failure.stdout)

            sentinel = "private-liveqa-error-must-stay-private"
            failing_liveqa = liveqa_module.replace(
                "def prune_runtime_cache(*, apply, keep, app_dir):",
                "def prune_runtime_cache(*, apply, keep, app_dir):\n    raise RuntimeError(" + repr(sentinel) + ")",
            )
            liveqa_failure = run_caller(
                json.dumps(unhealthy_report), liveqa_source=failing_liveqa
            )
            liveqa_failure_records = [
                json.loads(line) for line in liveqa_failure.stdout.splitlines()
            ]
            release_success_preview = next(
                item for item in liveqa_failure_records
                if item.get("kind") == "release_retention_preview"
            )
            liveqa_failed_preview = next(
                item for item in liveqa_failure_records
                if item.get("kind") == "liveqa_cache_preview"
            )
            self.assertEqual(release_success_preview["status"], "complete")
            self.assertEqual(liveqa_failed_preview["status"], "unavailable")
            self.assertEqual(liveqa_failed_preview["error_class"], "guard_refusal")
            self.assertNotIn(sentinel, liveqa_failure.stdout)

            malformed = run_caller("not-json")
            self.assertNotEqual(malformed.returncode, 0, malformed.stderr)
            malformed_records = [
                json.loads(line) for line in malformed.stdout.splitlines()
            ]
            malformed_failure = next(
                item
                for item in malformed_records
                if item.get("kind") == "collection_failure"
            )
            self.assertEqual(malformed_failure["status"], "failed")
            self.assertEqual(malformed_failure["stage"], "retention_summary")
            self.assertNotIn(
                "storage_retention_result",
                {item.get("kind") for item in malformed_records},
            )

    def test_storage_diagnostic_remote_exit_is_preserved_after_upload(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        step_start = workflow.index(
            "      - name: Preserve remote collection failure status\n"
        )
        run_marker = "        run: |\n"
        run_start = workflow.index(run_marker, step_start) + len(run_marker)
        next_step = workflow.find("\n      - name: ", run_start)
        if next_step < 0:
            next_step = len(workflow)
        script = textwrap.dedent(workflow[run_start:next_step])

        for remote_exit_code in (1, 23, 255):
            with self.subTest(remote_exit_code=remote_exit_code):
                completed = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", script],
                    env={**os.environ, "REMOTE_EXIT_CODE": str(remote_exit_code)},
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(completed.returncode, remote_exit_code)
                self.assertIn("after evidence upload", completed.stderr)

        invalid = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            env={**os.environ, "REMOTE_EXIT_CODE": "0"},
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(invalid.returncode, 2)

    def test_storage_maintenance_expected_service_exit_reaches_report_binding(self) -> None:
        # This fixture must exercise the real canonical-path unit validator.
        # Never touch /etc on a local or non-Linux runner, even when running as
        # root: the known privileged GitHub-hosted job is the only authorized
        # environment for this exact-path contract test.
        self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
        self.assertEqual(os.environ.get("RUNNER_OS"), "Linux")
        self.assertEqual(os.environ.get("RUNNER_ENVIRONMENT"), "github-hosted")

        workflow = (
            WORKFLOW_DIR / "platform-production-storage-maintenance.yml"
        ).read_text(encoding="utf-8")
        remote_start = workflow.index(
            "          set -Eeuo pipefail\n          CURRENT_STAGE=identity\n"
        )
        remote_end = workflow.index("\n          REMOTE\n", remote_start)
        remote_script = textwrap.dedent(workflow[remote_start:remote_end])
        trap_line = next(
            line for line in remote_script.splitlines() if line.startswith("trap ")
        )
        helper_start = workflow.index("          fail() {\n", remote_start)
        helper_end = workflow.index(
            '\n          test "$(id -u)"', helper_start
        )
        failure_helpers = textwrap.dedent(workflow[helper_start:helper_end])
        service_start = workflow.index(
            "          CURRENT_STAGE=service_invocation\n", remote_start
        )
        service_end = workflow.index(
            "\n          CURRENT_STAGE=postchecks\n", service_start
        )
        service_caller = textwrap.dedent(workflow[service_start:service_end])
        snapshot_start = service_caller.find("snapshot-protected-backup-manifest")
        self.assertGreaterEqual(snapshot_start, 0)
        self.assertLess(
            snapshot_start,
            service_caller.index("systemctl start deadlock-maintenance.service"),
        )
        snapshot_block_start = service_caller.rfind(
            "if ! protected_manifest_before_digest=", 0, snapshot_start
        )
        snapshot_block_end = service_caller.index("service_state_before=", snapshot_start)
        self.assertGreaterEqual(snapshot_block_start, 0)
        service_caller = (
            service_caller[:snapshot_block_start]
            + "protected_manifest_before_digest="
            + shlex.quote("a" * 64)
            + "\n"
            + service_caller[snapshot_block_end:]
        )
        report_failure_start = workflow.index(
            "          if (( report_binding_status != 0 )); then", service_end
        )
        report_failure_end = workflow.index(
            '\n          [[ "$report_name" =~', report_failure_start
        )
        report_failure = textwrap.dedent(
            workflow[report_failure_start:report_failure_end]
        )
        summary_tool = TOOLS_DIR / "platform_storage_evidence_summary.py"
        source_unit = SYSTEMD_DIR / "deadlock-maintenance.service"
        unit_bytes = source_unit.read_bytes()
        installed_unit_name = "deadlock-maintenance.service"
        created_unit_identity: tuple[int, int, int, int, int] | None = None
        created_unit_opened = False
        systemd_fd: int | None = None
        directory_fds: list[int] = []
        cleanup_error: str | None = None

        def directory_is_trusted(fd: int) -> bool:
            info = os.fstat(fd)
            return (
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == 0
                and stat.S_IMODE(info.st_mode) & 0o022 == 0
            )

        def read_unit_fd(fd: int) -> bytes:
            chunks: list[bytes] = []
            total = 0
            while total <= 16 * 1024:
                chunk = os.read(fd, min(4096, 16 * 1024 + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > 16 * 1024:
                raise AssertionError("canonical unit file exceeds fixture bound")
            return b"".join(chunks)

        def file_is_exact(fd: int, expected: bytes) -> tuple[int, int, int, int, int]:
            before = os.fstat(fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != 0
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != 0o644
                or before.st_size != len(expected)
            ):
                raise AssertionError("canonical unit file metadata is unsafe")
            os.lseek(fd, 0, os.SEEK_SET)
            actual = read_unit_fd(fd)
            after = os.fstat(fd)
            identity = (
                before.st_dev,
                before.st_ino,
                before.st_uid,
                stat.S_IMODE(before.st_mode),
                before.st_nlink,
            )
            after_identity = (
                after.st_dev,
                after.st_ino,
                after.st_uid,
                stat.S_IMODE(after.st_mode),
                after.st_nlink,
            )
            if actual != expected or identity != after_identity:
                raise AssertionError("canonical unit file differs or changed")
            return identity

        root_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
        try:
            root_fd = os.open("/", root_flags)
            directory_fds.append(root_fd)
            etc_fd = os.open("etc", root_flags, dir_fd=root_fd)
            directory_fds.append(etc_fd)
            if not directory_is_trusted(etc_fd):
                self.fail("/etc is not a trusted root-owned directory")
            systemd_parent_fd = os.open("systemd", root_flags, dir_fd=etc_fd)
            directory_fds.append(systemd_parent_fd)
            if not directory_is_trusted(systemd_parent_fd):
                self.fail("/etc/systemd is not a trusted root-owned directory")
            systemd_fd = os.open("system", root_flags, dir_fd=systemd_parent_fd)
            directory_fds.append(systemd_fd)
            if not directory_is_trusted(systemd_fd):
                self.fail("/etc/systemd/system is not a trusted root-owned directory")

            file_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
            try:
                existing_fd = os.open(
                    installed_unit_name, file_flags, dir_fd=systemd_fd
                )
            except FileNotFoundError:
                create_flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_CLOEXEC
                    | os.O_NOFOLLOW
                )
                created_fd = os.open(
                    installed_unit_name,
                    create_flags,
                    0o644,
                    dir_fd=systemd_fd,
                )
                created_unit_opened = True
                try:
                    created_info = os.fstat(created_fd)
                    created_unit_identity = (
                        created_info.st_dev,
                        created_info.st_ino,
                        created_info.st_uid,
                        stat.S_IMODE(created_info.st_mode),
                        created_info.st_nlink,
                    )
                    os.fchmod(created_fd, 0o644)
                    chmod_info = os.fstat(created_fd)
                    chmod_identity = (
                        chmod_info.st_dev,
                        chmod_info.st_ino,
                        chmod_info.st_uid,
                        stat.S_IMODE(chmod_info.st_mode),
                        chmod_info.st_nlink,
                    )
                    if (
                        chmod_identity[:3] != created_unit_identity[:3]
                        or chmod_identity[4] != created_unit_identity[4]
                        or chmod_identity[3] != 0o644
                    ):
                        raise AssertionError("canonical unit identity changed on chmod")
                    created_unit_identity = chmod_identity
                    view = memoryview(unit_bytes)
                    while view:
                        written = os.write(created_fd, view)
                        if written <= 0:
                            raise OSError("short write creating canonical unit")
                        view = view[written:]
                    os.fsync(created_fd)
                finally:
                    os.close(created_fd)
                verify_fd = os.open(
                    installed_unit_name,
                    file_flags,
                    dir_fd=systemd_fd,
                )
                try:
                    if file_is_exact(verify_fd, unit_bytes) != created_unit_identity:
                        raise AssertionError("created canonical unit identity changed")
                finally:
                    os.close(verify_fd)
                os.fsync(systemd_fd)
            else:
                try:
                    file_is_exact(existing_fd, unit_bytes)
                finally:
                    os.close(existing_fd)

            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                runtime = root / "platform"
                current_release = runtime / "releases" / "current-fixture"
                previous_release = runtime / "releases" / "previous-fixture"
                current_release_tools = current_release / "tools"
                current_release_systemd = current_release / "deploy" / "systemd"
                current_release_tools.mkdir(parents=True)
                current_release_systemd.mkdir(parents=True)
                previous_release.mkdir(parents=True)
                fixture_active_sha = "0123456789abcdef0123456789abcdef01234567"
                (current_release / "RELEASE.json").write_text(
                    json.dumps({"source_git_commit": fixture_active_sha}),
                    encoding="utf-8",
                )
                shared = runtime / "shared"
                report_dir = shared / "maintenance"
                report_dir.mkdir(parents=True)
                current_link = runtime / "current"
                current_link.symlink_to(current_release)
                (runtime / "previous").symlink_to(previous_release)
                shutil.copyfile(
                    source_unit,
                    current_release_systemd / "deadlock-maintenance.service",
                )
                shutil.copyfile(
                    TOOLS_DIR / "platform_maintenance_qa_evidence.py",
                    current_release_tools / "platform_maintenance_qa_evidence.py",
                )
                shutil.copyfile(
                    TOOLS_DIR / "platform_workflow_provenance.py",
                    current_release_tools / "platform_workflow_provenance.py",
                )
                # The isolated installed validator imports this full sibling
                # closure; repository `sys.path` is deliberately unavailable.
                for helper_name in (
                    "platform_backup_restore_drill.py",
                    "platform_backup_failure_receipt.py",
                    "platform_disk_policy.py",
                    "platform_live_qa_machine_lock.py",
                    "platform_release_retention.py",
                    "platform_storage_maintenance.py",
                ):
                    shutil.copyfile(
                        TOOLS_DIR / helper_name,
                        current_release_tools / helper_name,
                    )
                installed_summary_tool = current_release_tools / summary_tool.name
                shutil.copyfile(summary_tool, installed_summary_tool)

                mock_bin = root / "bin"
                mock_bin.mkdir()
                calls = root / "invocation-count"
                started = root / "service-started"
                date_calls = root / "date-count"
                journal_json = root / "journal-records.jsonl"
                systemctl = mock_bin / "systemctl"
                journalctl = mock_bin / "journalctl"
                fake_date = mock_bin / "date"
                expected_maintenance_argv = (
                    platform_maintenance_qa_evidence.EXPECTED_MAINTENANCE_ARGV
                )
                mocked_exec_start = (
                    f"ExecStart={{ path={expected_maintenance_argv[0]} ; "
                    f"argv[]={' '.join(expected_maintenance_argv)} ; "
                    "ignore_errors=no ; start_time= ; stop_time= ; pid=0 ; "
                    "code=(null) ; status=0/0 }"
                )
                unit_properties = "\n".join(
                    (
                        "FragmentPath=/etc/systemd/system/deadlock-maintenance.service",
                        "DropInPaths=",
                        "NeedDaemonReload=no",
                        "ActiveState=inactive",
                        "SubState=dead",
                        "MainPID=0",
                        mocked_exec_start,
                        "CPUQuotaPerSecUSec=500ms",
                        "MemoryMax=536870912",
                        "TimeoutStartUSec=30min",
                    )
                )
                systemctl.write_text(
                    "#!/usr/bin/python3\n"
                    "import os, pathlib, sys\n"
                    "args = sys.argv[1:]\n"
                    "prop = next((item.split('=', 1)[1] for item in args if item.startswith('--property=')), '')\n"
                    "if args[:1] == ['start']:\n"
                    f"    pathlib.Path({str(started)!r}).write_text('called')\n"
                    "    raise SystemExit(int(os.environ.get('FAKE_START_STATUS', '1')))\n"
                    "if prop == 'FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,SubState,MainPID,ExecStart,CPUQuotaPerSecUSec,MemoryMax,TimeoutStartUSec':\n"
                    f"    print({unit_properties!r})\n"
                    "elif prop == 'ActiveState':\n"
                    "    print('inactive')\n"
                    "elif prop == 'InvocationID':\n"
                    f"    counter = pathlib.Path({str(calls)!r})\n"
                    "    value = int(counter.read_text()) if counter.exists() else 0\n"
                    "    counter.write_text(str(value + 1))\n"
                    "    print(os.environ.get('FAKE_PREVIOUS_INVOCATION_ID', '1' * 32))\n"
                    "elif prop == 'ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,NRestarts,MemoryCurrent,MemoryPeak,MemoryMax,TasksCurrent,TasksMax,CPUUsageNSec':\n"
                    "    print(os.environ['FAKE_SERVICE_PROPERTIES'])\n"
                    "else:\n"
                    "    raise SystemExit(2)\n",
                    encoding="utf-8",
                )
                systemctl.chmod(0o755)
                journalctl.write_text(
                    "#!/usr/bin/python3\n"
                    "import os, pathlib, sys\n"
                    "sys.stdout.buffer.write(\n"
                    "    pathlib.Path(os.environ['FAKE_JOURNAL_RECORDS']).read_bytes()\n"
                    ")\n",
                    encoding="utf-8",
                )
                journalctl.chmod(0o755)
                fake_date.write_text(
                    "#!/usr/bin/python3\n"
                    "import pathlib, sys\n"
                    f"counter = pathlib.Path({str(date_calls)!r})\n"
                    "value = int(counter.read_text()) if counter.exists() else 0\n"
                    "counter.write_text(str(value + 1))\n"
                    "print(\n"
                    "    '2026-10-19T10:00:00.000000000Z' if value == 0\n"
                    "    else '2026-10-19T10:00:10.000000000Z'\n"
                    ")\n",
                    encoding="utf-8",
                )
                fake_date.chmod(0o755)
                service_caller = service_caller.replace(
                    '"/usr/bin/journalctl"', repr(str(journalctl))
                )
                current_before = str(current_release)
                previous_before = str(previous_release)
                prefix = "\n".join(
                    (
                        "set -Eeuo pipefail",
                        "CURRENT_STAGE=identity",
                        trap_line,
                        failure_helpers,
                        f"runtime={shlex.quote(str(runtime))}",
                        f"current={shlex.quote(str(current_link))}",
                        f"shared={shlex.quote(str(shared))}",
                        f"report_dir={shlex.quote(str(report_dir))}",
                        f"current_before={shlex.quote(current_before)}",
                        f"previous_before={shlex.quote(previous_before)}",
                        "current_id=current-fixture",
                        "previous_id=previous-fixture",
                        f"active_sha={fixture_active_sha}",
                        f"summary_tool={shlex.quote(str(installed_summary_tool))}",
                        "service_status=0",
                        "",
                    )
                )
                trailer = (
                    "\nCURRENT_STAGE=report_binding\n"
                    "report_binding_status=2\n"
                    f"{report_failure}\n"
                )
                from datetime import datetime

                invocation_start = datetime.fromisoformat(
                    "2026-10-19T10:00:00+00:00"
                )
                invocation_epoch_us = int(invocation_start.timestamp() * 1_000_000)
                failed_invocation_id = "2" * 32
                failed_rows = (
                    {
                        "__REALTIME_TIMESTAMP": str(invocation_epoch_us + 1_000_000),
                        "UNIT": "deadlock-maintenance.service",
                        "JOB_TYPE": "start",
                        "MESSAGE_ID": "7d4958e842da4a758f6c1cdc7b36dcc5",
                        "INVOCATION_ID": failed_invocation_id,
                    },
                    {
                        "__REALTIME_TIMESTAMP": str(invocation_epoch_us + 5_000_000),
                        "UNIT": "deadlock-maintenance.service",
                        "JOB_TYPE": "start",
                        "MESSAGE_ID": "be02cf6855d2428ba40df7e9d022f03d",
                        "JOB_RESULT": "failed",
                        "INVOCATION_ID": failed_invocation_id,
                    },
                )
                journal_json.write_text(
                    "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in failed_rows),
                    encoding="ascii",
                )
                completed = subprocess.run(
                    ["bash", "-c", prefix + service_caller + trailer],
                    env={
                        **os.environ,
                        "PATH": f"{mock_bin}:/usr/bin:/bin",
                        "FAKE_START_STATUS": "1",
                        "FAKE_PREVIOUS_INVOCATION_ID": "1" * 32,
                        "FAKE_SERVICE_PROPERTIES": (
                            "ActiveState=failed\nSubState=dead\nResult=exit-code\n"
                            "ExecMainCode=exited\nExecMainStatus=1\nNRestarts=0\n"
                            "MemoryCurrent=0\nMemoryPeak=0\nMemoryMax=536870912\n"
                            "TasksCurrent=0\nTasksMax=0\nCPUUsageNSec=0"
                        ),
                        "FAKE_JOURNAL_RECORDS": str(journal_json),
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )

                self.assertEqual(completed.returncode, 1, completed.stderr)

                self.assertTrue(started.is_file())
                records = [json.loads(line) for line in completed.stdout.splitlines()]
                service_summary = next(
                    item for item in records if item.get("kind") == "service_state"
                )
                failure = next(
                    item for item in records if item.get("kind") == "collection_failure"
                )
                self.assertEqual(service_summary["service"], "maintenance")
                self.assertEqual(service_summary["status"], "ok")
                self.assertEqual(failure["stage"], "report_binding")
                self.assertEqual(failure["outcome"], "report_unavailable")
                self.assertEqual(failure["exit_code"], 1)

                invocation_start_text = "2026-10-19T10:00:00.000000000Z"
                invocation_finish_text = "2026-10-19T10:00:10.000000000Z"
                invocation_start_us = int(invocation_start.timestamp() * 1_000_000)
                parser_match = re.search(
                    r"service_invocation_after=.*?<<'PY'\n(?P<script>.*?)\nPY\n\s*\)\"; then",
                    service_caller,
                    re.DOTALL,
                )
                self.assertIsNotNone(parser_match)
                journal_parser = parser_match.group("script")

                def manager_row(
                    at_seconds: int,
                    invocation_id: str,
                    message_id: str,
                    *,
                    job_result: str | None = None,
                ) -> dict[str, str]:
                    row = {
                        "__REALTIME_TIMESTAMP": str(
                            invocation_start_us + at_seconds * 1_000_000
                        ),
                        "UNIT": "deadlock-maintenance.service",
                        "JOB_TYPE": "start",
                        "MESSAGE_ID": message_id,
                        "INVOCATION_ID": invocation_id,
                    }
                    if job_result is not None:
                        row["JOB_RESULT"] = job_result
                    return row

                def success_journal(invocation_id: str) -> list[dict[str, str]]:
                    return [
                        manager_row(
                            1,
                            invocation_id,
                            "7d4958e842da4a758f6c1cdc7b36dcc5",
                        ),
                        {
                            "__REALTIME_TIMESTAMP": str(
                                invocation_start_us + 5_000_000
                            ),
                            "_SYSTEMD_UNIT": "deadlock-maintenance.service",
                            "_SYSTEMD_INVOCATION_ID": invocation_id,
                            "MESSAGE": "[OK] Platform storage maintenance (apply)",
                        },
                        manager_row(
                            8,
                            invocation_id,
                            "39f53479d3a045ac8e11786248231fbf",
                            job_result="done",
                        ),
                    ]

                def run_journal_parser(
                    rows: list[dict[str, str]],
                    *,
                    before_id: str = "",
                    service_status: str = "0",
                ) -> subprocess.CompletedProcess[str]:
                    journal_json.write_text(
                        "".join(
                            json.dumps(row, separators=(",", ":")) + "\n"
                            for row in rows
                        ),
                        encoding="ascii",
                    )
                    return subprocess.run(
                        [
                            "/usr/bin/python3",
                            "-I",
                            "-",
                            invocation_start_text,
                            invocation_finish_text,
                            before_id,
                            service_status,
                        ],
                        input=journal_parser,
                        text=True,
                        capture_output=True,
                        env={
                            **os.environ,
                            "PATH": f"{mock_bin}:/usr/bin:/bin",
                            "FAKE_JOURNAL_RECORDS": str(journal_json),
                        },
                        check=False,
                    )

                successful_id = "a" * 32
                valid_success_rows = success_journal(successful_id)
                parsed_success = run_journal_parser(valid_success_rows)
                self.assertEqual(parsed_success.returncode, 0, parsed_success.stderr)
                self.assertEqual(parsed_success.stdout.strip(), successful_id)

                failed_id = "c" * 32
                valid_failed_rows = [
                    manager_row(
                        1,
                        failed_id,
                        "7d4958e842da4a758f6c1cdc7b36dcc5",
                    ),
                    manager_row(
                        8,
                        failed_id,
                        "be02cf6855d2428ba40df7e9d022f03d",
                        job_result="failed",
                    ),
                ]
                parsed_failed = run_journal_parser(
                    valid_failed_rows, before_id="b" * 32, service_status="1"
                )
                self.assertEqual(parsed_failed.returncode, 0, parsed_failed.stderr)
                self.assertEqual(parsed_failed.stdout.strip(), failed_id)

                rejected_journals: dict[str, list[dict[str, str]]] = {
                    "missing_rows": [],
                    "missing_success_job": valid_success_rows[:-1],
                    "malformed_id": [
                        {**row, "INVOCATION_ID": "not-an-invocation"}
                        if row.get("UNIT") == "deadlock-maintenance.service"
                        else row
                        for row in valid_success_rows
                    ],
                    "ambiguous_ids": valid_success_rows
                    + [
                        manager_row(
                            6,
                            "d" * 32,
                            "7d4958e842da4a758f6c1cdc7b36dcc5",
                        )
                    ],
                    "service_id_mismatch": [
                        {
                            **row,
                            "_SYSTEMD_INVOCATION_ID": "e" * 32,
                        }
                        if row.get("_SYSTEMD_UNIT") == "deadlock-maintenance.service"
                        else row
                        for row in valid_success_rows
                    ],
                    "out_of_window": [
                        {
                            **row,
                            "__REALTIME_TIMESTAMP": str(
                                invocation_start_us + 20_000_000
                            ),
                        }
                        for row in valid_success_rows
                    ],
                    "failed_marker_on_success": valid_failed_rows,
                    "unknown_failure_result": [
                        valid_failed_rows[0],
                        {
                            **valid_failed_rows[1],
                            "JOB_RESULT": "unrecognized",
                        },
                    ],
                }
                for scenario, rows in rejected_journals.items():
                    with self.subTest(journal_scenario=scenario):
                        result = run_journal_parser(rows)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                stale = run_journal_parser(
                    success_journal("f" * 32), before_id="f" * 32
                )
                self.assertNotEqual(stale.returncode, 0)
                self.assertEqual(stale.stdout, "")
                failed_marker_on_success_status = run_journal_parser(
                    valid_failed_rows, service_status="0"
                )
                self.assertNotEqual(failed_marker_on_success_status.returncode, 0)
                self.assertEqual(failed_marker_on_success_status.stdout, "")
                success_marker_on_failure = run_journal_parser(
                    valid_success_rows, service_status="1"
                )
                self.assertNotEqual(success_marker_on_failure.returncode, 0)
                self.assertEqual(success_marker_on_failure.stdout, "")
                missing_failed_terminal = run_journal_parser(
                    valid_failed_rows[:1], service_status="1"
                )
                self.assertNotEqual(missing_failed_terminal.returncode, 0)
                self.assertEqual(missing_failed_terminal.stdout, "")

                success_properties = (
                    "ActiveState=inactive\nSubState=dead\nResult=success\n"
                    "ExecMainCode=exited\nExecMainStatus=0\nNRestarts=0\n"
                    "MemoryCurrent=0\nMemoryPeak=0\nMemoryMax=536870912\n"
                    "TasksCurrent=0\nTasksMax=0\nCPUUsageNSec=0"
                )
                date_calls.write_text("0", encoding="ascii")
                calls.write_text("0", encoding="ascii")
                journal_json.write_text(
                    "".join(
                        json.dumps(row, separators=(",", ":")) + "\n"
                        for row in valid_success_rows
                    ),
                    encoding="ascii",
                )
                success = subprocess.run(
                    [
                        "bash",
                        "-c",
                        prefix
                        + service_caller
                        + '\nprintf "CALLER_STATUS=%s INVOCATION=%s\\n" '
                        + '"$service_status" "$service_invocation_after"\n',
                    ],
                    env={
                        **os.environ,
                        "PATH": f"{mock_bin}:/usr/bin:/bin",
                        "FAKE_START_STATUS": "0",
                        "FAKE_PREVIOUS_INVOCATION_ID": "",
                        "FAKE_SERVICE_PROPERTIES": success_properties,
                        "FAKE_JOURNAL_RECORDS": str(journal_json),
                    },
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(success.returncode, 0, success.stderr)
                self.assertIn(
                    f"CALLER_STATUS=0 INVOCATION={successful_id}", success.stdout
                )
                self.assertEqual(calls.read_text(encoding="ascii"), "1")

                report_reader_start = workflow.index(
                    '          if report_name="$(/usr/bin/python3 -I - "$report_dir"'
                )
                report_reader_end = workflow.index(
                    "\n          if (( report_binding_status != 0 )); then",
                    report_reader_start,
                )
                report_binding = textwrap.dedent(
                    workflow[report_reader_start:report_reader_end]
                )
                report_payload = {
                    "mode": "apply",
                    "ok": True,
                    "started_at_utc": "2026-10-19T10:00:02Z",
                    "completed_at_utc": "2026-10-19T10:00:08Z",
                    "production_releases": {
                        "protected": ["current-fixture", "previous-fixture"]
                    },
                    "backup": {
                        "status": "completed",
                        "created": True,
                        "restore_verified": True,
                        "alembic_revision_verified": True,
                        "rotation_mode": "rotate-existing",
                        "protected_retention_proof": {"status": "pass"},
                        "removed_count": 0,
                    },
                }
                report_name = "platform-maintenance-20261019T100005Z.json"
                report_path = report_dir / report_name
                report_path.write_text(json.dumps(report_payload), encoding="ascii")
                report_path.chmod(0o600)
                report_epoch = datetime.fromisoformat(
                    "2026-10-19T10:00:05+00:00"
                ).timestamp()
                os.utime(report_path, (report_epoch, report_epoch))
                report_prefix = (
                    prefix
                    + "\ninvocation_started_at="
                    + shlex.quote(invocation_start_text)
                    + "\ninvocation_completed_at="
                    + shlex.quote(invocation_finish_text)
                    + "\nservice_invocation_before=''\n"
                    + f"service_invocation_after={successful_id}\nservice_status=0\n"
                    + "CURRENT_STAGE=report_binding\n"
                )
                report_script = (
                    report_prefix
                    + report_binding
                    + "\n"
                    + report_failure
                    + "\nprintf 'BOUND_REPORT=%s\\n' \"$report_name\"\n"
                )
                report_check = subprocess.run(
                    ["bash", "-c", report_script],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(report_check.returncode, 0, report_check.stderr)
                self.assertIn(f"BOUND_REPORT={report_name}", report_check.stdout)

                duplicate_report = report_dir / "platform-maintenance-20261019T100006Z.json"
                duplicate_report.write_text(json.dumps(report_payload), encoding="ascii")
                duplicate_report.chmod(0o600)
                os.utime(duplicate_report, (report_epoch, report_epoch))
                ambiguous_report = subprocess.run(
                    ["bash", "-c", report_script],
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(ambiguous_report.returncode, 3)
                report_failure_record = next(
                    json.loads(line)
                    for line in ambiguous_report.stdout.splitlines()
                    if line.startswith("{")
                )
                self.assertEqual(report_failure_record["stage"], "report_binding")
                self.assertEqual(report_failure_record["outcome"], "report_unavailable")
        finally:
            if created_unit_opened and created_unit_identity is None:
                cleanup_error = "created canonical unit identity could not be captured"
            if systemd_fd is not None:
                if created_unit_identity is not None:
                    try:
                        current_info = os.stat(
                            installed_unit_name,
                            dir_fd=systemd_fd,
                            follow_symlinks=False,
                        )
                        current_identity = (
                            current_info.st_dev,
                            current_info.st_ino,
                            current_info.st_uid,
                            stat.S_IMODE(current_info.st_mode),
                            current_info.st_nlink,
                        )
                        if (
                            current_identity != created_unit_identity
                            or not stat.S_ISREG(current_info.st_mode)
                        ):
                            cleanup_error = "created canonical unit identity changed"
                        else:
                            verify_fd = os.open(
                                installed_unit_name,
                                os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW,
                                dir_fd=systemd_fd,
                            )
                            try:
                                opened_info = os.fstat(verify_fd)
                                opened_identity = (
                                    opened_info.st_dev,
                                    opened_info.st_ino,
                                    opened_info.st_uid,
                                    stat.S_IMODE(opened_info.st_mode),
                                    opened_info.st_nlink,
                                )
                                if (
                                    opened_identity != created_unit_identity
                                    or not stat.S_ISREG(opened_info.st_mode)
                                ):
                                    cleanup_error = "created canonical unit no longer matches"
                            finally:
                                os.close(verify_fd)
                            if cleanup_error is None:
                                os.unlink(installed_unit_name, dir_fd=systemd_fd)
                                os.fsync(systemd_fd)
                    except OSError as exc:
                        cleanup_error = f"created canonical unit cleanup failed: {type(exc).__name__}"
            for fd in reversed(directory_fds):
                try:
                    os.close(fd)
                except OSError as exc:
                    cleanup_error = cleanup_error or f"directory descriptor close failed: {type(exc).__name__}"
            if cleanup_error is not None:
                self.fail(cleanup_error)

    @unittest.skipUnless(os.geteuid() == 0, "lock metadata fixture requires root")
    def test_storage_diagnostic_lock_probe_is_nofollow_and_nonmutating(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-production-storage-diagnostics.yml"
        ).read_text(encoding="utf-8")
        marker = (
            'lock_state="$(/usr/bin/python3 -I - "$retained_load_lock" '
            '2>/dev/null <<\'PY\'\n'
        )
        start = workflow.index(marker) + len(marker)
        end = workflow.index("\n          PY\n          )\"", start)
        probe = textwrap.dedent(workflow[start:end]).replace(
            'lock_root = Path("/run/lock")',
            'lock_root = Path(sys.argv[2])',
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_path = root / "oldsparky-retained-load-matrix.lock"
            lock_path.write_bytes(b"preserve lock bytes")
            lock_path.chmod(0o600)

            def run_probe(path: Path) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-I", "-", str(path), str(root)],
                    input=probe,
                    text=True,
                    capture_output=True,
                    check=False,
                )

            before = lock_path.stat()
            unlocked = run_probe(lock_path)
            self.assertEqual(unlocked.returncode, 0, unlocked.stderr)
            self.assertEqual(unlocked.stdout.strip(), "state=unlocked")
            self.assertEqual(lock_path.read_bytes(), b"preserve lock bytes")
            self.assertEqual((before.st_dev, before.st_ino, before.st_size),
                             (lock_path.stat().st_dev, lock_path.stat().st_ino, lock_path.stat().st_size))

            descriptor = os.open(lock_path, os.O_RDWR)
            try:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = run_probe(lock_path)
                self.assertEqual(held.returncode, 0, held.stderr)
                self.assertEqual(held.stdout.strip(), "state=held")
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

            missing = root / "missing.lock"
            absent = run_probe(missing)
            self.assertNotEqual(absent.returncode, 0)
            self.assertFalse(missing.exists())

            victim = root / "victim"
            victim.write_bytes(b"untouched")
            victim.chmod(0o600)
            symlink = root / "symlink.lock"
            symlink.symlink_to(victim)
            rejected = run_probe(symlink)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(victim.read_bytes(), b"untouched")

            replacement = root / "replacement"
            replacement.write_bytes(b"replacement bytes")
            replacement.chmod(0o600)
            swap = (
                "original_open = os.open\n"
                "def open_then_swap(path, flags):\n"
                "    descriptor = original_open(path, flags)\n"
                "    replacement = Path(sys.argv[2]) / 'replacement'\n"
                "    os.replace(replacement, path)\n"
                "    return descriptor\n"
                "os.open = open_then_swap\n"
            )
            raced_probe = probe.replace(
                "descriptor = os.open(\n", swap + "descriptor = os.open(\n", 1
            )
            raced = subprocess.run(
                [sys.executable, "-I", "-", str(lock_path), str(root)],
                input=raced_probe,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(raced.returncode, 0)
            self.assertEqual(lock_path.read_bytes(), b"replacement bytes")

            race_lock_path = root / "race.lock"
            race_lock_path.write_bytes(b"race lock bytes")
            race_lock_path.chmod(0o600)
            race_victim = root / "race-victim"
            race_victim.write_bytes(b"symlink target bytes")
            race_victim.chmod(0o600)
            symlink_swap = (
                "original_open = os.open\n"
                "def open_after_symlink_swap(path, flags):\n"
                "    archived = Path(sys.argv[2]) / 'archived-race-lock'\n"
                "    os.replace(path, archived)\n"
                "    os.symlink(Path(sys.argv[2]) / 'race-victim', path)\n"
                "    return original_open(path, flags)\n"
                "os.open = open_after_symlink_swap\n"
            )
            symlink_race_probe = probe.replace(
                "descriptor = os.open(\n",
                symlink_swap + "descriptor = os.open(\n",
                1,
            )
            symlink_race = subprocess.run(
                [sys.executable, "-I", "-", str(race_lock_path), str(root)],
                input=symlink_race_probe,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertNotEqual(symlink_race.returncode, 0)
            self.assertTrue(race_lock_path.is_symlink())
            self.assertEqual(race_victim.read_bytes(), b"symlink target bytes")

    def test_as12_proof_is_read_only_and_sha_locked(self) -> None:
        proof = (WORKFLOW_DIR / "platform-production-as12-proof.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("workflow_dispatch:", proof)
        self.assertIn("--expected-sha", proof)
        self.assertIn("platform_validate_edge_policy.py", proof)
        self.assertIn("direct_origin_", proof)
        self.assertIn("expected_dhcp_listener", proof)
        self.assertIn("systemd-network", proof)
        self.assertNotIn("platform_release_deploy.sh", proof)
        self.assertNotIn("systemctl restart", proof)
        self.assertNotIn("systemctl reload", proof)

    def test_media_migration_public_projection_drops_adversarial_report_values(self) -> None:
        private_key_marker = "".join(
            ("-----BEGIN ", "OPENSSH ", "PRIVATE ", "KEY-----")
        )
        payload = {
            "ok": False,
            "mode": "check",
            "mutated": False,
            "code": "manual_conflicts_present",
            "inventory_before": {
                "legacy_upload_references": 4,
                "packaged_asset_references": 10**40,
                "manual_conflicts": 1,
                "nested": {
                    "body": "request body email=alice@example.test",
                    "sql": "SELECT email FROM users WHERE password='secret-password'",
                },
            },
            "source_locations": {
                "r2": 1,
                "https://private.invalid/invite?token=secret-token": 1,
            },
            "source_results": [
                {
                    "ok": False,
                    "location": "198.51.100.42",
                    "code": "Authorization: Bearer secret-token",
                    "nested": [
                        "Cookie=session=secret-session",
                        "2001:db8::42",
                        "/home/root/private-report.json",
                        "ssh -i /root/.ssh/id_ed25519 operator@example.test",
                        private_key_marker,
                    ],
                }
            ],
            "operations": {
                "r2_gets": 10**40,
                "raw": "https://private.invalid/?query=secret",
            },
            "raw": {
                "command": "curl -H 'Authorization: Bearer secret-token'",
                "body": "invite=INVITE-CODE",
            },
        }

        report = platform_media_migration_diagnostics_summary.public_summary(
            payload=payload,
            producer_exit_code=2,
            stderr_bytes=10**40,
        )
        serialized = json.dumps(report, sort_keys=True, ensure_ascii=True)
        self.assertEqual(report["schema"], 1)
        self.assertEqual(report["kind"], "media_migration_diagnostics")
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["error_class"], "manual_conflict")
        self.assertEqual(report["source_class"], "unknown")
        self.assertEqual(report["inventory_before_packaged_asset_references"], 1_000_000)
        self.assertEqual(report["operation_r2_gets"], 1_000_000)
        self.assertEqual(report["stderr_bytes"], 1_000_000)
        self.assertFalse(
            any(isinstance(value, (dict, list)) for value in report.values())
        )
        for forbidden in (
            "alice@example.test",
            "Authorization: Bearer secret-token",
            "Cookie=session=secret-session",
            "198.51.100.42",
            "2001:db8::42",
            "https://private.invalid/invite?token=secret-token",
            "invite=INVITE-CODE",
            "SELECT email FROM users WHERE password='secret-password'",
            "/home/root/private-report.json",
            "/root/.ssh/id_ed25519",
            private_key_marker,
            "curl -H 'Authorization: Bearer secret-token'",
        ):
            self.assertNotIn(forbidden.lower(), serialized.lower())

    def test_media_migration_invalid_public_report_fails_closed(self) -> None:
        report = platform_media_migration_diagnostics_summary.public_summary(
            payload={"nested": ["alice@example.test"], "mutated": "false"},
            producer_exit_code="not-a-status",
        )
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["error_class"], "unexpected_exit")
        self.assertFalse(report["mutated"])
        self.assertEqual(report["producer_exit_code"], 255)
        self.assertNotIn("alice@example.test", json.dumps(report))

    def test_media_workflow_projects_and_cleans_private_report_before_public_output(self) -> None:
        workflow = (
            WORKFLOW_DIR / "platform-media-migration-diagnostics.yml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "platform_media_migration_diagnostics_summary.py", workflow
        )
        self.assertIn(
            'chmod 600 "$private_report" "$private_error" "$public_report" "$projector_error"',
            workflow,
        )
        self.assertIn("trap cleanup_media_files EXIT", workflow)
        self.assertIn(
            'rm -f -- "$private_report" "$private_error" "$projector_error"',
            workflow,
        )
        self.assertIn("MEDIA_INVENTORY", workflow)
        self.assertIn("if: ${{ always() }}", workflow)
        self.assertLess(
            workflow.index("Remove private media diagnostic capture"),
            workflow.index("Remove production SSH material"),
        )
        self.assertNotIn('"source_locations"', workflow)
        self.assertNotIn('"source_results"', workflow)
        self.assertNotIn('"operations":', workflow)
        self.assertNotIn("json.dumps(summary", workflow)
        self.assertNotIn('cat "$remote_log"', workflow)

    def test_live_mutations_share_release_lock_and_exact_sha(self) -> None:
        for name in (
            "platform-live-launch.yml",
            "platform-live-user-qa.yml",
            "platform-patch-translation-qa.yml",
        ):
            workflow = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            if name == "platform-live-launch.yml":
                workflow += "\n" + (
                    PLATFORM_ROOT / "tools/platform_live_launch_trusted.sh"
                ).read_text(encoding="utf-8")
                workflow += "\n" + (
                    PLATFORM_ROOT / "tools/platform_live_launch_supervisor.sh"
                ).read_text(encoding="utf-8")
            elif name == "platform-live-user-qa.yml":
                workflow += "\n" + (
                    PLATFORM_ROOT / "tools/platform_workflow_remote_dispatch.py"
                ).read_text(encoding="utf-8")
                workflow += "\n" + (
                    PLATFORM_ROOT / "tools/platform_live_user_qa_trusted.sh"
                ).read_text(encoding="utf-8")
                workflow += "\n" + (
                    PLATFORM_ROOT / "tools/platform_live_user_qa_dispatch.py"
                ).read_text(encoding="utf-8")
                self.assertIn(
                    "/root/.oldsparky/liveqa/platform_workflow_remote_dispatch.py",
                    workflow,
                    name,
                )
                self.assertIn('"--expected-sha",', workflow, name)
                self.assertIn('str(RELEASE_LOCK_EXEC)', workflow, name)
            self.assertIn("platform_release_lock_exec.sh", workflow, name)
            self.assertIn("--expected-sha", workflow, name)

    def test_translation_workflows_never_source_production_dotenv(self) -> None:
        for name in (
            "platform-patch-translation-qa.yml",
            "platform-production-diagnostics.yml",
        ):
            workflow = (WORKFLOW_DIR / name).read_text(encoding="utf-8")
            self.assertNotIn('. "$PLATFORM_ENV_FILE"', workflow, name)
            self.assertIn("platform_load_env_file", workflow, name)


class ForwardMigrationRevisionStateTests(unittest.TestCase):
    """Exercise the pure graph validator without Alembic or a database."""

    @staticmethod
    def migration_graph() -> dict[str, tuple[str, ...]]:
        return {
            "0052": (),
            "0053": ("0052",),
        }

    def validate(
        self,
        current_revisions: tuple[str, ...],
        revision_parents: dict[str, tuple[str, ...]] | None = None,
        *,
        allow_empty: bool = False,
    ) -> dict[str, object]:
        return platform_release_migration_guard.validate_forward_revision_state(
            current_revisions,
            self.migration_graph() if revision_parents is None else revision_parents,
            allow_empty=allow_empty,
        )

    def test_accepts_current_revision_at_old_or_candidate_head(self) -> None:
        expected = {
            ("0052",): ("0052", "0053"),
            ("0053",): ("0053", "0053"),
        }
        for current, (current_revision, head_revision) in expected.items():
            with self.subTest(current=current):
                state = self.validate(current)
                self.assertEqual(state["current_revision"], current_revision)
                self.assertEqual(state["head_revision"], head_revision)
                self.assertIs(state["allow_empty"], False)

    def test_empty_database_state_requires_explicit_allowance(self) -> None:
        with self.assertRaises(ValueError):
            self.validate(())

        state = self.validate((), allow_empty=True)
        self.assertEqual(state["current_revision"], None)
        self.assertEqual(state["head_revision"], "0053")
        self.assertIs(state["allow_empty"], True)

    def test_rejects_unknown_revision_and_multiple_database_rows(self) -> None:
        for revisions in (("9999",), ("0052", "0053")):
            with self.subTest(revisions=revisions):
                with self.assertRaises(ValueError):
                    self.validate(revisions)

    def test_rejects_graph_with_multiple_heads(self) -> None:
        graph = {
            "0052": (),
            "0053": ("0052",),
            "0099": (),
        }
        with self.assertRaises(ValueError):
            self.validate(("0052",), graph)

    def test_rejects_known_current_revision_on_divergent_branch(self) -> None:
        graph = {
            "0052": (),
            "0053": ("0052",),
            "0098": (),
        }
        with self.assertRaises(ValueError):
            self.validate(("0098",), graph)

    def test_rejects_malformed_or_cyclic_revision_graphs(self) -> None:
        malformed = {
            "0052": (),
            "0053": ("missing-parent",),
        }
        cyclic = {
            "0052": ("0053",),
            "0053": ("0052",),
        }
        for graph in (malformed, cyclic):
            with self.subTest(graph=graph):
                with self.assertRaises(ValueError):
                    self.validate(("0052",), graph)

        malformed_metadata = (
            {"": ()},
            {"0052": ("0052", "0052")},
        )
        for graph in malformed_metadata:
            with self.subTest(graph=graph):
                with self.assertRaises(ValueError):
                    self.validate(("0052",), graph)

    def test_graph_validator_has_no_database_or_filesystem_io(self) -> None:
        source = (TOOLS_DIR / "platform_release_migration_guard.py").read_text(
            encoding="utf-8"
        )
        module = ast.parse(source)
        validator = next(
            node
            for node in module.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "validate_forward_revision_state"
        )
        forbidden_imports = {"alembic", "asyncpg", "psycopg", "sqlalchemy"}
        forbidden_calls = {
            "connect",
            "cursor",
            "execute",
            "open",
            "read_text",
            "run",
            "write_text",
        }
        for node in ast.walk(validator):
            if isinstance(node, ast.Import):
                self.assertFalse(
                    any(alias.name.split(".", 1)[0] in forbidden_imports for alias in node.names)
                )
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn((node.module or "").split(".", 1)[0], forbidden_imports)
            elif isinstance(node, ast.Call):
                function = node.func
                called_name = function.id if isinstance(function, ast.Name) else (
                    function.attr if isinstance(function, ast.Attribute) else ""
                )
                self.assertNotIn(called_name, forbidden_calls)


class CandidateMigrationDatabaseGuardTests(unittest.TestCase):
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class Connection:
        def __init__(self, identity, registries, revisions=()):
            self.identity = identity
            self.registries = registries
            self.revisions = revisions
            self.queries: list[str] = []
            self.transaction_readonly: list[bool] = []
            self.closed = False

        def transaction(self, *, readonly=False):
            self.transaction_readonly.append(readonly)
            return CandidateMigrationDatabaseGuardTests.Transaction()

        async def fetchrow(self, query):
            self.queries.append(query)
            return self.identity

        async def fetch(self, query):
            self.queries.append(query)
            if "pg_catalog.pg_class" in query:
                return self.registries
            if "version_num" in query:
                return self.revisions
            raise AssertionError("migration guard issued an unexpected query")

        async def close(self):
            self.closed = True

    @staticmethod
    def identity(*, database="platformdb", schema="public", oid=17):
        return {
            "database_name": database,
            "schema_name": schema,
            "resolved_oid": oid,
        }

    @staticmethod
    def registry(*, schema="public", oid=17, kind="r"):
        return {"schema_name": schema, "oid": oid, "relkind": kind}

    def read_revisions(self, connection, *, database_url=None, allow_empty=False):
        import asyncpg

        database_url = database_url or (
            "postgresql+asyncpg://test:ignored@127.0.0.1:5432/platformdb"
        )
        with mock.patch.dict(
            os.environ, {"PLATFORM_DATABASE_URL": database_url}, clear=False
        ), mock.patch.object(
            asyncpg, "connect", new=mock.AsyncMock(return_value=connection)
        ) as connect:
            revisions = asyncio.run(
                platform_release_migration_guard._read_current_revisions(
                    allow_empty=allow_empty
                )
            )
        return revisions, connect

    def test_revision_query_is_read_only_and_bound_to_platformdb_registry(self) -> None:
        connection = self.Connection(
            self.identity(),
            [self.registry()],
            [{"version_num": "20260913_0053"}],
        )
        revisions, connect = self.read_revisions(connection)
        self.assertEqual(revisions, ("20260913_0053",))
        self.assertEqual(connection.transaction_readonly, [True])
        self.assertTrue(connection.closed)
        self.assertEqual(len(connection.queries), 3)
        self.assertIn("to_regclass('alembic_version')", connection.queries[0])
        self.assertIn("c.relkind::text AS relkind", connection.queries[1])
        self.assertIn('"public".alembic_version', connection.queries[2])
        connect.assert_awaited_once()
        self.assertEqual(connect.await_args.kwargs["timeout"], 10)
        self.assertEqual(
            connect.await_args.kwargs["server_settings"][
                "default_transaction_read_only"
            ],
            "on",
        )

    def test_wrong_url_or_connected_database_fails_before_revision_query(self) -> None:
        connection = self.Connection(
            self.identity(database="otherdb"), [self.registry()], [{"version_num": "0053"}]
        )
        with self.assertRaises(ValueError):
            self.read_revisions(connection)
        self.assertEqual(len(connection.queries), 1)
        self.assertTrue(connection.closed)

        unused = self.Connection(self.identity(), [self.registry()], [])
        with self.assertRaises(ValueError):
            self.read_revisions(
                unused,
                database_url=(
                    "postgresql+asyncpg://test:ignored@127.0.0.1:5432/otherdb"
                ),
            )
        self.assertEqual(unused.queries, [])
        self.assertFalse(unused.closed)

    def test_registry_must_resolve_uniquely_inside_allowed_schema(self) -> None:
        cases = (
            (self.identity(schema="tenant"), [self.registry()]),
            (
                self.identity(),
                [self.registry(), self.registry(schema="platform", oid=18)],
            ),
            (self.identity(oid=99), [self.registry()]),
            (self.identity(), [self.registry(kind="v")]),
            (self.identity(), [self.registry(schema="tenant")]),
        )
        for identity, registries in cases:
            with self.subTest(identity=identity, registries=registries):
                connection = self.Connection(
                    identity, registries, [{"version_num": "0053"}]
                )
                with self.assertRaises(ValueError):
                    self.read_revisions(connection)
                self.assertNotIn("version_num", " ".join(connection.queries))

    def test_missing_registry_is_empty_only_for_initial_install(self) -> None:
        connection = self.Connection(self.identity(oid=None), [])
        with self.assertRaises(ValueError):
            self.read_revisions(connection)
        self.assertNotIn("version_num", " ".join(connection.queries))

        initial = self.Connection(self.identity(oid=None), [])
        revisions, _connect = self.read_revisions(initial, allow_empty=True)
        self.assertEqual(revisions, ())
        self.assertEqual(len(initial.queries), 2)
        self.assertTrue(initial.closed)

    def test_candidate_script_directory_extracts_authenticated_graph_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            candidate = Path(temporary)
            versions = candidate / "alembic" / "versions"
            versions.mkdir(parents=True)
            (candidate / "alembic.ini").write_text(
                "[alembic]\nscript_location = %(here)s/alembic\n",
                encoding="utf-8",
            )
            (versions / "0052_base.py").write_text(
                "revision = '0052'\n"
                "down_revision = None\n"
                "branch_labels = None\n"
                "depends_on = None\n"
                "def upgrade(): pass\n"
                "def downgrade(): pass\n",
                encoding="utf-8",
            )
            (versions / "0053_retry.py").write_text(
                "revision = '0053'\n"
                "down_revision = '0052'\n"
                "branch_labels = None\n"
                "depends_on = None\n"
                "def upgrade(): pass\n"
                "def downgrade(): pass\n",
                encoding="utf-8",
            )

            graph = platform_release_migration_guard._candidate_revision_parents(
                candidate
            )

        self.assertEqual(graph, {"0053": ("0052",), "0052": ()})
        state = platform_release_migration_guard.validate_forward_revision_state(
            ("0052",), graph
        )
        self.assertEqual(state["head_revision"], "0053")


if __name__ == "__main__":
    unittest.main()
