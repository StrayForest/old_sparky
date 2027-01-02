from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import runpy
import signal
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tarfile
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast
from unittest import mock
from zoneinfo import ZoneInfo

from tests import platform_chromium_sandbox_fixture
from tests import platform_test_lock_support as lock_support
from tests.test_platform_candidate_acceptance_receipt import _opened_install_fixture
from tests.test_platform_validate_release_artifact import (
    ArchiveBuilder,
    RELEASE_SLUG as VALIDATOR_FIXTURE_SLUG,
    release_payload,
)
from tools import platform_candidate_acceptance_receipt as candidate_receipt
from tools import platform_live_qa_runtime_install as live_qa_runtime
from tools import platform_recovery_bootstrap as recovery
from tools import platform_release_transaction as transaction
from tools import platform_release_systemd_state as systemd_state
from tools import platform_workflow_input_guard as input_guard


REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = REPO_ROOT / "platform/tools/platform_release_deploy.sh"
ROLLBACK_SCRIPT = REPO_ROOT / "platform/tools/platform_release_rollback.sh"
ALEMBIC_SCRIPT = REPO_ROOT / "platform/tools/platform_run_alembic.sh"
RUNTIME_RESTORE_SCRIPT = REPO_ROOT / "platform/tools/platform_release_restore_runtime.sh"
RECOVERY_WRAPPER = REPO_ROOT / "platform/tools/platform_recover_pending.sh"
TRANSACTION_TOOL = REPO_ROOT / "platform/tools/platform_release_transaction.py"
SYSTEMD_STATE_TOOL = REPO_ROOT / "platform/tools/platform_release_systemd_state.py"
STATE_NAME = ".release-operation.json"


def write_authenticated_candidate_artifact(
    artifact: Path, *, release_slug: str, source_sha: str
) -> None:
    """Build a complete validator-approved candidate archive for controller fixtures."""

    fixture_archive = artifact.with_name(f".{artifact.name}.validator-fixture")
    builder = ArchiveBuilder(
        fixture_archive,
        payload=release_payload(
            release_ref=release_slug,
            release_slug=release_slug,
            source_git_commit=source_sha,
        ),
    )
    builder.write()
    prefix = f"{VALIDATOR_FIXTURE_SLUG}/"
    with tarfile.open(fixture_archive, "r:gz") as source, tarfile.open(
        artifact, "w:gz"
    ) as target:
        for member in source:
            original_name = member.name
            content_file = source.extractfile(member) if member.isfile() else None
            content = content_file.read() if content_file is not None else None
            if original_name == VALIDATOR_FIXTURE_SLUG:
                member.name = release_slug
            elif original_name.startswith(prefix):
                member.name = f"{release_slug}/{original_name.removeprefix(prefix)}"
            else:
                raise AssertionError("validator fixture archive escaped its root")
            if "path" in member.pax_headers:
                member.pax_headers = dict(member.pax_headers)
                member.pax_headers["path"] = member.name
            target.addfile(member, io.BytesIO(content) if content is not None else None)
    fixture_archive.unlink()
    artifact.chmod(0o644)
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    checksum = Path(f"{artifact}.sha256")
    checksum.write_text(f"{digest}  {artifact.name}\n", encoding="ascii")
    checksum.chmod(0o644)


class PlatformReleaseRecoveryBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(dir="/root")
        self.root = Path(self.temp_dir.name)
        self._tools_dir: Path | None = None
        self._release_lock = None
        self._failure_diagnostics: list[dict[str, object]] = []
        try:
            self._release_lock = lock_support.create_test_lock("recovery")
            self.release_lock_path = self._release_lock.path
            self.app_dir = self.root / "platform-app"
            self.releases = self.app_dir / "releases"
            self.shared = self.app_dir / "shared"
            self.app_dir.mkdir(mode=0o755)
            self.app_dir.chmod(0o755)
            self.releases.mkdir(mode=0o755)
            self.releases.chmod(0o755)
            self.shared.mkdir(mode=0o755)
            self.shared.chmod(0o755)
            (self.shared / ".env.platform").write_text("PLATFORM_TESTING=1\n")
            (self.shared / ".env.platform").chmod(0o600)
        except BaseException:
            if self._release_lock is not None:
                self._release_lock.cleanup()
            self.temp_dir.cleanup()
            raise

    @property
    def tools_dir(self) -> Path:
        """Stage a private tools tree only for cases that use it."""
        if self._tools_dir is None:
            tools = self.root / "tools"
            shutil.copytree(REPO_ROOT / "platform/tools", tools)
            self.install_test_lock_helper(tools / "platform_release_lock.sh")
            self._tools_dir = tools
        return self._tools_dir

    def install_flat_test_host_tools(self) -> None:
        """Place the isolated deploy controller at the production flat-C path."""

        source_tools = self.tools_dir
        generation = self.shared / "host-tools" / ("c" * 40)
        generation.parent.mkdir(mode=0o755)
        shutil.copytree(source_tools, generation)
        self._tools_dir = generation

    def tearDown(self) -> None:
        try:
            outcome = getattr(self, "_outcome", None)
            result = getattr(outcome, "result", None)
            recorded = (
                list(getattr(result, "failures", ()))
                + list(getattr(result, "errors", ()))
            )
            if self._failure_diagnostics and any(
                test is self or getattr(test, "test_case", None) is self
                for test, _ in recorded
            ):
                # The directory is private to this fixture and is removed
                # immediately below. Surface only bounded synthetic state so
                # a failed assertion can identify the first child failure.
                diagnostic = self._failure_diagnostics[-1]
                diagnostic_path = self.root / ".recovery-failure-diagnostic.json"
                diagnostic_path.write_text(
                    json.dumps(diagnostic, sort_keys=True, separators=(",", ":"))
                    + "\n",
                    encoding="ascii",
                )
                diagnostic_path.chmod(0o600)
                sys.stderr.write(
                    "RECOVERY_FIXTURE_FAILURE_DIAGNOSTIC "
                    + json.dumps(diagnostic, sort_keys=True, separators=(",", ":"))
                    + "\n"
                )
            if self._release_lock is not None:
                self._release_lock.cleanup()
        finally:
            self.temp_dir.cleanup()

    def test_protected_activation_core_restore_is_idempotent_and_timer_free(self) -> None:
        state = self.shared / STATE_NAME
        candidate = self.releases / "candidate"
        current = self.releases / "current"
        previous = self.releases / "previous"
        shared = self.shared
        identities = {
            current: {
                "slug": current.name, "dev": 1, "ino": 2,
                "source_sha": transaction.PROTECTED_ACTIVATION_CURRENT_SHA,
            },
            previous: {
                "slug": previous.name, "dev": 1, "ino": 3,
                "source_sha": transaction.PROTECTED_ACTIVATION_PREVIOUS_SHA,
            },
            candidate: {
                "slug": candidate.name, "dev": 1, "ino": 4,
                "source_sha": transaction.PROTECTED_ACTIVATION_CANDIDATE_SHA,
            },
        }
        record: dict[str, object] = {
            "operation": "install",
            "phase": "filesystem-restored-services-pending",
            "candidate_release": candidate,
            "candidate_path": candidate,
            "current_before_path": current,
            "previous_before_path": previous,
            "shared": shared,
            "current_before_identity": {"dev": 1, "ino": 2},
            "previous_before_identity": {"dev": 1, "ino": 3},
            "candidate_identity": {"dev": 1, "ino": 4},
            "systemd_state_before": None,
            "timer_active_before": True,
            "timer_enabled_before": "enabled",
            "service_state_before": {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
            "service_enabled_before": {
                "deadlock-api": "enabled",
                "deadlock-worker": "enabled",
                "deadlock-web": "enabled",
            },
        }
        with (
            mock.patch.object(transaction, "_load_record", return_value=record),
            mock.patch.object(
                transaction, "_quarantine_release_identity",
                side_effect=lambda path: identities[path],
            ),
            mock.patch.object(transaction, "_lexists", return_value=False),
            mock.patch.object(transaction, "validate_service_snapshot"),
            mock.patch.object(transaction, "_verify_original_pointers"),
            mock.patch.object(transaction, "_restore_venv"),
            mock.patch.object(transaction, "_systemctl_path", return_value="/usr/bin/systemctl"),
            mock.patch.object(
                transaction, "_read_systemctl_enabled", return_value="enabled"
            ),
            mock.patch.object(
                transaction, "_read_systemctl_state",
                side_effect=lambda _systemctl, unit: {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                }[unit],
            ),
            mock.patch.object(transaction, "_run_systemctl") as run_systemctl,
        ):
            transaction.restore_protected_activation_core_services(
                state, systemctl="/usr/bin/systemctl"
            )
            run_systemctl.assert_not_called()

            identities[candidate] = {**identities[candidate], "source_sha": "0" * 40}
            with self.assertRaises(transaction.TransactionError):
                transaction.restore_protected_activation_core_services(
                    state, systemctl="/usr/bin/systemctl"
                )

        self._assert_protected_activation_cli_reconstructs_serialized_paths()

    def _assert_protected_activation_cli_reconstructs_serialized_paths(self) -> None:
        current = self.add_release("protected-cli-current")
        previous = self.add_release("protected-cli-previous")
        def set_source_sha(release: Path, source_sha: str) -> None:
            metadata = release / "RELEASE.json"
            metadata.chmod(0o644)
            metadata.write_text(
                json.dumps({"source_git_commit": source_sha}) + "\n",
                encoding="ascii",
            )
            metadata.chmod(0o444)

        set_source_sha(current, transaction.PROTECTED_ACTIVATION_CURRENT_SHA)
        set_source_sha(previous, transaction.PROTECTED_ACTIVATION_PREVIOUS_SHA)
        candidate = self.create_wrapper_transaction(
            current,
            previous,
            "protected-cli",
            complete_snapshot=True,
            service_states={
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
            },
            timer_active=True,
        )
        set_source_sha(candidate, transaction.PROTECTED_ACTIVATION_CANDIDATE_SHA)
        for expected, phase in (
            ("staged", "migration-pending"),
            ("migration-pending", "migration-applied"),
            ("migration-applied", "activation-pending"),
        ):
            self.run_transaction("phase", "--expected", expected, "--phase", phase)
        result = self.run_transaction(
            "validate-protected-activation-recovery",
            "--phase",
            "activation-pending",
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        serialized = json.loads((self.shared / STATE_NAME).read_text(encoding="ascii"))
        self.assertIsInstance(serialized["candidate_release"], str)
        loaded = transaction._load_record(self.shared / STATE_NAME)
        self.assertIsInstance(loaded["candidate_path"], Path)
        original_identity_reader = transaction._quarantine_release_identity
        with mock.patch.object(
            transaction,
            "_quarantine_release_identity",
            wraps=original_identity_reader,
        ) as identity_reader:
            transaction._validate_protected_activation_recovery(
                self.shared / STATE_NAME,
                loaded,
                phase="activation-pending",
            )
        self.assertEqual(identity_reader.call_count, 3)
        self.assertTrue(
            all(isinstance(call.args[0], Path) for call in identity_reader.call_args_list)
        )

    def _assert_preauth_parser_shell_metadata_gate(self, wrapper_source: str) -> None:
        gate_start = wrapper_source.index(
            '  safe_env_parser="$original_current/tools/platform_safe_env_exec.py"'
        )
        gate_end = wrapper_source.index(
            '\n  if ! "$APP_DIR/shared/venv/bin/python"', gate_start
        )
        gate = wrapper_source[gate_start:gate_end]
        # The recovery wrapper validates the parser from original_current. At
        # this boundary that is the deployed S release, while the candidate
        # source has its own independently pinned parser bytes. Keep the
        # historical parser as inert fixture data; never import or execute it.
        original_current_parser = (
            REPO_ROOT
            / "platform/tests/fixtures/recovery-original-current/platform_safe_env_exec.py"
        )
        parser_bytes = original_current_parser.read_bytes()
        self.assertEqual(
            hashlib.sha256(parser_bytes).hexdigest(),
            "819ccc9e489c3fb8b14b3cb61eae500c111c5edb663161504b6ca6e02868399d",
        )

        def run_gate(name: str, *, mode: int, symlink: bool = False, mutate: bool = False):
            release = self.root / f"parser-gate-{name}"
            tools = release / "tools"
            tools.mkdir(parents=True)
            parser = tools / "platform_safe_env_exec.py"
            payload = parser_bytes + (b"\n# changed\n" if mutate else b"")
            if symlink:
                target = tools / "trusted-parser-target.py"
                target.write_bytes(payload)
                target.chmod(0o755)
                parser.symlink_to(target.name)
            else:
                parser.write_bytes(payload)
                parser.chmod(mode)
            script = (
                "set -Eeuo pipefail\n"
                "public_status() { return 0; }\n"
                f"original_current={shlex.quote(str(release))}\n"
                f"{gate}\n"
                "printf 'PARSER_GATE_PASSED\\n'\n"
            )
            return subprocess.run(
                ["/usr/bin/bash", "-Eeuo", "pipefail", "-c", script],
                text=True,
                capture_output=True,
                check=False,
            )

        canonical = run_gate("canonical", mode=0o755)
        self.assertEqual(canonical.returncode, 0, canonical.stderr)
        self.assertEqual(canonical.stdout, "PARSER_GATE_PASSED\n")
        self.assertNotIn("PLATFORM_DATABASE_URL", canonical.stdout + canonical.stderr)
        self.assertEqual(run_gate("group-writable", mode=0o775).returncode, 1)
        self.assertEqual(run_gate("symlink", mode=0o755, symlink=True).returncode, 1)
        self.assertEqual(run_gate("bad-digest", mode=0o755, mutate=True).returncode, 1)

    def test_protected_activation_recovery_requires_durable_migration_authorization(self) -> None:
        migration_fixture = self.root / "static-migration-fixture"
        versions = migration_fixture / "alembic" / "versions"
        versions.mkdir(parents=True)
        marker = self.root / "migration-module-executed"
        (versions / "0054_literal.py").write_text(
            "revision = '20261010_0054'\n"
            "down_revision = None\n"
            "depends_on = None\n"
            "branch_labels = None\n"
            "import pathlib\n"
            f"pathlib.Path({str(marker)!r}).write_text('executed')\n",
            encoding="utf-8",
        )
        self.assertEqual(
            transaction._protected_static_revision_graph(migration_fixture),
            {"20261010_0054": ()},
        )
        self.assertFalse(marker.exists())
        (versions / "0054_literal.py").write_text(
            "revision = get_revision()\n"
            "down_revision = None\n"
            "depends_on = None\n"
            "branch_labels = None\n",
            encoding="utf-8",
        )
        with self.assertRaises(transaction.TransactionError):
            transaction._protected_static_revision_graph(migration_fixture)

        import types

        preauth_roots = self.root / "preauth-release-roots"
        preauth_roots.mkdir()
        preauth_releases = []
        for name in ("candidate", "original"):
            release_root = preauth_roots / name
            versions = release_root / "alembic" / "versions"
            versions.mkdir(parents=True)
            (versions / "0054_literal.py").write_text(
                "revision = '20261010_0054'\n"
                "down_revision = None\n"
                "depends_on = None\n"
                "branch_labels = None\n",
                encoding="utf-8",
            )
            preauth_releases.append(release_root)
        wrapper_source = RECOVERY_WRAPPER.read_text(encoding="utf-8")
        self._assert_preauth_parser_shell_metadata_gate(wrapper_source)
        preauth_start = wrapper_source.index('"$safe_env_parser" "$api_env_file" <<\'PY\'')
        preauth_body_start = wrapper_source.index("\n", preauth_start) + 1
        preauth_body_end = wrapper_source.index("\nPY\n  then", preauth_body_start)
        preauth_body = wrapper_source[preauth_body_start:preauth_body_end]

        class FakeConnection:
            readonly = False

            class Transaction:
                def __init__(self, outer):
                    self.outer = outer

                async def __aenter__(self):
                    self.outer.readonly = True

                async def __aexit__(self, *_args):
                    return None

            def __init__(self):
                pass

            def transaction(self, *, readonly: bool):
                if not readonly:
                    raise AssertionError("preauth DB transaction must be readonly")
                return self.Transaction(self)

            async def fetchrow(self, _query):
                return {
                    "database_name": "platformdb",
                    "schema_name": "platform",
                    "resolved_oid": 123,
                }

            async def fetch(self, query):
                if "pg_catalog.pg_class" in query:
                    return [{"oid": 123, "schema_name": "platform", "relkind": "r"}]
                return [{"version_num": "20261010_0054"}]

            async def close(self):
                return None

        fake_connection = FakeConnection()
        fake_asyncpg = types.ModuleType("asyncpg")
        fake_sqlalchemy = types.ModuleType("sqlalchemy")
        fake_sqlalchemy_engine = types.ModuleType("sqlalchemy.engine")

        class FakeURL:
            def __init__(self, url: str):
                self.drivername = url.split("://", 1)[0]
                self.database = url.rsplit("/", 1)[-1]

            def set(self, *, drivername: str):
                self.drivername = drivername
                return self

            def render_as_string(self, *, hide_password: bool):
                return "postgresql://fixture:fixture@127.0.0.1/platformdb"

        fake_sqlalchemy_engine.make_url = FakeURL
        fake_sqlalchemy.engine = fake_sqlalchemy_engine

        async def fake_connect(*, dsn, timeout, server_settings):
            self.assertTrue(dsn.startswith("postgresql://"))
            self.assertEqual(timeout, 10)
            self.assertEqual(server_settings["default_transaction_read_only"], "on")
            return fake_connection

        fake_asyncpg.connect = fake_connect
        with tempfile.TemporaryDirectory(prefix="trusted-api-env-", dir="/root") as fixture_dir:
            env_path = Path(fixture_dir) / "api.env"
            env_path.write_text(
                "PLATFORM_DATABASE_URL=postgresql+asyncpg://fixture:fixture@127.0.0.1/platformdb\n",
                encoding="utf-8",
            )
            env_path.chmod(0o640)
            os.chown(env_path, 0, 985)
            with (
                mock.patch.object(
                    sys,
                    "argv",
                    [
                        "preauth",
                        str(TRANSACTION_TOOL),
                        str(preauth_releases[0]),
                        str(preauth_releases[1]),
                        str(REPO_ROOT / "platform/tools/platform_safe_env_exec.py"),
                        str(env_path),
                    ],
                ),
                mock.patch.dict(
                    sys.modules,
                    {
                        "asyncpg": fake_asyncpg,
                        "sqlalchemy": fake_sqlalchemy,
                        "sqlalchemy.engine": fake_sqlalchemy_engine,
                    },
                ),
                mock.patch.dict(os.environ),
            ):
                os.environ.pop("PLATFORM_DATABASE_URL", None)
                exec(compile(preauth_body, "recovery-preauth-heredoc", "exec"), {"__name__": "__main__"})
            self.assertTrue(fake_connection.readonly)

        current = self.add_release("protected-auth-current")
        previous = self.add_release("protected-auth-previous")

        def set_source_sha(release: Path, source_sha: str) -> None:
            metadata = release / "RELEASE.json"
            metadata.chmod(0o644)
            metadata.write_text(
                json.dumps({"source_git_commit": source_sha}) + "\n",
                encoding="ascii",
            )
            metadata.chmod(0o444)

        set_source_sha(current, transaction.PROTECTED_ACTIVATION_CURRENT_SHA)
        set_source_sha(previous, transaction.PROTECTED_ACTIVATION_PREVIOUS_SHA)
        candidate = self.create_wrapper_transaction(
            current,
            previous,
            "protected-auth",
            complete_snapshot=True,
            service_states={
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
            },
            timer_active=True,
        )
        set_source_sha(candidate, transaction.PROTECTED_ACTIVATION_CANDIDATE_SHA)
        for expected, phase in (
            ("staged", "migration-pending"),
            ("migration-pending", "migration-applied"),
            ("migration-applied", "activation-pending"),
        ):
            self.run_transaction("phase", "--expected", expected, "--phase", phase)
        (self.app_dir / "current").symlink_to(candidate)
        (self.app_dir / "previous").symlink_to(current)
        state = self.shared / STATE_NAME
        before_state = state.read_bytes()
        before_pointers = (
            os.readlink(self.app_dir / "current"),
            os.readlink(self.app_dir / "previous"),
        )
        command = [
            "recover",
            "--retain",
            "--service-pending",
            "--state",
            str(state),
        ]

        # The real CLI/main path must refuse an uncertain migration before the
        # first pointer mutation, while preserving the serialized record.
        with mock.patch.object(sys, "argv", [str(TRANSACTION_TOOL), *command]):
            refused = transaction.main()
        self.assertEqual(refused, 2)
        self.assertEqual(state.read_bytes(), before_state)
        self.assertEqual(
            (os.readlink(self.app_dir / "current"), os.readlink(self.app_dir / "previous")),
            before_pointers,
        )

        self.run_transaction(
            "authorize-recovery", "--confirm", "MIGRATION_NOT_REVERSED"
        )
        self.assertEqual(self.state_phase(), "recovery-authorized")
        authorized_state = state.read_bytes()

        # A source identity mismatch remains a refusal even after the durable
        # operator decision; it cannot reach the pointer mutation barrier.
        set_source_sha(candidate, "0" * 40)
        with mock.patch.object(sys, "argv", [str(TRANSACTION_TOOL), *command]):
            wrong_tuple = transaction.main()
        self.assertEqual(wrong_tuple, 2)
        self.assertEqual(state.read_bytes(), authorized_state)
        self.assertEqual(
            (os.readlink(self.app_dir / "current"), os.readlink(self.app_dir / "previous")),
            before_pointers,
        )
        set_source_sha(candidate, transaction.PROTECTED_ACTIVATION_CANDIDATE_SHA)

        # Block the first actual pointer write and verify the genuine CLI
        # reaches it only for the exact authorized serialized transaction.
        with (
            mock.patch.object(sys, "argv", [str(TRANSACTION_TOOL), *command]),
            mock.patch.object(
                transaction,
                "_restore_pointers",
                side_effect=transaction.TransactionError("first-write barrier"),
            ) as first_write,
        ):
            barrier_result = transaction.main()
        self.assertEqual(barrier_result, 2)
        first_write.assert_called_once()
        self.assertEqual(self.state_phase(), "recovery-authorized")
        self.assertEqual(
            (os.readlink(self.app_dir / "current"), os.readlink(self.app_dir / "previous")),
            before_pointers,
        )

        # Retry from the same durable phase performs the protected rewind and
        # retains the transaction at the service-pending boundary.
        self.run_transaction(*command)
        self.assertEqual(self.state_phase(), "filesystem-restored-services-pending")
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        retained = transaction._load_record(state)
        self.assertEqual(
            retained["recovery_authorized_from_phase"], "activation-pending"
        )
        self.run_transaction(
            "validate-protected-activation-recovery",
            "--state", str(state),
            "--phase", "filesystem-restored-services-pending",
        )
        status = self.run_transaction("status", "--state", str(state))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(status.stdout.strip(), "install filesystem-restored-services-pending")

        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
            }
        )
        self.run_transaction(
            "restore-protected-activation-core-services",
            "--state", str(state),
            "--systemctl", str(systemctl),
        )
        self.assertEqual(self.state_phase(), "filesystem-restored-services-pending")
        self.run_transaction(
            "phase",
            "--expected", "filesystem-restored-services-pending",
            "--phase", "recovery-restored",
        )
        reloaded = transaction._load_record(state)
        self.assertEqual(reloaded["recovery_authorized_from_phase"], "activation-pending")
        self.run_transaction("complete-recovery", "--state", str(state))
        self.assertFalse(state.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)

    def test_health_monitor_wait_requires_fresh_success_after_restore(self) -> None:
        timer_properties = systemd_state._parse_show_fields(
            "TimersMonotonic={ OnUnitActiveUSec=5min ; next_elapse=2month 23min 5.751439s }\n"
            "TimersMonotonic={ OnBootUSec=5min ; next_elapse=5min }",
            ("TimersMonotonic",),
        )
        self.assertTrue(
            systemd_state._health_timer_schedule_is_fixed(
                timer_properties["TimersMonotonic"]
            )
        )
        self.assertFalse(
            systemd_state._health_timer_schedule_is_fixed(
                "{ OnCalendar=hourly ; next_elapse=5min }"
            )
        )
        self.assertEqual(
            systemd_state._systemd_timespan_usec("2month 18min 5.743733s"),
            5_259_600_000_000 + 1_080_000_000 + 5_743_733,
        )
        self.assertEqual(
            systemd_state._systemd_timespan_usec("1y 1s"),
            31_557_600_000_000 + 1_000_000,
        )
        self.assertEqual(
            systemd_state._systemd_timespan_usec(
                "1y 1month 1w 1d 1h 1min 1s 1ms 1us"
            ),
            31_557_600_000_000 + 2_629_800_000_000 + 604_800_000_000
            + 86_400_000_000 + 3_600_000_000 + 60_000_000 + 1_000_000
            + 1_000 + 1,
        )
        with self.assertRaises(systemd_state.StateError):
            systemd_state._systemd_timespan_usec("1year")
        with self.assertRaises(systemd_state.StateError):
            systemd_state._systemd_timespan_usec("1s 1min")
        with self.assertRaises(systemd_state.StateError):
            systemd_state._systemd_timespan_usec("1.0000001s")
        wrapper = RECOVERY_WRAPPER.read_text(encoding="utf-8")
        route_start = wrapper.index('if [[ "$pending_operation" == install')
        self.assertIn('namespace["_protected_static_revision_graph"]', wrapper[route_start:])
        self.assertNotIn("walk_revisions", wrapper[route_start:])
        self.assertIn('api_env_file="/opt/oldsparky/platform/shared/env/api.env"', wrapper[route_start:])
        self.assertIn(
            "819ccc9e489c3fb8b14b3cb61eae500c111c5edb663161504b6ca6e02868399d",
            wrapper[route_start:],
        )
        self.assertIn('env_before.st_gid != 985', wrapper[route_start:])
        self.assertNotIn('os.environ.get("PLATFORM_DATABASE_URL"', wrapper[route_start:])
        migration_head_at = wrapper.index("async def read_current()", route_start)
        archive_attestation_at = wrapper.index('proof["_validate_receipt"]', route_start)
        authorization_at = wrapper.index('authorize-recovery \\', route_start)
        rewind_at = wrapper.index('recover \\\n      --retain --service-pending', authorization_at)
        proof_at = wrapper.index("verify = namespace.get(\"verify_active_release_artifact\")", route_start)
        core_restore_at = wrapper.index(
            "restore-protected-activation-core-services", route_start
        )
        wait_at = wrapper.index("wait-health-monitor-success", route_start)
        capture_at = wrapper.index('capture-transaction \\', route_start)
        self.assertLess(migration_head_at, authorization_at)
        self.assertLess(archive_attestation_at, authorization_at)
        self.assertLess(authorization_at, rewind_at)
        self.assertLess(rewind_at, proof_at)
        self.assertLess(proof_at, core_restore_at)
        self.assertLess(core_restore_at, wait_at)
        self.assertLess(wait_at, capture_at)
        self.assertNotIn("restore-services \\", wrapper[route_start:capture_at])

        baseline = {
            "schema": 1,
            "invocation_id": "a" * 32,
            "last_trigger_usec_monotonic": 100,
        }
        service = {
            "InvocationID": "b" * 32,
            "ExecMainStartTimestampMonotonic": "10000001",
            "ExecMainExitTimestampMonotonic": "10000002",
            "Result": "success",
            "ExecMainCode": "1",
            "ExecMainStatus": "0",
            "MainPID": "0",
            "ControlPID": "0",
            "ActiveState": "inactive",
        }
        timer = {
            "LastTriggerUSecMonotonic": "10.000003s",
            "ActiveState": "active",
            "SubState": "waiting",
        }
        with (
            mock.patch.object(systemd_state, "_fixed_jobs", return_value=[]),
            mock.patch.object(
                systemd_state, "_health_monitor_identity", return_value=(service, timer)
            ),
            mock.patch.object(systemd_state.time, "clock_gettime", return_value=10.0),
            mock.patch.object(systemd_state.time, "monotonic", side_effect=[0.0, 0.0]),
        ):
            systemd_state._wait_health_monitor_success(
                json.dumps(baseline), timeout=450
            )

        stale = {**service, "InvocationID": baseline["invocation_id"]}
        with (
            mock.patch.object(systemd_state, "_fixed_jobs", return_value=[]),
            mock.patch.object(
                systemd_state, "_health_monitor_identity", return_value=(stale, timer)
            ),
            mock.patch.object(systemd_state.time, "clock_gettime", return_value=10.0),
            mock.patch.object(systemd_state.time, "monotonic", side_effect=[0.0, 451.0]),
            mock.patch.object(systemd_state.time, "sleep"),
            self.assertRaises(systemd_state.StateError),
        ):
            systemd_state._wait_health_monitor_success(
                json.dumps(baseline), timeout=450
            )

    def test_cache_purge_runtime_uses_transaction_bound_pre_activation_source(self) -> None:
        current = self.add_release("purge-source-current")
        older = self.add_release("purge-target-older")
        shared = self.shared / "venv"
        peer = self.shared / ".venv-peer"
        snapshot = self.shared / ".venv-snapshot"
        for path in (shared, peer, snapshot):
            path.mkdir(mode=0o755)
            path.chmod(0o755)
            (path / "bin").mkdir(mode=0o755)
            (path / "bin").chmod(0o755)
            (path / "bin/python").symlink_to("/usr/bin/python3.12")

        rollback_record: dict[str, object] = {
            "operation": "rollback",
            "transition": "exchange",
            "candidate_path": older,
            "current_before_path": current,
            "shared_before": transaction._identity(snapshot.lstat()),
            "peer_before": transaction._identity(shared.lstat()),
            "shared_venv_path": shared,
            "peer_path": peer,
            "snapshot_path": snapshot,
        }
        rollback_source, rollback_python = transaction._cache_purge_runtime(
            rollback_record
        )
        self.assertEqual(rollback_source, current)
        self.assertEqual(rollback_python, snapshot / "bin/python")
        self.assertNotEqual(rollback_source, older)

        install_record: dict[str, object] = {
            "operation": "install",
            "transition": "exchange",
            "candidate_path": older,
            "current_before_path": current,
            "shared_before": transaction._identity(shared.lstat()),
            "peer_before": transaction._identity(peer.lstat()),
            "shared_venv_path": shared,
            "peer_path": peer,
            "snapshot_path": snapshot,
        }
        install_source, install_python = transaction._cache_purge_runtime(
            install_record
        )
        self.assertEqual(install_source, older)
        self.assertEqual(install_python, peer / "bin/python")

        rollback_record["current_before_path"] = None
        with self.assertRaisesRegex(transaction.TransactionError, "source is unavailable"):
            transaction._cache_purge_runtime(rollback_record)

    def test_immutable_recovery_wrapper_first_install_avoids_systemd_and_current_helpers(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        retention_helper = (generation / "platform_release_retention.py").lstat()
        self.assertEqual(stat.S_IMODE(retention_helper.st_mode), recovery.DATA_MODE)
        candidate = self.create_wrapper_transaction(None, None, "first-install")
        systemctl, systemctl_log = self.write_failing_systemctl("first-install")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(systemctl_log.exists())
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertFalse((self.app_dir / "current").exists())
        self.assertFalse((self.app_dir / "previous").exists())
        self.assertFalse(candidate.exists())

    def test_immutable_recovery_wrapper_first_install_restores_transaction_systemd_snapshot(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        candidate = self.create_wrapper_transaction(
            None,
            None,
            "first-install-complete-snapshot",
            complete_snapshot=True,
        )
        systemctl = self.write_initial_systemctl()
        self.run_transaction("capture-initial-systemd", "--systemctl", str(systemctl))

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        enabled = json.loads((self.root / "systemd-enabled.json").read_text())
        state = json.loads((self.root / "systemd-state.json").read_text())
        for unit in (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        ):
            self.assertEqual(enabled[unit], "disabled", unit)
        for unit in (
            "deadlock-api",
            "deadlock-worker",
            "deadlock-web",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        ):
            self.assertEqual(state[unit], "inactive", unit)

    def test_pending_recovery_first_install_restores_before_cleanup(self) -> None:
        generation = self.install_recovery_generation()
        candidate = self.create_wrapper_transaction(
            None,
            None,
            "pending-first-install-systemd",
            complete_snapshot=True,
        )
        systemctl = self.write_initial_systemctl()
        self.run_transaction("capture-initial-systemd", "--systemctl", str(systemctl))
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        log = (self.root / "systemctl.log").read_text(encoding="utf-8")
        self.assertIn("stop deadlock-api.service", log)
        self.assertIn("disable deadlock-health-monitor.timer", log)
        self.assertNotIn("offsite", log)

    def test_operationless_first_install_quiesce_v1_v2_is_systemd_free(self) -> None:
        """Pre-promotion first-install receipts are validated as no-op cleanup."""

        for version in (2, 1):
            with self.subTest(version=version):
                if version == 1:
                    self.tearDown()
                    self.setUp()
                generation = self.install_recovery_generation()
                candidate = self.releases / f"quiesce-first-install-v{version}"
                self.run_transaction(
                    "prepare-quiesce",
                    "--app-dir",
                    str(self.app_dir),
                    "--candidate-release",
                    str(candidate),
                    "--service-state",
                    "deadlock-api=inactive",
                    "--service-state",
                    "deadlock-worker=inactive",
                    "--service-state",
                    "deadlock-web=inactive",
                    "--timer-active-before",
                    "inactive",
                    "--service-enabled",
                    "deadlock-api=disabled",
                    "--service-enabled",
                    "deadlock-worker=disabled",
                    "--service-enabled",
                    "deadlock-web=disabled",
                    "--timer-enabled-before",
                    "disabled",
                )
                receipt = self.shared / STATE_NAME
                if version == 1:
                    record = json.loads(receipt.read_text(encoding="ascii"))
                    record["version"] = 1
                    record.pop("service_enabled_before")
                    record.pop("timer_enabled_before")
                    receipt.write_text(
                        json.dumps(record, sort_keys=True) + "\n", encoding="ascii"
                    )
                    receipt.chmod(0o600)
                systemctl, systemctl_log = self.write_failing_systemctl(
                    f"quiesce-first-install-v{version}"
                )
                result = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(systemctl_log.exists())
                self.assertFalse(receipt.exists())
                self.assertFalse(candidate.exists())

    def test_operationless_first_install_quiesce_noninactive_fails_before_systemd(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        candidate = self.releases / "quiesce-first-install-active"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
            "--service-enabled",
            "deadlock-api=disabled",
            "--service-enabled",
            "deadlock-worker=disabled",
            "--service-enabled",
            "deadlock-web=disabled",
            "--timer-enabled-before",
            "disabled",
        )
        systemctl, systemctl_log = self.write_failing_systemctl(
            "quiesce-first-install-active"
        )
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(systemctl_log.exists())
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())

    def test_immutable_recovery_wrapper_current_only_avoids_systemd_and_tampered_helpers(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("current-only-current")
        (self.app_dir / "current").symlink_to(current)
        self.add_current_control_helper_bombs(current)
        self.prepare_wrapper_cache_purge_venv("current-only")
        candidate = self.create_wrapper_transaction(
            current,
            None,
            "current-only",
            complete_snapshot=True,
            service_states={
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
            timer_active=True,
        )
        # Current-only recovery crosses the old-service restart boundary, so
        # the install candidate is the transaction-bound v1 purge source.
        self.prepare_wrapper_cache_purge(candidate)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
            }
        )

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertFalse((self.app_dir / "previous").exists())
        self.assertFalse(candidate.exists())
        self.assertFalse((self.root / "current-helper-used").exists())
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text()),
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
            },
        )

    def test_immutable_recovery_wrapper_current_only_requires_authorization_for_second_pointer_window(
        self,
    ) -> None:
        """A post-migration pointer gap is retained until an operator authorizes recovery."""

        generation = self.install_recovery_generation()
        current = self.add_release("current-only-pointer-window-current")
        (self.app_dir / "current").symlink_to(current)
        self.prepare_wrapper_cache_purge_venv("current-only-pointer-window")
        candidate = self.create_wrapper_transaction(
            current,
            None,
            "current-only-pointer-window",
            complete_snapshot=True,
            service_states={
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
            timer_active=True,
        )
        self.prepare_wrapper_cache_purge(candidate)
        # Reproduce the exact durable window: previous has moved, current has
        # moved, but the transaction still carries previous-switched.
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-applied"
        )
        self.run_transaction(
            "phase", "--expected", "migration-applied", "--phase", "previous-switched"
        )
        (self.app_dir / "current").unlink()
        (self.app_dir / "current").symlink_to(candidate)
        (self.app_dir / "previous").symlink_to(current)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
            }
        )

        journal = (self.shared / STATE_NAME).read_bytes()
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "previous-switched")
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), journal)
        self.assertTrue(candidate.is_dir())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertEqual((self.root / "systemctl.log").read_text(), "")

        self.run_transaction(
            "authorize-recovery", "--confirm", "MIGRATION_NOT_REVERSED"
        )
        authorized = transaction._load_record(self.shared / STATE_NAME)
        self.assertEqual(authorized["phase"], "recovery-authorized")
        self.assertEqual(authorized["recovery_authorized_from_phase"], "previous-switched")
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertFalse((self.app_dir / "previous").exists())
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text()),
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
            },
        )

    def test_immutable_recovery_wrapper_first_install_requires_authorization_after_current_switch(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        candidate = self.create_wrapper_transaction(
            None,
            None,
            "first-install-pointer-window",
            complete_snapshot=True,
        )
        systemctl = self.write_initial_systemctl()
        self.run_transaction("capture-initial-systemd", "--systemctl", str(systemctl))
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-applied"
        )
        self.run_transaction(
            "phase", "--expected", "migration-applied", "--phase", "current-switched"
        )
        (self.app_dir / "current").symlink_to(candidate)
        systemctl_log = self.root / "systemctl.log"

        journal = (self.shared / STATE_NAME).read_bytes()
        trace_id = "first-install-current-switched-authorization-check"
        trace_path = self.root / "first-install-systemctl-trace.jsonl"
        wrapper_path = generation / RECOVERY_WRAPPER.name
        manifest_path = generation / "manifest.json"
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            env={
                "PLATFORM_TEST_SYSTEMCTL_TRACE": str(trace_path),
                "PLATFORM_TEST_SYSTEMCTL_TRACE_ID": trace_id,
            },
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "current-switched")
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), journal)
        self.assertTrue(candidate.is_dir())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertFalse((self.app_dir / "previous").exists())
        trace_entries = [
            json.loads(line)
            for line in trace_path.read_text(encoding="utf-8").splitlines()
        ] if trace_path.exists() else []
        diagnostic = {
            "invocation_id": trace_id,
            "source_wrapper_sha256": hashlib.sha256(
                (self.tools_dir / RECOVERY_WRAPPER.name).read_bytes()
            ).hexdigest(),
            "wrapper_sha256": hashlib.sha256(wrapper_path.read_bytes()).hexdigest(),
            "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            "phase": self.state_phase(),
            "current_before": None,
            "previous_before": None,
            "current_pointer": os.readlink(self.app_dir / "current"),
            "transaction_sha256": hashlib.sha256(journal).hexdigest(),
            "systemctl_trace": trace_entries[:32],
            "wrapper_stderr_tail": result.stderr[-800:],
        }
        self.assert_no_systemctl_mutations(systemctl_log, diagnostic=diagnostic)
        self.assertEqual(systemctl_log.read_text(encoding="utf-8"), "")

        self.run_transaction(
            "authorize-recovery", "--confirm", "MIGRATION_NOT_REVERSED"
        )
        authorized = transaction._load_record(self.shared / STATE_NAME)
        self.assertEqual(authorized["phase"], "recovery-authorized")
        self.assertEqual(authorized["recovery_authorized_from_phase"], "current-switched")
        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected_restore_calls = [
            "stop deadlock-api.service",
            "disable deadlock-api.service",
            "stop deadlock-worker.service",
            "disable deadlock-worker.service",
            "stop deadlock-web.service",
            "disable deadlock-web.service",
            "stop deadlock-maintenance.timer",
            "disable deadlock-maintenance.timer",
            "stop deadlock-logrotate.timer",
            "disable deadlock-logrotate.timer",
            "stop deadlock-cloudflare-ips.timer",
            "disable deadlock-cloudflare-ips.timer",
            "stop deadlock-health-monitor.timer",
            "disable deadlock-health-monitor.timer",
        ]
        self.assertEqual(
            systemctl_log.read_text(encoding="utf-8").splitlines(),
            expected_restore_calls,
        )
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text(encoding="utf-8")),
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-maintenance.timer": "inactive",
                "deadlock-logrotate.timer": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-health-monitor.timer": "inactive",
                "deadlock-operator-storage-retention.timer": "inactive",
            },
        )
        enabled = json.loads((self.root / "systemd-enabled.json").read_text(encoding="utf-8"))
        self.assertEqual(enabled["deadlock-api.service"], "disabled")
        self.assertEqual(enabled["deadlock-worker.service"], "disabled")
        self.assertEqual(enabled["deadlock-web.service"], "disabled")
        self.assertEqual(enabled["deadlock-maintenance.timer"], "disabled")
        self.assertEqual(enabled["deadlock-logrotate.timer"], "disabled")
        self.assertEqual(enabled["deadlock-cloudflare-ips.timer"], "disabled")
        self.assertEqual(enabled["deadlock-health-monitor.timer"], "disabled")
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        self.assertFalse((self.app_dir / "current").exists())
        self.assertFalse((self.app_dir / "previous").exists())

    def test_immutable_recovery_wrapper_current_only_rejects_missing_snapshot_before_systemd(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("current-only-missing-snapshot-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.create_wrapper_transaction(
            current, None, "current-only-missing-snapshot"
        )
        systemctl, systemctl_log = self.write_failing_systemctl(
            "current-only-missing-snapshot"
        )

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())
        self.assertFalse(systemctl_log.exists())

    def test_immutable_recovery_wrapper_current_only_rejects_partial_snapshot_before_systemd(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("current-only-partial-snapshot-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.create_wrapper_transaction(
            current,
            None,
            "current-only-partial-snapshot",
            complete_snapshot=True,
            service_states={
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
            timer_active=True,
        )
        state = self.shared / STATE_NAME
        record = json.loads(state.read_text(encoding="ascii"))
        del record["service_state_before"]["deadlock-web"]
        state.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="ascii")
        state.chmod(0o600)
        systemctl, systemctl_log = self.write_failing_systemctl(
            "current-only-partial-snapshot"
        )

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(state.exists())
        self.assertTrue(candidate.exists())
        self.assertFalse(systemctl_log.exists())

    def test_immutable_recovery_wrapper_current_only_replays_after_each_partial_service_restore(
        self,
    ) -> None:
        cases = (
            ("restart deadlock-api", "deadlock-api", "active"),
            ("stop deadlock-worker", "deadlock-worker", "inactive"),
            ("restart deadlock-web", "deadlock-web", "active"),
            (
                "start deadlock-cloudflare-ips.timer",
                "deadlock-cloudflare-ips.timer",
                "active",
            ),
        )
        for index, (kill_after, unit, expected_after_kill) in enumerate(cases):
            if index:
                self.tearDown()
                self.setUp()
            with self.subTest(kill_after=kill_after):
                generation = self.install_recovery_generation()
                current = self.add_release(f"current-only-retry-{index}-current")
                (self.app_dir / "current").symlink_to(current)
                self.prepare_wrapper_cache_purge_venv(
                    f"current-only-retry-{index}"
                )
                candidate = self.create_wrapper_transaction(
                    current,
                    None,
                    f"current-only-retry-{index}",
                    complete_snapshot=True,
                    service_states={
                        "deadlock-api": "active",
                        "deadlock-worker": "inactive",
                        "deadlock-web": "active",
                    },
                    timer_active=True,
                )
                self.prepare_wrapper_cache_purge(candidate)
                initial_state = {
                    "deadlock-api": "inactive",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "inactive",
                    "deadlock-cloudflare-ips.timer": "inactive",
                }
                systemctl = self.write_stateful_systemctl(initial_state)
                first = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    env={"PLATFORM_TEST_SYSTEMCTL_KILL_AFTER": kill_after},
                    check=False,
                )
                self.assertNotEqual(first.returncode, 0)
                self.assertTrue((self.shared / STATE_NAME).exists())
                self.assertFalse((self.shared / ".release-systemd-state.json").exists())
                self.assertTrue(candidate.exists())
                self.assertEqual(
                    self.state_phase(), "filesystem-restored-services-pending"
                )
                partial_state = json.loads(
                    (self.root / "systemd-state.json").read_text()
                )
                self.assertEqual(partial_state[unit], expected_after_kill)
                self.assertTrue(
                    (self.shared / STATE_NAME).exists(),
                    "receipt must survive a crash before service restoration completes",
                )

                retry = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    check=False,
                )
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertFalse((self.shared / ".release-systemd-state.json").exists())
                self.assertFalse(candidate.exists())
                self.assertEqual(
                    json.loads((self.root / "systemd-state.json").read_text()),
                    {
                        "deadlock-api": "active",
                        "deadlock-worker": "inactive",
                        "deadlock-web": "active",
                        "deadlock-cloudflare-ips.timer": "active",
                    },
                )

    def test_immutable_recovery_wrapper_recovers_operationless_quiesce_receipts(
        self,
    ) -> None:
        """A SIGKILL before promotion restores the exact immutable snapshot."""

        for index, topology in enumerate(("current-only", "upgrade")):
            if index:
                self.tearDown()
                self.setUp()
            self.install_flat_test_host_tools()
            shared_python = self.shared / "venv" / "bin" / "python"
            shared_python.parent.mkdir(parents=True, mode=0o755)
            shared_python.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="ascii")
            shared_python.chmod(0o755)
            generation = self.install_recovery_generation()
            baseline_sha = "b" * 40
            baseline_slug = f"gha-122-1-{baseline_sha[:12]}"
            current = self.add_release(baseline_slug)
            current_metadata = current / "RELEASE.json"
            current_metadata.chmod(0o644)
            current_metadata.write_text(
                json.dumps({
                    "release_slug": baseline_slug,
                    "source_git_commit": baseline_sha,
                }) + "\n",
                encoding="ascii",
            )
            current_metadata.chmod(0o444)
            (self.app_dir / "current").symlink_to(current)
            previous = None
            if topology == "upgrade":
                previous = self.add_release("quiesce-upgrade-previous")
                (self.app_dir / "previous").symlink_to(previous)
            self.add_current_control_helper_bombs(current)
            systemctl = self.write_stateful_systemctl(
                {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                    "deadlock-cloudflare-ips.timer": "active",
                    "deadlock-health-monitor.timer": "active",
                    "deadlock-cloudflare-ips.service": "inactive",
                }
            )
            target_sha = "a" * 40
            target_slug = f"gha-123-1-{target_sha[:12]}"
            artifact = self.root / f"{target_slug}.tar.gz"
            write_authenticated_candidate_artifact(
                artifact, release_slug=target_slug, source_sha=target_sha
            )
            candidate_metadata_dir = self.root / f"{target_slug}-metadata"
            candidate_metadata_dir.mkdir()
            (candidate_metadata_dir / "RELEASE.json").write_text(
                json.dumps({
                    "release_slug": target_slug,
                    "source_git_commit": target_sha,
                }) + "\n",
                encoding="ascii",
            )
            artifact_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
            gate_env = self.install_candidate_gate_receipts(
                candidate_metadata_dir,
                current,
                target_archive_sha=artifact_sha,
                bind_transaction=False,
            )
            self.install_isolated_public_gate_cli()
            quiesce_boundary = (
                "  timing_record quiesce start\n"
                "  quiesce_runtime_writers\n"
                "  timing_record quiesce end\n"
            )
            interrupted = self.copy_initial_deploy_with_fault(
                f"quiesce-{topology}-kill.sh",
                systemctl,
                quiesce_boundary,
                "  timing_record quiesce start\n"
                "  quiesce_runtime_writers\n"
                '  /bin/kill -KILL "$$"\n'
                "  timing_record quiesce end\n",
            )
            (self.shared / ".env.platform").write_text(
                "PLATFORM_ENVIRONMENT=production\nPLATFORM_TESTING=1\n",
                encoding="ascii",
            )
            (self.shared / ".env.platform").chmod(0o600)
            result = self.run_script(
                interrupted,
                "--artifact",
                str(artifact),
                "--bootstrap-release",
                str(self.root / "post-bootstrap-release-fixture"),
                "--app-dir",
                str(self.app_dir),
                env=gate_env,
                check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(
                (self.shared / STATE_NAME).exists(),
                result.stdout + result.stderr,
            )
            receipt = json.loads((self.shared / STATE_NAME).read_text())
            self.assertEqual(receipt["phase"], "quiesce-pending")
            self.assertNotIn("operation_id", receipt)
            self.assertEqual(
                receipt["service_state_before"],
                {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                },
            )
            self.assertEqual(receipt["timer_active_before"], True)
            self.assertFalse((self.shared / ".release-systemd-state.json").exists())
            self.assertEqual(
                json.loads((self.root / "systemd-state.json").read_text())[
                    "deadlock-api"
                ],
                "inactive",
            )
            (self.root / "systemctl.log").write_text("")

            result = self.run_script(
                generation / RECOVERY_WRAPPER.name,
                "--app-dir",
                str(self.app_dir),
                "--systemctl",
                str(systemctl),
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((self.shared / STATE_NAME).exists())
            self.assertFalse((self.shared / ".release-quiesce.json").exists())
            self.assertEqual(
                json.loads((self.root / "systemd-state.json").read_text()),
                {
                    "deadlock-api": "active",
                    "deadlock-worker": "inactive",
                    "deadlock-web": "active",
                    "deadlock-cloudflare-ips.timer": "active",
                    "deadlock-health-monitor.timer": "active",
                    "deadlock-cloudflare-ips.service": "inactive",
                },
            )
            self.assertFalse((self.root / "current-helper-used").exists())

    def test_immutable_recovery_wrapper_rejects_partial_quiesce_snapshot_before_systemd(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("quiesce-partial-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.releases / "quiesce-partial-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        receipt_path = self.shared / STATE_NAME
        receipt = json.loads(receipt_path.read_text())
        receipt["service_state_before"].pop("deadlock-web")
        receipt_path.write_text(json.dumps(receipt, sort_keys=True) + "\n")
        systemctl, systemctl_log = self.write_failing_systemctl("quiesce-partial")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(receipt_path.exists())
        self.assertFalse(systemctl_log.exists())

    def test_quiesce_v1_active_only_receipt_restores_without_enablement(self) -> None:
        current = self.add_release("quiesce-v1-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.releases / "quiesce-v1-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        receipt = self.shared / STATE_NAME
        record = json.loads(receipt.read_text(encoding="ascii"))
        record["version"] = 1
        record.pop("service_enabled_before")
        record.pop("timer_enabled_before")
        receipt.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="ascii")
        receipt.chmod(0o600)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "active",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
            }
        )
        self.run_transaction("verify-quiesce")
        self.run_transaction("restore-quiesce", "--systemctl", str(systemctl))
        self.run_transaction("abort-quiesce")
        self.assertFalse(receipt.exists())
        log = (self.root / "systemctl.log").read_text(encoding="ascii")
        self.assertNotIn("enable ", log)
        self.assertNotIn("disable ", log)

    def test_quiesce_v1_v2_hybrids_are_rejected(self) -> None:
        for version, remove_enabled in ((1, False), (2, True)):
            with self.subTest(version=version):
                current = self.add_release(f"quiesce-hybrid-{version}-current")
                (self.app_dir / "current").unlink(missing_ok=True)
                (self.app_dir / "current").symlink_to(current)
                candidate = self.releases / f"quiesce-hybrid-{version}-candidate"
                self.run_transaction(
                    "prepare-quiesce",
                    "--app-dir",
                    str(self.app_dir),
                    "--candidate-release",
                    str(candidate),
                    "--service-state",
                    "deadlock-api=inactive",
                    "--service-state",
                    "deadlock-worker=inactive",
                    "--service-state",
                    "deadlock-web=inactive",
                    "--timer-active-before",
                    "inactive",
                )
                receipt = self.shared / STATE_NAME
                malformed = json.loads(receipt.read_text(encoding="ascii"))
                malformed["version"] = version
                if remove_enabled:
                    malformed.pop("service_enabled_before")
                    malformed.pop("timer_enabled_before")
                receipt.write_text(
                    json.dumps(malformed, sort_keys=True) + "\n", encoding="ascii"
                )
                receipt.chmod(0o600)
                invalid = self.run_script(
                    TRANSACTION_TOOL,
                    "verify-quiesce",
                    "--state",
                    str(receipt),
                    check=False,
                )
                self.assertNotEqual(
                    invalid.returncode,
                    0,
                )
                receipt.unlink(missing_ok=True)

    def test_immutable_recovery_wrapper_rejects_unbound_quiesce_receipts_before_systemd(
        self,
    ) -> None:
        for index, mutation in enumerate(("phase", "extra", "candidate")):
            if index:
                self.tearDown()
                self.setUp()
            generation = self.install_recovery_generation()
            current = self.add_release(f"quiesce-unbound-{mutation}-current")
            (self.app_dir / "current").symlink_to(current)
            candidate = self.releases / f"quiesce-unbound-{mutation}-candidate"
            self.run_transaction(
                "prepare-quiesce",
                "--app-dir",
                str(self.app_dir),
                "--candidate-release",
                str(candidate),
                "--service-state",
                "deadlock-api=active",
                "--service-state",
                "deadlock-worker=inactive",
                "--service-state",
                "deadlock-web=active",
                "--timer-active-before",
                "active",
            )
            receipt_path = self.shared / STATE_NAME
            receipt = json.loads(receipt_path.read_text())
            if mutation == "phase":
                receipt["phase"] = "prepared"
            elif mutation == "extra":
                receipt["unexpected"] = True
            else:
                candidate.mkdir()
                (candidate / "unbound.txt").write_text("not receipt-bound")
            receipt_path.write_text(json.dumps(receipt, sort_keys=True) + "\n")
            systemctl, systemctl_log = self.write_failing_systemctl(
                f"quiesce-unbound-{mutation}"
            )

            result = self.run_script(
                generation / RECOVERY_WRAPPER.name,
                "--app-dir",
                str(self.app_dir),
                "--systemctl",
                str(systemctl),
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, mutation)
            self.assertTrue(receipt_path.exists(), mutation)
            self.assertFalse(systemctl_log.exists(), mutation)

    def test_abort_quiesce_low_level_candidate_guard_is_fail_closed(self) -> None:
        for index, mutation in enumerate(("occupied", "symlink", "hardlink", "special")):
            if index:
                self.tearDown()
                self.setUp()
            current = self.add_release(f"abort-candidate-{mutation}-current")
            (self.app_dir / "current").symlink_to(current)
            candidate = self.releases / f"abort-candidate-{mutation}"
            self.run_transaction(
                "prepare-quiesce",
                "--app-dir",
                str(self.app_dir),
                "--candidate-release",
                str(candidate),
                "--service-state",
                "deadlock-api=active",
                "--service-state",
                "deadlock-worker=inactive",
                "--service-state",
                "deadlock-web=active",
                "--timer-active-before",
                "inactive",
            )
            if mutation == "occupied":
                candidate.mkdir()
                (candidate / "unbound.txt").write_text("not receipt-bound")
            elif mutation == "symlink":
                replacement = self.releases / f"{mutation}-replacement"
                replacement.mkdir()
                candidate.symlink_to(replacement, target_is_directory=True)
            elif mutation == "hardlink":
                source = self.root / "candidate-hardlink-source"
                source.write_text("not a directory")
                candidate.hardlink_to(source)
            else:
                os.mkfifo(candidate)

            result = self.run_script(
                TRANSACTION_TOOL,
                "abort-quiesce",
                "--state",
                str(self.shared / STATE_NAME),
                check=False,
            )
            self.assertNotEqual(result.returncode, 0, mutation)
            self.assertTrue((self.shared / STATE_NAME).exists(), mutation)
            self.assertTrue(os.path.lexists(candidate), mutation)
            if mutation == "occupied":
                self.assertTrue((candidate / "unbound.txt").exists())

    def test_quarantine_populated_quiesce_preserves_exact_tree_until_snapshot_restore(self) -> None:
        source_sha = "a" * 40
        failed_run_id = "123456"
        failed_attempt = "2"
        recovery_run_id = "234567"
        recovery_attempt = "1"
        bundle_sha = "b" * 64
        candidate_slug = f"gha-{failed_run_id}-{failed_attempt}-{source_sha[:12]}"
        current = self.add_release("quarantine-current")
        previous = self.add_release("quarantine-previous")
        candidate = self.releases / candidate_slug
        candidate.mkdir(mode=0o755)
        (candidate / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": source_sha}) + "\n", encoding="ascii"
        )
        (candidate / "RELEASE.json").chmod(0o444)
        payload = candidate / "nested" / "evidence.txt"
        payload.parent.mkdir(mode=0o755)
        payload.write_bytes(b"preserve the populated untrusted candidate\n")
        payload.chmod(0o444)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--candidate-may-exist",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        original_pending = (self.shared / STATE_NAME).read_bytes()
        original_candidate_inode = candidate.stat().st_ino
        original_payload = payload.read_bytes()
        quarantine_root = self.shared / transaction.QUARANTINE_DIR_NAME
        receipt_path = quarantine_root / f"{candidate_slug}.json"
        quarantine_path = quarantine_root / candidate_slug
        command_args = (
            "--failed-deploy-run-id",
            failed_run_id,
            "--failed-deploy-run-attempt",
            failed_attempt,
            "--failed-deploy-source-sha",
            source_sha,
            "--recovery-run-id",
            recovery_run_id,
            "--recovery-run-attempt",
            recovery_attempt,
            "--bundle-sha",
            bundle_sha,
        )

        quarantined = self.run_transaction(
            "quarantine-populated-quiesce", *command_args
        )
        self.assertEqual(json.loads(quarantined.stdout)["phase"], "quarantined")
        receipt = json.loads(receipt_path.read_text(encoding="ascii"))
        self.assertEqual(set(receipt), transaction.QUARANTINE_RECEIPT_KEYS)
        self.assertEqual(receipt["phase"], "quarantined")
        self.assertEqual(
            receipt["service_state_before"],
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
            },
        )
        self.assertEqual(
            receipt["service_enabled_before"],
            {
                "deadlock-api": "enabled",
                "deadlock-worker": "enabled",
                "deadlock-web": "enabled",
            },
        )
        self.assertIs(receipt["timer_active_before"], True)
        self.assertEqual(receipt["timer_enabled_before"], "disabled")
        self.assertEqual(
            receipt["pending_sha256"], hashlib.sha256(original_pending).hexdigest()
        )
        self.assertEqual(receipt["failed_deploy_run_id"], failed_run_id)
        self.assertEqual(receipt["failed_deploy_run_attempt"], failed_attempt)
        self.assertEqual(receipt["failed_deploy_source_sha"], source_sha)
        self.assertEqual(receipt["recovery_run_id"], recovery_run_id)
        self.assertEqual(receipt["recovery_run_attempt"], recovery_attempt)
        self.assertFalse(candidate.exists())
        self.assertEqual(quarantine_path.stat().st_ino, original_candidate_inode)
        self.assertEqual((quarantine_path / "nested/evidence.txt").read_bytes(), original_payload)

        # JSON booleans are integers in Python; the receipt validator must
        # reject that ambiguity before changing the retained evidence.
        malformed_receipt = dict(receipt)
        malformed_receipt["candidate_file_count"] = True
        receipt_path.write_text(
            json.dumps(malformed_receipt, sort_keys=True, separators=(",", ":")),
            encoding="ascii",
        )
        malformed = self.run_transaction(
            "inspect-quarantined-quiesce", *command_args, check=False
        )
        self.assertNotEqual(malformed.returncode, 0)
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), original_pending)
        self.assertEqual(quarantine_path.stat().st_ino, original_candidate_inode)
        receipt_path.write_bytes(
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("ascii")
        )
        receipt_path.chmod(0o600)

        # A repeated exact recovery binding resumes safely. A different
        # failed attempt cannot claim or move the preserved candidate.
        replay = self.run_transaction("quarantine-populated-quiesce", *command_args)
        self.assertEqual(json.loads(replay.stdout)["phase"], "quarantined")
        wrong_binding = list(command_args)
        wrong_binding[3] = "3"
        mismatch = self.run_transaction(
            "quarantine-populated-quiesce", *wrong_binding, check=False
        )
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertEqual(quarantine_path.stat().st_ino, original_candidate_inode)
        advanced_binding = list(command_args)
        advanced_binding[9] = "2"
        advanced = self.run_transaction(
            "quarantine-populated-quiesce", *advanced_binding
        )
        self.assertEqual(json.loads(advanced.stdout)["phase"], "quarantined")
        self.assertEqual(
            json.loads(receipt_path.read_text(encoding="ascii"))["recovery_run_attempt"],
            "2",
        )
        wrong_recovery_run = list(advanced_binding)
        wrong_recovery_run[7] = "345678"
        rejected_recovery = self.run_transaction(
            "quarantine-populated-quiesce", *wrong_recovery_run, check=False
        )
        self.assertNotEqual(rejected_recovery.returncode, 0)
        stale_recovery_attempt = list(command_args)
        rejected_stale_attempt = self.run_transaction(
            "quarantine-populated-quiesce", *stale_recovery_attempt, check=False
        )
        self.assertNotEqual(rejected_stale_attempt.returncode, 0)
        command_args = tuple(advanced_binding)
        quarantined_payload = quarantine_path / "nested/evidence.txt"
        quarantined_payload.chmod(0o644)
        quarantined_payload.write_bytes(b"changed after quarantine\n")
        quarantined_payload.chmod(0o444)
        changed_tree = self.run_transaction(
            "quarantine-populated-quiesce", *command_args, check=False
        )
        self.assertNotEqual(changed_tree.returncode, 0)
        quarantined_payload.chmod(0o644)
        quarantined_payload.write_bytes(original_payload)
        quarantined_payload.chmod(0o444)

        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
            }
        )
        self.run_transaction("restore-quiesce", "--systemctl", str(systemctl))
        restored = self.run_transaction(
            "mark-quarantine-services-restored", *command_args
        )
        self.assertEqual(json.loads(restored.stdout)["phase"], "services_restored")
        pending_state = self.shared / STATE_NAME
        pending_state.write_bytes(original_pending + b" ")
        changed_pending = self.run_transaction(
            "consume-quarantined-quiesce", *command_args, check=False
        )
        self.assertNotEqual(changed_pending.returncode, 0)
        self.assertTrue(pending_state.is_file())
        pending_state.write_bytes(original_pending)
        pending_state.chmod(0o600)
        consumed = self.run_transaction("consume-quarantined-quiesce", *command_args)
        self.assertEqual(json.loads(consumed.stdout)["phase"], "receipt_consumed")
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text(encoding="ascii")),
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
            },
        )
        self.assertEqual((quarantine_path / "nested/evidence.txt").read_bytes(), original_payload)
        self.assertEqual(
            json.loads(receipt_path.read_text(encoding="ascii"))["phase"],
            "receipt_consumed",
        )
        inspected = self.run_transaction(
            "inspect-quarantined-quiesce", *command_args
        )
        inspection = json.loads(inspected.stdout)
        self.assertEqual(inspection["phase"], "receipt_consumed")
        self.assertEqual(inspection["api"], "active")
        self.assertEqual(inspection["web"], "active")

    def _create_consumed_quarantine(self, *, run_id: str, source_sha: str) -> dict[str, object]:
        failed_attempt = "1"
        candidate_slug = f"gha-{run_id}-{failed_attempt}-{source_sha[:12]}"
        current = self.add_release(f"prune-current-{run_id}")
        previous = self.add_release(f"prune-previous-{run_id}")
        candidate = self.releases / candidate_slug
        candidate.mkdir(mode=0o755)
        (candidate / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": source_sha}) + "\n", encoding="ascii"
        )
        (candidate / "RELEASE.json").chmod(0o444)
        payload = candidate / "nested" / "evidence.txt"
        payload.parent.mkdir(mode=0o755)
        payload.write_bytes(b"receipt-bound quarantine evidence\n")
        payload.chmod(0o444)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--candidate-may-exist",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=active",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        quarantine_args = (
            "--failed-deploy-run-id",
            run_id,
            "--failed-deploy-run-attempt",
            failed_attempt,
            "--failed-deploy-source-sha",
            source_sha,
            "--recovery-run-id",
            "876543",
            "--recovery-run-attempt",
            "1",
            "--bundle-sha",
            "b" * 64,
        )
        self.run_transaction("quarantine-populated-quiesce", *quarantine_args)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
            }
        )
        self.run_transaction("restore-quiesce", "--systemctl", str(systemctl))
        self.run_transaction("mark-quarantine-services-restored", *quarantine_args)
        self.run_transaction("consume-quarantined-quiesce", *quarantine_args)
        quarantine_root = self.shared / transaction.QUARANTINE_DIR_NAME
        return {
            "run_id": run_id,
            "failed_attempt": failed_attempt,
            "source_sha": source_sha,
            "candidate_slug": candidate_slug,
            "current": current,
            "previous": previous,
            "payload_bytes": b"receipt-bound quarantine evidence\n",
            "quarantine_root": quarantine_root,
            "candidate": quarantine_root / candidate_slug,
            "receipt": quarantine_root / f"{candidate_slug}.json",
            "receipt_bytes": (quarantine_root / f"{candidate_slug}.json").read_bytes(),
        }

    def _prune_consumed_quarantine(
        self,
        fixture: dict[str, object],
        *,
        failed_attempt: str | None = None,
        failed_source_sha: str | None = None,
        cleanup_run_id: str = "987654",
        cleanup_attempt: str = "1",
        cleanup_source_sha: str = "c" * 40,
        bundle_sha: str = "d" * 64,
    ) -> dict[str, object]:
        return transaction.prune_quarantined_candidate(
            self.shared / STATE_NAME,
            failed_deploy_run_id=cast(str, fixture["run_id"]),
            failed_deploy_run_attempt=(
                cast(str, fixture["failed_attempt"])
                if failed_attempt is None
                else failed_attempt
            ),
            failed_deploy_source_sha=(
                cast(str, fixture["source_sha"])
                if failed_source_sha is None
                else failed_source_sha
            ),
            cleanup_run_id=cleanup_run_id,
            cleanup_run_attempt=cleanup_attempt,
            cleanup_source_sha=cleanup_source_sha,
            bundle_sha=bundle_sha,
        )

    def test_prune_quarantined_candidate_deletes_only_consumed_target_and_replays(self) -> None:
        fixture = self._create_consumed_quarantine(
            run_id="567801", source_sha="a" * 40
        )
        candidate = cast(Path, fixture["candidate"])
        receipt = cast(Path, fixture["receipt"])
        quarantine_root = cast(Path, fixture["quarantine_root"])
        receipt_bytes = cast(bytes, fixture["receipt_bytes"])
        generation_lock_marker = self.root / "prune-wrapper-release-lock-opened"
        retained_test_lock = lock_support.create_test_lock(
            "recovery-prune-retained"
        )
        retained_test_lock.acquire(nonblocking=True)
        candidate_identity = (candidate.lstat().st_dev, candidate.lstat().st_ino)
        candidate_tree = transaction._quarantine_tree_snapshot(candidate)
        pointer_snapshot = (
            (self.app_dir / "current").readlink(),
            (self.app_dir / "previous").readlink(),
        )
        prune_intent = quarantine_root / f"{fixture['candidate_slug']}.prune.json"
        prune_stage = quarantine_root / transaction._quarantine_prune_stage_name(
            cast(str, fixture["candidate_slug"]), "567807"
        )
        try:
            generation = self.install_recovery_generation(
                release_lock_marker=generation_lock_marker,
                retained_lock_path=retained_test_lock.path,
            )
            systemctl, systemctl_log = self.write_failing_systemctl(
                "workflow-prune-wrapper-boundary"
            )
            workflow_args = self.workflow_prune_wrapper_args(
                generation,
                app_dir=self.app_dir,
                systemctl=systemctl,
            )
            wrapper_result = self.run_script(
                Path(workflow_args[0]),
                *workflow_args[1:],
                env={"PLATFORM_TEST_RELEASE_LOCK_MARKER": str(generation_lock_marker)},
                check=False,
            )

            self.assertEqual(wrapper_result.returncode, 1, wrapper_result.stderr)
            self.assertIn("class=argument", wrapper_result.stderr)
            self.assertTrue(generation_lock_marker.is_file())
            self.assertFalse(systemctl_log.exists())
            self.assertEqual(
                (candidate.lstat().st_dev, candidate.lstat().st_ino),
                candidate_identity,
            )
            self.assertEqual(transaction._quarantine_tree_snapshot(candidate), candidate_tree)
            self.assertEqual(receipt.read_bytes(), receipt_bytes)
            self.assertFalse(prune_intent.exists())
            self.assertFalse(prune_stage.exists())
            self.assertEqual(
                (
                    (self.app_dir / "current").readlink(),
                    (self.app_dir / "previous").readlink(),
                ),
                pointer_snapshot,
            )
        finally:
            retained_test_lock.cleanup()

        provider_like_release = self.add_release("provider-like-retained-release")
        provider_sentinel = provider_like_release / "provider-identity.json"
        provider_sentinel.write_text("keep provider bytes\n", encoding="ascii")
        provider_sentinel.chmod(0o444)
        provider_before = provider_sentinel.read_bytes()
        pointers_before = pointer_snapshot

        result = self._prune_consumed_quarantine(fixture)
        intent_path = quarantine_root / f"{fixture['candidate_slug']}.prune.json"
        intent = json.loads(intent_path.read_text(encoding="ascii"))
        self.assertEqual(result["phase"], "deleted")
        self.assertEqual(intent["phase"], "deleted")
        self.assertEqual(stat.S_IMODE(intent_path.stat().st_mode), 0o600)
        self.assertFalse(candidate.exists())
        self.assertFalse(
            (quarantine_root / transaction._quarantine_prune_stage_name(
                cast(str, fixture["candidate_slug"]), "987654"
            )).exists()
        )
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        self.assertEqual(provider_sentinel.read_bytes(), provider_before)
        self.assertEqual(
            (
                (self.app_dir / "current").readlink(),
                (self.app_dir / "previous").readlink(),
            ),
            pointers_before,
        )

        tombstone_before = intent_path.read_bytes()
        replay = self._prune_consumed_quarantine(fixture)
        self.assertEqual(replay["phase"], "deleted")
        self.assertEqual(intent_path.read_bytes(), tombstone_before)
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        self.assertEqual(provider_sentinel.read_bytes(), provider_before)

    def test_prune_quarantined_candidate_rejects_mismatched_receipt_pending_and_pointers(self) -> None:
        fixture = self._create_consumed_quarantine(
            run_id="567802", source_sha="e" * 40
        )
        candidate = cast(Path, fixture["candidate"])
        receipt = cast(Path, fixture["receipt"])
        receipt_bytes = cast(bytes, fixture["receipt_bytes"])
        evidence = candidate / "nested" / "evidence.txt"

        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture, failed_attempt="2")
        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture, failed_source_sha="f" * 40)
        self.assertTrue(evidence.is_file())
        self.assertEqual(receipt.read_bytes(), receipt_bytes)

        intent_path = cast(Path, fixture["quarantine_root"]) / f"{fixture['candidate_slug']}.prune.json"
        with (
            mock.patch.object(
                transaction,
                "_rename_noreplace",
                side_effect=transaction.TransactionError("simulated stop before staging"),
            ),
            self.assertRaisesRegex(transaction.TransactionError, "simulated stop before staging"),
        ):
            self._prune_consumed_quarantine(fixture)
        planned_intent = intent_path.read_bytes()
        changed_intent = json.loads(planned_intent.decode("ascii"))
        changed_intent["candidate_file_count"] += 1
        intent_path.write_text(
            json.dumps(changed_intent, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="ascii",
        )
        intent_path.chmod(0o600)
        with self.assertRaisesRegex(
            transaction.TransactionError, "U/F intent binding changed"
        ):
            self._prune_consumed_quarantine(fixture)
        self.assertTrue(candidate.is_dir())
        self.assertTrue(evidence.is_file())
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        intent_path.write_bytes(planned_intent)
        intent_path.chmod(0o600)

        consumed_receipt = json.loads(receipt_bytes.decode("ascii"))
        consumed_receipt["phase"] = "services_restored"
        receipt.write_text(
            json.dumps(consumed_receipt, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="ascii",
        )
        receipt.chmod(0o600)
        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture)
        self.assertTrue(evidence.is_file())
        receipt.write_bytes(receipt_bytes)
        receipt.chmod(0o600)

        pending = self.shared / ".migration-state.json"
        pending.write_text("pending\n", encoding="ascii")
        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture)
        pending.unlink()

        replacement = self.add_release("prune-pointer-replacement")
        current_pointer = self.app_dir / "current"
        current_pointer.unlink()
        current_pointer.symlink_to(replacement)
        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture)
        self.assertTrue(evidence.is_file())
        current_pointer.unlink()
        current_pointer.symlink_to(cast(Path, fixture["current"]))

        receipt.write_bytes(b"{\"phase\":\"receipt_consumed\",\n")
        receipt.chmod(0o600)
        with self.assertRaises(transaction.TransactionError):
            self._prune_consumed_quarantine(fixture)
        self.assertTrue(evidence.is_file())
        receipt.write_bytes(receipt_bytes)
        receipt.chmod(0o600)

        outside = self.root / "prune-symlink-target.txt"
        outside.write_bytes(b"outside bytes stay untouched\n")
        outside.chmod(0o444)
        evidence.unlink()
        evidence.symlink_to(outside)
        with self.assertRaisesRegex(transaction.TransactionError, "special file"):
            self._prune_consumed_quarantine(fixture)
        self.assertEqual(outside.read_bytes(), b"outside bytes stay untouched\n")
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        evidence.unlink()
        evidence.write_bytes(cast(bytes, fixture["payload_bytes"]))
        evidence.chmod(0o444)

    def test_prune_quarantined_candidate_refuses_tree_change_before_first_unlink(self) -> None:
        fixture = self._create_consumed_quarantine(
            run_id="567803", source_sha="1" * 40
        )
        receipt = cast(Path, fixture["receipt"])
        receipt_bytes = cast(bytes, fixture["receipt_bytes"])
        candidate = cast(Path, fixture["candidate"])
        stage = cast(
            Path,
            cast(Path, fixture["quarantine_root"])
            / transaction._quarantine_prune_stage_name(
                cast(str, fixture["candidate_slug"]), "987654"
            ),
        )
        evidence = candidate / "nested" / "evidence.txt"
        original_rename = transaction._rename_noreplace

        def rename_then_mutate(source: Path, destination: Path) -> None:
            original_rename(source, destination)
            staged_evidence = destination / "nested" / "evidence.txt"
            staged_evidence.chmod(0o644)
            staged_evidence.write_bytes(b"modified after durable intent\n")
            staged_evidence.chmod(0o444)

        with (
            mock.patch.object(transaction, "_rename_noreplace", side_effect=rename_then_mutate),
            self.assertRaisesRegex(transaction.TransactionError, "differs from consumed receipt"),
        ):
            self._prune_consumed_quarantine(fixture)
        intent_path = cast(Path, fixture["quarantine_root"]) / f"{fixture['candidate_slug']}.prune.json"
        intent = json.loads(intent_path.read_text(encoding="ascii"))
        self.assertEqual(intent["phase"], "planned")
        self.assertFalse(candidate.exists())
        self.assertEqual(stage.stat().st_ino, intent["quarantine_ino"])
        self.assertEqual((stage / "nested" / "evidence.txt").read_bytes(), b"modified after durable intent\n")
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        self.assertFalse(evidence.exists())
        with self.assertRaisesRegex(transaction.TransactionError, "U/F intent binding changed"):
            self._prune_consumed_quarantine(fixture, cleanup_source_sha="0" * 40)
        self.assertEqual(stage.stat().st_ino, intent["quarantine_ino"])

        staged_evidence = stage / "nested" / "evidence.txt"
        staged_evidence.chmod(0o644)
        staged_evidence.write_bytes(cast(bytes, fixture["payload_bytes"]))
        staged_evidence.chmod(0o444)
        result = self._prune_consumed_quarantine(fixture)
        self.assertEqual(result["phase"], "deleted")
        self.assertEqual(receipt.read_bytes(), receipt_bytes)

    def test_prune_quarantined_candidate_resumes_interrupted_same_inode_delete(self) -> None:
        fixture = self._create_consumed_quarantine(
            run_id="567804", source_sha="2" * 40
        )
        receipt = cast(Path, fixture["receipt"])
        receipt_bytes = cast(bytes, fixture["receipt_bytes"])
        root = cast(Path, fixture["quarantine_root"])
        stage = root / transaction._quarantine_prune_stage_name(
            cast(str, fixture["candidate_slug"]), "987654"
        )
        original_inode: int | None = None

        def interrupt_after_one_unlink(_root: Path, staged: Path, _intent: dict[str, object]) -> None:
            nonlocal original_inode
            original_inode = staged.stat().st_ino
            (staged / "nested" / "evidence.txt").unlink()
            raise transaction.TransactionError("simulated interruption after first unlink")

        with mock.patch.object(
            transaction,
            "_quarantine_prune_delete_stage",
            side_effect=interrupt_after_one_unlink,
        ):
            with self.assertRaisesRegex(transaction.TransactionError, "simulated interruption"):
                self._prune_consumed_quarantine(fixture)
        intent_path = root / f"{fixture['candidate_slug']}.prune.json"
        self.assertEqual(json.loads(intent_path.read_text(encoding="ascii"))["phase"], "deleting")
        self.assertEqual(stage.stat().st_ino, original_inode)
        self.assertFalse((stage / "nested" / "evidence.txt").exists())
        self.assertEqual(receipt.read_bytes(), receipt_bytes)

        result = self._prune_consumed_quarantine(fixture, cleanup_attempt="2")
        self.assertEqual(result["phase"], "deleted")
        self.assertEqual(result["cleanup_run_attempt"], "2")
        self.assertFalse(stage.exists())
        self.assertEqual(receipt.read_bytes(), receipt_bytes)
        tombstone_before = intent_path.read_bytes()
        replay = self._prune_consumed_quarantine(fixture, cleanup_attempt="2")
        self.assertEqual(replay["phase"], "deleted")
        self.assertEqual(replay["cleanup_run_attempt"], "2")
        self.assertEqual(intent_path.read_bytes(), tombstone_before)

    def test_quarantine_prune_mount_and_cross_device_guards_fail_closed(self) -> None:
        candidate = self.releases / "quarantine-prune-mountpoint"
        candidate.mkdir(mode=0o755)
        nested = candidate / "nested-mount"
        nested.mkdir(mode=0o755)
        mountinfo = self.root / "mountinfo-fixture"
        mountinfo.write_text(
            f"42 1 0:42 / {nested} rw - ext4 /dev/test rw\n", encoding="ascii"
        )
        with self.assertRaisesRegex(transaction.TransactionError, "contains a mountpoint"):
            transaction._quarantine_assert_no_mounts(candidate, mountinfo_path=mountinfo)

        requested_reads: list[int] = []

        def bounded_mountinfo_read(_descriptor: int, amount: int) -> bytes:
            requested_reads.append(amount)
            return b"x" * amount

        with mock.patch.object(transaction.os, "read", side_effect=bounded_mountinfo_read):
            with self.assertRaisesRegex(transaction.TransactionError, "exceeds its bound"):
                transaction._quarantine_assert_no_mounts(
                    candidate, mountinfo_path=mountinfo
                )
        self.assertEqual(sum(requested_reads), 16 * 1024 * 1024 + 1)
        self.assertEqual(requested_reads[-1], 1)

        payload = candidate / "payload.bin"
        payload.write_bytes(b"cross device")
        metadata = payload.stat()

        class CrossDeviceEntry:
            path = str(payload)

            @staticmethod
            def stat(*, follow_symlinks: bool) -> os.stat_result:
                return os.stat_result(
                    (
                        metadata.st_mode,
                        metadata.st_ino,
                        metadata.st_dev + 1,
                        metadata.st_nlink,
                        metadata.st_uid,
                        metadata.st_gid,
                        metadata.st_size,
                        metadata.st_atime,
                        metadata.st_mtime,
                        metadata.st_ctime,
                    )
                )

        with mock.patch.object(transaction.os, "scandir", return_value=[CrossDeviceEntry()]):
            with self.assertRaisesRegex(transaction.TransactionError, "crosses filesystems"):
                transaction._quarantine_tree_snapshot(candidate)
        self.assertEqual(payload.read_bytes(), b"cross device")

    def test_quarantine_populated_quiesce_rejects_collision_and_pointer_change(self) -> None:
        source_sha = "c" * 40
        candidate_slug = f"gha-345678-1-{source_sha[:12]}"
        current = self.add_release("quarantine-negative-current")
        candidate = self.releases / candidate_slug
        candidate.mkdir(mode=0o755)
        (candidate / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": source_sha}) + "\n", encoding="ascii"
        )
        (candidate / "RELEASE.json").chmod(0o444)
        evidence = candidate / "payload.bin"
        evidence.write_bytes(b"retain")
        evidence.chmod(0o444)
        (self.app_dir / "current").symlink_to(current)
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--candidate-may-exist",
            "--service-state",
            "deadlock-api=inactive",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
        )
        command_args = (
            "--failed-deploy-run-id",
            "345678",
            "--failed-deploy-run-attempt",
            "1",
            "--failed-deploy-source-sha",
            source_sha,
            "--recovery-run-id",
            "456789",
            "--recovery-run-attempt",
            "1",
            "--bundle-sha",
            "d" * 64,
        )
        quarantine_root = self.shared / transaction.QUARANTINE_DIR_NAME
        release_record = candidate / "RELEASE.json"
        release_record.chmod(0o644)
        release_record.write_text(
            json.dumps({"source_git_commit": "e" * 40}) + "\n",
            encoding="ascii",
        )
        release_record.chmod(0o444)
        source_mismatch = self.run_transaction(
            "quarantine-populated-quiesce", *command_args, check=False
        )
        self.assertNotEqual(source_mismatch.returncode, 0)
        self.assertFalse(quarantine_root.exists())
        self.assertTrue(candidate.is_dir())
        self.assertTrue((self.shared / STATE_NAME).is_file())
        release_record.chmod(0o644)
        release_record.write_text(
            json.dumps({"source_git_commit": source_sha}) + "\n",
            encoding="ascii",
        )
        release_record.chmod(0o444)
        quarantine_root.mkdir(mode=0o700)
        collision = quarantine_root / candidate_slug
        collision.mkdir(mode=0o700)
        before_pending = (self.shared / STATE_NAME).read_bytes()
        result = self.run_transaction(
            "quarantine-populated-quiesce", *command_args, check=False
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(evidence.read_bytes(), b"retain")
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), before_pending)

        collision.rmdir()
        self.run_transaction("quarantine-populated-quiesce", *command_args)
        changed_current = self.add_release("quarantine-negative-replacement-current")
        (self.app_dir / "current").unlink()
        (self.app_dir / "current").symlink_to(changed_current)
        mark = self.run_transaction(
            "mark-quarantine-services-restored", *command_args, check=False
        )
        self.assertNotEqual(mark.returncode, 0)
        self.assertTrue((quarantine_root / candidate_slug / "payload.bin").exists())
        self.assertTrue((self.shared / STATE_NAME).is_file())

    def test_quarantine_tree_scan_rejects_unsafe_entries_and_enforces_bounds(self) -> None:
        candidate = self.releases / "quarantine-tree-boundary"
        candidate.mkdir(mode=0o755)
        release_file = candidate / "RELEASE.json"
        release_file.write_text(
            json.dumps({"source_git_commit": "e" * 40}) + "\n", encoding="ascii"
        )
        release_file.chmod(0o444)
        target = self.root / "outside-evidence.txt"
        target.write_text("do not follow or modify this target\n", encoding="ascii")
        target.chmod(0o444)
        link = candidate / "linked-evidence.txt"
        link.symlink_to(target)
        with self.assertRaisesRegex(transaction.TransactionError, "special file"):
            transaction._quarantine_tree_snapshot(candidate)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_text(encoding="ascii"), "do not follow or modify this target\n")
        link.unlink()

        hardlink = candidate / "hardlinked-evidence.txt"
        hardlink.hardlink_to(target)
        with self.assertRaisesRegex(transaction.TransactionError, "hard link"):
            transaction._quarantine_tree_snapshot(candidate)
        self.assertTrue(hardlink.exists())
        self.assertEqual(target.read_text(encoding="ascii"), "do not follow or modify this target\n")
        hardlink.unlink()

        special = candidate / "special-entry"
        os.mkfifo(special)
        with self.assertRaisesRegex(transaction.TransactionError, "special file"):
            transaction._quarantine_tree_snapshot(candidate)
        self.assertTrue(special.exists())
        special.unlink()

        with mock.patch.object(transaction, "QUARANTINE_MAX_ENTRIES", 0):
            with self.assertRaisesRegex(transaction.TransactionError, "evidence limits"):
                transaction._quarantine_tree_snapshot(candidate)
        with mock.patch.object(transaction, "QUARANTINE_MAX_BYTES", 1):
            with self.assertRaisesRegex(transaction.TransactionError, "evidence limits"):
                transaction._quarantine_tree_snapshot(candidate)
        self.assertEqual(
            release_file.read_text(encoding="ascii"),
            json.dumps({"source_git_commit": "e" * 40}) + "\n",
        )

        source_sha = "f" * 40
        candidate_slug = f"gha-678901-1-{source_sha[:12]}"
        transaction_candidate = self.releases / candidate_slug
        transaction_candidate.mkdir(mode=0o755)
        transaction_release = transaction_candidate / "RELEASE.json"
        transaction_release.write_text(
            json.dumps({"source_git_commit": source_sha}) + "\n", encoding="ascii"
        )
        transaction_release.chmod(0o444)
        unsafe_link = transaction_candidate / "linked-evidence.txt"
        unsafe_link.symlink_to(target)
        current = self.add_release("quarantine-tree-current")
        (self.app_dir / "current").symlink_to(current)
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(transaction_candidate),
            "--candidate-may-exist",
            "--service-state",
            "deadlock-api=inactive",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
        )
        pending_before = (self.shared / STATE_NAME).read_bytes()
        rejected = self.run_transaction(
            "quarantine-populated-quiesce",
            "--failed-deploy-run-id",
            "678901",
            "--failed-deploy-run-attempt",
            "1",
            "--failed-deploy-source-sha",
            source_sha,
            "--recovery-run-id",
            "789012",
            "--recovery-run-attempt",
            "1",
            "--bundle-sha",
            "d" * 64,
            check=False,
        )
        self.assertNotEqual(rejected.returncode, 0)
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), pending_before)
        self.assertTrue(transaction_candidate.is_dir())
        self.assertTrue(unsafe_link.is_symlink())
        self.assertEqual(target.read_text(encoding="ascii"), "do not follow or modify this target\n")
        self.assertFalse(
            (self.shared / transaction.QUARANTINE_DIR_NAME / candidate_slug).exists()
        )

    def test_recursive_release_cleanup_validates_complete_tree_before_delete(self) -> None:
        for mutation in ("hardlink", "symlink", "special"):
            with self.subTest(mutation=mutation):
                tree = self.root / f"unsafe-cleanup-{mutation}"
                tree.mkdir(mode=0o700)
                safe_file = tree / "safe.txt"
                safe_file.write_text("retained", encoding="ascii")
                safe_file.chmod(0o600)
                if mutation == "hardlink":
                    outside = self.root / "outside-hardlink"
                    outside.write_text("outside", encoding="ascii")
                    outside.chmod(0o600)
                    (tree / "linked.txt").hardlink_to(outside)
                elif mutation == "symlink":
                    (tree / "linked.txt").symlink_to(safe_file)
                else:
                    os.mkfifo(tree / "special")

                with self.assertRaises(transaction.TransactionError):
                    transaction._remove_tree(tree)
                self.assertTrue(tree.exists())
                self.assertTrue(safe_file.exists())
                if mutation == "hardlink":
                    self.assertTrue((self.root / "outside-hardlink").exists())
                elif mutation == "symlink":
                    self.assertTrue((tree / "linked.txt").is_symlink())
                else:
                    self.assertTrue((tree / "special").exists())

    def test_recursive_candidate_cleanup_allows_only_service_owned_web_cache(self) -> None:
        with mock.patch.object(
            transaction, "_run_systemctl", return_value="control-group"
        ) as read_kill_mode:
            transaction._require_web_unit_control_group("/usr/bin/systemctl")
        read_kill_mode.assert_called_once_with(
            "/usr/bin/systemctl",
            "show",
            "--property=KillMode",
            "--value",
            "deadlock-web.service",
        )
        with mock.patch.object(transaction, "_run_systemctl", return_value="process"):
            with self.assertRaisesRegex(
                transaction.TransactionError, "process containment is unsafe"
            ):
                transaction._require_web_unit_control_group("/usr/bin/systemctl")

        if os.geteuid() == 0:
            service_account = pwd.getpwnam("nobody")
            service_uid = service_account.pw_uid
            service_gid = service_account.pw_gid
        else:
            service_uid = os.geteuid()
            service_gid = os.getegid()
        self.assertGreater(service_uid, 0)
        self.assertGreater(service_gid, 0)

        def make_tree(label: str) -> tuple[Path, Path, Path]:
            tree = self.root / f"candidate-cache-{label}"
            tree.mkdir(mode=0o700)
            cache = tree / transaction.WEB_CACHE_RELATIVE_PATH
            cache.mkdir(parents=True, mode=0o750)
            nested = cache / "nested"
            nested.mkdir(mode=0o750)
            file = nested / "generated.txt"
            file.write_text("generated cache data\n", encoding="ascii")
            cache.chmod(0o750)
            nested.chmod(0o750)
            file.chmod(0o640)
            if os.geteuid() == 0:
                for path in (cache, nested, file):
                    os.chown(path, service_uid, service_gid)
            return tree, cache, file

        tree, cache, generated = make_tree("positive")
        with self.assertRaisesRegex(
            transaction.TransactionError,
            "requires verified legacy restoration",
        ):
            transaction._cleanup_recovered_install(
                self.root / "operation.json",
                {
                    "shared": self.root / "shared",
                    "peer_path": self.root / "peer",
                    "candidate_path": tree,
                    "peer_before": None,
                    "phase": "recovery-restored",
                    "operation": "install",
                },
            )
        self.assertTrue(tree.exists())
        real_rmtree = transaction.shutil.rmtree

        def remove_after_mode_check(path: str | bytes | os.PathLike[str], *args, **kwargs) -> None:
            quarantine_cache = Path(path) / transaction.WEB_CACHE_RELATIVE_PATH
            self.assertEqual(stat.S_IMODE(quarantine_cache.stat().st_mode), 0o750)
            self.assertEqual(
                stat.S_IMODE((quarantine_cache / "nested").stat().st_mode),
                0o750,
            )
            self.assertEqual(
                stat.S_IMODE((quarantine_cache / "nested/generated.txt").stat().st_mode),
                0o640,
            )
            real_rmtree(path, *args, **kwargs)

        with mock.patch.object(
            transaction.shutil, "rmtree", side_effect=remove_after_mode_check
        ):
            transaction._remove_tree(
                tree,
                service_owned_cache=(cache, service_uid, service_gid),
            )
        self.assertFalse(tree.exists())
        self.assertFalse(generated.exists())

        for mutation in (
            "wrong-owner",
            "nonroot-sibling",
            "symlink",
            "hardlink",
            "group-writable",
            "special-file",
        ):
            with self.subTest(mutation=mutation):
                tree, cache, generated = make_tree(mutation)
                expected_owner = (service_uid, service_gid)
                if mutation == "wrong-owner":
                    expected_owner = (service_uid + 1, service_gid + 1)
                elif mutation == "nonroot-sibling":
                    sibling = tree / "outside-cache" / "generated.txt"
                    sibling.parent.mkdir(mode=0o755)
                    sibling.write_text("outside cache\n", encoding="ascii")
                    if os.geteuid() == 0:
                        os.chown(sibling, service_uid, service_gid)
                elif mutation == "symlink":
                    target = self.root / "external-cache-target"
                    target.mkdir(exist_ok=True)
                    link = cache / "link"
                    link.symlink_to(target, target_is_directory=True)
                    if os.geteuid() == 0:
                        os.chown(link, service_uid, service_gid, follow_symlinks=False)
                elif mutation == "hardlink":
                    os.link(generated, cache / "duplicate.txt")
                elif mutation == "group-writable":
                    generated.chmod(0o660)
                else:
                    fifo = cache / "special"
                    os.mkfifo(fifo, 0o640)
                    if os.geteuid() == 0:
                        os.chown(fifo, service_uid, service_gid)

                with self.assertRaises(transaction.TransactionError):
                    transaction._remove_tree(
                        tree,
                        service_owned_cache=(cache, *expected_owner),
                    )
                self.assertTrue(tree.exists())
                self.assertTrue(generated.exists())

    def test_legacy_restore_marker_requires_loaded_control_group_for_cache(self) -> None:
        _current, _previous, candidate = self.prepare_install_state()
        cache = candidate / transaction.WEB_CACHE_RELATIVE_PATH
        cache.mkdir(parents=True, mode=0o750)
        record = transaction._load_record(self.shared / STATE_NAME)
        record["phase"] = "recovery-restored"
        transaction._write_record(
            self.shared / STATE_NAME,
            transaction._record_for_write(record),
            creating=False,
        )
        with (
            mock.patch.object(transaction, "_validate_legacy_liveqa_recovery"),
            mock.patch.object(transaction, "_run_systemctl") as run_systemctl,
        ):
            with self.assertRaisesRegex(
                transaction.TransactionError, "profile cache purge proof"
            ):
                transaction.restore_legacy_services(
                    self.shared / STATE_NAME,
                    systemctl="/usr/bin/systemctl",
                )
        run_systemctl.assert_not_called()

        purge_python = self.prepare_wrapper_cache_purge(candidate)
        purge = self.run_transaction(
            "purge-legacy-profile-access-cache", check=False
        )
        self.assertEqual(purge.returncode, 0, purge.stderr)
        if purge_python is not None:
            original = purge_python["original"]
            python_path = cast(Path, purge_python["path"])
            python_path.unlink(missing_ok=True)
            if original is not None:
                kind, value, mode = original
                if kind == "symlink":
                    python_path.symlink_to(cast(str, value))
                else:
                    python_path.write_bytes(cast(bytes, value))
                    python_path.chmod(cast(int, mode))
        enabled = cast(dict[str, str], record["service_enabled_before"])
        service_state = cast(dict[str, str], record["service_state_before"])
        with (
            mock.patch.object(transaction, "_validate_legacy_liveqa_recovery"),
            mock.patch.object(transaction, "_run_systemctl", return_value="process") as run_systemctl,
            mock.patch.object(
                transaction,
                "_read_systemctl_enabled",
                side_effect=lambda _systemctl, unit: (
                    cast(str, record["timer_enabled_before"])
                    if unit == "deadlock-cloudflare-ips.timer"
                    else enabled[unit]
                ),
            ),
            mock.patch.object(
                transaction,
                "_read_systemctl_state",
                side_effect=lambda _systemctl, unit: (
                    "active" if unit.endswith(".timer") else service_state[unit]
                ),
            ),
        ):
            transaction.restore_legacy_services(
                self.shared / STATE_NAME,
                systemctl="/usr/bin/systemctl",
            )
        self.assertGreater(run_systemctl.call_count, 0)
        receipt_before = (self.shared / STATE_NAME).read_bytes()

        with (
            mock.patch.object(transaction, "_validate_legacy_liveqa_recovery"),
            mock.patch.object(transaction, "_verify_legacy_readiness"),
            mock.patch.object(
                transaction,
                "_read_systemctl_enabled",
                side_effect=lambda _systemctl, unit: (
                    cast(str, record["timer_enabled_before"])
                    if unit == "deadlock-cloudflare-ips.timer"
                    else enabled[unit]
                ),
            ),
            mock.patch.object(
                transaction,
                "_read_systemctl_state",
                side_effect=lambda _systemctl, unit: (
                    "active" if unit.endswith(".timer") else service_state[unit]
                ),
            ),
            mock.patch.object(transaction, "_run_systemctl", return_value="process"),
        ):
            with self.assertRaisesRegex(
                transaction.TransactionError, "process containment is unsafe"
            ):
                transaction.mark_legacy_services_restored(
                    self.shared / STATE_NAME,
                    systemctl="/usr/bin/systemctl",
                )

        self.assertEqual((self.shared / STATE_NAME).read_bytes(), receipt_before)
        self.assertEqual(self.state_phase(), "recovery-restored")
        self.assertTrue(cache.is_dir())

    def test_recursive_release_cleanup_unlinks_allowed_symlink_without_chmod_target(self) -> None:
        tree = self.root / "cleanup-venv-symlink"
        tree.mkdir(mode=0o700)
        outside = self.root / "external-venv-target"
        outside.mkdir(mode=0o555)
        (outside / "marker").write_text("must remain", encoding="ascii")
        link = tree / "lib64"
        link.symlink_to(outside, target_is_directory=True)
        before_mode = stat.S_IMODE(outside.stat().st_mode)

        transaction._remove_tree(tree, allowed_symlink_roots=(tree,))

        self.assertFalse(tree.exists())
        self.assertFalse(link.exists())
        self.assertTrue(outside.exists())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), before_mode)
        self.assertEqual((outside / "marker").read_text(encoding="ascii"), "must remain")

    def test_recursive_release_cleanup_quarantines_only_rechecked_inode(self) -> None:
        tree = self.root / "cleanup-race"
        tree.mkdir(mode=0o700)
        (tree / "original.txt").write_text("original", encoding="ascii")
        (tree / "original.txt").chmod(0o600)
        replacement = self.root / "cleanup-race-original"
        real_rename = os.rename

        def replace_before_quarantine(source: str | bytes | os.PathLike[str], destination: str | bytes | os.PathLike[str]) -> None:
            if Path(source) == tree:
                real_rename(source, replacement)
                tree.mkdir(mode=0o700)
                marker = tree / "replacement.txt"
                marker.write_text("replacement", encoding="ascii")
                marker.chmod(0o600)
            real_rename(source, destination)

        with mock.patch.object(transaction.os, "rename", side_effect=replace_before_quarantine):
            with self.assertRaises(transaction.TransactionError):
                transaction._remove_tree(tree)
        self.assertTrue(replacement.exists())
        self.assertTrue(tree.exists())
        self.assertTrue((tree / "replacement.txt").exists())

    def test_recursive_release_cleanup_partial_delete_is_retained_and_retryable(self) -> None:
        tree = self.root / "cleanup-partial"
        tree.mkdir(mode=0o700)
        first = tree / "first.txt"
        second = tree / "second.txt"
        first.write_text("first", encoding="ascii")
        second.write_text("second", encoding="ascii")
        for path in (first, second):
            path.chmod(0o600)
        outside = self.root / "cleanup-outside"
        outside.write_text("must remain", encoding="ascii")
        outside.chmod(0o600)
        real_rmtree = transaction.shutil.rmtree

        def partial_delete(path: str | bytes | os.PathLike[str], *args, **kwargs) -> None:
            quarantined_first = Path(path) / first.name
            quarantined_first.unlink()
            raise OSError("injected partial cleanup failure")

        with mock.patch.object(transaction.shutil, "rmtree", side_effect=partial_delete):
            with self.assertRaises(transaction.TransactionError):
                transaction._remove_tree(tree)
        # The failed quarantine is put back under its original receipt-bound
        # name, while unrelated paths remain untouched and cleanup can retry.
        self.assertTrue(tree.exists())
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertEqual(outside.read_text(encoding="ascii"), "must remain")
        with mock.patch.object(transaction.shutil, "rmtree", wraps=real_rmtree):
            transaction._remove_tree(tree)
        self.assertFalse(tree.exists())
        self.assertTrue(outside.exists())

    def test_abort_quiesce_retains_unbound_temporary_directory(self) -> None:
        current = self.add_release("abort-temp-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.releases / "abort-temp-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "inactive",
        )
        temporary = self.shared / f".venv-install-{candidate.name}.0000"
        temporary.mkdir(mode=0o700)
        marker = temporary / "unbound.txt"
        marker.write_text("must remain", encoding="ascii")
        marker.chmod(0o600)

        result = self.run_script(
            TRANSACTION_TOOL,
            "abort-quiesce",
            "--state",
            str(self.shared / STATE_NAME),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(marker.exists())

    def test_abort_quiesce_empty_candidate_and_mutable_wrapper_cleanup(self) -> None:
        current = self.add_release("abort-empty-current")
        (self.app_dir / "current").symlink_to(current)
        candidate = self.releases / "abort-empty-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "inactive",
        )
        candidate.mkdir()
        result = self.run_script(
            TRANSACTION_TOOL,
            "abort-quiesce",
            "--state",
            str(self.shared / STATE_NAME),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())

        self.tearDown()
        self.setUp()
        current = self.add_release("abort-mutable-current")
        (self.app_dir / "current").symlink_to(current)
        self.add_runtime_stubs(current)
        self.add_fake_venv(self.shared / "venv", marker="mutable-abort")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        candidate = self.releases / "abort-mutable-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "inactive",
        )
        candidate.mkdir()
        self.prepare_wrapper_cache_purge(current)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="mutable-abort"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())

        self.tearDown()
        self.setUp()
        current = self.add_release("abort-mutable-occupied-current")
        (self.app_dir / "current").symlink_to(current)
        self.add_runtime_stubs(current)
        self.add_fake_venv(self.shared / "venv", marker="mutable-occupied")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        candidate = self.releases / "abort-mutable-occupied-candidate"
        self.run_transaction(
            "prepare-quiesce",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "inactive",
        )
        candidate.mkdir()
        marker = candidate / "unbound.txt"
        marker.write_text("retain me")
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="mutable-occupied"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(marker.exists())
        self.assertIn("restart deadlock-api", (self.root / "systemctl.log").read_text())

    def test_immutable_recovery_wrapper_rejects_incomplete_two_pointer_snapshot_before_systemd(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("two-pointer-current")
        previous = self.add_release("two-pointer-previous")
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_current_control_helper_bombs(current)
        candidate = self.create_wrapper_transaction(current, previous, "two-pointer")
        systemctl, systemctl_log = self.write_failing_systemctl("two-pointer")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(systemctl_log.exists())
        self.assertTrue((self.shared / STATE_NAME).is_file())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        self.assertTrue(candidate.is_dir())
        self.assertFalse((self.root / "current-helper-used").exists())

    def test_immutable_recovery_wrapper_reports_real_capture_transaction_failure(self) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("capture-failure-current")
        previous = self.add_release("capture-failure-previous")
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_bound_release_tools(current)
        candidate = self.create_wrapper_transaction(
            current, previous, "capture-failure", complete_snapshot=True
        )
        systemctl, systemctl_log = self.write_failing_systemctl(
            "capture-failure", exit_code=4
        )

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "RECOVERY_CHECK schema=1 status=failed check=capture_transaction",
            result.stderr,
        )
        self.assertIn(
            "RELEASE_RUNTIME schema=1 status=failed class=systemd_state",
            result.stderr,
        )
        self.assertTrue(systemctl_log.exists())
        self.assertTrue((self.shared / STATE_NAME).is_file())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertTrue(candidate.exists())

    def test_immutable_recovery_wrapper_two_pointer_uses_bound_data_helpers(self) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("upgrade-current")
        previous = self.add_release("upgrade-previous")
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_bound_release_tools(current)
        venv = self.shared / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\nexit 0\n",
            encoding="utf-8",
        )
        (venv / "bin" / "python").chmod(0o755)
        (venv / "deps-version").write_text("unchanged\n", encoding="ascii")
        candidate = self.create_wrapper_transaction(
            current, previous, "upgrade", complete_snapshot=True
        )
        # The immutable helper must use the supplied control-plane systemctl
        # boundary; a release-specific control helper is only digest-read.
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "inactive",
                "deadlock-worker.service": "inactive",
                "deadlock-web.service": "inactive",
            }
        )

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "current-helper-used").exists())
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        self.assertFalse(candidate.exists())

    def test_immutable_recovery_wrapper_retains_receipt_on_systemctl_rc4_or_timeout(
        self,
    ) -> None:
        for index, (exit_code, label) in enumerate(((4, "rc4"), (124, "timeout"))):
            if index:
                self.tearDown()
                self.setUp()
            with self.subTest(exit_code=exit_code):
                generation = self.install_recovery_generation()
                current = self.add_release(f"{label}-current")
                previous = self.add_release(f"{label}-previous")
                (self.app_dir / "current").symlink_to(current)
                (self.app_dir / "previous").symlink_to(previous)
                self.add_bound_release_tools(current)
                venv = self.shared / "venv"
                (venv / "bin").mkdir(parents=True)
                (venv / "bin" / "python").write_text(
                    "#!/usr/bin/env bash\nset -euo pipefail\nexit 0\n",
                    encoding="utf-8",
                )
                (venv / "bin" / "python").chmod(0o755)
                (venv / "deps-version").write_text("unchanged\n", encoding="ascii")
                candidate = self.create_wrapper_transaction(
                    current, previous, label, complete_snapshot=True
                )
                good_systemctl = self.write_stateful_systemctl(
                    {
                        "deadlock-api.service": "inactive",
                        "deadlock-worker.service": "inactive",
                        "deadlock-web.service": "inactive",
                    }
                )
                receipt = self.shared / ".release-systemd-state.json"
                self.run_script(
                    SYSTEMD_STATE_TOOL,
                    "capture-transaction",
                    "--state",
                    str(receipt),
                    "--transaction",
                    str(self.shared / STATE_NAME),
                    "--app-dir",
                    str(self.app_dir),
                    "--helper-release",
                    str(current),
                    "--require-helper-manifest",
                    "--systemctl",
                    str(good_systemctl),
                )
                bad_systemctl, systemctl_log = self.write_failing_systemctl(
                    label, exit_code=exit_code
                )
                result = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(bad_systemctl),
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0)
                private_contexts = [
                    json.loads(line.removeprefix("RUNTIME_PRIVATE_CONTEXT "))
                    for line in result.stderr.splitlines()
                    if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
                ]
                self.assertEqual(len(private_contexts), 1)
                self.assertEqual(private_contexts[0]["component"], "systemd_units")
                self.assertEqual(private_contexts[0]["returncode"], exit_code)
                self.assertTrue(systemctl_log.exists())
                self.assertTrue(
                    receipt.exists(),
                    f"rc={exit_code} must not clear the systemd receipt",
                )
                self.assertTrue(
                    (self.shared / STATE_NAME).exists(),
                    f"rc={exit_code} must retain the transaction for an immutable retry",
                )
                self.assertTrue(candidate.exists())

        fixture = type(self)(self._testMethodName)
        fixture.setUp()
        try:
            fixture._assert_cloudflare_pending_guard_preflight_replay()
        finally:
            fixture.tearDown()

    def _run_cloudflare_recovery_exit_trap(
        self,
        *,
        systemctl: Path,
        evidence_path: Path,
        evidence_id: str,
        attempt_nonce: str,
        operation_id: str,
        transaction_sha: str,
        receipt_sha: str,
        invocation_id: str,
    ) -> subprocess.CompletedProcess[str]:
        wrapper_source = RECOVERY_WRAPPER.read_text(encoding="utf-8")
        start = wrapper_source.index("platform_release_recovery_exit() {")
        end = wrapper_source.index("\ntrap platform_release_recovery_exit EXIT", start)
        exit_function = wrapper_source[start:end]
        harness = "\n".join(
            (
                f"SYSTEMCTL_BIN={shlex.quote(str(systemctl))}",
                "CLOUDFLARE_PENDING_RESET_ATTEMPTED=1",
                f"CLOUDFLARE_PENDING_RESET_EVIDENCE_PATH={shlex.quote(str(evidence_path))}",
                f"CLOUDFLARE_PENDING_RESET_ATTEMPT_NONCE={shlex.quote(attempt_nonce)}",
                f"CLOUDFLARE_PENDING_RESET_EVIDENCE_ID={shlex.quote(evidence_id)}",
                f"CLOUDFLARE_PENDING_RESET_TX_SHA256={shlex.quote(transaction_sha)}",
                f"CLOUDFLARE_PENDING_RESET_RECEIPT_SHA256={shlex.quote(receipt_sha)}",
                f"CLOUDFLARE_PENDING_RESET_INVOCATION_ID={shlex.quote(invocation_id)}",
                f"operation_id={shlex.quote(operation_id)}",
                f"source_sha={shlex.quote(systemd_state.PENDING_GUARD_CURRENT_SOURCE_SHA)}",
                f"previous_source_sha={shlex.quote(systemd_state.PENDING_GUARD_PREVIOUS_SOURCE_SHA)}",
                'run_systemctl() { "$SYSTEMCTL_BIN" "$@"; }',
                "platform_release_lock_close() { :; }",
                exit_function,
                "trap platform_release_recovery_exit EXIT",
                "exit 0",
            )
        )
        return subprocess.run(
            ["/bin/bash", "-c", harness],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )

    def _assert_cloudflare_pending_guard_preflight_replay(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("Cloudflare pending-guard preflight requires root-owned receipt fixtures")

        current = self.add_release("cloudflare-fixed-current")
        previous = self.add_release("cloudflare-fixed-previous")
        for release, source_sha in (
            (current, systemd_state.PENDING_GUARD_CURRENT_SOURCE_SHA),
            (previous, systemd_state.PENDING_GUARD_PREVIOUS_SOURCE_SHA),
        ):
            (release / "RELEASE.json").write_text(
                json.dumps({"source_git_commit": source_sha}) + "\n", encoding="ascii"
            )
            (release / "RELEASE.json").chmod(0o444)
        for relative in systemd_state.HELPER_RELATIVE_PATHS:
            source = REPO_ROOT / "platform" / relative
            for release in (current, previous):
                target = release / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
                target.chmod(0o755)
        unit_source = REPO_ROOT / "platform/deploy/systemd/deadlock-cloudflare-ips.service"
        for release in (current, previous):
            target = release / "deploy/systemd/deadlock-cloudflare-ips.service"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(unit_source, target, follow_symlinks=False)
            target.chmod(0o644)

        self.switch_pointer("current", current)
        self.switch_pointer("previous", previous)
        (self.shared / "venv").mkdir(mode=0o755)
        self.create_wrapper_transaction(
            current, previous, "cloudflare-pending-guard", complete_snapshot=True, timer_active=True
        )
        self.run_transaction("recover", "--retain")
        self.assertEqual(self.state_phase(), "recovery-restored")

        invocation = "179af136423f48e190994de6fba470af"
        start = datetime.now(ZoneInfo("Europe/Helsinki")).replace(microsecond=0) - timedelta(seconds=2)
        next_elapse = start + timedelta(hours=2)
        trusted_tools = Path(systemd_state.__file__).resolve().parent
        exec_start = (
            f"{{ path=/bin/bash ; argv[]=/bin/bash {trusted_tools}/platform_release_lock_exec.sh "
            f"--app-dir {self.app_dir} -- "
            f"/usr/bin/python3 -I -B {trusted_tools}/platform_update_cloudflare_ips.py "
            "--apply --reload ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; "
            "pid=0 ; code=(null) ; status=0/0 }"
        )
        service = {
            "Id": systemd_state.CLOUDFLARE_UNIT,
            "FragmentPath": systemd_state.CLOUDFLARE_FRAGMENT,
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "Type": "oneshot",
            "RemainAfterExit": "no",
            "KillMode": "control-group",
            "ActiveState": "failed",
            "SubState": "failed",
            "Result": "exit-code",
            "ExecMainCode": "1",
            "ExecMainStatus": "75",
            "MainPID": "0",
            "ControlPID": "0",
            "ControlGroup": "",
            "TasksCurrent": "[not set]",
            "UnitFileState": "static",
            "InvocationID": invocation,
            "ExecMainStartTimestamp": start.strftime("%a %Y-%m-%d %H:%M:%S %Z"),
            "ExecMainExitTimestamp": start.strftime("%a %Y-%m-%d %H:%M:%S %Z"),
            "ExecStart": exec_start,
        }
        timer = {
            "Id": systemd_state.CLOUDFLARE_TIMER,
            "FragmentPath": "/etc/systemd/system/deadlock-cloudflare-ips.timer",
            "DropInPaths": "",
            "NeedDaemonReload": "no",
            "ActiveState": "active",
            "SubState": "waiting",
            "Unit": systemd_state.CLOUDFLARE_UNIT,
            "UnitFileState": "enabled",
            "LastTriggerUSec": start.strftime("%a %Y-%m-%d %H:%M:%S %Z"),
            "NextElapseUSecRealtime": next_elapse.strftime("%a %Y-%m-%d %H:%M:%S %Z"),
        }
        states = {
            unit: ("active" if unit == systemd_state.CLOUDFLARE_TIMER else "inactive")
            for unit in systemd_state.OWNED_UNITS
        }
        states[systemd_state.CLOUDFLARE_UNIT] = "inactive"
        static_units = {
            unit for unit in systemd_state.OWNED_UNITS
            if unit.endswith(".service") and unit not in {
                "deadlock-api.service", "deadlock-worker.service", "deadlock-web.service"
            }
        }
        enabled = {
            unit: ("static" if unit in static_units else "disabled" if unit == "deadlock-offsite-backup.timer" else "enabled")
            for unit in systemd_state.OWNED_UNITS
        }
        config_path = self.root / "cloudflare-systemd-config.json"
        command_log = self.root / "cloudflare-systemd-commands.jsonl"
        config = {
            "states": states,
            "enabled": enabled,
            "properties": {systemd_state.CLOUDFLARE_UNIT: service, systemd_state.CLOUDFLARE_TIMER: timer},
            "jobs": [],
        }
        config_path.write_text(json.dumps(config), encoding="ascii")
        systemctl = self.root / "cloudflare-systemctl"
        systemctl.write_text(
            "#!/usr/bin/env python3\n"
            "import json,sys\n"
            f"config_path={str(config_path)!r}; log_path={str(command_log)!r}\n"
            "args=sys.argv[1:]\n"
            "with open(log_path,'a',encoding='ascii') as f: f.write(json.dumps(args)+'\\n')\n"
            "cfg=json.load(open(config_path,encoding='ascii')); cmd=args[0] if args else ''\n"
            "if cmd=='show':\n"
            " tail=args[1:]\n"
            " if tail.count('--all') > 1: raise SystemExit(2)\n"
            " tail=[item for item in tail if item != '--all']\n"
            " property_args=[item.partition('=')[2] for item in tail if item.startswith('--property=')]\n"
            " units=[item for item in tail if not item.startswith('-')]\n"
            " if (len(property_args)!=1 or len(units)!=1 or tail.count('--no-pager')!=1\n"
            "     or any(item != units[0] and item != '--no-pager' and not item.startswith('--property=') for item in tail)):\n"
            "  raise SystemExit(2)\n"
            " unit=units[0]; props=property_args[0]\n"
            " if unit not in cfg['properties']: raise SystemExit(2)\n"
            " values=cfg['properties'][unit]\n"
            " if unit=='deadlock-cloudflare-ips.service' and cfg.get('fail_service_show_after') is not None:\n"
            "  count=cfg.get('service_show_count',0)+1; cfg['service_show_count']=count; json.dump(cfg,open(config_path,'w',encoding='ascii'))\n"
            "  if count>=cfg['fail_service_show_after']: raise SystemExit(1)\n"
            " for key in props.split(','): print(f'{key}={values[key]}')\n"
            "elif cmd=='list-jobs':\n"
            " if not cfg['jobs']: print('No jobs running.')\n"
            " else:\n  print('JOB UNIT TYPE STATE')\n  [print(' '.join(row)) for row in cfg['jobs']]\n"
            "elif cmd=='is-active':\n"
            " state=cfg['states'][args[1]]; print(state); raise SystemExit(0 if state=='active' else 3)\n"
            "elif cmd=='is-enabled':\n"
            " state=cfg['enabled'][args[1]]; print(state); raise SystemExit(1 if state=='disabled' else 0)\n"
            "elif cmd in ('stop','start','reset-failed'):\n"
            " unit=args[1]\n"
            " if cmd=='stop': cfg['states'][unit]='inactive'; cfg['properties'][unit]['ActiveState']='inactive'; cfg['properties'][unit]['SubState']='dead'\n"
            " if cmd=='start': cfg['states'][unit]='active'; cfg['properties'][unit]['ActiveState']='active'; cfg['properties'][unit]['SubState']='waiting'\n"
            " if cmd=='reset-failed' and cfg.get('fail_reset'): raise SystemExit(1)\n"
            " if cmd=='reset-failed':\n  cfg['states'][unit]='inactive'; p=cfg['properties'][unit]; p['ActiveState']='inactive'; p['SubState']='dead'; p['Result']='success'; p['ExecMainCode']='0'; p['ExecMainStatus']='0'\n"
            " json.dump(cfg,open(config_path,'w',encoding='ascii')); raise SystemExit(0)\n"
            "else: raise SystemExit(2)\n",
            encoding="ascii",
        )
        systemctl.chmod(0o755)
        timestamp_usec = str(int(start.astimezone(timezone.utc).timestamp() * 1_000_000))
        journal = self.root / "cloudflare-journalctl"
        journal.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({"
            "'MESSAGE':'RELEASE_GUARD schema=1 status=failed class=pending_operation release_slug=unavailable source_sha=unavailable',"
            f"'_SYSTEMD_INVOCATION_ID':{invocation!r},'__REALTIME_TIMESTAMP':{timestamp_usec!r}"
            "},separators=(',',':')))\n",
            encoding="ascii",
        )
        journal.chmod(0o755)
        original_journal = journal.read_text(encoding="ascii")

        receipt = self.shared / ".release-systemd-state.json"
        capture = self.run_script(
            SYSTEMD_STATE_TOOL, "capture-transaction", "--state", str(receipt),
            "--transaction", str(self.shared / STATE_NAME), "--app-dir", str(self.app_dir),
            "--helper-release", str(current), "--require-helper-manifest", "--systemctl", str(systemctl),
            check=False,
        )
        self.assertEqual(capture.returncode, 0, capture.stderr)
        config = json.loads(config_path.read_text(encoding="ascii"))
        config["properties"][systemd_state.CLOUDFLARE_UNIT] = {
            **service,
            "ActiveState": "inactive",
            "SubState": "dead",
            "Result": "success",
            "ExecMainCode": "0",
            "ExecMainStatus": "0",
        }
        config["states"][systemd_state.CLOUDFLARE_UNIT] = "inactive"
        config_path.write_text(json.dumps(config), encoding="ascii")
        cli_skip = self.run_script(
            SYSTEMD_STATE_TOOL,
            "reset-cloudflare-pending-guard",
            "--state", str(receipt), "--transaction", str(self.shared / STATE_NAME),
            "--helper-release", str(current), "--app-dir", str(self.app_dir),
            "--systemctl", str(systemctl), "--attempt-nonce", "a" * 64,
            "--expected-event-id", "a" * 64,
            check=False,
        )
        self.assertEqual(cli_skip.returncode, 0, cli_skip.stderr)
        self.assertEqual(
            cli_skip.stdout.strip(),
            "RELEASE_CLOUDFLARE_PENDING_RESET schema=1 status=skip",
        )
        config["properties"][systemd_state.CLOUDFLARE_UNIT] = service
        config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
        config_path.write_text(json.dumps(config), encoding="ascii")

        original_systemctl_path = systemd_state.SYSTEMCTL_PATH
        original_journal_path = systemd_state.JOURNALCTL_PATH
        attempt_nonce = "a" * 64

        def event_id_for(invocation_id: str = invocation) -> str:
            raw_transaction = (self.shared / STATE_NAME).read_bytes()
            raw_receipt = receipt.read_bytes()
            transaction_record = json.loads(raw_transaction)
            return hashlib.sha256(
                ":".join(
                    (
                        transaction_record["operation_id"],
                        hashlib.sha256(raw_transaction).hexdigest(),
                        hashlib.sha256(raw_receipt).hexdigest(),
                        invocation_id,
                    )
                ).encode("ascii")
            ).hexdigest()

        try:
            systemd_state.SYSTEMCTL_PATH = str(systemctl)
            systemd_state.JOURNALCTL_PATH = str(journal)
            evidence_dir = self.shared / ".release-cloudflare-pending-reset-evidence"

            def write_journal_records(entries: list[dict[str, str]]) -> None:
                journal.write_text(
                    "#!/usr/bin/env python3\nimport json\n"
                    f"records={entries!r}\n"
                    "for record in records: print(json.dumps(record,separators=(',',':')))\n",
                    encoding="ascii",
                )
                journal.chmod(0o755)

            initial_journal_record = systemd_state._invocation_guard_record(invocation)
            self.assertIsNotNone(initial_journal_record)
            canonical_record = {
                "MESSAGE": "RELEASE_GUARD schema=1 status=failed class=pending_operation release_slug=unavailable source_sha=unavailable",
                "_SYSTEMD_INVOCATION_ID": invocation,
                "__REALTIME_TIMESTAMP": timestamp_usec,
            }
            # Journald may serialize identical fields in a different order.
            write_journal_records([dict(reversed(list(canonical_record.items())))])
            reordered_journal_record = systemd_state._invocation_guard_record(invocation)
            self.assertEqual(reordered_journal_record, initial_journal_record)

            changed_record = {**canonical_record, "_HOSTNAME": "changed-host"}
            write_journal_records([changed_record])
            changed_journal_record = systemd_state._invocation_guard_record(invocation)
            self.assertIsNotNone(changed_journal_record)
            self.assertEqual(changed_journal_record[0], initial_journal_record[0])
            self.assertNotEqual(changed_journal_record[1], initial_journal_record[1])

            nonmarker_record = {
                **canonical_record,
                "MESSAGE": "unrelated same-invocation journal record",
            }
            write_journal_records([canonical_record, nonmarker_record])
            self.assertEqual(systemd_state._invocation_guard_record(invocation), initial_journal_record)

            write_journal_records([canonical_record, canonical_record])
            self.assertIsNone(systemd_state._invocation_guard_record(invocation))
            journal.write_text(original_journal, encoding="ascii")
            journal.chmod(0o755)

            # A receipt-matching ordinary inactive/static unit is not an
            # incident. It must skip before consulting journal/timer guards.
            config["properties"][systemd_state.CLOUDFLARE_UNIT] = {
                **service,
                "ActiveState": "inactive",
                "SubState": "dead",
                "Result": "success",
                "ExecMainCode": "0",
                "ExecMainStatus": "0",
            }
            config["states"][systemd_state.CLOUDFLARE_UNIT] = "inactive"
            config["properties"][systemd_state.CLOUDFLARE_TIMER]["NextElapseUSecRealtime"] = "n/a"
            config_path.write_text(json.dumps(config), encoding="ascii")
            journal.unlink()
            ordinary = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce=attempt_nonce,
                expected_event_id=event_id_for(),
            )
            self.assertEqual(ordinary, {"outcome": "skip"})
            self.assertFalse(evidence_dir.exists())
            commands = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertFalse(any(command and command[0] in {"stop", "start", "reset-failed"} for command in commands))

            config["properties"][systemd_state.CLOUDFLARE_UNIT] = service
            config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
            config["properties"][systemd_state.CLOUDFLARE_TIMER]["NextElapseUSecRealtime"] = timer[
                "NextElapseUSecRealtime"
            ]
            config_path.write_text(json.dumps(config), encoding="ascii")
            journal.write_text(original_journal, encoding="ascii")
            journal.chmod(0o755)
            plan = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce=attempt_nonce,
                expected_event_id=event_id_for(), apply_reset=False,
            )
            journal_status, journal_output = systemd_state._bounded_command(
                [
                    str(journal), "--no-pager", "--quiet", "--output=json", "--lines=50",
                    "--unit=" + systemd_state.CLOUDFLARE_UNIT,
                    "_SYSTEMD_INVOCATION_ID=" + invocation,
                ],
                maximum=systemd_state.PRIVATE_JOURNAL_MAX_BYTES,
                timeout=15,
            )
            self.assertEqual((journal_status, journal_output.endswith("\n")), (0, True), repr(journal_output))
            self.assertIsNotNone(
                systemd_state._invocation_guard_record(invocation),
                f"synthetic invocation journal was not accepted: {journal.read_text(encoding='ascii')!r}",
            )
            self.assertIn(
                "service", plan,
                f"unexpected incident skip: {plan!r}; tail commands="
                f"{command_log.read_text(encoding='ascii').splitlines()[-20:]!r}",
            )
            self.assertEqual(plan["service"]["exec_main_status"], 75)
            self.assertEqual(plan["timer"]["unit"], systemd_state.CLOUDFLARE_UNIT)
            self.assertFalse(evidence_dir.exists())
            commands = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertFalse(any(command and command[0] in {"stop", "start", "reset-failed"} for command in commands))

            for change, expected_outcome in (
                ({"properties": {systemd_state.CLOUDFLARE_UNIT: {"FragmentPath": "/tmp/foreign.service"}}}, "skip"),
                ({"states": {systemd_state.CLOUDFLARE_UNIT: "active"}, "properties": {systemd_state.CLOUDFLARE_UNIT: {**service, "ActiveState": "active", "SubState": "running"}}}, "skip"),
                ({"properties": {systemd_state.CLOUDFLARE_UNIT: {**service, "ExecMainStatus": "1"}}}, "skip"),
                ({"properties": {systemd_state.CLOUDFLARE_UNIT: {**service, "ExecStart": exec_start.replace("--reload", "--changed")}}}, "skip"),
            ):
                config.update(change)
                config_path.write_text(json.dumps(config), encoding="ascii")
                outcome = systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce=attempt_nonce,
                    expected_event_id=event_id_for(), apply_reset=False,
                )
                self.assertEqual(outcome["outcome"], expected_outcome)
                config = json.loads(config_path.read_text(encoding="ascii"))
                config["properties"][systemd_state.CLOUDFLARE_UNIT] = service
                config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
                config["properties"][systemd_state.CLOUDFLARE_TIMER] = timer
                config["states"][systemd_state.CLOUDFLARE_TIMER] = "active"
                config["jobs"] = []
                config_path.write_text(json.dumps(config), encoding="ascii")
            journal.write_text(original_journal.replace("pending_operation", "other_failure"), encoding="ascii")
            outcome = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce=attempt_nonce,
                expected_event_id=event_id_for(), apply_reset=False,
            )
            self.assertEqual(outcome["outcome"], "skip")
            journal.write_text(original_journal, encoding="ascii")

            config["jobs"] = [["7", systemd_state.CLOUDFLARE_TIMER, "stop", "running"]]
            config_path.write_text(json.dumps(config), encoding="ascii")
            with self.assertRaises(systemd_state.StateError):
                systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce=attempt_nonce,
                    expected_event_id=event_id_for(), apply_reset=False,
                )
            config["jobs"] = []
            config_path.write_text(json.dumps(config), encoding="ascii")
            commands = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertFalse(any(command and command[0] in {"stop", "start", "reset-failed"} for command in commands))

            config["service_show_count"] = 0
            config["fail_service_show_after"] = 2
            config_path.write_text(json.dumps(config), encoding="ascii")
            with self.assertRaises(systemd_state.StateError):
                systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce=attempt_nonce,
                    expected_event_id=event_id_for(),
                )
            after_revalidation_failure = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertFalse(
                any(
                    command and command[0] in {"stop", "start", "reset-failed"}
                    for command in after_revalidation_failure
                )
            )
            self.assertFalse(evidence_dir.exists())
            config = json.loads(config_path.read_text(encoding="ascii"))
            config.pop("fail_service_show_after", None)
            config.pop("service_show_count", None)
            config_path.write_text(json.dumps(config), encoding="ascii")

            # A parsed journal field changing between preflight and recheck
            # must invalidate the binding even when the target marker remains.
            journal_sequence_state = self.root / "cloudflare-journal-sequence-count"
            journal_sequence_state.unlink(missing_ok=True)
            first_record = canonical_record
            second_record = {**canonical_record, "_HOSTNAME": "changed-during-recheck"}
            journal.write_text(
                "#!/usr/bin/env python3\nimport json\nfrom pathlib import Path\n"
                f"state=Path({str(journal_sequence_state)!r})\n"
                "count=int(state.read_text())+1 if state.exists() else 1\n"
                "state.write_text(str(count))\n"
                f"records={[first_record, second_record]!r}\n"
                "print(json.dumps(records[min(count-1,len(records)-1)],separators=(',',':')))\n",
                encoding="ascii",
            )
            journal.chmod(0o755)
            before_journal_drift = [json.loads(line) for line in command_log.read_text().splitlines()]
            with self.assertRaises(systemd_state.StateError):
                systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce=attempt_nonce,
                    expected_event_id=event_id_for(),
                )
            self.assertFalse(evidence_dir.exists())
            after_journal_drift = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertEqual(
                [entry for entry in after_journal_drift if entry and entry[0] in {"stop", "start", "reset-failed"}],
                [entry for entry in before_journal_drift if entry and entry[0] in {"stop", "start", "reset-failed"}],
            )
            journal.write_text(original_journal, encoding="ascii")
            journal.chmod(0o755)
            journal_sequence_state.unlink(missing_ok=True)

            timer_status, timer_output = systemd_state._bounded_command(
                [
                    str(systemctl), "show", systemd_state.CLOUDFLARE_TIMER, "--no-pager",
                    "--property=" + ",".join(systemd_state.CLOUDFLARE_TIMER_PROPERTIES),
                ],
                maximum=32 * 1024,
            )
            self.assertEqual(
                timer_status, 0,
                f"fixed timer fixture failed: {timer_output!r}; "
                f"config={config_path.read_text(encoding='ascii')!r}",
            )

            # A fresh, otherwise valid invocation must not be acted on when
            # the wrapper supplied the prior event identity.
            stale_event_id = event_id_for()
            second_invocation = "279af136423f48e190994de6fba470af"
            config["properties"][systemd_state.CLOUDFLARE_UNIT] = {
                **service, "InvocationID": second_invocation,
            }
            config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
            config_path.write_text(json.dumps(config), encoding="ascii")
            journal.write_text(original_journal.replace(invocation, second_invocation), encoding="ascii")
            journal.chmod(0o755)
            commands_before_drift = [json.loads(line) for line in command_log.read_text().splitlines()]
            drift = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce=attempt_nonce,
                expected_event_id=stale_event_id,
            )
            self.assertEqual(drift, {"outcome": "skip"})
            self.assertFalse(evidence_dir.exists())
            commands_after_drift = [json.loads(line) for line in command_log.read_text().splitlines()]
            mutation_commands = {"stop", "start", "reset-failed"}
            self.assertEqual(
                [entry for entry in commands_after_drift if entry and entry[0] in mutation_commands],
                [entry for entry in commands_before_drift if entry and entry[0] in mutation_commands],
            )

            config["properties"][systemd_state.CLOUDFLARE_UNIT] = service
            config_path.write_text(json.dumps(config), encoding="ascii")
            journal.write_text(original_journal, encoding="ascii")
            journal.chmod(0o755)

            result = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce=attempt_nonce,
                expected_event_id=event_id_for(),
            )
            self.assertEqual(result["outcome"], "performed")
            self.assertRegex(str(result["evidence_id"]), r"^[0-9a-f]{64}$")
            commands = [json.loads(line) for line in command_log.read_text().splitlines()]
            actions = [tuple(command[:2]) for command in commands if command and command[0] in {"stop", "start", "reset-failed"}]
            self.assertEqual(actions, [("stop", systemd_state.CLOUDFLARE_TIMER), ("reset-failed", systemd_state.CLOUDFLARE_UNIT)])
            self.assertTrue(receipt.is_file())
            self.assertTrue((self.shared / STATE_NAME).is_file())
            records = list(evidence_dir.glob("*.json"))
            self.assertEqual(len(records), 1)
            self.assertEqual(stat.S_IMODE(records[0].stat().st_mode), 0o600)
            evidence = json.loads(records[0].read_text(encoding="ascii"))
            transaction_bytes = (self.shared / STATE_NAME).read_bytes()
            receipt_bytes = receipt.read_bytes()
            transaction_record = json.loads(transaction_bytes)
            expected_evidence_id = hashlib.sha256(
                ":".join(
                    (
                        transaction_record["operation_id"],
                        hashlib.sha256(transaction_bytes).hexdigest(),
                        hashlib.sha256(receipt_bytes).hexdigest(),
                        invocation,
                    )
                ).encode("ascii")
            ).hexdigest()
            self.assertEqual(result["evidence_id"], expected_evidence_id)
            self.assertEqual(records[0].name, expected_evidence_id + ".json")
            self.assertEqual(evidence["attempt_nonce"], attempt_nonce)
            self.assertEqual(evidence["transaction_sha256"], hashlib.sha256(transaction_bytes).hexdigest())
            self.assertEqual(evidence["systemd_receipt_sha256"], hashlib.sha256(receipt_bytes).hexdigest())
            self.assertEqual(evidence["service"]["invocation_id"], invocation)
            config = json.loads(config_path.read_text(encoding="ascii"))
            config["properties"][systemd_state.CLOUDFLARE_UNIT] = service
            config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
            config["properties"][systemd_state.CLOUDFLARE_TIMER] = timer
            config["states"][systemd_state.CLOUDFLARE_TIMER] = "active"
            config["jobs"] = []
            config_path.write_text(json.dumps(config), encoding="ascii")
            before_collision = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            with self.assertRaises(systemd_state.StateError):
                systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce="e" * 64,
                    expected_event_id=event_id_for(),
                )
            after_collision = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(after_collision, before_collision)

            active_timer_trap = self._run_cloudflare_recovery_exit_trap(
                systemctl=systemctl, evidence_path=records[0], evidence_id=expected_evidence_id,
                attempt_nonce=attempt_nonce, operation_id=transaction_record["operation_id"],
                transaction_sha=evidence["transaction_sha256"], receipt_sha=evidence["systemd_receipt_sha256"],
                invocation_id=invocation,
            )
            self.assertEqual(active_timer_trap.returncode, 0, active_timer_trap.stderr)
            after_active_timer_trap = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(after_active_timer_trap, before_collision)

            timer_property = config["properties"][systemd_state.CLOUDFLARE_TIMER]
            config["states"][systemd_state.CLOUDFLARE_TIMER] = "inactive"
            timer_property.update({"ActiveState": "inactive", "SubState": "dead"})
            config_path.write_text(json.dumps(config), encoding="ascii")
            before_trap_actions = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            missing_path = evidence_dir / ("f" * 64 + ".json")
            no_evidence = self._run_cloudflare_recovery_exit_trap(
                systemctl=systemctl, evidence_path=missing_path, evidence_id="f" * 64,
                attempt_nonce=attempt_nonce, operation_id=transaction_record["operation_id"],
                transaction_sha=evidence["transaction_sha256"], receipt_sha=evidence["systemd_receipt_sha256"],
                invocation_id=invocation,
            )
            self.assertEqual(no_evidence.returncode, 0, no_evidence.stderr)
            current_actions = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(current_actions, before_trap_actions)

            valid_evidence = self._run_cloudflare_recovery_exit_trap(
                systemctl=systemctl, evidence_path=records[0], evidence_id=expected_evidence_id,
                attempt_nonce=attempt_nonce, operation_id=transaction_record["operation_id"],
                transaction_sha=evidence["transaction_sha256"], receipt_sha=evidence["systemd_receipt_sha256"],
                invocation_id=invocation,
            )
            self.assertEqual(valid_evidence.returncode, 0, valid_evidence.stderr)
            current_actions = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(
                current_actions[len(before_trap_actions):],
                [("start", systemd_state.CLOUDFLARE_TIMER)],
            )
            timer_active_checks = [
                command for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command[:2] == ["is-active", systemd_state.CLOUDFLARE_TIMER]
            ]
            self.assertGreaterEqual(len(timer_active_checks), 2)

            config = json.loads(config_path.read_text(encoding="ascii"))
            config["states"][systemd_state.CLOUDFLARE_TIMER] = "inactive"
            config["properties"][systemd_state.CLOUDFLARE_TIMER].update(
                {"ActiveState": "inactive", "SubState": "dead"}
            )
            config_path.write_text(json.dumps(config), encoding="ascii")
            before_stale_trap = current_actions.copy()
            stale_nonce = self._run_cloudflare_recovery_exit_trap(
                systemctl=systemctl, evidence_path=records[0], evidence_id=expected_evidence_id,
                attempt_nonce="d" * 64, operation_id=transaction_record["operation_id"],
                transaction_sha=evidence["transaction_sha256"], receipt_sha=evidence["systemd_receipt_sha256"],
                invocation_id=invocation,
            )
            self.assertEqual(stale_nonce.returncode, 1)
            current_actions = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(current_actions, before_stale_trap)
            actions_before_retry = current_actions.copy()
            config = json.loads(config_path.read_text(encoding="ascii"))
            config["states"][systemd_state.CLOUDFLARE_TIMER] = "inactive"
            config["properties"][systemd_state.CLOUDFLARE_TIMER].update(
                {"ActiveState": "inactive", "SubState": "dead", "NextElapseUSecRealtime": "n/a"}
            )
            config["jobs"] = [["8", systemd_state.CLOUDFLARE_TIMER, "start", "running"]]
            config_path.write_text(json.dumps(config), encoding="ascii")
            journal.write_text(original_journal.replace("pending_operation", "unrelated"), encoding="ascii")
            retry = systemd_state.reset_cloudflare_pending_guard(
                receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                helper_release=current, attempt_nonce="b" * 64,
                expected_event_id=event_id_for(),
            )
            self.assertEqual(retry, {"outcome": "skip"})
            commands = [json.loads(line) for line in command_log.read_text().splitlines()]
            self.assertEqual(
                [tuple(command[:2]) for command in commands if command and command[0] in {"stop", "start", "reset-failed"}],
                actions_before_retry,
            )

            # A failed reset restores only the fixed timer; it never starts
            # the Cloudflare service and retains both recovery records.
            second_invocation = "279af136423f48e190994de6fba470af"
            second_start = datetime.now(ZoneInfo("Europe/Helsinki")).replace(microsecond=0) - timedelta(seconds=2)
            second_next = second_start + timedelta(hours=2)
            second_start_text = second_start.strftime("%a %Y-%m-%d %H:%M:%S %Z")
            second_next_text = second_next.strftime("%a %Y-%m-%d %H:%M:%S %Z")
            config = json.loads(config_path.read_text(encoding="ascii"))
            config["states"][systemd_state.CLOUDFLARE_UNIT] = "failed"
            config["states"][systemd_state.CLOUDFLARE_TIMER] = "active"
            config["properties"][systemd_state.CLOUDFLARE_UNIT] = {
                **service,
                "InvocationID": second_invocation,
                "ExecMainStartTimestamp": second_start_text,
                "ExecMainExitTimestamp": second_start_text,
            }
            config["properties"][systemd_state.CLOUDFLARE_TIMER] = {
                **timer,
                "ActiveState": "active",
                "SubState": "waiting",
                "LastTriggerUSec": second_start_text,
                "NextElapseUSecRealtime": second_next_text,
            }
            config["jobs"] = []
            config["fail_reset"] = True
            config_path.write_text(json.dumps(config), encoding="ascii")
            second_usec = str(int(second_start.astimezone(timezone.utc).timestamp() * 1_000_000))
            journal.write_text(
                original_journal.replace(invocation, second_invocation).replace(timestamp_usec, second_usec),
                encoding="ascii",
            )
            before_failed_reset = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            with self.assertRaises(systemd_state.StateError):
                systemd_state.reset_cloudflare_pending_guard(
                    receipt, transaction=self.shared / STATE_NAME, app_dir=self.app_dir,
                    helper_release=current, attempt_nonce="c" * 64,
                    expected_event_id=event_id_for(second_invocation),
                )
            after_failed_reset = [
                tuple(command[:2]) for command in
                (json.loads(line) for line in command_log.read_text().splitlines())
                if command and command[0] in {"stop", "start", "reset-failed"}
            ]
            self.assertEqual(
                after_failed_reset[len(before_failed_reset):],
                [
                    ("stop", systemd_state.CLOUDFLARE_TIMER),
                    ("reset-failed", systemd_state.CLOUDFLARE_UNIT),
                    ("start", systemd_state.CLOUDFLARE_TIMER),
                ],
            )
            self.assertFalse(any(action == ("start", systemd_state.CLOUDFLARE_UNIT) for action in after_failed_reset))
            self.assertTrue(receipt.is_file())
            self.assertTrue((self.shared / STATE_NAME).is_file())
        finally:
            systemd_state.SYSTEMCTL_PATH = original_systemctl_path
            systemd_state.JOURNALCTL_PATH = original_journal_path

    def test_immutable_recovery_wrapper_rejects_tampered_generation_before_transaction(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        candidate = self.create_wrapper_transaction(None, None, "tampered-generation")
        systemctl, systemctl_log = self.write_failing_systemctl("tampered-generation")
        transaction_helper = generation / "platform_release_transaction.py"
        transaction_helper.chmod(0o644)
        transaction_helper.write_bytes(transaction_helper.read_bytes() + b"\n# tampered\n")
        transaction_helper.chmod(0o444)

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(systemctl_log.exists())
        self.assertTrue((self.shared / STATE_NAME).is_file())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertFalse((self.app_dir / "current").exists())
        self.assertFalse((self.app_dir / "previous").exists())
        self.assertTrue(candidate.is_dir())

    def test_immutable_recovery_wrapper_rollback_pre_runtime_uses_bound_receipt(self) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("rollback-wrapper-current")
        previous = self.add_release("rollback-wrapper-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.create_wrapper_rollback_transaction(current, previous, phase="prepared")
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "active",
                "deadlock-worker.service": "inactive",
                "deadlock-web.service": "active",
            }
        )
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(self.shared / STATE_NAME),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        (self.root / "systemctl.log").write_text("")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        self.assertEqual((self.root / "systemctl.log").read_text(), "")

    def test_immutable_recovery_wrapper_rollback_rejects_receipt_identity_before_systemd(self) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("rollback-receipt-current")
        previous = self.add_release("rollback-receipt-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.create_wrapper_rollback_transaction(current, previous, phase="prepared")
        systemctl = self.write_stateful_systemctl({})
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(self.shared / STATE_NAME),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        payload = json.loads(receipt.read_text())
        payload["operation_id"] = "0" * 32
        receipt.write_text(json.dumps(payload, sort_keys=True) + "\n")
        (self.root / "systemctl.log").write_text("")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(receipt.exists())
        self.assertEqual((self.root / "systemctl.log").read_text(), "")

    def test_immutable_recovery_wrapper_rollback_cache_purged_resumes_immutable_runtime(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("rollback-restart-current")
        previous = self.add_release("rollback-restart-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        runtime_args_log = self.root / "rollback-restart-runtime-args.txt"
        runtime_installer = generation / "platform_live_qa_runtime_install.py"
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_fake_venv(self.shared / "venv", marker="rollback")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        fake_python = self.shared / "venv/bin/python"
        fake_python.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"if [[ \"${{1:-}}\" == -I && \"${{2:-}}\" == {str(runtime_installer)!r} ]]; then\n"
            f"  printf '%s\\n' \"$2\" > {str(runtime_args_log)!r}\n"
            "  shift 2\n"
            f"  printf '%s\\n' \"$*\" >> {str(runtime_args_log)!r}\n"
            "fi\n"
            "case \"${1:-}\" in\n"
            "  *platform_install_nginx.py)\n"
            "    if [[ \"${2:-}\" == \"--apply\" ]]; then\n"
            "      printf '%s\\n' \"$PLATFORM_TEST_NGINX_LABEL\" > \"$PLATFORM_TEST_NGINX_STATE\"\n"
            "    fi\n"
            "    ;;\n"
            "esac\n"
        )
        fake_python.chmod(0o755)
        self.create_wrapper_rollback_transaction(current, previous, phase="rollback-cache-purged")
        self.switch_pointer("current", previous)
        self.switch_pointer("previous", current)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "active",
                "deadlock-worker.service": "active",
                "deadlock-web.service": "inactive",
            }
        )
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(self.shared / STATE_NAME),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        (self.root / "systemctl.log").write_text("")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            env={
                **self.runtime_env(label="previous"),
                "PLATFORM_RUNTIME_PRIVATE_CAPTURE": "1",
                "PLATFORM_RUNTIME_PRIVATE_ROUTE": "recover_pending",
                "PLATFORM_TEST_NGINX_LABEL": "previous",
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("RUNTIME_PRIVATE_CONTEXT", result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        runtime_args = runtime_args_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(runtime_args[0], str(runtime_installer))
        runtime_manifest = json.loads(
            (generation / "manifest.json").read_text(encoding="ascii")
        )
        runtime_record = next(
            record
            for record in runtime_manifest["files"]
            if record["path"] == runtime_installer.name
        )
        self.assertEqual(
            runtime_record["sha256"],
            hashlib.sha256(runtime_installer.read_bytes()).hexdigest(),
        )
        self.assertIn("reconcile", runtime_args[1])
        self.assertNotIn("--rollback-reconcile-transaction", runtime_args[1])

    def test_immutable_recovery_rejects_legacy_restart_pending_without_purge_proof(
        self,
    ) -> None:
        # Exercise the only supported proof writer through the transaction CLI:
        # the fixed v1 purge child succeeds, then the receipt can advance and
        # complete.  Invalid bindings remain read-only failures.
        proof_current = self.add_release("purge-proof-current")
        proof_previous = self.add_release("purge-proof-previous")
        self.add_runtime_stubs(proof_current)
        self.add_runtime_stubs(proof_previous)
        (self.app_dir / "current").symlink_to(proof_current)
        (self.app_dir / "previous").symlink_to(proof_previous)
        venv = self.shared / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to("/usr/bin/python3.12")
        safe_env = proof_current / "tools/platform_safe_env_exec.py"
        safe_env.write_text(
            "import base64\n"
            "value = base64.b64encode(b'redis://127.0.0.1:6379/15').decode('ascii')\n"
            "print('PLATFORM_REDIS_URL\\t' + value)\n",
            encoding="ascii",
        )
        safe_env.chmod(0o555)
        services = proof_current / "apps/platform_api/app/services"
        services.mkdir(parents=True)
        for package in (
            proof_current / "apps/platform_api/app/__init__.py",
            services.parent / "__init__.py",
            services / "__init__.py",
        ):
            package.write_text("", encoding="ascii")
            package.chmod(0o444)
        (services / "tournament_profile_access.py").write_text(
            "async def purge_legacy_profile_access_cache():\n"
            "    return 0\n",
            encoding="ascii",
        )
        (services / "tournament_profile_access.py").chmod(0o444)
        self.create_wrapper_rollback_transaction(
            proof_current, proof_previous, phase="rollback-runtime-pending"
        )
        transaction_state = self.shared / STATE_NAME
        purge = self.run_transaction("purge-legacy-profile-access-cache", check=False)
        self.assertEqual(purge.returncode, 0, purge.stderr)
        proof_bytes = transaction_state.read_bytes()
        proof_record = json.loads(proof_bytes)
        purge_proof = proof_record["profile_access_cache_purge_proof"]
        self.assertEqual(purge_proof["operation"], "rollback")
        self.assertEqual(purge_proof["operation_id"], proof_record["operation_id"])
        self.assertEqual(purge_proof["source_role"], "current-before")
        self.assertEqual(purge_proof["source_identity"], proof_record["current_before_identity"])
        self.assertEqual(purge_proof["scope"], "tournament-profile-access-v1")

        for mutate_proof in (
            lambda value: value.update(scope="tournament-profile-access-v2"),
            lambda value: value.update(operation="install"),
            lambda value: value.update(
                source_identity={
                    "dev": value["source_identity"]["dev"],
                    "ino": value["source_identity"]["ino"] + 1,
                }
            ),
        ):
            changed = json.loads(proof_bytes)
            mutate_proof(changed["profile_access_cache_purge_proof"])
            transaction_state.write_text(
                json.dumps(changed, sort_keys=True, separators=(",", ":")) + "\n",
                encoding="ascii",
            )
            transaction_state.chmod(0o600)
            invalid = self.run_transaction("status", "--json", check=False)
            self.assertNotEqual(invalid.returncode, 0)
            transaction_state.write_bytes(proof_bytes)
            transaction_state.chmod(0o600)

        self.run_transaction(
            "phase",
            "--expected",
            "rollback-runtime-pending",
            "--phase",
            "rollback-cache-purged",
        )
        self.run_transaction(
            "phase",
            "--expected",
            "rollback-cache-purged",
            "--phase",
            "services-restarted",
        )
        self.run_transaction(
            "phase", "--expected", "services-restarted", "--phase", "smoke-passed"
        )
        self.run_transaction(
            "phase",
            "--expected",
            "smoke-passed",
            "--phase",
            "rollback-runtime-applied",
        )
        self.switch_pointer("current", proof_previous)
        self.switch_pointer("previous", proof_current)
        self.run_transaction("complete", "--retain-receipt")
        self.assertEqual(
            json.loads(transaction_state.read_text())["profile_access_cache_purge_proof"],
            purge_proof,
        )
        self.run_transaction("complete")
        self.assertFalse(transaction_state.exists())
        (self.app_dir / "current").unlink()
        (self.app_dir / "previous").unlink()
        shutil.rmtree(venv)

        generation = self.install_recovery_generation()
        current = self.add_release("legacy-restart-current")
        previous = self.add_release("legacy-restart-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        runtime_args_log = self.root / "legacy-restart-runtime-args.txt"
        self.create_wrapper_rollback_transaction(
            current, previous, phase="rollback-runtime-pending"
        )
        transaction_state = self.shared / STATE_NAME
        runtime_pending_bytes = transaction_state.read_bytes()
        direct_phase = self.run_script(
            TRANSACTION_TOOL,
            "phase",
            "--state",
            str(transaction_state),
            "--expected",
            "rollback-runtime-pending",
            "--phase",
            "rollback-cache-purged",
            check=False,
        )
        self.assertNotEqual(direct_phase.returncode, 0)
        self.assertEqual(transaction_state.read_bytes(), runtime_pending_bytes)
        legacy_record = json.loads(transaction_state.read_text(encoding="utf-8"))
        legacy_record["phase"] = "restart-pending"
        transaction_state.write_text(
            json.dumps(legacy_record, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        transaction_state.chmod(0o600)
        legacy_state_bytes = transaction_state.read_bytes()
        direct_completion = self.run_script(
            TRANSACTION_TOOL,
            "complete",
            "--state",
            str(transaction_state),
            check=False,
        )
        self.assertNotEqual(direct_completion.returncode, 0)
        self.assertEqual(transaction_state.read_bytes(), legacy_state_bytes)
        self.switch_pointer("current", previous)
        self.switch_pointer("previous", current)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "active",
                "deadlock-worker.service": "active",
                "deadlock-web.service": "inactive",
            }
        )
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(transaction_state),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        (self.root / "systemctl.log").write_text("")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            env=self.runtime_env(label="previous"),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(transaction_state.is_file())
        self.assertTrue(receipt.is_file())
        self.assertEqual(json.loads(transaction_state.read_text())["phase"], "restart-pending")
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertEqual((self.root / "systemctl.log").read_text(), "")
        self.assertFalse(runtime_args_log.exists())

        applied_record = json.loads(transaction_state.read_text(encoding="utf-8"))
        applied_record["phase"] = "rollback-runtime-applied"
        transaction_state.write_text(
            json.dumps(applied_record, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        transaction_state.chmod(0o600)
        legacy_applied_bytes = transaction_state.read_bytes()
        direct_completion = self.run_script(
            TRANSACTION_TOOL,
            "complete",
            "--state",
            str(transaction_state),
            check=False,
        )
        self.assertNotEqual(direct_completion.returncode, 0)
        self.assertEqual(transaction_state.read_bytes(), legacy_applied_bytes)

    def test_immutable_recovery_wrapper_rollback_runtime_pending_restores_original_state(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("rollback-runtime-current")
        previous = self.add_release("rollback-runtime-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_fake_venv(self.shared / "venv", marker="rollback")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        self.create_wrapper_rollback_transaction(
            current, previous, phase="rollback-runtime-pending"
        )
        self.switch_pointer("current", previous)
        self.switch_pointer("previous", current)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "active",
                "deadlock-worker.service": "inactive",
                "deadlock-web.service": "active",
            }
        )
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(self.shared / STATE_NAME),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        (self.root / "systemctl.log").write_text("")

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            env={
                **self.runtime_env(label="current"),
                "PLATFORM_TEST_NGINX_LABEL": "current",
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)

    def test_immutable_recovery_wrapper_replays_runtime_after_filesystem_recovery_crash(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        current = self.add_release("rollback-window-current")
        previous = self.add_release("rollback-window-previous")
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        (self.app_dir / "current").symlink_to(previous)
        (self.app_dir / "previous").symlink_to(current)
        self.add_fake_venv(self.shared / "venv", marker="rollback")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        self.create_wrapper_rollback_transaction(
            current, previous, phase="rollback-runtime-pending"
        )
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "active",
                "deadlock-worker.service": "inactive",
                "deadlock-web.service": "active",
            }
        )
        receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(receipt),
            "--transaction",
            str(self.shared / STATE_NAME),
            "--app-dir",
            str(self.app_dir),
            "--helper-release",
            str(previous),
            "--require-helper-manifest",
            "--systemctl",
            str(systemctl),
        )
        (self.root / "systemctl.log").write_text("")
        interrupted = self.root / "filesystem-recovery-kill.sh"
        interrupted.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"/usr/bin/python3 -I {shlex.quote(str(TRANSACTION_TOOL))} recover --retain --runtime-pending --state {shlex.quote(str(self.shared / STATE_NAME))}\n"
            "/bin/kill -KILL \"$$\"\n",
            encoding="utf-8",
        )
        interrupted.chmod(0o755)
        result = self.run_script(interrupted, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "filesystem-restored-runtime-pending")
        self.assertTrue(receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)

        result = self.run_script(
            generation / RECOVERY_WRAPPER.name,
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
            env={
                **self.runtime_env(label="current"),
                "PLATFORM_TEST_NGINX_LABEL": "current",
            },
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)

    def test_immutable_recovery_wrapper_early_rollback_without_receipt_is_filesystem_only(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        for phase in ("prepared", "pointers-switched"):
            with self.subTest(phase=phase):
                for pointer in (self.app_dir / "current", self.app_dir / "previous"):
                    pointer.unlink(missing_ok=True)
                current = self.add_release(f"rollback-no-receipt-{phase}-current")
                previous = self.add_release(f"rollback-no-receipt-{phase}-previous")
                self.add_runtime_stubs(current)
                self.add_runtime_stubs(previous)
                (self.app_dir / "current").symlink_to(current)
                (self.app_dir / "previous").symlink_to(previous)
                self.create_wrapper_rollback_transaction(current, previous, phase=phase)
                systemctl, systemctl_log = self.write_failing_systemctl(f"rollback-no-receipt-{phase}")

                result = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    check=False,
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(systemctl_log.exists())
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertFalse((self.shared / ".release-systemd-state.json").exists())

    def test_immutable_recovery_wrapper_late_runtime_phases_use_immutable_restore(self) -> None:
        generation = self.install_recovery_generation()
        for phase in ("services-restarted", "smoke-passed"):
            with self.subTest(phase=phase):
                for pointer in (self.app_dir / "current", self.app_dir / "previous"):
                    pointer.unlink(missing_ok=True)
                shutil.rmtree(self.shared / "venv", ignore_errors=True)
                current = self.add_release(f"rollback-{phase}-current")
                previous = self.add_release(f"rollback-{phase}-previous")
                self.add_runtime_stubs(current)
                self.add_runtime_stubs(previous)
                (self.app_dir / "current").symlink_to(current)
                (self.app_dir / "previous").symlink_to(previous)
                self.add_fake_venv(self.shared / "venv", marker="rollback")
                self.write_fake_python(self.shared / "venv" / "bin" / "python")
                self.create_wrapper_rollback_transaction(current, previous, phase=phase)
                self.switch_pointer("current", previous)
                self.switch_pointer("previous", current)
                systemctl = self.write_stateful_systemctl(
                    {
                        "deadlock-api.service": "active",
                        "deadlock-worker.service": "inactive",
                        "deadlock-web.service": "active",
                    }
                )
                receipt = self.shared / ".release-systemd-state.json"
                self.run_script(
                    SYSTEMD_STATE_TOOL,
                    "capture-transaction",
                    "--state",
                    str(receipt),
                    "--transaction",
                    str(self.shared / STATE_NAME),
                    "--app-dir",
                    str(self.app_dir),
                    "--helper-release",
                    str(previous),
                    "--require-helper-manifest",
                    "--systemctl",
                    str(systemctl),
                )
                (self.root / "systemctl.log").write_text("")
                result = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    env={
                        **self.runtime_env(label="current"),
                        "PLATFORM_TEST_NGINX_LABEL": "current",
                    },
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertFalse(receipt.exists())

    def test_immutable_recovery_wrapper_post_clear_runtime_and_restored_retries_are_idempotent(
        self,
    ) -> None:
        generation = self.install_recovery_generation()
        for phase in ("rollback-runtime-applied", "recovery-restored"):
            with self.subTest(phase=phase):
                for pointer in (self.app_dir / "current", self.app_dir / "previous"):
                    pointer.unlink(missing_ok=True)
                current = self.add_release(f"rollback-post-clear-{phase}-current")
                previous = self.add_release(f"rollback-post-clear-{phase}-previous")
                self.add_runtime_stubs(current)
                self.add_runtime_stubs(previous)
                (self.app_dir / "current").symlink_to(previous)
                (self.app_dir / "previous").symlink_to(current)
                transaction_phase = (
                    "rollback-runtime-applied" if phase == "recovery-restored" else phase
                )
                self.create_wrapper_rollback_transaction(
                    current, previous, phase=transaction_phase
                )
                systemctl, systemctl_log = self.write_failing_systemctl(f"rollback-post-clear-{phase}")
                receipt = self.shared / ".release-systemd-state.json"
                if phase == "recovery-restored":
                    self.run_transaction("recover", "--retain")
                    self.assertEqual(self.state_phase(), "recovery-restored")
                receipt.unlink(missing_ok=True)
                result = self.run_script(
                    generation / RECOVERY_WRAPPER.name,
                    "--app-dir",
                    str(self.app_dir),
                    "--systemctl",
                    str(systemctl),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(systemctl_log.exists())
                self.assertFalse((self.shared / STATE_NAME).exists())

    def test_resume_activation_committed_cleans_receipt(self) -> None:
        current, previous, candidate = self.prepare_install_state(
            current_release_slug="gha-122-1-bbbbbbbbbbbb",
            current_source_sha="b" * 40,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.advance_install_state(candidate, current, phase="activation-committed")
        self.switch_pointer("previous", current)
        self.switch_pointer("current", candidate)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-operator-storage-retention.timer": "active",
            }
        )
        enabled_path = self.root / "systemd-enabled.json"
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        enabled["deadlock-operator-storage-retention.timer"] = "enabled"
        enabled_path.write_text(json.dumps(enabled, sort_keys=True), encoding="utf-8")

        resume = self.copy_deploy_script_with_fault(
            "deploy-resume-activation-committed.sh",
            None,
            None,
            systemctl,
        )
        partial = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=gate_env,
            check=False,
        )

        self.assertEqual(partial.returncode, 0, partial.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertNotEqual(previous, candidate)
        activation_log = (self.root / "systemctl.log").read_text(encoding="utf-8").splitlines()
        self.assertFalse(
            any(line.endswith("deadlock-operator-storage-retention.timer") for line in activation_log),
            activation_log,
        )
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        state = json.loads((self.root / "systemd-state.json").read_text(encoding="utf-8"))
        self.assertEqual(enabled["deadlock-operator-storage-retention.timer"], "enabled")
        self.assertEqual(state["deadlock-operator-storage-retention.timer"], "active")

    def test_nginx_pending_retention_timer_failure_retries_before_host_proof(self) -> None:
        current, _previous, candidate = self.prepare_install_state(
            current_release_slug="gha-122-1-bbbbbbbbbbbb",
            current_source_sha="b" * 40,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.advance_install_state(candidate, current, phase="services-restarted")
        self.run_transaction(
            "phase", "--expected", "services-restarted", "--phase", "nginx-pending"
        )
        self.switch_pointer("previous", current)
        self.switch_pointer("current", candidate)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-operator-storage-retention.timer": "inactive",
            }
        )
        enabled_path = self.root / "systemd-enabled.json"
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        enabled["deadlock-operator-storage-retention.timer"] = "disabled"
        enabled_path.write_text(json.dumps(enabled, sort_keys=True), encoding="utf-8")

        resume = self.copy_deploy_script_with_fault(
            "deploy-resume-nginx-pending-retention.sh", None, None, systemctl
        )
        failed = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={**gate_env, "PLATFORM_TEST_FAIL_RETENTION_START": "1"},
            check=False,
        )

        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(self.state_phase(), "nginx-pending")
        self.assertTrue((self.shared / STATE_NAME).exists())
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        state = json.loads((self.root / "systemd-state.json").read_text(encoding="utf-8"))
        self.assertEqual(enabled["deadlock-operator-storage-retention.timer"], "enabled")
        self.assertEqual(state["deadlock-operator-storage-retention.timer"], "inactive")

        # The second start succeeds and the exact same pre-open phase advances
        # through the fake Nginx apply before the next host proof boundary.
        self.add_runtime_stubs(candidate)
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        nginx_state = self.root / "nginx.state"
        interrupted = self.copy_script_with_replacement(
            DEPLOY_SCRIPT,
            "deploy-resume-nginx-pending-after-apply.sh",
            '    --apply --json >/dev/null 2>/dev/null || {\n      public_status failed nginx_stage >&2\n      exit 1\n    }\n  expected_current=',
            '    --apply --json >/dev/null 2>/dev/null || {\n      public_status failed nginx_stage >&2\n      exit 1\n    }\n  /bin/kill -KILL "$$"\n  expected_current=',
            systemctl=systemctl,
        )
        interrupted_result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={
                **gate_env,
                "PLATFORM_TEST_NGINX_STATE": str(nginx_state),
                "PLATFORM_TEST_NGINX_LABEL": "candidate",
            },
            check=False,
        )
        self.assertNotEqual(interrupted_result.returncode, 0)
        self.assertEqual(self.state_phase(), "nginx-pending")
        self.assertEqual(nginx_state.read_text(encoding="ascii"), "candidate\n")

    def test_retained_recovery_retry_preserves_mixed_state_until_final_cleanup(self) -> None:
        """A post-pointer failure must leave both receipts retryable."""

        current, previous, candidate = self.prepare_install_state(
            service_state_required=True,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.prepare_wrapper_cache_purge(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "inactive",
        )
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api.service": "inactive",
                "deadlock-worker.service": "active",
                "deadlock-web.service": "inactive",
                "deadlock-maintenance.timer": "active",
                "deadlock-logrotate.timer": "active",
                "deadlock-offsite-backup.timer": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-health-monitor.timer": "active",
            }
        )
        state = self.shared / STATE_NAME
        systemd_receipt = self.shared / ".release-systemd-state.json"
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "capture-transaction",
            "--state",
            str(systemd_receipt),
            "--transaction",
            str(state),
            "--require-helper-manifest",
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
        )
        enabled_path = self.root / "systemd-enabled.json"
        interrupted_enabled = json.loads(enabled_path.read_text())
        for unit, value in interrupted_enabled.items():
            if value != "static":
                interrupted_enabled[unit] = "enabled"
        enabled_path.write_text(json.dumps(interrupted_enabled, sort_keys=True))

        failed = self.root / "recover-after-pointer-failure.sh"
        failed.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"{shlex.quote(str(TRANSACTION_TOOL))} recover --retain --state {shlex.quote(str(state))}\n"
            "exit 42\n",
            encoding="utf-8",
        )
        failed.chmod(0o755)
        result = self.run_script(failed, check=False)
        self.assertEqual(result.returncode, 42)
        self.assertTrue(state.is_file())
        self.assertTrue(systemd_receipt.is_file())
        self.assertEqual(self.state_phase(), "recovery-restored")
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        self.assertTrue(candidate.exists())

        # A second attempt restores the recorded mixed active/enabled state,
        # verifies it, and only then performs final receipt/transaction cleanup.
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "restore",
            "--state",
            str(systemd_receipt),
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
        )
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "verify",
            "--state",
            str(systemd_receipt),
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
        )
        self.run_script(
            SYSTEMD_STATE_TOOL,
            "clear",
            "--state",
            str(systemd_receipt),
            "--app-dir",
            str(self.app_dir),
            "--systemctl",
            str(systemctl),
        )
        self.run_transaction("complete-recovery")

        self.assertFalse(systemd_receipt.exists())
        self.assertFalse(state.exists())
        self.assertFalse(candidate.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        final_state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertEqual(final_state["deadlock-api.service"], "active")
        self.assertEqual(final_state["deadlock-worker.service"], "inactive")
        self.assertEqual(final_state["deadlock-web.service"], "active")
        final_enabled = json.loads(enabled_path.read_text())
        self.assertEqual(final_enabled["deadlock-api.service"], "enabled")
        self.assertEqual(final_enabled["deadlock-offsite-backup.timer"], "disabled")

    def test_abort_after_candidate_nginx_apply_restores_previous_nginx(self) -> None:
        legacy_runtime_sha = live_qa_runtime.LEGACY_RUNTIME_REPORTER_SOURCE_SHA
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            defer_staging=True,
            current_release_slug=f"gha-122-1-{legacy_runtime_sha[:12]}",
            current_source_sha=legacy_runtime_sha,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.install_isolated_public_gate_cli()
        self.close_and_bind_candidate_public_gate(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=active",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        self.advance_install_state(candidate, current, phase="services-restarted")
        self.switch_pointer("previous", current)
        self.switch_pointer("current", candidate)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-operator-storage-retention.timer": "inactive",
            }
        )
        nginx_state = self.root / "nginx.state"

        interrupted = self.copy_script_with_replacement(
            DEPLOY_SCRIPT,
            "deploy-after-nginx-apply-kill.sh",
            '    --apply --json >/dev/null 2>/dev/null || {\n'
            '      public_status failed nginx_stage >&2\n'
            '      exit 1\n'
            '    }\n  expected_current=',
            '    --apply --json >/dev/null 2>/dev/null || {\n'
            '      public_status failed nginx_stage >&2\n'
            '      exit 1\n'
            '    }\n  /bin/kill -KILL "$$"\n  expected_current=',
            systemctl=systemctl,
        )
        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={
                **gate_env,
                "PLATFORM_TEST_NGINX_STATE": str(nginx_state),
                "PLATFORM_TEST_NGINX_LABEL": "candidate",
            },
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(nginx_state.exists(), result.stderr)
        self.assertEqual(nginx_state.read_text(), "candidate\n")
        self.assertEqual(self.state_phase(), "nginx-pending")

        self.prepare_wrapper_cache_purge(candidate)
        abort = self.copy_abort_script("abort-after-nginx-apply.sh")
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env={
                **gate_env,
                "PLATFORM_TEST_UNITS_STATE": str(self.root / "units.state"),
                "PLATFORM_TEST_UNITS_LABEL": "previous",
                "PLATFORM_TEST_NGINX_STATE": str(nginx_state),
                "PLATFORM_TEST_NGINX_LABEL": "previous",
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(nginx_state.read_text(), "previous\n")
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)

    def _assert_runtime_restore_public_readiness_retry_cases(self) -> None:
        app_dir = self.root / "readiness-app"
        release = app_dir / "releases" / "readiness-release"
        shared = app_dir / "shared"
        (release / "tools").mkdir(parents=True)
        (release / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": "e" * 40}) + "\n", encoding="ascii"
        )
        (release / "RELEASE.json").chmod(0o444)
        (app_dir / "current").symlink_to(release)
        (release / "deploy/systemd").mkdir(parents=True)
        nginx_snippets = release / "deploy/nginx/snippets"
        nginx_snippets.mkdir(parents=True)
        for relative, content in (
            ("deploy/nginx/deadlock-platform.conf", b"fixture vhost\n"),
            ("deploy/nginx/nginx.conf", b"fixture main config\n"),
            (
                "deploy/nginx/snippets/deadlock-platform-security-headers.conf",
                b"fixture security headers\n",
            ),
        ):
            source = release / relative
            source.write_bytes(content)
            source.chmod(0o444)
        release_manifest = (release / "RELEASE.json").read_bytes()
        (app_dir / "shared").mkdir(parents=True)
        (shared / "venv/bin").mkdir(parents=True)
        (shared / "venv/bin/python").write_text(
            "#!/usr/bin/env bash\nexit 0\n", encoding="ascii"
        )
        (shared / "venv/bin/python").chmod(0o755)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
            }
        )
        curl = self.root / "curl-fixture"
        curl_calls = self.root / "curl-calls"
        api_count = self.root / "api-curl-count"
        public_count = self.root / "public-curl-count"
        curl.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\t%s\\n' \"$*\" \"${{!#}}\" >> {str(curl_calls)!r}\n"
            "url=\"${!#}\"\n"
            "if [[ \"$url\" == 'http://127.0.0.1:8010/api/v1/health/ready' ]]; then\n"
            f"  target=api; count_file={str(api_count)!r}\n"
            "elif [[ \"$url\" == 'http://127.0.0.1:3000/' ]]; then\n"
            f"  target=web; count_file={str(public_count)!r}\n"
            "else exit 64; fi\n"
            "if [[ \"${PLATFORM_TEST_READINESS_TARGET:-}\" != \"$target\" ]]; then exit 0; fi\n"
            "count=$(cat \"$count_file\" 2>/dev/null || printf '0')\n"
            "count=$((count + 1))\n"
            "printf '%s\\n' \"$count\" > \"$count_file\"\n"
            "case \"${PLATFORM_TEST_READINESS_MODE:-transient}\" in\n"
            "  transient) if [[ \"$count\" -lt 3 ]]; then printf '%s\\n' 'curl: (7) connection refused' >&2; exit 7; fi ;;\n"
            "  refused) printf '%s\\n' 'curl: (7) connection refused' >&2; exit 7 ;;\n"
            "  invalid) printf '%s\\n' 'curl: (22) HTTP response code said error' >&2; exit 22 ;;\n"
            "  *) exit 64 ;;\n"
            "esac\n"
            "exit 0\n",
            encoding="ascii",
        )
        curl.chmod(0o755)
        sleep = self.root / "sleep-fixture"
        sleep_calls = self.root / "sleep-calls"
        sleep.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(sleep_calls)!r}\n",
            encoding="ascii",
        )
        sleep.chmod(0o755)

        for label, target, mode, expected_rc, expected_attempts in (
            ("api-transient", "api", "transient", 0, 3),
            ("api-permanent-refusal", "api", "refused", 7, 30),
            ("api-invalid-health", "api", "invalid", 22, 30),
            ("web-transient", "web", "transient", 0, 3),
            ("web-permanent-refusal", "web", "refused", 7, 30),
            ("web-invalid-health", "web", "invalid", 22, 30),
        ):
            with self.subTest(readiness=label):
                curl_calls.unlink(missing_ok=True)
                api_count.unlink(missing_ok=True)
                public_count.unlink(missing_ok=True)
                sleep_calls.unlink(missing_ok=True)
                (self.root / "systemctl.log").write_text("")
                runtime = self.root / f"runtime-{label}" / "platform_release_restore_runtime.sh"
                runtime.parent.mkdir()
                script = RUNTIME_RESTORE_SCRIPT.read_text(encoding="utf-8")
                self.assertIn("/usr/bin/curl", script)
                self.assertIn("sleep 1", script)
                script = script.replace("/usr/bin/curl", str(curl))
                script = script.replace("sleep 1", f"{sleep} 1")
                runtime.write_text(script, encoding="utf-8")
                runtime.chmod(0o755)
                # The runtime resolves its trusted helpers beside the copied
                # CLI. These bounded doubles validate their exact arguments
                # and target; they do not substitute for the typed C coverage.
                reconcile_marker = self.root / f"{label}-reconcile-called"
                installer = runtime.parent / "platform_live_qa_runtime_install.py"
                installer_source = (
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"expected_app = Path({str(app_dir)!r})\n"
                    f"expected_release = Path({str(release)!r})\n"
                    f"marker = Path({str(reconcile_marker)!r})\n"
                    "if sys.argv[1:] != ['reconcile', '--app-dir', str(expected_app)]:\n"
                    "    raise SystemExit(91)\n"
                    "if (expected_app / 'current').resolve(strict=True) != expected_release:\n"
                    "    raise SystemExit(92)\n"
                    "if marker.exists() or marker.is_symlink():\n"
                    "    raise SystemExit(93)\n"
                    "marker.write_text('reconcile\\n', encoding='ascii')\n"
                )
                compile(installer_source, str(installer), "exec")
                installer.write_text(installer_source, encoding="ascii")
                installer.chmod(0o444)
                installer_metadata = installer.lstat()
                self.assertTrue(stat.S_ISREG(installer_metadata.st_mode))
                self.assertEqual(installer_metadata.st_uid, 0)
                self.assertEqual(installer_metadata.st_nlink, 1)
                self.assertEqual(stat.S_IMODE(installer_metadata.st_mode), 0o444)

                runtime_units_marker = self.root / f"{label}-units-restored"
                runtime_units = runtime.parent / "platform_install_systemd_units.sh"
                runtime_units.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f"[[ $# -eq 0 && \"${{PLATFORM_APP_DIR:-}}\" == {str(app_dir)!r} \\\n"
                    f"  && \"${{PLATFORM_SYSTEMD_SOURCE_DIR:-}}\" == {str(release / 'deploy/systemd')!r} \\\n"
                    f"  && \"${{PLATFORM_DEPLOY_SOURCE_DIR:-}}\" == {str(release / 'deploy')!r} \\\n"
                    "  && -d \"$PLATFORM_SYSTEMD_SOURCE_DIR\" && ! -L \"$PLATFORM_SYSTEMD_SOURCE_DIR\" \\\n"
                    "  && -d \"$PLATFORM_DEPLOY_SOURCE_DIR\" && ! -L \"$PLATFORM_DEPLOY_SOURCE_DIR\" \\\n"
                    "  && \"${PLATFORM_ENABLE_SYSTEMD_UNITS:-}\" == 0 ]] || exit 94\n"
                    f"printf '%s\\n' restored > {str(runtime_units_marker)!r}\n",
                    encoding="ascii",
                )
                runtime_units.chmod(0o755)
                runtime_nginx_marker = self.root / f"{label}-nginx-applied"
                runtime_nginx = runtime.parent / "platform_install_nginx.py"
                nginx_arguments = [
                    "--source", str(release / "deploy/nginx/deadlock-platform.conf"),
                    "--main-source", str(release / "deploy/nginx/nginx.conf"),
                    "--snippet-source", str(release / "deploy/nginx/snippets/deadlock-platform-security-headers.conf"),
                    "--candidate-root", str(release), "--apply", "--json",
                ]
                runtime_nginx_source = (
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"expected = {nginx_arguments!r}\n"
                    f"marker = Path({str(runtime_nginx_marker)!r})\n"
                    "if sys.argv[1:] != expected:\n"
                    "    raise SystemExit(95)\n"
                    "candidate_root = Path(expected[7])\n"
                    "if candidate_root.is_symlink() or not candidate_root.is_dir():\n"
                    "    raise SystemExit(97)\n"
                    "for index in (1, 3, 5):\n"
                    "    source = Path(expected[index])\n"
                    "    if source.is_symlink() or not source.is_file() or source.resolve() != source:\n"
                    "        raise SystemExit(98)\n"
                    "if marker.exists() or marker.is_symlink():\n"
                    "    raise SystemExit(96)\n"
                    "marker.write_text('applied\\n', encoding='ascii')\n"
                )
                compile(runtime_nginx_source, str(runtime_nginx), "exec")
                runtime_nginx.write_text(runtime_nginx_source, encoding="ascii")
                self.install_test_lock_helper(runtime.parent / "platform_release_lock.sh")
                shutil.copy2(
                    SYSTEMD_STATE_TOOL,
                    runtime.parent / "platform_release_systemd_state.py",
                )
                (runtime.parent / "platform_release_systemd_state.py").chmod(0o755)
                python = shared / "venv/bin/python"
                python.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f"if [[ \"${{1:-}}\" == -I && \"${{2:-}}\" == {shlex.quote(str(installer))} ]]; then\n"
                    "  exec /usr/bin/python3 \"$@\"\n"
                    "fi\n"
                    f"if [[ \"${{1:-}}\" == {shlex.quote(str(runtime_nginx))} ]]; then\n"
                    "  exec /usr/bin/python3 \"$@\"\n"
                    "fi\n"
                    "exit 0\n",
                    encoding="ascii",
                )
                python.chmod(0o755)

                result = self.run_script(
                    runtime,
                    "--restart-only",
                    "--skip-smoke",
                    "--app-dir",
                    str(app_dir),
                    "--release",
                    str(release),
                    "--systemctl",
                    str(systemctl),
                    env={
                        **self.runtime_env(label="readiness"),
                        "PLATFORM_RUNTIME_PRIVATE_CAPTURE": "1",
                        "PLATFORM_RUNTIME_PRIVATE_ROUTE": "recover_pending",
                        "PLATFORM_TEST_READINESS_MODE": mode,
                        "PLATFORM_TEST_READINESS_TARGET": target,
                    },
                    check=False,
                )

                self.assertEqual(result.returncode, expected_rc, result.stderr)
                self.assertEqual(reconcile_marker.read_text(encoding="ascii"), "reconcile\n")
                self.assertFalse(
                    runtime_units_marker.exists() or runtime_units_marker.is_symlink()
                )
                self.assertFalse(
                    runtime_nginx_marker.exists() or runtime_nginx_marker.is_symlink()
                )
                curl_rows = [
                    line.split("\t", 1) for line in curl_calls.read_text().splitlines()
                ]
                api_rows = [
                    row
                    for row in curl_rows
                    if row[-1] == "http://127.0.0.1:8010/api/v1/health/ready"
                ]
                public_rows = [
                    row for row in curl_rows if row[-1] == "http://127.0.0.1:3000/"
                ]
                expected_api_attempts = expected_attempts if target == "api" else 1
                expected_web_attempts = (
                    expected_attempts
                    if target == "web"
                    else (0 if target == "api" and expected_rc != 0 else 1)
                )
                self.assertEqual(len(api_rows), expected_api_attempts)
                self.assertEqual(len(public_rows), expected_web_attempts)
                for row in api_rows:
                    self.assertEqual(
                        row[0],
                        "--fail --silent --show-error --max-time 5 "
                        "http://127.0.0.1:8010/api/v1/health/ready",
                    )
                for row in public_rows:
                    self.assertEqual(
                        row[0],
                        "--fail --silent --show-error --max-time 5 http://127.0.0.1:3000/",
                    )
                sleep_rows = (
                    sleep_calls.read_text().splitlines() if sleep_calls.exists() else []
                )
                expected_sleeps = (
                    expected_attempts - 1 if expected_rc == 0 else expected_attempts
                )
                self.assertEqual(len(sleep_rows), expected_sleeps)
                self.assertEqual(set(sleep_rows), {"1"})
                markers = [
                    line.removeprefix("RUNTIME_PRIVATE_CONTEXT ")
                    for line in result.stderr.splitlines()
                    if line.startswith("RUNTIME_PRIVATE_CONTEXT ")
                ]
                if expected_rc == 0:
                    self.assertEqual(markers, [])
                    self.assertIn("status=restored", result.stdout)
                    self.assertNotIn("connection refused", result.stderr)
                else:
                    self.assertEqual(len(markers), 1)
                    marker = json.loads(markers[0])
                    expected_component = (
                        "readiness_internal" if target == "api" else "readiness_public"
                    )
                    self.assertEqual(marker["component"], expected_component)
                    self.assertEqual(marker["returncode"], expected_rc)
                    self.assertIn("status=failed", result.stderr)
                    self.assertNotIn("connection refused", result.stdout)
                self.assertEqual((release / "RELEASE.json").read_bytes(), release_manifest)
                systemctl_calls = (self.root / "systemctl.log").read_text().splitlines()
                self.assertEqual(
                    [line for line in systemctl_calls if line.startswith("restart ")],
                    [
                        "restart deadlock-api",
                        "restart deadlock-worker",
                        "restart deadlock-web",
                    ],
                )
                self.assertFalse(
                    any(line.startswith(("start ", "stop ")) for line in systemctl_calls)
                )

    def test_rollback_restores_previous_units_and_nginx_before_completion(self) -> None:
        diagnostic_path = self.root / ".cache-purge-diagnostic.jsonl"
        diagnostic_fd = os.open(
            diagnostic_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        os.close(diagnostic_fd)
        diagnostic_metadata = diagnostic_path.lstat()
        self.assertTrue(stat.S_ISREG(diagnostic_metadata.st_mode))
        self.assertEqual(diagnostic_metadata.st_uid, 0)
        self.assertEqual(diagnostic_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(diagnostic_metadata.st_mode), 0o600)
        self._cache_purge_diagnostic_path = diagnostic_path
        current, previous = self.prepare_rollback_state(create_transaction=False)
        units_state = self.root / "units.state"
        nginx_state = self.root / "nginx.state"
        units_state.write_text("current\n")
        nginx_state.write_text("current\n")
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        runtime_restore = self.write_test_runtime_restore(expected_release=previous)
        rollback = self.copy_rollback_with_systemctl(systemctl, runtime_restore)

        result = self.run_script(
            rollback,
            "--app-dir",
            str(self.app_dir),
            env={
                **self.candidate_gate_env,
                "PLATFORM_TEST_CACHE_PURGE_DIAGNOSTIC_PATH": str(diagnostic_path),
                "PLATFORM_TEST_UNITS_STATE": str(units_state),
                "PLATFORM_TEST_UNITS_LABEL": "previous",
                "PLATFORM_TEST_NGINX_STATE": str(nginx_state),
                "PLATFORM_TEST_NGINX_LABEL": "previous",
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(units_state.read_text(), "previous\n")
        self.assertEqual(nginx_state.read_text(), "previous\n")
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertFalse((self.shared / STATE_NAME).exists())
        recorded_restore_calls = [
            shlex.split(line)
            for line in runtime_restore.with_suffix(".args").read_text(encoding="ascii").splitlines()
        ]
        expected_transaction = str(self.shared / STATE_NAME)
        self.assertTrue(
            any(
                "--release" in args
                and args[args.index("--release") + 1] == str(previous)
                and "--transaction" in args
                and args[args.index("--transaction") + 1] == expected_transaction
                and "--rollback-reconcile-transaction" in args
                and args[args.index("--rollback-reconcile-transaction") + 1]
                == expected_transaction
                and "--live-qa-runtime-installer" in args
                and args[args.index("--live-qa-runtime-installer") + 1]
                == str(self.tools_dir / "platform_live_qa_runtime_install.py")
                for args in recorded_restore_calls
            ),
            recorded_restore_calls,
        )
        self._assert_runtime_restore_public_readiness_retry_cases()

    def test_rollback_crash_after_systemd_clear_retries_transaction_completion(self) -> None:
        current, previous = self.prepare_rollback_state(typed_runtime=True)
        self.instrument_runtime_private_failure(
            self.tools_dir / RUNTIME_RESTORE_SCRIPT.name,
            "rollback-systemd-clear",
        )
        self.instrument_runtime_reconcile_observer(
            self.tools_dir / RUNTIME_RESTORE_SCRIPT.name,
            "rollback-systemd-clear",
        )
        units_state = self.root / "units.state"
        nginx_state = self.root / "nginx.state"
        units_state.write_text("current\n")
        nginx_state.write_text("current\n")
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        rollback = self.copy_rollback_with_systemctl(systemctl)
        gated_step_diagnostic = self.root / "gated-recovery-step"
        self.instrument_gated_rollback_failure_steps(
            rollback, gated_step_diagnostic
        )
        fault_reached = self.root / "systemd-clear-fault-reached"
        # This fixture binds an opened public gate, so target the gated
        # completion path's systemd-clear seam, not the non-gated fallback.
        clear_block = (
            "  /usr/bin/python3 -I \"$TRANSACTION_TOOL\" complete \\\n"
            "    --retain-receipt --state \"$TRANSACTION_STATE\" >/dev/null 2>/dev/null || { test_record_gated_recovery_failure complete_retained; return 1; }\n"
            "  clear_rollback_systemd_state || { test_record_gated_recovery_failure clear_systemd; return 1; }\n"
            "  /usr/bin/python3 -I \"$TRANSACTION_TOOL\" complete \\\n"
            "    --state \"$TRANSACTION_STATE\" >/dev/null 2>/dev/null || { test_record_gated_recovery_failure complete_final; return 1; }\n"
        )
        rollback_text = rollback.read_text(encoding="utf-8")
        self.assertEqual(rollback_text.count(clear_block), 1)
        interrupted = self.root / "rollback-after-systemd-clear.sh"
        interrupted.write_text(
            rollback_text.replace(
                clear_block,
                "  /usr/bin/python3 -I \"$TRANSACTION_TOOL\" complete \\\n"
                "    --retain-receipt --state \"$TRANSACTION_STATE\" >/dev/null 2>/dev/null || { test_record_gated_recovery_failure complete_retained; return 1; }\n"
                "  clear_rollback_systemd_state || { test_record_gated_recovery_failure clear_systemd; return 1; }\n"
                f"  printf '%s\\n' after_systemd_clear > {shlex.quote(str(fault_reached))}\n"
                "  /bin/kill -KILL \"$$\"\n"
                "  /usr/bin/python3 -I \"$TRANSACTION_TOOL\" complete \\\n"
                "    --state \"$TRANSACTION_STATE\" >/dev/null 2>/dev/null || { test_record_gated_recovery_failure complete_final; return 1; }\n",
                1,
            ),
            encoding="utf-8",
        )
        interrupted.chmod(0o755)
        readiness_requests: list[tuple[int, str]] = []
        expected_readiness_requests = {
            (8010, "/api/v1/health/ready"),
            (3000, "/"),
        }

        class ReadinessHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
                endpoint = (cast(ThreadingHTTPServer, self.server).server_port, self.path)
                readiness_requests.append(endpoint)
                if endpoint == (8010, "/api/v1/health/ready"):
                    status = 200
                    content_type = "application/json"
                    body = json.dumps(
                        {"status": "ok", "service": "deadlock-platform-api"},
                        separators=(",", ":"),
                    ).encode("ascii")
                elif endpoint == (3000, "/"):
                    status = 200
                    content_type = "text/html; charset=utf-8"
                    body = b"<!doctype html><html><body>ok</body></html>"
                else:
                    status = 404
                    content_type = "text/plain; charset=utf-8"
                    body = b"not found\n"
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *args: object) -> None:
                return None

        class NoReuseLoopbackHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = False
            allow_reuse_port = False
            daemon_threads = True
            block_on_close = False

        readiness_servers: list[ThreadingHTTPServer] = []
        readiness_threads: list[tuple[ThreadingHTTPServer, threading.Thread]] = []

        def stop_readiness_servers() -> None:
            try:
                for server, thread in reversed(readiness_threads):
                    server.shutdown()
                    thread.join(timeout=2)
            finally:
                for server in readiness_servers:
                    server.server_close()
            self.assertFalse(
                any(thread.is_alive() for _, thread in readiness_threads),
                "loopback readiness server did not stop within two seconds",
            )

        self.addCleanup(stop_readiness_servers)
        for port in (8010, 3000):
            readiness_servers.append(
                NoReuseLoopbackHTTPServer(("127.0.0.1", port), ReadinessHandler)
            )
        for server in readiness_servers:
            started = threading.Event()

            def serve(
                server: ThreadingHTTPServer = server,
                started: threading.Event = started,
            ) -> None:
                started.set()
                server.serve_forever(poll_interval=0.05)

            thread = threading.Thread(
                target=serve,
                name=f"rollback-readiness-{server.server_port}",
                daemon=True,
            )
            thread.start()
            readiness_threads.append((server, thread))
            self.assertTrue(
                started.wait(timeout=2),
                f"loopback readiness server on {server.server_port} did not start",
            )

        result = self.run_script(
            interrupted,
            "--recover-pending",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(
            fault_reached.is_file(),
            (gated_step_diagnostic.read_text(encoding="ascii")
            if gated_step_diagnostic.exists()
            else "the injected systemd-clear boundary was not reached")
            + "; " + self.runtime_reconcile_stage_failure_summary()
            + "; " + self.runtime_private_failure_summary(),
        )
        self.assertEqual(
            self.runtime_reconcile_execution_summary(),
            "runtime_reconcile_execution=verified outcome=returned child_status=0",
        )
        self.assertEqual(set(readiness_requests), expected_readiness_requests)
        self.assertEqual(fault_reached.read_text(encoding="ascii"), "after_systemd_clear\n")
        self.assertFalse(
            gated_step_diagnostic.exists(),
            gated_step_diagnostic.read_text(encoding="ascii")
            if gated_step_diagnostic.exists()
            else "",
        )
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertEqual(self.state_phase(), "rollback-runtime-applied")
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertEqual(
            json.loads((self.shared / ".release-public-gate.json").read_bytes())["state"],
            "opened",
        )

        retry = self.copy_rollback_with_systemctl(systemctl)
        retry_step_diagnostic = self.root / "gated-recovery-retry-step"
        self.instrument_gated_rollback_failure_steps(
            retry, retry_step_diagnostic
        )
        result = self.run_script(
            retry,
            "--recover-pending",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(set(readiness_requests), expected_readiness_requests)
        self.assertFalse(
            retry_step_diagnostic.exists(),
            retry_step_diagnostic.read_text(encoding="ascii")
            if retry_step_diagnostic.exists()
            else "",
        )
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse((self.shared / ".release-systemd-state.json").exists())

    def test_rollback_recovery_receipt_retry_after_retained_cleanup_crash(self) -> None:
        current, previous = self.prepare_rollback_state(typed_runtime=True)
        fault_reached = self.root / "runtime-units-fault-reached"
        systemd_restore = (
            '  PLATFORM_APP_DIR="$APP_DIR" \\\n'
            '    PLATFORM_SYSTEMD_SOURCE_DIR="$RELEASE/deploy/systemd" \\\n'
            '    PLATFORM_DEPLOY_SOURCE_DIR="$RELEASE/deploy" \\\n'
            '    run_private_command systemd_units "$UNITS_TOOL"\n'
        )
        runtime = self.copy_runtime_with_fault(
            "runtime-before-recovery-retry.sh",
            systemd_restore,
            systemd_restore
            + f"  printf '%s\\n' units_restore > {shlex.quote(str(fault_reached))}\n"
            + '  /bin/kill -KILL "$$"\n',
        )
        self.instrument_runtime_private_failure(
            runtime, "rollback-retained-cleanup"
        )
        self.instrument_runtime_reconcile_observer(
            runtime, "rollback-retained-cleanup"
        )
        interrupted = self.copy_rollback_with_runtime(
            "rollback-before-recovery-retry.sh", runtime
        )
        interrupted_step = self.root / "initial-gated-recovery-step"
        self.instrument_gated_rollback_failure_steps(
            interrupted, interrupted_step
        )
        result = self.run_script(
            interrupted,
            "--recover-pending",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(
            fault_reached.is_file(),
            (interrupted_step.read_text(encoding="ascii")
            if interrupted_step.exists()
            else "the injected unit-restore boundary was not reached")
            + "; " + self.runtime_reconcile_stage_failure_summary()
            + "; " + self.runtime_private_failure_summary(),
        )
        self.assertEqual(
            self.runtime_reconcile_execution_summary(),
            "runtime_reconcile_execution=verified outcome=returned child_status=0",
        )
        self.assertEqual(fault_reached.read_text(encoding="ascii"), "units_restore\n")
        self.assertEqual(
            interrupted_step.read_text(encoding="ascii"),
            "phase=rollback-runtime-pending step=runtime_prepare\n",
        )
        self.assertEqual(self.state_phase(), "rollback-runtime-pending")
        systemd_receipt = self.shared / ".release-systemd-state.json"
        self.assertTrue(systemd_receipt.is_file())
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        gate_receipt = self.shared / ".release-public-gate.json"
        self.assertEqual(json.loads(gate_receipt.read_bytes())["state"], "closed")

        # A pending gated rollback resumes forward to the transaction's
        # authenticated previous_release (E), while `current` still names
        # the pre-rollback release (C).
        recovery_runtime = self.write_test_runtime_restore(expected_release=previous)
        recovery = self.copy_rollback_with_runtime(
            "rollback-retained-cleanup-kill.sh", recovery_runtime
        )
        recovery_step = self.root / "retained-recovery-step"
        self.instrument_gated_rollback_failure_steps(recovery, recovery_step)
        recovery_text = recovery.read_text(encoding="utf-8")
        gated_finish_start = "finish_gated_rollback() {"
        gated_finish_end = "\nresume_gated_rollback_before_runtime() {"
        retained_cleanup = (
            '  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete \\\n'
            '    --retain-receipt --state "$TRANSACTION_STATE" >/dev/null 2>/dev/null || '
            '{ test_record_gated_recovery_failure complete_retained; return 1; }\n'
        )
        self.assertEqual(recovery_text.count(gated_finish_start), 1)
        self.assertEqual(recovery_text.count(gated_finish_end), 1)
        gated_finish_body = recovery_text.split(gated_finish_start, 1)[1].split(
            gated_finish_end, 1
        )[0]
        self.assertEqual(gated_finish_body.count(retained_cleanup), 1)
        self.assertEqual(recovery_text.count(retained_cleanup), 1)
        recovery.write_text(
            recovery_text.replace(
                retained_cleanup,
                retained_cleanup
                + f"  printf '%s\\n' gated_complete_retained > {shlex.quote(str(fault_reached))}\n"
                + '  /bin/kill -KILL "$$"\n',
                1,
            ),
            encoding="utf-8",
        )
        recovery.chmod(0o755)
        result = self.run_script(
            recovery,
            "--recover-pending",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(
            fault_reached.is_file(),
            "the injected gated retained-completion boundary was not reached",
        )
        self.assertEqual(fault_reached.read_text(encoding="ascii"), "gated_complete_retained\n")
        self.assertFalse(recovery_step.exists())
        self.assertEqual(self.state_phase(), "rollback-runtime-applied")
        self.assertTrue(systemd_receipt.is_file())
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertEqual(json.loads(gate_receipt.read_bytes())["state"], "opened")
        host_proof = json.loads(
            (self.shared / ".candidate-host-gate.json").read_bytes()
        )
        self.assertEqual(host_proof["candidate_release"], str(previous))

        retry = self.copy_rollback_with_runtime(
            "rollback-retained-cleanup-retry.sh", recovery_runtime
        )
        retry_step = self.root / "retained-cleanup-retry-step"
        self.instrument_gated_rollback_failure_steps(retry, retry_step)
        result = self.run_script(
            retry,
            "--recover-pending",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(retry_step.exists())
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(systemd_receipt.exists())
        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertEqual(json.loads(gate_receipt.read_bytes())["state"], "opened")

    def test_deploy_faults_after_units_and_restart_resume_to_commit(self) -> None:
        for label, needle in (
            (
                "units",
                "  timing_record restart start\n",
            ),
            (
                "restart",
                '  set_phase activation-pending services-restarted\n',
            ),
        ):
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                current, _previous, candidate = self.prepare_deploy_state(
                    "activation-pending"
                )
                systemctl = self.write_fake_systemctl()
                interrupted = self.copy_deploy_script_with_fault(
                    f"deploy-{label}-kill.sh",
                    needle,
                    f'  /bin/kill -KILL "$$"\n{needle}',
                    systemctl,
                )
                result = self.run_script(
                    interrupted,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label="candidate"),
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.state_phase(), "activation-pending")

                resume = self.copy_deploy_script_with_fault(
                    f"deploy-{label}-resume.sh", None, None, systemctl
                )
                result = self.run_script(
                    resume,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label="candidate"),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertEqual((self.app_dir / "current").resolve(), candidate)
                self.assertEqual((self.app_dir / "previous").resolve(), current)

    def test_deploy_fault_after_smoke_resumes_and_commits(self) -> None:
        current, _previous, candidate = self.prepare_deploy_state("nginx-applied")
        systemctl = self.write_fake_systemctl()
        edge_monitor_state = self.root / "edge-monitor.state"
        interrupted = self.copy_deploy_script_with_fault(
            "deploy-smoke-kill.sh",
            '  set_phase nginx-applied smoke-passed\n',
            '  /bin/kill -KILL "$$"\n  set_phase nginx-applied smoke-passed\n',
            systemctl,
        )
        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={
                **self.runtime_env(label="candidate"),
                "PLATFORM_TEST_EDGE_MONITOR_STATE": str(edge_monitor_state),
            },
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(edge_monitor_state.read_text(encoding="ascii"), "called\n")
        self.assertEqual(self.state_phase(), "nginx-applied")
        resume = self.copy_deploy_script_with_fault(
            "deploy-smoke-resume.sh", None, None, systemctl
        )
        result = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)

    def test_deploy_fault_after_activation_commit_resumes_cleanup(self) -> None:
        current, _previous, candidate = self.prepare_deploy_state("smoke-passed")
        systemctl = self.write_fake_systemctl()
        interrupted = self.copy_deploy_script_with_fault(
            "deploy-activation-commit-kill.sh",
            '  set_phase smoke-passed activation-committed\n',
            '  set_phase smoke-passed activation-committed\n  /bin/kill -KILL "$$"\n',
            systemctl,
        )
        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "activation-committed")
        resume = self.copy_deploy_script_with_fault(
            "deploy-resume-after-activation-commit.sh",
            None,
            None,
            systemctl,
        )
        result = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)

    def test_fault_after_final_receipt_cleanup_leaves_committed_state(self) -> None:
        current, _previous, candidate = self.prepare_deploy_state("activation-committed")
        systemctl = self.write_fake_systemctl()
        interrupted = self.copy_deploy_script_with_fault(
            "deploy-receipt-cleanup-kill.sh",
            '  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete --state "$TRANSACTION_STATE"\n',
            '  /usr/bin/python3 -I "$TRANSACTION_TOOL" complete --state "$TRANSACTION_STATE"\n'
            '  /bin/kill -KILL "$$"\n',
            systemctl,
        )
        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)

    def test_rollback_faults_in_runtime_restore_resume_gated_target(self) -> None:
        for label, needle in (
            (
                "units",
                '  PLATFORM_APP_DIR="$APP_DIR" \\\n'
                '    PLATFORM_SYSTEMD_SOURCE_DIR="$RELEASE/deploy/systemd" \\\n'
                '    PLATFORM_DEPLOY_SOURCE_DIR="$RELEASE/deploy" \\\n'
                '    run_private_command systemd_units "$UNITS_TOOL"\n',
            ),
            (
                "nginx",
                '  PLATFORM_APP_DIR="$APP_DIR" run_private_command nginx_apply \\\n'
                '    "$SHARED_VENV/bin/python" "$NGINX_TOOL" \\\n'
                '    --source "$RELEASE/deploy/nginx/deadlock-platform.conf" \\\n'
                '    --main-source "$RELEASE/deploy/nginx/nginx.conf" \\\n'
                '    --snippet-source "$RELEASE/deploy/nginx/snippets/deadlock-platform-security-headers.conf" \\\n'
                '    --candidate-root "$RELEASE" \\\n'
                '    --apply --json\n',
            ),
        ):
            with self.subTest(label=label):
                self.tearDown()
                self.setUp()
                current, previous = self.prepare_rollback_state(typed_runtime=True)
                fault_reached = self.root / f"runtime-{label}-fault-reached"
                runtime = self.copy_runtime_with_fault(
                    f"runtime-{label}-kill.sh",
                    needle,
                    needle
                    + f"  printf '%s\\n' {label} > {shlex.quote(str(fault_reached))}\n"
                    + '  /bin/kill -KILL "$$"\n',
                )
                self.instrument_runtime_private_failure(
                    runtime, f"rollback-runtime-{label}"
                )
                self.instrument_runtime_reconcile_observer(
                    runtime, f"rollback-runtime-{label}"
                )
                interrupted = self.copy_rollback_with_runtime(
                    f"rollback-{label}-kill.sh", runtime
                )
                interrupted_step = self.root / f"rollback-{label}-first-step"
                self.instrument_gated_rollback_failure_steps(
                    interrupted, interrupted_step
                )
                result = self.run_script(
                    interrupted,
                    "--recover-pending",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label="previous"),
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(
                    fault_reached.is_file(),
                    (interrupted_step.read_text(encoding="ascii")
                    if interrupted_step.exists()
                    else "the injected runtime-restore boundary was not reached")
                    + "; " + self.runtime_reconcile_stage_failure_summary()
                    + "; " + self.runtime_private_failure_summary(),
                )
                self.assertEqual(
                    self.runtime_reconcile_execution_summary(),
                    "runtime_reconcile_execution=verified outcome=returned child_status=0",
                )
                self.assertEqual(
                    fault_reached.read_text(encoding="ascii"), f"{label}\n"
                )
                self.assertEqual(
                    interrupted_step.read_text(encoding="ascii"),
                    "phase=rollback-runtime-pending step=runtime_prepare\n",
                )
                self.assertEqual(self.state_phase(), "rollback-runtime-pending")
                self.assertEqual((self.app_dir / "current").resolve(), previous)
                self.assertEqual((self.app_dir / "previous").resolve(), current)
                gate_receipt = self.shared / ".release-public-gate.json"
                self.assertEqual(json.loads(gate_receipt.read_bytes())["state"], "closed")
                recovery_runtime = self.write_test_runtime_restore(
                    expected_release=previous
                )
                recovery = self.copy_rollback_with_runtime(
                    f"rollback-{label}-recover.sh", recovery_runtime
                )
                recovery_step = self.root / f"rollback-{label}-recovery-step"
                self.instrument_gated_rollback_failure_steps(
                    recovery, recovery_step
                )
                result = self.run_script(
                    recovery,
                    "--recover-pending",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label="previous"),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(recovery_step.exists())
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertFalse(
                    (self.shared / ".release-systemd-state.json").exists()
                )
                self.assertEqual((self.app_dir / "current").resolve(), previous)
                self.assertEqual((self.app_dir / "previous").resolve(), current)
                self.assertEqual(
                    (self.shared / "venv" / "deps-version").read_text(), "old\n"
                )
                gate = json.loads(gate_receipt.read_bytes())
                self.assertEqual(gate["state"], "opened")
                self.assertEqual(gate["candidate_release"], str(previous))
                host_proof = json.loads(
                    (self.shared / ".candidate-host-gate.json").read_bytes()
                )
                self.assertEqual(host_proof["candidate_release"], str(previous))

    def test_install_pointer_gap_refuses_generic_recovery_then_resumes_before_current_switch(
        self,
    ) -> None:
        current, previous, candidate = self.prepare_pointer_gap_state()
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        systemctl = self.write_fake_systemctl()
        self.install_isolated_c_systemd_installer(candidate, systemctl)
        switch_previous = (
            '      /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \\\n'
            '        --state "$TRANSACTION_STATE" --name previous --target "$CURRENT_BEFORE" \\\n'
            '        >/dev/null 2>/dev/null || exit 1\n'
        )
        interrupted = self.copy_deploy_script_with_fault(
            "deploy-between-pointer-switches-kill.sh",
            switch_previous,
            switch_previous + '      /bin/kill -KILL "$$"\n',
            systemctl,
        )

        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "migration-applied")
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        journal = (self.shared / STATE_NAME).read_bytes()
        recover = self.run_transaction("recover", "--retain", check=False)
        self.assertNotEqual(recover.returncode, 0)
        self.assertIn("migration outcome is not safely reversible", recover.stderr)
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), journal)
        self.assertEqual((self.app_dir / "current").resolve(), current)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertTrue(candidate.is_dir())

        resume = self.copy_deploy_script_with_fault(
            "deploy-retry-before-current-pointer.sh", None, None, systemctl
        )
        result = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment",
            result.stdout,
        )
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertTrue(candidate.is_dir())

    def test_install_pointer_gap_refuses_generic_recovery_then_resumes_after_current_switch(
        self,
    ) -> None:
        """A SIGKILL after the second symlink resumes only through deploy."""

        current, previous, candidate = self.prepare_pointer_gap_state()
        self.assertEqual((self.app_dir / "previous").resolve(), previous)
        systemctl = self.write_fake_systemctl()
        self.install_isolated_c_systemd_installer(candidate, systemctl)
        switch_current = (
            '    /usr/bin/python3 -I "$TRANSACTION_TOOL" switch-pointer \\\n'
            '      --state "$TRANSACTION_STATE" --name current --target "$CANDIDATE" \\\n'
            '      >/dev/null 2>/dev/null || exit 1\n'
        )
        interrupted = self.copy_deploy_script_with_fault(
            "deploy-after-current-pointer-kill.sh",
            switch_current,
            switch_current + '    /bin/kill -KILL "$$"\n',
            systemctl,
        )

        result = self.run_script(
            interrupted,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "previous-switched")
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        journal = (self.shared / STATE_NAME).read_bytes()
        recover = self.run_transaction("recover", "--retain", check=False)
        self.assertNotEqual(recover.returncode, 0)
        self.assertIn("migration outcome is not safely reversible", recover.stderr)
        self.assertEqual((self.shared / STATE_NAME).read_bytes(), journal)
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)

        resume = self.copy_deploy_script_with_fault(
            "deploy-retry-after-current-pointer.sh", None, None, systemctl
        )
        result = self.run_script(
            resume,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="candidate"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "RELEASE_DEPLOY schema=1 status=passed class=candidate-gated-deployment",
            result.stdout,
        )
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        self.assertTrue(candidate.is_dir())

    def prepare_pointer_gap_state(self) -> tuple[Path, Path, Path]:
        """Prepare migration-applied state with the authentic closed-gate binding."""

        current, previous, candidate = self.prepare_install_state(
            defer_staging=True,
            current_release_slug="gha-122-1-bbbbbbbbbbbb",
            current_source_sha="b" * 40,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.candidate_gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.install_isolated_public_gate_cli()
        self.install_isolated_candidate_host_smoke()
        self.close_and_bind_candidate_public_gate(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=active",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        self.advance_install_state(candidate, current, phase="migration-applied")
        return current, previous, candidate

    def test_content_addressed_c_recovery_helper_identity_survives_pointer_flip(
        self,
    ) -> None:
        """The bootstrap entrypoint and stable rollback shim stay C-bound."""

        generation = self.install_recovery_generation()
        current = self.add_release("recovery-helper-current-e")
        previous = self.add_release("recovery-helper-previous-p")
        marker = self.root / "release-helper-decoy-executed"
        stable_recovery = self.shared / ".release-recovery"
        self.assertTrue(stable_recovery.is_dir())
        stable_helper_log = self.root / "stable-recovery-helper.log"
        stable_helper = stable_recovery / "platform_release_rollback.sh"
        stable_helper.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(stable_helper_log)!r}\n"
            f"current=$(/usr/bin/readlink -f -- {str(self.app_dir / 'current')!r})\n"
            f"previous=$(/usr/bin/readlink -f -- {str(self.app_dir / 'previous')!r})\n"
            f"printf 'pointers=%s,%s\\n' \"$current\" \"$previous\" >> {str(stable_helper_log)!r}\n",
            encoding="utf-8",
        )
        stable_helper.chmod(0o755)
        lock_helper = stable_recovery / "platform_release_lock.sh"
        lock_helper.write_text(
            "PLATFORM_RELEASE_LOCK_CONFLICT_EXIT_CODE=73\n"
            "platform_release_lock_supervise() { export PLATFORM_RELEASE_LOCK_SUPERVISED=1; }\n"
            "platform_release_lock_open() { return 0; }\n"
            "platform_release_lock_close() { :; }\n",
            encoding="ascii",
        )
        lock_helper.chmod(0o755)
        shim_source = self.tools_dir / "platform_release_recovery_shim.sh"
        trusted_shim = self.root / "trusted-c-platform-release-recovery-shim.sh"
        shutil.copy2(shim_source, trusted_shim)
        trusted_shim.chmod(0o755)
        for release, label in ((current, "E"), (previous, "P")):
            tools = release / "tools"
            tools.mkdir()
            for name in (recovery.ENTRYPOINT, "platform_release_rollback.sh"):
                decoy = tools / name
                decoy.write_text(
                    "#!/usr/bin/env bash\n"
                    f"printf '%s\\n' {label!r} >> {str(marker)!r}\n"
                    "exit 99\n",
                    encoding="utf-8",
                )
                decoy.chmod(0o755)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)

        shim_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PLATFORM_APP_DIR": str(self.app_dir),
        }
        result = subprocess.run(
            [str(trusted_shim), "--app-dir", str(self.app_dir), "--fixture-token", "before"],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env=shim_env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        before_log = stable_helper_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(before_log[0], f"--app-dir {self.app_dir} --fixture-token before")
        self.assertEqual(before_log[1], f"pointers={current},{previous}")

        helper = generation / recovery.ENTRYPOINT
        self.assertTrue(helper.is_file())
        helper_sha = hashlib.sha256(helper.read_bytes()).hexdigest()
        recovery._validate_generation_tree(
            generation,
            bundle_sha=generation.name,
            expected_provenance=self.recovery_provenance(),
        )
        manifest = json.loads((generation / "manifest.json").read_text(encoding="ascii"))
        helper_record = next(
            record
            for record in manifest["files"]
            if record["path"] == recovery.ENTRYPOINT
        )
        self.assertEqual(manifest["entrypoint"], recovery.ENTRYPOINT)
        self.assertEqual(helper_record["sha256"], helper_sha)
        self.assertEqual(helper_record["mode"], recovery.EXECUTABLE_MODE)
        self.assertEqual(
            helper.read_bytes(), (self.tools_dir / recovery.ENTRYPOINT).read_bytes()
        )

        # The rollback shim is a separate host-tools member, installed as a
        # stable release handoff. It dispatches to shared/.release-recovery,
        # never through the mutable current release tools directory.
        shim_source = (self.tools_dir / "platform_release_recovery_shim.sh").read_text(
            encoding="utf-8"
        )
        self.assertIn('RECOVERY_DIR="$SHARED_DIR/.release-recovery"', shim_source)
        self.assertIn(
            'RECOVERY_TOOL="$RECOVERY_DIR/platform_release_rollback.sh"',
            shim_source,
        )
        self.assertIn('exec "$RECOVERY_TOOL" "${ORIGINAL_ARGS[@]}"', shim_source)
        self.assertNotIn('current/tools/platform_release_rollback.sh', shim_source)

        # Model the durable pointer flip without dispatching through either
        # release's mutable tools directory. The bootstrap entrypoint remains
        # in the verified generation, while the rollback shim remains bound
        # to the stable shared recovery bundle.
        for name, target in (("current", previous), ("previous", current)):
            temporary = self.app_dir / f".{name}.pointer-test"
            temporary.symlink_to(target)
            os.replace(temporary, self.app_dir / name)

        self.assertEqual((self.app_dir / "current").resolve(), previous)
        self.assertEqual((self.app_dir / "previous").resolve(), current)
        result = subprocess.run(
            [str(trusted_shim), "--app-dir", str(self.app_dir), "--fixture-token", "after-pointer-flip"],
            text=True,
            capture_output=True,
            timeout=10,
            check=False,
            env=shim_env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after_log = stable_helper_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(after_log[2], f"--app-dir {self.app_dir} --fixture-token after-pointer-flip")
        self.assertEqual(after_log[3], f"pointers={previous},{current}")
        self.assertEqual(generation.parent, self.shared / ".release-recovery" / "generations")
        recovery._validate_generation_tree(
            generation,
            bundle_sha=generation.name,
            expected_provenance=self.recovery_provenance(),
        )
        self.assertEqual(
            hashlib.sha256(helper.read_bytes()).hexdigest(), helper_sha
        )
        self.assertFalse(marker.exists())

    def test_migration_failure_restores_only_pre_active_services_and_retains_receipt(
        self,
    ) -> None:
        current_source_sha = "6343099bb7686671bdef49d0c4ecd10f21ef19d2"
        candidate_source_sha = "d" * 40
        current, previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
            current_release_slug=f"gha-122-1-{current_source_sha[:12]}",
            current_source_sha=current_source_sha,
            candidate_release_slug=f"gha-123-1-{candidate_source_sha[:12]}",
            candidate_source_sha=candidate_source_sha,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.install_isolated_public_gate_cli()
        gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.close_and_bind_candidate_public_gate(candidate)
        # The child must run through the recorded venv launcher so Python
        # keeps the venv prefix under -I, while that launcher resolves to the
        # fixed system interpreter accepted by the transaction guard.
        shared_python = self.shared / "venv/bin/python"
        shared_python.unlink()
        shared_python.symlink_to("/usr/bin/python3.12")
        shared_venv = self.shared / "venv"
        (shared_venv / "pyvenv.cfg").write_text(
            "home = /usr/bin\ninclude-system-site-packages = true\n",
            encoding="ascii",
        )
        site_packages = (
            Path(sys.prefix)
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        if not site_packages.is_dir():
            self.fail("test runtime site-packages are unavailable")
        candidate_site_packages = (
            shared_venv
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        candidate_site_packages.parent.mkdir(parents=True)
        candidate_site_packages.symlink_to(site_packages, target_is_directory=True)
        safe_env = candidate / "tools/platform_safe_env_exec.py"
        safe_env.write_text(
            "import base64\n"
            "value = base64.b64encode(b'redis://127.0.0.1:6379/15').decode('ascii')\n"
            "print('PLATFORM_REDIS_URL\\t' + value)\n",
            encoding="ascii",
        )
        safe_env.chmod(0o555)
        env_file = self.shared / ".env.platform"
        env_file.write_text(
            "PLATFORM_TESTING=1\nPLATFORM_REDIS_URL=redis://127.0.0.1:6379/15\n",
            encoding="ascii",
        )
        env_file.chmod(0o600)
        from redis.asyncio import from_url

        cache_token = uuid.uuid4().hex
        v1_keys = tuple(
            f"platform:tournament:{namespace}:v1:{cache_token}"
            for namespace in ("profile-access", "profile-viewers", "profile-roster")
        )
        v2_keys = tuple(
            f"platform:tournament:{namespace}:v2:{cache_token}"
            for namespace in ("profile-access", "profile-viewers", "profile-roster")
        )

        async def seed_profile_access_keys() -> None:
            client = from_url("redis://127.0.0.1:6379/15", decode_responses=False)
            try:
                for key in (*v1_keys, *v2_keys):
                    await client.set(key, b"test-only")
            finally:
                await client.aclose()

        async def remove_profile_access_keys() -> None:
            client = from_url("redis://127.0.0.1:6379/15", decode_responses=False)
            try:
                await client.unlink(*v1_keys, *v2_keys)
            finally:
                await client.aclose()

        async def profile_access_key_state() -> tuple[bool, ...]:
            client = from_url("redis://127.0.0.1:6379/15", decode_responses=False)
            try:
                states = []
                for key in (*v1_keys, *v2_keys):
                    states.append(bool(await client.exists(key)))
                return tuple(states)
            finally:
                await client.aclose()

        import asyncio

        self.addCleanup(lambda: asyncio.run(remove_profile_access_keys()))
        asyncio.run(seed_profile_access_keys())
        candidate_source = REPO_ROOT / "platform"
        shutil.copytree(candidate_source / "python_packages", candidate / "python_packages")
        candidate_services = candidate / "apps/platform_api/app/services"
        candidate_services.mkdir(parents=True)
        for package in (
            candidate / "apps/platform_api/app/__init__.py",
            candidate_services.parent / "__init__.py",
            candidate_services / "__init__.py",
        ):
            package.write_text("", encoding="ascii")
            package.chmod(0o444)
        shutil.copy2(
            candidate_source / "apps/platform_api/app/services/tournament_profile_access.py",
            candidate_services / "tournament_profile_access.py",
        )
        (candidate_services / "tournament_profile_access.py").chmod(0o444)
        shutil.copy2(
            candidate_source / "tools/platform_safe_env_exec.py",
            candidate / "tools/platform_safe_env_exec.py",
        )
        (candidate / "tools/platform_safe_env_exec.py").chmod(0o555)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
        )
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        migration_calls = self.root / "migration-c-tool.calls.jsonl"
        candidate_migration_marker = self.root / "candidate-migration-tool-ran"

        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        deploy = self.copy_deploy_migration_script(systemctl)
        self.install_isolated_migration_failure_c_tool(
            candidate,
            current,
            previous,
            candidate_source_sha,
            migration_calls,
            candidate_migration_marker,
        )
        liveqa_preflight_calls = self.root / "migration-liveqa-preflight.calls.jsonl"
        self.install_isolated_migration_liveqa_preflight(
            candidate, current, previous, liveqa_preflight_calls
        )
        result = self.run_script(
            deploy,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={**self.runtime_env(label="previous"), **gate_env},
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "migration-failed")
        migration_invocations = [
            json.loads(line)
            for line in migration_calls.read_text(encoding="ascii").splitlines()
        ]
        self.assertEqual(
            migration_invocations,
            [
                {
                    "argv": ["upgrade", "head"],
                    "candidate_release": str(candidate),
                    "current_before": str(current),
                    "operation": "install",
                    "phase": "migration-pending",
                    "previous_before": str(previous),
                    "source_sha": candidate_source_sha,
                }
            ],
        )
        self.assertFalse(candidate_migration_marker.exists())
        liveqa_calls = [
            json.loads(line)
            for line in liveqa_preflight_calls.read_text(encoding="ascii").splitlines()
        ]
        self.assertEqual(
            [call["command"] for call in liveqa_calls],
            ["preflight", "preflight", "reconcile"],
            liveqa_calls,
        )
        self.assertTrue(
            all(
                call == {
                    "command": "preflight",
                    "argv": [
                        "preflight",
                        "--app-dir",
                        str(self.app_dir),
                        "--release",
                        str(candidate),
                    ],
                    "release_slug": candidate.name,
                    "source_sha": candidate_source_sha,
                }
                for call in liveqa_calls[:2]
            ),
            liveqa_calls,
        )
        self.assertEqual(
            liveqa_calls[2],
            {
                "command": "reconcile",
                "argv": [
                    "reconcile",
                    "--app-dir",
                    str(self.app_dir),
                    "--rollback-transaction",
                    str(self.shared / STATE_NAME),
                    "--transaction-source-release",
                    str(candidate),
                ],
                "release_slug": candidate.name,
                "source_sha": candidate_source_sha,
                "transaction_phase": "migration-failed",
            },
        )
        self.assertEqual((self.app_dir / "current").resolve(), current)
        transaction_record = json.loads((self.shared / STATE_NAME).read_text())
        self.assertIsNotNone(
            transaction_record["profile_access_cache_purge_proof"],
            "old services must not restart while a concurrent quiesce receipt hides the install transaction",
        )
        self.assertEqual(
            asyncio.run(profile_access_key_state()),
            (False, False, False, True, True, True),
            "the isolated purge child must remove only v1 keys using the real service module",
        )
        migration_state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertEqual(migration_state["deadlock-api"], "active")
        self.assertEqual(migration_state["deadlock-worker"], "inactive")
        self.assertEqual(migration_state["deadlock-web"], "inactive")
        self.assertEqual(
            migration_state["deadlock-cloudflare-ips.timer"], "inactive"
        )
        self.assertFalse((self.shared / ".release-quiesce.json").exists())

        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env={
                "PLATFORM_TEST_UNITS_STATE": str(self.root / "units.state"),
                "PLATFORM_TEST_UNITS_LABEL": "previous",
                "PLATFORM_TEST_NGINX_STATE": str(self.root / "nginx.state"),
                "PLATFORM_TEST_NGINX_LABEL": "previous",
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        restore_args = self.root / "runtime-restore.args"
        recorded_restore_calls = [
            shlex.split(line)
            for line in restore_args.read_text(encoding="ascii").splitlines()
        ]
        expected_reconcile = str(self.shared / STATE_NAME)
        self.assertTrue(
            any(
                "--release" in args
                and args[args.index("--release") + 1] == str(current)
                and "--transaction" in args
                and args[args.index("--transaction") + 1] == expected_reconcile
                and "--rollback-reconcile-transaction" in args
                and args[args.index("--rollback-reconcile-transaction") + 1]
                == expected_reconcile
                and "--live-qa-runtime-installer" in args
                and args[args.index("--live-qa-runtime-installer") + 1]
                == str(self.tools_dir / "platform_live_qa_runtime_install.py")
                for args in recorded_restore_calls
            ),
            recorded_restore_calls,
        )
        final_state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertEqual(final_state["deadlock-api"], "active")
        self.assertEqual(final_state["deadlock-worker"], "inactive")
        self.assertEqual(final_state["deadlock-web"], "inactive")
        log = (self.root / "systemctl.log").read_text()
        self.assertIn("restart deadlock-api", log)
        self.assertNotIn("restart deadlock-worker", log)
        self.assertNotIn("restart deadlock-web", log)

    def test_first_install_migration_does_not_touch_old_service_systemd_topology(self) -> None:
        """An install with no old pointers must not stop or inspect old units."""

        candidate = self.add_release("first-install-candidate")
        shared_venv = self.shared / "venv"
        self.add_fake_venv(shared_venv, marker="first-install")
        self.run_transaction(
            "create",
            "--operation",
            "install",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--shared-venv",
            str(shared_venv),
            "--peer",
            str(self.shared / ".venv-install-first-install-candidate.0000"),
            "--snapshot",
            str(candidate / ".rollback" / "shared-venv-before-install"),
            "--transition",
            "none",
        )
        self.run_transaction("phase", "--expected", "prepared", "--phase", "venv-transitioned")
        self.run_transaction("phase", "--expected", "venv-transitioned", "--phase", "staged")
        self.run_transaction("record-services", "--service-state", "deadlock-api=inactive", "--service-state", "deadlock-worker=inactive", "--service-state", "deadlock-web=inactive", "--timer-active-before", "inactive")
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")

        systemctl_log = self.root / "first-install-systemctl.log"
        systemctl = self.root / "systemctl-first-install"
        systemctl.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(systemctl_log)!r}\n"
            "exit 0\n",
            encoding="utf-8",
        )
        systemctl.chmod(0o755)
        fake_python_log = self.root / "first-install-python.log"
        fake_python = self.root / "first-install-python"
        fake_python.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(fake_python_log)!r}\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_python.chmod(0o755)
        candidate_tools = candidate / "tools"
        shutil.copytree(self.tools_dir, candidate_tools)
        from tools import platform_render_service_envs as renderer
        from tools.platform_safe_env_exec import load_env_file

        env_source = self.shared / ".env.platform"
        env_source.write_text(
            "PLATFORM_ENVIRONMENT=production\n"
            "PLATFORM_WEB_SERVER_AUTH_TRANSPORT=node\n",
            encoding="ascii",
        )
        env_source.chmod(0o600)
        env_values = load_env_file(env_source)
        runtime_env_dir = self.shared / "env"
        runtime_env_dir.mkdir(mode=0o700)
        for service in ("web", "worker"):
            (runtime_env_dir / f"{service}.env").write_text(
                renderer.render_service_env(service, env_values),
                encoding="utf-8",
            )
        legacy_api_env = renderer.render_legacy_api_service_env(env_values)
        self.assertIsNotNone(legacy_api_env)
        (runtime_env_dir / "api.env").write_text(
            legacy_api_env or "",
            encoding="utf-8",
        )
        preflight_args = self.root / "nested-preflight.args"
        preflight_tool = candidate_tools / "platform_release_preflight.sh"
        preflight_tool.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "tools_dir=\"$(cd \"$(dirname \"${BASH_SOURCE[0]}\")\" && pwd -P)\"\n"
            "legacy_api_transport=0\n"
            "for arg in \"$@\"; do\n"
            "  if [[ \"$arg\" == --allow-legacy-api-web-transport ]]; then\n"
            "    legacy_api_transport=1\n"
            "  fi\n"
            "done\n"
            f"printf '%s\\n' \"$*\" > {str(preflight_args)!r}\n"
            "/usr/bin/python3 -I -B - \"$tools_dir\" \"$PLATFORM_ENV_FILE\" \"$PLATFORM_SHARED_DIR/env\" \"$legacy_api_transport\" <<'PY'\n"
            "import sys\n"
            "from pathlib import Path\n"
            "tools_dir, source, output_dir, allow_legacy = sys.argv[1:]\n"
            "sys.path.insert(0, tools_dir)\n"
            "import platform_render_service_envs as renderer\n"
            "from platform_safe_env_exec import load_env_file\n"
            "values = load_env_file(Path(source))\n"
            "rendered = {name: renderer.render_service_env(name, values) for name in ('api', 'web', 'worker')}\n"
            "try:\n"
            "    renderer.verify_rendered_contents(Path(output_dir), rendered, values)\n"
            "except RuntimeError:\n"
            "    pass\n"
            "else:\n"
            "    raise SystemExit('legacy API projection unexpectedly passed strict verification')\n"
            "renderer.verify_runtime_files = lambda _output_dir: None\n"
            "sys.argv = ['platform_render_service_envs.py', '--source', source, '--output-dir', output_dir, '--verify']\n"
            "if allow_legacy == '1':\n"
            "    sys.argv.append('--allow-legacy-api-web-transport')\n"
            "raise SystemExit(renderer.main())\n"
            "PY\n",
            encoding="utf-8",
        )
        preflight_tool.chmod(0o755)
        script = ALEMBIC_SCRIPT.read_text(encoding="utf-8")
        self.assertIn('"$TOOLS_DIR/platform_release_preflight.sh"', script)
        script = script.replace("/usr/bin/systemctl", str(systemctl))
        migration = candidate_tools / "platform_run_alembic.sh"
        migration.write_text(script, encoding="utf-8")
        migration.chmod(0o755)

        result = self.run_script(
            migration,
            "upgrade",
            "head",
            env={
                "PLATFORM_ENVIRONMENT": "production",
                "PLATFORM_APP_DIR": str(self.app_dir),
                "PLATFORM_SHARED_DIR": str(self.shared),
                "PLATFORM_ENV_FILE": str(self.shared / ".env.platform"),
                "PLATFORM_PYTHON_BIN": str(fake_python),
            },
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "--allow-legacy-api-web-transport",
            preflight_args.read_text(encoding="utf-8"),
        )
        self.assertFalse(systemctl_log.exists())
        self.assertIn("-m alembic upgrade head", fake_python_log.read_text(encoding="utf-8"))

    def test_first_install_activation_uses_durable_transaction_boundary(self) -> None:
        """Production deploy activates seven units only after the durable boundary."""

        candidate, systemctl, enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-activation"
        )
        installer = candidate / "tools/platform_install_systemd_units.sh"
        installer.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"${PLATFORM_ENABLE_SYSTEMD_UNITS:-0}\" != 1 ]]; then exit 0; fi\n"
            f"{systemctl} enable deadlock-api.service deadlock-worker.service deadlock-web.service\n"
            f"{systemctl} enable deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n"
            f"{systemctl} start deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n",
            encoding="utf-8",
        )
        installer.chmod(0o755)
        receipt = json.loads((self.shared / STATE_NAME).read_text(encoding="ascii"))
        self.assertEqual(
            set(receipt["systemd_state_before"]),
            {
                "deadlock-api.service",
                "deadlock-worker.service",
                "deadlock-web.service",
                "deadlock-maintenance.timer",
                "deadlock-logrotate.timer",
                "deadlock-cloudflare-ips.timer",
                "deadlock-health-monitor.timer",
            },
        )
        self.assertNotIn("deadlock-offsite-backup.timer", receipt["systemd_state_before"])
        deploy = self.copy_deploy_script_with_fault(
            "deploy-first-install-activation.sh", None, None, systemctl
        )
        result = self.run_script(
            deploy,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="first-install"),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        final_enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        for unit in (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        ):
            self.assertEqual(final_enabled[unit], "enabled", unit)
        self.assertEqual(final_enabled["deadlock-offsite-backup.timer"], "disabled")
        final_state = json.loads((self.root / "systemd-state.json").read_text())
        for unit in (
            "deadlock-api",
            "deadlock-worker",
            "deadlock-web",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        ):
            self.assertEqual(final_state[unit], "active", unit)
        log = (self.root / "systemctl.log").read_text(encoding="utf-8")
        self.assertNotIn("offsite", log)
        self.assertLess(log.index("disable deadlock-api.service"), log.index("enable deadlock-api.service"))

    def test_first_install_systemd_failures_restore_receipt_before_retry(self) -> None:
        """Enablement/readiness failures retain and restore the same receipt."""

        for failure in ("service-enable", "timer-enable", "readiness"):
            with self.subTest(failure=failure):
                self.tearDown()
                self.setUp()
                candidate, systemctl, enabled_path = self.prepare_initial_systemd_activation_state(
                    f"first-install-failure-{failure}"
                )
                mode_path = self.root / "initial-systemd-failure"
                mode_path.write_text(failure + "\n", encoding="ascii")
                self.install_isolated_c_systemd_installer(
                    candidate, systemctl, failure_mode_path=mode_path
                )
                if failure == "readiness":
                    failed_deploy = self.copy_deploy_script_with_fault(
                        "deploy-first-install-readiness-failure.sh",
                        "  set_phase systemd-activation-pending systemd-activated\n",
                        "  /bin/false\n  set_phase systemd-activation-pending systemd-activated\n",
                        systemctl,
                    )
                else:
                    failed_deploy = self.copy_deploy_script_with_fault(
                        f"deploy-first-install-{failure}-failure.sh", None, None, systemctl
                    )
                result = self.run_script(
                    failed_deploy,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-{failure}"),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.state_phase(), "systemd-activation-pending")
                self.assertTrue((self.shared / STATE_NAME).exists())
                record = json.loads((self.shared / STATE_NAME).read_text(encoding="ascii"))
                self.assertEqual(record["systemd_state_before"]["deadlock-api.service"]["active"], "inactive")
                live_state = json.loads((self.root / "systemd-state.json").read_text())
                self.assertTrue(all(live_state.get(unit) == "inactive" for unit in (
                    "deadlock-api", "deadlock-worker", "deadlock-web",
                    "deadlock-maintenance.timer", "deadlock-logrotate.timer",
                    "deadlock-cloudflare-ips.timer", "deadlock-health-monitor.timer",
                )))
                live_enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
                self.assertTrue(all(live_enabled[unit] == "disabled" for unit in (
                    "deadlock-api.service", "deadlock-worker.service", "deadlock-web.service",
                    "deadlock-maintenance.timer", "deadlock-logrotate.timer",
                    "deadlock-cloudflare-ips.timer", "deadlock-health-monitor.timer",
                )))
                self.assertNotIn("offsite", (self.root / "systemctl.log").read_text())
                mode_path.write_text("none\n", encoding="ascii")
                resume = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-{failure}-retry.sh", None, None, systemctl
                )
                result = self.run_script(
                    resume,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-{failure}-retry"),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertEqual((self.app_dir / "current").resolve(), candidate)

    def test_first_install_failure_recovery_respects_publication_boundary(self) -> None:
        """Restore only before open; retain and finalize the published candidate."""

        for marker in (
            "systemd-activation-pending systemd-activated",
            "smoke-passed activation-committed",
        ):
            with self.subTest(marker=marker):
                self.tearDown()
                self.setUp()
                candidate, systemctl, enabled_path = self.prepare_initial_systemd_activation_state(
                    f"first-install-post-{marker.split()[-1]}"
                )
                needle = f"  set_phase {marker}\n"
                failed_deploy = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-post-{marker.split()[-1]}-failure.sh",
                    needle,
                    needle + "  /bin/false\n",
                    systemctl,
                )
                result = self.run_script(
                    failed_deploy,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-post-{marker.split()[-1]}"),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertTrue((self.shared / STATE_NAME).exists())
                if marker == "systemd-activation-pending systemd-activated":
                    self.assertEqual(self.state_phase(), "systemd-activation-pending")
                    enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
                    self.assertTrue(
                        all(
                            enabled[unit] == "disabled"
                            for unit in (
                                "deadlock-api.service",
                                "deadlock-worker.service",
                                "deadlock-web.service",
                                "deadlock-maintenance.timer",
                                "deadlock-logrotate.timer",
                                "deadlock-cloudflare-ips.timer",
                                "deadlock-health-monitor.timer",
                            )
                        )
                    )
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertTrue(all(
                        state == "inactive"
                        for state in json.loads(
                            (self.root / "systemd-state.json").read_text(encoding="utf-8")
                        ).values()
                    ))
                else:
                    self.assertEqual(self.state_phase(), "activation-committed")
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertFalse(os.path.lexists(self.app_dir / "previous"))
                    record = json.loads(
                        (self.shared / STATE_NAME).read_text(encoding="ascii")
                    )
                    gate_path = self.shared / ".release-public-gate.json"
                    proof_path = self.shared / ".candidate-host-gate.json"
                    gate_raw = gate_path.read_bytes()
                    gate = json.loads(gate_raw)
                    proof_raw = proof_path.read_bytes()
                    proof = json.loads(proof_raw)
                    self.assertEqual(gate["state"], "opened")
                    self.assertEqual(gate["operation"], "install")
                    self.assertEqual(gate["candidate_release"], str(candidate))
                    self.assertEqual(gate["candidate_host_proof_sha256"], hashlib.sha256(proof_raw).hexdigest())
                    self.assertEqual(proof["operation_id"], gate["operation_id"])
                    self.assertEqual(proof["candidate_release"], str(candidate))
                    self.assertEqual(record["candidate_host_receipt_sha256"], hashlib.sha256(proof_raw).hexdigest())
                    self.assertIsNotNone(record["public_gate_receipt_sha256"])

                    expected_units = (
                        "deadlock-api.service",
                        "deadlock-worker.service",
                        "deadlock-web.service",
                        "deadlock-maintenance.timer",
                        "deadlock-logrotate.timer",
                        "deadlock-cloudflare-ips.timer",
                        "deadlock-health-monitor.timer",
                    )
                    enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
                    self.assertTrue(all(enabled[unit] == "enabled" for unit in expected_units))
                    active = json.loads(
                        (self.root / "systemd-state.json").read_text(encoding="utf-8")
                    )
                    self.assertTrue(all(active[unit] in {"active", "enabled"} for unit in (
                        "deadlock-api", "deadlock-worker", "deadlock-web",
                        "deadlock-maintenance.timer", "deadlock-logrotate.timer",
                        "deadlock-cloudflare-ips.timer", "deadlock-health-monitor.timer",
                    )))

                    # Once the host proof opened the gate, explicit abort must
                    # retain the accepted candidate. The refusal must suppress
                    # EXIT recovery as well as avoiding its direct mutations.
                    systemctl_log = self.root / "systemctl.log"
                    before_tamper_calls = systemctl_log.read_bytes()
                    installer_log = self.root / "isolated-c-systemd-installer.log"
                    before_tamper_installer = installer_log.read_bytes()
                    systemctl_state_path = self.root / "systemd-state.json"
                    systemctl_enabled_path = self.root / "systemd-enabled.json"
                    before_abort_state = systemctl_state_path.read_bytes()
                    before_abort_enabled = systemctl_enabled_path.read_bytes()
                    before_abort_journal = (self.shared / STATE_NAME).read_bytes()
                    abort_refused = self.run_script(
                        self.copy_abort_script_with_systemctl(systemctl),
                        "--abort-retained",
                        "--confirm-migration-not-reversed",
                        "--app-dir",
                        str(self.app_dir),
                        check=False,
                    )
                    self.assertNotEqual(abort_refused.returncode, 0)
                    self.assertEqual(self.state_phase(), "activation-committed")
                    self.assertEqual((self.shared / STATE_NAME).read_bytes(), before_abort_journal)
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertEqual(gate_path.read_bytes(), gate_raw)
                    self.assertEqual(proof_path.read_bytes(), proof_raw)
                    self.assertEqual(systemctl_log.read_bytes(), before_tamper_calls)
                    self.assertEqual(systemctl_state_path.read_bytes(), before_abort_state)
                    self.assertEqual(systemctl_enabled_path.read_bytes(), before_abort_enabled)
                    self.assertEqual(installer_log.read_bytes(), before_tamper_installer)

                    # A damaged opened binding cannot authorize baseline restore
                    # or cleanup. Restore only this private test receipt so the
                    # next attempt exercises the supported successful resume.
                    tampered = dict(gate)
                    tampered["operation_id"] = "f" * 32
                    gate_path.write_text(
                        json.dumps(tampered, sort_keys=True, separators=(",", ":")) + "\n",
                        encoding="ascii",
                    )
                    gate_path.chmod(0o600)
                    refused = self.run_script(
                        self.copy_deploy_script_with_fault(
                            "deploy-first-install-opened-gate-tampered.sh",
                            None,
                            None,
                            systemctl,
                        ),
                        "--resume",
                        "--app-dir",
                        str(self.app_dir),
                        env=self.runtime_env(label="first-install-opened-gate-tampered"),
                        check=False,
                    )
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertEqual(self.state_phase(), "activation-committed")
                    self.assertTrue(candidate.is_dir())
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertEqual(systemctl_log.read_bytes(), before_tamper_calls)
                    self.assertEqual(installer_log.read_bytes(), before_tamper_installer)
                    gate_path.write_bytes(gate_raw)
                    gate_path.chmod(0o600)

                retry = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-post-{marker.split()[-1]}-retry.sh",
                    None,
                    None,
                    systemctl,
                )
                result = self.run_script(
                    retry,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-post-{marker.split()[-1]}-retry"),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertEqual((self.app_dir / "current").resolve(), candidate)
                if marker == "smoke-passed activation-committed":
                    self.assertEqual(systemctl_log.read_bytes(), before_tamper_calls)
                    self.assertEqual(installer_log.read_bytes(), before_tamper_installer)
                    self.assertEqual((self.shared / ".release-public-gate.json").read_bytes(), gate_raw)

    def test_abort_retained_refuses_ambiguous_or_opened_candidate_gate(self) -> None:
        """Host-pass ambiguity and publication both block retained abort."""

        for phase, leave_public_gate_closed, tamper_closed_receipt in (
            ("prepared", False, True),
            ("host-smoke-passed", True, False),
            ("smoke-passed", False, False),
        ):
            with self.subTest(
                phase=phase,
                closed=leave_public_gate_closed,
                tampered=tamper_closed_receipt,
            ):
                self.tearDown()
                self.setUp()
                current, previous, candidate = self.prepare_deploy_state(
                    phase, leave_public_gate_closed=leave_public_gate_closed
                )
                systemctl = self.write_stateful_systemctl(
                    {
                        "deadlock-api": "active",
                        "deadlock-worker": "active",
                        "deadlock-web": "active",
                        "deadlock-maintenance.timer": "active",
                        "deadlock-logrotate.timer": "active",
                        "deadlock-cloudflare-ips.timer": "active",
                        "deadlock-health-monitor.timer": "active",
                        "deadlock-operator-storage-retention.timer": "active",
                    }
                )
                journal_path = self.shared / STATE_NAME
                gate_path = self.shared / ".release-public-gate.json"
                proof_path = self.shared / ".candidate-host-gate.json"
                if tamper_closed_receipt:
                    tampered_gate = json.loads(gate_path.read_bytes())
                    tampered_gate["closed_receipt_sha256"] = "f" * 64
                    gate_path.write_text(
                        json.dumps(tampered_gate, sort_keys=True, separators=(",", ":"))
                        + "\n",
                        encoding="ascii",
                    )
                    gate_path.chmod(0o600)
                journal_before = journal_path.read_bytes()
                gate_before = gate_path.read_bytes()
                proof_before = proof_path.read_bytes() if proof_path.exists() else None
                service_state_before = (self.root / "systemd-state.json").read_bytes()
                enabled_state_before = (self.root / "systemd-enabled.json").read_bytes()
                systemctl_log = self.root / "systemctl.log"
                systemctl_log_before = systemctl_log.read_bytes()
                venv_marker_before = (self.shared / "venv" / "deps-version").read_bytes()
                journal = json.loads(journal_before)
                gate = json.loads(gate_before)
                proof = json.loads(proof_before) if proof_before is not None else None
                self.assertEqual(self.state_phase(), phase)
                expected_gate_state = "opened" if phase == "smoke-passed" else "closed"
                self.assertEqual(gate["state"], expected_gate_state)
                if proof is not None:
                    self.assertEqual(proof["status"], "passed")
                    proof_sha = hashlib.sha256(cast(bytes, proof_before)).hexdigest()
                    self.assertEqual(journal["candidate_host_receipt_sha256"], proof_sha)
                    self.assertEqual(proof["operation_id"], gate["operation_id"])
                    if leave_public_gate_closed:
                        self.assertNotIn("candidate_host_proof_sha256", gate)
                    else:
                        self.assertEqual(gate["candidate_host_proof_sha256"], proof_sha)
                else:
                    self.assertIsNone(journal["candidate_host_receipt_sha256"])
                    self.assertFalse(proof_path.exists())
                if phase == "prepared":
                    self.assertEqual((self.app_dir / "current").resolve(), current)
                    self.assertEqual((self.app_dir / "previous").resolve(), previous)
                else:
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertEqual((self.app_dir / "previous").resolve(), current)

                result = self.run_script(
                    self.copy_abort_script_with_systemctl(systemctl),
                    "--abort-retained",
                    "--confirm-migration-not-reversed",
                    "--app-dir",
                    str(self.app_dir),
                    check=False,
                )

                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.state_phase(), phase)
                self.assertEqual(journal_path.read_bytes(), journal_before)
                if phase == "prepared":
                    self.assertEqual((self.app_dir / "current").resolve(), current)
                    self.assertEqual((self.app_dir / "previous").resolve(), previous)
                else:
                    self.assertEqual((self.app_dir / "current").resolve(), candidate)
                    self.assertEqual((self.app_dir / "previous").resolve(), current)
                self.assertEqual(gate_path.read_bytes(), gate_before)
                if proof_before is not None:
                    self.assertEqual(proof_path.read_bytes(), proof_before)
                else:
                    self.assertFalse(proof_path.exists())
                self.assertEqual((self.root / "systemd-state.json").read_bytes(), service_state_before)
                self.assertEqual((self.root / "systemd-enabled.json").read_bytes(), enabled_state_before)
                self.assertEqual(systemctl_log.read_bytes(), systemctl_log_before)
                self.assertEqual((self.shared / "venv" / "deps-version").read_bytes(), venv_marker_before)

    def test_first_install_sigkill_after_activation_marker_resumes(self) -> None:
        """SIGKILL after either durable activation marker remains resumable."""

        for marker in (
            "systemd-activation-pending systemd-activated",
            "smoke-passed activation-committed",
        ):
            with self.subTest(marker=marker):
                self.tearDown()
                self.setUp()
                candidate, systemctl, enabled_path = self.prepare_initial_systemd_activation_state(
                    f"first-install-kill-{marker.split()[-1]}"
                )
                needle = f"  set_phase {marker}\n"
                interrupted = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-kill-{marker.split()[-1]}.sh",
                    needle,
                    needle + '  /bin/kill -KILL "$$"\n',
                    systemctl,
                )
                result = self.run_script(
                    interrupted,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-kill-{marker.split()[-1]}"),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.state_phase(), marker.split()[-1])
                enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
                self.assertTrue(
                    all(
                        enabled[unit] == "enabled"
                        for unit in (
                            "deadlock-api.service",
                            "deadlock-worker.service",
                            "deadlock-web.service",
                            "deadlock-maintenance.timer",
                            "deadlock-logrotate.timer",
                            "deadlock-cloudflare-ips.timer",
                            "deadlock-health-monitor.timer",
                        )
                    )
                )
                retry = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-kill-{marker.split()[-1]}-retry.sh",
                    None,
                    None,
                    systemctl,
                )
                result = self.run_script(
                    retry,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(label=f"first-install-kill-{marker.split()[-1]}-retry"),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertEqual((self.app_dir / "current").resolve(), candidate)

    def test_first_install_abort_restores_systemd_before_removing_candidate(self) -> None:
        candidate, systemctl, enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-abort"
        )
        failure_mode_path = self.root / "first-install-systemd-failure"
        failure_mode_path.write_text("timer-enable\n", encoding="ascii")
        self.install_isolated_c_systemd_installer(
            candidate, systemctl, failure_mode_path=failure_mode_path
        )
        failed = self.copy_deploy_script_with_fault(
            "deploy-first-install-abort-failure.sh", None, None, systemctl
        )
        result = self.run_script(
            failed,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="first-install-abort"),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "systemd-activation-pending")
        self.assertTrue(candidate.exists())
        calls_before_abort = (self.root / "systemctl.log").read_text(
            encoding="utf-8"
        ).splitlines()
        api_enable_before_abort = next(
            index for index, call in enumerate(calls_before_abort)
            if call.startswith("enable deadlock-api.service")
        )
        timer_enable_before_abort = next(
            index for index, call in enumerate(calls_before_abort)
            if call.startswith("enable deadlock-maintenance.timer")
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        self.assertFalse(os.path.lexists(self.app_dir / "current"))
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        self.assertEqual(enabled["deadlock-api.service"], "disabled")
        self.assertEqual(enabled["deadlock-maintenance.timer"], "disabled")
        systemctl_calls = (self.root / "systemctl.log").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(systemctl_calls[: len(calls_before_abort)], calls_before_abort)
        abort_calls = systemctl_calls[len(calls_before_abort) :]
        self.assertIn("stop deadlock-api.service", abort_calls)
        self.assertIn("disable deadlock-api.service", abort_calls)
        self.assertIn("disable deadlock-maintenance.timer", abort_calls)
        self.assertNotIn("offsite", "\n".join(abort_calls))
        self.assertLess(
            api_enable_before_abort,
            len(calls_before_abort) + abort_calls.index("stop deadlock-api.service"),
        )
        self.assertLess(
            timer_enable_before_abort,
            len(calls_before_abort)
            + abort_calls.index("disable deadlock-maintenance.timer"),
        )

    def test_first_install_abort_verifies_baseline_at_staged_and_restored_phases(self) -> None:
        for phase in ("staged", "recovery-restored"):
            with self.subTest(phase=phase):
                self.tearDown()
                self.setUp()
                if phase == "staged":
                    candidate, systemctl, _enabled_path = (
                        self.prepare_initial_systemd_activation_state(
                            "first-install-abort-staged-baseline",
                            target_phase="staged",
                        )
                    )
                else:
                    candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
                        "first-install-abort-restored-baseline"
                    )
                    # ``recover`` refuses an uncertain activation phase until
                    # the operator has durably acknowledged that migration
                    # was not reversed.  The deploy abort path then owns the
                    # final baseline proof and cleanup for recovery-restored.
                    self.run_transaction(
                        "authorize-recovery", "--confirm", "MIGRATION_NOT_REVERSED"
                    )
                    self.run_transaction("recover", "--retain")
                    self.assertEqual(self.state_phase(), "recovery-restored")
                abort = self.copy_abort_script_with_systemctl(systemctl)
                result = self.run_script(
                    abort,
                    "--abort-retained",
                    "--confirm-migration-not-reversed",
                    "--app-dir",
                    str(self.app_dir),
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertFalse(candidate.exists())

    def test_first_install_abort_retries_partial_systemd_restore_before_cleanup(self) -> None:
        """A killed restore retains the receipt and retries before cleanup."""

        candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-abort-partial-restore"
        )
        self.advance_initial_systemd_activation_to_phase(
            candidate, target_phase="systemd-activated"
        )
        units = (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        )
        subprocess.run([str(systemctl), "enable", *units], check=True)
        subprocess.run([str(systemctl), "start", *units], check=True)
        abort = self.copy_abort_script_with_systemctl(systemctl)
        interrupted = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env={"PLATFORM_TEST_SYSTEMCTL_KILL_AFTER": "stop deadlock-api.service"},
            check=False,
        )
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertEqual(self.state_phase(), "systemd-activated")
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())

        retry = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        self.assertFalse(os.path.lexists(self.app_dir / "current"))

    def test_initial_systemd_restore_has_per_call_and_aggregate_deadlines(self) -> None:
        _candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-systemd-deadlines"
        )
        with mock.patch.object(
            transaction.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired([str(systemctl), "stop"], 30),
        ) as run:
            with self.assertRaises(transaction.TransactionError):
                transaction._run_systemctl(str(systemctl), "stop", "deadlock-api.service")
        self.assertEqual(run.call_args.kwargs["timeout"], transaction.SYSTEMD_CALL_TIMEOUT_SECONDS)

        deadlines: list[float | None] = []

        def record_systemctl(
            _systemctl: str, *_arguments: str, deadline: float | None = None
        ) -> str:
            deadlines.append(deadline)
            return ""

        start = time.monotonic()
        with mock.patch.object(transaction, "_run_systemctl", side_effect=record_systemctl):
            with mock.patch.object(
                transaction, "_verify_initial_systemd_snapshot", return_value=None
            ):
                transaction.restore_initial_systemd(
                    self.shared / STATE_NAME, systemctl=str(systemctl)
                )
        self.assertEqual(
            len(deadlines), 2 * len(transaction.INITIAL_SYSTEMD_UNITS)
        )
        self.assertEqual(len(set(deadlines)), 1)
        assert deadlines[0] is not None
        self.assertGreater(deadlines[0], start)
        self.assertLessEqual(
            deadlines[0] - start,
            transaction.SYSTEMD_OPERATION_TIMEOUT_SECONDS + 1.0,
        )

    def test_first_install_recovery_authorized_requires_verified_baseline(self) -> None:
        """An authorized receipt cannot clean up while units are still active."""

        candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-authorized-window"
        )
        self.advance_initial_systemd_activation_to_phase(
            candidate, target_phase="systemd-activated"
        )
        units = (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
        )
        subprocess.run([str(systemctl), "enable", *units], check=True)
        subprocess.run([str(systemctl), "start", *units], check=True)
        self.run_transaction(
            "authorize-recovery", "--confirm", "MIGRATION_NOT_REVERSED"
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        failed = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())
        self.assertEqual(self.state_phase(), "recovery-authorized")
        state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertTrue(
            all(
                state[unit] == "inactive"
                for unit in (
                    "deadlock-api",
                    "deadlock-worker",
                    "deadlock-web",
                    "deadlock-maintenance.timer",
                    "deadlock-logrotate.timer",
                    "deadlock-cloudflare-ips.timer",
                    "deadlock-health-monitor.timer",
                )
            )
        )
        retry = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())

    def test_initial_systemd_shell_budget_bounds_hanging_installer(self) -> None:
        """The shell boundary caps an installer hang and retains recovery state."""

        candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-systemd-shell-budget"
        )
        installer = candidate / "tools/platform_install_systemd_units.sh"
        installer.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"${PLATFORM_ENABLE_SYSTEMD_UNITS:-0}\" != 1 ]]; then exit 0; fi\n"
            f"{systemctl} enable deadlock-api.service deadlock-worker.service deadlock-web.service\n"
            f"{systemctl} enable deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n"
            f"{systemctl} start deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n",
            encoding="utf-8",
        )
        installer.chmod(0o755)
        deploy = self.copy_deploy_script_with_fault(
            "deploy-first-install-systemd-shell-budget.sh", None, None, systemctl
        )
        deploy.write_text(
            deploy.read_text(encoding="utf-8").replace(
                "SYSTEMD_OPERATION_TIMEOUT_SECONDS=120",
                "SYSTEMD_OPERATION_TIMEOUT_SECONDS=10",
                1,
            ),
            encoding="utf-8",
        )
        deploy.chmod(0o755)
        started = time.monotonic()
        result = self.run_script(
            deploy,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={
                **self.runtime_env(label="first-install-systemd-shell-budget"),
                "PLATFORM_TEST_SYSTEMCTL_SLEEP_SECONDS": "60",
                "PLATFORM_TEST_SYSTEMCTL_SLEEP_ACTION": "enable",
            },
            check=False,
        )
        elapsed = time.monotonic() - started
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(elapsed, 30.0, result.stderr)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())
        self.assertEqual(self.state_phase(), "systemd-activation-pending")

    def test_initial_live_qa_reconcile_budget_retains_receipt_and_retries(self) -> None:
        """A hanging live-QA reconcile is bounded before activation can continue."""

        candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
            "first-install-liveqa-reconcile"
        )
        self.install_isolated_public_gate_cli()
        self.install_isolated_candidate_host_smoke()
        self.install_isolated_c_systemd_installer(candidate, systemctl)
        mode_path = self.root / "liveqa-reconcile-mode"
        log_path = self.root / "liveqa-reconcile.log"
        self.install_live_qa_reconcile_fixture(candidate, mode_path, log_path)
        mode_path.write_text("hang\n", encoding="ascii")
        deploy = self.copy_deploy_script_with_fault(
            "deploy-first-install-liveqa-reconcile.sh", None, None, systemctl
        )
        started = time.monotonic()
        test_env = {
            **self.runtime_env(label="first-install-liveqa-reconcile"),
            **self.candidate_gate_env,
        }
        test_env["PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS"] = str(
            time.monotonic_ns() + 630 * 1_000_000_000
        )
        inherited_signal_handlers = {
            signum: signal.getsignal(signum)
            for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
        }
        result = self.run_script(
            deploy,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env=test_env,
            check=False,
            reset_child_sigterm=True,
        )
        self.assertEqual(
            {signum: signal.getsignal(signum) for signum in inherited_signal_handlers},
            inherited_signal_handlers,
        )
        elapsed = time.monotonic() - started

        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertLess(elapsed, 35.0, result.stderr)
        self.assertEqual(self.state_phase(), "activation-pending")
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())
        self.assertIn("reconcile\n", log_path.read_text(encoding="ascii"))
        self.assertRegex(
            result.stderr,
            r"outcome=timeout budget_seconds=(?:[1-9]|1[0-9]|2[0-5]) child_exit=124",
        )
        payload_path = log_path.with_suffix(".payload")
        self.assertEqual(payload_path.read_text(encoding="ascii"), "published\n")

        mode_path.write_text("slow\n", encoding="ascii")
        retry = self.copy_deploy_script_with_fault(
            "deploy-first-install-liveqa-reconcile-retry.sh", None, None, systemctl
        )
        retry.write_text(
            retry.read_text(encoding="utf-8").replace(
                "SYSTEMD_OPERATION_TIMEOUT_SECONDS=120",
                "SYSTEMD_OPERATION_TIMEOUT_SECONDS=10",
                1,
            ),
            encoding="utf-8",
        )
        retry.chmod(0o755)
        result = self.run_script(
            retry,
            "--resume",
            "--app-dir",
            str(self.app_dir),
            env={
                **self.runtime_env(label="first-install-liveqa-reconcile-retry"),
                **self.candidate_gate_env,
            },
            check=False,
            reset_child_sigterm=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        self.assertEqual(payload_path.read_text(encoding="ascii"), "published\n")
        self.assertEqual(log_path.read_text(encoding="ascii").splitlines(), ["reconcile", "reconcile"])

    def test_initial_activation_readiness_budget_retains_receipt_and_retries(self) -> None:
        """Both activation readiness phases enforce the same aggregate budget."""

        for target_phase in ("activation-pending", "systemd-activation-pending"):
            with self.subTest(target_phase=target_phase):
                self.tearDown()
                self.setUp()
                candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
                    f"first-install-readiness-{target_phase}"
                )
                self.install_isolated_public_gate_cli()
                self.install_isolated_candidate_host_smoke()
                self.install_isolated_c_systemd_installer(candidate, systemctl)
                if target_phase == "systemd-activation-pending":
                    interrupted = self.copy_deploy_script_with_fault(
                        "deploy-first-install-readiness-phase-kill.sh",
                        "  set_phase services-restarted systemd-activation-pending\n",
                        "  set_phase services-restarted systemd-activation-pending\n"
                        '    /bin/kill -KILL "$$"\n',
                        systemctl,
                    )
                    result = self.run_script(
                        interrupted,
                        "--resume",
                        "--app-dir",
                        str(self.app_dir),
                        env=self.runtime_env(
                            label=f"first-install-readiness-{target_phase}-interrupted"
                        ) | self.candidate_gate_env,
                        check=False,
                    )
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.state_phase(), target_phase)

                mode_path = self.root / f"readiness-{target_phase}-mode"
                log_path = self.root / f"readiness-{target_phase}.log"
                curl = self.write_hanging_curl(mode_path, log_path)
                mode_path.write_text("hang\n", encoding="ascii")
                timeout_seconds = 10
                deploy = self.copy_deploy_script_with_curl(
                    f"deploy-first-install-readiness-{target_phase}.sh",
                    systemctl,
                    curl,
                    timeout_seconds=timeout_seconds,
                )
                started = time.monotonic()
                result = self.run_script(
                    deploy,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env={
                        **self.runtime_env(label=f"first-install-readiness-{target_phase}"),
                        **self.candidate_gate_env,
                    },
                    check=False,
                )
                elapsed = time.monotonic() - started

                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertLess(elapsed, 20.0, result.stderr)
                self.assertEqual(self.state_phase(), target_phase)
                self.assertTrue((self.shared / STATE_NAME).exists())
                self.assertTrue(candidate.exists())
                self.assertTrue(log_path.exists(), result.stdout + result.stderr)
                self.assertTrue(log_path.read_text(encoding="ascii"))

                mode_path.write_text("ok\n", encoding="ascii")
                retry = self.copy_deploy_script_with_curl(
                    f"deploy-first-install-readiness-{target_phase}-retry.sh",
                    systemctl,
                    curl,
                )
                result = self.run_script(
                    retry,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    env=self.runtime_env(
                        label=f"first-install-readiness-{target_phase}-retry"
                    ) | self.candidate_gate_env,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((self.shared / STATE_NAME).exists())
                self.assertEqual((self.app_dir / "current").resolve(), candidate)

    def test_first_install_missing_or_invalid_systemd_receipt_fails_before_mutation(self) -> None:
        for mutation in ("missing", "invalid"):
            with self.subTest(mutation=mutation):
                self.tearDown()
                self.setUp()
                candidate, systemctl, _enabled_path = self.prepare_initial_systemd_activation_state(
                    f"first-install-receipt-{mutation}"
                )
                state = self.shared / STATE_NAME
                record = json.loads(state.read_text(encoding="ascii"))
                if mutation == "missing":
                    record.pop("systemd_state_before")
                else:
                    record["systemd_state_before"]["deadlock-api.service"]["active"] = "active"
                state.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="ascii")
                state.chmod(0o600)
                (self.root / "systemctl.log").write_text("", encoding="ascii")
                deploy = self.copy_deploy_script_with_fault(
                    f"deploy-first-install-{mutation}-receipt.sh", None, None, systemctl
                )
                result = self.run_script(
                    deploy,
                    "--resume",
                    "--app-dir",
                    str(self.app_dir),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(state.exists())
                self.assertTrue(candidate.exists())
                self.assertEqual((self.root / "systemctl.log").read_text(), "")

    def test_mutable_first_install_staged_failure_uses_optional_snapshot_policy(self) -> None:
        """A staged first-install failure cleans only a safe nullable receipt."""

        candidate = self.create_wrapper_transaction(None, None, "mutable-first-install")
        # create_wrapper_transaction deliberately leaves the initial receipt at
        # prepared unless it records a snapshot. Advance it to the exact
        # pre-migration staged boundary with no service snapshot at all.
        self.run_transaction("phase", "--expected", "prepared", "--phase", "venv-transitioned")
        self.run_transaction("phase", "--expected", "venv-transitioned", "--phase", "staged")
        systemctl, systemctl_log = self.write_failing_systemctl("mutable-first-install")
        artifact = self.root / "mutable-first-install.tar.gz"
        artifact.write_bytes(b"not reached")
        failed = self.copy_initial_deploy_with_fault(
            "deploy-mutable-first-install-failure.sh",
            systemctl,
            '  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"\n',
            '  /bin/false\n',
        )

        result = self.run_script(
            failed,
            "--artifact",
            str(artifact),
            "--bootstrap-release",
            str(self.root / "post-bootstrap-release-fixture"),
            "--app-dir",
            str(self.app_dir),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(systemctl_log.exists())
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())

    def test_mutable_first_install_abort_accepts_only_strict_inactive_snapshot(self) -> None:
        """Nullable abort cleanup accepts absent or complete inactive state only."""

        for label, mutation in (
            ("active", lambda record: record["service_state_before"].__setitem__("deadlock-api", "active")),
            ("enabled", lambda record: record["service_enabled_before"].__setitem__("deadlock-api", "enabled")),
            ("partial", lambda record: record.pop("timer_enabled_before")),
        ):
            with self.subTest(label=label):
                if label != "active":
                    self.tearDown()
                    self.setUp()
                candidate = self.create_wrapper_transaction(
                    None,
                    None,
                    f"mutable-first-install-{label}",
                    complete_snapshot=True,
                )
                state = self.shared / STATE_NAME
                record = json.loads(state.read_text(encoding="ascii"))
                mutation(record)
                state.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="ascii")
                state.chmod(0o600)
                systemctl, systemctl_log = self.write_failing_systemctl(
                    f"mutable-first-install-abort-{label}"
                )
                abort = self.copy_abort_script_with_systemctl(systemctl)
                result = self.run_script(
                    abort,
                    "--abort-retained",
                    "--confirm-migration-not-reversed",
                    "--app-dir",
                    str(self.app_dir),
                    check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(state.exists())
                self.assertTrue(candidate.exists())
                self.assertFalse(systemctl_log.exists())

    def test_mutable_abort_retained_staged_nullable_topologies(self) -> None:
        """The staged map covers current-only cleanup and rejects drift."""

        current, candidate = self.prepare_current_only_staged_transaction(
            "mutable-current-only-staged"
        )
        self.prepare_wrapper_cache_purge(candidate)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse(candidate.exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)

        self.tearDown()
        self.setUp()
        current, candidate = self.prepare_current_only_staged_transaction(
            "mutable-current-only-staged-invalid"
        )
        candidate_pointer = self.app_dir / "current"
        candidate_pointer.unlink()
        candidate_pointer.symlink_to(candidate)
        systemctl, systemctl_log = self.write_failing_systemctl(
            "mutable-current-only-staged-invalid"
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertTrue(candidate.exists())
        self.assertFalse(systemctl_log.exists())

    def test_sigkill_after_snapshot_leaves_abortable_receipt_without_transaction(
        self,
    ) -> None:
        self.install_flat_test_host_tools()
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
            current_release_slug="gha-122-1-bbbbbbbbbbbb",
            current_source_sha="b" * 40,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        artifact = self.root / f"{candidate.name}.tar.gz"
        write_authenticated_candidate_artifact(
            artifact,
            release_slug=candidate.name,
            source_sha="a" * 40,
        )
        gate_env = self.install_candidate_gate_receipts(
            candidate,
            current,
            target_archive_sha=hashlib.sha256(artifact.read_bytes()).hexdigest(),
        )
        # The fresh deploy first records a pre-quiesce receipt for this target.
        # Keep the authenticated archive/acceptance metadata, but leave the
        # candidate pathname absent until the installer promotes it.
        self.assertEqual(candidate.parent, self.releases)
        self.assertFalse(candidate.is_symlink())
        shutil.rmtree(candidate)
        self.install_isolated_public_gate_cli()
        self.add_runtime_stubs(current)
        (self.shared / STATE_NAME).unlink()
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-health-monitor.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        interrupted = self.copy_initial_deploy_with_fault(
            "deploy-after-snapshot-kill.sh",
            systemctl,
            '  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"\n',
            '  /bin/kill -KILL "$$"\n'
            '  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"\n',
        )
        (self.shared / ".env.platform").write_text(
            "PLATFORM_ENVIRONMENT=production\nPLATFORM_TESTING=1\n",
            encoding="ascii",
        )
        (self.shared / ".env.platform").chmod(0o600)
        result = self.run_script(
            interrupted,
            "--artifact",
            str(artifact),
            "--bootstrap-release",
            str(self.root / "post-bootstrap-release-fixture"),
            "--app-dir",
            str(self.app_dir),
            env=gate_env,
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertEqual(self.state_phase(), "quiesce-pending")
        self.assertFalse((self.shared / ".release-quiesce.json").exists())
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text()),
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-health-monitor.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            },
        )

        self.prepare_wrapper_cache_purge(current)
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        final_state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertEqual(final_state["deadlock-api"], "active")
        self.assertEqual(final_state["deadlock-worker"], "inactive")
        self.assertEqual(final_state["deadlock-web"], "active")
        self.assertEqual(final_state["deadlock-cloudflare-ips.timer"], "inactive")

    def test_stage_failure_recovers_pre_active_services_without_swallowing_failure(
        self,
    ) -> None:
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.prepare_wrapper_cache_purge(candidate)
        (self.shared / STATE_NAME).unlink()
        artifact = self.root / "stage-failure.tar.gz"
        artifact.write_bytes(b"not reached")
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "inactive",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        failed = self.copy_initial_deploy_with_fault(
            "deploy-stage-failure.sh",
            systemctl,
            '  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"\n',
            '  install -d -o root -g root -m 0755 "$APP_DIR/releases/stage-failure"\n'
            "  /bin/false\n",
        )
        result = self.run_script(
            failed,
            "--artifact",
            str(artifact),
            "--bootstrap-release",
            str(self.root / "post-bootstrap-release-fixture"),
            "--app-dir",
            str(self.app_dir),
            env=self.runtime_env(label="previous"),
            check=False,
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertFalse((self.releases / "stage-failure").exists())
        final_state = json.loads((self.root / "systemd-state.json").read_text())
        self.assertEqual(final_state["deadlock-api"], "active")
        self.assertEqual(final_state["deadlock-worker"], "inactive")
        self.assertEqual(final_state["deadlock-web"], "active")
        self.assertEqual(final_state["deadlock-cloudflare-ips.timer"], "active")

    def test_deploy_lock_contention_blocks_preflight_and_quiesce(self) -> None:
        current, _previous, _candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
        )
        self.add_runtime_stubs(current)
        (self.shared / STATE_NAME).unlink()
        artifact = self.root / "lock-contention.tar.gz"
        artifact.write_bytes(b"not reached")
        initial_states = {
            "deadlock-api": "active",
            "deadlock-worker": "inactive",
            "deadlock-web": "active",
            "deadlock-cloudflare-ips.timer": "active",
            "deadlock-cloudflare-ips.service": "inactive",
        }
        systemctl = self.write_stateful_systemctl(initial_states)
        failed = self.copy_initial_deploy_with_fault(
            "deploy-lock-contention.sh",
            systemctl,
            '  "$INSTALL_TOOL" --stage-only "$ARTIFACT" "$APP_DIR"\n',
            "  /bin/false\n",
        )
        assert self._release_lock is not None
        try:
            self._release_lock.acquire(nonblocking=True)
            result = self.run_script(
                failed,
                "--artifact",
                str(artifact),
                "--bootstrap-release",
                str(self.root / "post-bootstrap-release-fixture"),
                "--app-dir",
                str(self.app_dir),
                check=False,
            )
        finally:
            self._release_lock.release()

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual(
            json.loads((self.root / "systemd-state.json").read_text()),
            initial_states,
        )
        self.assertEqual((self.root / "systemctl.log").read_text(), "")

    def test_first_quiesce_gate_diagnostics_are_closed_and_preserve_success_path(self) -> None:
        """Exercise the real first-quiesce caller with isolated tool doubles."""

        source = DEPLOY_SCRIPT.read_text(encoding="utf-8")

        def function_slice(name: str, next_marker: str) -> str:
            start = source.index(f"{name}() {{")
            return source[start:source.index(next_marker, start)]

        report = function_slice("report_candidate_gate_failure", "\nwhile [[ $# -gt 0 ]]")
        ensure = function_slice("ensure_public_gate_closed", "\nverify_quiesce_receipt() {")
        quiesce = function_slice("quiesce_runtime_writers", "\noriginal_current_from_transaction() {")
        no_restart = function_slice(
            "abort_unchanged_preclose_quiesce_without_restart",
            "\nrecover_failure_quiesce_only() {",
        )
        disk_check = function_slice(
            "verify_unchanged_preclose_disk_state",
            "\nabort_unchanged_preclose_quiesce_without_restart() {",
        )
        self.assertIn(
            "ensure_public_gate_closed || {\n    public_status failed candidate_gate >&2\n    return 1\n  }",
            quiesce,
        )
        self.assertIn('vhost_path, "candidate_vhost_identity", None', disk_check)
        self.assertIn('snippet_path, "gate_snippet_open_identity", b"# Public-origin maintenance gate open.', disk_check)
        self.assertIn('gate.get(field) != identity', disk_check)
        self.assertIn('content != expected_bytes', disk_check)
        self.assertIn('.release-transaction.json', no_restart)
        self.assertIn('.migration-state.json', no_restart)
        self.assertIn('PUBLIC_GATE_CLOSE_NO_MUTATION" -eq 1', source)
        self.assertIn('QUIESCE_CREATED_THIS_RUN=1', source)
        no_restart_fixture = no_restart.replace(
            "verify_unchanged_preclose_disk_state || return 1",
            "verify_unchanged_opened_gate_on_disk || return 1",
        )
        self.assertEqual(no_restart.count("verify_unchanged_preclose_disk_state || return 1"), 2)
        abort_call = (
            '  /usr/bin/python3 -I "$TRANSACTION_TOOL" abort-quiesce \\\n'
            '    --state "$QUIESCE_STATE" >/dev/null 2>/dev/null'
        )
        self.assertIn(abort_call, no_restart_fixture)
        no_restart_fixture = no_restart_fixture.replace(abort_call, "  abort_quiesce_stub")
        recovery_root = self.root / "preclose-recovery"
        app = recovery_root / "app"
        releases = app / "releases"
        shared = app / "shared"
        current = releases / "current-release"
        previous = releases / "previous-release"
        shared.mkdir(parents=True)
        current.mkdir(parents=True)
        previous.mkdir()
        (app / "current").symlink_to(current)
        (app / "previous").symlink_to(previous)
        recovery_script = recovery_root / "recovery.sh"
        recovery_script.write_text(
            "set +e\n" + no_restart_fixture
            + "\nquiesce_receipt_exists() { return 0; }\n"
            + "verify_quiesce_receipt() { return 0; }\n"
            + f"original_current_from_quiesce() {{ printf '%s\\n' {shlex.quote(str(current))}; }}\n"
            + f"quiesce_json() {{ printf '%s\\n' {shlex.quote(json.dumps({'previous_before': str(previous)}, separators=(',', ':')))}; }}\n"
            + f"json_field() {{ printf '%s\\n' {shlex.quote(str(previous))}; }}\n"
            + f"public_gate_receipt_snapshot() {{ printf '%s\\n' {shlex.quote('opened:' + 'a' * 64)}; }}\n"
            + "DISK_PROOF_COUNT=0; verify_unchanged_opened_gate_on_disk() { DISK_PROOF_COUNT=$((DISK_PROOF_COUNT + 1)); printf 'disk-proof\\n' >> \"$TEST_ACTIONS\"; if [ \"${TEST_DISK_MISMATCH:-0}\" = 1 ] && [ \"$DISK_PROOF_COUNT\" -eq 2 ]; then return 1; fi; }\n"
            + "run_systemctl() { [ \"$1\" = list-jobs ] && return 0; return 3; }\n"
            + "load_quiesce_service_state() { DEADLOCK_API_STATE=active; DEADLOCK_WORKER_STATE=active; DEADLOCK_WEB_STATE=active; CLOUDFLARE_TIMER_STATE=active; DEADLOCK_API_ENABLED=enabled; DEADLOCK_WORKER_ENABLED=enabled; DEADLOCK_WEB_ENABLED=enabled; CLOUDFLARE_TIMER_ENABLED=enabled; }\n"
            + "read_unit_state() { if [ \"$TEST_RUNTIME_MISMATCH\" = 1 ] && [ \"$1\" = deadlock-api ]; then printf inactive; else printf active; fi; }\n"
            + "read_unit_enabled() { printf enabled; }\n"
            + "abort_quiesce_stub() { printf 'abort-quiesce\\n' >> \"$TEST_ACTIONS\"; }\n"
            + "APP_DIR=\"$TEST_APP\"; SHARED_DIR=\"$TEST_SHARED\"; QUIESCE_STATE=\"$TEST_SHARED/.release-operation.json\"; TRANSACTION_TOOL=/fixed/trusted-helper; VHOST_AVAILABLE=/fixture/vhost; PUBLIC_GATE_SNIPPET=/fixture/snippet\n"
            + "PUBLIC_GATE_CLOSE_NO_MUTATION=1; PUBLIC_GATE_CLOSE_UNCHANGED_RECEIPT=opened:"
            + "a" * 64 + "; QUIESCE_CREATED_THIS_RUN=1; WRITERS_QUIESCED=0; CLOSE_GATE_RECOVERY_HOLD=0\n"
            + "abort_unchanged_preclose_quiesce_without_restart; result=$?; printf 'RESULT=%s\\n' \"$result\"; exit 0\n",
            encoding="utf-8",
        )
        recovery_script.chmod(0o700)

        def run_preclose_recovery(
            *, mismatch: bool = False, new_quiesce: bool = True, pending_marker: str | None = None,
            disk_mismatch: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            actions = recovery_root / "actions"
            actions.unlink(missing_ok=True)
            marker_path = shared / pending_marker if pending_marker is not None else None
            if marker_path is not None:
                marker_path.touch()
            script_text = recovery_script.read_text(encoding="utf-8").replace(
                "QUIESCE_CREATED_THIS_RUN=1; WRITERS_QUIESCED=0; CLOSE_GATE_RECOVERY_HOLD=0",
                f"QUIESCE_CREATED_THIS_RUN={1 if new_quiesce else 0}; WRITERS_QUIESCED=0; CLOSE_GATE_RECOVERY_HOLD=0",
            )
            recovery_script.write_text(script_text, encoding="utf-8")
            environment = os.environ.copy()
            environment.update({
                "TEST_ACTIONS": str(actions), "TEST_APP": str(app), "TEST_SHARED": str(shared),
                "TEST_RUNTIME_MISMATCH": "1" if mismatch else "0",
                "TEST_DISK_MISMATCH": "1" if disk_mismatch else "0",
            })
            try:
                return subprocess.run(
                    ["/bin/bash", str(recovery_script)], cwd=recovery_root,
                    env=environment, text=True, capture_output=True, timeout=5, check=False,
                )
            finally:
                recovery_script.write_text(
                    script_text.replace(
                        f"QUIESCE_CREATED_THIS_RUN={1 if new_quiesce else 0}; WRITERS_QUIESCED=0; CLOSE_GATE_RECOVERY_HOLD=0",
                        "QUIESCE_CREATED_THIS_RUN=1; WRITERS_QUIESCED=0; CLOSE_GATE_RECOVERY_HOLD=0",
                    ),
                    encoding="utf-8",
                )
                if marker_path is not None:
                    marker_path.unlink(missing_ok=True)

        unchanged_preclose = run_preclose_recovery()
        self.assertEqual(unchanged_preclose.returncode, 0, unchanged_preclose.stderr)
        self.assertIn("RESULT=0", unchanged_preclose.stdout)
        self.assertEqual((recovery_root / "actions").read_text(encoding="ascii").splitlines(), ["disk-proof", "disk-proof", "abort-quiesce"])
        changed_runtime = run_preclose_recovery(mismatch=True)
        self.assertEqual(changed_runtime.returncode, 0, changed_runtime.stderr)
        self.assertIn("RESULT=2", changed_runtime.stdout)
        self.assertEqual((recovery_root / "actions").read_text(encoding="ascii").splitlines(), ["disk-proof"])
        changed_disk = run_preclose_recovery(disk_mismatch=True)
        self.assertEqual(changed_disk.returncode, 0, changed_disk.stderr)
        self.assertIn("RESULT=1", changed_disk.stdout)
        self.assertEqual((recovery_root / "actions").read_text(encoding="ascii").splitlines(), ["disk-proof", "disk-proof"])
        resumed_record = run_preclose_recovery(new_quiesce=False)
        self.assertEqual(resumed_record.returncode, 0, resumed_record.stderr)
        self.assertIn("RESULT=1", resumed_record.stdout)
        self.assertFalse((recovery_root / "actions").exists())
        legacy_marker = run_preclose_recovery(pending_marker=".release-transaction.json")
        self.assertEqual(legacy_marker.returncode, 0, legacy_marker.stderr)
        self.assertIn("RESULT=1", legacy_marker.stdout)
        self.assertFalse((recovery_root / "actions").exists())
        migration_marker = run_preclose_recovery(pending_marker=".migration-state.json")
        self.assertEqual(migration_marker.returncode, 0, migration_marker.stderr)
        self.assertIn("RESULT=1", migration_marker.stdout)
        self.assertFalse((recovery_root / "actions").exists())
        shared = self.root / "shared"
        shared.mkdir()
        state_path = shared / ".release-operation.json"
        gate_path = shared / ".release-public-gate.json"
        public_gate_tool = self.root / "platform_nginx_public_gate.py"
        transaction_tool = self.root / "platform_release_transaction.py"
        call_log = self.root / "gate-calls.log"
        public_gate_tool.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args=sys.argv[1:]\n"
            "diagnostic='--diagnostic' in args\n"
            "args=[item for item in args if item != '--diagnostic']\n"
            "command=args[0]\n"
            "options=dict(zip(args[1::2], args[2::2]))\n"
            "with open(os.environ['TEST_GATE_CALL_LOG'], 'a', encoding='ascii') as f: f.write(command+'\\n')\n"
            "if os.environ.get('TEST_GATE_FAILURE') == command: raise SystemExit(17)\n"
            "if command == 'close':\n"
            "    if not diagnostic or options.get('--expected-current') != '/fixture/current': raise SystemExit(18)\n"
            "    with open(options['--receipt'], 'w', encoding='ascii') as f: json.dump({'state':'closed'}, f)\n"
            "elif command == 'verify-closed' and not diagnostic: raise SystemExit(19)\n",
            encoding="ascii",
        )
        public_gate_tool.chmod(0o755)
        public_gate_tool_bytes = public_gate_tool.read_bytes()
        transaction_tool.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "command=sys.argv[1]\n"
            "args=sys.argv[2:]\n"
            "options=dict(zip(args[::2], args[1::2]))\n"
            "with open(os.environ['TEST_GATE_CALL_LOG'], 'a', encoding='ascii') as f: f.write(command+'\\n')\n"
            "if command == 'bind-public-gate-close':\n"
            "    import json\n"
            "    with open(options['--gate-receipt'], encoding='ascii') as f: receipt=json.load(f)\n"
            "    if receipt.get('state') != 'closed': raise SystemExit(24)\n"
            "    if os.environ.get('TEST_GATE_FAILURE') == 'bind': raise SystemExit(23)\n",
            encoding="ascii",
        )
        transaction_tool.chmod(0o755)
        shell = self.root / "first-quiesce-gate-fixture.sh"
        shell.write_text(
            "set +e\n" + report
            + "\npublic_status() { printf 'RELEASE_DEPLOY schema=1 status=%s class=%s\\n' \"$1\" \"$2\"; }\n"
            + ensure
            + "\nquiesce_receipt_exists() { return 1; }\n"
            + "transaction_exists() { return 1; }\n"
            + "capture_pre_migration_service_state() { return 0; }\n"
            + "prepare_quiesce_receipt() { return 0; }\n"
            + "verify_quiesce_receipt() { return 0; }\n"
            + quiesce
            + "\nquiesce_runtime_writers\nresult=$?\nprintf 'CALLER_EXIT=%s\\n' \"$result\"\nexit 0\n",
            encoding="utf-8",
        )

        def run_case(
            *, failure: str = "", state_bytes: bytes = b'{"current_before":"/fixture/current","previous_before":null}\n',
            gate_bytes: bytes | None = None, omit_tool: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            state_path.write_bytes(state_bytes)
            state_path.chmod(0o600)
            if gate_bytes is None:
                gate_path.unlink(missing_ok=True)
            else:
                gate_path.write_bytes(gate_bytes)
                gate_path.chmod(0o600)
            if omit_tool:
                public_gate_tool.unlink(missing_ok=True)
            else:
                public_gate_tool.write_bytes(public_gate_tool_bytes)
                public_gate_tool.chmod(0o755)
            call_log.unlink(missing_ok=True)
            environment = os.environ.copy()
            environment.update({
                "PUBLIC_GATE_TOOL": str(public_gate_tool),
                "TRANSACTION_TOOL": str(transaction_tool),
                "TRANSACTION_STATE": str(state_path),
                "SHARED_DIR": str(shared),
                "APP_DIR": str(self.root / "app"),
                "CANDIDATE_HINT": str(self.root / "releases" / "candidate"),
                "CANDIDATE_SOURCE_SHA": "a" * 40,
                "CANDIDATE_ARTIFACT_SHA256": "b" * 64,
                "WRITERS_QUIESCED": "0",
                "INITIAL_INSTALL": "1",
                "TEST_GATE_FAILURE": failure,
                "TEST_GATE_CALL_LOG": str(call_log),
            })
            return subprocess.run(
                ["/bin/bash", str(shell)], cwd=self.root, env=environment,
                text=True, capture_output=True, timeout=5, check=False,
            )

        cases = (
            ("tool_missing_or_unsafe", {"omit_tool": True}),
            ("transaction_parse", {"state_bytes": b"not-json\n"}),
            ("gate_receipt_parse", {"gate_bytes": b"not-json\n"}),
            ("close", {"failure": "close"}),
            ("bind", {"failure": "bind"}),
            ("verify", {"failure": "verify-closed"}),
        )
        for phase, options in cases:
            with self.subTest(phase=phase):
                result = run_case(**options)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("CALLER_EXIT=1", result.stdout)
                self.assertIn(
                    f"RELEASE_DEPLOY_DIAG schema=1 status=failed stage=public_gate_close phase={phase}",
                    result.stderr,
                )
                self.assertIn("RELEASE_DEPLOY schema=1 status=failed class=candidate_gate", result.stderr)

        success = run_case()
        self.assertEqual(success.returncode, 0, success.stderr)
        self.assertIn("CALLER_EXIT=0", success.stdout)
        self.assertNotIn("RELEASE_DEPLOY_DIAG", success.stderr)
        self.assertEqual(call_log.read_text(encoding="ascii").splitlines(), [
            "close", "bind-public-gate-close", "verify-closed",
        ])

        resumed_from_open = run_case(gate_bytes=b'{"state":"opened"}\n')
        self.assertEqual(resumed_from_open.returncode, 0, resumed_from_open.stderr)
        self.assertIn("CALLER_EXIT=0", resumed_from_open.stdout)
        self.assertEqual(call_log.read_text(encoding="ascii").splitlines(), [
            "close", "bind-public-gate-close", "verify-closed",
        ])

        resumed_closing = run_case(gate_bytes=b'{"state":"closing"}\n')
        self.assertEqual(resumed_closing.returncode, 0, resumed_closing.stderr)
        self.assertEqual(call_log.read_text(encoding="ascii").splitlines(), [
            "close", "bind-public-gate-close", "verify-closed",
        ])

        already_closed = run_case(gate_bytes=b'{"state":"closed"}\n')
        self.assertEqual(already_closed.returncode, 0, already_closed.stderr)
        self.assertEqual(call_log.read_text(encoding="ascii").splitlines(), [
            "bind-public-gate-close", "verify-closed",
        ])

        resumed_baseline_restored = run_case(
            gate_bytes=b'{"state":"baseline-restored"}\n'
        )
        self.assertEqual(
            resumed_baseline_restored.returncode, 0, resumed_baseline_restored.stderr
        )
        self.assertEqual(call_log.read_text(encoding="ascii").splitlines(), [
            "close", "bind-public-gate-close", "verify-closed",
        ])

        unexpected_state = run_case(gate_bytes=b'{"state":"open-ish"}\n')
        self.assertEqual(unexpected_state.returncode, 0, unexpected_state.stderr)
        self.assertIn("CALLER_EXIT=1", unexpected_state.stdout)
        self.assertIn(
            "RELEASE_DEPLOY_DIAG schema=1 status=failed stage=public_gate_close phase=gate_receipt_parse",
            unexpected_state.stderr,
        )
        self.assertFalse(call_log.exists())

    def test_killed_release_body_cannot_leave_a_background_child_holding_lock(
        self,
    ) -> None:
        """The lock supervisor must close the descriptor before body children run."""
        helper = self.root / "platform_release_lock.sh"
        self.install_test_lock_helper(helper)
        child_pid_file = self.root / "child.pid"
        script = self.root / "lock-body-kill.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            "set -Eeuo pipefail\n"
            f"source {shlex.quote(str(helper))}\n"
            "ORIGINAL_ARGS=(\"$@\")\n"
            "platform_release_lock_supervise \"${ORIGINAL_ARGS[@]}\"\n"
            "[[ \"${PLATFORM_RELEASE_LOCK_SUPERVISED:-}\" == 1 ]] || exit 0\n"
            "platform_release_lock_open\n"
            f"/bin/sleep 30 >/dev/null 2>&1 </dev/null & child=$!; printf '%s\\n' \"$child\" > {shlex.quote(str(child_pid_file))}\n"
            "/bin/kill -KILL \"$$\"\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        env = {
            "PLATFORM_ENVIRONMENT": "test",
            "PLATFORM_TESTING": "1",
        }
        child_pid = None
        try:
            result = self.run_script(script, env=env, check=False)
            self.assertNotEqual(result.returncode, 0)
            child_pid = int(child_pid_file.read_text(encoding="ascii").strip())
            assert self._release_lock is not None
            self._release_lock.acquire(nonblocking=True)
            self._release_lock.release()
        finally:
            if child_pid is not None:
                try:
                    command_line = Path(f"/proc/{child_pid}/cmdline").read_bytes()
                except OSError:
                    command_line = b""
                if b"sleep" in command_line:
                    try:
                        os.kill(child_pid, 15)
                    except ProcessLookupError:
                        pass

    def test_inherited_release_fd_is_rejected_without_root_path_or_body(self) -> None:
        helper = self.root / "platform_release_lock.sh"
        self.install_test_lock_helper(helper)
        child_pid_file = self.root / "inherited-child.pid"
        script = self.root / "inherited-lock-body-kill.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            "set -Eeuo pipefail\n"
            f"source {shlex.quote(str(helper))}\n"
            "ORIGINAL_ARGS=(\"$@\")\n"
            "platform_release_lock_supervise \"${ORIGINAL_ARGS[@]}\"\n"
            "[[ \"${PLATFORM_RELEASE_LOCK_SUPERVISED:-}\" == 1 ]] || exit 0\n"
            "platform_release_lock_open\n"
            f"/bin/sleep 30 >/dev/null 2>&1 </dev/null & child=$!; printf '%s\\n' \"$child\" > {shlex.quote(str(child_pid_file))}\n"
            "/bin/kill -KILL \"$$\"\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        env = {"PLATFORM_ENVIRONMENT": "test", "PLATFORM_TESTING": "1"}
        assert self._release_lock is not None
        lock_fd = self._release_lock.fd
        child_pid = None
        try:
            self._release_lock.acquire(nonblocking=True)
            env["PLATFORM_RELEASE_LOCK_FD"] = str(lock_fd)
            result = subprocess.run(
                [str(script)],
                cwd=REPO_ROOT,
                env={**os.environ, **env},
                pass_fds=(lock_fd,),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                timeout=120,
            )
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertFalse(child_pid_file.exists(), result.stderr)
        finally:
            self._release_lock.release()
        try:
            self._release_lock.acquire(nonblocking=True)
            self._release_lock.release()
        finally:
            if child_pid is not None:
                try:
                    command_line = Path(f"/proc/{child_pid}/cmdline").read_bytes()
                except OSError:
                    command_line = b""
                if b"sleep" in command_line:
                    try:
                        os.kill(child_pid, 15)
                    except ProcessLookupError:
                        pass

    def test_abort_restart_failure_retains_receipt_and_repeated_abort_recovers(self) -> None:
        """Retry recorded systemd restoration with the scoped runtime stub."""

        legacy_runtime_sha = live_qa_runtime.LEGACY_RUNTIME_REPORTER_SOURCE_SHA
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
            current_release_slug=f"gha-122-1-{legacy_runtime_sha[:12]}",
            current_source_sha=legacy_runtime_sha,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        # This test uses the custom runtime-restore stub to isolate its
        # systemd retry boundary. Typed source/provider recovery is exercised
        # by the dedicated live-QA runtime tests.
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.prepare_wrapper_cache_purge(candidate)
        self.candidate_gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.install_isolated_public_gate_cli()
        self.close_and_bind_candidate_public_gate(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
        )
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-failed"
        )
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env={
                "PLATFORM_TEST_UNITS_STATE": str(self.root / "units.state"),
                "PLATFORM_TEST_UNITS_LABEL": "previous",
                "PLATFORM_TEST_NGINX_STATE": str(self.root / "nginx.state"),
                "PLATFORM_TEST_NGINX_LABEL": "previous",
                "PLATFORM_TEST_SYSTEMCTL_FAIL_RESTART": "1",
            },
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.state_phase(), "recovery-restored")
        self.assertTrue((self.shared / STATE_NAME).exists())

        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            env={
                "PLATFORM_TEST_UNITS_STATE": str(self.root / "units.state"),
                "PLATFORM_TEST_UNITS_LABEL": "previous",
                "PLATFORM_TEST_NGINX_STATE": str(self.root / "nginx.state"),
                "PLATFORM_TEST_NGINX_LABEL": "previous",
            },
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.shared / STATE_NAME).exists())
        self.assertEqual((self.app_dir / "current").resolve(), current)

    def test_abort_refuses_release_identity_drift_before_service_restart(self) -> None:
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=active",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-failed"
        )
        moved = self.releases / "current-moved"
        current.rename(moved)
        replacement = self.releases / "current"
        replacement.mkdir()
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        result = self.run_script(
            abort,
            "--abort-retained",
            "--confirm-migration-not-reversed",
            "--app-dir",
            str(self.app_dir),
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.shared / STATE_NAME).exists())
        self.assertNotIn("restart", (self.root / "systemctl.log").read_text())

    def test_abort_refuses_lock_contention_before_recovery_or_restart(self) -> None:
        current, _previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            service_state_required=True,
        )
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(candidate)
        self.advance_install_state(candidate, current, phase="staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=active",
            "--service-state",
            "deadlock-worker=active",
            "--service-state",
            "deadlock-web=active",
            "--timer-active-before",
            "active",
        )
        self.run_transaction("phase", "--expected", "staged", "--phase", "migration-pending")
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-failed"
        )
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        abort = self.copy_abort_script_with_systemctl(systemctl)
        assert self._release_lock is not None
        try:
            self._release_lock.acquire(nonblocking=True)
            result = self.run_script(
                abort,
                "--abort-retained",
                "--confirm-migration-not-reversed",
                "--app-dir",
                str(self.app_dir),
                check=False,
            )
        finally:
            self._release_lock.release()

        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(self.state_phase(), "migration-failed")
        self.assertEqual((self.root / "systemctl.log").read_text(), "")

    def prepare_deploy_state(
        self, phase: str, *, leave_public_gate_closed: bool = False
    ) -> tuple[Path, Path, Path]:
        current, previous, candidate = self.prepare_install_state(
            with_fake_python=True,
            defer_staging=True,
            current_release_slug="gha-122-1-bbbbbbbbbbbb",
            current_source_sha="b" * 40,
            candidate_release_slug="gha-123-1-aaaaaaaaaaaa",
            candidate_source_sha="a" * 40,
        )
        self.add_runtime_stubs(candidate)
        self.candidate_gate_env = self.install_candidate_gate_receipts(candidate, current)
        self.install_isolated_public_gate_cli()
        self.install_isolated_candidate_host_smoke()
        self.close_and_bind_candidate_public_gate(candidate)
        if phase != "prepared":
            self.advance_install_state(candidate, current, phase="staged")
            self.run_transaction(
                "record-services",
                "--service-state",
                "deadlock-api=active",
                "--service-state",
                "deadlock-worker=active",
                "--service-state",
                "deadlock-web=active",
                "--timer-active-before",
                "active",
            )
            if phase == "activation-pending":
                self.advance_install_state(candidate, current, phase=phase)
                self.switch_pointer("previous", current)
                self.switch_pointer("current", candidate)
            else:
                self.advance_install_state(candidate, current, phase="services-restarted")
                self.switch_pointer("previous", current)
                self.switch_pointer("current", candidate)
                self.run_transaction(
                    "phase",
                    "--expected",
                    "services-restarted",
                    "--phase",
                    "nginx-pending",
                )
                if leave_public_gate_closed:
                    if phase != "host-smoke-passed":
                        raise AssertionError(
                            "a closed public gate fixture is only valid at host-smoke-passed"
                        )
                    self.stage_candidate_host_proof(candidate)
                else:
                    self.stage_and_open_candidate_host_gate(candidate)
                    self.run_transaction(
                        "phase",
                        "--expected",
                        "host-smoke-passed",
                        "--phase",
                        "nginx-applied",
                    )
                    if phase != "nginx-applied":
                        self.advance_install_state(candidate, current, phase=phase)
        self.install_isolated_c_systemd_installer(candidate, self.write_fake_systemctl())
        return current, previous, candidate

    def prepare_initial_systemd_activation_state(
        self, label: str, *, target_phase: str = "activation-pending"
    ) -> tuple[Path, Path, Path]:
        if target_phase not in {"staged", "activation-pending"}:
            raise AssertionError(f"unsupported initial-install fixture phase: {target_phase}")
        candidate_source_sha = hashlib.sha1(label.encode("ascii")).hexdigest()
        candidate_slug = f"gha-123-1-{candidate_source_sha[:12]}"
        candidate = self.add_release(candidate_slug)
        candidate_metadata = candidate / "RELEASE.json"
        candidate_metadata.chmod(0o644)
        candidate_metadata.write_text(
            json.dumps({
                "release_slug": candidate_slug,
                "source_git_commit": candidate_source_sha,
            }) + "\n",
            encoding="ascii",
        )
        candidate_metadata.chmod(0o444)
        (candidate / ".rollback").mkdir()
        peer = self.shared / f".venv-install-{candidate.name}.0000"
        self.add_fake_venv(peer, marker="first-install")
        self.run_transaction(
            "create",
            "--operation",
            "install",
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--shared-venv",
            str(self.shared / "venv"),
            "--peer",
            str(peer),
            "--snapshot",
            str(candidate / ".rollback" / "shared-venv-before-install"),
            "--transition",
            "create",
        )
        self.add_runtime_stubs(candidate)
        systemctl = self.write_initial_systemctl()
        self.install_isolated_c_systemd_installer(candidate, systemctl)
        self.install_isolated_public_gate_cli()
        self.candidate_gate_env = self.install_candidate_gate_receipts(
            candidate, None
        )
        self.close_and_bind_candidate_public_gate(candidate)
        self.run_transaction("rename", "--mode", "activate-created")
        self.install_isolated_candidate_host_smoke()
        self.run_transaction(
            "phase", "--expected", "prepared", "--phase", "venv-transitioned"
        )
        self.run_transaction(
            "phase", "--expected", "venv-transitioned", "--phase", "staged"
        )
        self.run_transaction("capture-initial-systemd", "--systemctl", str(systemctl))
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=inactive",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
            "--service-enabled",
            "deadlock-api=disabled",
            "--service-enabled",
            "deadlock-worker=disabled",
            "--service-enabled",
            "deadlock-web=disabled",
            "--timer-enabled-before",
            "disabled",
        )
        if target_phase == "staged":
            return candidate, systemctl, self.root / "systemd-enabled.json"
        self.run_transaction(
            "phase", "--expected", "staged", "--phase", "migration-pending"
        )
        self.run_transaction(
            "phase", "--expected", "migration-pending", "--phase", "migration-applied"
        )
        self.switch_pointer("current", candidate)
        self.run_transaction(
            "phase", "--expected", "migration-applied", "--phase", "current-switched"
        )
        self.run_transaction(
            "phase", "--expected", "current-switched", "--phase", "pointers-switched"
        )
        self.run_transaction(
            "phase", "--expected", "pointers-switched", "--phase", "activation-pending"
        )
        return candidate, systemctl, self.root / "systemd-enabled.json"

    def advance_initial_systemd_activation_to_phase(
        self, candidate: Path, *, target_phase: str
    ) -> None:
        """Follow first-install restart/activation order before Nginx gating."""

        transitions = (
            ("activation-pending", "services-restarted"),
            ("services-restarted", "systemd-activation-pending"),
            ("systemd-activation-pending", "systemd-activated"),
        )
        self.assertEqual((self.app_dir / "current").resolve(), candidate)
        allowed_targets = {phase for transition in transitions for phase in transition}
        if target_phase not in allowed_targets:
            raise AssertionError(f"unsupported initial activation phase: {target_phase}")
        for expected, next_phase in transitions:
            if self.state_phase() != expected:
                raise AssertionError(
                    f"initial activation fixture expected {expected}, found {self.state_phase()}"
                )
            self.run_transaction("phase", "--expected", expected, "--phase", next_phase)
            if next_phase == target_phase:
                return
        if self.state_phase() != target_phase:
            raise AssertionError(f"initial activation fixture did not reach {target_phase}")

    def install_test_cache_purge_diagnostic_cli(self) -> None:
        """Add private cache-purge breadcrumbs to this test's copied helper."""

        transaction_tool = self.tools_dir / "platform_release_transaction.py"
        source = transaction_tool.read_text(encoding="utf-8")
        fixed_python_entrypoint = Path("/usr/bin/python3.12")

        def source_literal(value: str) -> str:
            return f"        {json.dumps(value)}\n"

        child_mark = (
            "exec('def mark(code):\\n"
            "    path = os.environ.get(\"PLATFORM_TEST_CACHE_PURGE_DIAGNOSTIC_PATH\")\\n"
            "    if path is None: return\\n"
            "    descriptor = None\\n"
            "    try:\\n"
            "        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)\\n"
            "        metadata = os.fstat(descriptor)\\n"
            "        if not (stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0 and metadata.st_nlink == 1 and stat.S_IMODE(metadata.st_mode) == 0o600): return\\n"
            "        os.write(descriptor, (code + chr(10)).encode(\"ascii\"))\\n"
            "    except OSError:\\n"
            "        pass\\n"
            "    finally:\\n"
            "        if descriptor is not None:\\n"
            "            try: os.close(descriptor)\\n"
            "            except OSError: pass'); "
        )
        child_replacements = (
            (
                '        "import asyncio, pathlib, sys; "\n',
                source_literal("import asyncio, json, os, pathlib, stat, sys; ")
                + source_literal(child_mark)
                + source_literal("mark('s'); "),
            ),
            (
                '        "from app.services.tournament_profile_access import purge_legacy_profile_access_cache; "\n',
                source_literal(
                    "from app.services.tournament_profile_access import "
                    "purge_legacy_profile_access_cache; "
                )
                + source_literal("mark('i'); ")
                + source_literal("mark('c'); "),
            ),
            (
                '        "result = asyncio.run(purge_legacy_profile_access_cache()); "\n',
                source_literal("result = asyncio.run(purge_legacy_profile_access_cache()); ")
                + source_literal("mark('r'); "),
            ),
            (
                '        "raise SystemExit(0 if type(result) is int and result >= 0 else 1)"\n',
                source_literal(
                    "mark('v' if type(result) is int and result >= 0 else 'x'); "
                )
                + source_literal(
                    "raise SystemExit(0 if type(result) is int and result >= 0 else 1)"
                ),
            ),
        )
        for original, replacement in child_replacements:
            self.assertEqual(source.count(original), 1)
            source = source.replace(original, replacement, 1)

        child_env = (
            '    child_env = {\n'
            '        "HOME": "/root",\n'
            '        "PATH": "/usr/bin:/bin",\n'
            '        "PLATFORM_REDIS_URL": redis_url,\n'
            '        "PLATFORM_SHARED_DIR": str(shared),\n'
            '        "PLATFORM_ENVIRONMENT": "production",\n'
            '    }\n'
        )
        child_env_with_diagnostic = child_env + (
            '    test_diagnostic_path = os.environ.get(\n'
            '        "PLATFORM_TEST_CACHE_PURGE_DIAGNOSTIC_PATH"\n'
            '    )\n'
            '    if test_diagnostic_path is not None:\n'
            '        child_env["PLATFORM_TEST_CACHE_PURGE_DIAGNOSTIC_PATH"] = test_diagnostic_path\n'
        )
        self.assertEqual(source.count(child_env), 1)
        source = source.replace(child_env, child_env_with_diagnostic, 1)

        unsafe_interpreter_guard = (
            '    ):\n'
            '        raise TransactionError("cache purge candidate interpreter is unsafe")\n'
        )
        unsafe_interpreter_guard_with_diagnostic = (
            '    ):\n'
            '        try:\n'
            '            _test_path_context = _platform_test_cache_purge_context(\n'
            '                record, venv, python_metadata, resolved_python,\n'
            '                Path("/usr/bin/python3.12"),\n'
            f'                Path({str(fixed_python_entrypoint)!r}),\n'
            f'                Path({str(self.root)!r}),\n'
            '            )\n'
            '        except Exception:\n'
            '            _test_path_context = {\n'
            '                "entry_kind": "unavailable",\n'
            '                "fixed_entrypoint_kind": "unavailable",\n'
            '                "selected_venv_location": "unavailable",\n'
            '                "selected_identity_role": "unavailable",\n'
            '                "resolved_path_relation": "unavailable",\n'
            '                "resolved_matches_fixed_canonical": None,\n'
            '                "guard_expected_matches_fixed_canonical": None,\n'
            '            }\n'
            '        try:\n'
            '            _platform_test_cache_purge_trace(\n'
            '                "purge-legacy-profile-access-cache", None,\n'
            '                [label for failed, label in (\n'
            '                    (not (stat.S_ISLNK(python_metadata.st_mode)\n'
            '                          or stat.S_ISREG(python_metadata.st_mode)), "python_entry_type"),\n'
            '                    (not stat.S_ISREG(resolved_metadata.st_mode), "resolved_target_type"),\n'
            '                    (resolved_metadata.st_uid != 0, "owner"),\n'
            '                    (bool(stat.S_IMODE(resolved_metadata.st_mode) & 0o022), "mode"),\n'
            '                    (not os.access(resolved_python, os.X_OK), "executable"),\n'
            '                    (resolved_python != Path("/usr/bin/python3.12"), "path"),\n'
            '                ) if failed],\n'
            '                path_context=_test_path_context,\n'
            '            )\n'
            '        except Exception:\n'
            '            pass\n'
            '        raise TransactionError("cache purge candidate interpreter is unsafe")\n'
        )
        self.assertEqual(source.count(unsafe_interpreter_guard), 1)
        source = source.replace(
            unsafe_interpreter_guard, unsafe_interpreter_guard_with_diagnostic, 1
        )

        diagnostic_helper = """\
def _platform_test_cache_purge_context(
    record, venv, python_metadata, resolved_python,
    guard_expected_path, fixed_entrypoint, fixture_root,
):
    context = {
        "entry_kind": "unavailable",
        "fixed_entrypoint_kind": "unavailable",
        "selected_venv_location": "unavailable",
        "selected_identity_role": "unavailable",
        "resolved_path_relation": "unavailable",
        "resolved_matches_fixed_canonical": None,
        "guard_expected_matches_fixed_canonical": None,
    }
    try:
        mode = python_metadata.st_mode
        if stat.S_ISLNK(mode):
            context["entry_kind"] = "symlink"
        elif stat.S_ISREG(mode):
            context["entry_kind"] = "regular"
        else:
            context["entry_kind"] = "other"

        try:
            fixed_metadata = fixed_entrypoint.lstat()
        except FileNotFoundError:
            context["fixed_entrypoint_kind"] = "missing"
        except OSError:
            pass
        else:
            if stat.S_ISLNK(fixed_metadata.st_mode):
                context["fixed_entrypoint_kind"] = "symlink"
            elif stat.S_ISREG(fixed_metadata.st_mode):
                context["fixed_entrypoint_kind"] = "regular"
            else:
                context["fixed_entrypoint_kind"] = "other"

        if record.get("snapshot_path") == venv:
            context["selected_venv_location"] = "snapshot"
        elif record.get("peer_path") == venv:
            context["selected_venv_location"] = "peer"
        elif record.get("shared_venv_path") == venv:
            context["selected_venv_location"] = "shared"
        else:
            context["selected_venv_location"] = "other"

        operation = record.get("operation")
        transition = record.get("transition")
        if operation == "rollback":
            role = "shared_before"
        elif operation == "install" and transition in {"exchange", "create"}:
            role = "peer_before"
        elif operation == "install":
            role = "shared_before"
        else:
            role = "other"
        if role == "other":
            context["selected_identity_role"] = role
        elif isinstance(record.get(role), dict):
            context["selected_identity_role"] = role

        fixed_canonical = None
        try:
            fixed_canonical = fixed_entrypoint.resolve(strict=True)
        except OSError:
            pass
        if fixed_canonical is not None:
            context["resolved_matches_fixed_canonical"] = (
                resolved_python == fixed_canonical
            )
            context["guard_expected_matches_fixed_canonical"] = (
                guard_expected_path == fixed_canonical
            )
            if resolved_python == fixed_canonical and resolved_python != fixed_entrypoint:
                context["resolved_path_relation"] = "fixed_canonical_target"
            elif resolved_python == fixed_entrypoint:
                context["resolved_path_relation"] = "fixed_entrypoint"

        if context["resolved_path_relation"] == "unavailable":
            if resolved_python == fixture_root or fixture_root in resolved_python.parents:
                context["resolved_path_relation"] = "fixture_tree"
            else:
                hosted_toolcache = Path("/opt/hostedtoolcache")
                if resolved_python == hosted_toolcache or hosted_toolcache in resolved_python.parents:
                    context["resolved_path_relation"] = "hosted_toolcache"
                else:
                    context["resolved_path_relation"] = "other"
    except Exception:
        return {
            "entry_kind": "unavailable",
            "fixed_entrypoint_kind": "unavailable",
            "selected_venv_location": "unavailable",
            "selected_identity_role": "unavailable",
            "resolved_path_relation": "unavailable",
            "resolved_matches_fixed_canonical": None,
            "guard_expected_matches_fixed_canonical": None,
        }
    return context

def _platform_test_cache_purge_trace(
    command, error=None, failed_predicates=None, path_context=None
):
    if command != "purge-legacy-profile-access-cache":
        return
    diagnostic_path = os.environ.get("PLATFORM_TEST_CACHE_PURGE_DIAGNOSTIC_PATH")
    if not diagnostic_path:
        return
    if failed_predicates is None:
        allowed_functions = {
            "main", "purge_legacy_profile_access_cache",
            "_cache_purge_runtime_paths", "_cache_purge_runtime",
            "_profile_access_cache_purge_proof_binding",
            "_require_profile_access_cache_purge_proof",
            "_load_record", "_optional_safe_private_file",
            "_safe_directory", "_write_record",
        }
        frames = []
        trace = error.__traceback__
        while trace is not None and len(frames) < 8:
            function = trace.tb_frame.f_code.co_name
            if (function in allowed_functions
                    and trace.tb_frame.f_code.co_filename == __file__):
                frames.append([function, trace.tb_lineno])
            trace = trace.tb_next
        payload = {"schema": 1, "kind": "transaction_error", "frames": frames}
    else:
        allowed_predicates = {
            "python_entry_type", "resolved_target_type", "owner",
            "mode", "executable", "path",
        }
        if (type(failed_predicates) is not list
                or any(type(value) is not str or value not in allowed_predicates
                       for value in failed_predicates)
                or len(set(failed_predicates)) != len(failed_predicates)):
            return
        context_keys = {
            "entry_kind", "fixed_entrypoint_kind", "selected_venv_location",
            "selected_identity_role", "resolved_path_relation",
            "resolved_matches_fixed_canonical",
            "guard_expected_matches_fixed_canonical",
        }
        unavailable_context = {
            "entry_kind": "unavailable",
            "fixed_entrypoint_kind": "unavailable",
            "selected_venv_location": "unavailable",
            "selected_identity_role": "unavailable",
            "resolved_path_relation": "unavailable",
            "resolved_matches_fixed_canonical": None,
            "guard_expected_matches_fixed_canonical": None,
        }
        if (
            type(path_context) is not dict
            or set(path_context) != context_keys
            or path_context.get("entry_kind") not in {
                "symlink", "regular", "other", "unavailable",
            }
            or path_context.get("fixed_entrypoint_kind") not in {
                "regular", "symlink", "missing", "other", "unavailable",
            }
            or path_context.get("selected_venv_location") not in {
                "shared", "peer", "snapshot", "other", "unavailable",
            }
            or path_context.get("selected_identity_role") not in {
                "shared_before", "peer_before", "other", "unavailable",
            }
            or path_context.get("resolved_path_relation") not in {
                "fixed_entrypoint", "fixed_canonical_target", "fixture_tree",
                "hosted_toolcache", "other", "unavailable",
            }
            or path_context.get("resolved_matches_fixed_canonical") is not None
            and type(path_context.get("resolved_matches_fixed_canonical")) is not bool
            or path_context.get("guard_expected_matches_fixed_canonical") is not None
            and type(path_context.get("guard_expected_matches_fixed_canonical")) is not bool
        ):
            path_context = unavailable_context
        payload = {
            "schema": 1,
            "kind": "interpreter_guard",
            "failed": failed_predicates,
            **path_context,
        }
    descriptor = None
    try:
        descriptor = os.open(
            diagnostic_path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW
        )
        metadata = os.fstat(descriptor)
        if not (
            stat.S_ISREG(metadata.st_mode)
            and metadata.st_uid == 0
            and metadata.st_nlink == 1
            and stat.S_IMODE(metadata.st_mode) == 0o600
        ):
            return
        raw = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + chr(10)).encode("ascii")
        os.write(descriptor, raw)
    except OSError:
        pass
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
"""
        main_needle = "def main() -> int:\n"
        self.assertEqual(source.count(main_needle), 1)
        source = source.replace(main_needle, diagnostic_helper + main_needle, 1)

        exception_handler = (
            '    except TransactionError as exc:\n'
            '        # Error details can contain private release/shared paths from the\n'
        )
        exception_handler_with_diagnostic = (
            '    except OSError as exc:\n'
            '        _platform_test_cache_purge_trace(args.command, exc)\n'
            '        raise\n'
            '    except TransactionError as exc:\n'
            '        _platform_test_cache_purge_trace(args.command, exc)\n'
            '        # Error details can contain private release/shared paths from the\n'
        )
        self.assertEqual(source.count(exception_handler), 1)
        source = source.replace(exception_handler, exception_handler_with_diagnostic, 1)
        transaction_tool.write_text(source, encoding="utf-8")

    def prepare_typed_rollback_runtime(
        self, current: Path, previous: Path
    ) -> None:
        """Build a strict source-only P/E runtime and protected E provider."""

        trusted = self.root / "liveqa"
        payload_root = trusted / "releases"
        previous_sha = json.loads(
            (previous / "RELEASE.json").read_text(encoding="ascii")
        )["source_git_commit"]
        payload = payload_root / previous_sha

        # The privileged shard builds this fixture as root, while the checked-
        # out source files remain owned by the Actions runner.  Stage only the
        # trusted payload inputs so the production copier sees root-owned
        # regular files without relaxing its metadata contract.  Keep this
        # pristine snapshot separate from self.tools_dir, which the fixture
        # patches below for its isolated runtime paths.
        typed_source_root = self.root / "typed-runtime-source"
        typed_source_root.mkdir(mode=0o700)

        def stage_typed_source(relative: str) -> Path:
            source = REPO_ROOT / "platform" / relative
            source_metadata = source.lstat()
            self.assertTrue(stat.S_ISREG(source_metadata.st_mode), str(source))
            target = typed_source_root / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
            staged_metadata = target.lstat()
            self.assertTrue(stat.S_ISREG(staged_metadata.st_mode), str(target))
            self.assertEqual(staged_metadata.st_uid, 0, str(target))
            self.assertEqual(staged_metadata.st_gid, 0, str(target))
            self.assertEqual(staged_metadata.st_nlink, 1, str(target))
            self.assertEqual(
                stat.S_IMODE(staged_metadata.st_mode),
                stat.S_IMODE(source_metadata.st_mode),
                str(target),
            )
            self.assertEqual(target.read_bytes(), source.read_bytes(), str(target))
            return target

        staged_tool_sources = {
            relative: stage_typed_source(f"tools/{relative}")
            for relative in live_qa_runtime.TOOL_FILES
        }
        apparmor_source = stage_typed_source(live_qa_runtime.SOURCE_FILES[0])
        nginx_source_relatives = (
            "deploy/nginx/deadlock-platform.conf",
            "deploy/nginx/nginx.conf",
            "deploy/nginx/snippets/deadlock-platform-security-headers.conf",
        )
        staged_nginx_sources = {
            relative: stage_typed_source(relative)
            for relative in nginx_source_relatives
        }

        def ignore_source_tree_caches(
            _directory: str, names: list[str]
        ) -> set[str]:
            return {name for name in names if name == "__pycache__"}

        staged_source_trees: dict[str, Path] = {}
        for relative in live_qa_runtime.SOURCE_TREES:
            source = REPO_ROOT / "platform" / relative
            staged = typed_source_root / "platform" / relative
            staged.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copytree(
                source,
                staged,
                copy_function=shutil.copy2,
                ignore=ignore_source_tree_caches,
                symlinks=True,
            )
            staged_source_trees[relative] = staged

        # E carries the exact runtime-source inventory validated by rollback
        # reconciliation. Keep fixture stubs in C's copied tools directory;
        # overlapping E names are the release's real source bytes.
        previous_tools = previous / "tools"
        for relative, source in staged_tool_sources.items():
            target = previous_tools / relative
            shutil.copy2(source, target, follow_symlinks=False)
            target_metadata = target.lstat()
            source_metadata = source.lstat()
            self.assertTrue(stat.S_ISREG(target_metadata.st_mode), str(target))
            self.assertEqual(target_metadata.st_uid, 0, str(target))
            self.assertEqual(target_metadata.st_gid, 0, str(target))
            self.assertEqual(target_metadata.st_nlink, 1, str(target))
            self.assertEqual(
                stat.S_IMODE(target_metadata.st_mode),
                stat.S_IMODE(source_metadata.st_mode),
                str(target),
            )
            self.assertEqual(target.read_bytes(), source.read_bytes(), str(target))

        for relative, source in staged_source_trees.items():
            target = previous / relative
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copytree(
                source,
                target,
                copy_function=shutil.copy2,
                symlinks=True,
            )
            live_qa_runtime._validate_source_tree(previous, relative)

        release_apparmor = previous / live_qa_runtime.SOURCE_FILES[0]
        release_apparmor.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        shutil.copy2(apparmor_source, release_apparmor, follow_symlinks=False)
        self.assertEqual(
            release_apparmor.read_bytes(), apparmor_source.read_bytes()
        )
        for release in (current, previous):
            for relative, source in staged_nginx_sources.items():
                target = release / relative
                target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
                self.assertEqual(target.read_bytes(), source.read_bytes(), str(target))

        runtime_tool = self.tools_dir / "platform_live_qa_runtime_install.py"
        runtime_source = runtime_tool.read_text(encoding="utf-8")
        replacements = (
            (
                'RELEASE_LOCK_PATH = Path("/run/lock/oldsparky-platform-release.lock")',
                f"RELEASE_LOCK_PATH = Path({str(self.release_lock_path)!r})",
            ),
            (
                'TRUSTED_ROOT = Path("/root/.oldsparky/liveqa")',
                f"TRUSTED_ROOT = Path({str(trusted)!r})",
            ),
        )
        for original, replacement in replacements:
            self.assertEqual(runtime_source.count(original), 1)
            runtime_source = runtime_source.replace(original, replacement, 1)
        runtime_tool.chmod(0o644)
        runtime_tool.write_text(runtime_source, encoding="utf-8")
        runtime_tool.chmod(0o444)
        transaction_tool = self.tools_dir / "platform_release_transaction.py"
        transaction_tool.chmod(0o444)
        for trusted_tool in (runtime_tool, transaction_tool):
            metadata = trusted_tool.lstat()
            self.assertTrue(stat.S_ISREG(metadata.st_mode), str(trusted_tool))
            self.assertEqual(metadata.st_uid, 0, str(trusted_tool))
            self.assertEqual(metadata.st_gid, 0, str(trusted_tool))
            self.assertEqual(metadata.st_nlink, 1, str(trusted_tool))
            self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o444, str(trusted_tool))

        def write_fixture_file(path: Path, content: bytes, mode: int = 0o444) -> None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(content)
            path.chmod(mode)

        engine_source = self.root / "typed-runtime-engine"
        package_lock_by_release: dict[Path, bytes] = {
            current: b'{"lockfileVersion":3,"name":"fixture-current"}\n',
            previous: b'{"lockfileVersion":3,"name":"fixture-previous"}\n',
        }
        engine_files_by_release: dict[Path, dict[str, str]] = {}
        engine_tree_by_release: dict[Path, str] = {}
        for release in (current, previous):
            lock_bytes = package_lock_by_release[release]
            if engine_source.exists():
                shutil.rmtree(engine_source)
            engine_source.mkdir(mode=0o700)
            engine_files = {
                "node/bin/node": (b"fixture node\n", 0o555),
                "browsers/chromium-1228/chrome-linux64/chrome": (
                    b"fixture chrome\n",
                    0o555,
                ),
                "browsers/chromium_headless_shell-1228/shell": (
                    b"fixture headless shell\n",
                    0o555,
                ),
                "browsers/webkit-2311/browser": (b"fixture webkit\n", 0o555),
                "browsers/ffmpeg-1011/ffmpeg": (b"fixture ffmpeg\n", 0o555),
                "web/node_modules/@playwright/test/package.json": (
                    b'{"name":"@playwright/test"}\n',
                    0o444,
                ),
                "web/node_modules/playwright/package.json": (
                    b'{"name":"playwright"}\n',
                    0o444,
                ),
                "web/node_modules/playwright-core/package.json": (
                    b'{"name":"playwright-core"}\n',
                    0o444,
                ),
            }
            for relative, (content, mode) in engine_files.items():
                write_fixture_file(engine_source / relative, content, mode)
            sandbox_path = (
                engine_source
                / live_qa_runtime.RUNTIME_SANDBOX_RELATIVE.as_posix()
            )
            write_fixture_file(
                sandbox_path,
                platform_chromium_sandbox_fixture.read_bytes(),
                0o4755,
            )
            write_fixture_file(engine_source / "web/package-lock.json", lock_bytes)
            live_qa_runtime._normalize_tree(
                engine_source,
                sandbox_relative=live_qa_runtime.RUNTIME_SANDBOX_RELATIVE,
            )
            lock_sha = live_qa_runtime._digest_regular(
                engine_source / "web/package-lock.json"
            )
            engine_file_map = live_qa_runtime._runtime_file_map(
                engine_source,
                prefixes=("node/", "browsers/", "web/node_modules/"),
                links={},
            )
            engine_sha = live_qa_runtime._engine_map_digest(
                engine_file_map,
                {},
                node_version="26.3.1",
                package_lock_sha256=lock_sha,
            )
            engine_files_by_release[release] = engine_file_map
            engine_tree_by_release[release] = engine_sha

            runtime_source = release / "liveqa-runtime"
            suite_files = {
                "web/package-lock.json": lock_bytes,
                "web/playwright.live.config.ts": b"export default {};\n",
                "web/tests/smoke/live-launch.spec.ts": b"export {};\n",
                "web/tests/smoke/live-user-journey.spec.ts": b"export {};\n",
                "web/tests/support/live-qa-origin.ts": b"export {};\n",
                "web/tests/support/live-qa-sandbox.ts": b"export {};\n",
                "web/tests/support/live-count-reporter.cjs": b"module.exports = {};\n",
                "web/tests/support/live-engine-preflight.cjs": b"module.exports = {};\n",
            }
            for relative, content in suite_files.items():
                write_fixture_file(runtime_source / relative, content)
            live_qa_runtime._normalize_tree(
                runtime_source,
                sandbox_relative=live_qa_runtime.RUNTIME_SANDBOX_RELATIVE,
            )
            suite_file_map = live_qa_runtime._runtime_file_map(
                runtime_source,
                prefixes=("web/",),
                excluded_prefixes=("web/node_modules/",),
            )
            manifest = {
                "version": 3,
                "node_version": "26.3.1",
                "package_lock_sha256": lock_sha,
                "engine_tree_sha256": engine_sha,
                "engine_files": engine_file_map,
                "engine_links": {},
                "suite_tree_sha256": live_qa_runtime._file_map_digest(
                    suite_file_map,
                    domain=b"oldsparky-liveqa-suite-v1\0",
                ),
                "suite_files": suite_file_map,
            }
            write_fixture_file(
                runtime_source / live_qa_runtime.RUNTIME_MANIFEST_RELATIVE.as_posix(),
                (
                    json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                    + "\n"
                ).encode("ascii"),
            )
            live_qa_runtime._normalize_tree(
                runtime_source,
                sandbox_relative=live_qa_runtime.RUNTIME_SANDBOX_RELATIVE,
            )
            runtime_source.chmod(0o555)
            self.assertEqual(
                live_qa_runtime._validate_runtime_source(
                    runtime_source,
                    source_sha=json.loads(
                        (release / "RELEASE.json").read_text(encoding="ascii")
                    )["source_git_commit"],
                ),
                manifest,
            )

        trusted.mkdir(mode=0o700)
        payload_root.mkdir(mode=0o755)
        payload.mkdir(mode=0o700)
        (payload / "platform/tools").mkdir(mode=0o700, parents=True)
        for relative in live_qa_runtime.TOOL_FILES:
            source = staged_tool_sources[relative]
            target = payload / "platform/tools" / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            live_qa_runtime._copy_regular(
                source,
                target,
                executable=(
                    relative.endswith(".sh")
                    or relative == "platform_validate_release_artifact.py"
                ),
            )
        for relative in live_qa_runtime.SOURCE_TREES:
            live_qa_runtime._copy_tree(
                staged_source_trees[relative],
                payload / "platform" / relative,
                exclude_source_tree_caches=True,
            )
        apparmor_target = payload / "platform" / live_qa_runtime.SOURCE_FILES[0]
        live_qa_runtime._copy_regular(
            apparmor_source, apparmor_target, executable=False
        )
        shutil.copytree(
            previous / "liveqa-runtime",
            payload / "runtime",
            copy_function=shutil.copy2,
        )
        provider_root = payload / "provider-runtime"
        shutil.copytree(engine_source, provider_root, copy_function=shutil.copy2)
        previous_lock_sha = live_qa_runtime._digest_regular(
            previous / "liveqa-runtime/web/package-lock.json"
        )
        provider_record = {
            "version": 2,
            "source_sha": previous_sha,
            "provider_sha": previous_sha,
            "engine_tree_sha256": engine_tree_by_release[previous],
            "node_version": "26.3.1",
            "package_lock_sha256": previous_lock_sha,
            "engine_files": engine_files_by_release[previous],
            "engine_links": {},
        }
        write_fixture_file(
            payload / "runtime-provider.json",
            (
                json.dumps(provider_record, sort_keys=True, separators=(",", ":"))
                + "\n"
            ).encode("ascii"),
        )
        write_fixture_file(payload / "source-sha", f"{previous_sha}\n".encode("ascii"))
        live_qa_runtime._normalize_tree(payload)
        payload.chmod(0o555)

        trusted_entrypoints = (
            ("platform_live_user_qa_trusted.sh", "platform_live_user_qa_trusted.sh", 0o755),
            ("platform_live_launch_trusted.sh", "platform_live_launch_trusted.sh", 0o755),
            ("platform_live_user_qa_dispatch.py", "platform_live_user_qa_dispatch.py", 0o500),
            ("platform_workflow_remote_dispatch.py", "platform_workflow_remote_dispatch.py", 0o555),
            ("platform_validate_release_artifact.py", "platform_validate_release_artifact.py", 0o555),
            ("platform_workflow_input_guard.py", "platform_workflow_input_guard.py", 0o555),
            ("platform_release_lock_exec.sh", "platform_release_lock_exec.sh", 0o555),
            ("platform_release_lock.sh", "platform_release_lock.sh", 0o444),
            ("platform_live_qa_mailbox_helper.py", "platform_live_qa_mailbox_helper.py", 0o500),
        )
        trusted_paths: dict[str, Path] = {}
        for source_name, target_name, mode in trusted_entrypoints:
            target = trusted / target_name
            shutil.copyfile(payload / "platform/tools" / source_name, target)
            target.chmod(mode)
            trusted_paths[target_name] = target
        active_manifest_path = trusted / "active-manifest.json"
        active_pointer = trusted / "active"
        with mock.patch.multiple(
            live_qa_runtime,
            APP_DIR=self.app_dir,
            TRUSTED_ROOT=trusted,
            PAYLOAD_ROOT=payload_root,
            ACTIVE_MANIFEST=active_manifest_path,
            ACTIVE_POINTER=active_pointer,
            CSP_LIVE_QA_BUNDLE_PATH=trusted / "csp-live-qa.json",
            HELPER_PATH=trusted_paths["platform_live_user_qa_trusted.sh"],
            LAUNCH_HELPER_PATH=trusted_paths["platform_live_launch_trusted.sh"],
            DISPATCHER_PATH=trusted_paths["platform_live_user_qa_dispatch.py"],
            REMOTE_DISPATCHER_PATH=trusted_paths["platform_workflow_remote_dispatch.py"],
            RELEASE_VALIDATOR_PATH=trusted_paths["platform_validate_release_artifact.py"],
            REMOTE_INPUT_GUARD_PATH=trusted_paths["platform_workflow_input_guard.py"],
            RELEASE_LOCK_EXEC_PATH=trusted_paths["platform_release_lock_exec.sh"],
            RELEASE_LOCK_HELPER_PATH=trusted_paths["platform_release_lock.sh"],
            MAILBOX_HELPER_PATH=trusted_paths["platform_live_qa_mailbox_helper.py"],
        ):
            payload_tree_sha, payload_files = live_qa_runtime._tree_digest(
                payload, allowed_links={}
            )
            live_qa_runtime._write_manifest(
                active_manifest_path,
                {
                    "version": 1,
                    "source_sha": previous_sha,
                    "release_slug": previous.name,
                    "payload": str(payload),
                    "payload_tree_sha256": payload_tree_sha,
                    "files": payload_files,
                },
            )
            live_qa_runtime._write_active_pointer(payload)
            accepted = live_qa_runtime._read_manifest()
            live_qa_runtime._validate_payload(
                accepted,
                app_dir=self.app_dir,
                allow_post_userqa_mailbox_helper_omission=True,
                allow_legacy_release_validator_omission=True,
                allow_legacy_runtime_reporter_omission=True,
            )
            planned, provider_source = live_qa_runtime._runtime_provider_plan(
                self.app_dir,
                candidate_source_sha=previous_sha,
                expected_manifest=json.loads(
                    (previous / "liveqa-runtime/runtime-manifest.json").read_text(
                        encoding="ascii"
                    )
                ),
            )
            self.assertIsNone(provider_source)
            self.assertEqual(planned["provider_sha"], previous_sha)

    def prepare_rollback_state(
        self, *, create_transaction: bool = True, typed_runtime: bool = False
    ) -> tuple[Path, Path]:
        """Prepare published P→E authority and optionally a gated rollback."""

        diagnostic_path = getattr(self, "_cache_purge_diagnostic_path", None)
        if not create_transaction and diagnostic_path is not None:
            self.install_test_cache_purge_diagnostic_cli()

        current_sha = "d" * 40
        previous_sha = (
            "b" * 40
            if typed_runtime
            else "6343099bb7686671bdef49d0c4ecd10f21ef19d2"
        )
        prior_sha = "8" * 40
        current = self.add_release(f"gha-122-1-{current_sha[:12]}")
        previous = self.add_release(f"gha-123-1-{previous_sha[:12]}")
        prior = self.add_release(f"gha-124-1-{prior_sha[:12]}")
        for release, source_sha in (
            (current, current_sha),
            (previous, previous_sha),
            (prior, prior_sha),
        ):
            metadata = release / "RELEASE.json"
            metadata.chmod(0o644)
            metadata.write_text(
                json.dumps({
                    "release_slug": release.name,
                    "source_git_commit": source_sha,
                    "artifact_format_version": 1,
                })
                + "\n",
                encoding="ascii",
            )
            metadata.chmod(0o444)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        self.add_runtime_stubs(current)
        self.add_runtime_stubs(previous)
        self.add_runtime_stubs(prior)
        typed_runtime_installer = (
            self.tools_dir / "platform_live_qa_runtime_install.py"
        )
        typed_runtime_installer_sha256: str | None = None
        if typed_runtime:
            self.prepare_typed_rollback_runtime(current, previous)
            self.assertEqual(
                stat.S_IMODE(typed_runtime_installer.lstat().st_mode), 0o444
            )
            self.assertEqual(
                stat.S_IMODE(
                    (self.tools_dir / "platform_release_transaction.py").lstat().st_mode
                ),
                0o444,
            )
            typed_runtime_installer_sha256 = hashlib.sha256(
                typed_runtime_installer.read_bytes()
            ).hexdigest()
            self._typed_runtime_installer_sha256 = typed_runtime_installer_sha256
        else:
            self.stage_rollback_nginx_inputs(previous)
        self._rollback_source_release = previous
        self.write_isolated_service_user_provisioner(self.tools_dir)
        self.write_isolated_nginx_state_writer(self.tools_dir, previous)
        self.add_fake_venv(self.shared / "venv", marker="new")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        rollback = current / ".rollback"
        rollback.mkdir()
        snapshot = rollback / "shared-venv-before-install"
        self.add_fake_venv(snapshot, marker="old")
        self.prepare_wrapper_cache_purge(current)
        (rollback / "previous-release").write_text(f"{previous}\n")
        (rollback / "previous-release").chmod(0o600)
        (rollback / "venv-transition").write_text("snapshot\n")
        (rollback / "venv-transition").chmod(0o600)
        self.candidate_gate_env = self.install_candidate_gate_receipts(
            current, previous, bind_transaction=False
        )
        candidate_receipt_path = Path(
            self.candidate_gate_env["PLATFORM_CANDIDATE_CI_RECEIPT_PATH"]
        )
        baseline_receipt_path = Path(
            self.candidate_gate_env["PLATFORM_BASELINE_CI_RECEIPT_PATH"]
        )
        candidate_metadata = json.loads(
            (current / "RELEASE.json").read_text(encoding="ascii")
        )
        baseline_metadata = json.loads(
            (previous / "RELEASE.json").read_text(encoding="ascii")
        )
        candidate_archive_sha = self.candidate_gate_env[
            "PLATFORM_CANDIDATE_ARTIFACT_SHA256"
        ]
        baseline_archive_sha = json.loads(
            baseline_receipt_path.read_text(encoding="ascii")
        )["artifact_sha256"]

        validator = self.tools_dir / "platform_candidate_acceptance_receipt.py"
        validator_source = validator.read_text(encoding="utf-8")
        replacements = (
            (
                'APP_DIR = Path("/opt/oldsparky/platform")',
                f'APP_DIR = Path({str(self.app_dir)!r})',
            ),
            (
                'PUBLIC_VHOST_PATH = Path("/etc/nginx/sites-available/deadlock-platform")',
                f'PUBLIC_VHOST_PATH = Path({str(self.root / "nginx/sites-available/deadlock-platform")!r})',
            ),
            (
                'PUBLIC_GATE_SNIPPET_PATH = Path("/etc/nginx/snippets/oldsparky-public-gate.conf")',
                f'PUBLIC_GATE_SNIPPET_PATH = Path({str(self.root / "nginx/snippets/oldsparky-public-gate.conf")!r})',
            ),
        )
        for source, replacement in replacements:
            self.assertEqual(validator_source.count(source), 1)
            validator_source = validator_source.replace(source, replacement, 1)
        unit_config_helper = (
            'def _candidate_unit_config_digest(app_dir: Path, *, trusted_tools_dir: Path | None = None) -> str:\n'
            '    module = runpy.run_path(str(SYSTEMD_STATE_HELPER_PATH))\n'
            '    if trusted_tools_dir is not None and trusted_tools_dir != INCIDENT_C968_TOOLS_DIR:\n'
            '        _stop("candidate_gate_unit_config_tools_identity_invalid")\n'
            '    return module["candidate_unit_config_digest"](app_dir, trusted_tools_dir=trusted_tools_dir)'
        )
        self.assertEqual(
            validator_source.count(unit_config_helper),
            1,
            "candidate unit-config test hook changed",
        )
        validator_source = validator_source.replace(
            unit_config_helper,
            'def _candidate_unit_config_digest(app_dir: Path, *, trusted_tools_dir: Path | None = None) -> str:\n'
            '    return "9" * 64',
            1,
        )
        compile(validator_source, str(validator), "exec")
        validator.write_text(validator_source, encoding="utf-8")

        gate_path, _stage_path, _proof_path, _vhost_path, _snippet_path = (
            _opened_install_fixture(
                app=self.app_dir,
                candidate=current,
                current_before=previous,
                previous_before=prior,
                candidate_source_sha=candidate_metadata["source_git_commit"],
                candidate_archive_sha=candidate_archive_sha,
                candidate_receipt_sha=candidate_receipt_path.stem,
                baseline_archive_sha=baseline_archive_sha,
                baseline_receipt_sha=baseline_receipt_path.stem,
                compatibility_sha=self.candidate_gate_env[
                    "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256"
                ],
                nginx_root=self.root / "nginx",
            )
        )
        opened = json.loads(gate_path.read_bytes())
        self.assertEqual(opened["state"], "opened")
        validator_module = runpy.run_path(str(validator))
        validator_module["verify_opened_gate"](
            app_dir=self.app_dir,
            source_sha=candidate_metadata["source_git_commit"],
            release_slug=current.name,
            archive_sha256=candidate_archive_sha,
            candidate_receipt_sha256=candidate_receipt_path.stem,
            baseline_source_sha=baseline_metadata["source_git_commit"],
            baseline_release_slug=previous.name,
            baseline_archive_sha256=baseline_archive_sha,
            baseline_receipt_sha256=baseline_receipt_path.stem,
            baseline_compatibility_receipt_sha256=self.candidate_gate_env[
                "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256"
            ],
        )
        self.assertFalse((self.shared / STATE_NAME).exists())

        self.install_isolated_public_gate_cli()
        self.install_isolated_candidate_host_smoke(
            venv_root=snapshot,
            preserve_runtime_installer=typed_runtime,
        )
        if typed_runtime:
            self.assertIsNotNone(typed_runtime_installer_sha256)
            self.assertEqual(
                hashlib.sha256(typed_runtime_installer.read_bytes()).hexdigest(),
                typed_runtime_installer_sha256,
            )
            self.assertEqual(
                stat.S_IMODE(typed_runtime_installer.lstat().st_mode), 0o444
            )
            self.assertEqual(
                stat.S_IMODE(
                    (self.tools_dir / "platform_release_transaction.py").lstat().st_mode
                ),
                0o444,
            )
        shared_python = self.shared / "venv" / "bin" / "python"
        shared_python_metadata = shared_python.lstat()
        self.assertTrue(stat.S_ISLNK(shared_python_metadata.st_mode))
        self.assertEqual(os.readlink(shared_python), "/usr/bin/python3.12")
        self.assertEqual(shared_python_metadata.st_uid, 0)
        self.assertEqual(shared_python_metadata.st_gid, 0)
        self.assertEqual(shared_python_metadata.st_nlink, 1)
        snapshot_python = snapshot / "bin" / "python"
        snapshot_python_metadata = snapshot_python.lstat()
        self.assertTrue(stat.S_ISREG(snapshot_python_metadata.st_mode))
        self.assertEqual(snapshot_python_metadata.st_uid, 0)
        self.assertEqual(snapshot_python_metadata.st_gid, 0)
        self.assertEqual(snapshot_python_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(snapshot_python_metadata.st_mode), 0o755)
        self.assertTrue(os.access(snapshot_python, os.X_OK))
        runtime_installer = self.tools_dir / "platform_live_qa_runtime_install.py"
        self.assertTrue(runtime_installer.is_file())
        self.assertFalse(runtime_installer.is_symlink())
        if typed_runtime:
            transaction_tool = self.tools_dir / "platform_release_transaction.py"
            self.assertEqual(
                stat.S_IMODE(runtime_installer.lstat().st_mode),
                stat.S_IMODE(transaction_tool.lstat().st_mode),
            )
        else:
            runtime_installer.chmod(0o555)
        if create_transaction:
            # The real transaction command derives E as the only rollback
            # target from the authenticated opened P receipt. The C-side gate
            # double then closes and binds this rollback operation to E before
            # any exchange or pointer transition can occur.
            transaction_tool = self.tools_dir / "platform_release_transaction.py"
            transaction_launcher = (
                Path("/usr/bin/python3") if typed_runtime else transaction_tool
            )
            transaction_launcher_args = (
                ("-I", str(transaction_tool)) if typed_runtime else ()
            )
            self.run_script(
                transaction_launcher,
                *transaction_launcher_args,
                "create-rollback-from-opened-install",
                "--app-dir",
                str(self.app_dir),
                "--shared-venv",
                str(self.shared / "venv"),
                "--peer",
                str(snapshot),
                "--snapshot",
                str(snapshot),
                "--transition",
                "exchange",
                "--state",
                str(self.shared / STATE_NAME),
            )
            self.close_and_bind_rollback_public_gate(previous)
        return current, previous

    def runtime_env(self, *, label: str) -> dict[str, str]:
        systemd_directory = self.root / "systemd-destination"
        systemd_directory.mkdir(mode=0o700, exist_ok=True)
        environment = {
            "PLATFORM_CANDIDATE_DEADLINE_MONOTONIC_NS": str(
                time.monotonic_ns() + 1800 * 1_000_000_000
            ),
            "PLATFORM_ENABLE_SYSTEMD_UNITS": "0",
            "PLATFORM_SYSTEMD_DIR": str(systemd_directory),
            "PLATFORM_TEST_UNITS_STATE": str(self.root / "units.state"),
            "PLATFORM_TEST_UNITS_LABEL": label,
            "PLATFORM_TEST_NGINX_STATE": str(self.root / "nginx.state"),
            "PLATFORM_TEST_NGINX_LABEL": label,
        }
        environment.update(getattr(self, "candidate_gate_env", {}))
        return environment

    def write_fake_systemctl(self) -> Path:
        path = self.root / "systemctl"
        timer_state = self.root / "operator-retention-timer.state"
        timer_enabled = self.root / "operator-retention-timer.enabled"
        health_path = self.root / "health-monitor-systemd.json"
        timer_state.write_text("inactive\n", encoding="ascii")
        timer_enabled.write_text("disabled\n", encoding="ascii")
        now_usec = time.monotonic_ns() // 1000
        health_path.write_text(json.dumps({
            "service": {
                "ActiveState": "inactive", "SubState": "dead", "Result": "success",
                "ExecMainCode": "1", "ExecMainStatus": "0", "MainPID": "0",
                "ControlPID": "0", "InvocationID": "a" * 32,
                "ExecMainStartTimestampMonotonic": str(now_usec - 2_000_000),
                "ExecMainExitTimestampMonotonic": str(now_usec - 1_999_000),
                "ExecStart": (
                    "{ path=/opt/oldsparky/platform/shared/venv/bin/python ; "
                    "argv[]=/opt/oldsparky/platform/shared/venv/bin/python "
                    "/opt/oldsparky/platform/current/tools/platform_health_monitor.py "
                    "--disk-min-free-gib 5 --disk-max-used-percent 90 ; "
                    "ignore_errors=no ; start_time=[fixture] ; stop_time=[fixture] ; pid=0 ; "
                    "code=exited ; status=0 }"
                ),
            },
            "timer": {
                "LastTriggerUSecMonotonic": "0",
                "NextElapseUSecMonotonic": str(now_usec + 3_600_000_000) + "us",
            },
        }, sort_keys=True), encoding="ascii")
        script = """#!/usr/bin/env python3
import hashlib, json, os, sys, time
from pathlib import Path
timer_state = Path(__TIMER_STATE__)
timer_enabled = Path(__TIMER_ENABLED__)
health_path = Path(__HEALTH_PATH__)
args = sys.argv[1:]
action = args[0] if args else ''
units = [value for value in args[1:] if not value.startswith('-')]
if action == 'list-jobs':
    print('No jobs running.')
    raise SystemExit(0)
if action == 'show':
    unit = args[2]
    health = json.loads(health_path.read_text())
    next_elapse = health['timer']['NextElapseUSecMonotonic']
    if unit == 'deadlock-health-monitor.service':
        properties = dict(health['service'])
        properties.update({
            'Id':'deadlock-health-monitor.service',
            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.service',
            'DropInPaths':'', 'NeedDaemonReload':'no', 'LoadState':'loaded',
            'UnitFileState':'static', 'Type':'oneshot', 'RemainAfterExit':'no',
            'Restart':'no', 'TimeoutStartUSec':'1min 30s',
        })
    elif unit == 'deadlock-health-monitor.timer':
        properties = dict(health['timer'])
        properties.update({
            'Id':'deadlock-health-monitor.timer',
            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.timer',
            'DropInPaths':'', 'NeedDaemonReload':'no',
            'Unit':'deadlock-health-monitor.service',
            'ActiveState':'active', 'SubState':'waiting', 'UnitFileState':'enabled',
            'NextElapseUSecMonotonic':next_elapse,
            'RandomizedDelayUSec':'30s', 'AccuracyUSec':'15s', 'Persistent':'yes',
            'TimersMonotonic':[
                '{ OnBootUSec=5min; next_elapse=' + next_elapse + ' }',
                '{ OnUnitActiveUSec=5min; next_elapse=' + next_elapse + ' }',
            ],
        })
    else:
        raise SystemExit(3)
    requested = args[-1].partition('=')[2].split(',')
    for key in requested:
        if key not in properties:
            raise SystemExit(4)
        values = properties[key] if key == 'TimersMonotonic' else [properties[key]]
        for value in values:
            print(key + '=' + value)
    raise SystemExit(0)
if action == 'is-active':
    unit = units[0]
    value = timer_state.read_text().strip() if unit == 'deadlock-operator-storage-retention.timer' else 'active'
    print(value)
    raise SystemExit(0 if value == 'active' else 3)
if action == 'is-enabled':
    unit = units[0]
    value = timer_enabled.read_text().strip() if unit == 'deadlock-operator-storage-retention.timer' else 'enabled'
    print(value)
    raise SystemExit(0 if value == 'enabled' else 1)
if action in {'start', 'restart', 'stop', 'enable', 'disable'}:
    for unit in units:
        if unit == 'deadlock-operator-storage-retention.timer':
            if action in {'start', 'restart'}:
                timer_state.write_text('active\\n')
            elif action == 'stop':
                timer_state.write_text('inactive\\n')
            elif action == 'enable':
                timer_enabled.write_text('enabled\\n')
            elif action == 'disable':
                timer_enabled.write_text('disabled\\n')
        if action == 'start' and unit == 'deadlock-health-monitor.service':
            health = json.loads(health_path.read_text())
            started = time.monotonic_ns() // 1000
            health['service'].update({
                'ActiveState':'inactive', 'SubState':'dead', 'Result':'success',
                'ExecMainCode':'1', 'ExecMainStatus':'0', 'MainPID':'0', 'ControlPID':'0',
                'InvocationID':hashlib.sha256(f'{started}:{os.getpid()}'.encode()).hexdigest()[:32],
                'ExecMainStartTimestampMonotonic':str(started),
                'ExecMainExitTimestampMonotonic':str(started + 1000),
            })
            health_path.write_text(json.dumps(health, sort_keys=True))
    raise SystemExit(0)
raise SystemExit(0)
"""
        for marker, value in (
            ("__TIMER_STATE__", str(timer_state)),
            ("__TIMER_ENABLED__", str(timer_enabled)),
            ("__HEALTH_PATH__", str(health_path)),
        ):
            script = script.replace(marker, repr(value))
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path

    def assert_no_systemctl_mutations(
        self, log_path: Path, *, diagnostic: dict[str, object] | None = None
    ) -> None:
        if not log_path.exists():
            return
        mutation_actions = {
            "daemon-reload", "disable", "enable", "reload", "restart", "start", "stop"
        }
        mutations = [
            line
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and line.split(maxsplit=1)[0] in mutation_actions
        ]
        self.assertEqual(mutations, [], json.dumps(diagnostic, sort_keys=True))

    def recovery_provenance(self) -> dict[str, object]:
        return {
            "repository": "StrayForest/old_sparky",
            "workflow": "Platform security and build",
            "job": "Verification contract",
            "run_id": "12345",
            "run_attempt": "2",
            "recovery_workflow_sha": "c" * 40,
            "source_sha": "a" * 40,
            "artifact_name": "platform-ci-route-12345-2",
            "artifact_sha256": "b" * 64,
            "deployable": False,
        }

    def install_recovery_generation(
        self,
        *,
        release_lock_marker: Path | None = None,
        retained_lock_path: Path | None = None,
    ) -> Path:
        source_tools = self.root / "recovery-source" / "platform" / "tools"
        source_tools.mkdir(parents=True)
        for name in recovery.RECOVERY_FILES:
            source = self.tools_dir / name
            destination = source_tools / name
            shutil.copy2(source, destination, follow_symlinks=False)
            destination.chmod(0o755 if name.endswith(".sh") else 0o644)
        self.assertIn("platform_prepare_service_user.sh", recovery.RECOVERY_FILES)
        self.write_isolated_service_user_provisioner(source_tools)
        lock_helper = source_tools / "platform_release_lock.sh"
        self.install_test_lock_helper(
            lock_helper, retained_lock_path=retained_lock_path
        )
        if release_lock_marker is not None:
            helper = lock_helper.read_text(encoding="utf-8")
            supervised_open = (
                '    platform_release_lock_supervisor_holds || return 1\n'
                '    RELEASE_LOCK_FD=""\n'
                '    PLATFORM_RELEASE_LOCK_FD_OWNED=0\n'
                '    return 0\n'
            )
            self.assertEqual(helper.count(supervised_open), 1)
            helper = helper.replace(
                supervised_open,
                supervised_open.replace(
                    '    RELEASE_LOCK_FD=""\n',
                    '    if [[ -n "${PLATFORM_TEST_RELEASE_LOCK_MARKER:-}" ]]; then\n'
                    '      : > "$PLATFORM_TEST_RELEASE_LOCK_MARKER"\n'
                    '    fi\n'
                    '    RELEASE_LOCK_FD=""\n',
                    1,
                ),
                1,
            )
            lock_helper.write_text(helper, encoding="utf-8")
            lock_helper.chmod(0o755)
        bundle = self.root / "recovery-bundle.zip"
        summary = recovery.build_bundle(
            source_tools.parent.parent,
            source_sha="a" * 40,
            provenance=self.recovery_provenance(),
            output=bundle,
        )
        return recovery.install_bundle(
            bundle,
            app_dir=self.app_dir,
            expected_bundle_sha=str(summary["bundle_sha256"]),
            expected_source_sha="a" * 40,
            expected_provenance=self.recovery_provenance(),
        )

    def workflow_prune_wrapper_args(
        self,
        generation: Path,
        *,
        app_dir: Path,
        systemctl: Path,
    ) -> list[str]:
        workflow = (
            REPO_ROOT / ".github/workflows/platform-production-release-recover.yml"
        ).read_text(encoding="utf-8")
        branch = workflow.split(
            'elif [[ "$recovery_action" == prune_quarantined_candidate ]]; then', 1
        )[1].split(
            'elif [[ "$recovery_action" == prune_task_releases ]]; then', 1
        )[0]
        invocation: list[str] = []
        collecting = False
        for line in branch.splitlines():
            stripped = line.strip()
            if not collecting:
                if '"$trusted_generation/platform_recover_pending.sh"' not in stripped:
                    continue
                collecting = True
            if not stripped:
                continue
            invocation.append(
                stripped[:-1].rstrip() if stripped.endswith("\\") else stripped
            )
            if '--app-dir "$runtime" --systemctl /usr/bin/systemctl' in stripped:
                break
        self.assertTrue(collecting)
        self.assertTrue(
            invocation
            and '--app-dir "$runtime" --systemctl /usr/bin/systemctl'
            in invocation[-1]
        )

        command = " ".join(invocation)
        substitutions = {
            '"$trusted_generation/platform_recover_pending.sh"': shlex.quote(
                str(generation / RECOVERY_WRAPPER.name)
            ),
            '"$failed_deploy_run_id"': "567801",
            '"$failed_deploy_run_attempt"': "1",
            '"$failed_deploy_source_sha"': "a" * 40,
            '"$recovery_action_run_id"': "567807",
            '"$recovery_action_run_attempt"': "1",
            '"$source_sha"': "b" * 40,
            '"$generation_name"': shlex.quote(generation.name),
            '"$runtime"': shlex.quote(str(app_dir)),
            "/usr/bin/systemctl": shlex.quote(str(systemctl)),
        }
        for source, replacement in substitutions.items():
            command = command.replace(source, replacement)
        args = shlex.split(command)
        self.assertEqual(args[0], str(generation / RECOVERY_WRAPPER.name))
        return args

    def create_wrapper_transaction(
        self,
        current: Path | None,
        previous: Path | None,
        label: str,
        *,
        complete_snapshot: bool = False,
        service_states: dict[str, str] | None = None,
        timer_active: bool = False,
    ) -> Path:
        candidate = self.add_release(f"{label}-candidate")
        rollback = candidate / ".rollback"
        rollback.mkdir()
        current_value = "" if current is None else str(current)
        previous_value = "" if previous is None else str(previous)
        if current is not None:
            freeze = candidate / "requirements-platform.freeze.txt"
            freeze.write_text("pip==test\n", encoding="ascii")
            freeze.chmod(0o444)
            previous_record = rollback / "previous-release"
            previous_record.write_text(f"{current}\n", encoding="ascii")
            previous_record.chmod(0o600)
            transition = rollback / "venv-transition"
            transition.write_text("unchanged\n", encoding="ascii")
            transition.chmod(0o600)
            freeze_record = rollback / "shared-freeze.sha256"
            freeze_record.write_text(
                f"{hashlib.sha256(freeze.read_bytes()).hexdigest()}\n",
                encoding="ascii",
            )
            freeze_record.chmod(0o600)
        self.run_transaction(
            "create",
            "--operation",
            "install",
            "--app-dir",
            str(self.app_dir),
            "--current-before",
            current_value,
            "--previous-before",
            previous_value,
            "--candidate-release",
            str(candidate),
            "--shared-venv",
            str(self.shared / "venv"),
            "--peer",
            str(self.shared / f".venv-install-{candidate.name}.0000"),
            "--snapshot",
            str(rollback / "shared-venv-before-install"),
            "--transition",
            "none",
        )
        if complete_snapshot:
            service_args = [
                argument
                for unit, state in (
                    service_states
                    or {
                        "deadlock-api": "inactive",
                        "deadlock-worker": "inactive",
                        "deadlock-web": "inactive",
                    }
                ).items()
                for argument in ("--service-state", f"{unit}={state}")
            ]
            self.run_transaction(
                "phase", "--expected", "prepared", "--phase", "venv-transitioned"
            )
            self.run_transaction(
                "phase", "--expected", "venv-transitioned", "--phase", "staged"
            )
            self.run_transaction(
                "record-services",
                *service_args,
                "--timer-active-before",
                "active" if timer_active else "inactive",
                *(
                    option
                    for unit in ("deadlock-api", "deadlock-worker", "deadlock-web")
                    for option in ("--service-enabled", f"{unit}=disabled")
                )
                if current is None
                else tuple(
                    option
                    for unit in ("deadlock-api", "deadlock-worker", "deadlock-web")
                    for option in ("--service-enabled", f"{unit}=enabled")
                ),
                "--timer-enabled-before",
                "disabled" if current is None else "enabled",
            )
        return candidate

    def prepare_current_only_staged_transaction(self, label: str) -> tuple[Path, Path]:
        """Build current-only staged authority with a bound closed gate."""

        baseline_source_sha = hashlib.sha1(f"{label}-baseline".encode("ascii")).hexdigest()
        candidate_source_sha = hashlib.sha1(f"{label}-candidate".encode("ascii")).hexdigest()
        current = self.add_release(f"gha-122-1-{baseline_source_sha[:12]}")
        candidate = self.add_release(f"gha-123-1-{candidate_source_sha[:12]}")

        for release, source_sha in (
            (current, baseline_source_sha),
            (candidate, candidate_source_sha),
        ):
            metadata = release / "RELEASE.json"
            metadata.chmod(0o644)
            metadata.write_text(
                json.dumps({
                    "release_slug": release.name,
                    "source_git_commit": source_sha,
                })
                + "\n",
                encoding="ascii",
            )
            metadata.chmod(0o444)

        (self.app_dir / "current").symlink_to(current)
        self.add_runtime_stubs(current)
        self.add_fake_venv(self.shared / "venv", marker=label)

        rollback = candidate / ".rollback"
        rollback.mkdir()
        freeze = candidate / "requirements-platform.freeze.txt"
        freeze.write_text("pip==test\n", encoding="ascii")
        freeze.chmod(0o444)
        (rollback / "previous-release").write_text(f"{current}\n", encoding="ascii")
        (rollback / "previous-release").chmod(0o600)
        (rollback / "venv-transition").write_text("unchanged\n", encoding="ascii")
        (rollback / "venv-transition").chmod(0o600)
        (rollback / "shared-freeze.sha256").write_text(
            f"{hashlib.sha256(freeze.read_bytes()).hexdigest()}\n",
            encoding="ascii",
        )
        (rollback / "shared-freeze.sha256").chmod(0o600)

        self.run_transaction(
            "create",
            "--operation",
            "install",
            "--app-dir",
            str(self.app_dir),
            "--current-before",
            str(current),
            "--previous-before",
            "",
            "--candidate-release",
            str(candidate),
            "--shared-venv",
            str(self.shared / "venv"),
            "--peer",
            str(self.shared / f".venv-install-{candidate.name}.0000"),
            "--snapshot",
            str(rollback / "shared-venv-before-install"),
            "--transition",
            "none",
        )
        self.candidate_gate_env = self.install_candidate_gate_receipts(
            candidate, current
        )
        self.install_isolated_public_gate_cli()
        self.close_and_bind_candidate_public_gate(candidate)
        self.run_transaction("phase", "--expected", "prepared", "--phase", "venv-transitioned")
        self.run_transaction("phase", "--expected", "venv-transitioned", "--phase", "staged")
        self.run_transaction(
            "record-services",
            "--service-state",
            "deadlock-api=inactive",
            "--service-state",
            "deadlock-worker=inactive",
            "--service-state",
            "deadlock-web=inactive",
            "--timer-active-before",
            "inactive",
            "--service-enabled",
            "deadlock-api=enabled",
            "--service-enabled",
            "deadlock-worker=enabled",
            "--service-enabled",
            "deadlock-web=enabled",
            "--timer-enabled-before",
            "enabled",
        )
        return current, candidate

    def create_wrapper_rollback_transaction(
        self, current: Path, previous: Path, *, phase: str
    ) -> None:
        needs_cache_purge = phase in transaction.ROLLBACK_CACHE_PURGE_PROOF_PHASES
        purge_python = (
            self.prepare_wrapper_cache_purge(current) if needs_cache_purge else None
        )
        rollback = current / ".rollback"
        rollback.mkdir()
        snapshot = rollback / "shared-venv-before-install"
        self.run_transaction(
            "create",
            "--operation",
            "rollback",
            "--app-dir",
            str(self.app_dir),
            "--current-before",
            str(current),
            "--previous-before",
            str(previous),
            "--candidate-release",
            str(current),
            "--shared-venv",
            str(self.shared / "venv"),
            "--peer",
            str(snapshot),
            "--snapshot",
            str(snapshot),
            "--transition",
            "none",
        )
        if phase != "prepared":
            for expected, next_phase in (
                ("prepared", "venv-transitioned"),
                ("venv-transitioned", "current-switched"),
                ("current-switched", "pointers-switched"),
                ("pointers-switched", "rollback-runtime-pending"),
                ("rollback-runtime-pending", "rollback-cache-purged"),
                ("rollback-cache-purged", "services-restarted"),
                ("services-restarted", "smoke-passed"),
                ("smoke-passed", "rollback-runtime-applied"),
            ):
                if next_phase == "rollback-cache-purged":
                    purge = self.run_transaction(
                        "purge-legacy-profile-access-cache", check=False
                    )
                    self.assertEqual(purge.returncode, 0, purge.stderr)
                    if purge_python is not None:
                        original = purge_python["original"]
                        python_path = cast(Path, purge_python["path"])
                        python_path.unlink(missing_ok=True)
                        if original is not None:
                            kind, value, mode = original
                            if kind == "symlink":
                                python_path.symlink_to(cast(str, value))
                            else:
                                python_path.write_bytes(cast(bytes, value))
                                python_path.chmod(cast(int, mode))
                self.run_transaction("phase", "--expected", expected, "--phase", next_phase)
                if next_phase == phase:
                    return
            raise AssertionError(f"unsupported rollback test phase: {phase}")

    def prepare_wrapper_cache_purge(
        self, current: Path
    ) -> dict[str, object]:
        """Make the immutable purge CLI fixture use the pinned system Python."""

        venv = self.shared / "venv"
        bin_dir = venv / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        python_path = bin_dir / "python"
        original: tuple[str, object, int | None] | None = None
        if python_path.is_symlink():
            original = ("symlink", os.readlink(python_path), None)
        elif python_path.exists():
            metadata = python_path.lstat()
            original = ("file", python_path.read_bytes(), stat.S_IMODE(metadata.st_mode))
        python_path.unlink(missing_ok=True)
        python_path.symlink_to("/usr/bin/python3.12")

        self.add_cache_purge_source_fixture(current)
        return {"path": python_path, "original": original}

    def prepare_wrapper_cache_purge_venv(self, marker: str) -> None:
        """Create the no-op shared venv before the transaction snapshots it."""

        venv = self.shared / "venv"
        self.add_fake_venv(venv, marker=marker)
        self.write_fake_python(venv / "bin/python")

    def add_cache_purge_source_fixture(self, release: Path) -> None:
        """Give a synthetic purge source its fixed env and import closure."""

        tools = release / "tools"
        tools.mkdir(parents=True, exist_ok=True)
        safe_env = tools / "platform_safe_env_exec.py"
        safe_env.write_text(
            "import base64\n"
            "value = base64.b64encode(b'redis://127.0.0.1:6379/15').decode('ascii')\n"
            "print('PLATFORM_REDIS_URL\\t' + value)\n",
            encoding="ascii",
        )
        safe_env.chmod(0o555)
        services = release / "apps/platform_api/app/services"
        services.mkdir(parents=True, exist_ok=True)
        for package in (
            release / "apps/platform_api/app/__init__.py",
            services.parent / "__init__.py",
            services / "__init__.py",
        ):
            package.write_text("", encoding="ascii")
            package.chmod(0o444)
        (services / "tournament_profile_access.py").write_text(
            "async def purge_legacy_profile_access_cache():\n"
            "    return 0\n",
            encoding="ascii",
        )
        (services / "tournament_profile_access.py").chmod(0o444)

    def write_failing_systemctl(
        self, label: str, *, exit_code: int = 99
    ) -> tuple[Path, Path]:
        log = self.root / f"{label}-systemctl.log"
        path = self.root / f"systemctl-{label}"
        path.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(log)!r}\n"
            f"exit {exit_code}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path, log

    def add_current_control_helper_bombs(self, release: Path) -> None:
        tools = release / "tools"
        tools.mkdir()
        for name in (
            "platform_release_transaction.py",
            "platform_release_systemd_state.py",
            "platform_release_restore_runtime.sh",
            "platform_release_lock.sh",
        ):
            helper = tools / name
            helper.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"printf '%s\\n' used >> {str(self.root / 'current-helper-used')!r}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            helper.chmod(0o755)

    def add_bound_release_tools(self, release: Path) -> None:
        tools = release / "tools"
        tools.mkdir()
        self.add_release_systemd_payload(release)
        helper_names = (
            "platform_install_systemd_units.sh",
            "platform_install_nginx.py",
            "platform_deploy_smoke.py",
            "platform_live_qa_runtime_install.py",
            "platform_install_logging.sh",
            "platform_prepare_service_user.sh",
            "platform_render_service_envs.py",
            "platform_deploy_smoke_impl.py",
            "platform_safe_env_exec.py",
            "platform_release_restore_runtime.sh",
            "platform_release_systemd_state.py",
            "platform_release_transaction.py",
            "platform_release_lock.sh",
        )
        control_names = {
            "platform_release_restore_runtime.sh",
            "platform_release_systemd_state.py",
            "platform_release_transaction.py",
            "platform_release_lock.sh",
        }
        for name in helper_names:
            helper = tools / name
            if name in control_names:
                helper.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    f"printf '%s\\n' used >> {str(self.root / 'current-helper-used')!r}\n"
                    "exit 99\n",
                    encoding="utf-8",
                )
            else:
                helper.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            helper.chmod(0o755)
        (release / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": "a" * 40}) + "\n",
            encoding="ascii",
        )

    def add_release_systemd_payload(self, release: Path) -> None:
        """Give synthetic E releases the exact unit payload used by C installer."""

        systemd_source = REPO_ROOT / "platform/deploy/systemd"
        systemd_names = (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.service",
            "deadlock-logrotate.timer",
            "deadlock-offsite-backup.service",
            "deadlock-offsite-backup.timer",
            "deadlock-cloudflare-ips.service",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.service",
            "deadlock-health-monitor.timer",
            "deadlock-operator-storage-retention.service",
            "deadlock-operator-storage-retention.timer",
        )
        release_systemd = release / "deploy/systemd"
        release_systemd.mkdir(parents=True, exist_ok=True)
        for unit_name in systemd_names:
            source = systemd_source / unit_name
            self.assertTrue(source.is_file(), f"missing fixture systemd source: {source}")
            shutil.copyfile(source, release_systemd / unit_name)

    def copy_deploy_script_with_fault(
        self,
        name: str,
        needle: str | None,
        replacement: str | None,
        systemctl: Path,
    ) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        if needle is not None:
            assert replacement is not None
            script = self.replace_unique_fault_needle(script, needle, replacement)
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def copy_deploy_script_with_curl(
        self,
        name: str,
        systemctl: Path,
        curl: Path,
        *,
        timeout_seconds: int | None = None,
    ) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", str(curl))
        if timeout_seconds is not None:
            script = script.replace(
                "SYSTEMD_OPERATION_TIMEOUT_SECONDS=120",
                f"SYSTEMD_OPERATION_TIMEOUT_SECONDS={timeout_seconds}",
                1,
            )
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def copy_runtime_with_fault(
        self, name: str, needle: str, replacement: str
    ) -> Path:
        script = RUNTIME_RESTORE_SCRIPT.read_text()
        script = self.replace_unique_fault_needle(script, needle, replacement)
        target = self.tools_dir / name
        protected_names = (
            "platform_live_qa_runtime_install.py",
            "platform_release_transaction.py",
            "platform_deploy_smoke.py",
            "platform_install_systemd_units.sh",
            "platform_release_systemd_state.py",
        )
        protected_before: dict[str, tuple[str, int, int, int, int]] = {}
        for protected_name in protected_names:
            protected = self.tools_dir / protected_name
            metadata = protected.lstat()
            self.assertTrue(stat.S_ISREG(metadata.st_mode), protected_name)
            protected_before[protected_name] = (
                hashlib.sha256(protected.read_bytes()).hexdigest(),
                stat.S_IMODE(metadata.st_mode),
                metadata.st_uid,
                metadata.st_gid,
                metadata.st_nlink,
            )
        target.write_text(script)
        target.chmod(0o755)
        self.install_test_lock_helper(target.parent / "platform_release_lock.sh")
        self.write_isolated_service_user_provisioner(target.parent)
        rollback_release = getattr(self, "_rollback_source_release", None)
        if isinstance(rollback_release, Path):
            self.write_isolated_nginx_state_writer(
                target.parent, rollback_release
            )
        for protected_name, expected in protected_before.items():
            protected = self.tools_dir / protected_name
            metadata = protected.lstat()
            actual = (
                hashlib.sha256(protected.read_bytes()).hexdigest(),
                stat.S_IMODE(metadata.st_mode),
                metadata.st_uid,
                metadata.st_gid,
                metadata.st_nlink,
            )
            self.assertEqual(actual, expected, protected_name)
        return target

    def write_isolated_service_user_provisioner(self, tools_dir: Path) -> Path:
        helper = tools_dir / "platform_prepare_service_user.sh"
        marker = self.root / "service-user-provisioner.fixture"
        helper.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"[[ \"${{1:-}}\" == --app-dir && \"${{2:-}}\" == {str(self.app_dir)!r} \\\n"
            "  && \"${3:-}\" == --apply && $# -eq 3 ]] || exit 91\n"
            f"printf '%s\\n' contained >> {str(marker)!r}\n",
            encoding="utf-8",
        )
        helper.chmod(0o755)
        return helper

    def stage_rollback_nginx_inputs(self, release: Path) -> None:
        """Stage only the three immutable Nginx inputs used by rollback."""

        for relative in (
            "deploy/nginx/deadlock-platform.conf",
            "deploy/nginx/nginx.conf",
            "deploy/nginx/snippets/deadlock-platform-security-headers.conf",
        ):
            source = REPO_ROOT / "platform" / relative
            source_metadata = source.lstat()
            self.assertTrue(stat.S_ISREG(source_metadata.st_mode), str(source))
            target = release / relative
            target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
            target_metadata = target.lstat()
            self.assertTrue(stat.S_ISREG(target_metadata.st_mode), str(target))
            self.assertEqual(target_metadata.st_uid, 0, str(target))
            self.assertEqual(target_metadata.st_gid, 0, str(target))
            self.assertEqual(target_metadata.st_nlink, 1, str(target))
            self.assertEqual(target.read_bytes(), source.read_bytes(), str(target))

    def write_isolated_nginx_state_writer(
        self, tools_dir: Path, expected_release: Path | None = None
    ) -> Path:
        """Write a strict Nginx test stub that only records temp state."""

        tool = tools_dir / "platform_install_nginx.py"
        expected_release_literal = (
            "None"
            if expected_release is None
            else f"Path({str(expected_release)!r})"
        )
        script = (
            "import os, sys\n"
            "from pathlib import Path\n"
            f"expected_release = {expected_release_literal}\n"
            f"release_parent = Path({str(self.releases)!r})\n"
            f"expected_state = Path({str(self.root / 'nginx.state')!r})\n"
            "arguments = sys.argv[1:]\n"
            "if len(arguments) != 10 or arguments[8:] != ['--apply', '--json']:\n"
            "    raise SystemExit(91)\n"
            "if arguments[0::2][:4] != [\n"
            "    '--source', '--main-source', '--snippet-source', '--candidate-root'\n"
            "]:\n"
            "    raise SystemExit(92)\n"
            "candidate_root = Path(arguments[7])\n"
            "if (not candidate_root.is_absolute() or candidate_root.is_symlink()\n"
            "        or candidate_root.parent != release_parent\n"
            "        or candidate_root.resolve(strict=True) != candidate_root\n"
            "        or not candidate_root.is_dir()):\n"
            "    raise SystemExit(93)\n"
            "if expected_release is not None and candidate_root != expected_release:\n"
            "    raise SystemExit(94)\n"
            "expected_paths = (\n"
            "    candidate_root / 'deploy/nginx/deadlock-platform.conf',\n"
            "    candidate_root / 'deploy/nginx/nginx.conf',\n"
            "    candidate_root / 'deploy/nginx/snippets/deadlock-platform-security-headers.conf',\n"
            ")\n"
            "if tuple(arguments[index] for index in (1, 3, 5)) != tuple(map(str, expected_paths)):\n"
            "    raise SystemExit(95)\n"
            "if expected_release is not None and any(\n"
            "        path.is_symlink() or not path.is_file() for path in expected_paths):\n"
            "    raise SystemExit(96)\n"
            "state_path = Path(os.environ.get('PLATFORM_TEST_NGINX_STATE', ''))\n"
            "label = os.environ.get('PLATFORM_TEST_NGINX_LABEL', '')\n"
            "if (state_path != expected_state or state_path.is_symlink()\n"
            "        or not label or len(label) > 64 or not label.isascii()\n"
            "        or any(not (character.isalnum() or character in '._-')\n"
            "               for character in label)):\n"
            "    raise SystemExit(97)\n"
            "state_path.write_text(label + '\\n', encoding='ascii')\n"
        )
        tool.write_text(script, encoding="ascii")
        tool.chmod(0o755)
        return tool

    def copy_rollback_with_runtime(self, name: str, runtime: Path) -> Path:
        script = self.script_with_physical_tools(ROLLBACK_SCRIPT)
        needle = 'RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"'
        self.assertIn(needle, script)
        script = script.replace(needle, f'RUNTIME_RESTORE_TOOL="{runtime}"', 1)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        script = script.replace("/usr/bin/systemctl", str(systemctl))
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def instrument_gated_rollback_failure_steps(
        self, script_path: Path, diagnostic_path: Path
    ) -> None:
        """Record only the failed gated-recovery step and durable phase."""

        script = script_path.read_text(encoding="utf-8")
        recorder = (
            "test_record_gated_recovery_failure() {\n"
            "  local step=\"$1\" phase\n"
            "  phase=\"$(transaction_json | json_field phase 2>/dev/null || true)\"\n"
            "  case \"$phase\" in prepared|venv-transitioned|current-switched|"
            "pointers-switched|rollback-runtime-pending|rollback-cache-purged|"
            "services-restarted|host-smoke-passed|nginx-applied|"
            "rollback-runtime-applied) ;; *) phase=unknown ;; esac\n"
            "  case \"$step\" in "
            "prepare_bundle|install_shim|prepared_guard|capture_systemd|"
            "verify_systemd|close_gate|bind_gate|verify_gate|exchange_venv|"
            "phase_venv|switch_current|phase_current|switch_previous|"
            "phase_pointers|phase_runtime_pending|select_runtime_prepare|"
            "runtime_prepare|cache_purge|phase_cache_purged|"
            "select_runtime_restart|runtime_restart|phase_services|"
            "runtime_smoke|verify_restarted_systemd|finish_gated|"
            "finish_verify_systemd|finish_verify_gate|stage_public|"
            "record_public_stage|host_smoke|record_host_proof|"
            "open_gate|phase_nginx|phase_runtime_applied|"
            "complete_retained|clear_systemd|complete_final) ;; "
            "*) step=unknown ;; esac\n"
            f"  printf 'phase=%s step=%s\\n' \"$phase\" \"$step\" > {shlex.quote(str(diagnostic_path))} || true\n"
            "}\n"
        )
        insert_before = "resume_gated_rollback_before_runtime() {"
        self.assertEqual(script.count(insert_before), 1)
        script = script.replace(insert_before, recorder + "\n" + insert_before, 1)

        def annotate_function(
            source: str,
            function_start: str,
            function_end: str,
            steps: tuple[str, ...],
        ) -> str:
            start = source.index(function_start)
            end = source.index(function_end, start + len(function_start))
            body = source[start:end]
            self.assertEqual(body.count("|| return 1"), len(steps))
            for step in steps:
                body = body.replace(
                    "|| return 1",
                    f"|| {{ test_record_gated_recovery_failure {step}; return 1; }}",
                    1,
                )
            return source[:start] + body + source[end:]

        script = annotate_function(
            script,
            "resume_gated_rollback_before_runtime() {",
            "recover_rollback_to_original() {",
            (
                "prepare_bundle", "install_shim", "prepared_guard", "capture_systemd",
                "verify_systemd", "close_gate", "bind_gate", "verify_gate",
                "verify_gate", "exchange_venv", "phase_venv", "switch_current",
                "phase_current", "switch_previous", "phase_pointers",
                "phase_runtime_pending", "select_runtime_prepare", "runtime_prepare",
                "cache_purge", "phase_cache_purged", "select_runtime_restart",
                "runtime_restart", "phase_services", "runtime_smoke",
                "verify_restarted_systemd",
            ),
        )
        script = annotate_function(
            script,
            "finish_gated_rollback() {",
            "resume_gated_rollback_before_runtime() {",
            (
                "finish_verify_systemd", "finish_verify_gate", "stage_public",
                "record_public_stage", "host_smoke", "record_host_proof",
                "finish_verify_systemd", "open_gate", "phase_nginx",
                "phase_runtime_applied", "complete_retained", "clear_systemd",
                "complete_final",
            ),
        )
        script_path.write_text(script, encoding="utf-8")
        script_path.chmod(0o755)

    def instrument_runtime_reconcile_observer(
        self, runtime_path: Path, label: str
    ) -> Path:
        """Record one fixed failure stage around the unchanged C installer."""

        installer = self.tools_dir / "platform_live_qa_runtime_install.py"
        installer_metadata = installer.lstat()
        self.assertTrue(stat.S_ISREG(installer_metadata.st_mode))
        self.assertFalse(installer.is_symlink())
        self.assertEqual(installer_metadata.st_uid, 0)
        self.assertEqual(installer_metadata.st_gid, 0)
        self.assertEqual(installer_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(installer_metadata.st_mode), 0o444)
        expected_sha256 = getattr(self, "_typed_runtime_installer_sha256", None)
        self.assertIsInstance(expected_sha256, str)
        self.assertEqual(
            hashlib.sha256(installer.read_bytes()).hexdigest(), expected_sha256
        )

        diagnostic_path = self.root / f".{label}-runtime-reconcile-stage.json"
        diagnostic_fd = os.open(
            diagnostic_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        os.close(diagnostic_fd)
        diagnostic_metadata = diagnostic_path.lstat()
        self.assertTrue(stat.S_ISREG(diagnostic_metadata.st_mode))
        self.assertEqual(diagnostic_metadata.st_uid, os.geteuid())
        self.assertEqual(diagnostic_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(diagnostic_metadata.st_mode), 0o600)
        self._runtime_reconcile_stage_diagnostic = diagnostic_path

        execution_path = self.root / f".{label}-runtime-reconcile-execution.json"
        execution_fd = os.open(
            execution_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        os.close(execution_fd)
        execution_metadata = execution_path.lstat()
        self.assertTrue(stat.S_ISREG(execution_metadata.st_mode))
        self.assertEqual(execution_metadata.st_uid, os.geteuid())
        self.assertEqual(execution_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(execution_metadata.st_mode), 0o600)
        self._runtime_reconcile_execution_diagnostic = execution_path

        observer_path = self.root / f".{label}-runtime-reconcile-observer.py"
        observer_template = """from pathlib import Path
import hashlib
import json
import os
import runpy
import stat
import sys

HELPER = Path(HELPER_PATH_LITERAL)
HELPER_SHA256 = EXPECTED_SHA256_LITERAL
DIAGNOSTIC = Path(DIAGNOSTIC_PATH_LITERAL)
EXECUTION_DIAGNOSTIC = Path(EXECUTION_DIAGNOSTIC_PATH_LITERAL)
OBSERVER_COMPONENT = "runtime_reconcile_observer"
OBSERVER_STAGES = {"observer_setup", "observer_setup_identity"}
INSTALL_STAGES = {
    "trusted_layout", "prewrite_cleanup", "source_validation",
    "payload_stage_build", "payload_publish", "retention",
    "staging_cleanup", "final_payload_validation",
}
RUNTIME_STAGES = {
    "main_lock", "reconcile_lock", "install_lock",
    "active_release", "rollback_authorization",
    "candidate_identity",
    "install_unclassified", "reconcile_return_failure",
    "reconcile_entrypoint_failure",
} | {"install_" + stage for stage in INSTALL_STAGES}
recorded = False

def record(component, stage):
    global recorded
    if recorded:
        return
    if ((component == "runtime_reconcile" and stage not in RUNTIME_STAGES)
            or (component == OBSERVER_COMPONENT and stage not in OBSERVER_STAGES)
            or component not in {"runtime_reconcile", OBSERVER_COMPONENT}):
        return
    try:
        descriptor = os.open(DIAGNOSTIC, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            metadata = os.fstat(descriptor)
            if (not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or metadata.st_nlink != 1
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_size != 0):
                return
            encoded = json.dumps(
                {"component": component, "result": "failed", "stage": stage},
                sort_keys=True, separators=(",", ":"),
            ).encode("ascii") + b"\\n"
            offset = 0
            while offset < len(encoded):
                written = os.write(descriptor, encoded[offset:])
                if written <= 0:
                    return
                offset += written
            os.fsync(descriptor)
            recorded = True
        finally:
            os.close(descriptor)
    except BaseException:
        return

def fail_observer(stage):
    record(OBSERVER_COMPONENT, stage)
    try:
        os.write(2, ("RUNTIME_RECONCILE_OBSERVER status=failed stage=" + stage + "\\n").encode("ascii"))
    except BaseException:
        pass
    raise SystemExit(90)

forwarded_args = list(sys.argv[2:])
helper_argument = sys.argv[1] if len(sys.argv) > 1 else ""
identity_valid = False
try:
    metadata = HELPER.lstat()
    identity_valid = (
        helper_argument == str(HELPER)
        and stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and metadata.st_nlink == 1
        and stat.S_IMODE(metadata.st_mode) == 0o444
        and HELPER.resolve(strict=True) == HELPER
        and hashlib.sha256(HELPER.read_bytes()).hexdigest() == HELPER_SHA256
    )
except BaseException:
    identity_valid = False
if not identity_valid:
    fail_observer("observer_setup_identity")

try:
    runtime_globals = runpy.run_path(
        str(HELPER), run_name="oldsparky_runtime_reconcile_observer",
    )
    runtime_main = runtime_globals.get("main")
    runtime_module_globals = (
        runtime_main.__globals__ if callable(runtime_main) else None
    )
    required_functions = (
        "main", "_require_release_lock", "_active_release",
        "_rollback_reconcile_is_authorized", "_safe_release", "install",
        "_run_install_stage", "_install_stage_start",
    )
    if (not isinstance(runtime_module_globals, dict)
            or runtime_module_globals.get("__file__") != str(HELPER)
            or any(not callable(runtime_module_globals.get(name))
                   or runtime_module_globals[name].__globals__ is not runtime_module_globals
                   for name in required_functions)):
        raise RuntimeError("observer globals are not the runtime module globals")
except BaseException:
    fail_observer("observer_setup")

if (len(forwarded_args) != 7
        or forwarded_args[0] != "reconcile"
        or forwarded_args[1] != "--app-dir"
        or not forwarded_args[2]
        or forwarded_args[3] != "--rollback-transaction"
        or not forwarded_args[4]
        or forwarded_args[5] != "--transaction-source-release"
        or not forwarded_args[6]):
    fail_observer("observer_setup")

sys.argv[:] = [str(HELPER), *forwarded_args]
runtime_module_globals["__name__"] = "__main__"
stage_state = {"install": None}
lock_state = {"calls": 0}

def watch_failure(name, stage):
    original = runtime_module_globals[name]
    def observed(*args, **kwargs):
        if name == "_require_release_lock":
            lock_state["calls"] += 1
            lock_stage = ("main_lock", "reconcile_lock", "install_lock")
            failure_stage = lock_stage[min(lock_state["calls"] - 1, len(lock_stage) - 1)]
        else:
            failure_stage = stage
        try:
            return original(*args, **kwargs)
        except BaseException:
            record("runtime_reconcile", failure_stage)
            raise
    runtime_module_globals[name] = observed

for name, stage in (
    ("_require_release_lock", "main_lock"),
    ("_active_release", "active_release"),
    ("_rollback_reconcile_is_authorized", "rollback_authorization"),
    ("_safe_release", "candidate_identity"),
):
    watch_failure(name, stage)

original_run_install_stage = runtime_module_globals["_run_install_stage"]
original_install_stage_start = runtime_module_globals["_install_stage_start"]

def observe_install_stage(stage, operation):
    stage_state["install"] = stage if stage in INSTALL_STAGES else None
    try:
        return original_run_install_stage(stage, operation)
    except BaseException:
        failure_stage = "install_" + stage if stage in INSTALL_STAGES else "install_unclassified"
        record("runtime_reconcile", failure_stage)
        raise

def observe_install_stage_start(stage):
    stage_state["install"] = stage if stage in INSTALL_STAGES else None
    return original_install_stage_start(stage)

runtime_module_globals["_run_install_stage"] = observe_install_stage
runtime_module_globals["_install_stage_start"] = observe_install_stage_start

def normalized_child_status(value):
    if value is None:
        return 0
    if type(value) is int:
        return value & 255
    return 1

def record_execution(outcome, child_status):
    try:
        descriptor = os.open(
            EXECUTION_DIAGNOSTIC, os.O_WRONLY | os.O_NOFOLLOW,
        )
        try:
            metadata = os.fstat(descriptor)
            if (not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                    or metadata.st_nlink != 1
                    or stat.S_IMODE(metadata.st_mode) != 0o600
                    or metadata.st_size != 0):
                return
            encoded = json.dumps(
                {
                    "actual_main_entered": True,
                    "child_status": child_status,
                    "helper_sha256": HELPER_SHA256,
                    "main_outcome": outcome,
                    "prepare_only_invocation": True,
                    "setup_verified": True,
                },
                sort_keys=True, separators=(",", ":"),
            ).encode("ascii") + b"\\n"
            offset = 0
            while offset < len(encoded):
                written = os.write(descriptor, encoded[offset:])
                if written <= 0:
                    return
                offset += written
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except BaseException:
        return

try:
    status = runtime_module_globals["main"]()
except BaseException as error:
    child_status = normalized_child_status(
        error.code if isinstance(error, SystemExit) else 1
    )
    record_execution("raised", child_status)
    if not recorded:
        stage = "install_" + stage_state["install"] if stage_state["install"] in INSTALL_STAGES else "reconcile_entrypoint_failure"
        record("runtime_reconcile", stage)
    raise
child_status = normalized_child_status(status)
record_execution("returned", child_status)
if status != 0 and not recorded:
    stage = "install_" + stage_state["install"] if stage_state["install"] in INSTALL_STAGES else "reconcile_return_failure"
    record("runtime_reconcile", stage)
raise SystemExit(status)
"""
        observer_source = observer_template.replace(
            "HELPER_PATH_LITERAL", repr(str(installer))
        ).replace(
            "EXPECTED_SHA256_LITERAL", repr(expected_sha256)
        ).replace(
            "EXECUTION_DIAGNOSTIC_PATH_LITERAL", repr(str(execution_path))
        ).replace(
            "DIAGNOSTIC_PATH_LITERAL", repr(str(diagnostic_path))
        )
        compile(observer_source, str(observer_path), "exec")
        observer_path.write_text(observer_source, encoding="ascii")
        observer_path.chmod(0o444)
        observer_metadata = observer_path.lstat()
        self.assertTrue(stat.S_ISREG(observer_metadata.st_mode))
        self.assertEqual(observer_metadata.st_uid, os.geteuid())
        self.assertEqual(observer_metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(observer_metadata.st_mode), 0o444)

        runtime_source = runtime_path.read_text(encoding="utf-8")
        invocation = (
            '      run_private_command runtime_reconcile "$SHARED_VENV/bin/python" -I '
            '"$LIVE_QA_RUNTIME_INSTALLER" \\\n'
            '        reconcile --app-dir "$APP_DIR" \\\n'
            '        --rollback-transaction "$ROLLBACK_RECONCILE_TRANSACTION" \\\n'
        )
        self.assertEqual(runtime_source.count(invocation), 1)
        observed_invocation = (
            '      run_private_command runtime_reconcile "$SHARED_VENV/bin/python" -I '
            f'{shlex.quote(str(observer_path))} "$LIVE_QA_RUNTIME_INSTALLER" \\\n'
            '        reconcile --app-dir "$APP_DIR" \\\n'
            '        --rollback-transaction "$ROLLBACK_RECONCILE_TRANSACTION" \\\n'
        )
        runtime_path.write_text(
            runtime_source.replace(invocation, observed_invocation, 1),
            encoding="utf-8",
        )
        runtime_path.chmod(0o755)
        return diagnostic_path

    def runtime_reconcile_stage_failure_summary(self) -> str:
        path = getattr(self, "_runtime_reconcile_stage_diagnostic", None)
        if not isinstance(path, Path):
            return "runtime_reconcile_observer_stage=missing"
        try:
            metadata = path.lstat()
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                return "runtime_reconcile_observer_stage=invalid"
            if metadata.st_size == 0:
                return "runtime_reconcile_observer_stage=not-recorded"
            payload = json.loads(path.read_bytes())
            if (
                not isinstance(payload, dict)
                or set(payload) != {"component", "result", "stage"}
                or payload.get("result") != "failed"
            ):
                return "runtime_reconcile_observer_stage=invalid"
            component = payload.get("component")
            stage = payload.get("stage")
            runtime_stages = {
                "main_lock", "reconcile_lock", "install_lock",
                "active_release", "rollback_authorization",
                "candidate_identity",
                "install_unclassified", "reconcile_return_failure",
                "reconcile_entrypoint_failure",
                *("install_" + value for value in live_qa_runtime.INSTALL_DIAGNOSTIC_STAGES),
            }
            if component == "runtime_reconcile" and stage in runtime_stages:
                return f"runtime_reconcile_stage={stage} result=failed"
            if (
                component == "runtime_reconcile_observer"
                and stage in {"observer_setup", "observer_setup_identity"}
            ):
                return f"runtime_reconcile_observer_stage={stage} result=failed"
            return "runtime_reconcile_observer_stage=invalid"
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            return "runtime_reconcile_observer_stage=invalid"

    def runtime_reconcile_execution_summary(self) -> str:
        path = getattr(self, "_runtime_reconcile_execution_diagnostic", None)
        if not isinstance(path, Path):
            return "runtime_reconcile_execution=missing"
        descriptor = -1
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size > 512
            ):
                return "runtime_reconcile_execution=invalid"
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                raw = stream.read(513)
            if not raw or len(raw) > 512:
                return "runtime_reconcile_execution=missing"
            value = json.loads(raw.decode("ascii"))
            expected_sha256 = getattr(self, "_typed_runtime_installer_sha256", None)
            if (
                type(value) is not dict
                or set(value) != {
                    "actual_main_entered", "child_status", "helper_sha256",
                    "main_outcome", "prepare_only_invocation", "setup_verified",
                }
                or value.get("actual_main_entered") is not True
                or value.get("prepare_only_invocation") is not True
                or value.get("setup_verified") is not True
                or value.get("helper_sha256") != expected_sha256
                or value.get("main_outcome") not in {"returned", "raised"}
                or type(value.get("child_status")) is not int
                or not 0 <= value["child_status"] <= 255
            ):
                return "runtime_reconcile_execution=invalid"
            return (
                "runtime_reconcile_execution=verified "
                f"outcome={value['main_outcome']} child_status={value['child_status']}"
            )
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            return "runtime_reconcile_execution=invalid"
        finally:
            if descriptor >= 0:
                os.close(descriptor)

    def runtime_private_failure_summary(self) -> str:
        value = self._read_runtime_private_failure()
        if value is None:
            return "runtime_private_failure=not-recorded"
        if value.get("result") != "failed":
            return "runtime_private_failure=invalid"
        if value.get("component") == "preflight":
            return (
                "runtime_private_failure=failed component=preflight "
                f"class={value['class']}"
            )
        component = value.get("component")
        if type(component) is str:
            return f"runtime_private_failure=failed component={component}"
        return "runtime_private_failure=invalid"

    def instrument_runtime_private_failure(
        self, runtime_path: Path, label: str
    ) -> Path:
        """Record only the first allowlisted private runtime failure enum."""

        diagnostic_path = self.root / f".{label}-runtime-private-diagnostic.json"
        diagnostic_fd = os.open(
            diagnostic_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        os.close(diagnostic_fd)
        metadata = diagnostic_path.lstat()
        self.assertTrue(stat.S_ISREG(metadata.st_mode))
        self.assertEqual(metadata.st_uid, os.geteuid())
        self.assertEqual(metadata.st_nlink, 1)
        self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o600)
        self._runtime_private_diagnostic_path = diagnostic_path

        recorder_python = """import json
import os
import stat
import sys

filename, component, failure_class = sys.argv[1:]
components = {
    "systemd_state_validate", "runtime_artifact_proof", "runtime_reconcile",
    "systemd_units", "nginx_apply", "nginx_config_test", "nginx_reload",
    "systemd_restore_enabled", "systemd_state_restore", "systemd_restart",
    "systemd_active_api", "systemd_active_worker", "systemd_active_web",
    "readiness_internal", "readiness_public", "smoke_internal", "smoke_external",
}
classes = {
    "argument", "privilege", "lock", "layout", "tooling", "systemd_state",
    "transaction_state", "legacy_liveqa_authority", "liveqa_runtime", "nginx",
    "runtime",
}
if component == "preflight":
    if failure_class not in classes:
        raise SystemExit(1)
    payload = {"class": failure_class, "component": component, "result": "failed"}
elif component in components and not failure_class:
    payload = {"component": component, "result": "failed"}
else:
    raise SystemExit(1)

descriptor = os.open(filename, os.O_WRONLY | os.O_NOFOLLOW)
try:
    metadata = os.fstat(descriptor)
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid()
            or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_size != 0):
        raise SystemExit(1)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\\n"
    written = 0
    while written < len(encoded):
        count = os.write(descriptor, encoded[written:])
        if count <= 0:
            raise SystemExit(1)
        written += count
    os.fsync(descriptor)
finally:
    os.close(descriptor)
"""
        compile(recorder_python, "runtime_private_failure_recorder.py", "exec")
        recorder = (
            "test_record_runtime_private_failure() {\n"
            "  local component=\"$1\" failure_class=\"${2:-}\"\n"
            "  case \"$component\" in\n"
            "    preflight|systemd_state_validate|runtime_artifact_proof|runtime_reconcile|"
            "systemd_units|nginx_apply|nginx_config_test|nginx_reload|"
            "systemd_restore_enabled|systemd_state_restore|systemd_restart|"
            "systemd_active_api|systemd_active_worker|systemd_active_web|"
            "readiness_internal|readiness_public|smoke_internal|smoke_external) ;;\n"
            "    *) return 1 ;;\n"
            "  esac\n"
            f"  /usr/bin/python3 -I -c {shlex.quote(recorder_python)} "
            f"{shlex.quote(str(diagnostic_path))} \"$component\" \"$failure_class\"\n"
            "}\n"
        )
        source = runtime_path.read_text(encoding="utf-8")
        public_status = (
            'public_status() {\n'
            '  local status="$1"\n'
            '  local class="${2:-runtime}"\n'
        )
        self.assertEqual(source.count(public_status), 1)
        source = source.replace(
            public_status,
            recorder
            + public_status
            + '  if [[ "$status" == "failed" ]]; then\n'
            + '    test_record_runtime_private_failure preflight "$class" || true\n'
            + "  fi\n",
            1,
        )
        direct_command = (
            '  if [[ "$RUNTIME_PRIVATE_CAPTURE" != "1" ]]; then\n'
            '    "$@" >/dev/null 2>&1\n'
            '    return $?\n'
            '  fi\n'
        )
        self.assertEqual(source.count(direct_command), 1)
        source = source.replace(
            direct_command,
            '  if [[ "$RUNTIME_PRIVATE_CAPTURE" != "1" ]]; then\n'
            '    if "$@" >/dev/null 2>&1; then\n'
            '      return 0\n'
            '    else\n'
            '      status="$?"\n'
            '      test_record_runtime_private_failure "$component" "" || true\n'
            '      return "$status"\n'
            '    fi\n'
            '  fi\n',
            1,
        )
        status_capture = (
            '  if (( status == 0 )); then\n'
            '    rm -f -- "$marker_path"\n'
            '    return 0\n'
            '  fi\n'
        )
        self.assertEqual(source.count(status_capture), 1)
        source = source.replace(
            status_capture,
            '  if (( status != 0 )); then\n'
            '    test_record_runtime_private_failure "$component" "" || true\n'
            '  fi\n'
            + status_capture,
            1,
        )
        runtime_path.write_text(source, encoding="utf-8")
        runtime_path.chmod(0o755)
        return diagnostic_path

    def copy_rollback_with_systemctl(
        self, systemctl: Path, runtime_restore: Path | None = None
    ) -> Path:
        script = self.script_with_physical_tools(ROLLBACK_SCRIPT)
        if runtime_restore is not None:
            script = script.replace(
                'RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"',
                f'RUNTIME_RESTORE_TOOL="{runtime_restore}"',
                1,
            )
        script = script.replace("/usr/bin/systemctl", str(systemctl))
        target = self.root / "rollback-with-stateful-systemctl.sh"
        target.write_text(script)
        target.chmod(0o755)
        return target

    def write_test_runtime_restore(
        self, expected_release: Path | None = None
    ) -> Path:
        nginx_tool = self.write_isolated_nginx_state_writer(
            self.tools_dir, expected_release
        )
        path = self.root / "runtime-restore.sh"
        args_log = path.with_suffix(".args")
        path.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(args_log)!r}\n"
            "APP_DIR=\"\"; RELEASE=\"\"; "
            "SYSTEMCTL_BIN=\"${PLATFORM_SYSTEMCTL_BIN:-/usr/bin/systemctl}\"\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --app-dir) APP_DIR=\"$2\"; shift 2 ;;\n"
            "    --release) RELEASE=\"$2\"; shift 2 ;;\n"
            "    --systemctl) SYSTEMCTL_BIN=\"$2\"; shift 2 ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "PLATFORM_APP_DIR=\"$APP_DIR\" PLATFORM_SYSTEMCTL_BIN=\"$SYSTEMCTL_BIN\" \\\n"
            "  PLATFORM_ENABLE_SYSTEMD_UNITS=0 \\\n"
            "  \"$RELEASE/tools/platform_install_systemd_units.sh\"\n"
            "\"$APP_DIR/shared/venv/bin/python\" "
            f"{str(nginx_tool)!r} \\\n"
            '  --source "$RELEASE/deploy/nginx/deadlock-platform.conf" \\\n'
            '  --main-source "$RELEASE/deploy/nginx/nginx.conf" \\\n'
            '  --snippet-source "$RELEASE/deploy/nginx/snippets/deadlock-platform-security-headers.conf" \\\n'
            '  --candidate-root "$RELEASE" --apply --json\n'
        )
        path.chmod(0o755)
        return path

    def prepare_install_state(
        self,
        *,
        with_fake_python: bool = False,
        service_state_required: bool = False,
        defer_staging: bool = False,
        current_release_slug: str | None = None,
        current_source_sha: str | None = None,
        candidate_release_slug: str | None = None,
        candidate_source_sha: str | None = None,
    ) -> tuple[Path, Path, Path]:
        current = self.add_release(current_release_slug or "current")
        previous = self.add_release("previous")
        candidate = self.add_release(candidate_release_slug or "candidate")
        for release, slug, source_sha in (
            (current, current_release_slug, current_source_sha),
            (candidate, candidate_release_slug, candidate_source_sha),
        ):
            if slug is None or source_sha is None:
                continue
            metadata = release / "RELEASE.json"
            metadata.chmod(0o644)
            metadata.write_text(
                json.dumps({"release_slug": slug, "source_git_commit": source_sha}) + "\n",
                encoding="ascii",
            )
            metadata.chmod(0o444)
        (self.app_dir / "current").symlink_to(current)
        (self.app_dir / "previous").symlink_to(previous)
        (candidate / ".rollback").mkdir()
        freeze = candidate / "requirements-platform.freeze.txt"
        freeze.write_text("pip==test\n")
        freeze.chmod(0o444)
        (candidate / ".rollback" / "previous-release").write_text(f"{current}\n")
        (candidate / ".rollback" / "previous-release").chmod(0o600)
        (candidate / ".rollback" / "venv-transition").write_text("unchanged\n")
        (candidate / ".rollback" / "venv-transition").chmod(0o600)
        digest = hashlib.sha256(freeze.read_bytes()).hexdigest()
        (candidate / ".rollback" / "shared-freeze.sha256").write_text(f"{digest}\n")
        (candidate / ".rollback" / "shared-freeze.sha256").chmod(0o600)
        self.add_fake_venv(self.shared / "venv", marker="shared")
        if with_fake_python:
            self.write_fake_python(self.shared / "venv" / "bin" / "python")
        self.create_transaction(
            candidate,
            current,
            previous,
            service_state_required=service_state_required,
        )
        if not service_state_required and not defer_staging:
            self.run_transaction(
                "phase", "--expected", "prepared", "--phase", "venv-transitioned"
            )
            self.run_transaction(
                "phase", "--expected", "venv-transitioned", "--phase", "staged"
            )
            self.run_transaction(
                "record-services",
                "--service-state",
                "deadlock-api=active",
                "--service-state",
                "deadlock-worker=active",
                "--service-state",
                "deadlock-web=active",
                "--timer-active-before",
                "active",
            )
        return current, previous, candidate

    def install_candidate_gate_receipts(
        self,
        candidate: Path,
        current: Path | None,
        *,
        target_archive_sha: str | None = None,
        bind_transaction: bool = True,
    ) -> dict[str, str]:
        """Create valid content-addressed inputs for the resumed deploy gate."""

        candidate_metadata = json.loads((candidate / "RELEASE.json").read_text(encoding="ascii"))
        if current is None:
            baseline_source_sha = "b" * 40
            baseline_slug = f"gha-122-1-{baseline_source_sha[:12]}"
            current = self.root / "baseline-fixture" / baseline_slug
            current.mkdir(mode=0o755, parents=True)
            (current / "RELEASE.json").write_text(
                json.dumps({
                    "release_slug": baseline_slug,
                    "source_git_commit": baseline_source_sha,
                }) + "\n",
                encoding="ascii",
            )
            (current / "RELEASE.json").chmod(0o444)
        baseline_metadata = json.loads((current / "RELEASE.json").read_text(encoding="ascii"))
        target_sha = candidate_metadata["source_git_commit"]
        target_slug = candidate_metadata["release_slug"]
        baseline_sha = baseline_metadata["source_git_commit"]
        baseline_slug = baseline_metadata["release_slug"]
        target_archive_sha = target_archive_sha or hashlib.sha256(b"target archive fixture").hexdigest()
        baseline_archive_sha = hashlib.sha256(b"active baseline archive fixture").hexdigest()
        target_match = candidate_receipt.SLUG_RE.fullmatch(target_slug)
        baseline_match = candidate_receipt.SLUG_RE.fullmatch(baseline_slug)
        if target_match is None or baseline_match is None:
            raise AssertionError("candidate gate fixtures require workflow release slugs")
        target_run_id, target_attempt = target_match.group(1), target_match.group(2)
        baseline_run_id, baseline_attempt = baseline_match.group(1), baseline_match.group(2)
        classifier_run_id, classifier_attempt = "9002", "1"
        target_outer_id, baseline_outer_id = "9001", "9000"
        target_outer_digest = "sha256:" + "c" * 64
        baseline_outer_digest = "sha256:" + "b" * 64

        def acceptance_bytes(
            source_sha: str, release_slug: str, archive_sha: str,
            run_id: str, run_attempt: str, outer_id: str, outer_digest: str,
        ) -> bytes:
            value: dict[str, object] = {
                "schema_version": 1,
                "kind": "platform-candidate-acceptance",
                "status": "passed",
                "source_sha": source_sha,
                "release_slug": release_slug,
                "artifact_sha256": archive_sha,
                "outer_artifact_id": outer_id,
                "outer_artifact_digest": outer_digest,
                "workflow_run_id": run_id,
                "workflow_run_attempt": run_attempt,
                "classifier_run_id": classifier_run_id,
                "classifier_run_attempt": classifier_attempt,
                "security_provenance_digest": "d" * 64,
                "baseline_runtime_proof_digest": None,
                "public_source_id": candidate_receipt.PUBLIC_SOURCE,
                "public_fixture_manifest_sha256": "e" * 64,
                "journey_report_sha256": "f" * 64,
                "cleanup_receipt_sha256": "0" * 64,
                "journeys": list(candidate_receipt.EXPECTED_JOURNEYS),
                "test_counts": dict(candidate_receipt.EXPECTED_COUNTS),
                "checks": {key: "passed" for key in candidate_receipt.EXPECTED_CHECKS},
            }
            raw = (
                json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
            ).encode("ascii")
            candidate_receipt.validate_receipt(raw, expected={
                "source_sha": source_sha,
                "release_slug": release_slug,
                "archive_sha256": archive_sha,
                "outer_artifact_id": outer_id,
                "outer_artifact_digest": outer_digest,
                "archive_origin_run_id": run_id,
                "archive_origin_run_attempt": run_attempt,
                "workflow_run_id": run_id,
                "workflow_run_attempt": run_attempt,
                "classifier_run_id": classifier_run_id,
                "classifier_run_attempt": classifier_attempt,
                "security_provenance_digest": "d" * 64,
                "baseline_proof_digest": "none",
                "candidate_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            })
            return raw

        def store(relative: Path, raw: bytes) -> Path:
            digest = hashlib.sha256(raw).hexdigest()
            path = self.shared / relative / f"{digest}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            path.chmod(0o600)
            return path

        target_receipt_path = store(
            Path("candidate-acceptance") / target_slug,
            acceptance_bytes(
                target_sha, target_slug, target_archive_sha, target_run_id,
                target_attempt, target_outer_id, target_outer_digest,
            ),
        )
        baseline_receipt_path = store(
            Path("candidate-acceptance") / baseline_slug,
            acceptance_bytes(
                baseline_sha, baseline_slug, baseline_archive_sha, baseline_run_id,
                baseline_attempt, baseline_outer_id, baseline_outer_digest,
            ),
        )
        baseline_identity = {
            "source_sha": baseline_sha,
            "release_slug": baseline_slug,
            "artifact_sha256": baseline_archive_sha,
            "release_json_sha256": hashlib.sha256(
                (current / "RELEASE.json").read_bytes()
            ).hexdigest(),
            "outer_artifact_id": baseline_outer_id,
            "outer_artifact_digest": baseline_outer_digest,
            "run_id": baseline_run_id,
            "run_attempt": baseline_attempt,
        }
        candidate_identity = {
            "source_sha": target_sha,
            "release_slug": target_slug,
            "artifact_sha256": target_archive_sha,
            "release_json_sha256": hashlib.sha256(
                (candidate / "RELEASE.json").read_bytes()
            ).hexdigest(),
            "outer_artifact_id": target_outer_id,
            "outer_artifact_digest": target_outer_digest,
            "run_id": target_run_id,
            "run_attempt": target_attempt,
        }
        compatibility = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-compatibility",
            "status": "passed",
            "baseline": baseline_identity,
            "candidate": candidate_identity,
            "alembic": {
                "baseline_head": "fixture_head",
                "candidate_head": "fixture_head",
                "baseline_revisions_sha256": "7" * 64,
                "candidate_revisions_sha256": "7" * 64,
                "revision_count": 1,
            },
            "checks": dict(input_guard.BASELINE_COMPATIBILITY_CHECKS),
        }
        compatibility_raw = (
            json.dumps(compatibility, sort_keys=True, separators=(",", ":")) + "\n"
        ).encode("ascii")
        compatibility_sha = hashlib.sha256(compatibility_raw).hexdigest()
        input_guard.validate_baseline_compatibility_receipt(
            compatibility,
            compatibility_sha,
            baseline_archive=baseline_identity,
            candidate_archive=candidate_identity,
        )
        compatibility_path = store(
            Path("baseline-compatibility") / baseline_slug,
            compatibility_raw,
        )

        if bind_transaction:
            state_path = self.shared / STATE_NAME
            record = transaction._load_record(state_path)
            record.update({
                "candidate_source_sha": target_sha,
                "candidate_artifact_sha256": target_archive_sha,
                "candidate_ci_receipt_sha256": target_receipt_path.stem,
                "baseline_ci_receipt_sha256": baseline_receipt_path.stem,
                "baseline_compatibility_receipt_sha256": compatibility_sha,
            })
            transaction._write_record(
                state_path, transaction._record_for_write(record), creating=False
            )
        return {
            "PLATFORM_CANDIDATE_SOURCE_SHA": target_sha,
            "PLATFORM_CANDIDATE_ARTIFACT_SHA256": target_archive_sha,
            "PLATFORM_CANDIDATE_CI_RECEIPT_PATH": str(target_receipt_path),
            "PLATFORM_CANDIDATE_CI_RECEIPT_SHA256": target_receipt_path.stem,
            "PLATFORM_BASELINE_CI_RECEIPT_PATH": str(baseline_receipt_path),
            "PLATFORM_BASELINE_CI_RECEIPT_SHA256": baseline_receipt_path.stem,
            "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_PATH": str(compatibility_path),
            "PLATFORM_BASELINE_COMPATIBILITY_RECEIPT_SHA256": compatibility_sha,
        }

    def install_isolated_public_gate_cli(self) -> Path:
        """Install an app-scoped public-gate double in the copied tools tree.

        The transaction tool and candidate receipt validators stay real. This
        replacement writes only private receipts under the per-test app root;
        it never reads or changes host Nginx, TLS, systemd, or proc state.
        """

        gate = self.tools_dir / "platform_nginx_public_gate.py"
        gate_source = """#!/usr/bin/env python3
import hashlib, json, os, runpy, stat, sys
from pathlib import Path

def _validate_candidate_host_proof_contract(proof, *, allow_legacy_prior_open=False):
    return runpy.run_path('GATE_SOURCE_PATH')['_validate_candidate_host_proof_contract'](
        proof, allow_legacy_prior_open=allow_legacy_prior_open
    )

args = sys.argv[1:] if __name__ == '__main__' else [
    '__contract_import__', '--app-dir', '/tmp',
    '--transaction-state', '/tmp/shared/.release-operation.json',
    '--receipt', '/tmp/shared/.release-public-gate.json',
    '--drain-timeout-seconds', '1',
]
if '--diagnostic' in args:
    args = [argument for argument in args if argument != '--diagnostic']
if not args:
    raise SystemExit(2)
command = args[0]
options = dict(zip(args[1::2], args[2::2]))
app = Path(options['--app-dir']).resolve()
shared = app / 'shared'
state_path = Path(options['--transaction-state']).resolve()
receipt_path = Path(options['--receipt']).resolve()
if command != '__contract_import__' and (state_path != shared / '.release-operation.json' or receipt_path != shared / '.release-public-gate.json'):
    raise SystemExit('gate fixture path escaped isolated app root')
if command != '__contract_import__' and (not state_path.is_file() or state_path.is_symlink()):
    raise SystemExit('transaction journal is not a regular fixture file')

def read_json(path):
    raw = path.read_bytes()
    if not raw.endswith(b'\\n'):
        raise SystemExit('fixture JSON is not newline terminated')
    return json.loads(raw)

def write_private(path, value):
    raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\\n').encode('ascii')
    temporary = path.with_name(path.name + '.fixture-tmp')
    if temporary.exists() or temporary.is_symlink():
        raise SystemExit('fixture temporary receipt already exists')
    temporary.write_bytes(raw)
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)

state_raw = b'{}' if command == '__contract_import__' else state_path.read_bytes()
state = json.loads(state_raw)
expected_current = state.get('current_before') or 'none'
expected_previous = state.get('previous_before') or 'none'
operation = state.get('operation')
if command == '__contract_import__':
    target_release = target_source = target_artifact = target_ci = prior_open = None
elif operation == 'install':
    target_release = state.get('candidate_release')
    target_source = state.get('candidate_source_sha')
    target_artifact = state.get('candidate_artifact_sha256')
    target_ci = state.get('candidate_ci_receipt_sha256')
    prior_open = None
elif operation == 'rollback':
    target_release = state.get('public_gate_target_release')
    target_source = state.get('public_gate_target_source_sha')
    target_artifact = state.get('public_gate_target_artifact_sha256')
    target_ci = state.get('public_gate_target_ci_receipt_sha256')
    prior_open = state.get('public_gate_prior_open_receipt_sha256')
else:
    raise SystemExit('unsupported transaction operation')
operation_id = hashlib.sha256(
    (str(state.get('operation_id')) + ':public-gate').encode('ascii')
).hexdigest()[:32]
stage_fields = {
    'candidate_vhost_sha256': '1' * 64,
    'candidate_source_vhost_sha256': '2' * 64,
    'candidate_renderer_sha256': '3' * 64,
    'candidate_nginx_dependencies_sha256': '4' * 64,
    'candidate_static_sha256': '5' * 64,
    'public_listener_inventory_sha256': '6' * 64,
    'candidate_unit_config_sha256': '7' * 64,
    'candidate_unit_config_policy': 'stable-config-v1',
}
if command == 'close':
    candidate = Path(options['--candidate-release']).resolve()
    if candidate.parent != (app / 'releases').resolve() or str(candidate) != target_release:
        raise SystemExit('candidate path escaped isolated app releases')
    if (options.get('--candidate-source-sha') != target_source
            or options.get('--candidate-artifact-sha256') != target_artifact
            or options.get('--expected-current') != expected_current
            or options.get('--expected-previous') != expected_previous):
        raise SystemExit('close inputs do not match exact transaction journal')
    if operation == 'rollback':
        prior_raw = receipt_path.read_bytes()
        prior_gate = json.loads(prior_raw)
        prior_digest = hashlib.sha256(prior_raw).hexdigest()
        if (prior_gate.get('state') != 'opened'
                or prior_gate.get('operation') != 'install'
                or prior_digest != prior_open
                or prior_open != state.get('public_gate_prior_open_receipt_sha256')):
            raise SystemExit('rollback close lacks its exact opened P authority')
        archive_dir = shared / 'public-gate-receipts'
        archive_dir.mkdir(mode=0o700, exist_ok=True)
        if archive_dir.is_symlink() or not archive_dir.is_dir():
            raise SystemExit('opened-gate archive escaped isolated shared directory')
        archive_path = archive_dir / (prior_digest + '.json')
        try:
            descriptor = os.open(
                archive_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0),
                0o600,
            )
        except FileExistsError:
            info = archive_path.lstat()
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or archive_path.read_bytes() != prior_raw):
                raise SystemExit('opened-gate archive identity conflicts')
        else:
            with os.fdopen(descriptor, 'wb') as stream:
                stream.write(prior_raw)
    vhost_path = app / 'test-nginx/sites-available/deadlock-platform'
    vhost_path.parent.mkdir(parents=True, exist_ok=True)
    vhost_before_raw = b'fixture prior vhost\\n'
    vhost_path.write_bytes(vhost_before_raw)
    vhost_path.chmod(0o644)
    vhost_info = vhost_path.stat()
    vhost_before = {
        'sha256': hashlib.sha256(vhost_before_raw).hexdigest(),
        'device': vhost_info.st_dev,
        'inode': vhost_info.st_ino,
        'mode': stat.S_IMODE(vhost_info.st_mode),
        'owner': 0,
    }
    value = {
        'schema_version': 2,
        'operation': operation, 'state': 'closed', 'operation_id': operation_id,
        'app_dir': str(app),
        'candidate_release': target_release,
        'candidate_source_sha': target_source,
        'candidate_artifact_sha256': target_artifact,
        'candidate_ci_receipt_sha256': target_ci,
        'baseline_compatibility_receipt_sha256': state['baseline_compatibility_receipt_sha256'],
        'baseline_ci_receipt_sha256': state['baseline_ci_receipt_sha256'],
        'current_before': state['current_before'],
        'previous_before': state['previous_before'],
        'prior_open_receipt_sha256': prior_open,
        'quiesce_state_sha256': hashlib.sha256(state_raw).hexdigest(),
        'vhost_path': str(vhost_path),
        'vhost_before': vhost_before,
        'gate_snippet_before': None,
        'maintenance_sha256': 'c' * 64,
        'nginx_master_pid': 123,
        'old_workers': [],
        'drain_timeout_seconds': int(options['--drain-timeout-seconds']),
        'created_unix_ns': 1,
        'closed_unix_ns': 2,
        'maintenance_vhost_identity': {'sha256': '4' * 64, 'mode': 0o644, 'owner': 0},
        'gate_snippet_current_identity': {'sha256': '5' * 64, 'mode': 0o644, 'owner': 0},
        'nginx_generation_stop_proof': {
            'unit': 'nginx.service', 'unit_sha256': '6' * 64,
            'old_master_pid': 123, 'stopped_control_group': '/system.slice/nginx.service',
            'generation_absent': True, 'listeners_absent': [80, 443, 8443],
            'new_master_pid': 124, 'verified_unix_ns': 2,
        },
    }
    closed_raw = (json.dumps(value, sort_keys=True, separators=(',', ':')) + '\\n').encode('ascii')
    value['closed_receipt_sha256'] = hashlib.sha256(closed_raw).hexdigest()
    write_private(receipt_path, value)
elif command == 'verify-closed':
    gate = read_json(receipt_path)
    required = {
        'operation': operation, 'state': 'closed',
        'candidate_release': target_release,
        'candidate_source_sha': target_source,
        'candidate_artifact_sha256': target_artifact,
        'candidate_ci_receipt_sha256': target_ci,
        'baseline_compatibility_receipt_sha256': state.get('baseline_compatibility_receipt_sha256'),
        'baseline_ci_receipt_sha256': state.get('baseline_ci_receipt_sha256'),
        'current_before': state.get('current_before'),
        'previous_before': state.get('previous_before'),
        'quiesce_state_sha256': state.get('public_gate_quiesce_sha256'),
        'prior_open_receipt_sha256': prior_open,
    }
    if any(gate.get(key) != value for key, value in required.items()):
        raise SystemExit('closed receipt does not bind exact transaction bytes')
    if (gate.get('operation_id') != operation_id
            or hashlib.sha256(receipt_path.read_bytes()).hexdigest()
                != state.get('public_gate_receipt_sha256')):
        raise SystemExit('closed receipt operation identity is invalid')
    if (options.get('--expected-current') != expected_current
            or options.get('--expected-previous') != expected_previous):
        raise SystemExit('verification pointers do not match journal')
elif command == 'stage-candidate-public':
    gate = read_json(receipt_path)
    candidate = Path(options['--candidate-release']).resolve()
    if (gate.get('state') != 'closed' or gate.get('operation') != operation
            or str(candidate) != target_release
            or options.get('--expected-current') != expected_current
            or options.get('--expected-previous') != expected_previous
            or gate.get('candidate_release') != target_release
            or gate.get('candidate_source_sha') != target_source
            or gate.get('candidate_artifact_sha256') != target_artifact
            or gate.get('candidate_ci_receipt_sha256') != target_ci):
        raise SystemExit('candidate stage requires the exact closed target receipt')
    value = {
        'schema_version': 2, 'kind': 'platform-public-gate-stage',
        'operation_id': gate['operation_id'],
        'closed_receipt_sha256': hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
        'candidate_release': target_release,
        'candidate_source_sha': target_source,
        'candidate_artifact_sha256': target_artifact,
        'candidate_ci_receipt_sha256': target_ci,
        **stage_fields,
    }
    write_private(shared / '.release-public-gate-stage.json', value)
elif command == 'open':
    gate = read_json(receipt_path)
    proof_path = Path(options['--candidate-pass-receipt']).resolve()
    if proof_path.parent != shared or not proof_path.is_file() or proof_path.is_symlink():
        raise SystemExit('host proof path escaped isolated shared directory')
    proof = read_json(proof_path)
    if (proof.get('kind') != 'platform-candidate-host-gate'
            or proof.get('status') != 'passed'
            or proof.get('operation_id') != gate.get('operation_id')
            or gate.get('state') != 'closed'
            or gate.get('operation') != operation
            or str(Path(options['--candidate-release']).resolve()) != target_release
            or options.get('--expected-current') != expected_current
            or options.get('--expected-previous') != expected_previous
            or proof.get('gate_receipt_sha256') != hashlib.sha256(receipt_path.read_bytes()).hexdigest()
            or proof.get('candidate_release') != target_release
            or proof.get('candidate_source_sha') != target_source
            or proof.get('candidate_artifact_sha256') != target_artifact
            or proof.get('candidate_ci_receipt_sha256') != target_ci):
        raise SystemExit('host proof does not bind exact staged candidate')
    transaction = json.loads(state_path.read_bytes())
    gate['closing_intent_sha256'] = gate['closed_receipt_sha256']
    gate['closed_receipt_sha256'] = transaction['public_gate_receipt_sha256']
    gate['candidate_host_proof_sha256'] = hashlib.sha256(proof_path.read_bytes()).hexdigest()
    gate['state'] = 'opened'
    gate['opened_unix_ns'] = 3
    gate['candidate_vhost_identity'] = {'sha256': stage_fields['candidate_vhost_sha256'], 'mode': 0o644, 'owner': 0}
    gate['gate_snippet_open_identity'] = {'sha256': '8' * 64, 'mode': 0o644, 'owner': 0}
    write_private(receipt_path, gate)
elif command == '__contract_import__':
    pass
else:
    raise SystemExit('unsupported public-gate fixture command')
"""
        gate_source = gate_source.replace(
            "GATE_SOURCE_PATH",
            str(REPO_ROOT / "platform/tools/platform_nginx_public_gate.py"),
        )
        compile(gate_source, str(gate), "exec")
        gate.write_text(gate_source, encoding="ascii")
        gate.chmod(0o755)
        return gate

    def close_and_bind_candidate_public_gate(self, candidate: Path) -> None:
        """Create the closed test receipt and bind it through the real journal CLI."""

        state_path = self.shared / STATE_NAME
        state = json.loads(state_path.read_text(encoding="ascii"))
        receipt_path = self.shared / ".release-public-gate.json"
        self.run_script(
            self.tools_dir / "platform_nginx_public_gate.py",
            "close",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            state.get("current_before") or "none",
            "--expected-previous",
            state.get("previous_before") or "none",
            "--candidate-release",
            str(candidate),
            "--candidate-source-sha",
            state["candidate_source_sha"],
            "--candidate-artifact-sha256",
            state["candidate_artifact_sha256"],
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(receipt_path),
            "--drain-timeout-seconds",
            "120",
        )
        self.run_transaction(
            "bind-public-gate-close", "--gate-receipt", str(receipt_path)
        )
        self.run_script(
            self.tools_dir / "platform_nginx_public_gate.py",
            "verify-closed",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            state.get("current_before") or "none",
            "--expected-previous",
            state.get("previous_before") or "none",
            "--candidate-release",
            str(candidate),
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(receipt_path),
            "--drain-timeout-seconds",
            "120",
        )

    def close_and_bind_rollback_public_gate(self, target: Path) -> None:
        """Close the recovery fixture's real rollback transaction for E."""

        state_path = self.shared / STATE_NAME
        state = json.loads(state_path.read_text(encoding="ascii"))
        self.assertEqual(state.get("operation"), "rollback")
        self.assertEqual(state.get("public_gate_target_release"), str(target))
        receipt_path = self.shared / ".release-public-gate.json"
        gate_tool = self.tools_dir / "platform_nginx_public_gate.py"
        self.run_script(
            gate_tool,
            "close",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            state["current_before"],
            "--expected-previous",
            state["previous_before"],
            "--candidate-release",
            str(target),
            "--candidate-source-sha",
            state["public_gate_target_source_sha"],
            "--candidate-artifact-sha256",
            state["public_gate_target_artifact_sha256"],
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(receipt_path),
            "--drain-timeout-seconds",
            "120",
        )
        self.run_transaction(
            "bind-public-gate-close", "--gate-receipt", str(receipt_path)
        )
        self.run_script(
            gate_tool,
            "verify-closed",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            state["current_before"],
            "--expected-previous",
            state["previous_before"],
            "--candidate-release",
            str(target),
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(receipt_path),
            "--drain-timeout-seconds",
            "120",
        )

    def stage_candidate_host_proof(self, candidate: Path) -> None:
        """Record stage and isolated host proof while the gate is still closed."""

        gate_tool = self.tools_dir / "platform_nginx_public_gate.py"
        state_path = self.shared / STATE_NAME
        state = json.loads(state_path.read_text(encoding="ascii"))
        gate_path = self.shared / ".release-public-gate.json"
        stage_path = self.shared / ".release-public-gate-stage.json"
        proof_path = self.shared / ".candidate-host-gate.json"
        expected_current = state.get("current_before") or "none"
        expected_previous = state.get("previous_before") or "none"
        self.run_script(
            gate_tool,
            "stage-candidate-public",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            expected_current,
            "--expected-previous",
            expected_previous,
            "--candidate-release",
            str(candidate),
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(gate_path),
            "--drain-timeout-seconds",
            "120",
        )
        self.run_transaction(
            "record-candidate-public-stage",
            "--stage-receipt",
            str(stage_path),
            "--gate-receipt",
            str(gate_path),
        )
        self.run_script(
            self.shared / "venv" / "bin" / "python",
            str(self.tools_dir / "platform_candidate_host_smoke.py"),
            "--app-dir",
            str(self.app_dir),
            "--candidate-release",
            str(candidate),
            "--transaction-state",
            str(state_path),
            "--gate-receipt",
            str(gate_path),
            "--stage-receipt",
            str(stage_path),
            "--output",
            str(proof_path),
        )
        self.run_transaction(
            "record-candidate-host-pass",
            "--proof",
            str(proof_path),
            "--stage-receipt",
            str(stage_path),
            "--gate-receipt",
            str(gate_path),
        )

    def open_candidate_host_gate(self, candidate: Path) -> None:
        """Open the gate using the bound private proof and real fixture command."""

        gate_tool = self.tools_dir / "platform_nginx_public_gate.py"
        state_path = self.shared / STATE_NAME
        state = json.loads(state_path.read_text(encoding="ascii"))
        gate_path = self.shared / ".release-public-gate.json"
        proof_path = self.shared / ".candidate-host-gate.json"
        expected_current = state.get("current_before") or "none"
        expected_previous = state.get("previous_before") or "none"
        self.run_script(
            gate_tool,
            "open",
            "--app-dir",
            str(self.app_dir),
            "--expected-current",
            expected_current,
            "--expected-previous",
            expected_previous,
            "--candidate-release",
            str(candidate),
            "--transaction-state",
            str(state_path),
            "--receipt",
            str(gate_path),
            "--candidate-pass-receipt",
            str(proof_path),
            "--drain-timeout-seconds",
            "120",
        )

    def stage_and_open_candidate_host_gate(self, candidate: Path) -> None:
        """Stage, record and open the isolated host proof at nginx-pending."""

        self.stage_candidate_host_proof(candidate)
        self.open_candidate_host_gate(candidate)

    def install_isolated_candidate_host_smoke(
        self,
        *,
        venv_root: Path | None = None,
        preserve_runtime_installer: bool = False,
    ) -> None:
        """Write an isolated host proof without probing the host."""

        runtime = self.tools_dir / "platform_live_qa_runtime_install.py"
        if not preserve_runtime_installer:
            runtime.write_text("raise SystemExit(0)\n", encoding="ascii")
            runtime.chmod(0o444)
        else:
            runtime_metadata = runtime.lstat()
            self.assertTrue(stat.S_ISREG(runtime_metadata.st_mode))
            self.assertFalse(runtime.is_symlink())
        smoke = self.tools_dir / "platform_candidate_host_smoke.py"
        smoke_source = """import hashlib, json, sys
from pathlib import Path

options = dict(zip(sys.argv[1::2], sys.argv[2::2]))
app = Path(options['--app-dir']).resolve()
shared = app / 'shared'
state_path = Path(options['--transaction-state']).resolve()
gate_path = Path(options['--gate-receipt']).resolve()
stage_path = Path(options['--stage-receipt']).resolve()
output = Path(options['--output']).resolve()
if (state_path != shared / '.release-operation.json'
        or gate_path != shared / '.release-public-gate.json'
        or stage_path != shared / '.release-public-gate-stage.json'
        or output != shared / '.candidate-host-gate.json'):
    raise SystemExit('host-smoke fixture path escaped isolated app root')
state = json.loads(state_path.read_bytes())
if state.get('operation') == 'install':
    target_release = state.get('candidate_release')
    target_source = state.get('candidate_source_sha')
    target_artifact = state.get('candidate_artifact_sha256')
    target_ci = state.get('candidate_ci_receipt_sha256')
elif state.get('operation') == 'rollback':
    target_release = state.get('public_gate_target_release')
    target_source = state.get('public_gate_target_source_sha')
    target_artifact = state.get('public_gate_target_artifact_sha256')
    target_ci = state.get('public_gate_target_ci_receipt_sha256')
else:
    raise SystemExit('unsupported transaction operation')
gate_raw = gate_path.read_bytes()
stage_raw = stage_path.read_bytes()
gate = json.loads(gate_raw)
stage = json.loads(stage_raw)
digest_fields = (
    'candidate_vhost_sha256', 'candidate_source_vhost_sha256',
    'candidate_renderer_sha256', 'candidate_nginx_dependencies_sha256',
    'candidate_static_sha256', 'public_listener_inventory_sha256',
    'candidate_unit_config_sha256',
)
checks = (
    'api_health_live', 'api_health_ready', 'api_root_json', 'web_root_bounded',
    'canonical_host_sni', 'candidate_static_digest', 'candidate_nginx_config_valid',
    'final_service_config', 'profiler_unset', 'maintenance_all_routes_closed',
    'public_candidate_unreachable', 'read_only_probe_set',
    'candidate_preopen_deploy_smoke', 'candidate_readiness_access_policy',
)
if (gate.get('state') != 'closed'
        or gate.get('operation') != state.get('operation')
        or gate.get('candidate_release') != target_release
        or gate.get('candidate_source_sha') != target_source
        or gate.get('candidate_artifact_sha256') != target_artifact
        or gate.get('candidate_ci_receipt_sha256') != target_ci
        or options.get('--candidate-release') != target_release
        or stage.get('kind') != 'platform-public-gate-stage'
        or stage.get('operation_id') != gate.get('operation_id')
        or stage.get('closed_receipt_sha256') != hashlib.sha256(gate_raw).hexdigest()
        or stage.get('candidate_release') != target_release
        or stage.get('candidate_source_sha') != target_source
        or stage.get('candidate_artifact_sha256') != target_artifact
        or stage.get('candidate_ci_receipt_sha256') != target_ci
        or any(not isinstance(stage.get(field), str) or len(stage[field]) != 64 for field in digest_fields)
        or stage.get('candidate_unit_config_policy') != 'stable-config-v1'):
    raise SystemExit('candidate host proof inputs are not bound')
preopen_check_ids = (
    'release_current', 'release_previous', 'shared_env', 'release_metadata',
    'release_standalone_server', 'release_standalone_static',
    'release_standalone_cache_sandbox', 'service:deadlock-api',
    'service:deadlock-worker', 'service:deadlock-web', 'service:nginx',
    'env:PLATFORM_DATABASE_URL', 'env:PLATFORM_WEB_ORIGIN',
    'env:PLATFORM_REDIS_URL', 'env:PLATFORM_CELERY_BROKER_URL',
    'env:PLATFORM_CELERY_RESULT_BACKEND', 'database_select_1',
    'direct_api_live', 'direct_api_ready', 'direct_web_root', 'direct_web_css',
    'direct_web_api_ready', 'edge_api_ready', 'edge_web_root',
    'edge_web_auth_login', 'edge_web_auth_register', 'edge_web_css',
    'edge_security_auth', 'edge_security_asset_cache_busted',
    'edge_security_apple_icon_cache_busted', 'edge_security_404',
    'edge_csp_nonce_rotation', 'edge_csp_report_endpoint',
)
preopen_checks = {name: True for name in preopen_check_ids}
# This no-host-probe fixture models the command's JSON envelope and ordered
# check names. The fake gate checks binding and schema; real certificate and
# rendered-policy digests are revalidated by the production gate implementation.
fixture_smoke_payload = {
    'ok': True,
    'results': [
        {'name': name, 'ok': True, 'detail': {}}
        for name in preopen_check_ids
    ],
}
fixture_smoke_stdout = (
    json.dumps(fixture_smoke_payload, ensure_ascii=True, indent=2) + '\\n'
).encode('utf-8')
preopen = {
    'schema_version': 1,
    'kind': 'platform-candidate-preopen-deploy-smoke',
    'status': 'passed',
    'operation_id': gate['operation_id'],
    'candidate_release': target_release,
    'candidate_source_sha': target_source,
    'candidate_artifact_sha256': target_artifact,
    'candidate_ci_receipt_sha256': target_ci,
    'expected_csp_mode': 'enforce',
    'check_set_version': 1,
    'check_ids': list(preopen_check_ids),
    'checks': preopen_checks,
    'result_sha256': hashlib.sha256(fixture_smoke_stdout).hexdigest(),
    'private_edge': {
        'scheme': 'https',
        'host': 'old-sparky.com',
        'connect_address': '127.0.0.1',
        'port': 8443,
        'tls_server_name': 'old-sparky.com',
        'certificate_sha256': hashlib.sha256(b'fixture certificate DER').hexdigest(),
        'readiness_policy_sha256': hashlib.sha256(
            b'fixture rendered candidate readiness policy'
        ).hexdigest(),
    },
}
preopen_raw = (
    json.dumps(preopen, sort_keys=True, separators=(',', ':')) + '\\n'
).encode('utf-8')
proof = {
    'schema_version': 3,
    'kind': 'platform-candidate-host-gate',
    'status': 'passed',
    'operation_id': gate['operation_id'],
    'gate_receipt_sha256': hashlib.sha256(gate_raw).hexdigest(),
    'candidate_release': target_release,
    'candidate_source_sha': target_source,
    'candidate_artifact_sha256': target_artifact,
    'candidate_ci_receipt_sha256': target_ci,
    'current_before': state['current_before'],
    'previous_before': state['previous_before'],
    'checks': {name: True for name in checks},
    'preopen_deploy_smoke': preopen,
    'preopen_deploy_smoke_sha256': hashlib.sha256(preopen_raw).hexdigest(),
    'public_gate_stage_receipt_sha256': hashlib.sha256(stage_raw).hexdigest(),
    'baseline_compatibility_receipt_sha256': state['baseline_compatibility_receipt_sha256'],
    'baseline_ci_receipt_sha256': state['baseline_ci_receipt_sha256'],
    **{field: stage[field] for field in digest_fields},
    'candidate_unit_config_policy': stage['candidate_unit_config_policy'],
}
raw = (json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\\n').encode('ascii')
output.write_bytes(raw)
output.chmod(0o600)
"""
        # Compile the exact generated source without executing this fixture.
        compile(smoke_source, str(smoke), "exec")
        smoke.write_text(smoke_source, encoding="ascii")
        smoke.chmod(0o444)
        python = (
            self.shared / "venv" if venv_root is None else venv_root
        ) / "bin" / "python"
        launcher = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"${1:-}\" == \"-I\" && \"${2:-}\" == *platform_live_qa_runtime_install.py ]]; then\n"
            "  exec /usr/bin/python3 \"$@\"\n"
            "fi\n"
        )
        if venv_root is not None:
            launcher += (
                "if [[ \"${1:-}\" == \"-I\" && \"${2:-}\" == *runtime-reconcile-observer.py \\\n"
                "    && \"${3:-}\" == *platform_live_qa_runtime_install.py ]]; then\n"
                "  exec /usr/bin/python3.12 \"$@\"\n"
                "fi\n"
                "if [[ \"${1:-}\" == *platform_install_nginx.py ]]; then\n"
                "  exec /usr/bin/python3 \"$@\"\n"
                "fi\n"
            )
        launcher += (
            "if [[ \"${1:-}\" == *platform_candidate_host_smoke.py ]]; then\n"
            f"  exec /usr/bin/python3 \"{smoke}\" \"${{@:2}}\"\n"
            "fi\n"
            "if [[ \"${1:-}\" == *platform_deploy_smoke.py && -n \"${PLATFORM_TEST_EDGE_MONITOR_STATE:-}\" ]]; then\n"
            "  printf '%s\\n' called > \"$PLATFORM_TEST_EDGE_MONITOR_STATE\"\n"
            "fi\n"
            "exit 0\n"
        )
        python_parent = python.parent.resolve()
        if not python_parent.is_relative_to(self.root.resolve()):
            raise AssertionError("candidate smoke launcher escaped the test root")
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=python_parent,
            prefix=".python-candidate-host-smoke-",
            delete=False,
        ) as staged_launcher:
            staged_launcher.write(launcher)
            staged_path = Path(staged_launcher.name)
        try:
            staged_path.chmod(0o755)
            # Atomic replacement changes only the fixture directory entry; it
            # never follows a pre-existing launcher symlink to its target.
            os.replace(staged_path, python)
        finally:
            staged_path.unlink(missing_ok=True)

    def advance_install_state(self, candidate: Path, current: Path, *, phase: str) -> None:
        phases = (
            "venv-transitioned",
            "staged",
            "migration-pending",
            "migration-applied",
            "activation-pending",
            "services-restarted",
            "nginx-applied",
            "smoke-passed",
            "activation-committed",
        )
        current_phase = self.state_phase()
        if current_phase in phases:
            phases = phases[phases.index(current_phase) + 1 :]
        for next_phase in phases:
            self.run_transaction("phase", "--expected", self.state_phase(), "--phase", next_phase)
            if next_phase == phase:
                break

    def create_transaction(
        self,
        candidate: Path,
        current: Path,
        previous: Path,
        *,
        service_state_required: bool = False,
    ) -> None:
        self.run_transaction(
            "create",
            "--operation",
            "install",
            "--app-dir",
            str(self.app_dir),
            "--current-before",
            str(current),
            "--previous-before",
            str(previous),
            "--candidate-release",
            str(candidate),
            "--shared-venv",
            str(self.shared / "venv"),
            "--peer",
            str(self.shared / f".venv-install-{candidate.name}.0000"),
            "--snapshot",
            str(candidate / ".rollback" / "shared-venv-before-install"),
            "--transition",
            "none",
        )

    def prepare_rollback_venv(self, current: Path) -> None:
        self.add_fake_venv(self.shared / "venv", marker="new")
        self.write_fake_python(self.shared / "venv" / "bin" / "python")
        rollback = current / ".rollback"
        rollback.mkdir()
        snapshot = rollback / "shared-venv-before-install"
        shutil.copytree(self.shared / "venv", snapshot)
        self.prepare_wrapper_cache_purge(current)
        (rollback / "previous-release").write_text(f"{self.releases / 'previous'}\n")
        (rollback / "previous-release").chmod(0o600)
        (rollback / "venv-transition").write_text("snapshot\n")
        (rollback / "venv-transition").chmod(0o600)

    def add_runtime_stubs(self, release: Path) -> None:
        tools = release / "tools"
        tools.mkdir(exist_ok=True)
        self.add_release_systemd_payload(release)
        units = tools / "platform_install_systemd_units.sh"
        units.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "printf '%s\\n' \"$PLATFORM_TEST_UNITS_LABEL\" > \"$PLATFORM_TEST_UNITS_STATE\"\n"
        )
        units.chmod(0o755)
        nginx = tools / "platform_install_nginx.py"
        nginx.write_text(
            "import os\n"
            "import sys\n"
            "from pathlib import Path\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--apply':\n"
            "    Path(os.environ['PLATFORM_TEST_NGINX_STATE']).write_text(\n"
            "        os.environ['PLATFORM_TEST_NGINX_LABEL'] + '\\n', encoding='ascii'\n"
            "    )\n",
            encoding="ascii",
        )
        nginx.chmod(0o755)
        smoke = tools / "platform_deploy_smoke.py"
        smoke.write_text("pass\n", encoding="ascii")
        smoke.chmod(0o755)
        runtime_installer = tools / "platform_live_qa_runtime_install.py"
        runtime_installer.write_text("#!/usr/bin/env python3\nraise SystemExit(0)\n")
        runtime_installer.chmod(0o755)
        for name in (
            "platform_install_logging.sh",
            "platform_prepare_service_user.sh",
            "platform_render_service_envs.py",
            "platform_deploy_smoke_impl.py",
            "platform_safe_env_exec.py",
            "platform_release_restore_runtime.sh",
            "platform_release_systemd_state.py",
            "platform_release_transaction.py",
            "platform_release_lock.sh",
        ):
            helper = tools / name
            helper.write_text("#!/usr/bin/env bash\nexit 0\n" if name.endswith(".sh") else "# test stub\n")
            helper.chmod(0o755)

    def install_live_qa_reconcile_fixture(
        self, _release: Path, mode_path: Path, log_path: Path
    ) -> None:
        # Deploy invokes the immutable C helper through /usr/bin/python3.
        # Replace only that copied test tool for this timeout contract and
        # retain its production non-executable source mode.
        runtime_installer = self.tools_dir / "platform_live_qa_runtime_install.py"
        runtime_installer.write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            f"mode_path = Path({str(mode_path)!r})\n"
            f"log_path = Path({str(log_path)!r})\n"
            f"payload_path = Path({str(log_path.with_suffix('.payload'))!r})\n"
            "if len(sys.argv) > 1 and sys.argv[1] == 'reconcile':\n"
            "    with log_path.open('a', encoding='ascii') as stream:\n"
            "        stream.write('reconcile\\n')\n"
            "    payload_path.write_text('published\\n', encoding='ascii')\n"
            "    if mode_path.read_text(encoding='ascii').strip() == 'hang':\n"
            "        time.sleep(60)\n"
            "    if mode_path.read_text(encoding='ascii').strip() == 'slow':\n"
            "        time.sleep(8)\n",
            encoding="utf-8",
        )
        runtime_installer.chmod(0o444)
        python = self.shared / "venv/bin/python"
        python.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"${1:-}\" == \"-I\" && \"${2:-}\" == *platform_live_qa_runtime_install.py ]]; then\n"
            "  exec /usr/bin/python3 \"$@\"\n"
            "fi\n"
            "if [[ \"${1:-}\" == *platform_candidate_host_smoke.py ]]; then\n"
            f"  exec /usr/bin/python3 \"{self.tools_dir / 'platform_candidate_host_smoke.py'}\" \"${{@:2}}\"\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        python.chmod(0o755)

    def install_isolated_c_systemd_installer(
        self,
        release: Path,
        systemctl: Path,
        *,
        failure_mode_path: Path | None = None,
    ) -> None:
        """Keep deploy's trusted-C installer call inside the test fixture."""

        source_dir = release / "deploy/systemd"
        source_dir.mkdir(parents=True, exist_ok=True)
        installer = self.tools_dir / "platform_install_systemd_units.sh"
        log_path = self.root / "isolated-c-systemd-installer.log"
        failure_guard = ""
        if failure_mode_path is not None:
            failure_guard = (
                f"  if [[ \"$(cat {str(failure_mode_path)!r})\" == service-enable ]]; then exit 41; fi\n"
            )
        timer_failure_guard = ""
        if failure_mode_path is not None:
            timer_failure_guard = (
                f"  if [[ \"$(cat {str(failure_mode_path)!r})\" == timer-enable ]]; then exit 42; fi\n"
            )
        installer_script = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"[[ \"${{PLATFORM_APP_DIR:-}}\" == {str(self.app_dir)!r} ]] || exit 91\n"
            f"[[ \"${{PLATFORM_SYSTEMD_SOURCE_DIR:-}}\" == {str(source_dir)!r} ]] || exit 92\n"
            f"printf '%s enable=%s source=%s\\n' invoke \"${{PLATFORM_ENABLE_SYSTEMD_UNITS:-0}}\" \"$PLATFORM_SYSTEMD_SOURCE_DIR\" >> {str(log_path)!r}\n"
            "if [[ \"${PLATFORM_ENABLE_SYSTEMD_UNITS:-0}\" == 1 ]]; then\n"
            f"  {str(systemctl)!r} enable deadlock-api.service deadlock-worker.service deadlock-web.service\n"
            + failure_guard
            + f"  {str(systemctl)!r} enable deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n"
            + timer_failure_guard
            + f"  {str(systemctl)!r} start deadlock-maintenance.timer deadlock-logrotate.timer deadlock-cloudflare-ips.timer deadlock-health-monitor.timer\n"
            + "fi\n"
        )
        installer.write_text(installer_script, encoding="utf-8")
        installer.chmod(0o755)

    def write_hanging_curl(self, mode_path: Path, log_path: Path) -> Path:
        curl = self.root / f"curl-{mode_path.stem}"
        curl.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            f"printf '%s\\n' \"$*\" >> {str(log_path)!r}\n"
            f"if [[ \"$(cat {str(mode_path)!r})\" == hang ]]; then sleep 60; fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        return curl

    def add_release(self, name: str) -> Path:
        release = self.releases / name
        release.mkdir(mode=0o755)
        release.chmod(0o755)
        (release / "RELEASE.json").write_text(
            json.dumps({"source_git_commit": hashlib.sha1(name.encode("utf-8")).hexdigest()})
            + "\n",
            encoding="ascii",
        )
        (release / "RELEASE.json").chmod(0o444)
        return release

    def add_fake_venv(self, venv: Path, *, marker: str) -> None:
        (venv / "bin").mkdir(parents=True)
        python = venv / "bin" / "python"
        python.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' {marker!r}\n")
        python.chmod(0o755)
        (venv / "deps-version").write_text(f"{marker}\n")

    def write_fake_python(self, path: Path) -> None:
        path.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"${1:-}\" == *platform_install_nginx.py ]]; then\n"
            "  shift\n"
            "  for argument in \"$@\"; do\n"
            "    if [[ \"$argument\" == --apply ]]; then\n"
            "      printf '%s\\n' \"$PLATFORM_TEST_NGINX_LABEL\" > \"$PLATFORM_TEST_NGINX_STATE\"\n"
            "      break\n"
            "    fi\n"
            "  done\n"
            "fi\n"
        )
        path.chmod(0o755)

    def switch_pointer(self, name: str, target: Path) -> None:
        pointer = self.app_dir / name
        pointer.unlink(missing_ok=True)
        pointer.symlink_to(target)

    def state_phase(self) -> str:
        import json

        return json.loads((self.shared / STATE_NAME).read_text())["phase"]

    def run_transaction(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        normalized = list(args)
        if normalized and normalized[0] in {"record-services", "prepare-quiesce"}:
            if "--service-enabled" not in normalized:
                for unit in ("deadlock-api", "deadlock-worker", "deadlock-web"):
                    normalized.extend(("--service-enabled", f"{unit}=enabled"))
                normalized.extend(("--timer-enabled-before", "disabled"))
        return self.run_script(
            TRANSACTION_TOOL,
            *normalized,
            "--state",
            str(self.shared / STATE_NAME),
            check=check,
        )

    def copy_script_with_replacement(
        self,
        source: Path,
        name: str,
        needle: str,
        replacement: str,
        *,
        systemctl: Path,
    ) -> Path:
        script = self.script_with_physical_tools(source)
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        script = self.replace_unique_fault_needle(script, needle, replacement)
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def copy_abort_script(self, name: str) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "active",
                "deadlock-worker": "active",
                "deadlock-web": "active",
                "deadlock-cloudflare-ips.timer": "active",
                "deadlock-cloudflare-ips.service": "inactive",
            }
        )
        runtime_restore = self.root / "test-runtime-restore.sh"
        runtime_restore.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "APP_DIR=\"\"\n"
            "RELEASE=\"\"\n"
            "while [[ $# -gt 0 ]]; do\n"
            "  case \"$1\" in\n"
            "    --app-dir) APP_DIR=\"$2\"; shift 2 ;;\n"
            "    --release) RELEASE=\"$2\"; shift 2 ;;\n"
            "    *) shift ;;\n"
            "  esac\n"
            "done\n"
            "PLATFORM_APP_DIR=\"$APP_DIR\" \"$RELEASE/tools/platform_install_systemd_units.sh\"\n"
            "\"$APP_DIR/shared/venv/bin/python\" \"$RELEASE/tools/platform_install_nginx.py\" --apply\n"
        )
        runtime_restore.chmod(0o755)
        script = script.replace(
            'RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"',
            f'RUNTIME_RESTORE_TOOL="{runtime_restore}"',
            1,
        )
        script = script.replace(
            'PLATFORM_APP_DIR="$APP_DIR" "$APP_DIR/current/tools/platform_install_systemd_units.sh"',
            "/usr/bin/true",
        )
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def copy_abort_script_with_systemctl(self, systemctl: Path) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        runtime_restore = self.write_test_runtime_restore()
        script = script.replace(
            'RUNTIME_RESTORE_TOOL="$TOOLS_DIR/platform_release_restore_runtime.sh"',
            f'RUNTIME_RESTORE_TOOL="{runtime_restore}"',
            1,
        )
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        target = self.root / "abort-with-stateful-systemctl.sh"
        target.write_text(script)
        target.chmod(0o755)
        return target

    def copy_deploy_migration_script(self, systemctl: Path) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        preflight_tool = '"$TOOLS_DIR/platform_release_preflight.sh"'
        self.assertIn(preflight_tool, script)
        # Keep the deploy wrapper's topology selection and dynamic
        # --require-previous/--allow-no-previous/--allow-initial-install
        # flags under test; only bypass the host-dependent preflight body.
        script = script.replace(preflight_tool, "/usr/bin/true", 1)
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        target = self.root / "deploy-migration-failure.sh"
        target.write_text(script)
        target.chmod(0o755)
        return target

    def install_isolated_migration_liveqa_preflight(
        self, candidate: Path, current: Path, previous: Path, calls_path: Path
    ) -> None:
        """Isolate the trusted runtime boundary while retaining strict bindings.

        This test targets migration-failure recovery. The full source/provider
        validation belongs to the dedicated live-QA runtime tests; this C-side
        fixture accepts only the exact candidate identity and argv, then
        records both preflight calls and the legacy-provider reconcile call.
        """

        candidate_metadata = json.loads(
            (candidate / "RELEASE.json").read_text(encoding="ascii")
        )
        candidate_slug = candidate_metadata["release_slug"]
        candidate_sha = candidate_metadata["source_git_commit"]
        candidate_fixture = candidate / ".platform-test-liveqa-preflight.json"
        candidate_fixture.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "kind": "platform-migration-liveqa-fixture",
                    "release_slug": candidate_slug,
                    "source_sha": candidate_sha,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n",
            encoding="ascii",
        )
        candidate_fixture.chmod(0o444)
        calls_path.touch(mode=0o600, exist_ok=False)
        runtime_installer = self.tools_dir / "platform_live_qa_runtime_install.py"
        runtime_installer.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"app = Path({str(self.app_dir)!r})\n"
            f"candidate = Path({str(candidate)!r})\n"
            f"current = Path({str(current)!r})\n"
            f"previous = Path({str(previous)!r})\n"
            f"calls = Path({str(calls_path)!r})\n"
            f"expected_slug = {candidate_slug!r}\n"
            f"expected_source = {candidate_sha!r}\n"
            f"fixture_path = Path({str(candidate_fixture)!r})\n"
            "args = sys.argv[1:]\n"
            "if (app != app.resolve() or candidate != candidate.resolve()\n"
            "        or candidate.parent != app / 'releases' or candidate.is_symlink()):\n"
            "    raise SystemExit(91)\n"
            "metadata = json.loads((candidate / 'RELEASE.json').read_bytes())\n"
            "fixture = json.loads(fixture_path.read_bytes())\n"
            "if (metadata.get('release_slug') != expected_slug\n"
            "        or metadata.get('source_git_commit') != expected_source\n"
            "        or fixture != {\n"
            "            'schema_version': 1,\n"
            "            'kind': 'platform-migration-liveqa-fixture',\n"
            "            'release_slug': expected_slug,\n"
            "            'source_sha': expected_source,\n"
            "        }):\n"
            "    raise SystemExit(92)\n"
            "if args == ['preflight', '--app-dir', str(app), '--release', str(candidate)]:\n"
            "    record = {'command': 'preflight', 'argv': args,\n"
            "              'release_slug': expected_slug, 'source_sha': expected_source}\n"
            "elif args == ['reconcile', '--app-dir', str(app),\n"
            "              '--rollback-transaction', str(app / 'shared/.release-operation.json'),\n"
            "              '--transaction-source-release', str(candidate)]:\n"
            "    state_path = app / 'shared/.release-operation.json'\n"
            "    state = json.loads(state_path.read_bytes())\n"
            "    current_metadata = json.loads((current / 'RELEASE.json').read_bytes())\n"
            "    if (state.get('operation') != 'install'\n"
            "            or state.get('phase') != 'migration-failed'\n"
            "            or state.get('candidate_release') != str(candidate)\n"
            "            or state.get('candidate_source_sha') != expected_source\n"
            "            or state.get('current_before') != str(current)\n"
            "            or state.get('previous_before') != str(previous)\n"
            "            or (app / 'previous').resolve(strict=True) != previous\n"
            "            or current_metadata.get('source_git_commit')\n"
            "                != '6343099bb7686671bdef49d0c4ecd10f21ef19d2'):\n"
            "        raise SystemExit(93)\n"
            "    record = {'command': 'reconcile', 'argv': args,\n"
            "              'release_slug': expected_slug, 'source_sha': expected_source,\n"
            "              'transaction_phase': state['phase']}\n"
            "else:\n"
            "    raise SystemExit(94)\n"
            "with calls.open('a', encoding='ascii') as stream:\n"
            "    stream.write(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\\n')\n",
            encoding="ascii",
        )
        runtime_installer.chmod(0o444)

    def install_isolated_migration_failure_c_tool(
        self,
        candidate: Path,
        current: Path,
        previous: Path,
        candidate_source_sha: str,
        calls_path: Path,
        candidate_marker_path: Path,
    ) -> None:
        """Inject Alembic failure at the trusted C controller entrypoint."""

        calls_path.touch(mode=0o600, exist_ok=False)
        candidate_migration = candidate / "tools/platform_run_alembic.sh"
        candidate_migration.parent.mkdir(parents=True, exist_ok=True)
        candidate_migration.write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            f"printf reached > {str(candidate_marker_path)!r}\n"
            "exit 91\n",
            encoding="ascii",
        )
        candidate_migration.chmod(0o755)

        transaction_tool = self.tools_dir / "platform_release_transaction.py"
        migration_tool = self.tools_dir / "platform_run_alembic.sh"
        migration_tool.write_text(
            "#!/usr/bin/python3 -I\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            f"expected_app = Path({str(self.app_dir)!r})\n"
            f"expected_candidate = Path({str(candidate)!r})\n"
            f"expected_current = Path({str(current)!r})\n"
            f"expected_previous = Path({str(previous)!r})\n"
            f"expected_source = {candidate_source_sha!r}\n"
            f"calls = Path({str(calls_path)!r})\n"
            f"transaction_tool = Path({str(transaction_tool)!r})\n"
            "if sys.argv[1:] != ['upgrade', 'head']:\n"
            "    raise SystemExit(91)\n"
            "if (Path(os.environ.get('PLATFORM_APP_DIR', '')) != expected_app\n"
            "        or Path(os.environ.get('PLATFORM_ROOT_DIR', '')) != expected_candidate\n"
            "        or Path(os.environ.get('PLATFORM_SHARED_DIR', '')) != expected_app / 'shared'\n"
            "        or Path(os.environ.get('PLATFORM_ENV_FILE', ''))\n"
            "            != expected_app / 'shared/.env.platform'\n"
            "        or Path(os.environ.get('PLATFORM_PYTHON_BIN', ''))\n"
            "            != expected_app / 'shared/venv/bin/python'):\n"
            "    raise SystemExit(92)\n"
            "state_path = expected_app / 'shared/.release-operation.json'\n"
            "state_raw = subprocess.run(\n"
            "    ['/usr/bin/python3', '-I', str(transaction_tool), 'status',\n"
            "     '--state', str(state_path), '--json'],\n"
            "    check=True, capture_output=True, text=True, timeout=10,\n"
            ").stdout\n"
            "state = json.loads(state_raw)\n"
            "metadata = json.loads((expected_candidate / 'RELEASE.json').read_bytes())\n"
            "if (state.get('operation') != 'install'\n"
            "        or state.get('phase') != 'migration-pending'\n"
            "        or state.get('candidate_release') != str(expected_candidate)\n"
            "        or state.get('candidate_source_sha') != expected_source\n"
            "        or state.get('current_before') != str(expected_current)\n"
            "        or state.get('previous_before') != str(expected_previous)\n"
            "        or metadata.get('release_slug') != expected_candidate.name\n"
            "        or metadata.get('source_git_commit') != expected_source\n"
            "        or (expected_app / 'current').resolve(strict=True) != expected_current\n"
            "        or (expected_app / 'previous').resolve(strict=True) != expected_previous):\n"
            "    raise SystemExit(93)\n"
            "record = {\n"
            "    'argv': sys.argv[1:],\n"
            "    'candidate_release': state['candidate_release'],\n"
            "    'current_before': state['current_before'],\n"
            "    'operation': state['operation'],\n"
            "    'phase': state['phase'],\n"
            "    'previous_before': state['previous_before'],\n"
            "    'source_sha': state['candidate_source_sha'],\n"
            "}\n"
            "with calls.open('a', encoding='ascii') as stream:\n"
            "    stream.write(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\\n')\n"
            "raise SystemExit(42)\n",
            encoding="ascii",
        )
        migration_tool.chmod(0o755)

    def copy_initial_deploy_with_fault(
        self,
        name: str,
        systemctl: Path,
        needle: str,
        replacement: str,
    ) -> Path:
        script = self.script_with_physical_tools(DEPLOY_SCRIPT)
        preflight_tool = '"$TOOLS_DIR/platform_release_preflight.sh"'
        self.assertIn(preflight_tool, script)
        # Preserve the topology-derived flag array while replacing only the
        # host-dependent preflight executable with a no-op.
        script = script.replace(preflight_tool, "/usr/bin/true", 1)
        bootstrap_preflight_tool = (
            'preflight_output="$(/usr/bin/python3 -I -B '
            '"$TOOLS_DIR/platform_live_qa_runtime_install.py"'
        )
        self.assertIn(bootstrap_preflight_tool, script)
        # These tests inject a fault after quiesce and use an intentionally
        # invalid artifact. Keep that boundary test independent of the
        # authenticated bootstrap preflight that runs before quiesce.
        script = script.replace(
            bootstrap_preflight_tool,
            'preflight_output="$(/usr/bin/true',
            1,
        )
        script = self.replace_unique_fault_needle(script, needle, replacement)
        script = self.bind_test_systemctl(script, systemctl)
        script = script.replace("/usr/bin/curl", "/usr/bin/true")
        target = self.root / name
        target.write_text(script)
        target.chmod(0o755)
        return target

    def write_stateful_systemctl(self, states: dict[str, str]) -> Path:
        state_path = self.root / "systemd-state.json"
        state_path.write_text(json.dumps(states, sort_keys=True))
        enabled_path = self.root / "systemd-enabled.json"
        owned_units = (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.service",
            "deadlock-logrotate.timer",
            "deadlock-offsite-backup.service",
            "deadlock-offsite-backup.timer",
            "deadlock-cloudflare-ips.service",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.service",
            "deadlock-health-monitor.timer",
            "deadlock-operator-storage-retention.service",
            "deadlock-operator-storage-retention.timer",
        )
        static_units = {
            "deadlock-maintenance.service",
            "deadlock-logrotate.service",
            "deadlock-offsite-backup.service",
            "deadlock-cloudflare-ips.service",
            "deadlock-health-monitor.service",
            "deadlock-operator-storage-retention.service",
        }
        enabled_path.write_text(
            json.dumps(
                {
                    unit: (
                        "static"
                        if unit in static_units
                        else "disabled"
                        if unit == "deadlock-offsite-backup.timer"
                        else "enabled"
                    )
                    for unit in owned_units
                },
                sort_keys=True,
            )
        )
        health_path = self.root / "health-monitor-systemd.json"
        now_usec = time.monotonic_ns() // 1000
        timer_active = states.get("deadlock-health-monitor.timer", "inactive") == "active"
        health_service = {
            "ActiveState": "inactive",
            "SubState": "dead",
            "Result": "success",
            "ExecMainCode": "1",
            "ExecMainStatus": "0",
            "MainPID": "0",
            "ControlPID": "0",
            "InvocationID": "a" * 32 if timer_active else "",
            "ExecMainStartTimestampMonotonic": str(now_usec - 2_000_000) if timer_active else "0",
            "ExecMainExitTimestampMonotonic": str(now_usec - 1_999_000) if timer_active else "0",
            "ExecStart": (
                "{ path=/opt/oldsparky/platform/shared/venv/bin/python ; "
                "argv[]=/opt/oldsparky/platform/shared/venv/bin/python "
                "/opt/oldsparky/platform/current/tools/platform_health_monitor.py "
                "--disk-min-free-gib 5 --disk-max-used-percent 90 ; "
                "ignore_errors=no ; start_time=[fixture] ; stop_time=[fixture] ; pid=0 ; "
                "code=exited ; status=0 }"
            ),
        }
        health_path.write_text(
            json.dumps(
                {
                    "service": health_service,
                    "timer": {
                        "LastTriggerUSecMonotonic": "0",
                        "NextElapseUSecMonotonic": str(now_usec + 3_600_000_000) + "us",
                    },
                },
                sort_keys=True,
            ),
            encoding="ascii",
        )
        log_path = self.root / "systemctl.log"
        log_path.write_text("")
        path = self.root / "systemctl"
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import hashlib\n"
            "import json\n"
            "import os\n"
            "from pathlib import Path\n"
            "import sys\n"
            "import time\n"
            f"state_path = Path({str(state_path)!r})\n"
            f"enabled_path = Path({str(enabled_path)!r})\n"
            f"health_path = Path({str(health_path)!r})\n"
            f"log_path = Path({str(log_path)!r})\n"
            "state = json.loads(state_path.read_text())\n"
            "enabled = json.loads(enabled_path.read_text())\n"
            "health = json.loads(health_path.read_text())\n"
            "def state_unit(unit):\n"
            "    if unit in state:\n"
            "        return unit\n"
            "    if unit.endswith('.service') and unit[:-8] in state:\n"
            "        return unit[:-8]\n"
            "    service_unit = unit + '.service'\n"
            "    return service_unit if service_unit in state else unit\n"
            "def enabled_unit(unit):\n"
            "    if unit in enabled:\n"
            "        return unit\n"
            "    if unit.endswith('.service') and unit[:-8] in enabled:\n"
            "        return unit[:-8]\n"
            "    service_unit = unit + '.service'\n"
            "    return service_unit if service_unit in enabled else unit\n"
            "argv = sys.argv[1:]\n"
            "action = argv[0] if argv else \"\"\n"
            "units = [value for value in argv[1:] if not value.startswith(\"-\")]\n"
            "if action == 'list-jobs':\n"
            "    print('No jobs running.')\n"
            "    raise SystemExit(0)\n"
            "if action == 'show':\n"
            "    unit = argv[2]\n"
            "    next_elapse = health['timer']['NextElapseUSecMonotonic']\n"
            "    if unit == 'deadlock-health-monitor.service':\n"
            "        properties = dict(health['service'])\n"
            "        properties.update({\n"
            "            'Id':'deadlock-health-monitor.service',\n"
            "            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.service',\n"
            "            'DropInPaths':'', 'NeedDaemonReload':'no', 'LoadState':'loaded',\n"
            "            'UnitFileState':'static', 'Type':'oneshot', 'RemainAfterExit':'no',\n"
            "            'Restart':'no', 'TimeoutStartUSec':'1min 30s',\n"
            "        })\n"
            "    elif unit == 'deadlock-health-monitor.timer':\n"
            "        properties = dict(health['timer'])\n"
            "        properties.update({\n"
            "            'Id':'deadlock-health-monitor.timer',\n"
            "            'FragmentPath':'/etc/systemd/system/deadlock-health-monitor.timer',\n"
            "            'DropInPaths':'', 'NeedDaemonReload':'no',\n"
            "            'Unit':'deadlock-health-monitor.service',\n"
            "            'ActiveState':state.get(state_unit(unit), 'inactive'),\n"
            "            'SubState':'waiting' if state.get(state_unit(unit)) == 'active' else 'dead',\n"
            "            'UnitFileState':enabled.get(enabled_unit(unit), 'disabled'),\n"
            "            'NextElapseUSecMonotonic':next_elapse,\n"
            "            'RandomizedDelayUSec':'30s', 'AccuracyUSec':'15s',\n"
            "            'Persistent':'yes',\n"
            "            'TimersMonotonic':[\n"
            "                '{ OnBootUSec=5min; next_elapse=' + next_elapse + ' }',\n"
            "                '{ OnUnitActiveUSec=5min; next_elapse=' + next_elapse + ' }',\n"
            "            ],\n"
            "        })\n"
            "    else:\n"
            "        raise SystemExit(3)\n"
            "    requested = argv[-1].partition('=')[2].split(',')\n"
            "    for key in requested:\n"
            "        if key not in properties:\n"
            "            raise SystemExit(4)\n"
            "        values = properties[key] if key == 'TimersMonotonic' else [properties[key]]\n"
            "        for value in values:\n"
            "            print(key + '=' + value)\n"
            "    raise SystemExit(0)\n"
            "trace_path = os.getenv(\"PLATFORM_TEST_SYSTEMCTL_TRACE\")\n"
            "if trace_path and action in {\"daemon-reload\", \"disable\", \"enable\", \"reload\", \"restart\", \"start\", \"stop\"}:\n"
            "    try:\n"
            "        parent_cmdline = Path(f\"/proc/{os.getppid()}/cmdline\").read_bytes()[:512].replace(b\"\\0\", b\" \").decode(\"utf-8\", errors=\"replace\")\n"
            "    except OSError:\n"
            "        parent_cmdline = \"unavailable\"\n"
            "    with Path(trace_path).open(\"a\", encoding=\"utf-8\") as stream:\n"
            "        stream.write(json.dumps({\"invocation_id\": os.getenv(\"PLATFORM_TEST_SYSTEMCTL_TRACE_ID\"), \"action\": action, \"units\": units[:16], \"caller\": parent_cmdline[:512]}) + \"\\n\")\n"
            "sleep_seconds = os.getenv(\"PLATFORM_TEST_SYSTEMCTL_SLEEP_SECONDS\")\n"
            "sleep_action = os.getenv(\"PLATFORM_TEST_SYSTEMCTL_SLEEP_ACTION\")\n"
            "if sleep_seconds and (not sleep_action or sleep_action == action):\n"
            "    import time\n"
            "    time.sleep(float(sleep_seconds))\n"
            "if action == \"is-active\":\n"
            "    unit = units[0]\n"
            "    value = state.get(state_unit(unit), \"inactive\")\n"
            "    if \"--quiet\" not in argv:\n"
            "        print(value)\n"
            "    raise SystemExit(0 if value == \"active\" else 3)\n"
            "if action == \"is-enabled\":\n"
            "    unit = units[0]\n"
            "    value = enabled.get(enabled_unit(unit), \"static\")\n"
            "    if \"--quiet\" not in argv:\n"
            "        print(value)\n"
            "    raise SystemExit(0 if value in {\"enabled\", \"static\"} else 1)\n"
            "if action in {\"enable\", \"disable\"}:\n"
            "    value = \"enabled\" if action == \"enable\" else \"disabled\"\n"
            "    for unit in units:\n"
            "        key = enabled_unit(unit)\n"
            "        if enabled.get(key) != \"static\":\n"
            "            enabled[key] = value\n"
            "        with log_path.open(\"a\", encoding=\"utf-8\") as stream:\n"
            "            stream.write(f\"{action} {unit}\\n\")\n"
            "    enabled_path.write_text(json.dumps(enabled, sort_keys=True))\n"
            "    raise SystemExit(0)\n"
            "if action in {\"stop\", \"start\", \"restart\"}:\n"
            "    for unit in units:\n"
                "        with log_path.open(\"a\", encoding=\"utf-8\") as stream:\n"
                "            stream.write(f\"{action} {unit}\\n\")\n"
            "        if action == \"start\" and unit == \"deadlock-operator-storage-retention.timer\" and os.getenv(\"PLATFORM_TEST_FAIL_RETENTION_START\") == \"1\":\n"
            "            raise SystemExit(1)\n"
            "        if action == \"restart\" and unit == \"deadlock-api\" and os.getenv(\"PLATFORM_TEST_SYSTEMCTL_FAIL_RESTART\") == \"1\":\n"
            "            raise SystemExit(1)\n"
            "        key = state_unit(unit)\n"
            "        if key in state:\n"
            "            state[key] = \"inactive\" if action == \"stop\" else \"active\"\n"
            "    state_path.write_text(json.dumps(state, sort_keys=True))\n"
            "    if action == 'start' and 'deadlock-health-monitor.service' in units:\n"
            "        started = time.monotonic_ns() // 1000\n"
            "        health['service'].update({\n"
            "            'ActiveState':'inactive', 'SubState':'dead', 'Result':'success',\n"
            "            'ExecMainCode':'1', 'ExecMainStatus':'0', 'MainPID':'0', 'ControlPID':'0',\n"
            "            'InvocationID':hashlib.sha256(f'{started}:{os.getpid()}'.encode()).hexdigest()[:32],\n"
            "            'ExecMainStartTimestampMonotonic':str(started),\n"
            "            'ExecMainExitTimestampMonotonic':str(started + 1000),\n"
            "        })\n"
            "        health_path.write_text(json.dumps(health, sort_keys=True))\n"
            "    if os.getenv(\"PLATFORM_TEST_SYSTEMCTL_KILL_AFTER\") == f\"{action} {units[0]}\":\n"
            "        os.kill(os.getpid(), 9)\n"
            "    raise SystemExit(0)\n"
            "if action in {\"daemon-reload\", \"reload\"}:\n"
            "    with log_path.open(\"a\", encoding=\"utf-8\") as stream:\n"
            "        stream.write(f\"{action}\\n\")\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit(0)\n"
        )
        path.chmod(0o755)
        return path

    def write_initial_systemctl(self) -> Path:
        """Return a fake manager with the strict clean-install baseline."""

        systemctl = self.write_stateful_systemctl(
            {
                "deadlock-api": "inactive",
                "deadlock-worker": "inactive",
                "deadlock-web": "inactive",
                "deadlock-maintenance.timer": "inactive",
                "deadlock-logrotate.timer": "inactive",
                "deadlock-cloudflare-ips.timer": "inactive",
                "deadlock-health-monitor.timer": "inactive",
                "deadlock-operator-storage-retention.timer": "inactive",
            }
        )
        enabled_path = self.root / "systemd-enabled.json"
        enabled = json.loads(enabled_path.read_text(encoding="utf-8"))
        for unit in (
            "deadlock-api.service",
            "deadlock-worker.service",
            "deadlock-web.service",
            "deadlock-maintenance.timer",
            "deadlock-logrotate.timer",
            "deadlock-cloudflare-ips.timer",
            "deadlock-health-monitor.timer",
            "deadlock-operator-storage-retention.timer",
        ):
            enabled[unit] = "disabled"
        enabled_path.write_text(json.dumps(enabled, sort_keys=True))
        return systemctl

    def script_with_physical_tools(self, source: Path) -> str:
        script = source.read_text()
        needle = 'TOOLS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"'
        self.assertIn(needle, script)
        return script.replace(needle, f'TOOLS_DIR="{self.tools_dir}"', 1)

    def replace_unique_fault_needle(
        self, script: str, needle: str, replacement: str
    ) -> str:
        count = script.count(needle)
        self.assertEqual(
            count,
            1,
            f"fault injection must bind one source boundary; found {count} matches",
        )
        instrumented = script.replace(needle, replacement, 1)
        self.assertEqual(
            instrumented.count(replacement),
            1,
            "fault injection replacement must remain uniquely identifiable",
        )
        return instrumented

    def _read_cache_purge_diagnostic(self) -> dict[str, object]:
        path = getattr(self, "_cache_purge_diagnostic_path", None)
        if not isinstance(path, Path):
            return {"status": "disabled"}
        descriptor: int | None = None
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != 0
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
            ):
                return {"status": "invalid_file"}
            if metadata.st_size > 4096:
                return {"status": "oversized"}
            chunks: list[bytes] = []
            remaining = 4097
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        except OSError:
            return {"status": "unavailable"}
        finally:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass

        if len(raw) > 4096:
            return {"status": "oversized", "events": []}
        if not raw:
            return {"status": "empty", "events": []}
        if not raw.endswith(b"\n"):
            return {"status": "invalid_event", "events": []}
        lines = raw.splitlines()
        if len(lines) > 12:
            return {"status": "oversized", "events": []}

        allowed_functions = {
            "main",
            "purge_legacy_profile_access_cache",
            "_cache_purge_runtime_paths",
            "_cache_purge_runtime",
            "_profile_access_cache_purge_proof_binding",
            "_require_profile_access_cache_purge_proof",
            "_load_record",
            "_optional_safe_private_file",
            "_safe_directory",
            "_write_record",
        }
        child_stages = {
            b"s": "child_started",
            b"i": "child_imported",
            b"c": "child_call_started",
            b"r": "child_call_returned",
            b"v": "child_result_valid",
            b"x": "child_result_invalid",
        }
        interpreter_predicates = (
            "python_entry_type",
            "resolved_target_type",
            "owner",
            "mode",
            "executable",
            "path",
        )
        interpreter_context_enums = {
            "entry_kind": {"symlink", "regular", "other", "unavailable"},
            "fixed_entrypoint_kind": {
                "regular", "symlink", "missing", "other", "unavailable",
            },
            "selected_venv_location": {
                "shared", "peer", "snapshot", "other", "unavailable",
            },
            "selected_identity_role": {
                "shared_before", "peer_before", "other", "unavailable",
            },
            "resolved_path_relation": {
                "fixed_entrypoint", "fixed_canonical_target", "fixture_tree",
                "hosted_toolcache", "other", "unavailable",
            },
        }
        interpreter_context_booleans = (
            "resolved_matches_fixed_canonical",
            "guard_expected_matches_fixed_canonical",
        )
        interpreter_context_keys = set(interpreter_context_enums) | set(
            interpreter_context_booleans
        )
        interpreter_event_keys = {"schema", "kind", "failed"} | interpreter_context_keys
        events: list[dict[str, object]] = []
        for line in lines:
            if line in child_stages:
                events.append({"kind": "child_stage", "stage": child_stages[line]})
                continue
            try:
                event = json.loads(line.decode("ascii"))
            except (UnicodeDecodeError, ValueError):
                return {"status": "invalid_event", "events": []}
            if (
                type(event) is not dict
                or type(event.get("schema")) is not int
                or event.get("schema") != 1
            ):
                return {"status": "invalid_event", "events": []}
            if event.get("kind") == "transaction_error":
                if (
                    set(event) != {"schema", "kind", "frames"}
                    or type(event.get("frames")) is not list
                    or len(event["frames"]) > 8
                ):
                    return {"status": "invalid_event", "events": []}
                frames: list[list[object]] = []
                for frame in event["frames"]:
                    if (
                        type(frame) is not list
                        or len(frame) != 2
                        or type(frame[0]) is not str
                        or frame[0] not in allowed_functions
                        or type(frame[1]) is not int
                        or not 1 <= frame[1] <= 20_000
                    ):
                        return {"status": "invalid_event", "events": []}
                    frames.append([frame[0], frame[1]])
                events.append({"kind": event["kind"], "frames": frames})
            elif event.get("kind") == "interpreter_guard":
                failed = event.get("failed")
                if (
                    set(event) != interpreter_event_keys
                    or type(failed) is not list
                    or not failed
                    or len(failed) > len(interpreter_predicates)
                    or any(type(value) is not str for value in failed)
                    or any(value not in interpreter_predicates for value in failed)
                    or len(set(failed)) != len(failed)
                    or failed
                    != [value for value in interpreter_predicates if value in set(failed)]
                ):
                    return {"status": "invalid_event", "events": []}
                context = {
                    key: event.get(key) for key in interpreter_context_keys
                }
                if any(
                    type(context[key]) is not str
                    or context[key] not in allowed
                    for key, allowed in interpreter_context_enums.items()
                ) or any(
                    context[key] is not None and type(context[key]) is not bool
                    for key in interpreter_context_booleans
                ):
                    return {"status": "invalid_event", "events": []}
                events.append({"kind": event["kind"], "failed": failed, **context})
            else:
                return {"status": "invalid_event", "events": []}
        return {"status": "ok", "events": events}

    def _failure_state_snapshot(
        self,
        script: Path,
        command: list[str],
        returncode: int,
        stdout: str,
        stderr: str,
    ) -> dict[str, object]:
        def tail(path: Path, limit: int = 1200) -> str | None:
            try:
                return path.read_text(encoding="utf-8", errors="replace")[-limit:]
            except OSError:
                return None

        state_path = self.shared / STATE_NAME
        state_bytes: bytes | None = None
        phase: object = None
        try:
            state_bytes = state_path.read_bytes()
            phase = json.loads(state_bytes).get("phase")
        except (OSError, ValueError):
            pass
        pointers: dict[str, str | None] = {}
        for name in ("current", "previous"):
            pointer = self.app_dir / name
            try:
                pointers[name] = os.readlink(pointer) if pointer.is_symlink() else None
            except OSError:
                pointers[name] = None
        fixture_files = {}
        for name in (
            "systemd-state.json",
            "systemd-enabled.json",
            "systemctl.log",
            "isolated-c-systemd-installer.log",
        ):
            value = tail(self.root / name, 1200)
            if value is not None:
                fixture_files[name] = value
        snapshot: dict[str, object] = {
            "returncode": returncode,
            "script": script.name,
            "command": [
                Path(value).name if index == 0 else value
                for index, value in enumerate(command)
            ],
            "stdout_tail": stdout[-1200:],
            "stderr_tail": stderr[-1200:],
            "journal_present": state_bytes is not None,
            "journal_phase": phase,
            "journal_sha256": (
                hashlib.sha256(state_bytes).hexdigest() if state_bytes else None
            ),
            "pointers": pointers,
            "fixture_state": fixture_files,
        }
        runtime_private_failure = self._read_runtime_private_failure()
        if runtime_private_failure is not None:
            snapshot["runtime_private_failure"] = runtime_private_failure
        if isinstance(getattr(self, "_cache_purge_diagnostic_path", None), Path):
            snapshot["cache_purge_diagnostic"] = self._read_cache_purge_diagnostic()
        return snapshot

    def _read_runtime_private_failure(self) -> dict[str, str] | None:
        path = getattr(self, "_runtime_private_diagnostic_path", None)
        if not isinstance(path, Path):
            return None
        descriptor = -1
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.geteuid()
                or metadata.st_nlink != 1
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_size > 256
            ):
                return {"result": "invalid"}
            with os.fdopen(descriptor, "rb") as stream:
                descriptor = -1
                raw = stream.read(257)
            if not raw:
                return None
            if len(raw) > 256:
                return {"result": "invalid"}
            value = json.loads(raw.decode("ascii"))
        except (OSError, UnicodeError, ValueError):
            return {"result": "invalid"}
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        if type(value) is not dict or value.get("result") != "failed":
            return {"result": "invalid"}
        component = value.get("component")
        if component == "preflight":
            if set(value) != {"component", "class", "result"}:
                return {"result": "invalid"}
            failure_class = value.get("class")
            if type(failure_class) is not str or failure_class not in {
                "argument", "privilege", "lock", "layout", "tooling",
                "systemd_state", "transaction_state", "legacy_liveqa_authority",
                "liveqa_runtime", "nginx", "runtime",
            }:
                return {"result": "invalid"}
            return {
                "component": "preflight",
                "class": failure_class,
                "result": "failed",
            }
        if (
            set(value) != {"component", "result"}
            or type(component) is not str
            or component
            not in {
                "systemd_state_validate", "runtime_artifact_proof",
                "runtime_reconcile", "systemd_units", "nginx_apply",
                "nginx_config_test", "nginx_reload", "systemd_restore_enabled",
                "systemd_state_restore", "systemd_restart", "systemd_active_api",
                "systemd_active_worker", "systemd_active_web", "readiness_internal",
                "readiness_public", "smoke_internal", "smoke_external",
            }
        ):
            return {"result": "invalid"}
        return {"component": component, "result": "failed"}

    def bind_test_systemctl(self, script: str, systemctl: Path) -> str:
        script = script.replace("/usr/bin/systemctl", str(systemctl))
        assignment = f'SYSTEMCTL_BIN="{systemctl}"'
        self.assertIn(assignment, script)
        return script.replace(
            assignment,
            assignment + '\nexport PLATFORM_SYSTEMCTL_BIN="$SYSTEMCTL_BIN"',
            1,
        )

    def install_test_lock_helper(
        self,
        destination: Path,
        *,
        retained_lock_path: Path | None = None,
    ) -> None:
        """Install a test-local helper while retaining production validation."""

        helper = (REPO_ROOT / "platform/tools/platform_release_lock.sh").read_text(
            encoding="utf-8"
        )
        helper = helper.replace(
            "/run/lock/oldsparky-platform-release.lock",
            str(self.release_lock_path),
        )
        if retained_lock_path is not None:
            helper = helper.replace(
                "/run/lock/oldsparky-retained-load-matrix.lock",
                str(retained_lock_path),
            )
        destination.write_text(helper, encoding="utf-8")
        destination.chmod(0o755)

    def run_script(
        self,
        script: Path,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = True,
        reset_child_sigterm: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        command_env = os.environ.copy()
        command_env["PLATFORM_ENVIRONMENT"] = "test"
        command_env["PLATFORM_TESTING"] = "1"
        command_env.update(env or {})
        # Recovery helpers include the real C unit installer. Keep its write
        # destination inside this test's temp tree even when a child helper
        # defaults to /etc/systemd/system.
        systemd_destination = self.root / "systemd-destination"
        systemd_destination.mkdir(mode=0o700, exist_ok=True)
        command_env["PLATFORM_SYSTEMD_DIR"] = str(systemd_destination)
        if script.name == RECOVERY_WRAPPER.name:
            # The immutable wrapper intentionally emits a public status only;
            # tests may capture the first private guard from their temp
            # fixtures to distinguish an injected boundary from a prior
            # fail-closed check.
            command_env["PLATFORM_RUNTIME_PRIVATE_CAPTURE"] = "1"
            command_env["PLATFORM_RUNTIME_PRIVATE_ROUTE"] = "recover_pending"
        inherited_sigterm = signal.getsignal(signal.SIGTERM)
        command = [str(script), *args]
        if reset_child_sigterm:
            reset_then_exec = (
                "import os, signal, sys; "
                "signal.signal(signal.SIGTERM, signal.SIG_DFL); "
                "signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM}); "
                "os.execv(sys.argv[1], sys.argv[1:])"
            )
            command = [sys.executable, "-c", reset_then_exec, *command]
        result = subprocess.run(
            command,
            cwd=REPO_ROOT,
            env=command_env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=120,
        )
        if result.returncode != 0:
            self._failure_diagnostics.append(
                self._failure_state_snapshot(
                    script, command, result.returncode, result.stdout, result.stderr
                )
            )
            del self._failure_diagnostics[:-3]
        if signal.getsignal(signal.SIGTERM) != inherited_sigterm:
            raise AssertionError("release test child changed the parent SIGTERM disposition")
        if check and result.returncode != 0:
            self.fail(f"{script} failed: {result.returncode}\n{result.stderr}")
        return result


if __name__ == "__main__":
    unittest.main()
