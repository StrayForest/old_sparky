from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tools import platform_operator_storage_retention as retention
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


if __name__ == "__main__":
    unittest.main()
