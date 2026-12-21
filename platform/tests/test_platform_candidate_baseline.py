from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from types import SimpleNamespace

from tools import platform_candidate_acceptance_receipt as receipt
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
            baseline_gate_receipt=None, runtime_proof_file=None,
            receipt_output=root / "compatibility.json",
        )

    def _runtime_proof(self, root: Path, args) -> None:
        args.baseline_gate_receipt = root / "baseline-gate-receipt.json"
        args.runtime_proof_file = root / "runtime-proof.json"
        service_id_sha = "e" * 64
        runtime = {
            "schema_version": 1,
            "kind": "platform-candidate-baseline-runtime-compatibility",
            "status": "passed",
            "workflow_run_id": "789",
            "workflow_run_attempt": "1",
            "job_id": "baseline-candidate-acceptance",
            "database_name": "platformdb_test",
            "database_schema": "platform",
            "database_oid": 16384,
            "postgres_service_id_sha256": service_id_sha,
            "database_binding_sha256": "0" * 64,
            "baseline_acceptance_receipt_sha256": "0" * 64,
            "baseline_source_sha": args.baseline_source_sha,
            "baseline_archive_sha256": args.baseline_archive_sha256,
            "baseline_head": "revision_0002",
            "pre_migration_head": "revision_0002",
            "candidate_source_sha": args.candidate_source_sha,
            "candidate_archive_sha256": args.candidate_archive_sha256,
            "candidate_head": "revision_0003",
            "post_migration_head": "revision_0003",
            "candidate_migration_receipt_sha256": "a" * 64,
            "post_migration_acceptance_receipt_sha256": "b" * 64,
            "journey_report_sha256": "c" * 64,
            "cleanup_receipt_sha256": "d" * 64,
            "journeys": list(baseline.REQUIRED_JOURNEYS),
            "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
        }
        runtime["database_binding_sha256"] = baseline.compute_database_binding_sha256(
            workflow_run_id=runtime["workflow_run_id"],
            workflow_run_attempt=runtime["workflow_run_attempt"],
            job_id=runtime["job_id"],
            postgres_service_id_sha256=runtime["postgres_service_id_sha256"],
            database_name=runtime["database_name"],
            database_schema=runtime["database_schema"],
            database_oid=runtime["database_oid"],
        )
        gate = {
            "schema_version": 2,
            "kind": "platform-candidate-acceptance",
            "status": "passed",
            "source_sha": args.baseline_source_sha,
            "release_slug": args.baseline_release_slug,
            "artifact_sha256": args.baseline_archive_sha256,
            "outer_artifact_id": args.baseline_outer_artifact_id,
            "outer_artifact_digest": args.baseline_outer_artifact_digest,
            "workflow_run_id": "789",
            "workflow_run_attempt": "1",
            "classifier_run_id": "700",
            "classifier_run_attempt": "1",
            "security_provenance_digest": "f" * 64,
            "baseline_runtime_proof_digest": None,
            "public_source_id": "fixture-source",
            "public_fixture_manifest_sha256": "1" * 64,
            "journey_report_sha256": "2" * 64,
            "cleanup_receipt_sha256": "3" * 64,
            "journeys": list(baseline.REQUIRED_JOURNEYS),
            "test_counts": {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0},
            "checks": {key: "passed" for key in baseline.BASELINE_GATE_CHECKS},
            "database_binding_sha256": runtime["database_binding_sha256"],
            "database_oid": runtime["database_oid"],
        }
        gate_raw = (json.dumps(gate, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        args.baseline_gate_receipt.write_bytes(gate_raw)
        runtime["baseline_acceptance_receipt_sha256"] = hashlib.sha256(gate_raw).hexdigest()
        runtime_raw = (json.dumps(runtime, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
        args.runtime_proof_file.write_bytes(runtime_raw)

    def test_exact_release_and_migration_inventory_emit_closed_compatibility_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root)
            digest = baseline.run(args)
            raw = args.receipt_output.read_bytes()
            proof = json.loads(raw)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            self.assertEqual(proof["kind"], "platform-candidate-baseline-compatibility")
            self.assertEqual(proof["schema_version"], 1)
            self.assertNotIn("runtime", proof)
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

    def test_one_direct_child_requires_and_embeds_exact_runtime_proof(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            self._runtime_proof(root, args)
            digest = baseline.run(args)
            raw = args.receipt_output.read_bytes()
            proof = json.loads(raw)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)
            self.assertEqual(proof["schema_version"], 2)
            self.assertEqual(proof["alembic"]["baseline_head"], "revision_0002")
            self.assertEqual(proof["alembic"]["candidate_head"], "revision_0003")
            self.assertEqual(proof["alembic"]["revision_count"], 2)
            self.assertEqual(proof["alembic"]["candidate_revision_count"], 3)
            self.assertEqual(proof["alembic"]["added_revision"]["revision"], "revision_0003")
            self.assertEqual(proof["runtime"], json.loads(args.runtime_proof_file.read_bytes()))
            self.assertEqual(proof["runtime_proof_sha256"], hashlib.sha256(args.runtime_proof_file.read_bytes()).hexdigest())
            baseline_gate_receipt = json.loads(args.baseline_gate_receipt.read_bytes())
            receipt.validate_baseline_compatibility_value(
                proof, digest, baseline=proof["baseline"], candidate=proof["candidate"],
                baseline_receipt=baseline_gate_receipt,
                baseline_receipt_sha256=proof["runtime"]["baseline_acceptance_receipt_sha256"],
            )
            for path, invalid, stage in (
                (("alembic", "baseline_revisions_sha256"), {}, "alembic_binding_invalid"),
                (("alembic", "candidate_revisions_sha256"), [], "alembic_binding_invalid"),
                (("alembic", "added_revision", "sha256"), {}, "direct_child_invalid"),
                (("runtime", "journey_report_sha256"), [], "runtime_digest_invalid"),
                (("runtime", "baseline_source_sha"), {}, "runtime_identity_invalid"),
            ):
                malformed = json.loads(json.dumps(proof))
                target = malformed
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = invalid
                if path[0] == "runtime":
                    malformed["runtime_proof_sha256"] = hashlib.sha256(
                        receipt._json_bytes(malformed["runtime"])
                    ).hexdigest()
                malformed_digest = hashlib.sha256(receipt._json_bytes(malformed)).hexdigest()
                with self.subTest(path=path), self.assertRaisesRegex(receipt.ReceiptError, stage):
                    receipt.validate_baseline_compatibility_value(
                        malformed, malformed_digest,
                        baseline=malformed["baseline"], candidate=malformed["candidate"],
                        baseline_receipt=baseline_gate_receipt,
                        baseline_receipt_sha256=malformed["runtime"]["baseline_acceptance_receipt_sha256"],
                    )

    def test_baseline_gate_counts_require_zero_flaky_and_exact_five_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            self._runtime_proof(root, args)
            baseline.run(args)
            gate = json.loads(args.baseline_gate_receipt.read_bytes())
            runtime = json.loads(args.runtime_proof_file.read_bytes())

            for counts in (
                {"total": 10, "passed": 10, "failed": 0, "skipped": 0},
                {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 1},
                {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": False},
            ):
                invalid_gate = dict(gate)
                invalid_gate["test_counts"] = counts
                raw = (json.dumps(invalid_gate, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                args.baseline_gate_receipt.write_bytes(raw)
                invalid_runtime = dict(runtime)
                invalid_runtime["baseline_acceptance_receipt_sha256"] = hashlib.sha256(raw).hexdigest()
                args.runtime_proof_file.write_bytes(
                    (json.dumps(invalid_runtime, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
                )

                with self.subTest(counts=counts), self.assertRaisesRegex(
                    baseline.BaselineError, "exact pre-migration baseline receipt"
                ):
                    baseline.run(args)

    def test_one_direct_child_without_runtime_proof_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            args.runtime_proof_file = None
            args.baseline_gate_receipt = None
            with self.assertRaisesRegex(baseline.BaselineError, "runtime compatibility proof"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_one_direct_child_rejects_rewritten_baseline_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n# changed\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            self._runtime_proof(root, args)
            with self.assertRaisesRegex(baseline.BaselineError, "direct additive child"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_added_child_with_dependency_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": (
                    "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n"
                    "depends_on = 'revision_0001'\n"
                ),
            })
            self._runtime_proof(root, args)
            with self.assertRaisesRegex(baseline.BaselineError, "direct additive child"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_runtime_proof_must_bind_same_database_and_baseline_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            self._runtime_proof(root, args)
            runtime = json.loads(args.runtime_proof_file.read_bytes())
            runtime["database_oid"] += 1
            args.runtime_proof_file.write_text(
                json.dumps(runtime, sort_keys=True, separators=(",", ":")) + "\n", encoding="ascii"
            )
            with self.assertRaisesRegex(baseline.BaselineError, "database binding"):
                baseline.run(args)
            self.assertFalse(args.receipt_output.exists())

    def test_runtime_proof_rejects_changed_first_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0002'\n",
            })
            self._runtime_proof(root, args)
            args.baseline_gate_receipt.write_text("{}\n", encoding="ascii")
            with self.assertRaisesRegex(baseline.BaselineError, "pre-migration baseline receipt"):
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

    def test_revision_inventory_with_disconnected_cycle_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = self._args(root, candidate_revisions={
                "revision_0001": "revision = 'revision_0001'\ndown_revision = None\n",
                "revision_0002": "revision = 'revision_0002'\ndown_revision = 'revision_0001'\n",
                "revision_0003": "revision = 'revision_0003'\ndown_revision = 'revision_0004'\n",
                "revision_0004": "revision = 'revision_0004'\ndown_revision = 'revision_0003'\n",
            })
            with self.assertRaisesRegex(baseline.BaselineError, "outside its single head path"):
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
