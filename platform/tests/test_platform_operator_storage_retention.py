from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tools import platform_operator_storage_retention as retention


class OperatorStorageRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="operator-storage-retention-")
        self.root = Path(self.temporary.name)
        self.owner_uid = os.geteuid()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def configure_roots(self) -> None:
        self.checkout = self.root / "old_sparky"
        self.checkout.mkdir()
        self.git_dir = self.checkout / ".git"
        self.git_dir.mkdir()
        self.npm_root = self.root / ".npm"
        self.npm_root.mkdir()
        self.cache_root = self.root / ".cache"
        self.cache_root.mkdir()
        self.vscode = self.root / ".vscode-server" / "cli" / "servers"
        self.vscode.mkdir(parents=True)
        self.tmp_root = self.root / "tmp"
        self.tmp_root.mkdir()
        for name, value in (
            ("MAIN_CHECKOUT", self.checkout),
            ("GIT_DIR", self.git_dir),
            ("NPM_ROOT", self.npm_root),
            ("CACHE_ROOT", self.cache_root),
            ("VSCODE_SERVERS", self.vscode),
            ("TMP_ROOT", self.tmp_root),
            ("EXPECTED_OWNER_UID", self.owner_uid),
            ("WORKTREE_SCAN_ROOTS", ()),
        ):
            self.enterContext(mock.patch.object(retention, name, value))

    @staticmethod
    def make_tree(path: Path) -> None:
        path.mkdir(parents=True)
        (path / "payload").write_bytes(b"recreatable")

    def make_native_webkit_environment(self, name: str = "oldsparky-native-webkit.Abc123xZ") -> Path:
        self.tmp_root.chmod(0o1777)
        root = self.tmp_root / name
        root.mkdir(mode=0o700)
        web = root / "web"
        web.mkdir(mode=0o700)
        (web / "src").mkdir()
        (web / "src" / "keep.js").write_text("source")
        (web / "tests").mkdir()
        (web / "tests" / "keep.test.js").write_text("results fixture")
        (root / "browsers").mkdir()
        (root / "browsers" / "browser.bin").write_bytes(b"browser")
        (root / "npm-cache").mkdir()
        (root / "npm-cache" / "cache.bin").write_bytes(b"cache")
        (web / "node_modules").mkdir()
        (web / "node_modules" / ".bin").mkdir()
        (web / "node_modules" / ".bin" / "tool").symlink_to("../neighbor")
        (web / "node_modules" / "neighbor").write_text("generated")
        node = root / "bin-node"
        node.write_bytes(b"node")
        node.chmod(0o755)
        (root / "config.json").write_text("source config")
        (root / "report.json").write_text("retained report")
        return root

    def native_webkit_patches(self):
        """Use the fixture's real UID as a stand-in for the dedicated job UID."""
        return (
            mock.patch.object(retention, "TMP_ROOT", self.tmp_root),
            mock.patch.object(retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid),
            mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}),
            mock.patch.object(retention, "_mount_points", return_value=set()),
            mock.patch.object(retention, "process_references", return_value=False),
        )

    def set_native_webkit_old_clock(self) -> datetime:
        future = datetime.now(timezone.utc) + timedelta(days=2)

        class FutureDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return future if tz is not None else future.replace(tzinfo=None)

        self.enterContext(mock.patch.object(retention, "datetime", FutureDateTime))
        return future

    def test_plan_is_limited_to_exact_reproducible_roots_and_age(self) -> None:
        self.configure_roots()
        old = self.git_dir / "codex-performance-20261001"
        recent = self.git_dir / "codex-performance-20261121"
        wrong = self.git_dir / "codex-performance-backup"
        for path in (old, recent, wrong):
            self.make_tree(path)
        self.make_tree(self.npm_root / "_cacache")
        self.make_tree(self.npm_root / "_npx")
        self.make_tree(self.npm_root / "config")
        self.make_tree(self.cache_root / "ms-playwright")
        self.make_tree(self.cache_root / "future-cache")
        self.make_tree(self.cache_root / "oldsparky" / "actionlint-1.7.12")
        stable = self.vscode / ("Stable-" + "a" * 40)
        malformed = self.vscode / "Stable-latest"
        self.make_tree(stable)
        self.make_tree(malformed)
        temp_old = self.tmp_root / "oldsparky-web-hermetic.test-older"
        temp_recent = self.tmp_root / "oldsparky-web-hermetic.test-newer"
        self.make_tree(temp_old)
        self.make_tree(temp_recent)
        old_time = datetime(2026, 10, 1, tzinfo=timezone.utc).timestamp()
        os.utime(temp_old, (old_time, old_time))
        with mock.patch.object(retention, "_worktree_records", return_value=[]), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidates, skipped, worktrees = retention.build_plan(
                datetime(2026, 11, 21, 12, tzinfo=timezone.utc)
            )
        paths = {candidate.path for candidate in candidates}
        self.assertEqual(
            paths,
            {
                old,
                self.npm_root / "_cacache",
                self.npm_root / "_npx",
                self.cache_root / "ms-playwright",
                stable,
                temp_old,
            },
        )
        self.assertNotIn(self.cache_root / "oldsparky", paths)
        self.assertEqual(skipped["unsafe"], 0)
        self.assertEqual(worktrees["registered_extra"], 0)

        os.chmod(self.tmp_root, 0o1777)
        run_id, attempt, source = "49778755729", "1", "610342297037" + "a" * 28
        slug = f"gha-{run_id}-{attempt}-{source[:12]}"
        upload = self.tmp_root / f"old-sparky-platform-artifact-{run_id}-{attempt}"
        upload.mkdir(mode=0o700)
        (upload / retention.UPLOAD_OWNER_MARKER).write_text(
            f"platform_prepare_artifact_dir schema=1 dev={upload.stat().st_dev} ino={upload.stat().st_ino}\n"
        )
        os.chmod(upload / retention.UPLOAD_OWNER_MARKER, 0o600)
        archive_name = f"{slug}.tar.gz"
        archive_bytes = b"isolated fixture"
        digest = hashlib.sha256(archive_bytes).hexdigest()
        archive_path = upload / archive_name
        archive_path.write_bytes(archive_bytes)
        (upload / (archive_name + ".sha256")).write_text(f"{digest}  {archive_name}\n")
        (upload / "RELEASE.provenance.json").write_text(json.dumps({
            "schema": 1, "artifact_file": archive_name,
            "artifact_sha256": digest, "source_git_commit": source,
        }))
        os.chmod(archive_path, 0o644)
        os.chmod(upload / (archive_name + ".sha256"), 0o644)
        os.chmod(upload / "RELEASE.provenance.json", 0o644)
        now = datetime.now(timezone.utc) + timedelta(days=2)
        old_upload = now.timestamp() - 2 * 86400
        for child in upload.iterdir():
            os.utime(child, (old_upload, old_upload))
        os.utime(upload, (old_upload, old_upload))
        real_lstat = os.lstat
        real_path_lstat = Path.lstat

        def fixture_root_owned_metadata(
            path: os.PathLike[str] | str, result: os.stat_result
        ) -> os.stat_result | SimpleNamespace:
            resolved_path = Path(path)
            if resolved_path == Path("/") or resolved_path == self.tmp_root or resolved_path == upload or resolved_path.parent == upload:
                fields = {
                    name: getattr(result, name)
                    for name in (
                        "st_mode", "st_ino", "st_dev", "st_nlink", "st_uid", "st_gid",
                        "st_size", "st_atime", "st_mtime", "st_ctime", "st_atime_ns",
                        "st_mtime_ns", "st_ctime_ns", "st_blocks",
                    )
                }
                fields["st_uid"] = self.owner_uid
                fields["st_gid"] = 0
                return SimpleNamespace(**fields)
            return result

        def fixture_os_lstat(
            path: os.PathLike[str] | str, *args: object, **kwargs: object,
        ) -> os.stat_result | SimpleNamespace:
            return fixture_root_owned_metadata(path, real_lstat(path, *args, **kwargs))

        def fixture_path_lstat(path: Path) -> os.stat_result | SimpleNamespace:
            return fixture_root_owned_metadata(path, real_path_lstat(path))

        with mock.patch.object(retention, "EXPECTED_OWNER_UID", self.owner_uid), \
             mock.patch.object(retention, "_mount_points", return_value=set()), \
             mock.patch.object(retention.os, "lstat", side_effect=fixture_os_lstat), \
             mock.patch.object(Path, "lstat", fixture_path_lstat):
            self.assertTrue(retention._upload_orphan_valid(upload, now))

            marker_path = upload / retention.UPLOAD_OWNER_MARKER
            expected_marker = marker_path.read_text()
            marker_path.write_text(expected_marker.replace(f"ino={upload.stat().st_ino}", "ino=1"))
            os.chmod(marker_path, 0o600)
            os.utime(marker_path, (old_upload, old_upload))
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            marker_path.write_text(expected_marker)
            os.chmod(marker_path, 0o600)
            os.utime(marker_path, (old_upload, old_upload))

            # Planning and apply-time revalidation both refuse a referenced upload.
            with mock.patch.object(retention, "_worktree_records", return_value=[]), \
                 mock.patch.object(retention, "process_references", return_value=False):
                candidate = retention._candidate("failed_upload_artifact", upload)
            self.assertIsNotNone(candidate)
            with mock.patch.object(retention, "_worktree_records", return_value=[]), \
                 mock.patch.object(
                     retention, "process_references", side_effect=lambda path, names=None: path == upload
                 ):
                candidates, _, _ = retention.build_plan(now)
            self.assertNotIn(upload, {item.path for item in candidates})
            with mock.patch.object(retention, "process_references", return_value=True):
                with self.assertRaisesRegex(retention.RetentionError, "candidate became busy"):
                    retention._remove_candidate(candidate)
            self.assertTrue(upload.exists())

            # The deployed SCP producer leaves payload members mode 0644.
            sidecar = upload / (archive_name + ".sha256")
            os.chmod(sidecar, 0o600)
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            os.chmod(sidecar, 0o644)
            os.utime(sidecar, (old_upload, old_upload))

            # Per-file age matters even if the directory itself is old.
            recent = now.timestamp() - retention.UPLOAD_ORPHAN_MIN_AGE.total_seconds() / 2
            os.utime(sidecar, (recent, recent))
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            os.utime(sidecar, (old_upload, old_upload))

            # Bound both the small metadata reads and the archive hash pass.
            sidecar.write_bytes(b"x" * (retention.UPLOAD_SIDECAR_MAX_BYTES + 1))
            os.utime(sidecar, (old_upload, old_upload))
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            sidecar.write_text(f"{digest}  {archive_name}\n")
            os.chmod(sidecar, 0o644)
            os.utime(sidecar, (old_upload, old_upload))

            provenance = upload / "RELEASE.provenance.json"
            with archive_path.open("r+b") as stream:
                stream.truncate(retention.UPLOAD_ARCHIVE_MAX_BYTES + 1)
            os.utime(archive_path, (old_upload, old_upload))
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            archive_path.write_bytes(archive_bytes)
            os.chmod(archive_path, 0o644)
            os.utime(archive_path, (old_upload, old_upload))
            provenance.write_bytes(b"x" * (retention.UPLOAD_PROVENANCE_MAX_BYTES + 1))
            os.chmod(provenance, 0o644)
            os.utime(provenance, (old_upload, old_upload))
            self.assertFalse(retention._upload_orphan_valid(upload, now))

            # Unknown entries never become owned by the retention policy.
            (upload / "unexpected").write_text("unknown")
            self.assertFalse(retention._upload_orphan_valid(upload, now))
            (upload / "unexpected").unlink()
            provenance.write_text(json.dumps({
                "schema": 1,
                "artifact_file": archive_name,
                "artifact_sha256": digest,
                "source_git_commit": source,
            }))
            os.chmod(provenance, 0o644)
            os.utime(provenance, (old_upload, old_upload))
            os.utime(upload, (old_upload, old_upload))

            # A complete inactive upload is removed through the guarded apply
            # path, while a nonmatching sibling stays untouched.
            nonmatching = self.tmp_root / "old-sparky-platform-artifact-0-0"
            nonmatching.mkdir(mode=0o700)
            untouched = nonmatching / "keep.txt"
            untouched.write_text("not an authorized upload")
            lock_path = self.root / "retention.lock"
            lock_path.touch(mode=0o600)
            lock_path.chmod(0o600)
            empty_roots = {
                name: self.root / f"apply-{name.lower()}"
                for name in ("GIT_DIR", "NPM_ROOT", "CACHE_ROOT", "VSCODE_SERVERS")
            }
            for path in empty_roots.values():
                path.mkdir()
            shutil.rmtree(temp_old)
            shutil.rmtree(temp_recent)

            class FutureDateTime(datetime):
                @classmethod
                def now(cls, tz=None):
                    return now if tz is not None else now.replace(tzinfo=None)

            output = StringIO()
            with redirect_stdout(output), \
                 mock.patch.object(retention.os, "geteuid", return_value=0), \
                 mock.patch.object(retention, "LOCK_PATH", lock_path), \
                 mock.patch.object(retention, "datetime", FutureDateTime), \
                 mock.patch.object(retention, "GIT_DIR", empty_roots["GIT_DIR"]), \
                 mock.patch.object(retention, "NPM_ROOT", empty_roots["NPM_ROOT"]), \
                 mock.patch.object(retention, "CACHE_ROOT", empty_roots["CACHE_ROOT"]), \
                 mock.patch.object(retention, "VSCODE_SERVERS", empty_roots["VSCODE_SERVERS"]), \
                 mock.patch.object(retention, "_worktree_records", return_value=[]), \
                 mock.patch.object(retention, "process_references", return_value=False):
                result = retention.main(["--apply"])
            self.assertEqual(result, 0)
            report = json.loads(output.getvalue())
            self.assertEqual(report["status"], "passed")
            self.assertEqual(report["candidate_counts"], {"failed_upload_artifact": 1})
            self.assertEqual(report["removed_counts"], {"failed_upload_artifact": 1})
            self.assertGreater(report["removed_bytes"], 0)
            self.assertFalse(upload.exists())
            self.assertEqual(untouched.read_text(), "not an authorized upload")

    def test_busy_cache_is_skipped_and_unknown_cache_never_matches(self) -> None:
        self.configure_roots()
        npm_cache = self.npm_root / "_cacache"
        unknown = self.cache_root / "unexpected"
        self.make_tree(npm_cache)
        self.make_tree(unknown)
        with mock.patch.object(
            retention, "process_references", side_effect=lambda path, names=None: path == npm_cache
        ), mock.patch.object(retention, "_worktree_records", return_value=[]):
            candidates, skipped, _ = retention.build_plan()
        self.assertNotIn(npm_cache, {candidate.path for candidate in candidates})
        self.assertNotIn(unknown, {candidate.path for candidate in candidates})
        self.assertEqual(skipped["busy"], 1)

    def test_browser_and_python_tool_caches_check_root_consumers(self) -> None:
        self.configure_roots()
        browser_cache = self.cache_root / "ms-playwright"
        pip_cache = self.cache_root / "pip"
        for path in (browser_cache, pip_cache):
            self.make_tree(path)
        observed: dict[Path, set[str] | None] = {}

        def references(path: Path, names: set[str] | None = None) -> bool:
            observed[path] = names
            return False

        with mock.patch.object(retention, "process_references", side_effect=references), mock.patch.object(
            retention, "_worktree_records", return_value=[]
        ):
            retention.build_plan()
        self.assertIn("node", observed[browser_cache])
        self.assertIn("python3.12", observed[browser_cache])
        self.assertIn("pip", observed[pip_cache])

    def test_native_webkit_plan_requires_old_inactive_exact_environment(self) -> None:
        self.configure_roots()
        stale = self.make_native_webkit_environment()
        wrong_name = self.make_native_webkit_environment("oldsparky-native-webkit.bad")
        recent = self.make_native_webkit_environment("oldsparky-native-webkit.Zyx987wV")
        future = self.set_native_webkit_old_clock()
        with self.native_webkit_patches()[0], self.native_webkit_patches()[1], self.native_webkit_patches()[2], self.native_webkit_patches()[3], mock.patch.object(
            retention, "process_references", side_effect=lambda path, *_: path == recent
        ), mock.patch.object(retention, "_worktree_records", return_value=[]):
            candidates, skipped, _ = retention.build_plan(future)
        native_candidates = [item for item in candidates if item.category == "native_webkit"]
        self.assertEqual([item.path for item in native_candidates], [stale])
        self.assertGreater(native_candidates[0].allocated_bytes, 0)
        self.assertTrue(wrong_name.exists())
        self.assertTrue(recent.exists())
        self.assertEqual(skipped["busy"], 1)

    def test_native_webkit_partial_sweep_is_skipped_and_complete_rerun_is_eligible(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        future = self.set_native_webkit_old_clock()
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), mock.patch.object(retention, "_worktree_records", return_value=[]):
            shutil.rmtree(environment / "npm-cache")
            candidates, _, _ = retention.build_plan(future)
            self.assertNotIn(environment, {item.path for item in candidates})
            (environment / "npm-cache").mkdir()
            (environment / "npm-cache" / "cache.bin").write_bytes(b"recreated")
            candidates, _, _ = retention.build_plan(future)
            self.assertIn(environment, {item.path for item in candidates})

    def test_native_webkit_rejects_external_links_and_recent_unknown_content(self) -> None:
        self.configure_roots()
        external = self.make_native_webkit_environment()
        (external / "browsers" / "escape").symlink_to("../../outside")
        recent = self.make_native_webkit_environment("oldsparky-native-webkit.Recent01")
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), mock.patch.object(retention, "_worktree_records", return_value=[]):
            candidates, skipped, _ = retention.build_plan()
        self.assertFalse(any(item.category == "native_webkit" for item in candidates))
        self.assertTrue(external.exists())
        self.assertTrue(recent.exists())
        self.assertGreaterEqual(skipped["unsafe"], 1)

    def test_native_webkit_recent_retained_file_blocks_apply(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        future = self.set_native_webkit_old_clock()
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
        self.assertIsNotNone(candidate)
        (environment / "report.json").write_text("fresh retained report")
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), mock.patch.object(retention, "datetime", datetime), self.assertRaises(
            retention.RetentionError
        ):
            retention._remove_candidate(candidate)
        self.assertTrue(environment.exists())
        self.assertEqual((environment / "report.json").read_text(), "fresh retained report")

    def test_native_webkit_process_reference_added_after_preview_blocks_apply(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        future = self.set_native_webkit_old_clock()
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=True
        ), self.assertRaises(retention.RetentionError):
            retention._remove_candidate(candidate)
        self.assertTrue(environment.exists())

    def test_native_webkit_refuses_hardlinks_and_parent_symlink_swap(self) -> None:
        self.configure_roots()
        linked = self.make_native_webkit_environment()
        external = self.root / "external.bin"
        external.write_bytes(b"outside fixture")
        os.link(external, linked / "browsers" / "hardlink")
        environment = self.make_native_webkit_environment("oldsparky-native-webkit.Swap1234")
        future = self.set_native_webkit_old_clock()
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            with self.assertRaises(retention.RetentionError):
                retention._native_webkit_candidate(
                    linked, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
                )
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
        web = environment / "web"
        web.rename(environment / "web-original")
        (environment / "web").symlink_to(self.root, target_is_directory=True)
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), self.assertRaises(retention.RetentionError):
            retention._remove_candidate(candidate)
        self.assertTrue(external.exists())
        self.assertTrue((environment / "web-original" / "src" / "keep.js").exists())

    def test_native_webkit_refuses_switched_payload_and_mountpoint(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        future = self.set_native_webkit_old_clock()
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
        payload = environment / "browsers"
        payload.rename(environment / "browsers-original")
        payload.mkdir()
        (payload / "browser.bin").write_bytes(b"replacement")
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), self.assertRaises(retention.RetentionError):
            retention._remove_candidate(candidate)
        self.assertTrue((environment / "browsers-original" / "browser.bin").exists())
        self.assertTrue((payload / "browser.bin").exists())

        with mock.patch.object(
            retention, "TMP_ROOT", self.tmp_root
        ), mock.patch.object(retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid), mock.patch.object(
            retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(
            retention,
            "_mount_points",
            return_value={str(environment / "browsers")},
        ), self.assertRaises(retention.RetentionError):
            retention._native_webkit_candidate(
                environment,
                cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000),
            )

    def test_native_webkit_removes_only_generated_payloads_and_revalidates(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        future = self.set_native_webkit_old_clock()
        self.tmp_root.chmod(0o1777)
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
            self.assertIsNotNone(candidate)
            retention._remove_candidate(candidate)
        self.assertTrue(environment.exists())
        self.assertTrue((environment / "web" / "src" / "keep.js").exists())
        self.assertTrue((environment / "web" / "tests" / "keep.test.js").exists())
        self.assertEqual((environment / "config.json").read_text(), "source config")
        self.assertEqual((environment / "report.json").read_text(), "retained report")
        for path in ("browsers", "npm-cache", "web/node_modules", "bin-node"):
            self.assertFalse((environment / path).exists(), path)
        self.assertEqual(list(self.tmp_root.glob(".oldsparky-native-webkit-retention-*")), [])

        environment = self.make_native_webkit_environment("oldsparky-native-webkit.Change01")
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )
        (environment / "browsers" / "new-content").write_text("changed after preview")
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), self.assertRaises(retention.RetentionError):
            retention._remove_candidate(candidate)
        self.assertTrue((environment / "browsers" / "new-content").exists())

    def test_native_webkit_quarantine_rename_race_preserves_replacement(self) -> None:
        self.configure_roots()
        environment = self.make_native_webkit_environment()
        outside = self.root / "replacement.bin"
        outside.write_bytes(b"outside sentinel")
        future = self.set_native_webkit_old_clock()
        self.tmp_root.chmod(0o1777)
        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ):
            candidate = retention._native_webkit_candidate(
                environment, cutoff_ns=int((future - timedelta(hours=24)).timestamp() * 1_000_000_000)
            )

        real_rename = os.rename
        swapped = False

        def swap_before_quarantine(
            src: str | bytes, dst: str | bytes, *, src_dir_fd=None, dst_dir_fd=None
        ) -> None:
            nonlocal swapped
            if not swapped and src == "browsers":
                payload = environment / "browsers"
                real_rename(payload, environment / "browsers-original")
                payload.mkdir()
                (payload / "replacement.bin").write_bytes(b"replacement")
                swapped = True
            real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with mock.patch.object(retention, "TMP_ROOT", self.tmp_root), mock.patch.object(
            retention, "NATIVE_WEBKIT_OWNER_UID", self.owner_uid
        ), mock.patch.object(retention, "NATIVE_WEBKIT_ACTIVITY_OWNERS", {0, self.owner_uid}
        ), mock.patch.object(retention, "_mount_points", return_value=set()), mock.patch.object(
            retention, "process_references", return_value=False
        ), mock.patch.object(os, "rename", side_effect=swap_before_quarantine), self.assertRaises(
            retention.RetentionError
        ):
            retention._remove_candidate(candidate)
        self.assertTrue(swapped)
        self.assertTrue((environment / "browsers-original" / "browser.bin").exists())
        self.assertFalse((environment / "browsers").exists())
        quarantines = list(self.tmp_root.glob(".oldsparky-native-webkit-retention-*"))
        self.assertEqual(len(quarantines), 1)
        self.assertEqual((quarantines[0] / "0" / "replacement.bin").read_bytes(), b"replacement")
        self.assertEqual(outside.read_bytes(), b"outside sentinel")
        self.assertEqual(quarantines[0].stat().st_uid, self.owner_uid)
        self.assertEqual(os.stat(quarantines[0]).st_mode & 0o777, 0o700)

    def test_apply_removes_only_planned_cache_paths(self) -> None:
        self.configure_roots()
        npm_cache = self.npm_root / "_cacache"
        npm_config = self.npm_root / "config"
        future_cache = self.cache_root / "future-cache"
        for path in (npm_cache, npm_config, future_cache):
            self.make_tree(path)
        lock_path = self.root / "run" / "operator-retention.lock"
        lock_path.parent.mkdir()
        self.enterContext(mock.patch.object(retention, "LOCK_PATH", lock_path))
        self.enterContext(mock.patch.object(retention, "process_references", return_value=False))
        self.enterContext(mock.patch.object(retention, "_worktree_records", return_value=[]))
        self.enterContext(mock.patch.object(retention.os, "geteuid", return_value=0))
        result = retention.run(apply=True)
        self.assertEqual(result["status"], "passed")
        self.assertFalse(npm_cache.exists())
        self.assertTrue(npm_config.exists())
        self.assertTrue(future_cache.exists())
        self.assertEqual(result["removed_counts"], {"npm_cache": 1})

    def test_apply_rechecks_browser_consumers_after_planning(self) -> None:
        self.configure_roots()
        browser_cache = self.cache_root / "ms-playwright"
        self.make_tree(browser_cache)
        lock_path = self.root / "run" / "operator-retention.lock"
        lock_path.parent.mkdir()
        self.enterContext(mock.patch.object(retention, "LOCK_PATH", lock_path))
        self.enterContext(mock.patch.object(retention.os, "geteuid", return_value=0))
        self.enterContext(mock.patch.object(retention, "_worktree_records", return_value=[]))
        observed: list[set[str] | None] = []

        def references(path: Path, names: set[str] | None = None) -> bool:
            if path != browser_cache:
                return False
            observed.append(names)
            return len(observed) > 1

        self.enterContext(mock.patch.object(retention, "process_references", side_effect=references))
        with self.assertRaises(retention.RetentionError):
            retention.run(apply=True)
        self.assertTrue(browser_cache.exists())
        self.assertEqual(len(observed), 2)
        self.assertIn("node", observed[-1])

    def test_lock_rejects_owner_mismatch(self) -> None:
        self.configure_roots()
        lock_path = self.root / "run" / "operator-retention.lock"
        lock_path.parent.mkdir()
        expected_owner = (self.owner_uid + 1) % (2**31)
        self.enterContext(mock.patch.object(retention, "LOCK_PATH", lock_path))
        self.enterContext(mock.patch.object(retention, "EXPECTED_OWNER_UID", expected_owner))
        self.enterContext(mock.patch.object(retention.os, "geteuid", return_value=0))
        with self.assertRaisesRegex(retention.RetentionError, "lock_metadata_unsafe"):
            retention.run(apply=False)

    def test_worktree_requires_clean_attached_and_unlocked_state(self) -> None:
        self.configure_roots()
        worktree = self.root / "managed-worktree"
        self.make_tree(worktree)
        template = worktree / retention.TRACKED_ENV_TEMPLATE
        template.parent.mkdir(parents=True)
        template.write_bytes(b"# synthetic tracked template\n")
        template.chmod(0o644)
        with (
            mock.patch.object(retention, "_managed_worktree", return_value=True),
            mock.patch.object(retention, "MAIN_CHECKOUT", self.checkout),
            mock.patch.object(retention, "_worktree_records", return_value=[(worktree, "task-branch", False)]),
            mock.patch.object(retention, "_same_common_directory", return_value=True),
            mock.patch.object(retention, "_worktree_status", return_value=(True, ())),
            mock.patch.object(retention, "_tracked_env_template_blob", return_value="b" * 40),
            mock.patch.object(retention, "process_references", return_value=False),
            mock.patch.object(
                retention,
                "_commit",
                side_effect=lambda revision, cwd=retention.MAIN_CHECKOUT: "b" * 40
                if revision in {"refs/heads/task-branch", "HEAD"}
                else "a" * 40,
            ),
            mock.patch.object(retention, "_is_ancestor", return_value=True),
        ):
            candidates, _, summary = retention.build_plan()
        self.assertIn(worktree, {candidate.path for candidate in candidates})
        self.assertEqual(summary["registered_extra"], 1)
        self.assertEqual(summary["unregistered_directories"], 0)

    def test_dirty_and_locked_worktrees_are_counted_not_removed(self) -> None:
        self.configure_roots()
        dirty = self.root / "managed-dirty"
        locked = self.root / "managed-locked"
        self.make_tree(dirty)
        self.make_tree(locked)
        with (
            mock.patch.object(retention, "_managed_worktree", return_value=True),
            mock.patch.object(retention, "MAIN_CHECKOUT", self.checkout),
            mock.patch.object(
                retention,
                "_worktree_records",
                return_value=[(dirty, "dirty-branch", False), (locked, "locked-branch", True)],
            ),
            mock.patch.object(retention, "_same_common_directory", return_value=True),
            mock.patch.object(retention, "_worktree_status", return_value=(False, ())),
            mock.patch.object(retention, "process_references", return_value=False),
        ):
            candidates, skipped, summary = retention.build_plan()
        self.assertNotIn(dirty, {candidate.path for candidate in candidates})
        self.assertNotIn(locked, {candidate.path for candidate in candidates})
        self.assertEqual(summary["registered_extra"], 2)
        self.assertEqual(skipped["dirty_or_unknown_worktrees"], 1)
        self.assertEqual(skipped["locked_worktrees"], 1)

    def test_worktree_managed_prefixes_are_explicit(self) -> None:
        tmp_root = self.root / "tmp"
        tmp_root.mkdir()
        protected = tmp_root / "oldsparky-p-candidate-c29"
        for value in (
            "/root/old_sparky-task",
            "/root/oldsparky-worktrees/anything",
            "/root/.codex/worktrees/backup-task",
            "/dev/shm/oldsparky-task",
            str(tmp_root / "oldsparky-c-candidate"),
            str(tmp_root / "oldsparky-p-candidate"),
            str(tmp_root / "oldsparky-p-candidate-c6"),
            str(tmp_root / "oldsparky-p-candidate-c9"),
        ):
            with (
                mock.patch.object(retention, "TMP_ROOT", tmp_root),
                mock.patch.object(retention, "PROTECTED_TMP_WORKTREES", {protected}),
                mock.patch.object(retention, "_protected_worktree_identity", return_value=None),
            ):
                self.assertTrue(retention._managed_worktree(Path(value)), value)
        self.assertFalse(
            retention._managed_worktree(tmp_root / "oldsparky-p-candidate-c10")
        )
        with (
            mock.patch.object(retention, "TMP_ROOT", tmp_root),
            mock.patch.object(retention, "PROTECTED_TMP_WORKTREES", {protected}),
            mock.patch.object(retention, "_protected_worktree_identity", return_value=None),
        ):
            self.assertFalse(retention._managed_worktree(protected))
        for value in (
            "/tmp/oldsparky-unregistered",
            "/tmp/oldsparky-c-candidate-extra",
            "/tmp/oldsparky-p-candidate-c999",
            "/root/old_sparky",
            "/root/random-project",
            "/dev/shm/other-project",
        ):
            self.assertFalse(retention._managed_worktree(Path(value)), value)

    def test_ignored_cache_parent_collapses_only_when_it_contains_owned_venv(self) -> None:
        self.configure_roots()
        worktree = self.root / "worktree"
        cache = worktree / "platform/.cache"
        (cache / "platform-ci-venv").mkdir(parents=True)
        with mock.patch.object(
            retention, "_run_git", return_value=b"!! platform/.cache/\0"
        ):
            clean, deps = retention._worktree_status(worktree)
        self.assertTrue(clean)
        self.assertEqual(deps, (Path("platform/.cache/platform-ci-venv"),))
        (cache / "unknown-cache").mkdir()
        with mock.patch.object(
            retention, "_run_git", return_value=b"!! platform/.cache/\0"
        ):
            clean, deps = retention._worktree_status(worktree)
        self.assertFalse(clean)
        self.assertEqual(deps, ())

    def test_worktree_rejects_mountpoints_nested_git_and_secret_residuals(self) -> None:
        worktree = self.root / "worktree"
        nested = worktree / "platform/output"
        nested.mkdir(parents=True)
        with mock.patch.object(
            retention, "_mount_points", return_value={str(nested)}
        ), self.assertRaisesRegex(retention.RetentionError, "mount point"):
            retention._tree_allocated_bytes(worktree, owner_uid=self.owner_uid)

        with mock.patch.object(retention, "_mount_points", return_value=set()):
            (nested / ".git").mkdir()
            with self.assertRaisesRegex(retention.RetentionError, "protected residual"):
                retention._validate_worktree_contents(worktree)
            (nested / ".git").rmdir()
            (nested / ".env.local").write_text("private", encoding="ascii")
            with self.assertRaisesRegex(retention.RetentionError, "protected residual"):
                retention._validate_worktree_contents(worktree)

        root_info = worktree.lstat()

        class ForeignEntry:
            name = "foreign"
            path = str(worktree / name)

            def stat(self, *, follow_symlinks: bool = True):
                return type(
                    "Info",
                    (),
                    {
                        "st_mode": 0o100644,
                        "st_uid": self_owner + 1,
                        "st_dev": root_info.st_dev,
                        "st_blocks": 1,
                    },
                )()

        self_owner = self.owner_uid
        with (
            mock.patch.object(retention, "_mount_points", return_value=set()),
            mock.patch.object(retention.os, "scandir", return_value=[ForeignEntry()]),
            self.assertRaisesRegex(retention.RetentionError, "ownership or device"),
        ):
            retention._tree_allocated_bytes(worktree, owner_uid=self.owner_uid)

    def test_protected_candidate_aliases_are_never_managed(self) -> None:
        tmp_root = self.root / "tmp"
        protected = tmp_root / "oldsparky-p-candidate-c29"
        protected.mkdir(parents=True)
        alias = tmp_root / "oldsparky-p-candidate"
        alias.symlink_to(protected, target_is_directory=True)
        with (
            mock.patch.object(retention, "TMP_ROOT", tmp_root),
            mock.patch.object(retention, "PROTECTED_TMP_WORKTREES", {protected}),
        ):
            self.assertFalse(retention._managed_worktree(alias))

        identity_alias = tmp_root / "oldsparky-c-candidate"
        identity_alias.mkdir()
        with (
            mock.patch.object(retention, "TMP_ROOT", tmp_root),
            mock.patch.object(retention, "PROTECTED_TMP_WORKTREES", {protected}),
            mock.patch.object(
                retention,
                "_protected_worktree_identity",
                return_value=(identity_alias.stat().st_dev, identity_alias.stat().st_ino),
            ),
        ):
            self.assertFalse(retention._managed_worktree(identity_alias))

    def test_worktree_generated_outputs_are_exact_and_unknown_ignored_data_blocks(self) -> None:
        worktree = self.root / "worktree"
        web = worktree / "platform/apps/platform_web"
        (web / "node_modules").mkdir(parents=True)
        (web / ".next").mkdir()
        (web / "tsconfig.tsbuildinfo").write_text("generated", encoding="ascii")
        python_cache = worktree / "platform/tools/__pycache__"
        python_cache.mkdir(parents=True)
        ruff_cache = worktree / "platform/.ruff_cache"
        ruff_cache.mkdir()
        ignored = (
            b"!! platform/apps/platform_web/node_modules/\0"
            b"!! platform/apps/platform_web/.next/\0"
            b"!! platform/apps/platform_web/tsconfig.tsbuildinfo\0"
            b"!! platform/tools/__pycache__/\0"
            b"!! platform/.ruff_cache/\0"
        )
        with mock.patch.object(retention, "_run_git", return_value=ignored):
            clean, deps = retention._worktree_status(worktree)
        self.assertTrue(clean)
        self.assertEqual(
            set(deps),
            {
                Path("platform/apps/platform_web/node_modules"),
                Path("platform/apps/platform_web/.next"),
                Path("platform/apps/platform_web/tsconfig.tsbuildinfo"),
                Path("platform/tools/__pycache__"),
                Path("platform/.ruff_cache"),
            },
        )
        with mock.patch.object(
            retention, "_run_git", return_value=ignored + b"!! .env.local\0"
        ):
            clean, deps = retention._worktree_status(worktree)
        self.assertFalse(clean)
        self.assertEqual(deps, ())

    def test_worktree_requires_published_ancestor_and_local_target_ref(self) -> None:
        self.configure_roots()
        worktree = self.root / "managed-worktree"
        self.make_tree(worktree)
        template = worktree / retention.TRACKED_ENV_TEMPLATE
        template.parent.mkdir(parents=True)
        template.write_bytes(b"# synthetic tracked template\n")
        records = [(worktree, "task-branch", False)]
        commits = {
            "refs/remotes/origin/dev": "a" * 40,
            "refs/heads/task-branch": "b" * 40,
            "HEAD": "b" * 40,
        }
        with (
            mock.patch.object(retention, "_managed_worktree", return_value=True),
            mock.patch.object(retention, "MAIN_CHECKOUT", self.checkout),
            mock.patch.object(retention, "_worktree_records", return_value=records),
            mock.patch.object(retention, "_same_common_directory", return_value=True),
            mock.patch.object(retention, "_worktree_status", return_value=(True, ())),
            mock.patch.object(retention, "_tracked_env_template_blob", return_value="b" * 40),
            mock.patch.object(retention, "process_references", return_value=False),
            mock.patch.object(
                retention,
                "_commit",
                side_effect=lambda revision, cwd=retention.MAIN_CHECKOUT: commits.get(revision),
            ),
        ):
            with mock.patch.object(retention, "_is_ancestor", return_value=False):
                candidates, skipped, _ = retention.build_plan()
            self.assertNotIn(worktree, {candidate.path for candidate in candidates})
            self.assertEqual(skipped["unintegrated_worktrees"], 1)
            with mock.patch.object(retention, "_is_ancestor", return_value=True):
                candidates, skipped, _ = retention.build_plan()
            self.assertIn(worktree, {candidate.path for candidate in candidates})
            self.assertEqual(skipped["unintegrated_worktrees"], 0)
            commits.pop("refs/remotes/origin/dev")
            candidates, skipped, _ = retention.build_plan()
        self.assertNotIn(worktree, {candidate.path for candidate in candidates})
        self.assertEqual(skipped["unintegrated_worktrees"], 1)

    def test_exact_candidate_closeout_removes_worktree_and_preserves_branch_ref(self) -> None:
        checkout = self.root / "checkout"
        checkout.mkdir()

        def git(*args: str, cwd: Path = checkout) -> str:
            result = subprocess.run(
                ["git", "-C", str(cwd), *args],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            return result.stdout.strip()

        git("init", "-b", "dev")
        git("config", "user.name", "Retention Test")
        git("config", "user.email", "retention@example.invalid")
        (checkout / ".gitignore").write_text(
            "platform/.ruff_cache/\n"
            "platform/.venv_platform/\n"
            "platform/apps/platform_web/.next/\n"
            "platform/apps/platform_web/node_modules/\n"
            "platform/apps/platform_web/*.tsbuildinfo\n",
            encoding="ascii",
        )
        (checkout / "README.md").write_text("source", encoding="ascii")
        template = checkout / retention.TRACKED_ENV_TEMPLATE
        template.parent.mkdir(parents=True)
        template.write_bytes(b"# synthetic tracked template\n")
        template.chmod(0o644)
        git("add", ".gitignore", "README.md", retention.TRACKED_ENV_TEMPLATE.as_posix())
        git("commit", "-m", "seed")
        commit = git("rev-parse", "HEAD")
        git("update-ref", "refs/remotes/origin/dev", commit)
        worktree = self.root / "tmp" / "oldsparky-c-candidate"
        worktree.parent.mkdir()
        git("worktree", "add", "-b", "candidate-c", str(worktree), commit)
        (worktree / retention.TRACKED_ENV_TEMPLATE).chmod(0o644)
        cache = worktree / "platform/.ruff_cache"
        cache.mkdir(parents=True)
        (cache / "cache.bin").write_bytes(b"generated")
        venv_python = worktree / "platform/.venv_platform/bin/python"
        venv_python.parent.mkdir(parents=True)
        venv_python.symlink_to("/usr/bin/python3")
        web_outputs = worktree / "platform/apps/platform_web"
        (web_outputs / ".next/cache").mkdir(parents=True)
        (web_outputs / ".next/cache/build.bin").write_bytes(b"generated")
        (web_outputs / "node_modules/example").mkdir(parents=True)
        (web_outputs / "node_modules/example/package.json").write_text(
            "{}", encoding="ascii"
        )
        build_info = web_outputs / "tsconfig.tsbuildinfo"
        build_info.write_text("generated", encoding="ascii")

        with (
            mock.patch.object(retention, "MAIN_CHECKOUT", checkout),
            mock.patch.object(retention, "EXPECTED_OWNER_UID", os.geteuid()),
            mock.patch.object(retention, "process_references", return_value=False),
            mock.patch.object(retention, "_managed_worktree", return_value=True),
        ):
            template_info = (worktree / retention.TRACKED_ENV_TEMPLATE).lstat()
            self.assertEqual(template_info.st_uid, os.geteuid())
            self.assertEqual(retention.stat.S_IMODE(template_info.st_mode), 0o644)
            self.assertEqual(template_info.st_nlink, 1)
            self.assertEqual(template_info.st_dev, worktree.lstat().st_dev)
            self.assertLessEqual(
                template_info.st_size, retention.TRACKED_ENV_TEMPLATE_MAX_BYTES
            )
            clean, dependencies = retention._worktree_status(worktree)
            self.assertTrue(clean)
            candidate = retention._worktree_candidate(
                worktree, "candidate-c", commit, commit, dependencies
            )
            (web_outputs / ".next/cache/build.bin").write_bytes(b"changed")
            with self.assertRaisesRegex(retention.RetentionError, "generated state changed"):
                retention._remove_candidate(candidate)
            self.assertTrue(worktree.exists())
            candidate = retention._worktree_candidate(
                worktree, "candidate-c", commit, commit, dependencies
            )
            retention._remove_candidate(candidate)

        self.assertFalse(worktree.exists())
        self.assertEqual(
            git("show-ref", "--hash", "--verify", "refs/heads/candidate-c"), commit
        )
        self.assertNotIn(str(worktree), git("worktree", "list", "--porcelain"))
        self.assertFalse(venv_python.exists() or venv_python.is_symlink())
        self.assertFalse(build_info.exists())
        self.assertTrue(Path("/usr/bin/python3").exists())


if __name__ == "__main__":
    unittest.main()
