from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from tools import platform_release_systemd_sidecar_disposition as sidecar

ROOT = Path(__file__).parents[2]


class P12InstalledToolsTests(unittest.TestCase):
    def _bundle(self, root: Path) -> tuple[Path, Path]:
        app = root / "platform"
        release = app / "releases" / sidecar.RELEASE_SLUG
        (release / "contracts").mkdir(parents=True)
        pin_source = ROOT / "platform/contracts/host_tools_pin.json"
        shutil.copyfile(pin_source, release / "contracts/host_tools_pin.json")
        os.chmod(release / "contracts/host_tools_pin.json", 0o644)
        generation = app / "shared/host-tools" / sidecar.PINNED_HOST_TOOLS_SHA
        generation.mkdir(parents=True)
        pin = json.loads(pin_source.read_text(encoding="ascii"))
        for item in pin["closure"]:
            source = ROOT / item["path"]
            target = generation / Path(item["path"]).name
            shutil.copyfile(source, target)
            # Provisioning installs every tool member executable, independent
            # of the source file's 0644/0755 mode.
            os.chmod(target, 0o555)
        (generation / "manifest.json").write_text("{}\n", encoding="ascii")
        (generation / "capabilities.txt").write_text("fixture\n", encoding="ascii")
        os.chmod(generation / "manifest.json", 0o444)
        os.chmod(generation / "capabilities.txt", 0o444)
        os.chmod(generation, 0o555)
        return app, generation

    def test_exact_pinned_bundle_resolves_installed_c19_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            app, generation = self._bundle(Path(temp))
            pin = json.loads((app / "releases" / sidecar.RELEASE_SLUG / "contracts" /
                              "host_tools_pin.json").read_text(encoding="ascii"))
            self.assertEqual(len(pin["closure"]), 43)
            self.assertEqual({item["mode"] for item in pin["closure"]}, {0o644, 0o755})
            self.assertEqual(
                {p.stat().st_mode & 0o777 for p in generation.iterdir()
                 if p.name not in {"manifest.json", "capabilities.txt"}},
                {0o555},
            )
            path = sidecar._verified_installed_candidate_receipt_for_owner(
                app, owner_uid=os.getuid(), owner_gid=os.getgid())
            self.assertEqual(path, generation / "platform_candidate_acceptance_receipt.py")
            self.assertTrue((generation / "platform_workflow_remote_dispatch.py").is_file())

    def test_modified_nested_dispatcher_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            app, generation = self._bundle(Path(temp))
            pin = json.loads((app / "releases" / sidecar.RELEASE_SLUG / "contracts" /
                              "host_tools_pin.json").read_text(encoding="ascii"))
            source_0644 = next(item for item in pin["closure"] if item["mode"] == 0o644)
            mode_target = generation / Path(source_0644["path"]).name
            self.assertEqual(mode_target.stat().st_mode & 0o777, 0o555)
            os.chmod(mode_target, 0o444)
            with self.assertRaises(sidecar.DispositionError) as caught:
                sidecar._verified_installed_candidate_receipt_for_owner(
                    app, owner_uid=os.getuid(), owner_gid=os.getgid())
            self.assertEqual(caught.exception.reason, "file_metadata")

            dispatcher = generation / "platform_workflow_remote_dispatch.py"
            os.chmod(dispatcher, 0o644)
            dispatcher.write_text("# altered\n", encoding="ascii")
            os.chmod(dispatcher, 0o555)
            with self.assertRaises(sidecar.DispositionError) as caught:
                sidecar._verified_installed_candidate_receipt_for_owner(
                    app, owner_uid=os.getuid(), owner_gid=os.getgid())
            self.assertEqual(caught.exception.reason, "file_digest")


if __name__ == "__main__":
    unittest.main()
