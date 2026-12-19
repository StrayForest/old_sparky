"""Pure contract tests for the fixed incident baseline-input attribution."""

from __future__ import annotations

import io
import hashlib
from types import SimpleNamespace
import unittest
import zipfile
from unittest import mock

from tools import platform_incident_deploy_baseline as incident
from tools import platform_candidate_acceptance_receipt as candidate_receipt


def _consumer() -> dict[str, str]:
    return {
        "target_sha": "a" * 40,
        "deploy_run_id": "60000000001",
        "deploy_run_attempt": "1",
        "security_run_id": "60000000002",
        "security_run_attempt": "1",
        "autodeploy_run_id": "60000000003",
        "autodeploy_run_attempt": "1",
    }


def _host_proof() -> dict[str, object]:
    digest = "b" * 64
    return {
        "schema": 1,
        "status": "opened_release_verified",
        "source_sha": incident.INCIDENT_SOURCE_SHA,
        "release_slug": incident.INCIDENT_RELEASE_SLUG,
        "release_json_sha256": digest,
        "archive_sha256": "c" * 64,
        "candidate_receipt_sha256": digest,
        "candidate_unit_config_sha256": digest,
        "baseline_source_sha": "b79824db34b565c1a0ddb8de5f64fe1e7d11bc43",
        "baseline_release_slug": "gha-50232966983-1-b79824db34b5",
        "baseline_release_json_sha256": digest,
        "baseline_receipt_sha256": digest,
        "baseline_compatibility_receipt_sha256": digest,
        "workflow_run_id": incident.INCIDENT_DEPLOY_RUN_ID,
        "workflow_run_attempt": incident.INCIDENT_DEPLOY_ATTEMPT,
        "classifier_run_id": incident.SECURITY_RUN_ID,
        "classifier_run_attempt": incident.SECURITY_RUN_ATTEMPT,
        "operation_id": "op_abc123",
        "opened_receipt_sha256": digest,
        "host_proof_sha256": digest,
        "transaction_pending": False,
        "systemd_runtime_policy_validated": True,
        "http_health_validated": True,
        "write_performed": False,
        "workflow_conclusion_attested": False,
    }


