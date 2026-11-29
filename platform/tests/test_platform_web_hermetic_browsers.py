from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock

from tools import platform_web_hermetic_artifact as build_artifact
from tools import platform_web_hermetic_browsers as provisioner
from tools import platform_web_hermetic_timing as timing


class PlatformWebHermeticBrowserProvisioningTests(unittest.TestCase):
    def _fake_download(
        self,
        calls: list[tuple[str, str, int, str]],
        *,
        fail_on: str | None = None,
    ):
        expected_executables = {
            "chromium-1228": "chrome-linux64/chrome",
            "chromium_headless_shell-1228": (
                "chrome-headless-shell-linux64/chrome-headless-shell"
            ),
            "ffmpeg-1011": "ffmpeg-linux",
        }

        def download(
            url: str,
            checksum: str,
            byte_size: int,
            target: Path,
        ) -> None:
            calls.append((url, checksum, byte_size, target.name))
            target.mkdir(parents=True)
            if target.name == fail_on:
                (target / "partial-download").write_bytes(b"partial")
                raise provisioner.guard.PinnedArchiveError(target.name, "download")
            relative_executable = expected_executables.get(target.name)
            if relative_executable is not None:
                executable = target / relative_executable
                executable.parent.mkdir(parents=True, exist_ok=True)
                executable.write_bytes(b"pinned executable")
                executable.chmod(0o755)
            (target / "INSTALLATION_COMPLETE").touch(mode=0o644)

        return download

    def _prepared_build(self, root: Path) -> Path:
        prepared = root / "prepared"
        for directory in ("standalone", "static", "public"):
            (prepared / directory).mkdir(parents=True)
        (prepared / "standalone" / "server.js").write_text("server", encoding="utf-8")
        (prepared / "static" / "client.js").write_text("client", encoding="utf-8")
        (prepared / "public" / "mark.svg").write_text("asset", encoding="utf-8")
        return prepared

    def test_build_artifact_round_trip_binds_source_run_attempt_and_exact_roots(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self._prepared_build(root)
            bundle = root / "web-build.tar.gz"
            manifest = root / "web-build.json"
            extracted = root / "extracted"

            created = build_artifact.create_bundle(
                source,
                bundle,
                manifest,
                source_sha="a" * 40,
                run_id="123456",
                run_attempt="2",
            )
            self.assertEqual(created["kind"], build_artifact.KIND)
            self.assertEqual(created["run_attempt"], "2")
            self.assertEqual(set(json.loads(manifest.read_text(encoding="utf-8"))), {
                "schema", "kind", "source_sha", "run_id", "run_attempt",
                "bundle_sha256", "bundle_size_bytes",
            })
            build_artifact.verify_bundle(
                bundle,
                manifest,
                extracted,
                source_sha="a" * 40,
                run_id="123456",
                run_attempt="2",
            )
            self.assertEqual(
                {path.relative_to(extracted).as_posix() for path in extracted.rglob("*")},
                {
                    "standalone", "standalone/server.js", "static", "static/client.js",
                    "public", "public/mark.svg",
                },
            )
            self.assertEqual(
                (extracted / "standalone" / "server.js").read_text(encoding="utf-8"),
                "server",
            )

    def test_build_artifact_rejects_another_workflow_attempt_before_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / "web-build.tar.gz"
            manifest = root / "web-build.json"
            build_artifact.create_bundle(
                self._prepared_build(root),
                bundle,
                manifest,
                source_sha="b" * 40,
                run_id="123456",
                run_attempt="1",
            )
            with self.assertRaisesRegex(build_artifact.ArtifactError, "binding does not match"):
                build_artifact.verify_bundle(
                    bundle,
                    manifest,
                    root / "extracted",
                    source_sha="b" * 40,
                    run_id="123456",
                    run_attempt="2",
                )
            self.assertFalse((root / "extracted").exists())

    def test_build_artifact_rejects_traversal_even_with_matching_bundle_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bundle = root / "web-build.tar.gz"
            manifest_path = root / "web-build.json"
            identity = {
                "schema": build_artifact.SCHEMA,
                "kind": build_artifact.KIND,
                "source_sha": "c" * 40,
                "run_id": "654321",
                "run_attempt": "1",
            }
            with bundle.open("xb") as raw:
                with gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed:
                    with tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
                        info = tarfile.TarInfo("../outside.txt")
                        info.size = 1
                        archive.addfile(info, io.BytesIO(b"x"))
            payload = bundle.read_bytes()
            manifest_path.write_text(
                json.dumps({
                    **identity,
                    "bundle_sha256": hashlib.sha256(payload).hexdigest(),
                    "bundle_size_bytes": len(payload),
                }),
                encoding="utf-8",
            )
            destination = root / "extracted"
            with self.assertRaisesRegex(build_artifact.ArtifactError, "unsafe member path"):
                build_artifact.verify_bundle(
                    bundle,
                    manifest_path,
                    destination,
                    source_sha="c" * 40,
                    run_id="654321",
                    run_attempt="1",
                )
            self.assertFalse((root / "outside.txt").exists())
            self.assertFalse(destination.exists())

    def test_phase_timing_aggregate_requires_exact_bound_success_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.dict(
            "os.environ",
            {"GITHUB_SHA": "d" * 40, "GITHUB_RUN_ID": "123456", "GITHUB_RUN_ATTEMPT": "2"},
        ):
            root = Path(temporary)
            report_dir = root / "reports"
            report_dir.mkdir()
            identity = {"schema": 1, "source_sha": "d" * 40, "run_id": "123456", "run_attempt": "2"}
            for filename, phases in timing.REPORT_PHASES.items():
                (report_dir / filename).write_text(
                    json.dumps({
                        "identity": identity,
                        "phases": [
                            {"name": phase, "duration_ms": index + 1, "status": "success"}
                            for index, phase in enumerate(phases)
                        ],
                    }),
                    encoding="utf-8",
                )
            for filename, (shard, projects) in timing.SMOKE_REPORTS.items():
                (report_dir / filename).write_text(
                    json.dumps({
                        "schema": 1,
                        "identity": identity,
                        "shard": shard,
                        "expected_projects": list(projects),
                        "status": "success",
                        "expected_test_count": 4,
                        "executed_test_count": 4,
                        "test_id_digest": "e" * 64,
                        "projects": {
                            project: {"total": 2, "passed": 2, "skipped": 0, "failed": 0, "flaky": 0}
                            for project in projects
                        },
                    }),
                    encoding="utf-8",
                )
            output = root / "aggregate.json"
            timing.verify_aggregate(report_dir, output)
            aggregate = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(aggregate["identity"], identity)
            self.assertEqual(len(aggregate["phases_ms"]), 8)
            self.assertEqual(
                set(aggregate["smoke_projects"]),
                {"desktop", "mobile-layout", "wide-1300", "tablet-820"},
            )
            self.assertEqual(set(aggregate["smoke_shards"]), {"desktop-mobile", "wide-tablet"})

            rejected = root / "rejected.json"
            desktop_summary = report_dir / "smoke-summary-desktop-mobile.json"
            original_summary = desktop_summary.read_text(encoding="utf-8")
            desktop_summary.write_text('{"schema":1,"schema":1}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate fields"):
                timing.verify_aggregate(report_dir, rejected)
            desktop_summary.write_text(original_summary, encoding="utf-8")
            (report_dir / "timing-core.json").write_text(
                json.dumps({
                    "identity": {**identity, "run_attempt": "1"},
                    "phases": [{"name": phase, "duration_ms": 1, "status": "success"}
                               for phase in timing.REPORT_PHASES["timing-core.json"]],
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "binding does not match"):
                timing.verify_aggregate(report_dir, rejected)
            self.assertFalse(rejected.exists())
            (report_dir / "timing-core.json").write_text(
                json.dumps({
                    "identity": identity,
                    "phases": [
                        {"name": phase, "duration_ms": 1, "status": "success"}
                        for phase in timing.REPORT_PHASES["timing-core.json"]
                    ],
                }),
                encoding="utf-8",
            )
            (report_dir / "smoke-summary-wide-tablet.json").unlink()
            with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
                timing.verify_aggregate(report_dir, rejected)

    def test_provisioning_promotes_exact_chromium_headless_and_ffmpeg_inventory(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            web_root = root / "web"
            web_root.mkdir()
            output = root / "run" / "browsers"
            output.parent.mkdir()
            calls: list[tuple[str, str, int, str]] = []

            with (
                mock.patch.object(
                    provisioner.guard, "_assert_playwright_revision"
                ),
                mock.patch.object(
                    provisioner.guard,
                    "_download_pinned_zip",
                    side_effect=self._fake_download(calls),
                ),
            ):
                provisioner.provision(web_root, output)

            expected = [
                (url, checksum, byte_size, name)
                for name, url, checksum, byte_size in provisioner._selected_archives()
            ]
            self.assertEqual(calls, expected)
            archive_by_id = {
                name: (url, checksum, byte_size)
                for name, url, checksum, byte_size in provisioner.guard.PLAYWRIGHT_ARCHIVES
            }
            self.assertEqual(
                archive_by_id["webkit-2311"],
                (
                    "https://cdn.playwright.dev/builds/webkit/2311/webkit-ubuntu-24.04.zip",
                    "b15753f528e990ca941cbd6d0c61a5dac09abcf04cbd8969ea077f1901aeac92",
                    105_839_953,
                ),
            )
            self.assertEqual(
                archive_by_id["ffmpeg-1011"],
                (
                    "https://cdn.playwright.dev/builds/ffmpeg/1011/ffmpeg-linux.zip",
                    "ebc74fc5b94830176a3c2914ae96bd8bc7f6a91f4f33890230f84a172ee61ccc",
                    2_376_500,
                ),
            )
            self.assertEqual(
                {entry.name for entry in output.iterdir()},
                set(provisioner.HERMETIC_ARCHIVE_NAMES),
            )
            for relative in provisioner.EXPECTED_EXECUTABLES:
                executable = output / relative
                self.assertTrue(executable.is_file())
                self.assertEqual(executable.stat().st_mode & 0o777, 0o755)
            self.assertEqual(
                [entry.name for entry in output.parent.iterdir()], ["browsers"]
            )

    def test_failed_archive_leaves_no_partial_or_promoted_browser_root(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            web_root = root / "web"
            web_root.mkdir()
            output = root / "run" / "browsers"
            output.parent.mkdir()
            calls: list[tuple[str, str, int, str]] = []

            with (
                mock.patch.object(
                    provisioner.guard, "_assert_playwright_revision"
                ),
                mock.patch.object(
                    provisioner.guard,
                    "_download_pinned_zip",
                    side_effect=self._fake_download(
                        calls, fail_on="ffmpeg-1011"
                    ),
                ),
                self.assertRaisesRegex(
                    provisioner.guard.PinnedArchiveError,
                    "pinned browser archive validation failed",
                ),
            ):
                provisioner.provision(web_root, output)

            self.assertFalse(output.exists())
            self.assertFalse(output.is_symlink())
            self.assertEqual(tuple(output.parent.iterdir()), ())

            diagnostic = io.StringIO()
            with mock.patch.object(
                provisioner,
                "provision",
                side_effect=provisioner.guard.PinnedArchiveError(
                    "ffmpeg-1011", "download"
                ),
            ), mock.patch("sys.stderr", diagnostic):
                self.assertEqual(
                    provisioner.main(
                        ["--web-root", str(web_root), "--output", str(output)]
                    ),
                    1,
                )
            self.assertEqual(
                diagnostic.getvalue().strip(),
                "WEB_HERMETIC_BROWSERS status=failed stage=archive-download "
                "archive=ffmpeg-1011 failure=download",
            )

    def test_smoke_profile_provisions_only_pinned_chromium_archives(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            web_root = root / "web"
            web_root.mkdir()
            output = root / "run" / "browsers"
            output.parent.mkdir()
            calls: list[tuple[str, str, int, str]] = []

            with (
                mock.patch.object(provisioner.guard, "_assert_playwright_revision"),
                mock.patch.object(
                    provisioner.guard,
                    "_download_pinned_zip",
                    side_effect=self._fake_download(calls),
                ),
            ):
                provisioner.provision(web_root, output, profile="smoke")

            self.assertEqual([call[3] for call in calls], list(provisioner.SMOKE_ARCHIVE_NAMES))
            self.assertEqual({entry.name for entry in output.iterdir()}, set(provisioner.SMOKE_ARCHIVE_NAMES))
            self.assertFalse((output / "webkit-2311").exists())

    def test_concurrent_parent_promotion_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            web_root = root / "web"
            web_root.mkdir()
            output = root / "run" / "browsers"
            output.parent.mkdir()

            with (
                mock.patch.object(
                    provisioner.guard, "_assert_playwright_revision"
                ),
                provisioner._exclusive_output_parent(output.parent),
                self.assertRaisesRegex(
                    provisioner.guard.GuardError, "output parent is busy"
                ),
            ):
                provisioner.provision(web_root, output)


if __name__ == "__main__":
    unittest.main()
