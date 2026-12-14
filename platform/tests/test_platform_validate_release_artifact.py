from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

from tests import platform_chromium_sandbox_fixture as chromium_sandbox_fixture
from tools import platform_build_live_qa_runtime
from tools import platform_validate_release_artifact as validator
from tools import platform_live_qa_guard
from tools import platform_live_qa_runtime_install
from tools import platform_live_user_qa_dispatch
from tools import platform_safe_env_exec
from tools import platform_release_artifact_size_projection as size_projection


REPO_ROOT = Path(__file__).resolve().parents[2]
VALIDATOR_SCRIPT = REPO_ROOT / "platform/tools/platform_validate_release_artifact.py"
RELEASE_REF = "artifact-test"
BUILT_AT = "20260811T120000Z"
RELEASE_SLUG = f"{RELEASE_REF}-{BUILT_AT}"


def release_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "artifact_format_version": 1,
        "release_slug": RELEASE_SLUG,
        "built_at_utc": BUILT_AT,
        "release_ref": RELEASE_REF,
        "source_git_commit": "a" * 40,
        "python_requirements_file": "requirements-platform.txt",
        "python_lock_file": "requirements-platform.lock.txt",
        "python_freeze_file": "requirements-platform.freeze.txt",
        "python_wheelhouse_dir": "wheelhouse",
        "python_wheelhouse_manifest_file": "wheelhouse/WHEELHOUSE.sha256",
        "web_package_lock_file": "apps/platform_web/package-lock.json",
        "web_build_id": "safe-build-id_123",
        "node_version": validator.PINNED_NODE_VERSION,
        "npm_version": validator.PINNED_NPM_VERSION,
    }
    payload.update(overrides)
    return payload


class ArchiveBuilder:
    def __init__(
        self, artifact: Path, payload: dict[str, object] | None = None
    ) -> None:
        self.artifact = artifact
        self.entries: list[tuple[tarfile.TarInfo, bytes | None]] = []
        self.add_directory(RELEASE_SLUG)
        self.add_file(
            f"{RELEASE_SLUG}/RELEASE.json",
            json.dumps(payload or release_payload(), sort_keys=True).encode() + b"\n",
            mode=0o444,
        )
        self.add_file(f"{RELEASE_SLUG}/.env.platform.example", b"EXAMPLE=value\n")
        self.add_file(f"{RELEASE_SLUG}/requirements-platform.txt", b"pip==26.1.2\n")
        self.add_file(
            f"{RELEASE_SLUG}/requirements-platform.lock.txt",
            b"pip==26.1.2\n",
        )
        self.add_file(
            f"{RELEASE_SLUG}/requirements-platform.freeze.txt",
            b"pip==26.1.2\n",
            mode=0o444,
        )
        self.add_directory(f"{RELEASE_SLUG}/wheelhouse", mode=0o555)
        self.add_file(
            f"{RELEASE_SLUG}/wheelhouse/WHEELHOUSE.sha256",
            b"0" * 64 + b"  pip-26.1.2-py3-none-any.whl\n",
            mode=0o444,
        )
        self.add_file(
            f"{RELEASE_SLUG}/wheelhouse/pip-26.1.2-py3-none-any.whl",
            b"wheel",
            mode=0o444,
        )
        for directory in (
            "apps",
            "apps/platform_web",
            "apps/platform_web/.next",
            "apps/platform_web/.next/standalone",
            "apps/platform_web/.next/standalone/.next",
            "apps/platform_web/.next/standalone/.next/static",
        ):
            self.add_directory(f"{RELEASE_SLUG}/{directory}")
        self.add_file(f"{RELEASE_SLUG}/apps/platform_web/package-lock.json", b"{}\n")
        self.add_file(
            f"{RELEASE_SLUG}/apps/platform_web/.next/standalone/server.js",
            b"console.log('ok');\n",
        )
        self.add_directory(f"{RELEASE_SLUG}/tools")
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_nginx_error_summary.py",
            b"#!/usr/bin/env python3\nprint('nginx summary')\n",
        )
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_web_runtime_diagnostics_summary.py",
            b"#!/usr/bin/env python3\nprint('web summary')\n",
        )
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_storage_evidence_summary.py",
            b"#!/usr/bin/env python3\nprint('storage summary')\n",
        )
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_media_migration_diagnostics_summary.py",
            b"#!/usr/bin/env python3\nprint('media migration summary')\n",
        )
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_tournament_list_read_model_recovery.py",
            b"from pathlib import Path\n",
            mode=0o644,
        )
        self.add_file(
            f"{RELEASE_SLUG}/tools/platform_release_migration_guard.py",
            b"from pathlib import Path\n",
            mode=0o644,
        )
        for directory in (
            "deploy",
            "deploy/journald",
            "deploy/rsyslog",
            "deploy/logrotate",
        ):
            self.add_directory(f"{RELEASE_SLUG}/{directory}")
        for relative in validator.REQUIRED_DEPLOY_INSTALL_FILES:
            self.add_file(
                f"{RELEASE_SLUG}/{relative}",
                b"# required release deploy source fixture\n",
                mode=0o644,
            )
        self._add_liveqa_runtime()

    def _add_liveqa_runtime(self) -> None:
        """Add the minimum digest-bound runtime required by current artifacts."""

        runtime = f"{RELEASE_SLUG}/liveqa-runtime"
        directories = (
            runtime,
            f"{runtime}/node",
            f"{runtime}/node/bin",
            f"{runtime}/web",
            f"{runtime}/web/tests",
            f"{runtime}/web/tests/smoke",
            f"{runtime}/web/tests/support",
            f"{runtime}/web/node_modules",
            f"{runtime}/web/node_modules/@playwright",
            f"{runtime}/web/node_modules/@playwright/test",
            f"{runtime}/web/node_modules/playwright",
            f"{runtime}/web/node_modules/playwright-core",
            f"{runtime}/browsers",
            f"{runtime}/browsers/chromium-1228",
            f"{runtime}/browsers/chromium-1228/chrome-linux64",
            f"{runtime}/browsers/chromium-1228/chrome-linux64/resources",
            f"{runtime}/browsers/chromium-1228/chrome-linux64/resources/accessibility",
            f"{runtime}/browsers/chromium_headless_shell-1228",
            f"{runtime}/browsers/webkit-2311",
            f"{runtime}/browsers/ffmpeg-1011",
        )
        for directory in directories:
            self.add_directory(directory, mode=0o555)
        files: dict[str, bytes] = {
            "node/bin/node": b"node\n",
            "web/package-lock.json": b"{}\n",
            "web/playwright.live.config.ts": b"export default {};\n",
            "web/tests/smoke/live-launch.spec.ts": (
                b'import { patchAcceptanceIssues } from "../support/patch-acceptance";\n'
                b'import { collectLiveImageInventory } from "../support/live-image-inventory";\n'
                b"void patchAcceptanceIssues;\n"
                b"void collectLiveImageInventory;\n"
                b"test('launch', () => {});\n"
            ),
            "web/tests/smoke/live-user-journey.spec.ts": (
                b'import { createLiveUserBrowserGateCapture } from '
                b'"../support/live-user-browser-gate";\n'
                b"void createLiveUserBrowserGateCapture;\n"
                b"test('live', () => {});\n"
            ),
            "web/tests/support/live-qa-origin.ts": b"export {};\n",
            "web/tests/support/live-qa-sandbox.ts": b"export {};\n",
            "web/tests/support/live-count-reporter.cjs": (
                REPO_ROOT
                / "platform/apps/platform_web/tests/support/live-count-reporter.cjs"
            ).read_bytes(),
            "web/tests/support/patch-acceptance.ts": (
                REPO_ROOT
                / "platform/apps/platform_web/tests/support/patch-acceptance.ts"
            ).read_bytes(),
            "web/tests/support/live-image-inventory.ts": (
                REPO_ROOT
                / "platform/apps/platform_web/tests/support/live-image-inventory.ts"
            ).read_bytes(),
            "web/tests/support/live-user-browser-gate.ts": (
                REPO_ROOT
                / "platform/apps/platform_web/tests/support/live-user-browser-gate.ts"
            ).read_bytes(),
            "web/tests/support/live-engine-preflight.cjs": (
                REPO_ROOT
                / "platform/apps/platform_web/tests/support/live-engine-preflight.cjs"
            ).read_bytes(),
            "web/node_modules/@playwright/test/package.json": b'{"name":"@playwright/test"}\n',
            "web/node_modules/playwright/package.json": b'{"name":"playwright"}\n',
            "web/node_modules/playwright-core/package.json": b'{"name":"playwright-core"}\n',
            "browsers/chromium-1228/chrome-linux64/resources.pak": b"pak\n",
            "browsers/chromium-1228/chrome-linux64/resources/accessibility/ax": b"ax\n",
        }
        for relative, content in files.items():
            self.add_file(f"{runtime}/{relative}", content, mode=0o555 if relative == "node/bin/node" else 0o444)
        self.add_file(
            f"{runtime}/browsers/chromium-1228/chrome-linux64/chrome_sandbox",
            chromium_sandbox_fixture.read_bytes(),
            mode=0o4755,
        )

    def add_directory(self, name: str, *, mode: int = 0o755) -> tarfile.TarInfo:
        member = tarfile.TarInfo(name)
        member.type = tarfile.DIRTYPE
        member.mode = mode
        member.uid = member.gid = 0
        self.entries.append((member, None))
        return member

    def add_file(
        self, name: str, content: bytes, *, mode: int = 0o644
    ) -> tarfile.TarInfo:
        member = tarfile.TarInfo(name)
        member.type = tarfile.REGTYPE
        member.mode = mode
        member.uid = member.gid = 0
        member.size = len(content)
        self.entries.append((member, content))
        return member

    def add_symlink(self, name: str, linkname: str) -> tarfile.TarInfo:
        member = tarfile.TarInfo(name)
        member.type = tarfile.SYMTYPE
        member.mode = 0o777
        member.uid = member.gid = 0
        member.linkname = linkname
        self.entries.append((member, None))
        return member

    def replace_liveqa_runtime(self, source: Path) -> None:
        runtime_prefix = f"{RELEASE_SLUG}/liveqa-runtime"
        self.entries = [
            (member, content)
            for member, content in self.entries
            if member.name != runtime_prefix
            and not member.name.startswith(f"{runtime_prefix}/")
        ]
        paths = [
            source,
            *sorted(
                source.rglob("*"),
                key=lambda path: PurePosixPath(
                    path.relative_to(source).as_posix()
                ).parts,
            ),
        ]
        for path in paths:
            relative_path = path.relative_to(source)
            relative = (
                relative_path.as_posix() if relative_path.parts else ""
            )
            name = f"{runtime_prefix}/{relative}" if relative else runtime_prefix
            metadata = path.lstat()
            mode = metadata.st_mode & 0o7777
            if path.is_dir():
                self.add_directory(name, mode=mode)
            elif path.is_file():
                self.add_file(name, path.read_bytes(), mode=mode)
            else:
                raise AssertionError(f"unexpected runtime fixture member: {path}")

    def write(self, *, regenerate_runtime_manifest: bool = True) -> Path:
        runtime_prefix = f"{RELEASE_SLUG}/liveqa-runtime/"
        if regenerate_runtime_manifest:
            digest = hashlib.sha256()
            files: dict[str, str] = {}
            runtime_entries = [
                (member, content)
                for member, content in self.entries
                if member.name.startswith(runtime_prefix)
                and not member.name.endswith("/runtime-manifest.json")
            ]
            for member, content in sorted(
                runtime_entries,
                key=lambda item: PurePosixPath(
                    item[0].name.removeprefix(runtime_prefix)
                ).parts,
            ):
                relative = member.name.removeprefix(runtime_prefix)
                digest.update(relative.encode() + b"\0")
                if member.isdir():
                    digest.update(b"d\0")
                else:
                    assert content is not None
                    file_digest = hashlib.sha256(content).hexdigest()
                    files[relative] = file_digest
                    digest.update(b"f\0" + bytes.fromhex(file_digest))
            manifest = {
                "version": 1,
                "node_version": validator.PINNED_NODE_VERSION,
                "package_lock_sha256": hashlib.sha256(b"{}\n").hexdigest(),
                "tree_sha256": digest.hexdigest(),
                "files": files,
            }
            self.add_file(
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json",
                json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
                + b"\n",
                mode=0o444,
            )
        with tarfile.open(self.artifact, "w:gz") as archive:
            for member, content in self.entries:
                archive.addfile(
                    member, None if content is None else io.BytesIO(content)
                )
        return self.artifact


class PlatformReleaseArtifactValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def write_checksum(self, artifact: Path, *, digest: str | None = None) -> Path:
        checksum = Path(f"{artifact}.sha256")
        checksum.write_text(
            f"{digest or hashlib.sha256(artifact.read_bytes()).hexdigest()}  {artifact.name}\n",
            encoding="ascii",
        )
        return checksum

    def _runtime_manifest_sized_archive(
        self, name: str, *, padding_count: int
    ) -> tuple[Path, int]:
        artifact = self.root / name
        builder = ArchiveBuilder(artifact)
        for index in range(padding_count):
            builder.add_file(
                f"{RELEASE_SLUG}/liveqa-runtime/browsers/chromium-1228/"
                f"chrome-linux64/manifest-padding-{index:04d}-{'x' * 210}",
                b"x",
            )
        builder.write()
        with tarfile.open(artifact, "r:gz") as archive:
            manifest = archive.getmember(
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json"
            )
            return artifact, manifest.size

    def test_size_projection_binds_same_repo_dev_pr_merge_parents(self) -> None:
        repository = self.root / "source"
        repository.mkdir()
        subprocess.run(
            ["/usr/bin/git", "init", "-b", "dev", str(repository)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        git_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.root),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Projection Fixture",
            "GIT_AUTHOR_EMAIL": "projection@example.invalid",
            "GIT_COMMITTER_NAME": "Projection Fixture",
            "GIT_COMMITTER_EMAIL": "projection@example.invalid",
        }

        def git(*arguments: str) -> str:
            result = subprocess.run(
                ["/usr/bin/git", "-C", str(repository), *arguments],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="ascii",
                env=git_env,
                timeout=10,
            )
            return result.stdout.strip()

        (repository / "source.txt").write_text("base\n", encoding="ascii")
        git("add", "source.txt")
        git("commit", "-m", "base")
        base_sha = git("rev-parse", "HEAD")
        git("switch", "-c", "change")
        (repository / "source.txt").write_text("head\n", encoding="ascii")
        git("commit", "-am", "head")
        head_sha = git("rev-parse", "HEAD")
        merge_sha = git("commit-tree", "HEAD^{tree}", "-p", base_sha, "-p", head_sha)
        git("update-ref", "refs/heads/dev", merge_sha)
        git("checkout", "--detach", merge_sha)

        event = size_projection._event_binding(
            event_type="pull_request",
            repository="StrayForest/old_sparky",
            tested_sha=merge_sha,
            run_id="123456789",
            run_attempt="1",
            pr_head_sha=head_sha,
            pr_base_sha=base_sha,
            pr_base_ref="dev",
            pr_head_repository="StrayForest/old_sparky",
            pr_base_repository="StrayForest/old_sparky",
            git_root=self.root,
        )
        self.assertEqual(event["tested_sha"], merge_sha)
        self.assertEqual(event["tested_tree_sha"], git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(event["pr_base_sha"], base_sha)
        self.assertEqual(event["pr_head_sha"], head_sha)
        self.assertIs(event["pr_same_repository"], True)
        self.assertEqual(event["workflow_run_id"], 123456789)
        self.assertEqual(event["workflow_run_attempt"], 1)

        push_event = size_projection._event_binding(
            event_type="push",
            repository="StrayForest/old_sparky",
            tested_sha=merge_sha,
            run_id="123456789",
            run_attempt="1",
            pr_head_sha=None,
            pr_base_sha=None,
            pr_base_ref=None,
            pr_head_repository=None,
            pr_base_repository=None,
            git_root=self.root,
        )
        for field in (
            "pr_head_sha",
            "pr_base_sha",
            "pr_base_ref",
            "pr_same_repository",
        ):
            self.assertIsNone(push_event[field])
        projection = size_projection._projection_document(
            source_sha=merge_sha,
            event=push_event,
            artifact_sha256="b" * 64,
            archive_file_bytes=100,
            archive_allocated_bytes=512,
            release_usage={"regular_bytes": 300, "allocated_bytes": 1024},
            bootstrap_usage={"regular_bytes": 80, "allocated_bytes": 512},
            release_liveqa_usage={"regular_bytes": 20, "allocated_bytes": 128},
            bootstrap_liveqa_usage={"regular_bytes": 10, "allocated_bytes": 64},
            free_before=4096,
            free_after=2048,
        )
        self.assertTrue(projection["evidence_only"])
        self.assertIs(projection["deployable"], False)
        self.assertEqual(projection["measurement_scope"], "builder_snapshot")
        self.assertEqual(projection["measurement_coexist_allocated_bytes"], 2048)
        self.assertIsNone(projection["pr_same_repository"])
        self.assertFalse(any("path" in key for key in projection))

        # Exercise the complete evidence path: bootstrap extraction is expected
        # to add the release child, changing directory timestamps while keeping
        # the original private directory object and security metadata intact.
        release_output = repository / "platform/dist/releases"
        release_output.mkdir(parents=True)
        artifact = release_output / f"{RELEASE_SLUG}.tar.gz"
        ArchiveBuilder(
            artifact,
            release_payload(source_git_commit=merge_sha),
        ).write()
        checksum = Path(f"{artifact}.sha256")
        artifact_sha256 = hashlib.sha256(artifact.read_bytes()).hexdigest()
        checksum.write_text(
            f"{artifact_sha256}  {artifact.name}\n", encoding="ascii"
        )
        validator.validate_archive(
            artifact,
            release_slug=RELEASE_SLUG,
            extract_to=release_output,
            expected_source_commit=merge_sha,
        )
        output = self.root / "size-projection.json"
        descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        complete = size_projection.project(
            measurement_root=self.root,
            release_slug=RELEASE_SLUG,
            source_sha=merge_sha,
            artifact_sha256=artifact_sha256,
            event_type="pull_request",
            repository="StrayForest/old_sparky",
            tested_sha=merge_sha,
            run_id="123456789",
            run_attempt="1",
            pr_head_sha=head_sha,
            pr_base_sha=base_sha,
            pr_base_ref="dev",
            pr_head_repository="StrayForest/old_sparky",
            pr_base_repository="StrayForest/old_sparky",
            output=output,
        )
        self.assertEqual(complete["artifact_sha256"], artifact_sha256)
        self.assertIs(complete["evidence_only"], True)
        self.assertIs(complete["deployable"], False)
        self.assertGreater(complete["bootstrap_allocated_bytes"], 0)
        self.assertEqual(json.loads(output.read_text()), complete)
        bound_root = self.root / "bootstrap-identity-fixture"
        bound_root.mkdir(mode=0o700)
        bound_identity = size_projection._stable_directory_identity(
            bound_root.lstat()
        )
        (bound_root / RELEASE_SLUG).mkdir()
        self.assertEqual(
            size_projection._stable_directory_identity(bound_root.lstat()),
            bound_identity,
        )
        moved_root = self.root / "bootstrap-identity-original"
        bound_root.rename(moved_root)
        bound_root.mkdir(mode=0o700)
        self.assertNotEqual(
            size_projection._stable_directory_identity(bound_root.lstat()),
            bound_identity,
        )
        bound_root.chmod(0o755)
        self.assertNotEqual(
            size_projection._stable_directory_identity(bound_root.lstat()),
            bound_identity,
        )
        with self.assertRaisesRegex(size_projection.ProjectionError, "projection"):
            size_projection._projection_document(
                source_sha=merge_sha,
                event={**push_event, "untrusted": "field"},
                artifact_sha256="b" * 64,
                archive_file_bytes=100,
                archive_allocated_bytes=512,
                release_usage={"regular_bytes": 300, "allocated_bytes": 1024},
                bootstrap_usage={"regular_bytes": 80, "allocated_bytes": 512},
                release_liveqa_usage={"regular_bytes": 20, "allocated_bytes": 128},
                bootstrap_liveqa_usage={"regular_bytes": 10, "allocated_bytes": 64},
                free_before=4096,
                free_after=2048,
            )

        with self.assertRaisesRegex(size_projection.ProjectionError, "binding"):
            size_projection._event_binding(
                event_type="pull_request",
                repository="StrayForest/old_sparky",
                tested_sha=merge_sha,
                run_id="123456789",
                run_attempt="1",
                pr_head_sha=base_sha,
                pr_base_sha=head_sha,
                pr_base_ref="dev",
                pr_head_repository="StrayForest/old_sparky",
                pr_base_repository="StrayForest/old_sparky",
                git_root=self.root,
            )
        with self.assertRaisesRegex(size_projection.ProjectionError, "binding"):
            size_projection._event_binding(
                event_type="pull_request",
                repository="StrayForest/old_sparky",
                tested_sha=merge_sha,
                run_id="123456789",
                run_attempt="1",
                pr_head_sha=head_sha,
                pr_base_sha=base_sha,
                pr_base_ref="dev",
                pr_head_repository="attacker/fork",
                pr_base_repository="attacker/fork",
                git_root=self.root,
            )
        with self.assertRaisesRegex(size_projection.ProjectionError, "binding"):
            size_projection._event_binding(
                event_type="push",
                repository="StrayForest/old_sparky",
                tested_sha=merge_sha,
                run_id="123456789",
                run_attempt="1",
                pr_head_sha=head_sha,
                pr_base_sha=base_sha,
                pr_base_ref="dev",
                pr_head_repository="StrayForest/old_sparky",
                pr_base_repository="StrayForest/old_sparky",
                git_root=self.root,
            )
        with self.assertRaisesRegex(size_projection.ProjectionError, "arguments"):
            size_projection._event_binding(
                event_type="pull_request",
                repository="StrayForest/old_sparky",
                tested_sha=merge_sha,
                run_id="0123",
                run_attempt="1",
                pr_head_sha=head_sha,
                pr_base_sha=base_sha,
                pr_base_ref="dev",
                pr_head_repository="StrayForest/old_sparky",
                pr_base_repository="StrayForest/old_sparky",
                git_root=self.root,
            )
        git("checkout", "--detach", head_sha)
        with self.assertRaisesRegex(size_projection.ProjectionError, "binding"):
            size_projection._event_binding(
                event_type="pull_request",
                repository="StrayForest/old_sparky",
                tested_sha=merge_sha,
                run_id="123456789",
                run_attempt="1",
                pr_head_sha=head_sha,
                pr_base_sha=base_sha,
                pr_base_ref="dev",
                pr_head_repository="StrayForest/old_sparky",
                pr_base_repository="StrayForest/old_sparky",
                git_root=self.root,
            )

    def _rewrite_archive(
        self,
        source: Path,
        destination: Path,
        replacements: dict[str, bytes],
    ) -> None:
        with (
            tarfile.open(source, "r:gz") as input_archive,
            tarfile.open(destination, "w:gz") as output_archive,
        ):
            for member in input_archive.getmembers():
                content: bytes | None = None
                if member.isfile():
                    extracted = input_archive.extractfile(member)
                    assert extracted is not None
                    content = extracted.read()
                    content = replacements.get(member.name, content)
                    member.size = len(content)
                output_archive.addfile(
                    member,
                    None if content is None else io.BytesIO(content),
                )

    def test_source_only_runtime_manifest_validates_component_reference(self) -> None:
        artifact = self.root / "source-only.tar.gz"
        builder = ArchiveBuilder(artifact)
        for browser, relative in (
            ("chromium_headless_shell-1228", "chrome-headless-shell"),
            ("webkit-2311", "browser"),
            ("ffmpeg-1011", "ffmpeg"),
        ):
            builder.add_file(
                f"{RELEASE_SLUG}/liveqa-runtime/browsers/{browser}/{relative}",
                f"{browser}\n".encode(),
                mode=0o555,
            )
        original = list(builder.entries)
        runtime_prefix = f"{RELEASE_SLUG}/liveqa-runtime/"
        engine_files: dict[str, str] = {}
        suite_files: dict[str, str] = {}
        retained: list[tuple[tarfile.TarInfo, bytes | None]] = []
        for member, content in original:
            if not member.name.startswith(runtime_prefix):
                retained.append((member, content))
                continue
            relative = member.name.removeprefix(runtime_prefix)
            if not relative or relative == "runtime-manifest.json":
                if relative != "runtime-manifest.json":
                    retained.append((member, content))
                continue
            engine_member = relative.startswith(("node/", "browsers/", "web/node_modules/"))
            if engine_member:
                if member.isfile():
                    assert content is not None
                    engine_files[relative] = hashlib.sha256(content).hexdigest()
                continue
            retained.append((member, content))
            if member.isfile():
                assert content is not None
                suite_files[relative] = hashlib.sha256(content).hexdigest()

        def map_digest(domain: bytes, files: dict[str, str]) -> str:
            digest = hashlib.sha256(domain)
            for relative, value in sorted(files.items()):
                digest.update(relative.encode("utf-8") + b"\0f\0")
                digest.update(bytes.fromhex(value))
            return digest.hexdigest()

        lock_sha = suite_files["web/package-lock.json"]
        node_version = validator.PINNED_NODE_VERSION
        manifest = {
            "version": 2,
            "node_version": node_version,
            "package_lock_sha256": lock_sha,
            "engine_tree_sha256": map_digest(
                b"oldsparky-liveqa-engine-v1\0"
                + node_version.encode("ascii")
                + b"\0"
                + lock_sha.encode("ascii")
                + b"\0",
                engine_files,
            ),
            "engine_files": engine_files,
            "suite_tree_sha256": map_digest(b"oldsparky-liveqa-suite-v1\0", suite_files),
            "suite_files": suite_files,
        }
        builder.entries = retained
        builder.add_file(
            f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json",
            json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n",
            mode=0o444,
        )
        builder.write(regenerate_runtime_manifest=False)
        validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

        # v3 preserves upstream browser alias topology in the source reference
        # while the source-only archive itself contains only the reviewed suite.
        engine_links = {
            "browsers/webkit-2311/alias": "browser",
            "browsers/webkit-2311/alias-chain": "alias",
        }
        manifest_v3 = {
            **manifest,
            "version": 3,
            "engine_links": engine_links,
            "engine_tree_sha256": validator._engine_reference_digest(
                engine_files,
                engine_links,
                node_version=node_version,
                package_lock_sha256=lock_sha,
            ),
        }
        v3_artifact = self.root / "source-only-v3.tar.gz"
        self._rewrite_archive(
            artifact,
            v3_artifact,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json": json.dumps(
                    manifest_v3, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            },
        )
        validator.validate_archive(v3_artifact, release_slug=RELEASE_SLUG)

        float_version_v3 = {**manifest_v3, "version": 3.0}
        float_version_artifact = self.root / "source-only-v3-float-version.tar.gz"
        self._rewrite_archive(
            v3_artifact,
            float_version_artifact,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json": json.dumps(
                    float_version_v3, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            },
        )
        with self.assertRaisesRegex(
            validator.ArtifactError, "liveqa-runtime manifest schema is invalid"
        ):
            validator.validate_archive(float_version_artifact, release_slug=RELEASE_SLUG)

        bad_v3 = dict(manifest_v3)
        bad_links = dict(engine_links)
        bad_links["browsers/webkit-2311/alias"] = "../../node/bin/node"
        bad_v3["engine_links"] = bad_links
        bad_v3["engine_tree_sha256"] = validator._engine_reference_digest(
            engine_files,
            bad_links,
            node_version=node_version,
            package_lock_sha256=lock_sha,
        )
        bad_v3_artifact = self.root / "source-only-v3-escape.tar.gz"
        self._rewrite_archive(
            v3_artifact,
            bad_v3_artifact,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json": json.dumps(
                    bad_v3, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            },
        )
        with self.assertRaisesRegex(validator.ArtifactError, "engine link escapes"):
            validator.validate_archive(bad_v3_artifact, release_slug=RELEASE_SLUG)

        conflict_v3 = dict(manifest_v3)
        conflict_links = dict(engine_links)
        conflict_links["browsers/webkit-2311/browser/child"] = "browser"
        conflict_v3["engine_links"] = conflict_links
        conflict_v3["engine_tree_sha256"] = validator._engine_reference_digest(
            engine_files,
            conflict_links,
            node_version=node_version,
            package_lock_sha256=lock_sha,
        )
        conflict_artifact = self.root / "source-only-v3-conflict.tar.gz"
        self._rewrite_archive(
            v3_artifact,
            conflict_artifact,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json": json.dumps(
                    conflict_v3, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            },
        )
        with self.assertRaisesRegex(validator.ArtifactError, "engine paths conflict"):
            validator.validate_archive(conflict_artifact, release_slug=RELEASE_SLUG)

        tampered = self.root / "source-only-bad-provider.tar.gz"
        manifest["engine_files"]["web/node_modules/playwright-core/package.json"] = "0" * 64
        self._rewrite_archive(
            artifact,
            tampered,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json": json.dumps(
                    manifest, sort_keys=True, separators=(",", ":")
                ).encode() + b"\n"
            },
        )
        with self.assertRaises(validator.ArtifactError):
            validator.validate_archive(tampered, release_slug=RELEASE_SLUG)

    def test_runtime_manifest_order_is_explicit_and_shared(self) -> None:
        names = ("resources/accessibility", "resources.pak")
        string_order = sorted(names)
        component_order = sorted(names, key=lambda name: PurePosixPath(name).parts)
        self.assertNotEqual(string_order, component_order)
        self.assertEqual(component_order, ["resources/accessibility", "resources.pak"])

        consumers = (
            platform_build_live_qa_runtime,
            platform_live_qa_runtime_install,
            validator,
        )
        for consumer in consumers:
            with self.subTest(consumer=consumer.__name__):
                for name in names:
                    self.assertEqual(
                        consumer._runtime_path_order_key(name),
                        PurePosixPath(name).parts,
                    )
                source = Path(consumer.__file__).read_text(encoding="utf-8")
                self.assertIn("PurePosixPath(relative).parts", source)

        engine_files = {
            "browsers/webkit-2311/resources/accessibility": "a" * 64,
            "browsers/webkit-2311/resources.pak": "b" * 64,
        }
        engine_links = {"browsers/webkit-2311/resources/alias": "../resources.pak"}
        digest_args = {
            "node_version": validator.PINNED_NODE_VERSION,
            "package_lock_sha256": "c" * 64,
        }
        expected_digest = platform_build_live_qa_runtime._engine_map_digest(
            engine_files, engine_links, **digest_args
        )
        self.assertEqual(
            platform_live_qa_runtime_install._engine_map_digest(
                engine_files, engine_links, **digest_args
            ),
            expected_digest,
        )
        self.assertEqual(
            validator._engine_reference_digest(
                engine_files, engine_links, **digest_args
            ),
            expected_digest,
        )

    def test_runtime_manifest_digest_rejects_content_or_digest_tampering(self) -> None:
        artifact = ArchiveBuilder(self.root / "untampered.tar.gz").write()
        manifest_name = f"{RELEASE_SLUG}/liveqa-runtime/runtime-manifest.json"

        historical_importless = ArchiveBuilder(
            self.root / "historical-importless.tar.gz"
        )
        launch_spec_name = (
            f"{RELEASE_SLUG}/liveqa-runtime/web/tests/smoke/live-launch.spec.ts"
        )
        user_journey_spec_name = (
            f"{RELEASE_SLUG}/liveqa-runtime/web/tests/smoke/live-user-journey.spec.ts"
        )
        helper_name = (
            f"{RELEASE_SLUG}/liveqa-runtime/"
            "web/tests/support/patch-acceptance.ts"
        )
        image_inventory_helper_name = (
            f"{RELEASE_SLUG}/liveqa-runtime/"
            "web/tests/support/live-image-inventory.ts"
        )
        user_browser_gate_helper_name = (
            f"{RELEASE_SLUG}/liveqa-runtime/"
            "web/tests/support/live-user-browser-gate.ts"
        )
        historical_launch_spec = b"test('historical launch', () => {});\n"
        historical_user_journey = b"test('historical user journey', () => {});\n"
        historical_importless.entries = [
            (member, content)
            for member, content in historical_importless.entries
            if member.name
            not in {
                helper_name,
                image_inventory_helper_name,
                user_browser_gate_helper_name,
            }
        ]
        for member, _content in historical_importless.entries:
            if member.name == launch_spec_name:
                member.size = len(historical_launch_spec)
            elif member.name == user_journey_spec_name:
                member.size = len(historical_user_journey)
        historical_importless.entries = [
            (
                member,
                historical_launch_spec
                if member.name == launch_spec_name
                else historical_user_journey
                if member.name == user_journey_spec_name
                else content,
            )
            for member, content in historical_importless.entries
        ]
        historical_artifact = historical_importless.write()
        accepted_historical = validator.validate_archive(
            historical_artifact,
            release_slug=RELEASE_SLUG,
        )
        self.assertEqual(accepted_historical["release_slug"], RELEASE_SLUG)

        missing_helper = ArchiveBuilder(self.root / "missing-patch-helper.tar.gz")
        missing_helper.entries = [
            (member, content)
            for member, content in missing_helper.entries
            if member.name != helper_name
        ]
        with self.assertRaisesRegex(
            validator.ArtifactError, "missing required file: web/tests/support/patch-acceptance.ts"
        ):
            validator.validate_archive(
                missing_helper.write(), release_slug=RELEASE_SLUG
            )

        missing_image_helper = ArchiveBuilder(self.root / "missing-image-helper.tar.gz")
        missing_image_helper.entries = [
            (member, content)
            for member, content in missing_image_helper.entries
            if member.name != image_inventory_helper_name
        ]
        with self.assertRaisesRegex(
            validator.ArtifactError,
            "missing required file: web/tests/support/live-image-inventory.ts",
        ):
            validator.validate_archive(
                missing_image_helper.write(), release_slug=RELEASE_SLUG
            )

        missing_user_browser_gate = ArchiveBuilder(
            self.root / "missing-user-browser-gate.tar.gz"
        )
        missing_user_browser_gate.entries = [
            (member, content)
            for member, content in missing_user_browser_gate.entries
            if member.name != user_browser_gate_helper_name
        ]
        with self.assertRaisesRegex(
            validator.ArtifactError,
            "missing required file: web/tests/support/live-user-browser-gate.ts",
        ):
            validator.validate_archive(
                missing_user_browser_gate.write(), release_slug=RELEASE_SLUG
            )

        with tarfile.open(artifact, "r:gz") as archive:
            manifest_member = archive.extractfile(manifest_name)
            assert manifest_member is not None
            manifest = json.loads(manifest_member.read())

        tampered_digest = self.root / "tampered-digest.tar.gz"
        manifest["tree_sha256"] = "0" * 64
        self._rewrite_archive(
            artifact,
            tampered_digest,
            {
                manifest_name: json.dumps(
                    manifest, sort_keys=True, separators=(",", ":")
                ).encode()
                + b"\n"
            },
        )
        with self.assertRaisesRegex(
            validator.ArtifactError, "content digest does not match"
        ):
            validator.validate_archive(tampered_digest, release_slug=RELEASE_SLUG)

        tampered_content = self.root / "tampered-content.tar.gz"
        self._rewrite_archive(
            artifact,
            tampered_content,
            {
                f"{RELEASE_SLUG}/liveqa-runtime/node/bin/node": b"tampered\n",
            },
        )
        with self.assertRaisesRegex(validator.ArtifactError, "content digest"):
            validator.validate_archive(tampered_content, release_slug=RELEASE_SLUG)

    def test_valid_archive_checksum_and_safe_extraction(self) -> None:
        sandbox = chromium_sandbox_fixture.read_bytes()
        self.assertEqual(len(sandbox), chromium_sandbox_fixture.EXPECTED_SIZE)
        self.assertEqual(
            hashlib.sha256(sandbox).hexdigest(),
            chromium_sandbox_fixture.EXPECTED_SHA256,
        )
        for size, digest in (
            (validator.LIVE_QA_SANDBOX_SIZE, validator.LIVE_QA_SANDBOX_SHA256),
            (
                platform_live_qa_guard.CHROMIUM_SANDBOX_SIZE,
                platform_live_qa_guard.CHROMIUM_SANDBOX_SHA256,
            ),
            (
                platform_live_qa_runtime_install.CHROMIUM_SANDBOX_SIZE,
                platform_live_qa_runtime_install.CHROMIUM_SANDBOX_SHA256,
            ),
            (
                platform_live_user_qa_dispatch.CHROMIUM_SANDBOX_SIZE,
                platform_live_user_qa_dispatch.CHROMIUM_SANDBOX_SHA256,
            ),
            (
                platform_safe_env_exec.LIVE_QA_SANDBOX_SIZE,
                platform_safe_env_exec.LIVE_QA_SANDBOX_SHA256,
            ),
        ):
            self.assertEqual(size, chromium_sandbox_fixture.EXPECTED_SIZE)
            self.assertEqual(digest, chromium_sandbox_fixture.EXPECTED_SHA256)
        artifact = self.root / f"{RELEASE_SLUG}.tar.gz"
        builder = ArchiveBuilder(artifact)
        builder.add_symlink(
            f"{RELEASE_SLUG}/server-link",
            "apps/platform_web/.next/standalone/server.js",
        )
        builder.write()
        checksum = self.write_checksum(artifact)
        extraction_root = self.root / "releases"
        extraction_root.mkdir()

        validator._checksum_contract(artifact, checksum)
        with tarfile.open(artifact, "r:gz") as archive:
            sandbox_member = archive.getmember(
                f"{RELEASE_SLUG}/{validator.LIVE_QA_SANDBOX_RELATIVE}"
            )
            self.assertEqual((sandbox_member.uid, sandbox_member.gid), (0, 0))
            self.assertEqual(sandbox_member.mode, 0o4755)
        payload = validator.validate_archive(
            artifact,
            release_slug=RELEASE_SLUG,
            extract_to=extraction_root,
        )

        release = extraction_root / RELEASE_SLUG
        self.assertEqual(payload["source_git_commit"], "a" * 40)
        self.assertEqual(
            (release / "server-link").resolve(),
            release / "apps/platform_web/.next/standalone/server.js",
        )
        self.assertEqual((release / "server-link").read_text(), "console.log('ok');\n")

    def test_bootstrap_extraction_omits_only_the_two_bulk_component_subtrees(
        self,
    ) -> None:
        artifact = self.root / f"{RELEASE_SLUG}-bootstrap.tar.gz"
        builder = ArchiveBuilder(artifact)
        builder.add_directory(f"{RELEASE_SLUG}/wheelhouseevil")
        builder.add_file(f"{RELEASE_SLUG}/wheelhouseevil/keep.txt", b"keep\n")
        builder.add_directory(
            f"{RELEASE_SLUG}/apps/platform_web/.next/standaloneevil"
        )
        builder.add_file(
            f"{RELEASE_SLUG}/apps/platform_web/.next/standaloneevil/keep.js",
            b"keep standalone prefix\n",
        )
        builder.add_file(
            f"{RELEASE_SLUG}/tools/platform_release_deploy.sh",
            b"#!/bin/bash\nexit 0\n",
            mode=0o755,
        )
        builder.add_file(
            f"{RELEASE_SLUG}/tools/platform_verify_venv_reuse.py",
            b"print('verified')\n",
            mode=0o444,
        )
        builder.add_file(
            f"{RELEASE_SLUG}/wheelhouse/extra.whl",
            b"wheel bytes\n",
            mode=0o444,
        )
        builder.add_file(
            f"{RELEASE_SLUG}/apps/platform_web/.next/standalone/.next/static/asset.js",
            b"static bytes\n",
        )
        builder.write()

        full_root = self.root / "full"
        bootstrap_root = self.root / "bootstrap"
        full_root.mkdir()
        bootstrap_root.mkdir()
        validator.validate_archive(
            artifact, release_slug=RELEASE_SLUG, extract_to=full_root
        )
        payload = validator.validate_archive(
            artifact,
            release_slug=RELEASE_SLUG,
            extract_bootstrap_to=bootstrap_root,
            expected_source_commit="a" * 40,
        )

        self.assertEqual(payload["source_git_commit"], "a" * 40)
        full_release = full_root / RELEASE_SLUG
        bootstrap_release = bootstrap_root / RELEASE_SLUG
        self.assertTrue((bootstrap_release / "RELEASE.json").is_file())
        self.assertTrue(
            (bootstrap_release / "tools/platform_verify_venv_reuse.py").is_file()
        )
        self.assertTrue((bootstrap_release / "wheelhouseevil/keep.txt").is_file())
        self.assertTrue(
            (
                bootstrap_release
                / "apps/platform_web/.next/standaloneevil/keep.js"
            ).is_file()
        )
        self.assertFalse((bootstrap_release / "wheelhouse").exists())
        self.assertFalse(
            (bootstrap_release / "apps/platform_web/.next/standalone").exists()
        )
        self.assertTrue((full_release / "wheelhouse/extra.whl").is_file())
        self.assertTrue(
            (
                full_release
                / "apps/platform_web/.next/standalone/.next/static/asset.js"
            ).is_file()
        )

        def retained_paths(root: Path) -> set[str]:
            return {
                path.relative_to(root).as_posix()
                for path in root.rglob("*")
                if not validator._is_bootstrap_excluded_member(
                    f"{RELEASE_SLUG}/{path.relative_to(root).as_posix()}",
                    release_slug=RELEASE_SLUG,
                )
            }

        expected_paths = retained_paths(full_release)
        actual_paths = retained_paths(bootstrap_release)
        self.assertEqual(actual_paths, expected_paths)
        for relative in sorted(expected_paths):
            full_path = full_release / relative
            bootstrap_path = bootstrap_release / relative
            full_stat = full_path.lstat()
            bootstrap_stat = bootstrap_path.lstat()
            self.assertEqual(full_stat.st_mode & 0o7777, bootstrap_stat.st_mode & 0o7777)
            self.assertEqual(
                (full_stat.st_mode & 0o170000), (bootstrap_stat.st_mode & 0o170000)
            )
            if full_path.is_symlink():
                self.assertEqual(os.readlink(full_path), os.readlink(bootstrap_path))
            elif full_path.is_file():
                self.assertEqual(full_path.read_bytes(), bootstrap_path.read_bytes())

    def test_bootstrap_validation_rejects_wrong_source_before_extraction(self) -> None:
        artifact = ArchiveBuilder(self.root / "wrong-source.tar.gz").write()
        bootstrap_root = self.root / "bootstrap"
        bootstrap_root.mkdir()

        with self.assertRaisesRegex(
            validator.ArtifactError, "source commit does not match"
        ):
            validator.validate_archive(
                artifact,
                release_slug=RELEASE_SLUG,
                extract_bootstrap_to=bootstrap_root,
                expected_source_commit="b" * 40,
            )

        self.assertFalse((bootstrap_root / RELEASE_SLUG).exists())

    def test_bootstrap_mode_still_rejects_invalid_members_in_excluded_subtrees(
        self,
    ) -> None:
        artifact = self.root / "unsafe-excluded-member.tar.gz"
        builder = ArchiveBuilder(artifact)
        builder.add_file(
            f"{RELEASE_SLUG}/wheelhouse/unchecked.whl",
            b"invalid mode must be checked before bootstrap filtering\n",
            mode=0o666,
        )
        builder.write()
        bootstrap_root = self.root / "bootstrap"
        bootstrap_root.mkdir()

        with self.assertRaisesRegex(
            validator.ArtifactError, "release archive contains unsafe permissions"
        ):
            validator.validate_archive(
                artifact,
                release_slug=RELEASE_SLUG,
                extract_bootstrap_to=bootstrap_root,
            )

        self.assertFalse((bootstrap_root / RELEASE_SLUG).exists())

    def test_runtime_manifest_may_exceed_release_json_bound_within_runtime_bound(
        self,
    ) -> None:
        artifact, manifest_size = self._runtime_manifest_sized_archive(
            "runtime-manifest-within-bound.tar.gz", padding_count=500
        )
        self.assertEqual(validator.MAX_RELEASE_JSON_BYTES, 64 * 1024)
        self.assertGreater(manifest_size, validator.MAX_RELEASE_JSON_BYTES)
        self.assertLessEqual(
            manifest_size, validator.MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES
        )
        validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_runtime_manifest_over_runtime_bound_is_rejected(self) -> None:
        artifact, manifest_size = self._runtime_manifest_sized_archive(
            "runtime-manifest-over-bound.tar.gz", padding_count=800
        )
        self.assertGreater(manifest_size, validator.MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES)
        with self.assertRaisesRegex(
            validator.ArtifactError, "liveqa-runtime manifest is too large"
        ):
            validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_manifest_reader_bounds_and_descriptor_contracts_are_partitioned(self) -> None:
        self.assertEqual(validator.MAX_RELEASE_JSON_BYTES, 64 * 1024)
        self.assertEqual(
            validator.MAX_LIVE_QA_RUNTIME_MANIFEST_BYTES,
            256 * 1024,
        )
        self.assertEqual(platform_safe_env_exec.MAX_RELEASE_JSON_BYTES, 64 * 1024)
        self.assertEqual(
            platform_safe_env_exec.MAX_ACTIVE_MANIFEST_BYTES,
            256 * 1024,
        )
        self.assertEqual(
            platform_live_qa_runtime_install.MAX_RELEASE_JSON_BYTES,
            64 * 1024,
        )
        self.assertEqual(
            platform_live_qa_runtime_install.MAX_RUNTIME_MANIFEST_BYTES,
            256 * 1024,
        )
        self.assertEqual(
            platform_live_qa_runtime_install.MAX_ACTIVE_MANIFEST_BYTES,
            256 * 1024,
        )
        self.assertEqual(
            platform_live_user_qa_dispatch.MAX_RELEASE_JSON_BYTES,
            64 * 1024,
        )
        self.assertEqual(
            platform_live_user_qa_dispatch.MAX_ACTIVE_MANIFEST_BYTES,
            256 * 1024,
        )
        safe_env_source = (
            REPO_ROOT / "platform/tools/platform_safe_env_exec.py"
        ).read_text(encoding="utf-8")
        installer_source = (
            REPO_ROOT / "platform/tools/platform_live_qa_runtime_install.py"
        ).read_text(encoding="utf-8")
        dispatch_source = (
            REPO_ROOT / "platform/tools/platform_live_user_qa_dispatch.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("LIVE_QA_ACTIVE_MANIFEST.read_text", safe_env_source)
        self.assertNotIn("manifest_path.read_text", installer_source)
        self.assertNotIn("ACTIVE_MANIFEST.read_text", installer_source)
        self.assertNotIn("release_json.read_text", installer_source)
        self.assertNotIn("ACTIVE_MANIFEST.read_text", dispatch_source)
        self.assertNotIn("release_json.read_text", dispatch_source)
        self.assertNotIn("BUNDLE.read_text", dispatch_source)
        for source in (safe_env_source, installer_source, dispatch_source):
            self.assertIn("O_NOFOLLOW", source)
            self.assertIn("os.fstat(descriptor)", source)

    def test_cli_checks_checksum_before_archive_parsing(self) -> None:
        artifact = self.root / f"{RELEASE_SLUG}.tar.gz"
        artifact.write_bytes(b"not a tar")
        checksum = self.write_checksum(artifact, digest="0" * 64)

        result = subprocess.run(
            [
                "/usr/bin/python3",
                "-I",
                str(VALIDATOR_SCRIPT),
                "--artifact",
                str(artifact),
                "--checksum",
                str(checksum),
                "--release-slug",
                RELEASE_SLUG,
            ],
            cwd=REPO_ROOT,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("checksum mismatch", result.stderr)
        self.assertNotIn("archive is invalid", result.stderr)

    def test_checksum_must_be_exactly_adjacent_and_name_the_basename(self) -> None:
        artifact = ArchiveBuilder(self.root / f"{RELEASE_SLUG}.tar.gz").write()
        self.write_checksum(artifact)
        other = self.root / "other.sha256"
        other.write_text(f"{'0' * 64}  {artifact.name}\n")

        with self.assertRaisesRegex(validator.ArtifactError, "not adjacent"):
            validator._checksum_contract(artifact, other)

        Path(f"{artifact}.sha256").write_text(
            f"{hashlib.sha256(artifact.read_bytes()).hexdigest()}  subdir/{artifact.name}\n"
        )
        with self.assertRaisesRegex(validator.ArtifactError, "adjacent sha256sum"):
            validator._checksum_contract(artifact, Path(f"{artifact}.sha256"))

    def test_non_canonical_archive_paths_are_rejected(self) -> None:
        unsafe_names = (
            "",
            f"{RELEASE_SLUG}//collision",
            f"{RELEASE_SLUG}/./collision",
            f"{RELEASE_SLUG}/../collision",
            f"/{RELEASE_SLUG}/collision",
            f"{RELEASE_SLUG}/bad\\name",
        )
        for index, unsafe_name in enumerate(unsafe_names):
            with self.subTest(name=unsafe_name):
                artifact = self.root / f"unsafe-{index}.tar.gz"
                builder = ArchiveBuilder(artifact)
                builder.add_file(unsafe_name, b"x")
                builder.write()
                with self.assertRaisesRegex(
                    validator.ArtifactError, "non-canonical path"
                ):
                    validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_duplicate_and_missing_parent_paths_are_rejected(self) -> None:
        duplicate = self.root / "duplicate.tar.gz"
        builder = ArchiveBuilder(duplicate)
        builder.add_file(f"{RELEASE_SLUG}/requirements-platform.txt", b"pip==26.1.2\n")
        builder.write()
        with self.assertRaisesRegex(validator.ArtifactError, "duplicate paths"):
            validator.validate_archive(duplicate, release_slug=RELEASE_SLUG)

        missing_parent = self.root / "missing-parent.tar.gz"
        builder = ArchiveBuilder(missing_parent)
        builder.add_file(f"{RELEASE_SLUG}/not-listed/child", b"x")
        builder.write()
        with self.assertRaisesRegex(validator.ArtifactError, "omits a parent"):
            validator.validate_archive(missing_parent, release_slug=RELEASE_SLUG)

    def test_only_safe_member_types_modes_and_ownership_are_allowed(self) -> None:
        cases = []

        def set_setuid(builder: ArchiveBuilder) -> None:
            builder.entries[-1][0].mode = 0o4755

        def set_world_writable(builder: ArchiveBuilder) -> None:
            builder.entries[-1][0].mode = 0o666

        def set_non_root(builder: ArchiveBuilder) -> None:
            builder.entries[-1][0].uid = 1000

        def set_type(builder: ArchiveBuilder, member_type: bytes) -> None:
            builder.entries[-1][0].type = member_type
            builder.entries[-1][0].size = 0
            builder.entries[-1] = (builder.entries[-1][0], None)

        cases.extend(
            (
                ("setuid", set_setuid),
                ("world-writable", set_world_writable),
                ("non-root", set_non_root),
                ("fifo", lambda builder: set_type(builder, tarfile.FIFOTYPE)),
                ("device", lambda builder: set_type(builder, tarfile.CHRTYPE)),
                ("hardlink", lambda builder: set_type(builder, tarfile.LNKTYPE)),
            )
        )
        for label, mutate in cases:
            with self.subTest(label=label):
                artifact = self.root / f"{label}.tar.gz"
                builder = ArchiveBuilder(artifact)
                builder.add_file(f"{RELEASE_SLUG}/{label}", b"x")
                mutate(builder)
                builder.write()
                with self.assertRaises(validator.ArtifactError):
                    validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_symlinks_must_be_canonical_contained_and_non_dangling(self) -> None:
        cases = (
            ("escape", "../../etc/passwd"),
            ("absolute", "/etc/passwd"),
            ("repeated", "apps//platform_web"),
            ("dangling", "missing"),
        )
        for label, target in cases:
            with self.subTest(label=label):
                artifact = self.root / f"link-{label}.tar.gz"
                builder = ArchiveBuilder(artifact)
                builder.add_symlink(f"{RELEASE_SLUG}/bad-link", target)
                builder.write()
                with self.assertRaises(validator.ArtifactError):
                    validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

        cycle = self.root / "link-cycle.tar.gz"
        builder = ArchiveBuilder(cycle)
        builder.add_symlink(f"{RELEASE_SLUG}/one", "two")
        builder.add_symlink(f"{RELEASE_SLUG}/two", "one")
        builder.write()
        with self.assertRaisesRegex(validator.ArtifactError, "cycle"):
            validator.validate_archive(cycle, release_slug=RELEASE_SLUG)

    def test_member_count_and_expanded_size_are_bounded(self) -> None:
        artifact = self.root / "bounded.tar.gz"
        ArchiveBuilder(artifact).write()
        with mock.patch.object(validator, "MAX_MEMBERS", 2):
            with self.assertRaisesRegex(validator.ArtifactError, "member-count"):
                validator.validate_archive(artifact, release_slug=RELEASE_SLUG)
        with mock.patch.object(validator, "MAX_EXPANDED_BYTES", 1):
            with self.assertRaisesRegex(validator.ArtifactError, "expanded size"):
                validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_release_json_has_an_exact_structural_contract(self) -> None:
        valid_evidence = {
            "schema": 1,
            "builder_allocated_bytes": 1024,
            "wheelhouse_expanded_bytes": 2048,
            "host_overhead_bytes": 128 * 1024 * 1024,
            "inputs_sha256": "a" * 64,
        }
        parsed = validator._parse_release_json(
            json.dumps(
                release_payload(python_venv_install_evidence=valid_evidence)
            ).encode(),
            release_slug=RELEASE_SLUG,
        )
        self.assertEqual(parsed["python_venv_install_evidence"], valid_evidence)
        self.assertNotIn(
            "python_venv_install_evidence",
            validator._parse_release_json(
                json.dumps(release_payload()).encode(), release_slug=RELEASE_SLUG
            ),
        )
        invalid_payloads = (
            {**release_payload(), "unexpected": True},
            release_payload(release_ref='bad"ref'),
            release_payload(built_at_utc="20261399T996099Z"),
            release_payload(release_slug="another-release"),
            release_payload(python_freeze_file="../freeze"),
            release_payload(runtime_layout={"app_dir": "/tmp"}),
            release_payload(node_version="26.3.0"),
            release_payload(npm_version="11.15.0"),
            release_payload(artifact_format_version=True),
            release_payload(python_venv_install_evidence=None),
            release_payload(python_venv_install_evidence=[]),
            release_payload(python_venv_install_evidence={**valid_evidence, "builder_allocated_bytes": True}),
            release_payload(python_venv_install_evidence={**valid_evidence, "wheelhouse_expanded_bytes": True}),
            release_payload(python_venv_install_evidence={**valid_evidence, "host_overhead_bytes": True}),
            release_payload(python_venv_install_evidence={**valid_evidence, "builder_allocated_bytes": -1}),
            release_payload(python_venv_install_evidence={**valid_evidence, "wheelhouse_expanded_bytes": 0}),
            release_payload(python_venv_install_evidence={**valid_evidence, "inputs_sha256": "A" * 64}),
            release_payload(python_venv_install_evidence={**valid_evidence, "inputs_sha256": "a" * 63}),
            release_payload(python_venv_install_evidence={**valid_evidence, "schema": True}),
            release_payload(
                python_venv_install_evidence={**valid_evidence, "inputs_sha256": "z" * 64}
            ),
            release_payload(
                python_venv_install_evidence={**valid_evidence, "host_overhead_bytes": 1}
            ),
            release_payload(
                python_venv_install_evidence={
                    key: value for key, value in valid_evidence.items() if key != "inputs_sha256"
                }
            ),
            release_payload(
                python_venv_install_evidence={**valid_evidence, "unexpected": 0}
            ),
            release_payload(
                python_venv_install_evidence={
                    **valid_evidence,
                    "builder_allocated_bytes": 1024 * 1024 * 1024 + 1,
                }
            ),
            release_payload(
                python_venv_install_evidence={
                    **valid_evidence,
                    "wheelhouse_expanded_bytes": 4 * 1024 * 1024 * 1024 + 1,
                }
            ),
        )
        for index, payload in enumerate(invalid_payloads):
            with self.subTest(index=index):
                artifact = self.root / f"metadata-{index}.tar.gz"
                ArchiveBuilder(artifact, payload).write()
                with self.assertRaises(validator.ArtifactError):
                    validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

        duplicate_keys = self.root / "metadata-duplicate-key.tar.gz"
        builder = ArchiveBuilder(duplicate_keys)
        release_name = f"{RELEASE_SLUG}/RELEASE.json"
        for index, (member, content) in enumerate(builder.entries):
            if member.name == release_name:
                assert content is not None
                duplicate = content.rstrip()[:-1] + b',"release_slug":"duplicate"}\n'
                member.size = len(duplicate)
                builder.entries[index] = (member, duplicate)
                break
        builder.write()
        with self.assertRaisesRegex(validator.ArtifactError, "duplicate keys"):
            validator.validate_archive(duplicate_keys, release_slug=RELEASE_SLUG)

        # The optional field is deployable only when bound to the exact archive
        # inputs. Historical archives continue to validate without it.
        input_names = (
            "requirements-platform.txt", "requirements-platform.lock.txt",
            "requirements-platform.freeze.txt", "wheelhouse/WHEELHOUSE.sha256",
        )
        artifact = self.root / "metadata-evidence-bound.tar.gz"
        builder = ArchiveBuilder(artifact)
        archive_inputs = {
            member.name: content for member, content in builder.entries
        }
        digest = hashlib.sha256(b"oldsparky-python-venv-inputs-v1\0")
        for relative in input_names:
            name = relative.encode("ascii")
            raw = archive_inputs[f"{RELEASE_SLUG}/{relative}"]
            assert raw is not None
            digest.update(len(name).to_bytes(2, "big"))
            digest.update(name)
            digest.update(len(raw).to_bytes(8, "big"))
            digest.update(raw)
        evidence = {**valid_evidence, "inputs_sha256": digest.hexdigest()}
        payload = release_payload(python_venv_install_evidence=evidence)
        ArchiveBuilder(artifact, payload).write()
        self.assertEqual(
            validator.validate_archive(artifact, release_slug=RELEASE_SLUG)[
                "python_venv_install_evidence"
            ], evidence,
        )
        for relative in input_names:
            with self.subTest(changed_input=relative):
                builder = ArchiveBuilder(artifact, payload)
                for index, (member, content) in enumerate(builder.entries):
                    if member.name == f"{RELEASE_SLUG}/{relative}":
                        assert content is not None
                        changed = content + b"# changed\n"
                        member.size = len(changed)
                        builder.entries[index] = (member, changed)
                        break
                builder.write()
                with self.assertRaisesRegex(validator.ArtifactError, "not bound"):
                    validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_canonical_dispatch_slug_is_source_bound_without_timestamp_suffix(self) -> None:
        canonical_slug = "gha-123456-2-aaaaaaaaaaaa"
        artifact = self.root / "canonical-dispatch.tar.gz"
        payload = release_payload(
            release_slug=canonical_slug,
            release_ref=canonical_slug,
        )
        builder = ArchiveBuilder(artifact, payload)
        old_prefix = f"{RELEASE_SLUG}/"
        builder.write()
        for member, _content in builder.entries:
            if member.name == RELEASE_SLUG:
                member.name = canonical_slug
            elif member.name.startswith(old_prefix):
                member.name = canonical_slug + member.name.removeprefix(RELEASE_SLUG)
        builder.write(regenerate_runtime_manifest=False)
        accepted = validator.validate_archive(artifact, release_slug=canonical_slug)
        self.assertEqual(accepted["release_slug"], canonical_slug)

        invalid_payload = {**payload, "release_ref": canonical_slug[:-1] + "b"}
        invalid_artifact = self.root / "canonical-dispatch-invalid.tar.gz"
        invalid_builder = ArchiveBuilder(invalid_artifact, invalid_payload)
        invalid_builder.write()
        for member, _content in invalid_builder.entries:
            if member.name == RELEASE_SLUG:
                member.name = canonical_slug
            elif member.name.startswith(old_prefix):
                member.name = canonical_slug + member.name.removeprefix(RELEASE_SLUG)
        invalid_builder.write(regenerate_runtime_manifest=False)
        with self.assertRaisesRegex(validator.ArtifactError, "identity|source-bound"):
            validator.validate_archive(invalid_artifact, release_slug=canonical_slug)

    def test_standalone_runtime_cache_is_not_allowed_in_immutable_artifact(self) -> None:
        artifact = self.root / "runtime-cache.tar.gz"
        builder = ArchiveBuilder(artifact)
        cache = f"{RELEASE_SLUG}/apps/platform_web/.next/standalone/.next/cache"
        builder.add_directory(cache)
        builder.add_file(f"{cache}/index", b"stale runtime state")
        builder.write()

        with self.assertRaisesRegex(validator.ArtifactError, "runtime cache"):
            validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_runtime_diagnostic_helpers_require_nonempty_tracked_content(self) -> None:
        for index, relative in enumerate(validator.REQUIRED_RUNTIME_DIAGNOSTIC_HELPERS):
            artifact = self.root / f"empty-runtime-helper-{index}.tar.gz"
            builder = ArchiveBuilder(artifact)
            helper_name = f"{RELEASE_SLUG}/{relative}"
            for entry_index, (member, content) in enumerate(builder.entries):
                if member.name == helper_name:
                    member.size = 0
                    builder.entries[entry_index] = (member, b"")
                    break
            else:  # pragma: no cover - ArchiveBuilder includes every helper.
                self.fail(f"fixture omitted {relative}")
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "helper content"):
                validator.validate_archive(artifact, release_slug=RELEASE_SLUG)

    def test_candidate_migration_helpers_are_required_regular_files_with_source_modes(self) -> None:
        for index, relative in enumerate(validator.REQUIRED_CANDIDATE_MIGRATION_HELPERS):
            missing = self.root / f"missing-candidate-migration-helper-{index}.tar.gz"
            builder = ArchiveBuilder(missing)
            member_name = f"{RELEASE_SLUG}/{relative}"
            builder.entries = [
                entry for entry in builder.entries if entry[0].name != member_name
            ]
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "missing required file"):
                validator.validate_archive(missing, release_slug=RELEASE_SLUG)

            empty = self.root / f"empty-candidate-migration-helper-{index}.tar.gz"
            builder = ArchiveBuilder(empty)
            for entry_index, (member, _content) in enumerate(builder.entries):
                if member.name == member_name:
                    member.size = 0
                    builder.entries[entry_index] = (member, b"")
                    break
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "missing required helper content"):
                validator.validate_archive(empty, release_slug=RELEASE_SLUG)

            wrong_mode = self.root / f"wrong-mode-candidate-migration-helper-{index}.tar.gz"
            builder = ArchiveBuilder(wrong_mode)
            for member, _content in builder.entries:
                if member.name == member_name:
                    member.mode = 0o755
                    break
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "candidate migration helper mode"):
                validator.validate_archive(wrong_mode, release_slug=RELEASE_SLUG)

            symlink = self.root / f"symlink-candidate-migration-helper-{index}.tar.gz"
            builder = ArchiveBuilder(symlink)
            builder.entries = [
                entry for entry in builder.entries if entry[0].name != member_name
            ]
            target_helper = next(
                path for path in validator.REQUIRED_CANDIDATE_MIGRATION_HELPERS
                if path != relative
            )
            builder.add_symlink(member_name, Path(target_helper).name)
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "missing required file"):
                validator.validate_archive(symlink, release_slug=RELEASE_SLUG)

    def test_deploy_installer_sources_are_required_nonempty_regular_mode_0644(self) -> None:
        for index, relative in enumerate(validator.REQUIRED_DEPLOY_INSTALL_FILES):
            member_name = f"{RELEASE_SLUG}/{relative}"
            missing = self.root / f"missing-deploy-source-{index}.tar.gz"
            builder = ArchiveBuilder(missing)
            builder.entries = [
                entry for entry in builder.entries if entry[0].name != member_name
            ]
            builder.write()
            with self.assertRaisesRegex(
                validator.ArtifactError,
                "missing required file|omits a parent directory",
            ):
                validator.validate_archive(missing, release_slug=RELEASE_SLUG)

            empty = self.root / f"empty-deploy-source-{index}.tar.gz"
            builder = ArchiveBuilder(empty)
            for entry_index, (member, _content) in enumerate(builder.entries):
                if member.name == member_name:
                    member.size = 0
                    builder.entries[entry_index] = (member, b"")
                    break
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "required deploy content"):
                validator.validate_archive(empty, release_slug=RELEASE_SLUG)

            wrong_mode = self.root / f"wrong-mode-deploy-source-{index}.tar.gz"
            builder = ArchiveBuilder(wrong_mode)
            for member, _content in builder.entries:
                if member.name == member_name:
                    member.mode = 0o755
                    break
            builder.write()
            with self.assertRaisesRegex(validator.ArtifactError, "release deploy source mode"):
                validator.validate_archive(wrong_mode, release_slug=RELEASE_SLUG)

    def test_rollback_state_is_reserved_for_the_installer(self) -> None:
        artifact = self.root / "rollback-state.tar.gz"
        builder = ArchiveBuilder(artifact)
        builder.add_directory(f"{RELEASE_SLUG}/.rollback", mode=0o700)
        builder.write()

        with self.assertRaisesRegex(validator.ArtifactError, "reserved rollback"):
            validator.validate_archive(artifact, release_slug=RELEASE_SLUG)


if __name__ == "__main__":
    unittest.main()