def _incident_row() -> dict[str, str]:
    value = {key: "fixed-test-value" for key in incident.INCIDENT_KEYS}
    value.update({
        "source_sha": incident.INCIDENT_SOURCE_SHA,
        "release_slug": incident.INCIDENT_RELEASE_SLUG,
        "deploy_run_id": incident.INCIDENT_DEPLOY_RUN_ID,
        "deploy_run_attempt": incident.INCIDENT_DEPLOY_ATTEMPT,
        "failed_job_id": str(incident.INCIDENT_FAILED_JOB_ID),
        "failed_step": incident.INCIDENT_FAILED_STEP,
        "security_run_id": incident.SECURITY_RUN_ID,
        "security_run_attempt": incident.SECURITY_RUN_ATTEMPT,
        "backup_run_id": incident.BACKUP_RUN_ID,
        "backup_run_attempt": incident.BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(incident.BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": incident.BACKUP_ARTIFACT_DIGEST,
        "autodeploy_run_id": incident.AUTO_RUN_ID,
        "autodeploy_run_attempt": incident.AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(incident.RELEASE_ARTIFACT_ID),
        "release_artifact_digest": incident.RELEASE_ARTIFACT_DIGEST,
        "actual_receipt_artifact_id": str(incident.ACTUAL_RECEIPT_ARTIFACT_ID),
        "actual_receipt_artifact_digest": incident.ACTUAL_RECEIPT_ARTIFACT_DIGEST,
        "host_tools_sha": incident.HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(incident.HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": incident.HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
    })
    for key in (
        "classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
        "release_json_sha256", "actual_receipt_sha256", "host_readonly_output_sha256",
    ):
        value[key] = "d" * 64
    return value


def _f39_consumer() -> dict[str, str]:
    return {
        "target_sha": "e" * 40,
        "deploy_run_id": "60000000101",
        "deploy_run_attempt": "1",
        "security_run_id": "60000000102",
        "security_run_attempt": "1",
        "autodeploy_run_id": "60000000103",
        "autodeploy_run_attempt": "1",
    }


def _f39_host_proof() -> dict[str, object]:
    digest = "b" * 64
    return {
        "schema": 1,
        "status": "opened_release_verified",
        "source_sha": incident.F39_SOURCE_SHA,
        "release_slug": incident.F39_RELEASE_SLUG,
        "release_json_sha256": digest,
        "archive_sha256": "c" * 64,
        "candidate_receipt_sha256": digest,
        "candidate_unit_config_sha256": digest,
        "baseline_source_sha": incident.F39_PREVIOUS_SOURCE_SHA,
        "baseline_release_slug": incident.F39_PREVIOUS_RELEASE_SLUG,
        "baseline_release_json_sha256": digest,
        "baseline_receipt_sha256": digest,
        "baseline_compatibility_receipt_sha256": digest,
        "workflow_run_id": incident.F39_DEPLOY_RUN_ID,
        "workflow_run_attempt": incident.F39_DEPLOY_ATTEMPT,
        "classifier_run_id": incident.F39_SECURITY_RUN_ID,
        "classifier_run_attempt": incident.F39_SECURITY_RUN_ATTEMPT,
        "operation_id": "op_test_f39_01",
        "opened_receipt_sha256": digest,
        "host_proof_sha256": digest,
        "transaction_pending": False,
        "systemd_runtime_policy_validated": True,
        "http_health_validated": True,
        "write_performed": False,
        "workflow_conclusion_attested": False,
    }


def _f39_incident_row() -> dict[str, str]:
    value = {key: "fixed-test-value" for key in incident.F39_INCIDENT_KEYS}
    value.update({
        "source_sha": incident.F39_SOURCE_SHA,
        "release_slug": incident.F39_RELEASE_SLUG,
        "deploy_run_id": incident.F39_DEPLOY_RUN_ID,
        "deploy_run_attempt": incident.F39_DEPLOY_ATTEMPT,
        "failed_job_id": str(incident.F39_FAILED_JOB_ID),
        "failed_step": incident.F39_FAILED_STEP,
        "security_run_id": incident.F39_SECURITY_RUN_ID,
        "security_run_attempt": incident.F39_SECURITY_RUN_ATTEMPT,
        "classifier_artifact_id": str(incident.F39_SECURITY_ROUTE_ARTIFACT_ID),
        "classifier_artifact_digest": incident.F39_SECURITY_ROUTE_ARTIFACT_DIGEST,
        "security_runtime_artifact_id": str(incident.F39_SECURITY_RUNTIME_ARTIFACT_ID),
        "security_runtime_artifact_digest": incident.F39_SECURITY_RUNTIME_ARTIFACT_DIGEST,
        "deploy_input_artifact_id": str(incident.F39_DEPLOY_INPUT_ARTIFACT_ID),
        "deploy_input_artifact_digest": incident.F39_DEPLOY_INPUT_ARTIFACT_DIGEST,
        "backup_run_id": incident.F39_BACKUP_RUN_ID,
        "backup_run_attempt": incident.F39_BACKUP_RUN_ATTEMPT,
        "backup_artifact_id": str(incident.F39_BACKUP_ARTIFACT_ID),
        "backup_artifact_digest": incident.F39_BACKUP_ARTIFACT_DIGEST,
        "autodeploy_run_id": incident.F39_AUTO_RUN_ID,
        "autodeploy_run_attempt": incident.F39_AUTO_RUN_ATTEMPT,
        "release_artifact_id": str(incident.F39_RELEASE_ARTIFACT_ID),
        "release_artifact_digest": incident.F39_RELEASE_ARTIFACT_DIGEST,
        "target_acceptance_artifact_id": str(incident.F39_TARGET_ACCEPTANCE_ARTIFACT_ID),
        "target_acceptance_artifact_digest": incident.F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST,
        "baseline_acceptance_artifact_id": str(incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_ID),
        "baseline_acceptance_artifact_digest": incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST,
        "candidate_handoff_artifact_id": str(incident.F39_CANDIDATE_HANDOFF_ARTIFACT_ID),
        "candidate_handoff_artifact_digest": incident.F39_CANDIDATE_HANDOFF_ARTIFACT_DIGEST,
        "actual_deployment_receipt_absent": "true",
        "host_tools_sha": incident.HOST_TOOLS_SHA,
        "host_tools_handoff_artifact_id": str(incident.F39_HOST_TOOLS_HANDOFF_ARTIFACT_ID),
        "host_tools_handoff_artifact_digest": incident.F39_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "host_tools_bundle_artifact_id": str(incident.F39_HOST_TOOLS_BUNDLE_ARTIFACT_ID),
        "host_tools_bundle_artifact_digest": incident.F39_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "previous_source_sha": incident.F39_PREVIOUS_SOURCE_SHA,
        "previous_release_slug": incident.F39_PREVIOUS_RELEASE_SLUG,
        "previous_release_artifact_id": str(incident.F39_PREVIOUS_RELEASE_ARTIFACT_ID),
        "previous_release_artifact_digest": incident.F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
    })
    for key in (
        "classifier_manifest_digest", "backup_receipt_sha256", "release_archive_sha256",
        "release_json_sha256", "baseline_release_json_sha256", "baseline_archive_sha256",
        "baseline_receipt_sha256", "baseline_compatibility_receipt_sha256",
        "candidate_receipt_sha256", "candidate_unit_config_sha256", "opened_receipt_sha256",
        "host_proof_sha256", "host_readonly_output_sha256",
    ):
        value[key] = "d" * 64
    return value


def _acceptance_receipt(*, source_sha: str, release_slug: str, archive_sha: str,
                        outer_id: str, outer_digest: str, origin_run_id: str,
                        workflow_run_id: str, security_digest: str = "d" * 64) -> bytes:
    value = {
        "schema_version": 1,
        "kind": "platform-candidate-acceptance",
        "status": "passed",
        "source_sha": source_sha,
        "release_slug": release_slug,
        "artifact_sha256": archive_sha,
        "outer_artifact_id": outer_id,
        "outer_artifact_digest": outer_digest,
        "workflow_run_id": workflow_run_id,
        "workflow_run_attempt": "1",
        "classifier_run_id": incident.F39_SECURITY_RUN_ID,
        "classifier_run_attempt": "1",
        "security_provenance_digest": security_digest,
        "baseline_runtime_proof_digest": None,
        "public_source_id": candidate_receipt.PUBLIC_SOURCE,
        "public_fixture_manifest_sha256": "e" * 64,
        "journey_report_sha256": "f" * 64,
        "cleanup_receipt_sha256": "0" * 64,
        "journeys": list(candidate_receipt.EXPECTED_JOURNEYS),
        "test_counts": dict(candidate_receipt.EXPECTED_COUNTS),
        "checks": {key: "passed" for key in candidate_receipt.EXPECTED_CHECKS},
    }
    return incident._canonical(value)


def _zip_payload(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _deploy_jobs() -> list[dict[str, object]]:
    rows = []
    for index, (name, conclusion) in enumerate(incident._DEPLOY_JOB_OUTCOMES.items(), start=1):
        job_id = incident._INCIDENT_SUCCESS_JOB_IDS.get(name, 160000000000 + index)
        if name == incident.INCIDENT_FAILED_JOB_NAME:
            job_id = incident.INCIDENT_FAILED_JOB_ID
        steps = []
        if name == incident.INCIDENT_FAILED_JOB_NAME:
            steps = [
                {"name": "Run production preflight or deployment", "status": "completed", "conclusion": "success"},
                {"name": "Create exact actual-deployment mode receipt", "status": "completed", "conclusion": "success"},
                {"name": "Upload exact actual-deployment mode receipt", "status": "completed", "conclusion": "success"},
                {"name": incident.INCIDENT_FAILED_STEP, "status": "completed", "conclusion": "failure"},
                {"name": "Mark production deployment successful", "status": "completed", "conclusion": "skipped"},
                {"name": "Mark production deployment failed", "status": "completed", "conclusion": "success"},
                {"name": "Remove production SSH material", "status": "completed", "conclusion": "success"},
            ]
        rows.append({
            "id": job_id, "name": name, "run_id": int(incident.INCIDENT_DEPLOY_RUN_ID),
            "run_attempt": 1, "head_sha": incident.INCIDENT_SOURCE_SHA,
            "status": "completed", "conclusion": conclusion, "steps": steps,
        })
    return rows


def _f39_deploy_jobs() -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for index, (name, conclusion) in enumerate(incident._DEPLOY_JOB_OUTCOMES.items(), start=1):
        job_id = incident.F39_FAILED_JOB_ID if name == incident.F39_FAILED_JOB_NAME else 170000000000 + index
        steps: list[dict[str, object]] = []
        if name == incident.F39_FAILED_JOB_NAME:
            steps = [
                {"number": 26, "name": incident.F39_FAILED_STEP, "status": "completed", "conclusion": "failure"},
                {"number": 32, "name": "Create exact actual-deployment mode receipt", "status": "completed", "conclusion": "skipped"},
                {"number": 33, "name": "Upload exact actual-deployment mode receipt", "status": "completed", "conclusion": "skipped"},
                {"number": 34, "name": "Validate actual-deployment handoff outputs", "status": "completed", "conclusion": "skipped"},
                {"number": 37, "name": "Mark production deployment successful", "status": "completed", "conclusion": "skipped"},
                {"number": 38, "name": "Mark production deployment failed", "status": "completed", "conclusion": "success"},
                {"number": 30, "name": "Remove production SSH material", "status": "completed", "conclusion": "success"},
            ]
        elif name == "Verify and seal exact target and baseline archives":
            steps = [
                {"name": "Verify and safely materialize the exact release artifact", "status": "completed", "conclusion": "success"},
                {"name": "Authenticate exact incident baseline input proof", "status": "completed", "conclusion": "skipped"},
                {"name": "Authenticate and materialize the original active baseline artifact", "status": "completed", "conclusion": "success"},
                {"name": "Seal exact target and baseline archives for parallel acceptance", "status": "completed", "conclusion": "success"},
                {"name": "Upload authenticated E/P archive handoff", "status": "completed", "conclusion": "success"},
                {"name": "Remove temporary candidate sealer material", "status": "completed", "conclusion": "success"},
            ]
        elif name == "Exact target artifact acceptance":
            steps = [
                {"name": "Authenticate sealed inputs independently for target acceptance", "status": "completed", "conclusion": "success"},
                {"name": "Run full journeys against the immutable candidate artifact", "status": "completed", "conclusion": "success"},
                {"name": "Publish exact candidate acceptance receipt", "status": "completed", "conclusion": "success"},
                {"name": "Remove candidate test state and private session material", "status": "completed", "conclusion": "success"},
            ]
        elif name == "Exact baseline journeys and migration compatibility":
            steps = [
                {"name": "Authenticate sealed inputs independently for baseline acceptance", "status": "completed", "conclusion": "success"},
                {"name": "Revalidate original GitHub release artifact identities", "status": "completed", "conclusion": "success"},
                {"name": "Run the full journey suite against the exact active baseline E artifact", "status": "completed", "conclusion": "success"},
                {"name": "Prove exact E and P single-head Alembic inventory compatibility", "status": "completed", "conclusion": "success"},
                {"name": "Publish baseline journey and compatibility receipts together", "status": "completed", "conclusion": "success"},
                {"name": "Remove baseline acceptance data", "status": "completed", "conclusion": "success"},
            ]
        elif name == "Candidate acceptance required gate":
            steps = [{"name": "Confirm both required acceptance jobs passed", "status": "completed", "conclusion": "success"}]
        rows.append({
            "id": job_id, "name": name, "run_id": int(incident.F39_DEPLOY_RUN_ID),
            "run_attempt": 1, "head_sha": incident.F39_SOURCE_SHA,
            "status": "completed", "conclusion": conclusion, "steps": steps,
        })
    return rows


class IncidentDeployBaselineContractTests(unittest.TestCase):
    def test_host_proof_accepts_exact_active_release_with_distinct_previous_release(self) -> None:
        value = _host_proof()
        result = incident.validate_host_readonly_proof(value, host_tools_sha=incident.HOST_TOOLS_SHA)
        self.assertEqual(result["source_sha"], incident.INCIDENT_SOURCE_SHA)
        self.assertNotEqual(result["baseline_source_sha"], result["source_sha"])
        recovered = _f39_host_proof()
        recovered_result = incident.validate_f39_host_readonly_proof(
            recovered, host_tools_sha=incident.HOST_TOOLS_SHA,
        )
        self.assertEqual(recovered_result["source_sha"], incident.F39_SOURCE_SHA)
        self.assertEqual(recovered_result["baseline_source_sha"], incident.F39_PREVIOUS_SOURCE_SHA)
        active = {
            "schema": 1, "source_sha": incident.F39_SOURCE_SHA,
            "release_slug": incident.F39_RELEASE_SLUG,
            "release_json_sha256": recovered["release_json_sha256"],
            "current_link_dev": 1, "current_link_ino": 2, "release_dev": 1, "release_ino": 3,
            "pending_operation": False,
        }
        incident.validate_f39_active_baseline(active, recovered_result)

    def test_host_proof_rejects_pending_write_unhealthy_or_attested_variants(self) -> None:
        for field, rejected in (
            ("transaction_pending", True), ("write_performed", True),
            ("workflow_conclusion_attested", True), ("http_health_validated", False),
        ):
            with self.subTest(field=field):
                value = _host_proof()
                value[field] = rejected
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_host_readonly_proof(value, host_tools_sha=incident.HOST_TOOLS_SHA)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_host_readonly_proof(_host_proof(), host_tools_sha="f" * 40)
        for field, rejected in (
            ("baseline_source_sha", "e" * 40), ("transaction_pending", True),
            ("write_performed", True), ("workflow_conclusion_attested", True),
            ("systemd_runtime_policy_validated", False), ("http_health_validated", False),
        ):
            with self.subTest(f39_field=field):
                value = _f39_host_proof()
                value[field] = rejected
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_f39_host_readonly_proof(
                        value, host_tools_sha=incident.HOST_TOOLS_SHA,
                    )
        for field, rejected in (
            ("schema", True), ("transaction_pending", 0), ("write_performed", 0),
            ("workflow_conclusion_attested", 0),
            ("systemd_runtime_policy_validated", 1), ("http_health_validated", 1),
            ("operation_id", 7),
        ):
            with self.subTest(f39_type=field):
                value = _f39_host_proof()
                value[field] = rejected
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_f39_host_readonly_proof(
                        value, host_tools_sha=incident.HOST_TOOLS_SHA,
                    )

    def test_consumer_binding_requires_exact_current_run_inputs(self) -> None:
        consumer = _consumer()
        args = SimpleNamespace(
            consumer_target_sha=consumer["target_sha"], consumer_run_id=consumer["deploy_run_id"],
            consumer_run_attempt=consumer["deploy_run_attempt"],
            consumer_security_run_id=consumer["security_run_id"],
            consumer_security_run_attempt=consumer["security_run_attempt"],
            consumer_autodeploy_run_id=consumer["autodeploy_run_id"],
            consumer_autodeploy_run_attempt=consumer["autodeploy_run_attempt"],
        )
        env = {
            "GITHUB_SHA": consumer["target_sha"], "TARGET_SHA": consumer["target_sha"],
            "GITHUB_RUN_ID": consumer["deploy_run_id"], "GITHUB_RUN_ATTEMPT": "1",
            "SECURITY_RUN_ID": consumer["security_run_id"], "SECURITY_RUN_ATTEMPT": "1",
            "AUTODEPLOY_RUN_ID": consumer["autodeploy_run_id"], "AUTODEPLOY_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": incident.REPOSITORY, "GITHUB_REF": "refs/heads/dev",
            "WORKFLOW_MODE": "deploy",
        }
        self.assertEqual(incident.validate_consumer_binding(args, env), consumer)
        env["GITHUB_REF"] = "refs/heads/other"
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_consumer_binding(args, env)
        recovered = _f39_consumer()
        recovered_args = SimpleNamespace(
            consumer_target_sha=recovered["target_sha"], consumer_run_id=recovered["deploy_run_id"],
            consumer_run_attempt=recovered["deploy_run_attempt"],
            consumer_security_run_id=recovered["security_run_id"],
            consumer_security_run_attempt=recovered["security_run_attempt"],
            consumer_autodeploy_run_id=recovered["autodeploy_run_id"],
            consumer_autodeploy_run_attempt=recovered["autodeploy_run_attempt"],
        )
        recovered_env = {
            "GITHUB_SHA": recovered["target_sha"], "TARGET_SHA": recovered["target_sha"],
            "GITHUB_RUN_ID": recovered["deploy_run_id"], "GITHUB_RUN_ATTEMPT": "1",
            "SECURITY_RUN_ID": recovered["security_run_id"], "SECURITY_RUN_ATTEMPT": "1",
            "AUTODEPLOY_RUN_ID": recovered["autodeploy_run_id"], "AUTODEPLOY_RUN_ATTEMPT": "1",
            "GITHUB_REPOSITORY": incident.REPOSITORY, "GITHUB_REF": "refs/heads/dev",
            "WORKFLOW_MODE": "deploy",
        }
        self.assertEqual(incident.validate_f39_consumer_binding(recovered_args, recovered_env), recovered)
        recovered_env["TARGET_SHA"] = incident.F39_SOURCE_SHA
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_f39_consumer_binding(recovered_args, recovered_env)

    def test_proof_is_closed_incident_and_single_consumer_bound(self) -> None:
        consumer = _consumer()
        proof = incident.build_proof(consumer, _incident_row())
        self.assertEqual(incident.validate_proof(proof, consumer), proof)
        digest = "f" * 64
        self.assertEqual(incident._api_sha256_digest(digest), f"sha256:{digest}")
        self.assertEqual(incident._api_sha256_digest(f"sha256:{digest}"), f"sha256:{digest}")
        for invalid_digest in (f"sha256:sha256:{digest}", digest.upper(), "sha256:" + "F" * 64):
            with self.subTest(artifact_digest=invalid_digest), self.assertRaises(incident.IncidentBaselineError):
                incident._api_sha256_digest(invalid_digest)
        wrong_consumer = dict(consumer, target_sha="e" * 40)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_proof(proof, wrong_consumer)
        bad = {**proof, "purpose": "deployment_success"}
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_proof(bad, consumer)
        bad_incident = dict(proof["incident"], failed_step="Mark production deployment successful")
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_proof({**proof, "incident": bad_incident}, consumer)

        f39_consumer = _f39_consumer()
        f39_proof = incident.build_f39_proof(f39_consumer, _f39_incident_row())
        self.assertEqual(incident.validate_f39_proof(f39_proof, f39_consumer), f39_proof)
        wrong_f39_consumer = dict(f39_consumer, target_sha="f" * 40)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_f39_proof(f39_proof, wrong_f39_consumer)
        for key, rejected in (
            ("failed_step", "Validate actual-deployment handoff outputs"),
            ("actual_deployment_receipt_absent", "false"),
            ("previous_source_sha", incident.F39_SOURCE_SHA),
            ("previous_release_artifact_digest", "sha256:" + "e" * 64),
        ):
            with self.subTest(f39_field=key):
                bad = {**f39_proof, "incident": dict(f39_proof["incident"], **{key: rejected})}
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_f39_proof(bad, f39_consumer)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_f39_proof({**f39_proof, "kind": incident.PROOF_KIND}, f39_consumer)

    def test_zip_reader_requires_one_exact_regular_member(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(incident.PROOF_MEMBER, b"{}\n")
        self.assertEqual(incident._single_zip_member(buffer.getvalue(), expected_name=incident.PROOF_MEMBER), b"{}\n")
        extra = io.BytesIO()
        with zipfile.ZipFile(extra, "w") as archive:
            archive.writestr(incident.PROOF_MEMBER, b"{}\n")
            archive.writestr("unexpected.txt", b"extra")
        with self.assertRaises(incident.IncidentBaselineError):
            incident._single_zip_member(extra.getvalue(), expected_name=incident.PROOF_MEMBER)
        multi = io.BytesIO()
        with zipfile.ZipFile(multi, "w") as archive:
            archive.writestr("gate-receipt.json", b"{}\n")
            archive.writestr("compatibility-receipt.json", b"{}\n")
        self.assertEqual(
            set(incident._closed_zip_members(
                multi.getvalue(),
                expected_names=frozenset({"gate-receipt.json", "compatibility-receipt.json"}),
            )),
            {"gate-receipt.json", "compatibility-receipt.json"},
        )
        with self.assertRaises(incident.IncidentBaselineError):
            incident._closed_zip_members(
                extra.getvalue(),
                expected_names=frozenset({"gate-receipt.json", "compatibility-receipt.json"}),
            )
        row = {
            "id": 77, "name": "platform-incident-active-baseline-77-1",
            "digest": "sha256:" + "e" * 64, "size_in_bytes": 10,
            "expired": False, "expires_at": "2999-01-01T00:00:00Z",
            "workflow_run": {"id": 77, "head_sha": incident.INCIDENT_SOURCE_SHA, "head_branch": "dev"},
        }

        class FakeArtifacts:
            def __init__(self, rows: list[dict[str, object]]) -> None:
                self.rows = rows

            def backup_artifacts(self, _run_id: str) -> list[dict[str, object]]:
                return self.rows

        self.assertEqual(
            incident._artifact(FakeArtifacts([row]), run_id="77", artifact_id=77,
                               name=row["name"], digest=row["digest"]),
            row,
        )
        for field, rejected in (
            ("digest", "sha256:" + "f" * 64), ("expired", True),
            ("size_in_bytes", incident.MAX_SMALL_ARTIFACT_BYTES + 1),
        ):
            with self.subTest(artifact_field=field), self.assertRaises(incident.IncidentBaselineError):
                changed = dict(row, **{field: rejected})
                incident._artifact(FakeArtifacts([changed]), run_id="77", artifact_id=77,
                                   name=row["name"], digest=row["digest"])

    def test_f39_acceptance_artifacts_bind_exact_candidate_baseline_and_host_receipts(self) -> None:
        candidate_archive_sha = "c" * 64
        baseline_archive_sha = "b" * 64
        candidate_raw = _acceptance_receipt(
            source_sha=incident.F39_SOURCE_SHA, release_slug=incident.F39_RELEASE_SLUG,
            archive_sha=candidate_archive_sha,
            outer_id=str(incident.F39_RELEASE_ARTIFACT_ID),
            outer_digest=incident.F39_RELEASE_ARTIFACT_DIGEST,
            origin_run_id=incident.F39_DEPLOY_RUN_ID,
            workflow_run_id=incident.F39_DEPLOY_RUN_ID,
        )
        baseline_raw = _acceptance_receipt(
            source_sha=incident.F39_PREVIOUS_SOURCE_SHA,
            release_slug=incident.F39_PREVIOUS_RELEASE_SLUG,
            archive_sha=baseline_archive_sha,
            outer_id=str(incident.F39_PREVIOUS_RELEASE_ARTIFACT_ID),
            outer_digest=incident.F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
            origin_run_id=incident.F39_PREVIOUS_DEPLOY_RUN_ID,
            workflow_run_id=incident.F39_DEPLOY_RUN_ID,
        )
        baseline_identity = {
            "source_sha": incident.F39_PREVIOUS_SOURCE_SHA,
            "release_slug": incident.F39_PREVIOUS_RELEASE_SLUG,
            "artifact_sha256": baseline_archive_sha,
            "release_json_sha256": "d" * 64,
            "outer_artifact_id": str(incident.F39_PREVIOUS_RELEASE_ARTIFACT_ID),
            "outer_artifact_digest": incident.F39_PREVIOUS_RELEASE_ARTIFACT_DIGEST,
            "run_id": incident.F39_PREVIOUS_DEPLOY_RUN_ID,
            "run_attempt": "1",
        }
        candidate_identity = {
            "source_sha": incident.F39_SOURCE_SHA,
            "release_slug": incident.F39_RELEASE_SLUG,
            "artifact_sha256": candidate_archive_sha,
            "release_json_sha256": "c" * 64,
            "outer_artifact_id": str(incident.F39_RELEASE_ARTIFACT_ID),
            "outer_artifact_digest": incident.F39_RELEASE_ARTIFACT_DIGEST,
            "run_id": incident.F39_DEPLOY_RUN_ID,
            "run_attempt": incident.F39_DEPLOY_ATTEMPT,
        }
        compatibility = incident._canonical({
            "schema_version": 1,
            "kind": "platform-candidate-baseline-compatibility",
            "status": "passed",
            "baseline": baseline_identity,
            "candidate": candidate_identity,
            "alembic": {
                "baseline_head": "head_1", "candidate_head": "head_1",
                "baseline_revisions_sha256": "a" * 64,
                "candidate_revisions_sha256": "a" * 64, "revision_count": 4,
            },
            "checks": {
                "authenticated_archive_metadata": "passed",
                "release_manifest_identity": "passed",
                "single_alembic_head": "passed",
                "exact_revision_inventory": "passed",
            },
        })
        candidate_zip = _zip_payload({"gate-receipt.json": candidate_raw})
        baseline_zip = _zip_payload({
            "gate-receipt.json": baseline_raw,
            "compatibility-receipt.json": compatibility,
        })
        candidate_digest = "sha256:" + hashlib.sha256(candidate_zip).hexdigest()
        baseline_digest = "sha256:" + hashlib.sha256(baseline_zip).hexdigest()
        host = _f39_host_proof()
        host.update({
            "archive_sha256": candidate_archive_sha,
            "release_json_sha256": "c" * 64,
            "candidate_receipt_sha256": hashlib.sha256(candidate_raw).hexdigest(),
            "baseline_release_json_sha256": "d" * 64,
            "baseline_receipt_sha256": hashlib.sha256(baseline_raw).hexdigest(),
            "baseline_compatibility_receipt_sha256": hashlib.sha256(compatibility).hexdigest(),
        })
        rows = [
            {
                "id": incident.F39_TARGET_ACCEPTANCE_ARTIFACT_ID,
                "name": f"platform-candidate-acceptance-{incident.F39_DEPLOY_RUN_ID}-1",
                "digest": candidate_digest, "size_in_bytes": len(candidate_zip),
                "expired": False, "expires_at": "2999-01-01T00:00:00Z",
                "workflow_run": {"id": int(incident.F39_DEPLOY_RUN_ID),
                                 "head_sha": incident.F39_SOURCE_SHA, "head_branch": "dev"},
            },
            {
                "id": incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_ID,
                "name": f"platform-baseline-candidate-acceptance-{incident.F39_DEPLOY_RUN_ID}-1",
                "digest": baseline_digest, "size_in_bytes": len(baseline_zip),
                "expired": False, "expires_at": "2999-01-01T00:00:00Z",
                "workflow_run": {"id": int(incident.F39_DEPLOY_RUN_ID),
                                 "head_sha": incident.F39_SOURCE_SHA, "head_branch": "dev"},
            },
        ]

        class FakeAcceptanceApi:
            def backup_artifacts(self, _run_id: str) -> list[dict[str, object]]:
                return rows

            def download_artifact(self, _run_id: str, artifact_id: int, max_bytes: int) -> bytes:
                if max_bytes != incident.MAX_SMALL_ARTIFACT_BYTES:
                    raise AssertionError("acceptance artifact download must remain bounded")
                return {
                    incident.F39_TARGET_ACCEPTANCE_ARTIFACT_ID: candidate_zip,
                    incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_ID: baseline_zip,
                }[artifact_id]

        with (
            mock.patch.object(incident, "F39_TARGET_ACCEPTANCE_ARTIFACT_DIGEST", candidate_digest),
            mock.patch.object(incident, "F39_TARGET_ACCEPTANCE_ARTIFACT_SIZE", len(candidate_zip)),
            mock.patch.object(incident, "F39_BASELINE_ACCEPTANCE_ARTIFACT_DIGEST", baseline_digest),
            mock.patch.object(incident, "F39_BASELINE_ACCEPTANCE_ARTIFACT_SIZE", len(baseline_zip)),
        ):
            self.assertEqual(
                incident._validate_f39_acceptance_artifacts(FakeAcceptanceApi(), host),  # type: ignore[arg-type]
                (hashlib.sha256(candidate_raw).hexdigest(),
                 hashlib.sha256(baseline_raw).hexdigest(), baseline_archive_sha),
            )
            wrong_host = dict(host, baseline_compatibility_receipt_sha256="f" * 64)
            with self.assertRaises(incident.IncidentBaselineError):
                incident._validate_f39_acceptance_artifacts(FakeAcceptanceApi(), wrong_host)  # type: ignore[arg-type]

    def test_status_reader_uses_complete_identity_rows_and_bounded_pages(self) -> None:
        sha = incident.INCIDENT_SOURCE_SHA
        first_page = [{"id": index, "context": "unrelated"} for index in range(1, 101)]
        first_page[0] = {
            "id": 1,
            "context": "platform-security-build",
            "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
        }
        second_page = [{"id": 101, "context": "platform-security-build"}]

        class FakeStatuses:
            def __init__(self, pages: dict[str, object]) -> None:
                self.pages = pages
                self.calls: list[str] = []

            def _json(self, path: str, *, max_bytes: int) -> object:
                self.calls.append(path)
                if max_bytes != 1_048_576:
                    raise AssertionError("status reader must keep the bounded response size")
                return self.pages.get(path, [])

        first_path = f"/commits/{sha}/statuses?per_page=100&page=1"
        second_path = f"/commits/{sha}/statuses?per_page=100&page=2"
        api = FakeStatuses({first_path: first_page, second_path: second_page})
        rows = incident._statuses(api, sha)  # type: ignore[arg-type]
        self.assertEqual(len(rows), 101)
        self.assertEqual(api.calls, [first_path, second_path])
        self.assertEqual(rows[0]["creator"]["id"], 41898282)

        duplicate_page = [{"id": 1}]
        duplicate_api = FakeStatuses({first_path: first_page, second_path: duplicate_page})
        with self.assertRaises(incident.IncidentBaselineError):
            incident._statuses(duplicate_api, sha)  # type: ignore[arg-type]
        malformed_api = FakeStatuses({first_path: {"statuses": first_page}})
        with self.assertRaises(incident.IncidentBaselineError):
            incident._statuses(malformed_api, sha)  # type: ignore[arg-type]

    def test_deploy_history_requires_all_exact_job_outcomes_and_single_failure_step(self) -> None:
        incident._validate_incident_deploy_jobs(_deploy_jobs())
        rows = _deploy_jobs()
        failed = next(row for row in rows if row["name"] == incident.INCIDENT_FAILED_JOB_NAME)
        failed["steps"].append({"name": "unexpected", "status": "completed", "conclusion": "failure"})
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_incident_deploy_jobs(rows)
        incident._validate_f39_deploy_jobs(_f39_deploy_jobs())

    def test_deploy_history_rejects_wrong_skipped_mode_or_missing_job(self) -> None:
        rows = _deploy_jobs()
        rows[0]["conclusion"] = "skipped"
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_incident_deploy_jobs(rows)
        f39_rows = _f39_deploy_jobs()
        f39_failed = next(row for row in f39_rows if row["name"] == incident.F39_FAILED_JOB_NAME)
        f39_failed["steps"][0]["number"] = 25
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_f39_deploy_jobs(f39_rows)
        f39_rows = _f39_deploy_jobs()
        next(row for row in f39_rows if row["name"] == "Exact target artifact acceptance")["conclusion"] = "skipped"
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_f39_deploy_jobs(f39_rows)
        rows = _deploy_jobs()[:-1]
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_incident_deploy_jobs(rows)


if __name__ == "__main__":
    unittest.main()
