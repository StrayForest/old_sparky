from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
TOOLS_ROOT = PLATFORM_ROOT / "tools"
sys.path.insert(0, str(TOOLS_ROOT))
SCRIPT_PATH = TOOLS_ROOT / "platform_recover_live_user_qa.py"
SPEC = importlib.util.spec_from_file_location(
    "platform_recover_live_user_qa_tested",
    SCRIPT_PATH,
)
assert SPEC is not None and SPEC.loader is not None
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


class RecoverLiveUserQaTests(unittest.TestCase):
    def test_recovery_importer_disables_bytecode_before_guard_import(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tools = Path(temporary) / "platform" / "tools"
            tools.mkdir(parents=True)
            shutil.copyfile(SCRIPT_PATH, tools / SCRIPT_PATH.name)
            shutil.copyfile(
                TOOLS_ROOT / "platform_live_qa_guard.py",
                tools / "platform_live_qa_guard.py",
            )
            shutil.copyfile(
                TOOLS_ROOT / "platform_live_qa_machine_lock.py",
                tools / "platform_live_qa_machine_lock.py",
            )
            stubs = Path(temporary) / "stubs"
            package = stubs / "python_packages" / "platform_infra"
            package.mkdir(parents=True)
            (stubs / "sqlalchemy.py").write_text(
                "def select(*args, **kwargs): return None\n", encoding="ascii"
            )
            (stubs / "platform_cleanup_live_user_qa.py").write_text(
                "# import-only recovery fixture\n", encoding="ascii"
            )
            (stubs / "python_packages" / "__init__.py").write_text("", encoding="ascii")
            (stubs / "python_packages" / "platform_infra" / "__init__.py").write_text(
                "", encoding="ascii"
            )
            (package / "config.py").write_text(
                "def get_settings(): return None\n"
                "def validate_platform_settings(settings): return None\n",
                encoding="ascii",
            )
            (package / "db.py").write_text(
                "def dispose_engine(): return None\n"
                "def session_factory(): return None\n",
                encoding="ascii",
            )
            (package / "models.py").write_text("class Tournament: pass\n", encoding="ascii")
            env = dict(os.environ)
            env.pop("PYTHONDONTWRITEBYTECODE", None)
            env.pop("PYTHONHOME", None)
            env["PYTHONPATH"] = str(stubs)
            completed = subprocess.run(
                [sys.executable, str(tools / SCRIPT_PATH.name), "--help"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
                timeout=20,
                env=env,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            cache_dir = tools / "__pycache__"
            self.assertFalse(
                list(cache_dir.glob("platform_live_qa_guard.*.pyc")),
                "guard import wrote bytecode into the payload",
            )
            self.assertFalse(
                list(cache_dir.glob("platform_live_qa_machine_lock.*.pyc")),
                "machine-lock import wrote bytecode into the payload",
            )

    def test_platform_import_root_comes_from_installed_helper_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            platform_root = Path(temporary) / "release" / "platform"
            tools = platform_root / "tools"
            tools.mkdir(parents=True)
            helper = tools / "platform_recover_live_user_qa.py"
            helper.write_text("# installed helper\n", encoding="ascii")
            import_root = str(platform_root)
            prior_path = list(sys.path)
            try:
                sys.path[:] = [entry for entry in sys.path if entry != import_root]
                self.assertEqual(
                    recovery._configure_platform_import_root(helper), platform_root
                )
                self.assertEqual(sys.path[0], import_root)
            finally:
                sys.path[:] = prior_path

    def test_main_refuses_nonroot_before_database_access(self) -> None:
        argv = [
            str(SCRIPT_PATH),
            "--marker",
            "liveqa-recovery-unit",
            "--inventory",
            "/root/.oldsparky/liveqa/live-user-qa.Abc123/inventory.json",
            "--confirm",
            "recover-live-user-qa",
        ]
        with (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(os, "geteuid", return_value=1000),
            mock.patch.object(recovery, "asyncio") as asyncio_module,
            mock.patch.object(sys, "stderr", io.StringIO()),
            self.assertRaises(SystemExit) as refused,
        ):
            recovery.main()
        self.assertEqual(refused.exception.code, 2)
        asyncio_module.run.assert_not_called()

    def test_runtime_validation_requires_exact_production_origin(self) -> None:
        settings = mock.Mock(
            platform_environment="production",
            platform_web_origin="https://lookalike.invalid",
        )
        with (
            mock.patch.object(recovery, "get_settings", return_value=settings),
            mock.patch.object(recovery, "validate_platform_settings"),
            self.assertRaisesRegex(recovery.RecoveryError, "canonical production"),
        ):
            recovery._validate_runtime()


if __name__ == "__main__":
    unittest.main()
