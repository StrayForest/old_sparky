"""Pure contract tests for the sealed, parallel candidate acceptance lanes."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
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
            "expected_origins_sha256": _sha((fixture["origins_output"] + "\n").encode("ascii")),
        },
    )()


def _attempt(*, build: str = handoff.DEPLOY_BUILD_JOB) -> dict:
    jobs = [
        {
            "id": index, "name": name, "run_id": 900, "run_attempt": 2,
            "head_sha": "a" * 40, "status": "completed", "conclusion": "success",
        }
        for index, name in enumerate((build, handoff.SECURITY_JOB, handoff.SEALER_JOB), 1)
    ]
    jobs[-1]["steps"] = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in (
            "Sealed handoff 990 " + "b" * 64,
            "Sealed candidate 902 sha256:" + "e" * 64,
            "Sealed origins " + "d" * 64,
            "Sealed security " + "c" * 64,
        )
    ]
    return {"total_count": len(jobs), "jobs": jobs}


class CandidateAcceptanceHandoffHelperTests(unittest.TestCase):
    def _outputs(self, payload, mode="deploy"):
        return handoff._sealer_outputs(
            payload, run_id="900", attempt="2", target_sha="a" * 40, mode=mode
        )

    def _assert_exact_attempt_job_and_step_identity(self) -> None:
        for mode in ("recovery-deploy", "baseline-reconcile"):
            self.assertIsNone(self._outputs(_attempt(), mode))
            outputs = self._outputs(_attempt(build=handoff.OTHER_BUILD_JOB), mode)
            self.assertEqual(outputs["candidate_artifact_digest"], "sha256:" + "e" * 64)
        for index in range(3):
            payload = _attempt()
            payload["jobs"][index].update(status="queued", conclusion=None)
            self.assertIsNone(self._outputs(payload))
            for mutation in (
                {"run_id": 901}, {"run_attempt": 1}, {"head_sha": "b" * 40},
                {"conclusion": "skipped"}, {"conclusion": "cancelled"},
                {"conclusion": "failure"}, {"status": "in_progress"},
            ):
                with self.subTest(index=index, mutation=mutation), self.assertRaises(handoff.HandoffError):
                    payload = _attempt()
                    payload["jobs"][index].update(mutation)
                    if index < 2:
                        payload["jobs"].pop()  # No sealer yet when an upstream job fails.
                        payload["total_count"] -= 1
                    self._outputs(payload)
        for mutation in (
            lambda page: page.update(total_count=1000),
            lambda page: page["jobs"].append(dict(page["jobs"][-1], id=999)),
            lambda page: page["jobs"][-1].update(name=handoff.SEALER_JOB + " copy"),
            lambda page: page["jobs"][-1].update(id=1),
        ):
            payload = _attempt()
            mutation(payload)
            if len(payload["jobs"]) == 4:
                payload["total_count"] = 4
            with self.assertRaises(handoff.HandoffError):
                self._outputs(payload)
        for index in range(4):
            for mutation in ("duplicate", "absent", "suffix", "masked", "failed", "pending"):
                with self.subTest(index=index, mutation=mutation), self.assertRaises(handoff.HandoffError):
                    payload = _attempt()
                    steps = payload["jobs"][-1]["steps"]
                    if mutation == "duplicate":
                        steps.append(steps[index])
                    elif mutation == "absent":
                        steps.pop(index)
                    elif mutation == "suffix":
                        steps[index]["name"] += "\nextra=value"
                    elif mutation == "masked":
                        steps[index]["name"] = steps[index]["name"][:-4] + "***"
                    elif mutation == "failed":
                        steps[index]["conclusion"] = "failure"
                    else:
                        steps[index]["status"] = "in_progress"
                    self._outputs(payload)

    @staticmethod
    def _wait_args(output: Path):
        return handoff._parser().parse_args([
            "wait", "--run-id", "900", "--attempt", "2", "--mode", "deploy",
            "--target-sha", "a" * 40, "--github-output", str(output),
        ])

    def _assert_bounded_wait_returns_verified_step_outputs(self) -> None:
        pending = _attempt()
        pending["jobs"].pop()
        pending["total_count"] = 2
        responses = [
            subprocess.TimeoutExpired("gh", 20),
            subprocess.CalledProcessError(1, "gh", stderr=b"unavailable (HTTP 503)\n"),
            subprocess.CompletedProcess("gh", 0, stdout=json.dumps(pending).encode()),
            subprocess.CompletedProcess("gh", 0, stdout=json.dumps(_attempt()).encode()),
        ]
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            handoff.subprocess, "run", side_effect=responses
        ) as request, mock.patch.object(handoff.time, "sleep") as sleep:
            output = Path(temporary) / "output"
            handoff.wait(self._wait_args(output))
            self.assertEqual(request.call_count, 4)
            self.assertEqual(sleep.call_count, 3)
            for call in request.call_args_list:
                self.assertEqual(call.args[0], [
                    "gh", "api", "--method", "GET",
                    "repos/StrayForest/old_sparky/actions/runs/900/attempts/2/jobs?per_page=100",
                ])
                self.assertLessEqual(call.kwargs["timeout"], 20)
            self.assertEqual(dict(line.split("=", 1) for line in output.read_text().splitlines()), {
                "candidate_artifact_id": "902", "candidate_artifact_digest": "sha256:" + "e" * 64,
                "handoff_artifact_id": "990", "handoff_artifact_digest": "b" * 64,
                "origins_sha256": "d" * 64, "security_digest": "c" * 64,
            })

    def _assert_failed_wait_never_emits_authority(self) -> None:
        for response, calls in (
            (subprocess.TimeoutExpired("gh", 20), 3),
            (subprocess.CalledProcessError(1, "gh", stderr=b"denied (HTTP 403)"), 1),
            (subprocess.CompletedProcess("gh", 0, stdout=b"malformed"), 1),
            (subprocess.CompletedProcess("gh", 0, stdout=b'{"total_count":1,"jobs":[]}'), 1),
        ):
            with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
                handoff.subprocess, "run", side_effect=[response] * calls
            ) as request, mock.patch.object(handoff.time, "sleep"):
                output = Path(temporary) / "output"
                with self.assertRaises(handoff.HandoffError):
                    handoff.wait(self._wait_args(output))
                self.assertEqual(request.call_count, calls)
                self.assertFalse(output.exists())
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            handoff.time, "monotonic", side_effect=[0, 0, handoff.SEALER_WAIT_SECONDS]
        ), mock.patch.object(handoff.subprocess, "run") as request:
            output = Path(temporary) / "output"
            request.return_value.stdout = json.dumps(_attempt()).encode()
            with self.assertRaisesRegex(handoff.HandoffError, "timed out"):
                handoff.wait(self._wait_args(output))
            self.assertFalse(output.exists())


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
        self._assert_bounded_wait_returns_verified_step_outputs()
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
        self._assert_exact_attempt_job_and_step_identity()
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
        self._assert_failed_wait_never_emits_authority()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root, extra_member=True)
            with self.assertRaises(handoff.HandoffError):
                handoff.verify(_args(root, fixture))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            args = _args(root, fixture)
            args.expected_origins_sha256 = _sha(b'{"schema_version":1}\n')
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
        self.assertEqual(sealer["name"], handoff.SEALER_JOB)
        self.assertEqual(self.jobs["build-release"]["name"], handoff.OTHER_BUILD_JOB)
        self.assertEqual(self.jobs["build-deploy-release"]["name"], handoff.DEPLOY_BUILD_JOB)
        self.assertEqual(self.jobs["validate-security-provenance"]["name"], handoff.SECURITY_JOB)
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
        self._assert_authenticated_bridge(sealer, seal)

    def _assert_authenticated_bridge(self, sealer, seal):
        self.assertEqual(sealer["env"]["CANDIDATE_ARTIFACT_ID"], sealer["outputs"]["candidate_artifact_id"])
        self.assertEqual(sealer["env"]["SECURITY_PROVENANCE_DIGEST"],
                         "${{ needs.validate-security-provenance.outputs.security_digest }}")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fixture = _fixture(root)
            env = {
                "PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(root), "GITHUB_OUTPUT": str(root / "output"),
                "GITHUB_RUN_ID": "900", "GITHUB_RUN_ATTEMPT": "2", "TARGET_SHA": "a" * 40,
            }
            with zipfile.ZipFile(fixture["zip_path"]) as bundle:
                for role, key in (("baseline", "BASELINE"), ("candidate", "TARGET")):
                    origin = fixture[role]
                    archive = root / (origin["release_slug"] + ".tar.gz")
                    archive.write_bytes(bundle.read(archive.name))
                    env[f"{key}_ARCHIVE"] = str(archive)
                    env[f"{key}_ARCHIVE_SHA256"] = origin["artifact_sha256"]
                    env[f"{key}_ARTIFACT_ID"] = origin["outer_artifact_id"]
                    env[f"{key}_ARTIFACT_DIGEST"] = origin["outer_artifact_digest"]
                    env[f"{key}_RELEASE_SLUG"] = origin["release_slug"]
            for key in ("run_id", "run_attempt", "source_sha", "release_json_sha256"):
                env["BASELINE_" + key.upper()] = fixture["baseline"][key]
            subprocess.run(["bash", "-e", "-c", seal["run"]], env=env, check=True, capture_output=True)
            raw = (root / "platform-candidate-acceptance/acceptance-inputs/origins.json").read_bytes()
            outputs = dict(line.split("=", 1) for line in (root / "output").read_text().splitlines())
            self.assertEqual(raw, (fixture["origins_output"] + "\n").encode("ascii"))
            self.assertEqual(outputs, {"archive_origins_json": fixture["origins_output"],
                                      "origins_sha256": _sha(raw)})
            bindings = {
                "${{ steps.publish_acceptance_inputs.outputs.artifact-id }}": "990",
                "${{ steps.publish_acceptance_inputs.outputs.artifact-digest }}": fixture["metadata"]["digest"],
                "${{ env.CANDIDATE_ARTIFACT_ID }}": env["TARGET_ARTIFACT_ID"],
                "${{ steps.candidate_artifact.outputs.outer_artifact_digest }}": env["TARGET_ARTIFACT_DIGEST"],
                "${{ steps.seal_acceptance_inputs.outputs.origins_sha256 }}": outputs["origins_sha256"],
                "${{ needs.validate-security-provenance.outputs.security_digest }}": "c" * 64,
            }
            page = _attempt()
            steps = page["jobs"][-1]["steps"] = []
            for step in sealer["steps"]:
                name = step["name"]
                if not name.startswith("Sealed "):
                    continue
                for expression, replacement in bindings.items():
                    name = name.replace(expression, replacement)
                self.assertLess(len(name), 125)
                step_env = {key: bindings[value] for key, value in step.get("env", {}).items()}
                step_env.update(CANDIDATE_ARTIFACT_ID="902", SECURITY_PROVENANCE_DIGEST="c" * 64)
                subprocess.run(["bash", "-e", "-c", step["run"]], env=step_env, check=True, capture_output=True)
                steps.append({"name": name, "status": "completed", "conclusion": "success"})
            trusted = handoff._sealer_outputs(page, run_id="900", attempt="2", target_sha="a" * 40, mode="deploy")
            args = _args(root, fixture)
            args.artifact_id = trusted["handoff_artifact_id"]
            args.artifact_digest = trusted["handoff_artifact_digest"]
            args.candidate_artifact_id = trusted["candidate_artifact_id"]
            args.candidate_artifact_digest = trusted["candidate_artifact_digest"]
            args.expected_origins_sha256 = trusted["origins_sha256"]
            handoff.verify(args)
            self.assertIn(f"origins_json={outputs['archive_origins_json']}\n",
                          (root / "github-output").read_text())

    def _assert_aggregate_bindings(self, aggregate):
        confirmation = self._step(aggregate, "Confirm both required acceptance jobs passed")
        values = {
            "handoff_artifact_id": "990", "handoff_artifact_digest": "b" * 64,
            "archive_origins_json": '{"schema_version":1}', "security_digest": "c" * 64,
            "artifact_id": "902", "artifact_digest": "sha256:" + "e" * 64,
        }
        sources = {}
        for job in ("target-candidate-acceptance", "baseline-candidate-acceptance"):
            sources["${{ needs." + job + ".result }}"] = "success"
            for field, value in values.items():
                sources["${{ needs." + job + ".outputs." + field + " }}"] = value
        for field in ("handoff_artifact_id", "handoff_artifact_digest", "archive_origins_json",
                      "candidate_artifact_id", "candidate_artifact_digest"):
            sources["${{ needs.seal-candidate-acceptance-inputs.outputs." + field + " }}"] = (
                values[field.removeprefix("candidate_")]
            )
        sources["${{ needs.validate-security-provenance.outputs.security_digest }}"] = values["security_digest"]
        env = {key: sources[ref] for key, ref in confirmation["env"].items()}
        command = ["bash", "-e", "-c", confirmation["run"]]
        subprocess.run(command, env=env, check=True, capture_output=True)
        for key in env:
            with self.subTest(binding=key):
                result = subprocess.run(command, env={**env, key: "wrong"}, capture_output=True)
                self.assertNotEqual(result.returncode, 0)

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
                self.assertEqual(set(job["needs"]), {
                    "validate-dispatch", "validate-classifier", "validate-recovery-baseline",
                    "validate-active-baseline", "validate-baseline-runtime-proof", "host-capability-preflight",
                })
                self.assertNotIn("environment", job)
                self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})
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
                self.assertEqual(step["env"], {
                    "GH_TOKEN": "${{ github.token }}",
                    "INPUT_ARTIFACT_ID": "${{ steps.authority.outputs.handoff_artifact_id }}",
                    "INPUT_ARTIFACT_DIGEST": "${{ steps.authority.outputs.handoff_artifact_digest }}",
                    "CANDIDATE_ARTIFACT_ID": "${{ steps.authority.outputs.candidate_artifact_id }}",
                    "CANDIDATE_ARTIFACT_DIGEST": "${{ steps.authority.outputs.candidate_artifact_digest }}",
                    "EXPECTED_ARCHIVE_ORIGINS_SHA256": "${{ steps.authority.outputs.origins_sha256 }}",
                })
                self.assertIn('--expected-origins-sha256 "$EXPECTED_ARCHIVE_ORIGINS_SHA256"', step["run"])
                self.assertIn('actions/artifacts/${INPUT_ARTIFACT_ID}/zip', step["run"])
                self.assertIn('gh api ', step["run"])
                self.assertNotIn("continue-on-error", step)
                steps = job["steps"]
                guard = self._step(job, "Require exact reviewed acceptance source before setup")
                self.assertIn('test "$EXPECTED_WORKFLOW_SHA" = "$TARGET_SHA"', guard["run"])
                self.assertIn('test "$(git -C target-source rev-parse HEAD)" = "$TARGET_SHA"', guard["run"])
                wait = self._step(job, "Wait for the successful exact sealer and its authenticated outputs")
                self.assertEqual(wait["id"], "authority")
                self.assertIn('platform_candidate_acceptance_handoff.py" wait', wait["run"])
                self.assertNotIn("continue-on-error", wait)
                self.assertIn('--mode "$WORKFLOW_MODE"', wait["run"])
                self.assertEqual(wait["timeout-minutes"], 141)
                self.assertLess(steps.index(guard), steps.index(self._step(job, "Set up exact candidate runtimes")))
                self.assertLess(steps.index(guard), steps.index(self._step(job, "Set up locked browser runtime")))
                for item in steps:
                    if item["name"].startswith(("Set up ", "Install ")):
                        self.assertLess(steps.index(item), steps.index(wait))
                    if "platform_candidate_acceptance.py" in item.get("run", ""):
                        self.assertLess(steps.index(step), steps.index(item))
                        self.assertEqual(item["env"]["SECURITY_PROVENANCE_DIGEST"],
                                         "${{ steps.authority.outputs.security_digest }}")
                self.assertLess(steps.index(wait), steps.index(step))
                for field in ("handoff_artifact_id", "handoff_artifact_digest", "security_digest"):
                    self.assertEqual(job["outputs"][field], "${{ steps.authority.outputs." + field + " }}")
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
        self.assertIn("seal-candidate-acceptance-inputs", aggregate["needs"])
        self.assertIn("validate-security-provenance", aggregate["needs"])
        self._assert_aggregate_bindings(aggregate)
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
