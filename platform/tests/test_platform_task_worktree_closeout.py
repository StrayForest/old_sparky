from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tools import platform_operator_storage_retention as retention
from tools import platform_task_clone_closeout as clone
from tools import platform_task_scratch as scratch
from tools import platform_task_worktree_closeout as closeout


class TaskWorktreeCloseoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="task-worktree-closeout-")
        self.root = Path(self.temporary.name)
        self.checkout = self.root / "checkout"
        self.checkout.mkdir()
        self.origin = self.root / "origin.git"
        self.worktree = self.root / "managed" / "task"
        self.worktree.parent.mkdir()
        self.branch = "codex/task-closeout"

        self.git(self.checkout, "init", "-b", "dev")
        self.git(self.checkout, "config", "user.name", "Closeout Test")
        self.git(self.checkout, "config", "user.email", "closeout@example.invalid")
        (self.checkout / ".gitignore").write_text("platform/.ruff_cache/\n", encoding="ascii")
        (self.checkout / "README.md").write_text("seed\n", encoding="ascii")
        template = self.checkout / "platform/.env.platform.example"
        template.parent.mkdir(parents=True)
        self.template_bytes = b"# synthetic tracked template\nPLATFORM_ENVIRONMENT=test\n"
        template.write_bytes(self.template_bytes)
        template.chmod(0o644)
        self.git(
            self.checkout,
            "add",
            ".gitignore",
            "README.md",
            "platform/.env.platform.example",
        )
        self.git(self.checkout, "commit", "-m", "seed")
        self.git(self.root, "init", "--bare", "-b", "dev", "origin.git")
        self.git(self.checkout, "remote", "add", "origin", str(self.origin))
        self.git(self.checkout, "push", "-u", "origin", "dev")
        self.git(self.checkout, "worktree", "add", "-b", self.branch, str(self.worktree))
        (self.worktree / "platform/.env.platform.example").chmod(0o644)
        (self.worktree / "task.txt").write_text("published task\n", encoding="ascii")
        self.git(self.worktree, "add", "task.txt")
        self.git(self.worktree, "commit", "-m", "task result")
        self.head = self.git(self.worktree, "rev-parse", "HEAD")
        self.git(self.worktree, "push", "-u", "origin", self.branch)

        self.contexts = [
            mock.patch.object(retention, "MAIN_CHECKOUT", self.checkout),
            mock.patch.object(retention, "EXPECTED_OWNER_UID", os.geteuid()),
            mock.patch.object(retention, "WORKTREE_SCAN_ROOTS", ()),
            mock.patch.object(retention, "process_references", return_value=False),
        ]
        for context in self.contexts:
            context.start()
        self.addCleanup(self.stop_contexts)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def stop_contexts(self) -> None:
        for context in reversed(self.contexts):
            context.stop()

    @staticmethod
    def git(cwd: Path, *args: str, **kwargs: object) -> str:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **kwargs,
        )
        return result.stdout.strip()

    def invoke(self, *, apply: bool = False) -> str:
        with (
            mock.patch.object(closeout, "_origin_matches_repository", return_value=True),
            mock.patch.object(closeout, "_managed_task_worktree", return_value=True),
        ):
            return closeout.closeout(
                checkout=self.checkout,
                path=self.worktree,
                branch=self.branch,
                expected_head=self.head,
                apply=apply,
            )

    def reset_template(self) -> Path:
        template = self.worktree / "platform/.env.platform.example"
        if template.is_symlink() or template.exists():
            template.unlink()
        template.write_bytes(self.template_bytes)
        template.chmod(0o644)
        self.git(self.worktree, "reset", "--", "platform/.env.platform.example")
        return template

    def test_exact_clean_tracked_env_template_is_allowed(self) -> None:
        retention._validate_worktree_contents(
            self.worktree, expected_head=self.head
        )
        self.assertIn("preview", self.invoke())

    def test_env_template_refuses_absent_untracked_modified_and_staged_data(self) -> None:
        template = self.worktree / "platform/.env.platform.example"
        template.unlink()
        with self.assertRaisesRegex(retention.RetentionError, "unavailable"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        template = self.reset_template()
        self.git(self.worktree, "rm", "--cached", "--", "platform/.env.platform.example")
        with self.assertRaisesRegex(retention.RetentionError, "absent or ambiguous"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        template = self.reset_template()
        template.write_bytes(self.template_bytes + b"changed\n")
        with self.assertRaisesRegex(retention.RetentionError, "bytes differ"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        self.reset_template()
        template.write_bytes(self.template_bytes + b"staged change\n")
        self.git(self.worktree, "add", "--", "platform/.env.platform.example")
        with self.assertRaisesRegex(retention.RetentionError, "differs from its clean tree"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        self.reset_template()
        self.git(
            self.worktree,
            "update-index",
            "--skip-worktree",
            "--",
            "platform/.env.platform.example",
        )
        template.write_bytes(self.template_bytes + b"skip-worktree change\n")
        clean, _ = retention._worktree_status(self.worktree)
        self.assertTrue(clean)
        with self.assertRaisesRegex(retention.RetentionError, "bytes differ"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )
        self.git(
            self.worktree,
            "update-index",
            "--no-skip-worktree",
            "--",
            "platform/.env.platform.example",
        )

    def test_env_template_refuses_mode_owner_symlink_and_other_env_paths(self) -> None:
        template = self.worktree / "platform/.env.platform.example"
        template.chmod(0o600)
        with self.assertRaisesRegex(retention.RetentionError, "metadata is unsafe"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        template = self.reset_template()
        with mock.patch.object(
            retention, "EXPECTED_OWNER_UID", os.geteuid() + 1
        ), self.assertRaisesRegex(retention.RetentionError, "metadata is unsafe"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        template = self.reset_template()
        hardlink = self.root / "template-hardlink"
        os.link(template, hardlink)
        with self.assertRaisesRegex(retention.RetentionError, "metadata is unsafe"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )
        hardlink.unlink()

        template = self.reset_template()
        template.unlink()
        template.symlink_to(self.worktree / "README.md")
        with self.assertRaisesRegex(retention.RetentionError, "metadata is unsafe"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

        self.reset_template()
        other_env = self.worktree / "platform/.env.local"
        other_env.write_bytes(b"private fixture\n")
        with self.assertRaisesRegex(retention.RetentionError, "protected residual"):
            retention._validate_worktree_contents(
                self.worktree, expected_head=self.head
            )

    def test_remote_url_must_name_the_single_canonical_repository(self) -> None:
        for url in (
            "https://github.com/StrayForest/old_sparky.git",
            "ssh://git@github.com/StrayForest/old_sparky.git",
            "git@github.com:StrayForest/old_sparky.git",
        ):
            with self.subTest(url=url):
                self.assertTrue(closeout._is_canonical_repository_url(url))
        for url in (
            "https://example.invalid/StrayForest/old_sparky.git",
            "https://github.com/other/old_sparky.git",
            "https://user:token@github.com/StrayForest/old_sparky.git",
            "https://:token@github.com/StrayForest/old_sparky.git",
            "https://github.com:444/StrayForest/old_sparky.git",
            "file:///tmp/origin.git",
        ):
            with self.subTest(url=url):
                self.assertFalse(closeout._is_canonical_repository_url(url))
        with mock.patch.object(
            retention,
            "_run_git",
            return_value=b"https://github.com/StrayForest/old_sparky.git\n",
        ):
            self.assertTrue(closeout._origin_matches_repository(self.checkout))
        with mock.patch.object(
            retention,
            "_run_git",
            return_value=(
                b"https://github.com/StrayForest/old_sparky.git\n"
                b"https://github.com/other/repository.git\n"
            ),
        ):
            self.assertFalse(closeout._origin_matches_repository(self.checkout))

    def test_preview_is_read_only_for_unmerged_published_branch(self) -> None:
        self.assertIn("preview", self.invoke())
        self.assertTrue(self.worktree.exists())
        self.assertEqual(self.git(self.checkout, "show-ref", "--hash", "--verify", f"refs/heads/{self.branch}"), self.head)
        result = subprocess.run(
            ["git", "-C", str(self.checkout), "merge-base", "--is-ancestor", self.head, "origin/dev"],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertEqual(result.returncode, 1)

    def test_apply_removes_worktree_and_preserves_published_branch(self) -> None:
        generated = self.worktree / "platform/.ruff_cache/cache.bin"
        generated.parent.mkdir(parents=True)
        generated.write_bytes(b"generated")
        result = self.invoke(apply=True)
        self.assertIn("closed", result)
        self.assertFalse(self.worktree.exists())
        self.assertEqual(
            self.git(self.checkout, "show-ref", "--hash", "--verify", f"refs/heads/{self.branch}"),
            self.head,
        )
        self.assertNotIn(str(self.worktree), self.git(self.checkout, "worktree", "list", "--porcelain"))

    def test_changed_generated_output_between_checks_is_refused(self) -> None:
        generated = self.worktree / "platform/.ruff_cache/cache.bin"
        generated.parent.mkdir(parents=True)
        generated.write_bytes(b"generated")
        real_fingerprint = retention._tree_fingerprint
        calls = 0

        def mutate_after_preview(path: Path) -> str:
            nonlocal calls
            calls += 1
            digest = real_fingerprint(path)
            if calls == 1:
                generated.write_bytes(b"changed")
            return digest

        with mock.patch.object(
            retention, "_tree_fingerprint", side_effect=mutate_after_preview
        ):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "generated output changed"):
                self.invoke(apply=True)
        self.assertTrue(self.worktree.exists())
        self.assertEqual(generated.read_bytes(), b"changed")

    def test_descendant_owner_inventory_refusal_stops_closeout(self) -> None:
        with mock.patch.object(
            retention,
            "_tree_allocated_bytes",
            side_effect=retention.RetentionError("descendant owner mismatch"),
        ):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "safety checks"):
                self.invoke(apply=True)
        self.assertTrue(self.worktree.exists())

    def test_worktree_identity_change_before_native_remove_is_refused(self) -> None:
        real_identity = retention._identity
        calls = 0

        def changed_identity(path: Path) -> tuple[int, int, int, int]:
            nonlocal calls
            calls += 1
            identity = real_identity(path)
            if calls == 4:
                return (identity[0], identity[1] + 1, identity[2], identity[3])
            return identity

        with mock.patch.object(retention, "_identity", side_effect=changed_identity):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "identity changed"):
                self.invoke(apply=True)
        self.assertTrue(self.worktree.exists())

    def test_unpublished_branch_is_preserved(self) -> None:
        self.git(self.origin, "update-ref", "-d", f"refs/heads/{self.branch}")
        self.assertEqual(
            self.git(
                self.checkout,
                "show-ref",
                "--hash",
                "--verify",
                f"refs/remotes/origin/{self.branch}",
            ),
            self.head,
        )
        with self.assertRaisesRegex(closeout.CloseoutRefused, "published branch"):
            self.invoke()
        self.assertTrue(self.worktree.exists())

    def test_locked_worktree_is_not_unlocked_or_removed(self) -> None:
        self.git(self.checkout, "worktree", "lock", str(self.worktree), "--reason", "owned elsewhere")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "locked"):
            self.invoke(apply=True)
        self.assertTrue(self.worktree.exists())
        self.assertIn("locked", self.git(self.checkout, "worktree", "list", "--porcelain"))

    def test_dirty_and_unknown_ignored_data_are_refused(self) -> None:
        (self.worktree / "task.txt").write_text("changed\n", encoding="ascii")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "dirty"):
            self.invoke()
        (self.worktree / "task.txt").write_text("published task\n", encoding="ascii")
        exclude = self.checkout / ".git/info/exclude"
        exclude.write_text(exclude.read_text(encoding="ascii") + "unknown-cache/\n", encoding="ascii")
        unknown = self.worktree / "unknown-cache"
        unknown.write_text("unknown", encoding="ascii")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "dirty"):
            self.invoke()
        self.assertTrue(self.worktree.exists())

    def test_active_consumer_and_unmanaged_path_are_refused(self) -> None:
        with mock.patch.object(retention, "process_references", return_value=True):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "active process"):
                self.invoke()
        with (
            mock.patch.object(closeout, "_origin_matches_repository", return_value=True),
            mock.patch.object(closeout, "_managed_task_worktree", return_value=False),
        ):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "managed task roots"):
                closeout.inspect_worktree(
                    checkout=self.checkout,
                    path=self.worktree,
                    branch=self.branch,
                    expected_head=self.head,
                )
        alias = self.root / "worktree-alias"
        alias.symlink_to(self.worktree, target_is_directory=True)
        with self.assertRaisesRegex(closeout.CloseoutRefused, "managed task roots"):
            closeout.inspect_worktree(
                checkout=self.checkout,
                path=alias,
                branch=self.branch,
                expected_head=self.head,
            )
        with self.assertRaisesRegex(closeout.CloseoutRefused, "managed task roots"):
            closeout.inspect_worktree(
                checkout=self.checkout,
                path=self.checkout,
                branch="dev",
                expected_head=self.head,
            )
        self.assertTrue(self.worktree.exists())

    def test_codex_worktree_path_is_only_accepted_in_its_exact_owned_shape(self) -> None:
        root = self.root / "codex" / "worktrees"
        task_root = root / "task-one"
        candidate = task_root / "old_sparky"
        candidate.mkdir(parents=True)
        with (
            mock.patch.object(closeout, "CODEX_WORKTREE_ROOT", root),
            mock.patch.object(retention, "EXPECTED_OWNER_UID", os.geteuid()),
            mock.patch.object(retention, "_managed_worktree", return_value=False),
            mock.patch.object(retention, "_mount_points", return_value=set()),
        ):
            self.assertTrue(closeout._managed_task_worktree(candidate))
            self.assertFalse(closeout._managed_task_worktree(task_root))
            self.assertFalse(closeout._managed_task_worktree(root / "other" / "nested" / "old_sparky"))

    def test_remote_branch_that_moved_after_preview_is_refused(self) -> None:
        self.assertIn("preview", self.invoke())
        unpublished_commit = self.git(self.worktree, "rev-parse", "HEAD^")
        self.git(self.origin, "update-ref", f"refs/heads/{self.branch}", unpublished_commit)
        with self.assertRaisesRegex(closeout.CloseoutRefused, "published branch"):
            self.invoke(apply=True)
        self.assertTrue(self.worktree.exists())


