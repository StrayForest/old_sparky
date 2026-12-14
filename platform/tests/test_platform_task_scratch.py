from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from tools import platform_task_scratch as scratch


class PlatformTaskScratchTests(unittest.TestCase):
    def make_root(self, parent: Path) -> Path:
        root = parent / "task-scratch"
        root.mkdir(mode=0o700)
        return root

    def test_command_output_and_symlink_are_removed_without_isolating_shared_caches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            receipt = parent / "receipt.json"
            code = (
                "import json, os, pathlib, sys; "
                "root=pathlib.Path(os.environ['TASK_OUTPUT_DIR']); "
                "(root/'venv'/'bin').mkdir(parents=True); "
                "(root/'venv'/'bin'/'python').symlink_to(sys.executable); "
                "(root/'build.txt').write_text('built'); "
                "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
                "'root': str(root), 'tmp': os.environ['TMPDIR'], "
                "'xdg': os.environ.get('XDG_CACHE_HOME'), "
                "'playwright': os.environ.get('PLAYWRIGHT_BROWSERS_PATH')}))"
            )
            with mock.patch.dict(
                os.environ,
                {"XDG_CACHE_HOME": "shared-cache-sentinel", "PLAYWRIGHT_BROWSERS_PATH": "shared-browser-sentinel"},
            ):
                status = scratch.run_command([sys.executable, "-c", code, str(receipt)])
            self.assertEqual(status, 0)
            result = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertEqual(result["tmp"], result["root"])
            self.assertEqual(result["xdg"], "shared-cache-sentinel")
            self.assertEqual(result["playwright"], "shared-browser-sentinel")
            self.assertFalse(Path(result["root"]).exists())
            self.assertTrue(Path(sys.executable).is_file())

    def test_cache_isolation_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "receipt.json"
            code = (
                "import json, os, pathlib, sys; root=os.environ['TASK_OUTPUT_DIR']; "
                "pathlib.Path(sys.argv[1]).write_text(json.dumps({"
                "'root': root, 'xdg': os.environ['XDG_CACHE_HOME'], "
                "'npm': os.environ['npm_config_cache'], "
                "'pip': os.environ['PIP_CACHE_DIR'], "
                "'playwright': os.environ['PLAYWRIGHT_BROWSERS_PATH']}))"
            )
            status = scratch.run_command(
                [sys.executable, "-c", code, str(receipt)],
                isolate_caches=True,
                isolate_playwright=True,
            )
            self.assertEqual(status, 0)
            result = json.loads(receipt.read_text(encoding="utf-8"))
            self.assertTrue(all(value.startswith(result["root"] + os.sep) for key, value in result.items() if key != "root"))
            self.assertFalse(Path(result["root"]).exists())

    def test_failed_child_is_cleaned_and_keeps_its_exit_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            receipt = Path(temporary) / "scratch-path"
            code = "import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text(os.environ['TASK_OUTPUT_DIR']); raise SystemExit(7)"
            self.assertEqual(scratch.run_command([sys.executable, "-c", code, str(receipt)]), 7)
            self.assertFalse(Path(receipt.read_text(encoding="utf-8")).exists())

    def test_interrupt_stops_child_and_cleans_task_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            marker = Path(temporary) / "scratch-path"
            child_code = (
                "import os, pathlib, sys, time; "
                "pathlib.Path(sys.argv[1]).write_text(os.environ['TASK_OUTPUT_DIR']); "
                "time.sleep(30)"
            )
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(scratch.__file__).resolve()),
                    "--",
                    sys.executable,
                    "-c",
                    child_code,
                    str(marker),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "child did not start")
            process.terminate()
            self.assertEqual(process.wait(timeout=5), 143)
            self.assertFalse(Path(marker.read_text(encoding="utf-8")).exists())

    def test_dirty_git_clone_is_retained(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.make_root(Path(temporary))
            subprocess.run(["git", "-C", str(root), "init", "--quiet"], check=True)
            changed = root / "untracked.txt"
            changed.write_text("retain", encoding="utf-8")
            identity = scratch._identity(root)
            with self.assertRaisesRegex(scratch.ScratchRefused, "Git metadata"):
                scratch.cleanup_task_root(root, identity)
            self.assertEqual(changed.read_text(encoding="utf-8"), "retain")

    def test_git_clone_is_retained_even_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.make_root(Path(temporary))
            subprocess.run(["git", "-C", str(root), "init", "--quiet"], check=True)
            (root / ".gitignore").write_text(".venv/\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", ".gitignore"], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    "-c",
                    "user.name=Scratch Test",
                    "-c",
                    "user.email=scratch-test@example.invalid",
                    "commit",
                    "--quiet",
                    "-m",
                    "test fixture",
                ],
                check=True,
            )
            link = root / ".venv" / "bin" / "python"
            link.parent.mkdir(parents=True)
            link.symlink_to(sys.executable)
            identity = scratch._identity(root)
            with self.assertRaisesRegex(scratch.ScratchRefused, "Git metadata"):
                scratch.cleanup_task_root(root, identity)
            self.assertTrue(root.exists())
            self.assertTrue(Path(sys.executable).is_file())

    def test_environment_file_is_retained(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = self.make_root(Path(temporary))
            environment_file = root / ".env.local"
            environment_file.write_text("private", encoding="utf-8")
            identity = scratch._identity(root)
            with self.assertRaisesRegex(scratch.ScratchRefused, "environment file"):
                scratch.cleanup_task_root(root, identity)
            self.assertEqual(environment_file.read_text(encoding="utf-8"), "private")

    def test_same_device_bind_mountpoint_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self.make_root(parent)
            mounted = root / "mounted-output"
            mounted.mkdir()
            identity = scratch._identity(root)
            mountinfo = (
                "36 25 0:32 / /proc rw,relatime - proc proc rw\n"
                "99 36 8:1 / /tmp/oldsparky-task-example/mounted-output "
                "rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
            )
            self.assertIn(
                "/tmp/oldsparky-task-example/mounted-output",
                scratch._parse_mountpoints(mountinfo),
            )
            with mock.patch.object(
                scratch,
                "_mountpoints",
                return_value={str(mounted.absolute())},
            ):
                with self.assertRaisesRegex(scratch.ScratchRefused, "mounted path"):
                    scratch.cleanup_task_root(root, identity)
            self.assertTrue(mounted.exists())

    def test_active_consumer_and_replaced_root_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = self.make_root(parent)
            identity = scratch._identity(root)
            with mock.patch.object(scratch, "_process_references", return_value=True):
                with self.assertRaisesRegex(scratch.ScratchRefused, "active consumers"):
                    scratch.cleanup_task_root(root, identity)
            self.assertTrue(root.exists())

            replaced = parent / "replaced"
            root.rename(replaced)
            root.mkdir(mode=0o700)
            with self.assertRaisesRegex(scratch.ScratchRefused, "identity changed"):
                scratch.cleanup_task_root(root, identity)
            self.assertTrue(root.exists())
            self.assertTrue(replaced.exists())

    def test_symlink_to_external_data_is_unlinked_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            external = parent / "retained.txt"
            external.write_text("keep", encoding="utf-8")
            root = self.make_root(parent)
            (root / "external-link").symlink_to(external)
            identity = scratch._identity(root)
            scratch.cleanup_task_root(root, identity)
            self.assertFalse(root.exists())
            self.assertEqual(external.read_text(encoding="utf-8"), "keep")


if __name__ == "__main__":
    unittest.main()
