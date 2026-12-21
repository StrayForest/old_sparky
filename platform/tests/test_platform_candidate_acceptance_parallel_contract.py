"""Pure contract tests for the sealed, parallel candidate acceptance lanes."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import zipfile

import yaml


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLATFORM_ROOT.parent
sys.path.insert(0, str(PLATFORM_ROOT / "tools"))

import platform_candidate_acceptance_handoff as handoff  # noqa: E402


WORKFLOW = REPO_ROOT / ".github/workflows/platform-production-deploy.yml"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _origin(
    *,
    source_sha: str,
    run_id: str,
    attempt: str,
    artifact_id: str,
    artifact_digest: str,
    manifest_source: str | None = None,
) -> tuple[dict[str, str], bytes]:
    slug = f"gha-{run_id}-{attempt}-{source_sha[:12]}"
    manifest = json.dumps(
        {"source_git_commit": manifest_source or source_sha, "release_slug": slug},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo(f"{slug}/RELEASE.json")
        member.size = len(manifest)
        member.mode = 0o600
        archive.addfile(member, io.BytesIO(manifest))
    archive_bytes = buffer.getvalue()
    return (
        {
            "source_sha": source_sha,
            "release_slug": slug,
            "artifact_sha256": _sha(archive_bytes),
            "release_json_sha256": _sha(manifest),
            "outer_artifact_id": artifact_id,
            "outer_artifact_digest": artifact_digest,
            "run_id": run_id,
            "run_attempt": attempt,
        },
        archive_bytes,
    )


def _fixture(root: Path, *, extra_member: bool = False, bad_candidate_manifest: bool = False):
    baseline, baseline_archive = _origin(
        source_sha="b" * 40,
        run_id="7",
        attempt="1",
        artifact_id="701",
        artifact_digest="sha256:" + "d" * 64,
    )
    candidate, candidate_archive = _origin(
        source_sha="a" * 40,
        run_id="900",
        attempt="2",
        artifact_id="902",
        artifact_digest="sha256:" + "e" * 64,
        manifest_source=("c" * 40 if bad_candidate_manifest else None),
    )
    origins = {"schema_version": 1, "baseline": baseline, "candidate": candidate}
    origins_output = json.dumps(origins, sort_keys=True, separators=(",", ":"))
    origins_path = root / "origins.json"
    origins_path.write_bytes((origins_output + "\n").encode("ascii"))
    zip_path = root / "handoff.zip"
    with zipfile.ZipFile(zip_path, "w", allowZip64=False, compression=zipfile.ZIP_STORED) as bundle:
        bundle.write(origins_path, "origins.json")
        bundle.writestr(f"{baseline['release_slug']}.tar.gz", baseline_archive)
        bundle.writestr(f"{candidate['release_slug']}.tar.gz", candidate_archive)
        if extra_member:
            bundle.writestr("unexpected.txt", b"extra")
    zip_digest = _sha(zip_path.read_bytes())
    metadata = {
        "id": 990,
        "name": "platform-candidate-acceptance-inputs-900-2",
        "expired": False,
        "digest": f"sha256:{zip_digest}",
        "size_in_bytes": zip_path.stat().st_size,
        "workflow_run": {
            "id": 900,
            "run_attempt": 2,
            "head_sha": "a" * 40,
            "head_branch": "dev",
        },
    }
    metadata_path = root / "metadata.json"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    return {
        "baseline": baseline,
        "candidate": candidate,
        "origins_output": origins_output,
        "zip_path": zip_path,
        "metadata_path": metadata_path,
        "metadata": metadata,
        "candidate_archive": candidate_archive,
    }


def _args(root: Path, fixture: dict[str, object]) -> object:
    return type(
        "Args",
        (),
        {
            "artifact_id": "990",
            "artifact_digest": fixture["metadata"]["digest"],
            "metadata": str(fixture["metadata_path"]),
            "zip": str(fixture["zip_path"]),
            "destination": str(root / "materialized"),
            "github_output": str(root / "github-output"),
            "run_id": "900",
            "attempt": "2",
            "target_sha": "a" * 40,
            "candidate_artifact_id": "902",
            "candidate_artifact_digest": "sha256:" + "e" * 64,
            "expected_origins": fixture["origins_output"],
        },
    )()


class CandidateAcceptanceHandoffHelperTests(unittest.TestCase):
    def test_pair_budget_preserves_both_existing_archive_caps(self) -> None:
        handoff._validate_bundle_size_budget(
            handoff.MAX_RELEASE_ARCHIVE_BYTES,
            handoff.MAX_RELEASE_ARCHIVE_BYTES,
            handoff.MAX_ORIGIN_DESCRIPTOR_BYTES,
            handoff.MAX_ARTIFACT_BYTES,
        )
        with self.assertRaises(handoff.HandoffError):
            handoff._validate_bundle_size_budget(
                handoff.MAX_RELEASE_ARCHIVE_BYTES + 1,
                handoff.MAX_RELEASE_ARCHIVE_BYTES,
                handoff.MAX_ORIGIN_DESCRIPTOR_BYTES,
                handoff.MAX_ARTIFACT_BYTES,
            )
        with self.assertRaises(handoff.HandoffError):
            handoff._validate_bundle_size_budget(
                handoff.MAX_RELEASE_ARCHIVE_BYTES,
                handoff.MAX_RELEASE_ARCHIVE_BYTES,
                handoff.MAX_ORIGIN_DESCRIPTOR_BYTES,
                handoff.MAX_ARTIFACT_BYTES + 1,
            )

    def test_exact_metadata_bundle_origins_and_archives_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            handoff.verify(_args(root, fixture))

            outputs = (root / "github-output").read_text(encoding="utf-8")
            self.assertIn("candidate_release_slug=gha-900-2-aaaaaaaaaaaa\n", outputs)
            self.assertIn(
                f"candidate_archive_sha256={fixture['candidate']['artifact_sha256']}\n",
                outputs,
            )
            self.assertEqual(
                (root / "materialized" / "gha-900-2-aaaaaaaaaaaa.tar.gz").read_bytes(),
                fixture["candidate_archive"],
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            args = _args(root, fixture)
            args.artifact_digest = fixture["metadata"]["digest"].removeprefix("sha256:")
            handoff.verify(args)

    def test_metadata_must_bind_exact_id_digest_attempt_source_and_expiry(self) -> None:
        mutations = (
            ("id", 991),
            ("id", True),
            ("name", "platform-candidate-acceptance-inputs-900-1"),
            ("digest", "sha256:" + "0" * 64),
            ("expired", True),
        )
        for field, value in mutations:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                fixture = _fixture(root)
                fixture["metadata"][field] = value
                fixture["metadata_path"].write_text(json.dumps(fixture["metadata"]), encoding="utf-8")
                with self.assertRaises(handoff.HandoffError):
                    handoff.verify(_args(root, fixture))

        for field, value in (
            ("id", 901),
            ("run_attempt", 3),
            ("head_sha", "c" * 40),
            ("head_branch", "main"),
        ):
            with self.subTest(workflow_run_field=field), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                fixture = _fixture(root)
                fixture["metadata"]["workflow_run"][field] = value
                fixture["metadata_path"].write_text(json.dumps(fixture["metadata"]), encoding="utf-8")
                with self.assertRaises(handoff.HandoffError):
                    handoff.verify(_args(root, fixture))

    def test_closed_bundle_and_trusted_origins_are_required(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root, extra_member=True)
            with self.assertRaises(handoff.HandoffError):
                handoff.verify(_args(root, fixture))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            args = _args(root, fixture)
            args.expected_origins = json.dumps({"schema_version": 1}, separators=(",", ":"))
            with self.assertRaises(handoff.HandoffError):
                handoff.verify(args)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            args = _args(root, fixture)
            args.candidate_artifact_id = "903"
            with self.assertRaises(handoff.HandoffError):
                handoff.verify(args)

        scalar_mutations = (
            ("artifact_id", "", "artifact_id_missing"),
            ("artifact_id", "0", "artifact_id_malformed"),
            ("artifact_digest", "", "artifact_digest_missing"),
            ("artifact_digest", "sha256:invalid", "artifact_digest_malformed"),
            ("run_id", "", "run_id_missing"),
            ("run_id", "0", "run_id_malformed"),
            ("attempt", "", "attempt_missing"),
            ("attempt", "0", "attempt_malformed"),
            ("target_sha", "", "target_sha_missing"),
            ("target_sha", "z" * 40, "target_sha_malformed"),
            ("candidate_artifact_id", "", "candidate_artifact_id_missing"),
            ("candidate_artifact_id", "0", "candidate_artifact_id_malformed"),
            ("candidate_artifact_digest", "", "candidate_artifact_digest_missing"),
            ("candidate_artifact_digest", "e" * 64, "candidate_artifact_digest_malformed"),
        )
        for field, value, reason in scalar_mutations:
            with self.subTest(field=field, reason=reason), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                fixture = _fixture(root)
                args = _args(root, fixture)
                setattr(args, field, value)
                with self.assertRaises(handoff.HandoffError) as caught:
                    handoff.verify(args)
                self.assertEqual(str(caught.exception), reason)

    def test_release_manifest_source_is_revalidated_after_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root, bad_candidate_manifest=True)
            with self.assertRaises(handoff.HandoffError):
                handoff.verify(_args(root, fixture))


class CandidateAcceptanceParallelWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        cls.jobs = cls.workflow["jobs"]

    @staticmethod
    def _step(job: dict[str, object], name: str) -> dict[str, object]:
        matches = [
            step for step in job.get("steps", [])
            if isinstance(step, dict) and step.get("name") == name
        ]
        if len(matches) != 1:
            raise AssertionError(f"expected exactly one step named {name!r}")
        return matches[0]

    def test_read_only_sealer_produces_attempt_bound_bundle(self) -> None:
        sealer = self.jobs["seal-candidate-acceptance-inputs"]
        self.assertEqual(sealer.get("services"), None)
        self.assertEqual(sealer["permissions"], {"actions": "read", "contents": "read"})
        self.assertIn("build-deploy-release", sealer["needs"])
        self.assertIn("build-release", sealer["needs"])
        self.assertIn("validate-active-baseline", sealer["needs"])
        self.assertIn("host-capability-preflight", sealer["needs"])
        sealer_if = str(sealer.get("if", ""))
        for required in (
            "inputs.mode == 'deploy'",
            "inputs.mode == 'recovery-deploy'",
            "inputs.mode == 'baseline-reconcile'",
            "inputs.no_backup_noop_only != true",
            "needs.validate-recovery-baseline.outputs.cumulative_no_op == 'true'",
            "needs.validate-active-baseline.outputs.cumulative_no_op == 'false'",
            "needs.validate-security-provenance.result == 'success'",
        ):
            self.assertIn(required, sealer_if)
        checkout = self._step(sealer, "Check out exact candidate source for the trusted sealer")
        self.assertEqual(checkout["with"]["ref"], "${{ github.sha }}")
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertIs(checkout["with"]["persist-credentials"], False)
        upload = self._step(sealer, "Upload authenticated E/P archive handoff")
        self.assertEqual(
            upload["with"]["name"],
            "platform-candidate-acceptance-inputs-${{ github.run_id }}-${{ github.run_attempt }}",
        )
        self.assertEqual(upload["with"]["retention-days"], 1)
        self.assertEqual(upload["with"]["compression-level"], 0)
        self.assertIn("origins.json", upload["with"]["path"])
        self.assertEqual(
            sealer["outputs"]["handoff_artifact_id"],
            "${{ steps.publish_acceptance_inputs.outputs.artifact-id }}",
        )
        self.assertEqual(
            sealer["outputs"]["handoff_artifact_digest"],
            "${{ steps.publish_acceptance_inputs.outputs.artifact-digest }}",
        )
        self.assertEqual(
            sealer["outputs"]["candidate_artifact_digest"],
            "${{ steps.candidate_artifact.outputs.outer_artifact_digest }}",
        )
        self.assertEqual(
            sealer["outputs"]["candidate_artifact_id"],
            "${{ inputs.mode == 'deploy' && needs.build-deploy-release.outputs.artifact_id || needs.build-release.outputs.artifact_id }}",
        )
        candidate_artifact = self._step(sealer, "Verify and safely materialize the exact release artifact")
        self.assertIn('outer_artifact_digest=sha256:%s', candidate_artifact["run"])
        seal = self._step(sealer, "Seal exact target and baseline archives for parallel acceptance")
        self.assertIn("2_000_000_000", seal["run"])
        self.assertIn("4_000_000_000 + 32_768", seal["run"])
        self.assertIn("def sha256_file(path):", seal["run"])
        self.assertNotIn("source.read_bytes()", seal["run"])

    def test_target_and_baseline_consume_the_same_handoff_independently(self) -> None:
        target = self.jobs["target-candidate-acceptance"]
        baseline = self.jobs["baseline-candidate-acceptance"]
        for role, job, other, expected_services in (
            ("target", target, "baseline-candidate-acceptance", {"postgres", "redis"}),
            (
                "baseline", baseline, "target-candidate-acceptance",
                {"postgres", "redis_baseline", "redis_post_migration"},
            ),
        ):
            with self.subTest(role=role):
                self.assertIn("seal-candidate-acceptance-inputs", job["needs"])
                self.assertNotIn(other, job["needs"])
                self.assertEqual(set(job["services"]), expected_services)
                step = self._step(
                    job,
                    f"Authenticate sealed inputs independently for {role} acceptance",
                )
                self.assertEqual(step.get("id"), "sealed_handoff" if role == "target" else "handoff")
                self.assertIn("platform_candidate_acceptance_handoff.py", step["run"])
                self.assertRegex(step["run"], r"platform_candidate_acceptance_handoff\.py\" verify")
                self.assertIn("--artifact-id", step["run"])
                self.assertIn("--artifact-digest", step["run"])
                self.assertIn("--expected-origins", step["run"])
                artifact_id_input = job.get("env", {}).get(
                    "INPUT_ARTIFACT_ID", step.get("env", {}).get("INPUT_ARTIFACT_ID", "")
                )
                self.assertIn(
                    "needs.seal-candidate-acceptance-inputs.outputs.handoff_artifact_id",
                    artifact_id_input,
                )
                self.assertEqual(
                    job["env"]["CANDIDATE_ARTIFACT_ID"],
                    "${{ needs.seal-candidate-acceptance-inputs.outputs.candidate_artifact_id }}",
                )
                self.assertEqual(
                    job["env"]["CANDIDATE_ARTIFACT_DIGEST"],
                    "${{ needs.seal-candidate-acceptance-inputs.outputs.candidate_artifact_digest }}",
                )
                if role == "target":
                    self.assertEqual(
                        step["env"]["INPUT_ARTIFACT_DIGEST"],
                        "${{ needs.seal-candidate-acceptance-inputs.outputs.handoff_artifact_digest }}",
                    )
                else:
                    self.assertEqual(
                        job["env"]["INPUT_ARTIFACT_DIGEST"],
                        "${{ needs.seal-candidate-acceptance-inputs.outputs.handoff_artifact_digest }}",
                    )
        # This is only an npm package-download cache. npm ci recreates the
        # integrity-checked node_modules tree separately in each job.
        target_node = self._step(target, "Set up locked browser runtime")
        baseline_node = self._step(baseline, "Set up locked browser runtime")
        expected_lock = "target-source/platform/apps/platform_web/package-lock.json"
        for setup in (target_node, baseline_node):
            self.assertEqual(setup["with"]["cache"], "npm")
            self.assertEqual(setup["with"]["cache-dependency-path"], expected_lock)
        target_npm = self._step(target, "Install candidate Node dependencies")
        baseline_npm = self._step(baseline, "Install baseline Node dependencies")
        self.assertIn("npm ci", target_npm["run"])
        self.assertIn("npm ci", baseline_npm["run"])
        target_browsers = self._step(target, "Install candidate Playwright browsers and OS dependencies")
        baseline_browsers = self._step(baseline, "Install baseline Playwright browsers and OS dependencies")
        target_browser_path = target_browsers["env"]["PLAYWRIGHT_BROWSERS_PATH"]
        baseline_browser_path = baseline_browsers["env"]["PLAYWRIGHT_BROWSERS_PATH"]
        self.assertIn("platform-candidate-playwright-browsers", target_browser_path)
        self.assertIn("platform-baseline-playwright-browsers", baseline_browser_path)
        self.assertNotEqual(target_browser_path, baseline_browser_path)
        aggregate = self.jobs["candidate-acceptance"]
        self.assertIn("target-candidate-acceptance", aggregate["needs"])
        self.assertIn("baseline-candidate-acceptance", aggregate["needs"])
        aggregate_if = str(aggregate.get("if", ""))
        self.assertIn("needs.target-candidate-acceptance.result == 'success'", aggregate_if)
        self.assertIn("needs.baseline-candidate-acceptance.result == 'success'", aggregate_if)
        production = self.jobs["production"]
        self.assertIn("candidate-acceptance", production["needs"])
        self.assertIn("needs.candidate-acceptance.result == 'success'", str(production.get("if", "")))

    def test_target_gate_consumes_the_extracted_sealed_candidate_archive(self) -> None:
        target = self.jobs["target-candidate-acceptance"]
        gate = self._step(target, "Run full journeys against the immutable candidate artifact")
        self.assertIn("steps.sealed_handoff.outputs.candidate_archive_path", gate["env"]["PLATFORM_CANDIDATE_ARCHIVE_PATH"])
        self.assertIn("steps.sealed_handoff.outputs.candidate_archive_sha256", gate["env"]["PLATFORM_CANDIDATE_ARCHIVE_SHA256"])
        self.assertIn("steps.sealed_handoff.outputs.candidate_outer_artifact_digest", gate["env"]["PLATFORM_CANDIDATE_ARTIFACT_DIGEST"])
        baseline = self.jobs["baseline-candidate-acceptance"]
        self.assertIn("steps.handoff.outputs.baseline_archive_path", str(baseline))
        self.assertIn("Prove exact E and P single-head Alembic inventory compatibility", str(baseline))


if __name__ == "__main__":
    unittest.main()
