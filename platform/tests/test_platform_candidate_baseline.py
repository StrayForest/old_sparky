from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from types import SimpleNamespace

from tools import platform_candidate_baseline as baseline


class CandidateBaselineTests(unittest.TestCase):
    def _archive(self, root: Path, slug: str, source: str, revisions: dict[str, str]) -> tuple[Path, str]:
        archive_path = root / f"{slug}.tar.gz"
        manifest = json.dumps({"release_slug": slug, "source_git_commit": source},
                              sort_keys=True).encode("ascii")
        with tarfile.open(archive_path, "w:gz") as archive:
            for name, payload in {
                f"{slug}/RELEASE.json": manifest,
                **{f"{slug}/alembic/versions/{revision}.py": content.encode("utf-8")
                   for revision, content in revisions.items()},
            }.items():
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                archive.addfile(member, __import__("io").BytesIO(payload))
        digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        return archive_path, digest

    def _args(self, root: Path, *, candidate_revisions: dict[str, str] | None = None):
        base_source = "a" * 40
        candidate_source = "b" * 40
        base_slug = f"gha-123-1-{base_source[:12]}"
        candidate_slug = f"gha-456-2-{candidate_source[:12]}"
        common = {
            "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
            "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
        }
        base_archive, base_digest = self._archive(root, base_slug, base_source, common)
        candidate_archive, candidate_digest = self._archive(
            root, candidate_slug, candidate_source, candidate_revisions or common)
        return SimpleNamespace(
            baseline_archive=base_archive, baseline_archive_sha256=base_digest,
            baseline_source_sha=base_source, baseline_release_slug=base_slug,
            baseline_outer_artifact_id="9001", baseline_outer_artifact_digest="sha256:" + "c" * 64,
            baseline_run_id="123", baseline_run_attempt="1",
            candidate_archive=candidate_archive, candidate_archive_sha256=candidate_digest,
            candidate_source_sha=candidate_source, candidate_release_slug=candidate_slug,
            candidate_outer_artifact_id="9002", candidate_outer_artifact_digest="sha256:" + "d" * 64,
            candidate_run_id="456", candidate_run_attempt="2",
            receipt_output=root / "compatibility.json",
        )

    def test_exact_release_and_migration_inventory_emit_closed_compatibility_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root)
            digest = baseline.run(args)
            raw = args.receipt_output.read_bytes()
            proof = json.loads(raw)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            self.assertEqual(proof["kind"], "platform-candidate-baseline-compatibility")
            self.assertEqual(proof["baseline"]["run_id"], "123")
            self.assertEqual(proof["candidate"]["run_id"], "456")
            self.assertEqual(proof["alembic"]["baseline_head"], "revision_0002")
            self.assertEqual(proof["alembic"]["baseline_revisions_sha256"],
                             proof["alembic"]["candidate_revisions_sha256"])
            self.assertEqual(proof["alembic"]["revision_count"], 2)

    def test_same_revision_ids_with_edited_migration_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n# edited\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
            })
            with self.assertRaisesRegex(baseline.BaselineError, "inventory differs"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_multiple_heads_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = None\n",
            })
            with self.assertRaisesRegex(baseline.BaselineError, "exactly one head"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_malformed_outer_provenance_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root)
            args.baseline_outer_artifact_digest = "sha256:missing"
            with self.assertRaisesRegex(baseline.BaselineError, "provenance metadata"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())


if __name__ == "__main__":
    unittest.main()