class TaskCloneCloseoutTests(unittest.TestCase):
    git = staticmethod(TaskWorktreeCloseoutTests.git)

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.tmp / "oldsparky-task-a1b2c3_4"
        self.root.mkdir(mode=0o700)
        self.primary = self.tmp / "primary"
        self.work = self.root / "work"
        self.linked = self.root / "registry"
        self.git(self.tmp, "init", "-b", "dev", str(self.primary))
        self.git(self.primary, "config", "user.name", "Clone Test")
        self.git(self.primary, "config", "user.email", "clone@example.invalid")
        (self.primary / "platform").mkdir()
        (self.primary / "platform/.env.platform.example").write_text("EXAMPLE=1\n")
        (self.primary / ".gitignore").write_text("*.private\n")
        (self.primary / "README.md").write_text("published\n")
        self.git(self.primary, "add", ".")
        self.git(self.primary, "commit", "-m", "seed")
        self.head = self.git(self.primary, "rev-parse", "HEAD")
        self.git(self.primary, "update-ref", "refs/remotes/origin/dev", self.head)
        self.git(self.tmp, "clone", "--no-hardlinks", str(self.primary), str(self.work))
        self.git(self.work, "remote", "set-url", "origin", "https://github.com/StrayForest/old_sparky.git")
        self.git(self.work, "worktree", "add", "-b", "fix/linked", str(self.linked))
        for checkout in (self.work, self.linked):
            (checkout / "platform/.env.platform.example").chmod(0o644)
        self.items = (
            clone.Checkout(self.work, "dev", self.head),
            clone.Checkout(self.linked, "fix/linked", self.head),
        )
        self.enterContext(mock.patch.object(scratch, "TMP_ROOT", self.tmp))
        self.enterContext(mock.patch.object(scratch, "_validate_tmp_root"))
        self.enterContext(mock.patch.object(retention, "MAIN_CHECKOUT", self.primary))
        self.enterContext(mock.patch.object(clone, "_verify_sources"))
        self.published = self.enterContext(mock.patch.object(clone, "_published_head", return_value=self.head))
        self.busy = self.enterContext(mock.patch.object(scratch, "_process_references", return_value=False))

    def preview(self) -> str:
        result = clone.closeout(self.items)
        for item in self.items:
            self.assertIn(f"path={item.path} branch={item.branch} head={item.head}", result)
        return result.split("digest=")[1]

    def apply(self, digest: str) -> str:
        return clone.closeout(self.items, apply=True, expected_digest=digest)

    def test_preview_then_apply_preserves_siblings_primary_and_generated_link_targets(self) -> None:
        sibling = self.root / "private"
        sibling.mkdir(mode=0o700)
        keep = sibling / "evidence"
        keep.write_text("owner-only")
        output = self.work / "platform/.venv_platform/bin"
        output.mkdir(parents=True)
        (output / "python").symlink_to(keep)
        (self.linked / "platform/__pycache__").mkdir()
        with self.assertRaisesRegex(scratch.ScratchRefused, "Git metadata"):
            scratch._scan_tree(self.root)
        refs = self.work / ".git/worktrees/registry/refs"
        if refs.exists():
            refs.rmdir()
        without_refs = self.preview()
        refs.mkdir()
        with self.assertRaisesRegex(closeout.CloseoutRefused, "preview changed"):
            self.apply(without_refs)
        digest = self.preview()
        self.assertEqual(self.preview(), digest)
        self.assertTrue(self.work.exists() and self.linked.exists())
        self.assertIn("closed", self.apply(digest))
        self.assertEqual(set(self.root.iterdir()), {sibling})
        self.assertEqual(keep.read_text(), "owner-only")
        self.assertEqual(self.git(self.primary, "rev-parse", "HEAD"), self.head)

    def test_private_root_exact_members_locks_and_reciprocal_binding(self) -> None:
        with self.assertRaises(closeout.CloseoutRefused):
            clone.closeout((clone.Checkout(self.primary, "dev", self.head),))
        with self.assertRaises(closeout.CloseoutRefused):
            clone.closeout(self.items[:1])
        self.root.chmod(0o755)
        with self.assertRaises(scratch.ScratchRefused):
            self.preview()
        self.root.chmod(0o700)
        self.git(self.work, "worktree", "lock", str(self.linked))
        with self.assertRaisesRegex(closeout.CloseoutRefused, "locked"):
            self.preview()
        self.git(self.work, "worktree", "unlock", str(self.linked))
        refs = self.work / ".git/worktrees/registry/refs"
        refs.mkdir(exist_ok=True)
        (refs / "heads").mkdir()
        with self.assertRaisesRegex(closeout.CloseoutRefused, "unexpected linked worktree metadata"):
            self.preview()
        (refs / "heads").rmdir()
        (refs / "private").write_text("preserve")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "unexpected linked worktree metadata"):
            self.preview()
        self.assertEqual((refs / "private").read_text(), "preserve")
        (refs / "private").unlink()
        refs.rmdir()
        refs.write_text("preserve")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "unexpected linked worktree metadata"):
            self.preview()
        refs.unlink()
        refs.symlink_to(self.primary / ".git/refs")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "symlink"):
            self.preview()
        refs.unlink()
        (self.linked / ".git").write_text(f"gitdir: {self.primary / '.git'}\n")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "reciprocal"):
            self.preview()

    def test_hidden_changes_and_staged_changes_are_refused(self) -> None:
        path = self.linked / "README.md"
        self.git(self.linked, "update-index", "--skip-worktree", "README.md")
        path.write_text("private\n")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "published bytes"):
            self.preview()
        self.git(self.linked, "update-index", "--no-skip-worktree", "README.md")
        self.git(self.linked, "rm", "--cached", "README.md")
        path.write_text("published\n")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "index changes"):
            self.preview()

    def test_private_unknown_ignored_and_shared_content_survives(self) -> None:
        for relative in (
            ".git/codex-agent-tasks", ".git/oldsparky-release-prepush-evidence/publish-tickets",
            "platform/.venv_platform/.git", "platform/.env.local", "archive.private",
        ):
            with self.subTest(relative=relative):
                path = self.work / relative
                path.mkdir(parents=True)
                (path / "private").write_text("preserve")
                with self.assertRaises(closeout.CloseoutRefused):
                    self.preview()
                self.assertEqual((path / "private").read_text(), "preserve")
                (path / "private").unlink()
                path.rmdir()
        shared = self.work / "platform/.venv_platform/shared"
        shared.hardlink_to(self.primary / "README.md")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "hard link"):
            self.preview()

    def test_unpublished_history_and_dangling_blob_are_refused(self) -> None:
        log = self.work / ".git/logs/HEAD"
        saved = log.read_bytes()
        log.write_bytes(saved + b"f" * 40 + b" " + self.head.encode() + b" synthetic\n")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "reflog"):
            self.preview()
        log.write_bytes(saved)
        self.git(self.work, "hash-object", "-w", "--stdin", input="never published")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "objects missing"):
            self.preview()

    def test_execution_indirection_and_escape_are_refused(self) -> None:
        for marker in ("commondir", "shallow", "info/grafts", "objects/info/alternates", "objects/info/http-alternates"):
            with self.subTest(marker=marker):
                path = self.primary / ".git" / marker
                path.write_text(f"{self.work / '.git/objects'}\n")
                with self.assertRaisesRegex(closeout.CloseoutRefused, "independent"):
                    self.preview()
                path.unlink()
        for directory in (".git", ".git/objects"):
            with self.subTest(directory=directory):
                path = self.primary / directory
                moved = path.rename(self.primary / "moved")
                path.symlink_to(moved)
                with self.assertRaisesRegex(closeout.CloseoutRefused, "independent"):
                    self.preview()
                path.unlink()
                moved.rename(path)
        marker = self.root / "executed"
        self.git(self.work, "config", "core.fsmonitor", f"touch {marker}")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "configuration"):
            self.preview()
        self.assertFalse(marker.exists())
        self.git(self.work, "config", "--unset", "core.fsmonitor")
        alternates = self.work / ".git/objects/info/alternates"
        alternates.write_text(f"{self.primary / '.git/objects'}\n")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "metadata"):
            self.preview()
        alternates.unlink()
        (self.work / "platform/.venv_platform").symlink_to(self.primary)
        with self.assertRaisesRegex(closeout.CloseoutRefused, "symlink"):
            self.preview()

    def test_changed_preview_mount_busy_process_and_remote_drift_stop_apply(self) -> None:
        with self.assertRaises(closeout.CloseoutRefused):
            clone.closeout(self.items, apply=True)
        digest = self.preview()
        (self.work / "platform/__pycache__").mkdir()
        with self.assertRaisesRegex(closeout.CloseoutRefused, "preview changed"):
            self.apply(digest)
        generated = self.work / "platform/__pycache__/example.pyc"
        generated.write_bytes(b"first")
        digest = self.preview()
        generated.write_bytes(b"later")
        with self.assertRaisesRegex(closeout.CloseoutRefused, "preview changed"):
            self.apply(digest)
        with mock.patch.object(scratch, "_mountpoints", return_value={str(self.linked / "platform")}):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "mounted"):
                self.preview()
        self.busy.return_value = True
        with self.assertRaisesRegex(closeout.CloseoutRefused, "active"):
            self.preview()
        self.busy.return_value = False
        digest = self.preview()
        self.published.side_effect = [self.head, "f" * 40]
        with self.assertRaisesRegex(closeout.CloseoutRefused, "refresh"):
            self.apply(digest)
        self.assertEqual(set(self.root.iterdir()), {self.work, self.linked})

    def test_quarantine_race_preserves_target_and_linked_worktree(self) -> None:
        digest = self.preview()
        rename = scratch._rename_noreplace

        def inject(source: Path, destination: Path) -> None:
            rename(source, destination)
            if source == self.linked:
                (destination / "new").write_text("concurrent")

        with mock.patch.object(scratch, "_rename_noreplace", side_effect=inject):
            with self.assertRaisesRegex(closeout.CloseoutRefused, "quarantine"):
                self.apply(digest)
        self.assertEqual((self.linked / "new").read_text(), "concurrent")
        self.assertTrue((self.work / ".git").is_dir())


if __name__ == "__main__":
    unittest.main()
