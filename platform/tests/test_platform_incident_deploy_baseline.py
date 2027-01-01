"""Pure contract tests for the fixed incident baseline-input attribution."""

from __future__ import annotations

import copy
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
import zipfile
from unittest import mock

from tools import platform_incident_deploy_baseline as incident
from tools import platform_candidate_acceptance_receipt as candidate_receipt
from tools import platform_ci_classifier as ci_classifier
from tools import platform_workflow_provenance as provenance


_RELEASE_TIMING = {
    incident.R2A9_PROFILE: incident.R2A9_RELEASE_TIMING,
    incident.R893_PROFILE: incident.R893_RELEASE_TIMING,
}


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
        if name == incident.F39_FAILED_JOB_NAME:
            job_id = incident.F39_FAILED_JOB_ID
        elif name == "Build deterministic host-tools bundle in CI":
            job_id = int(incident.F39_PROFILE.host_handoff_producer_job_id)
        elif name == "Verify immutable production host capabilities":
            job_id = int(incident.F39_PROFILE.host_verifier_job_id)
        else:
            job_id = 170000000000 + index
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


def _e61_consumer() -> dict[str, str]:
    return {
        "target_sha": "a" * 40,
        "deploy_run_id": "60000000901",
        "deploy_run_attempt": "1",
        "security_run_id": "60000000902",
        "security_run_attempt": "1",
        "autodeploy_run_id": "60000000903",
        "autodeploy_run_attempt": "2",
    }


def _pin_with_payload(pin: incident.ArtifactPin, raw: bytes) -> incident.ArtifactPin:
    return replace(
        pin,
        digest=f"sha256:{hashlib.sha256(raw).hexdigest()}",
        size=len(raw),
    )


def _e61_receipt_bytes(
    *, source_sha: str, release_slug: str, archive_sha: str,
    outer_artifact_id: str, outer_artifact_digest: str,
    workflow_run_id: str, classifier_run_id: str,
) -> bytes:
    value = {
        "schema_version": 1,
        "kind": "platform-candidate-acceptance",
        "status": "passed",
        "source_sha": source_sha,
        "release_slug": release_slug,
        "artifact_sha256": archive_sha,
        "outer_artifact_id": outer_artifact_id,
        "outer_artifact_digest": outer_artifact_digest,
        "workflow_run_id": workflow_run_id,
        "workflow_run_attempt": "1",
        "classifier_run_id": classifier_run_id,
        "classifier_run_attempt": "1",
        "security_provenance_digest": "f" * 64,
        "baseline_runtime_proof_digest": None,
        "public_source_id": candidate_receipt.PUBLIC_SOURCE,
        "public_fixture_manifest_sha256": "1" * 64,
        "journey_report_sha256": "2" * 64,
        "cleanup_receipt_sha256": "3" * 64,
        "journeys": list(candidate_receipt.EXPECTED_JOURNEYS),
        "test_counts": dict(candidate_receipt.EXPECTED_COUNTS),
        "checks": {key: "passed" for key in candidate_receipt.EXPECTED_CHECKS},
    }
    return incident._canonical(value)


def _e61_artifact_row(
    pin: incident.ArtifactPin, *, run_id: str, source_sha: str,
) -> dict[str, object]:
    return {
        "id": pin.artifact_id,
        "name": pin.name,
        "digest": pin.digest,
        "size_in_bytes": pin.size,
        "expired": False,
        "expires_at": "2999-01-01T00:00:00Z",
        "workflow_run": {
            "id": int(run_id), "head_sha": source_sha, "head_branch": "dev",
        },
    }


class _FakeE61Api:
    """In-memory exact API projection used by the E61 CLI test only."""

    def __init__(
        self,
        *,
        runs: dict[str, dict[str, object]],
        jobs: dict[tuple[str, str], list[dict[str, object]]],
        artifacts: dict[str, list[dict[str, object]]],
        downloads: dict[int, bytes],
        statuses: dict[str, list[dict[str, object]]],
        auto_workflow_id: int,
    ) -> None:
        self.runs = runs
        self.jobs = jobs
        self.artifacts = artifacts
        self.downloads = downloads
        self.statuses = statuses
        self.deploy_workflow = {
            "id": incident.DEPLOY_WORKFLOW_ID,
            "path": incident.DEPLOY_WORKFLOW_PATH,
            "name": provenance.DEPLOY_WORKFLOW_NAME,
            "state": "active",
        }
        self.security_workflow = {
            "id": incident.SECURITY_WORKFLOW_ID,
            "path": ".github/workflows/platform-security.yml",
            "name": provenance.SECURITY_WORKFLOW_NAME,
            "state": "active",
        }
        self.auto_workflow = {
            "id": auto_workflow_id,
            "path": provenance.AUTODEPLOY_WORKFLOW_PATH,
            "name": provenance.AUTODEPLOY_WORKFLOW_NAME,
            "state": "active",
        }

    def _json(self, path: str, **_kwargs: object) -> object:
        workflows = {
            f"/actions/workflows/{incident.DEPLOY_WORKFLOW_ID}": self.deploy_workflow,
            f"/actions/workflows/{incident.SECURITY_WORKFLOW_ID}": self.security_workflow,
            "/actions/workflows/platform-production-autodeploy.yml": self.auto_workflow,
            f"/actions/workflows/{self.auto_workflow['id']}": self.auto_workflow,
        }
        if path in workflows:
            return copy.deepcopy(workflows[path])
        if path.startswith("/commits/"):
            sha = path.removeprefix("/commits/").split("/", 1)[0]
            return copy.deepcopy(self.statuses.get(sha, []))
        raise AssertionError("unexpected fake GitHub API route")

    def security_run(self, run_id: str) -> dict[str, object]:
        return copy.deepcopy(self.runs[run_id])

    def security_jobs(self, run_id: str, run_attempt: str) -> list[dict[str, object]]:
        return copy.deepcopy(self.jobs[(run_id, run_attempt)])

    def backup_workflow(self, path: str) -> dict[str, object]:
        self.assert_backup_workflow_path(path)
        return {
            "id": incident.BACKUP_WORKFLOW_ID,
            "path": path,
            "state": "active",
        }

    @staticmethod
    def assert_backup_workflow_path(path: str) -> None:
        if path != ".github/workflows/platform-production-backup.yml":
            raise AssertionError("unexpected fake backup workflow path")

    def backup_artifacts(self, run_id: str) -> list[dict[str, object]]:
        return copy.deepcopy(self.artifacts.get(run_id, []))

    def download_artifact(self, _run_id: str, artifact_id: int, max_bytes: int) -> bytes:
        if max_bytes != incident.MAX_SMALL_ARTIFACT_BYTES:
            raise AssertionError("small evidence ZIP lost its exact download bound")
        return self.downloads[artifact_id]


def _e61_cli_fixture(
    *, verifier_sha: str,
) -> tuple[incident.FrozenIncidentProfile, dict[str, str], _FakeE61Api,
           dict[str, str], dict[str, object]]:
    base = replace(incident.E61_PROFILE, verifier_host_tools_sha=verifier_sha)
    consumer = _e61_consumer()
    target_archive_sha = "a" * 64
    baseline_archive_sha = "b" * 64
    target_release_json_sha = "c" * 64
    baseline_release_json_sha = "d" * 64
    target_unit_config_sha = "e" * 64

    route_manifest = ci_classifier.classify(
        ["platform/apps/platform_web/src/main.py"],
        event="push", target_sha=base.source_sha, branch="dev",
    )
    route_zip = _zip_payload({
        "classifier-manifest.json": json.dumps(
            route_manifest, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8"),
    })

    backup_receipt = {
        "schema": 1,
        "kind": "platform_source_bound_backup_success",
        "repository": incident.REPOSITORY,
        "ref": "refs/heads/dev",
        "operation": "create",
        "source_security_run_id": base.security_run_id,
        "source_security_run_attempt": base.security_attempt,
        "source_sha": base.source_sha,
        "backup_workflow_path": ".github/workflows/platform-production-backup.yml",
        "backup_run_id": base.backup_run_id,
        "backup_run_attempt": base.backup_attempt,
        "backup_head_sha": base.source_sha,
        "archive_name": "platformdb-20261219T000000Z.dump",
        "format_version": 2,
        "archive_sha256": "f" * 64,
        "archive_size_bytes": 8192,
        "created": True,
        "restore_verified": True,
        "alembic_revision_verified": True,
        "restored_table_count": 137,
        "retained_pair_count": 1,
        "rotation_mode": "rotate-existing",
    }
    backup_zip = _zip_payload({
        "platform-backup-success-receipt.json": incident._canonical(backup_receipt),
    })

    deploy_input = {
        "schema": 1,
        "mode": "preflight",
        "runtime_profile": "baseline",
        "release_slug": base.release_slug,
        "target_sha": base.source_sha,
        "artifact_remote_dir": "/tmp/old-sparky-platform-artifact-60000000901-1",
        "classifier_run_id": base.security_run_id,
        "classifier_run_attempt": base.security_attempt,
        "web_compression": "enabled",
    }
    deploy_input_zip = _zip_payload({
        "platform-production-deploy-input.json": incident._canonical(deploy_input),
    })
    handoff = {
        "schema": 1,
        "target_sha": base.source_sha,
        "host_tools_sha": base.incident_host_tools_sha,
        "artifact_id": str(base.host_bundle.artifact_id),
        "artifact_name": base.host_bundle.name,
        "artifact_size": str(base.host_bundle.size),
        "artifact_digest": base.host_bundle.digest.removeprefix("sha256:"),
        "bundle_sha256": "1" * 64,
        "manifest_sha256": "2" * 64,
        "capabilities_sha256": "3" * 64,
        "files_contract_sha256": "4" * 64,
        "modes_contract_sha256": "5" * 64,
        "producer_workflow_path": incident.DEPLOY_WORKFLOW_PATH,
        "source_ref": "refs/heads/dev",
        "source_digest": base.source_sha,
        "producer_run_id": base.deploy_run_id,
        "producer_run_attempt": base.deploy_attempt,
        "producer_job_id": base.host_handoff_producer_job_id,
    }
    handoff_zip = _zip_payload({
        "platform-host-tools-handoff.json": incident._canonical(handoff),
    })

    f39_consumer = {
        "target_sha": base.source_sha,
        "deploy_run_id": base.deploy_run_id,
        "deploy_run_attempt": base.deploy_attempt,
        "security_run_id": base.security_run_id,
        "security_run_attempt": base.security_attempt,
        "autodeploy_run_id": base.autodeploy_run_id,
        "autodeploy_run_attempt": base.autodeploy_attempt,
    }
    nested_row = _f39_incident_row()
    nested_proof = incident.build_frozen_proof(
        f39_consumer, nested_row, profile=incident.F39_PROFILE,
    )
    nested_raw = incident._canonical(nested_proof)
    nested_zip = _zip_payload({incident.F39_PROOF_MEMBER: nested_raw})

    target_receipt = _e61_receipt_bytes(
        source_sha=base.source_sha,
        release_slug=base.release_slug,
        archive_sha=target_archive_sha,
        outer_artifact_id=str(base.release_artifact.artifact_id),
        outer_artifact_digest=base.release_artifact.digest,
        workflow_run_id=base.deploy_run_id,
        classifier_run_id=base.security_run_id,
    )
    baseline_receipt = _e61_receipt_bytes(
        source_sha=base.previous_source_sha,
        release_slug=base.previous_release_slug,
        archive_sha=baseline_archive_sha,
        outer_artifact_id=str(base.previous_release_artifact.artifact_id),
        outer_artifact_digest=base.previous_release_artifact.digest,
        workflow_run_id=base.deploy_run_id,
        classifier_run_id=base.security_run_id,
    )
    compatibility = incident._canonical({
        "schema_version": 1,
        "kind": "platform-candidate-baseline-compatibility",
        "status": "passed",
        "baseline": {
            "source_sha": base.previous_source_sha,
            "release_slug": base.previous_release_slug,
            "artifact_sha256": baseline_archive_sha,
            "release_json_sha256": baseline_release_json_sha,
            "outer_artifact_id": str(base.previous_release_artifact.artifact_id),
            "outer_artifact_digest": base.previous_release_artifact.digest,
            "run_id": base.previous_run_id,
            "run_attempt": "1",
        },
        "candidate": {
            "source_sha": base.source_sha,
            "release_slug": base.release_slug,
            "artifact_sha256": target_archive_sha,
            "release_json_sha256": target_release_json_sha,
            "outer_artifact_id": str(base.release_artifact.artifact_id),
            "outer_artifact_digest": base.release_artifact.digest,
            "run_id": base.deploy_run_id,
            "run_attempt": base.deploy_attempt,
        },
        "alembic": {
            "baseline_head": "head_1",
            "candidate_head": "head_1",
            "baseline_revisions_sha256": "6" * 64,
            "candidate_revisions_sha256": "6" * 64,
            "revision_count": 4,
        },
        "checks": {
            "authenticated_archive_metadata": "passed",
            "release_manifest_identity": "passed",
            "single_alembic_head": "passed",
            "exact_revision_inventory": "passed",
        },
    })
    target_zip = _zip_payload({"gate-receipt.json": target_receipt})
    baseline_zip = _zip_payload({
        "gate-receipt.json": baseline_receipt,
        "compatibility-receipt.json": compatibility,
    })

    host = {
        "schema": 1,
        "status": "opened_release_verified",
        "source_sha": base.source_sha,
        "release_slug": base.release_slug,
        "release_json_sha256": target_release_json_sha,
        "archive_sha256": target_archive_sha,
        "candidate_receipt_sha256": hashlib.sha256(target_receipt).hexdigest(),
        "candidate_unit_config_sha256": target_unit_config_sha,
        "baseline_source_sha": base.previous_source_sha,
        "baseline_release_slug": base.previous_release_slug,
        "baseline_release_json_sha256": baseline_release_json_sha,
        "baseline_receipt_sha256": hashlib.sha256(baseline_receipt).hexdigest(),
        "baseline_compatibility_receipt_sha256": hashlib.sha256(compatibility).hexdigest(),
        "workflow_run_id": base.deploy_run_id,
        "workflow_run_attempt": base.deploy_attempt,
        "classifier_run_id": base.security_run_id,
        "classifier_run_attempt": base.security_attempt,
        "operation_id": "op_e61_cli_fixture",
        "opened_receipt_sha256": "7" * 64,
        "host_proof_sha256": "8" * 64,
        "transaction_pending": False,
        "systemd_runtime_policy_validated": True,
        "http_health_validated": True,
        "write_performed": False,
        "workflow_conclusion_attested": False,
    }
    active = {
        "schema": 1,
        "source_sha": base.source_sha,
        "release_slug": base.release_slug,
        "release_json_sha256": target_release_json_sha,
        "current_link_dev": 1,
        "current_link_ino": 2,
        "release_dev": 1,
        "release_ino": 3,
        "pending_operation": False,
    }

    route_pin = _pin_with_payload(base.security_route, route_zip)
    backup_pin = _pin_with_payload(base.backup_artifact, backup_zip)
    deploy_input_pin = _pin_with_payload(base.deploy_input, deploy_input_zip)
    handoff_pin = _pin_with_payload(base.host_handoff, handoff_zip)
    target_pin = _pin_with_payload(base.target_acceptance, target_zip)
    baseline_pin = _pin_with_payload(base.baseline_acceptance, baseline_zip)
    nested_pin = _pin_with_payload(base.nested_proof_pin, nested_zip)
    profile = replace(
        base,
        security_route=route_pin,
        backup_artifact=backup_pin,
        deploy_input=deploy_input_pin,
        host_handoff=handoff_pin,
        target_acceptance=target_pin,
        baseline_acceptance=baseline_pin,
        nested_proof_pin=nested_pin,
    )

    def run_row(
        *, run_id: str, workflow_id: int, path: str, name: str, source_sha: str,
        event: str, status: str, conclusion: str | None, attempt: str,
        display_title: str | None = None,
    ) -> dict[str, object]:
        repository = {
            "full_name": incident.REPOSITORY,
            "name": "old_sparky",
            "owner": {"login": "StrayForest"},
        }
        row: dict[str, object] = {
            "id": int(run_id),
            "workflow_id": workflow_id,
            "path": path,
            "name": name,
            "run_attempt": int(attempt),
            "head_branch": "dev",
            "head_sha": source_sha,
            "event": event,
            "status": status,
            "conclusion": conclusion,
            "html_url": f"https://github.com/{incident.REPOSITORY}/actions/runs/{run_id}",
            "repository": repository,
            "head_repository": copy.deepcopy(repository),
        }
        if display_title is not None:
            row["display_title"] = display_title
        return row

    auto_workflow_id = 339062753
    runs = {
        consumer["deploy_run_id"]: run_row(
            run_id=consumer["deploy_run_id"], workflow_id=incident.DEPLOY_WORKFLOW_ID,
            path=incident.DEPLOY_WORKFLOW_PATH, name=provenance.DEPLOY_WORKFLOW_NAME,
            source_sha=consumer["target_sha"], event="workflow_dispatch",
            status="in_progress", conclusion=None, attempt=consumer["deploy_run_attempt"],
        ),
        profile.security_run_id: run_row(
            run_id=profile.security_run_id, workflow_id=incident.SECURITY_WORKFLOW_ID,
            path=".github/workflows/platform-security.yml", name=provenance.SECURITY_WORKFLOW_NAME,
            source_sha=profile.source_sha, event="push", status="completed",
            conclusion="success", attempt=profile.security_attempt,
        ),
        profile.autodeploy_run_id: run_row(
            run_id=profile.autodeploy_run_id, workflow_id=auto_workflow_id,
            path=provenance.AUTODEPLOY_WORKFLOW_PATH, name=provenance.AUTODEPLOY_WORKFLOW_NAME,
            source_sha=profile.source_sha, event="workflow_run", status="completed",
            conclusion="success", attempt=profile.autodeploy_attempt,
            display_title=provenance.AUTODEPLOY_WORKFLOW_NAME,
        ),
        profile.backup_run_id: run_row(
            run_id=profile.backup_run_id, workflow_id=incident.BACKUP_WORKFLOW_ID,
            path=".github/workflows/platform-production-backup.yml",
            name="Platform backup/probe create", source_sha=profile.source_sha,
            event="workflow_dispatch", status="completed", conclusion="success",
            attempt=profile.backup_attempt,
            display_title=(
                f"Platform backup/probe create s{profile.security_run_id}."
                f"{profile.security_attempt} {profile.source_sha}"
            ),
        ),
        profile.deploy_run_id: run_row(
            run_id=profile.deploy_run_id, workflow_id=incident.DEPLOY_WORKFLOW_ID,
            path=incident.DEPLOY_WORKFLOW_PATH, name=provenance.DEPLOY_WORKFLOW_NAME,
            source_sha=profile.source_sha, event="workflow_dispatch",
            status="completed", conclusion="failure", attempt=profile.deploy_attempt,
            display_title=provenance.DEPLOY_WORKFLOW_NAME,
        ),
    }
    previous_run = run_row(
        run_id=profile.previous_run_id, workflow_id=incident.DEPLOY_WORKFLOW_ID,
        path=incident.DEPLOY_WORKFLOW_PATH, name=provenance.DEPLOY_WORKFLOW_NAME,
        source_sha=profile.previous_source_sha, event="workflow_dispatch",
        status="completed", conclusion="success", attempt="1",
    )
    runs[profile.previous_run_id] = previous_run

    security_jobs: list[dict[str, object]] = []
    required_security_jobs = sorted(
        provenance.FROZEN_REQUIRED_SECURITY_JOBS | provenance.RECOVERY_SKIPPED_SECURITY_JOBS
    )
    for index, name in enumerate(required_security_jobs, start=1):
        security_jobs.append({
            "id": 180000000000 + index,
            "name": name,
            "run_id": int(profile.security_run_id),
            "run_attempt": int(profile.security_attempt),
            "head_sha": profile.source_sha,
            "status": "completed",
            "conclusion": (
                "skipped" if name in provenance.RECOVERY_SKIPPED_SECURITY_JOBS
                or name == "Trusted dev immutable release runtime" else "success"
            ),
        })

    auto_jobs = [
        {
            "id": 181000000001,
            "name": "Verify exact source-bound restore-verified backup",
            "run_id": int(profile.autodeploy_run_id),
            "run_attempt": int(profile.autodeploy_attempt),
            "head_sha": profile.source_sha,
            "status": "completed",
            "conclusion": "success",
            "steps": [{
                "name": "Verify exact source-bound restore-verified backup",
                "status": "completed", "conclusion": "success",
            }],
        },
        {
            "id": 181000000002,
            "name": provenance.AUTODEPLOY_DISPATCH_JOB_NAME,
            "run_id": int(profile.autodeploy_run_id),
            "run_attempt": int(profile.autodeploy_attempt),
            "head_sha": profile.source_sha,
            "status": "completed",
            "conclusion": "success",
            "steps": [{
                "name": provenance.AUTODEPLOY_DISPATCH_STEP_NAME,
                "status": "completed", "conclusion": "success",
            }],
        },
    ]
    backup_jobs = [{
        "id": profile.backup_job_id,
        "name": "Create restore-verified backup",
        "run_id": int(profile.backup_run_id),
        "run_attempt": int(profile.backup_attempt),
        "head_sha": profile.source_sha,
        "status": "completed",
        "conclusion": "success",
    }]
    deploy_jobs = _f39_deploy_jobs()
    for index, job in enumerate(deploy_jobs, start=1):
        job["id"] = (
            profile.failed_job_id if job["name"] == profile.failed_job_name
            else int(profile.host_handoff_producer_job_id)
            if job["name"] == "Build deterministic host-tools bundle in CI"
            else int(profile.host_verifier_job_id)
            if job["name"] == "Verify immutable production host capabilities"
            else 182000000000 + index
        )
        job["run_id"] = int(profile.deploy_run_id)
        job["run_attempt"] = int(profile.deploy_attempt)
        job["head_sha"] = profile.source_sha
        if job["name"] == "Verify and seal exact target and baseline archives":
            steps = job["steps"]
            for step in steps:
                if step["name"] == "Authenticate exact incident baseline input proof":
                    step["name"] = profile.sealer_auth_step
                    step["conclusion"] = profile.sealer_auth_conclusion

    consumer_host_job_id = 199999999991
    current_host_job = {
        "id": consumer_host_job_id,
        "name": "Verify immutable production host capabilities",
        "run_id": int(consumer["deploy_run_id"]),
        "run_attempt": int(consumer["deploy_run_attempt"]),
        "head_sha": consumer["target_sha"],
        "status": "completed",
        "conclusion": "success",
        "steps": [
            {"name": name, "status": "completed", "conclusion": "success"}
            for name in profile.proof_steps
        ],
    }
    jobs = {
        (profile.security_run_id, profile.security_attempt): security_jobs,
        (profile.autodeploy_run_id, profile.autodeploy_attempt): auto_jobs,
        (profile.backup_run_id, profile.backup_attempt): backup_jobs,
        (profile.deploy_run_id, profile.deploy_attempt): deploy_jobs,
        (consumer["deploy_run_id"], consumer["deploy_run_attempt"]): [current_host_job],
    }

    artifacts: dict[str, list[dict[str, object]]] = {}
    downloads: dict[int, bytes] = {
        route_pin.artifact_id: route_zip,
        backup_pin.artifact_id: backup_zip,
        deploy_input_pin.artifact_id: deploy_input_zip,
        handoff_pin.artifact_id: handoff_zip,
        target_pin.artifact_id: target_zip,
        baseline_pin.artifact_id: baseline_zip,
        nested_pin.artifact_id: nested_zip,
    }

    def add_pin(pin: incident.ArtifactPin, run_id: str, source_sha: str) -> None:
        artifacts.setdefault(run_id, []).append(
            _e61_artifact_row(pin, run_id=run_id, source_sha=source_sha),
        )

    for pin in (route_pin, base.security_runtime):
        add_pin(pin, profile.security_run_id, profile.source_sha)
    add_pin(backup_pin, profile.backup_run_id, profile.source_sha)
    for pin in (
        deploy_input_pin, handoff_pin, profile.host_bundle, profile.release_artifact,
        profile.candidate_handoff, target_pin, baseline_pin, nested_pin,
    ):
        add_pin(pin, profile.deploy_run_id, profile.source_sha)
    add_pin(profile.previous_release_artifact, profile.previous_run_id, profile.previous_source_sha)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    def attempt_url(run_id: str, attempt: str) -> str:
        return f"https://github.com/{incident.REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}"

    statuses = {
        profile.source_sha: [
            {
                "id": 190000000001,
                "context": provenance.SECURITY_STATUS_CONTEXT,
                "state": "success",
                "description": provenance.SECURITY_SUCCESS_DESCRIPTION,
                "target_url": attempt_url(profile.security_run_id, profile.security_attempt),
                "updated_at": now,
                "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            },
            {
                "id": 190000000002,
                "context": provenance.DEPLOY_STATUS_CONTEXT,
                "state": "failure",
                "description": provenance.DEPLOY_FAILURE_DESCRIPTION,
                "target_url": attempt_url(profile.deploy_run_id, profile.deploy_attempt),
                "updated_at": now,
                "creator": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            },
        ],
    }
    api = _FakeE61Api(
        runs=runs, jobs=jobs, artifacts=artifacts, downloads=downloads,
        statuses=statuses, auto_workflow_id=auto_workflow_id,
    )
    env = {
        "GITHUB_REPOSITORY": incident.REPOSITORY,
        "GITHUB_REF": "refs/heads/dev",
        "GITHUB_ACTOR": "github-actions[bot]",
        "GITHUB_SHA": consumer["target_sha"],
        "TARGET_SHA": consumer["target_sha"],
        "GITHUB_RUN_ID": consumer["deploy_run_id"],
        "GITHUB_RUN_ATTEMPT": consumer["deploy_run_attempt"],
        "SECURITY_RUN_ID": consumer["security_run_id"],
        "SECURITY_RUN_ATTEMPT": consumer["security_run_attempt"],
        "AUTODEPLOY_RUN_ID": consumer["autodeploy_run_id"],
        "AUTODEPLOY_RUN_ATTEMPT": consumer["autodeploy_run_attempt"],
        "WORKFLOW_MODE": "deploy",
        "HOST_TOOLS_SHA": profile.verifier_host_tools_sha,
        "GH_TOKEN": "synthetic-test-token-never-sent",
        "ACTIVE_BASELINE_JSON": incident._canonical(active).decode("ascii").rstrip("\n"),
    }
    return profile, consumer, api, env, host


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

        for profile in (incident.RC7_PROFILE, incident.RA8B_PROFILE, incident.R2A9_PROFILE, incident.R893_PROFILE):
            with self.subTest(profile=profile.name):
                self._assert_recovered_host(profile)

    def _assert_recovered_host(self, profile: incident.FrozenIncidentProfile) -> None:
        digests = incident._RECOVERED_HOST_DIGESTS[profile]
        host = {
            **_f39_host_proof(), **digests,
            "source_sha": profile.source_sha, "release_slug": profile.release_slug,
            "workflow_run_id": profile.deploy_run_id, "workflow_run_attempt": "1",
            "classifier_run_id": profile.security_run_id, "classifier_run_attempt": "1",
            "baseline_source_sha": profile.previous_source_sha,
            "baseline_release_slug": profile.previous_release_slug,
        }
        options = {"host_tools_sha": profile.verifier_host_tools_sha, "profile": profile}
        if profile in (incident.RA8B_PROFILE, incident.R2A9_PROFILE, incident.R893_PROFILE):
            # Never include the real operation ID. Only the matching synthetic result may pass.
            with self.assertRaisesRegex(incident.IncidentBaselineError, f"{profile.name}_host_output_invalid"):
                incident.validate_frozen_host_readonly_proof(host, **options)
            expected = hashlib.sha256(incident._canonical(host)).hexdigest()
            with mock.patch.object(incident, f"{profile.name.upper()}_HOST_OUTPUT_SHA256", expected):
                self.assertEqual(incident.validate_frozen_host_readonly_proof(host, **options), host)
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_frozen_host_readonly_proof({**host, "operation_id": "wrong"}, **options)
        else:
            self.assertEqual(incident.validate_frozen_host_readonly_proof(host, **options), host)
        invalid = {
            **dict.fromkeys(digests, "f" * 64),
            "source_sha": incident.R4ED_PROFILE.source_sha, "workflow_run_attempt": "2",
            "classifier_run_id": "1", "baseline_release_slug": profile.release_slug,
            "transaction_pending": True, "write_performed": True, "workflow_conclusion_attested": True,
            "systemd_runtime_policy_validated": False, "http_health_validated": False,
        }
        for field, rejected in invalid.items():
            with self.subTest(recovered_host=field), self.assertRaises(incident.IncidentBaselineError):
                incident.validate_frozen_host_readonly_proof({**host, field: rejected}, **options)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_frozen_host_readonly_proof(
                host, host_tools_sha=incident.R4ED_PROFILE.verifier_host_tools_sha, profile=profile,
            )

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

        profile = incident.R4ED_PROFILE
        self.assertEqual(profile.source_sha, "4ed8305f2ac9cbb49a105ba18439971bf7450a9c")
        self.assertEqual(profile.release_artifact.artifact_id, 17479589395)
        self.assertEqual(incident._profile_for_command("create-r4ed-proof"), profile)
        self.assertEqual(incident._profile_for_command("verify-r4ed-proof-artifact"), profile)
        frozen = {key: "d" * 64 for key in profile.incident_keys}
        frozen.update({
            "source_sha": profile.source_sha, "release_slug": profile.release_slug,
            "deploy_run_id": "50900925906", "deploy_run_attempt": "1",
            "failed_job_id": "157125803064", "failed_step": "Run production preflight or deployment",
            "security_run_id": "50897835023", "security_run_attempt": "1",
            "autodeploy_run_id": "50900515355", "autodeploy_run_attempt": "1",
            "backup_run_id": "50900572381", "backup_run_attempt": "1",
            "actual_deployment_receipt_absent": "true", "host_tools_sha": profile.incident_host_tools_sha,
            "previous_source_sha": profile.previous_source_sha,
            "previous_release_slug": profile.previous_release_slug,
        })
        for field, pin in (
            ("classifier", profile.security_route), ("security_runtime", profile.security_runtime),
            ("backup", profile.backup_artifact), ("deploy_input", profile.deploy_input),
            ("host_tools_handoff", profile.host_handoff), ("host_tools_bundle", profile.host_bundle),
            ("release", profile.release_artifact), ("previous_release", profile.previous_release_artifact),
            ("target_acceptance", profile.target_acceptance), ("baseline_acceptance", profile.baseline_acceptance),
            ("candidate_handoff", profile.candidate_handoff),
        ):
            frozen[f"{field}_artifact_id"] = str(pin.artifact_id)
            frozen[f"{field}_artifact_digest"] = pin.digest
        sealed = incident.build_frozen_proof(consumer, frozen, profile=profile)
        self.assertEqual(incident.validate_frozen_proof(sealed, consumer, profile=profile), sealed)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_frozen_proof(sealed, wrong_consumer, profile=profile)
        for key in ("source_sha", "deploy_run_id", "release_slug", "failed_job_id", "failed_step",
                    "security_run_id", "previous_source_sha", "actual_deployment_receipt_absent",
                    "release_artifact_id", "release_artifact_digest", "host_tools_sha"):
            with self.subTest(r4ed_field=key), self.assertRaises(incident.IncidentBaselineError):
                bad = dict(sealed, incident={**frozen, key: "wrong"})
                incident.validate_frozen_proof(bad, consumer, profile=profile)

        active = {
            "schema": 1, "source_sha": profile.source_sha, "release_slug": profile.release_slug,
            "release_json_sha256": frozen["release_json_sha256"], "current_link_dev": 1,
            "current_link_ino": 2, "release_dev": 1, "release_ino": 3, "pending_operation": False,
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sealed-r4ed-baseline-input.json"
            raw = incident._canonical(sealed)
            path.write_bytes(raw)
            path.chmod(0o600)
            env = {
                "R4ED_BASELINE_PROOF_PATH": str(path),
                "R4ED_BASELINE_PROOF_AUTHENTICATED": "true",
                "R4ED_BASELINE_PROOF_SHA256": hashlib.sha256(raw).hexdigest(),
            }
            for mode, overrides in (
                ("baseline-reconcile", {}), ("recovery-deploy", {}), ("deploy", {"pending_operation": True}),
                ("deploy", {"source_sha": "e" * 40}), ("deploy", {"release_slug": profile.previous_release_slug}),
                ("deploy", {"release_json_sha256": "f" * 64}),
            ):
                with self.subTest(mode=mode, changes=overrides), self.assertRaises(incident.IncidentBaselineError):
                    incident.load_r4ed_predecessor(
                        {**active, **overrides}, consumer, env=env, mode=mode,
                        host_tools_sha=profile.verifier_host_tools_sha,
                    )
            path.write_bytes(raw + b"\n")
            with self.assertRaises(incident.IncidentBaselineError):
                incident.load_r4ed_predecessor(
                    active, consumer, env=env, mode="deploy", host_tools_sha=profile.verifier_host_tools_sha,
                )

        for profile, loader, source, artifact_id, deploy, failed, security, auto, backup in (
            (incident.RC7_PROFILE, incident.load_rc7_predecessor,
             "c7ecad385add59c2fcad73e4f60d3a9904c072d7", 17948730257,
             "52040346712", "160909901509", "52038948425", "52040122715", "52040162737"),
            (incident.RA8B_PROFILE, incident.load_ra8b_predecessor,
             "a8b599d7ce5c342b7433d5d9e35b3835e6631f9f", 18100544651,
             "52417854640", "162149383796", "52415998278", "52417549376", "52417592898"),
            (incident.R2A9_PROFILE, incident.load_r2a9_predecessor,
             "2a9e17dd6d5cb24e3deec6b252908b00443d576f", 18231683674,
             "52730588491", "163207624151", "52728920801", "52730158911", "52730250406"),
            (incident.R893_PROFILE, incident.load_r893_predecessor,
             "893d65cb1f03e6910fecfe8bf4f4a5d5349da545", 18399521966,
             "53134487318", "164540286990", "53133496583", "53134283959", "53134320830"),
        ):
            with self.subTest(profile=profile.name):
                self.assertEqual(profile.source_sha, source)
                self.assertEqual(profile.release_artifact.artifact_id, artifact_id)
                self.assertEqual(profile.deploy_run_id, deploy)
                self.assertEqual(profile.failed_job_id, int(failed))
                self.assertEqual(profile.security_run_id, security)
                self.assertEqual(profile.autodeploy_run_id, auto)
                self.assertEqual(profile.backup_run_id, backup)
                self._assert_recovered_proof(profile, loader)
                if profile is incident.R893_PROFILE:
                    self.assertEqual(profile.release_slug, "gha-53134487318-1-893d65cb1f03")
                    self.assertEqual(profile.previous_source_sha, "6fe4d7017c3ee019a6d7b07c6d968cf1f10f5f9f")
                    self.assertEqual(profile.previous_release_slug, "gha-53058530331-1-6fe4d7017c3e")
                    self.assertEqual(profile.failed_step_number, 26)
                    self.assertEqual(profile.verifier_host_tools_sha, "06f091310f276bcd1cea6a430a3bfad72b49ad74")
                    self.assertEqual(profile.incident_host_tools_sha, profile.verifier_host_tools_sha)
                if profile in (incident.R2A9_PROFILE, incident.R893_PROFILE):
                    self.assertEqual(profile.security_job_count, 26)
                    self._assert_recovered_acceptance(profile)

    def _assert_recovered_acceptance(self, p: incident.FrozenIncidentProfile) -> None:
        host = dict(incident._RECOVERED_HOST_DIGESTS[p])
        baseline_archive = {
            incident.R2A9_PROFILE: "148a685a5c17e4d726fbfaa1d4e8c75eab2766656448a28f7e4a82986edba010",
            incident.R893_PROFILE: "b44f5b0a3a0db3f98c615aaabed062c431650d71ffbb75fde4505d65e651b0a5",
        }[p]
        baseline = {
            "source_sha": p.previous_source_sha, "release_slug": p.previous_release_slug,
            "artifact_sha256": baseline_archive, "release_json_sha256": host["baseline_release_json_sha256"],
            "outer_artifact_id": str(p.previous_release_artifact.artifact_id),
            "outer_artifact_digest": p.previous_release_artifact.digest,
            "run_id": p.previous_run_id, "run_attempt": "1",
        }
        candidate = {
            "source_sha": p.source_sha, "release_slug": p.release_slug,
            "artifact_sha256": host["archive_sha256"], "release_json_sha256": host["release_json_sha256"],
            "outer_artifact_id": str(p.release_artifact.artifact_id),
            "outer_artifact_digest": p.release_artifact.digest, "run_id": p.deploy_run_id, "run_attempt": "1",
        }

        def gate(identity):
            return json.loads(_e61_receipt_bytes(
                source_sha=identity["source_sha"], release_slug=identity["release_slug"],
                archive_sha=identity["artifact_sha256"], outer_artifact_id=identity["outer_artifact_id"],
                outer_artifact_digest=identity["outer_artifact_digest"], workflow_run_id=p.deploy_run_id,
                classifier_run_id=p.security_run_id,
            ))

        target = gate(candidate)
        prior = gate(baseline)
        if p is incident.R893_PROFILE:
            inventory = "6772f82d2e6345d36653e43e2a4c9bfbfaea8598d9a86678deae57a061945194"
            migration = {
                "baseline_head": "20261231_0062", "candidate_head": "20261231_0062",
                "baseline_revisions_sha256": inventory, "candidate_revisions_sha256": inventory,
                "revision_count": 63,
            }
            compatibility = {
                "schema_version": 1, "kind": "platform-candidate-baseline-compatibility", "status": "passed",
                "baseline": baseline, "candidate": candidate, "alembic": migration,
                "checks": {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                           "single_alembic_head": "passed", "exact_revision_inventory": "passed"},
            }
            self._assert_receipt_substitutions(p, host, target, prior, compatibility, (
                (compatibility, {"schema_version": 2}), (compatibility, {"runtime": {}}),
                (candidate, {"source_sha": p.previous_source_sha}), (baseline, {"run_id": p.deploy_run_id}),
                (migration, {"revision_count": 62}), (migration, {"candidate_head": "20261228_0061"}),
                (migration, {"baseline_head": "20261228_0061", "candidate_head": "20261228_0061"}),
                (migration, {"baseline_revisions_sha256": "5" * 64, "candidate_revisions_sha256": "5" * 64}),
                (prior, {"schema_version": 2}), (target, {"schema_version": 2}),
                (prior, {"security_provenance_digest": "9" * 64}),
            ))
            return

        binding = {
            "workflow_run_id": p.deploy_run_id, "workflow_run_attempt": "1", "database_oid": 777,
            "database_name": "platformdb_test", "database_schema": "platform",
            "job_id": "baseline-candidate-acceptance", "postgres_service_id_sha256": "1" * 64,
        }
        binding_sha = hashlib.sha256(incident._canonical(
            {**binding, "schema": "platformdb-test-binding-v1"},
        ).rstrip(b"\n")).hexdigest()
        prior.update(schema_version=2, database_oid=777, database_binding_sha256=binding_sha)
        runtime = {
            **binding, "database_binding_sha256": binding_sha, "schema_version": 1,
            "kind": "platform-candidate-baseline-runtime-compatibility", "status": "passed",
            "baseline_head": "20261228_0060", "pre_migration_head": "20261228_0060",
            "candidate_head": "20261228_0061", "post_migration_head": "20261228_0061",
            "baseline_source_sha": p.previous_source_sha, "candidate_source_sha": p.source_sha,
            "baseline_archive_sha256": baseline_archive, "candidate_archive_sha256": host["archive_sha256"],
            "baseline_acceptance_receipt_sha256": hashlib.sha256(incident._canonical(prior)).hexdigest(),
            "candidate_migration_receipt_sha256": "2" * 64, "post_migration_acceptance_receipt_sha256": "3" * 64,
            "journey_report_sha256": "4" * 64, "cleanup_receipt_sha256": "5" * 64,
            "journeys": list(candidate_receipt.EXPECTED_JOURNEYS),
            "test_counts": dict(candidate_receipt.RUNTIME_TEST_COUNTS),
        }
        migration = {
            "baseline_head": "20261228_0060", "candidate_head": "20261228_0061",
            "revision_count": 61, "candidate_revision_count": 62,
            "baseline_revisions_sha256": "cb2ffd8384f03cb18cbd556bda57f16f0239231a986a1c219f8225722fcfeb0e",
            "candidate_revisions_sha256": "0715c16f548032ff42afaae3e72627dcb09a97eeca3794c42e503f6f32c3b081",
            "added_revision": {
                "revision": "20261228_0061", "down_revision": ["20261228_0060"],
                "path": "alembic/versions/20261228_0061_profile_banner_removed.py",
                "sha256": "4bd9b633dbc18d7dc0f6bb06b3d0cb439e76b1b7929c880dbba51d41077e27d0",
            },
        }
        compatibility = {
            "schema_version": 2, "kind": "platform-candidate-baseline-compatibility", "status": "passed",
            "baseline": baseline, "candidate": candidate, "alembic": migration, "runtime": runtime,
            "checks": dict(candidate_receipt.COMPATIBILITY_V2_CHECKS),
        }
        self._assert_receipt_substitutions(p, host, target, prior, compatibility, (
            (compatibility, {"schema_version": 1}), (candidate, {"source_sha": p.previous_source_sha}),
            (baseline, {"run_id": p.deploy_run_id}), (migration, {"baseline_revisions_sha256": "5" * 64}),
            (migration["added_revision"], {"sha256": "b" * 64}),
            (migration["added_revision"], {"down_revision": ["20261228_0059"]}),
            (runtime, {"baseline_acceptance_receipt_sha256": "6" * 64}),
            (runtime, {"post_migration_head": "20261228_0060"}), (runtime, {"database_oid": 778}),
            (runtime, {"journeys": []}), (runtime, {"workflow_run_id": p.previous_run_id}),
            (prior, {"database_binding_sha256": "d" * 64}), (target, {"schema_version": 2}),
        ))

    def _assert_receipt_substitutions(self, p, host, target, prior, compatibility, substitutions):
        def validate():
            # Rebind ZIP, receipt and runtime hashes even for invalid inputs,
            # so refusal must come from the semantic checks.
            if p is incident.R2A9_PROFILE:
                compatibility["runtime_proof_sha256"] = hashlib.sha256(
                    incident._canonical(compatibility["runtime"]),
                ).hexdigest()
            target_raw, prior_raw, compat_raw = map(incident._canonical, (target, prior, compatibility))
            target_zip = _zip_payload({"gate-receipt.json": target_raw})
            prior_zip = _zip_payload({"gate-receipt.json": prior_raw, "compatibility-receipt.json": compat_raw})
            profile = replace(
                p, target_acceptance=_pin_with_payload(p.target_acceptance, target_zip),
                baseline_acceptance=_pin_with_payload(p.baseline_acceptance, prior_zip),
            )
            api = mock.Mock()
            api.backup_artifacts.return_value = [
                _e61_artifact_row(pin, run_id=p.deploy_run_id, source_sha=p.source_sha)
                for pin in (profile.target_acceptance, profile.baseline_acceptance)
            ]
            api.download_artifact.side_effect = [target_zip, prior_zip]
            host.update(
                candidate_receipt_sha256=hashlib.sha256(target_raw).hexdigest(),
                baseline_receipt_sha256=hashlib.sha256(prior_raw).hexdigest(),
                baseline_compatibility_receipt_sha256=hashlib.sha256(compat_raw).hexdigest(),
            )
            with mock.patch.object(incident, f"{p.name.upper()}_PROFILE", profile):
                return incident._validate_frozen_acceptance_artifacts(api, host, profile=profile)

        self.assertEqual(validate(), (host["candidate_receipt_sha256"], host["baseline_receipt_sha256"],
                                      prior["artifact_sha256"]))
        for doc, changes in substitutions:
            with self.subTest(substitution=tuple(changes)), mock.patch.dict(doc, changes):
                with self.assertRaises(incident.IncidentBaselineError):
                    validate()

    def _assert_recovered_materialization(self, p, loader, active, consumer, env, expected):
        other, _, fake, _, _ = _e61_cli_fixture(verifier_sha=p.verifier_host_tools_sha)
        fake.auto_workflow["id"] = 340729517
        fake.runs[other.autodeploy_run_id]["workflow_id"] = 340729517
        failed = fake.runs[other.deploy_run_id]
        fake.runs[p.deploy_run_id] = dict(failed, id=int(p.deploy_run_id), head_sha=p.source_sha)
        fake.runs[other.deploy_run_id] = dict(failed, status="in_progress", conclusion=None)
        jobs = _f39_deploy_jobs()
        skipped_proofs = ("a8b", "c7", "4ed", "1e61")
        if p is incident.R893_PROFILE:
            skipped_proofs = ("2a9", *skipped_proofs)
            jobs.append({
                "id": 164540183087, "name": "Cover production / Guard maintenance route",
                "run_attempt": 1, "status": "completed", "conclusion": "success",
                "steps": [{"name": "Apply exact maintenance policy", "status": "completed", "conclusion": "success"}],
            })
            self.assertEqual(len(jobs), 20)
        ids = {
            p.failed_job_name: p.failed_job_id,
            "Build deterministic host-tools bundle in CI": int(p.host_handoff_producer_job_id),
            "Verify immutable production host capabilities": int(p.host_verifier_job_id),
        }
        for job in jobs:
            job.update(run_id=int(p.deploy_run_id), head_sha=p.source_sha, id=ids.get(job["name"], job["id"]))
            if job["name"] == "Verify and seal exact target and baseline archives":
                for label in skipped_proofs:
                    job["steps"].append({
                        "name": f"Authenticate exact {label} predecessor baseline proof",
                        "status": "completed", "conclusion": "skipped",
                    })
            if job["name"] == p.failed_job_name:
                job["steps"].append({
                    "number": 35, "name": "Upload opened-release reconciliation evidence",
                    "status": "completed", "conclusion": "skipped",
                })
        fake.jobs[(p.deploy_run_id, "1")] = jobs
        projection = sorted([
            [j["id"], j["name"], j["conclusion"],
             [[s.get("number"), s["name"], s["conclusion"]] for s in j["steps"]]]
            for j in jobs
        ])
        synthetic = {"deploy": hashlib.sha256(incident._canonical(projection)).hexdigest()}
        fake.artifacts.clear()
        for pin in (
            p.security_route, p.security_runtime, p.backup_artifact, p.deploy_input, p.host_handoff,
            p.host_bundle, p.release_artifact, p.target_acceptance, p.baseline_acceptance, p.candidate_handoff,
            p.previous_release_artifact, _RELEASE_TIMING[p],
        ):
            source = p.previous_source_sha if pin.run_id == p.previous_run_id else p.source_sha
            fake.artifacts.setdefault(pin.run_id, []).append(
                _e61_artifact_row(pin, run_id=pin.run_id, source_sha=source),
            )
        options = {
            "env": dict(env, GITHUB_ACTOR="github-actions[bot]"),
            "mode": "deploy", "host_tools_sha": p.verifier_host_tools_sha,
        }
        with mock.patch.object(incident, "_api", return_value=fake), mock.patch.object(
            incident, "_RECOVERED_JOB_DIGESTS", {p: synthetic},
        ):
            self.assertEqual(loader(active, consumer, **options), expected)
            qa = next(j for j in jobs if j["name"] == "Dispatch automatic post-deploy live QA")
            with mock.patch.dict(qa, conclusion="success"), self.assertRaises(incident.IncidentBaselineError):
                loader(active, consumer, **options)
            with mock.patch.dict(fake.runs[p.deploy_run_id], run_attempt=2), self.assertRaises(
                incident.IncidentBaselineError,
            ):
                loader(active, consumer, **options)
            if p is incident.R893_PROFILE:
                guard = jobs[-1]
                for changes in ({"id": 1}, {"conclusion": "skipped"}, {"head_sha": p.previous_source_sha}):
                    with mock.patch.dict(guard, changes), self.assertRaises(incident.IncidentBaselineError):
                        loader(active, consumer, **options)
                jobs.pop()
                with self.assertRaises(incident.IncidentBaselineError):
                    loader(active, consumer, **options)

    def _assert_recovered_proof(self, profile: incident.FrozenIncidentProfile, loader) -> None:
        consumer = _consumer()
        if profile in _RELEASE_TIMING:
            other = incident.E61_PROFILE
            consumer.update(target_sha=other.source_sha, deploy_run_id=other.deploy_run_id,
                            security_run_id=other.security_run_id, autodeploy_run_id=other.autodeploy_run_id)
        wrong_consumer = dict(consumer, target_sha="e" * 40)
        self.assertIs(incident._profile_for_command(f"create-{profile.name}-proof"), profile)
        self.assertIs(incident._profile_for_command(f"verify-{profile.name}-proof-artifact"), profile)
        frozen = {key: "d" * 64 for key in profile.incident_keys}
        frozen.update({
            "source_sha": profile.source_sha, "release_slug": profile.release_slug,
            "deploy_run_id": profile.deploy_run_id, "deploy_run_attempt": "1",
            "failed_job_id": str(profile.failed_job_id), "failed_step": "Run production preflight or deployment",
            "security_run_id": profile.security_run_id, "security_run_attempt": "1",
            "autodeploy_run_id": profile.autodeploy_run_id, "autodeploy_run_attempt": "1",
            "backup_run_id": profile.backup_run_id, "backup_run_attempt": "1",
            "actual_deployment_receipt_absent": "true", "host_tools_sha": profile.incident_host_tools_sha,
            "previous_source_sha": profile.previous_source_sha,
            "previous_release_slug": profile.previous_release_slug,
        })
        for field, pin in (
            ("classifier", profile.security_route), ("security_runtime", profile.security_runtime),
            ("backup", profile.backup_artifact), ("deploy_input", profile.deploy_input),
            ("host_tools_handoff", profile.host_handoff), ("host_tools_bundle", profile.host_bundle),
            ("release", profile.release_artifact), ("previous_release", profile.previous_release_artifact),
            ("target_acceptance", profile.target_acceptance), ("baseline_acceptance", profile.baseline_acceptance),
            ("candidate_handoff", profile.candidate_handoff),
        ):
            frozen[f"{field}_artifact_id"] = str(pin.artifact_id)
            frozen[f"{field}_artifact_digest"] = pin.digest
        frozen.update(incident._RECOVERED_HOST_DIGESTS[profile])
        if profile in (incident.RA8B_PROFILE, incident.R2A9_PROFILE, incident.R893_PROFILE):
            frozen["host_readonly_output_sha256"] = getattr(incident, f"{profile.name.upper()}_HOST_OUTPUT_SHA256")
        frozen["release_archive_sha256"] = frozen.pop("archive_sha256")
        sealed = incident.build_frozen_proof(consumer, frozen, profile=profile)
        self.assertEqual(incident.validate_frozen_proof(sealed, consumer, profile=profile), sealed)
        with self.assertRaises(incident.IncidentBaselineError):
            incident.validate_frozen_proof(sealed, wrong_consumer, profile=profile)
        for key in ("source_sha", "deploy_run_id", "release_slug", "failed_job_id", "failed_step",
                    "security_run_id", "previous_source_sha", "actual_deployment_receipt_absent",
                    "release_artifact_id", "release_artifact_digest", "host_tools_sha"):
            with self.subTest(recovered_field=key), self.assertRaises(incident.IncidentBaselineError):
                bad = dict(sealed, incident={**frozen, key: "wrong"})
                incident.validate_frozen_proof(bad, consumer, profile=profile)

        active = {
            "schema": 1, "source_sha": profile.source_sha, "release_slug": profile.release_slug,
            "release_json_sha256": frozen["release_json_sha256"], "current_link_dev": 1,
            "current_link_ino": 2, "release_dev": 1, "release_ino": 3, "pending_operation": False,
        }
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / f"sealed-{profile.proof_member}"
            raw = incident._canonical(sealed)
            path.write_bytes(raw)
            path.chmod(0o600)
            env = {
                f"{profile.name.upper()}_BASELINE_PROOF_PATH": str(path),
                f"{profile.name.upper()}_BASELINE_PROOF_AUTHENTICATED": "true",
                f"{profile.name.upper()}_BASELINE_PROOF_SHA256": hashlib.sha256(raw).hexdigest(),
            }
            if profile in _RELEASE_TIMING:
                self._assert_recovered_materialization(profile, loader, active, consumer, env, frozen)
            for mode, overrides in (
                ("baseline-reconcile", {}), ("recovery-deploy", {}), ("deploy", {"pending_operation": True}),
                ("deploy", {"source_sha": "e" * 40}), ("deploy", {"release_slug": profile.previous_release_slug}),
                ("deploy", {"release_json_sha256": "f" * 64}),
            ):
                with self.subTest(mode=mode, changes=overrides), self.assertRaises(incident.IncidentBaselineError):
                    loader(
                        {**active, **overrides}, consumer, env=env, mode=mode,
                        host_tools_sha=profile.verifier_host_tools_sha,
                    )
            with self.assertRaises(incident.IncidentBaselineError):
                loader(
                    {**active, "source_sha": profile.previous_source_sha,
                     "release_slug": f"gha-{profile.deploy_run_id}-2-{profile.previous_source_sha[:12]}"},
                    consumer, env={}, mode="deploy", host_tools_sha=profile.verifier_host_tools_sha,
                )
            with self.assertRaises(incident.IncidentBaselineError):
                loader(
                    active, consumer, env={}, mode="deploy", host_tools_sha=profile.verifier_host_tools_sha,
                )
            with self.assertRaises(incident.IncidentBaselineError):
                incident.validate_frozen_proof(sealed, consumer, profile=incident.R4ED_PROFILE)
            for key in ("deploy_run_attempt", "security_run_attempt", "autodeploy_run_attempt"):
                with self.subTest(recovered_consumer=key), self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_frozen_proof(sealed, {**consumer, key: "9"}, profile=profile)
            for key in ("release_archive_sha256", "release_json_sha256", "host_proof_sha256",
                        "opened_receipt_sha256", "candidate_unit_config_sha256"):
                with self.subTest(recovered_digest=key), self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_frozen_proof(
                        dict(sealed, incident={**frozen, key: "f" * 64}), consumer, profile=profile,
                    )
            if profile in (incident.RA8B_PROFILE, incident.R2A9_PROFILE, incident.R893_PROFILE):
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_frozen_proof(
                        dict(sealed, incident={**frozen, "host_readonly_output_sha256": "f" * 64}),
                        consumer, profile=profile,
                    )
                with self.assertRaises(incident.IncidentBaselineError):
                    incident.validate_frozen_proof(sealed, consumer, profile=incident.RC7_PROFILE)
            path.write_bytes(raw + b"\n")
            with self.assertRaises(incident.IncidentBaselineError):
                loader(
                    active, consumer, env=env, mode="deploy", host_tools_sha=profile.verifier_host_tools_sha,
                )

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

        synthetic_profile = replace(
            incident.F39_PROFILE,
            target_acceptance=replace(
                incident.F39_PROFILE.target_acceptance,
                digest=candidate_digest, size=len(candidate_zip),
            ),
            baseline_acceptance=replace(
                incident.F39_PROFILE.baseline_acceptance,
                digest=baseline_digest, size=len(baseline_zip),
            ),
        )
        with mock.patch.object(incident, "F39_PROFILE", synthetic_profile):
            self.assertEqual(
                incident._validate_f39_acceptance_artifacts(FakeAcceptanceApi(), host),  # type: ignore[arg-type]
                (hashlib.sha256(candidate_raw).hexdigest(),
                 hashlib.sha256(baseline_raw).hexdigest(), baseline_archive_sha),
            )
            wrong_host = dict(host, baseline_compatibility_receipt_sha256="f" * 64)
            with self.assertRaises(incident.IncidentBaselineError):
                incident._validate_f39_acceptance_artifacts(FakeAcceptanceApi(), wrong_host)  # type: ignore[arg-type]

            migrated_compatibility = json.loads(compatibility)
            migrated_compatibility.update({
                "schema_version": 2,
                "runtime_proof_sha256": "e" * 64,
                "runtime": {"schema_version": 1},
            })
            migrated_compatibility_raw = incident._canonical(migrated_compatibility)
            migrated_baseline_zip = _zip_payload({
                "gate-receipt.json": baseline_raw,
                "compatibility-receipt.json": migrated_compatibility_raw,
            })
            migrated_baseline_digest = "sha256:" + hashlib.sha256(migrated_baseline_zip).hexdigest()
            rows[1]["digest"] = migrated_baseline_digest
            rows[1]["size_in_bytes"] = len(migrated_baseline_zip)
            synthetic_v2_profile = replace(
                synthetic_profile,
                baseline_acceptance=replace(
                    synthetic_profile.baseline_acceptance,
                    digest=migrated_baseline_digest, size=len(migrated_baseline_zip),
                ),
            )

            class V2AcceptanceApi(FakeAcceptanceApi):
                def download_artifact(self, _run_id: str, artifact_id: int, max_bytes: int) -> bytes:
                    if max_bytes != incident.MAX_SMALL_ARTIFACT_BYTES:
                        raise AssertionError("acceptance artifact download must remain bounded")
                    return {
                        incident.F39_TARGET_ACCEPTANCE_ARTIFACT_ID: candidate_zip,
                        incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_ID: migrated_baseline_zip,
                    }[artifact_id]

            with mock.patch.object(incident, "F39_PROFILE", synthetic_v2_profile):
                with self.assertRaises(incident.IncidentBaselineError):
                    incident._validate_f39_acceptance_artifacts(V2AcceptanceApi(), host)  # type: ignore[arg-type]

            migrated_gate = json.loads(baseline_raw)
            migrated_gate.update({
                "schema_version": 2,
                "database_oid": 16384,
                "database_binding_sha256": "f" * 64,
            })
            migrated_gate_raw = incident._canonical(migrated_gate)
            migrated_gate_baseline_zip = _zip_payload({
                "gate-receipt.json": migrated_gate_raw,
                "compatibility-receipt.json": compatibility,
            })
            migrated_gate_digest = "sha256:" + hashlib.sha256(migrated_gate_baseline_zip).hexdigest()
            rows[1]["digest"] = migrated_gate_digest
            rows[1]["size_in_bytes"] = len(migrated_gate_baseline_zip)
            frozen_gate_profile = replace(
                synthetic_profile,
                baseline_acceptance=replace(
                    synthetic_profile.baseline_acceptance,
                    digest=migrated_gate_digest, size=len(migrated_gate_baseline_zip),
                ),
            )

            class V2GateAcceptanceApi(FakeAcceptanceApi):
                def download_artifact(self, _run_id: str, artifact_id: int, max_bytes: int) -> bytes:
                    if max_bytes != incident.MAX_SMALL_ARTIFACT_BYTES:
                        raise AssertionError("acceptance artifact download must remain bounded")
                    return {
                        incident.F39_TARGET_ACCEPTANCE_ARTIFACT_ID: candidate_zip,
                        incident.F39_BASELINE_ACCEPTANCE_ARTIFACT_ID: migrated_gate_baseline_zip,
                    }[artifact_id]

            migrated_gate_host = dict(
                host, baseline_receipt_sha256=hashlib.sha256(migrated_gate_raw).hexdigest(),
            )
            with mock.patch.object(incident, "F39_PROFILE", frozen_gate_profile):
                with self.assertRaises(incident.IncidentBaselineError):
                    incident._validate_f39_acceptance_artifacts(
                        V2GateAcceptanceApi(), migrated_gate_host,  # type: ignore[arg-type]
                    )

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

        profile = incident.R4ED_PROFILE
        jobs = _f39_deploy_jobs()
        bindings = {
            profile.failed_job_name: 157125803064,
            "Build deterministic host-tools bundle in CI": 157121092799,
            "Verify immutable production host capabilities": 157121276660,
            "Build deploy-only immutable release artifact in CI": 157121283082,
        }
        for job in jobs:
            job.update(run_id=50900925906, head_sha=profile.source_sha)
            job["id"] = bindings.get(job["name"], job["id"])
            if job["name"] == "Verify and seal exact target and baseline archives":
                job["steps"].append({
                    "name": "Authenticate exact 1e61 predecessor baseline proof",
                    "status": "completed", "conclusion": "skipped",
                })
        incident._validate_frozen_deploy_jobs(jobs, profile=profile)
        for job_name in bindings:
            with self.subTest(r4ed_job=job_name), self.assertRaises(incident.IncidentBaselineError):
                invalid_jobs = [dict(job, id=1) if job["name"] == job_name else job for job in jobs]
                incident._validate_frozen_deploy_jobs(invalid_jobs, profile=profile)
        failed_job = next(job for job in jobs if job["name"] == profile.failed_job_name)
        failed_job["steps"][0]["number"] = 25
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_frozen_deploy_jobs(jobs, profile=profile)

        # Exact historical backup rows exercise the same canonical ordered projection
        # used for each job inventory, without retaining any API response or runner details.
        backup = {
            "name": "Create restore-verified backup",
            "run_attempt": 1, "status": "completed", "conclusion": "success",
            "steps": [
                {"number": number, "name": name, "status": "completed", "conclusion": "success"}
                for number, name in (
                    (1, "Set up job"),
                    (2, "Checkout exact source for backup helper verification"),
                    (3, "Require exact checked-out helper source"),
                    (4, "Require the reviewed dev ref"),
                    (5, "Download and verify exact-source backup helper bundle"),
                    (6, "Require the sole exact create producer before host effects"),
                    (7, "Validate production SSH inputs"),
                    (8, "Configure SSH"),
                    (9, "Stage the verified helper bundle on the production host"),
                    (10, "Create/verify backup or run authorization probe"),
                    (11, "Remove staged helper bundle from production host"),
                    (12, "Remove production SSH material"),
                    (13, "Publish source-bound backup success receipt"),
                    (26, "Post Checkout exact source for backup helper verification"),
                    (27, "Complete job"),
                )
            ],
        }
        for profile, job_id in (
            (incident.RC7_PROFILE, 160906777095), (incident.RA8B_PROFILE, 162145057885),
            (incident.R2A9_PROFILE, 163197677039),
            (incident.R893_PROFILE, 164537662886),
        ):
            with self.subTest(profile=profile.name):
                self._assert_recovered_history(profile, dict(backup, id=job_id))

    def _assert_recovered_history(self, profile: incident.FrozenIncidentProfile, backup: dict) -> None:
        incident._validate_recovered_jobs("backup", [backup], profile=profile)
        for changes in ({"steps": backup["steps"][::-1]}, {"id": 1}, {"run_attempt": 2},
                        {"conclusion": "skipped"}, {"steps": backup["steps"][:-1]}):
            with self.subTest(recovered_job=tuple(changes)), self.assertRaises(incident.IncidentBaselineError):
                incident._validate_recovered_jobs("backup", [{**backup, **changes}], profile=profile)
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_recovered_jobs("deploy", [backup], profile=profile)

        rows = {}
        for pin in (
            profile.security_route, profile.security_runtime, profile.backup_artifact,
            profile.deploy_input, profile.host_handoff, profile.host_bundle, profile.release_artifact,
            profile.target_acceptance, profile.baseline_acceptance, profile.candidate_handoff,
            profile.previous_release_artifact,
        ):
            source = profile.previous_source_sha if pin.run_id == profile.previous_run_id else profile.source_sha
            rows.setdefault(pin.run_id, []).append(_e61_artifact_row(pin, run_id=pin.run_id, source_sha=source))
        if profile in _RELEASE_TIMING:
            rows[profile.deploy_run_id].append(_e61_artifact_row(
                _RELEASE_TIMING[profile], run_id=profile.deploy_run_id, source_sha=profile.source_sha,
            ))
        api = mock.Mock()
        api.backup_artifacts.side_effect = rows.__getitem__
        incident._revalidate_recovered_artifacts(api, profile=profile)
        if profile in _RELEASE_TIMING:
            artifacts = rows[profile.deploy_run_id]
            self.assertEqual(len(artifacts), 8)
            for index in range(len(artifacts)):
                with self.subTest(missing=artifacts[index]["name"]), mock.patch.dict(
                    rows, {profile.deploy_run_id: artifacts[:index] + artifacts[index + 1:]},
                ), self.assertRaises(incident.IncidentBaselineError):
                    incident._revalidate_recovered_artifacts(api, profile=profile)
            for name in ("live-qa", "actual-deployment-reconciliation", "unexpected"):
                rows[profile.deploy_run_id].append({"name": f"platform-{name}-{profile.deploy_run_id}-1"})
                with self.subTest(extra=name), self.assertRaises(incident.IncidentBaselineError):
                    incident._revalidate_recovered_artifacts(api, profile=profile)
                rows[profile.deploy_run_id].pop()
        item = next(row for row in rows[profile.deploy_run_id] if row["id"] == profile.release_artifact.artifact_id)
        for changes in ({"expired": True}, {"expires_at": "2020-01-01T00:00:00Z"},
                        {"digest": "sha256:" + "a" * 64}, {"size_in_bytes": 1},
                        {"workflow_run": {**item["workflow_run"], "run_attempt": 2}},
                        {"workflow_run": {**item["workflow_run"], "head_sha": "b" * 40}}):
            with mock.patch.dict(item, changes), self.assertRaises(incident.IncidentBaselineError):
                incident._revalidate_recovered_artifacts(api, profile=profile)
        rows[profile.deploy_run_id].append({"name": f"platform-actual-deployment-{profile.deploy_run_id}-1"})
        with self.assertRaises(incident.IncidentBaselineError):
            incident._revalidate_recovered_artifacts(api, profile=profile)

        other, _, fake, _, _ = _e61_cli_fixture(verifier_sha=profile.verifier_host_tools_sha)
        current = {
            "target_sha": other.source_sha, "deploy_run_id": other.deploy_run_id, "deploy_run_attempt": "1",
            "security_run_id": other.security_run_id, "security_run_attempt": "1",
            "autodeploy_run_id": other.autodeploy_run_id, "autodeploy_run_attempt": "1",
        }
        fake.auto_workflow["id"] = 340729517
        fake.runs[other.autodeploy_run_id]["workflow_id"] = 340729517
        incident._validate_recovered_consumer_runs(fake, current, profile=profile)
        for changes in ({"security_run_attempt": "2"}, {"security_run_id": profile.security_run_id},
                        {"target_sha": profile.source_sha}, {"deploy_run_id": other.autodeploy_run_id}):
            with self.subTest(recovered_reuse=changes), self.assertRaises(incident.IncidentBaselineError):
                incident._validate_recovered_consumer_runs(fake, {**current, **changes}, profile=profile)
        fake.jobs[(other.autodeploy_run_id, "1")][0]["conclusion"] = "skipped"
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_recovered_consumer_runs(fake, current, profile=profile)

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

    def test_e61_cli_create_and_verify_refuse_invalid_evidence(self) -> None:
        frozen = {
            (profile.source_sha, int(profile.security_run_id), int(profile.security_attempt))
            for profile in incident.FROZEN_PROFILES.values()
            if profile not in (incident.R2A9_PROFILE, incident.R893_PROFILE)
        }
        frozen.add((incident.INCIDENT_SOURCE_SHA, int(incident.SECURITY_RUN_ID), int(incident.SECURITY_RUN_ATTEMPT)))
        self.assertEqual(provenance.FROZEN_SECURITY_ATTEMPTS, frozen)
        self.assertEqual(len(frozen), 6)
        self.assertEqual(len(incident.FROZEN_PROFILES), 7)
        self.assertNotIn((incident.R2A9_PROFILE.source_sha, 52728920801, 1), frozen)
        self.assertNotIn((incident.R893_PROFILE.source_sha, 53133496583, 1), frozen)
        self.assertEqual(len(provenance.RECOVERY_REQUIRED_SECURITY_JOBS | provenance.RECOVERY_SKIPPED_SECURITY_JOBS), 26)
        self.assertEqual(len(provenance.FROZEN_REQUIRED_SECURITY_JOBS | provenance.RECOVERY_SKIPPED_SECURITY_JOBS), 24)
        self.assertEqual(
            incident.E61_C_HOST_TOOLS_SHA,
            "6f0a0b40b5dc2482147ef4ef521dccef0e55ff87",
        )
        self.assertEqual(
            incident.E61_PROFILE.verifier_host_tools_sha,
            incident.E61_C_HOST_TOOLS_SHA,
        )
        self.assertNotEqual(
            incident.E61_PROFILE.verifier_host_tools_sha,
            incident.E61_PROFILE.incident_host_tools_sha,
        )
        verifier_sha = "c2" * 20
        profile, consumer, api, env, host = _e61_cli_fixture(verifier_sha=verifier_sha)
        profile_registry = {**incident.FROZEN_PROFILES, "e61": profile}

        def case_dir(root: Path, label: str) -> Path:
            path = root / label
            path.mkdir(mode=0o700)
            return path

        def consumer_args(values: dict[str, str]) -> list[str]:
            flags = (
                ("--consumer-target-sha", "target_sha"),
                ("--consumer-run-id", "deploy_run_id"),
                ("--consumer-run-attempt", "deploy_run_attempt"),
                ("--consumer-security-run-id", "security_run_id"),
                ("--consumer-security-run-attempt", "security_run_attempt"),
                ("--consumer-autodeploy-run-id", "autodeploy_run_id"),
                ("--consumer-autodeploy-run-attempt", "autodeploy_run_attempt"),
            )
            return [item for flag, key in flags for item in (flag, values[key])]

        def execute(
            selected_profile: incident.FrozenIncidentProfile,
            fake_api: _FakeE61Api,
            selected_env: dict[str, str],
            argv: list[str],
        ) -> tuple[int, str, str]:
            stdout = io.StringIO()
            stderr = io.StringIO()
            registry = {**profile_registry, "e61": selected_profile}
            with (
                mock.patch.object(incident, "FROZEN_PROFILES", registry),
                mock.patch.object(incident, "_api", return_value=fake_api),
                mock.patch.dict(os.environ, selected_env, clear=True),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                result = incident.main(argv)
            return result, stdout.getvalue(), stderr.getvalue()

        def create_argv(
            selected_profile: incident.FrozenIncidentProfile,
            selected_consumer: dict[str, str],
            host_path: Path,
            output_path: Path,
            *, host_tools_sha: str | None = None,
            incident_source_sha: str | None = None,
        ) -> list[str]:
            return [
                "create-e61-proof",
                "--incident-source-sha", incident_source_sha or selected_profile.source_sha,
                "--host-proof-path", str(host_path),
                "--output", str(output_path),
                *consumer_args(selected_consumer),
                "--host-tools-sha", host_tools_sha or selected_profile.verifier_host_tools_sha,
            ]

        def verify_argv(
            selected_profile: incident.FrozenIncidentProfile,
            selected_consumer: dict[str, str],
            output_path: Path,
            artifact_id: int,
            artifact_digest: str,
            *, host_tools_sha: str | None = None,
        ) -> list[str]:
            return [
                "verify-e61-proof-artifact",
                "--incident-source-sha", selected_profile.source_sha,
                "--artifact-id", str(artifact_id),
                "--artifact-digest", artifact_digest,
                "--output-proof", str(output_path),
                *consumer_args(selected_consumer),
                "--host-tools-sha", host_tools_sha or selected_profile.verifier_host_tools_sha,
            ]

        def assert_fixed_refusal(result: int, stdout: str, stderr: str, output: Path, label: str) -> None:
            self.assertEqual(result, 1, label)
            self.assertEqual(stdout, "", label)
            self.assertEqual(stderr, "e61 incident baseline proof refused: exact_binding\n", label)
            self.assertFalse(output.exists(), label)

        with tempfile.TemporaryDirectory(prefix="e61-cli-matrix-") as temporary:
            root = Path(temporary)
            create_case = case_dir(root, "create-positive")
            host_path = create_case / "host-proof.json"
            host_raw = incident._canonical(host)
            host_path.write_bytes(host_raw)
            host_path.chmod(0o600)
            create_output = create_case / "proof.json"
            result, stdout, stderr = execute(
                profile, api, {**env, "RUNNER_TEMP": str(create_case)},
                create_argv(profile, consumer, host_path, create_output),
            )
            self.assertEqual(result, 0, stderr)
            self.assertEqual(stdout, "e61 incident baseline proof authenticated\n")
            self.assertEqual(stderr, "")
            proof_raw = create_output.read_bytes()
            proof = json.loads(proof_raw.decode("ascii"))
            self.assertEqual(proof_raw, incident._canonical(proof))
            self.assertEqual(set(proof), incident.PROOF_KEYS)
            self.assertEqual(proof["kind"], profile.proof_kind)
            self.assertEqual(proof["purpose"], incident.PROOF_PURPOSE)
            self.assertEqual(proof["consumer"], consumer)
            self.assertEqual(set(proof["incident"]), incident.E61_INCIDENT_KEYS)
            self.assertEqual(proof["incident"]["source_sha"], incident.E61_SOURCE_SHA)
            self.assertNotEqual(proof["consumer"]["target_sha"], proof["incident"]["source_sha"])
            self.assertEqual(proof["consumer"]["deploy_run_attempt"], "1")
            self.assertEqual(proof["consumer"]["autodeploy_run_attempt"], "2")
            self.assertEqual(proof["incident"]["autodeploy_run_attempt"], "1")
            self.assertEqual(proof["incident"]["host_tools_sha"], profile.incident_host_tools_sha)
            self.assertEqual(proof["incident"]["verifier_host_tools_sha"], verifier_sha)
            self.assertNotIn("operation_id", proof_raw.decode("ascii"))
            self.assertNotIn("synthetic-test-token-never-sent", proof_raw.decode("ascii"))

            proof_zip = _zip_payload({profile.proof_member: proof_raw})
            proof_artifact_id = 199999999992
            proof_artifact_digest = f"sha256:{hashlib.sha256(proof_zip).hexdigest()}"
            proof_pin = incident.ArtifactPin(
                run_id=consumer["deploy_run_id"],
                artifact_id=proof_artifact_id,
                name=(f"{profile.proof_artifact_prefix}{consumer['deploy_run_id']}-"
                      f"{consumer['deploy_run_attempt']}"),
                digest=proof_artifact_digest,
                size=len(proof_zip),
            )
            api.downloads[proof_artifact_id] = proof_zip
            api.artifacts.setdefault(consumer["deploy_run_id"], []).append(
                _e61_artifact_row(
                    proof_pin, run_id=consumer["deploy_run_id"],
                    source_sha=consumer["target_sha"],
                ),
            )
            verify_env = {
                **env,
                "RUNNER_TEMP": str(root),
                "E61_BASELINE_PROOF_ARTIFACT_ID": str(proof_artifact_id),
                "E61_BASELINE_PROOF_ARTIFACT_DIGEST": proof_artifact_digest,
            }
            verify_case = case_dir(root, "verify-positive")
            verify_output = verify_case / "verified-proof.json"
            result, stdout, stderr = execute(
                profile, api, verify_env,
                verify_argv(profile, consumer, verify_output, proof_artifact_id, proof_artifact_digest),
            )
            self.assertEqual(result, 0, stderr)
            self.assertEqual(stdout, "e61 incident baseline proof authenticated\n")
            self.assertEqual(stderr, "")
            self.assertEqual(verify_output.read_bytes(), proof_raw)
            current_job = api.jobs[(consumer["deploy_run_id"], consumer["deploy_run_attempt"])][0]
            self.assertNotEqual(current_job["id"], profile.host_handoff_producer_job_id)
            self.assertNotEqual(current_job["id"], profile.host_verifier_job_id)

            stale_verify_case = case_dir(root, "verify-refuse-previous-c-verifier")
            stale_verify_output = stale_verify_case / "verified-proof.json"
            result, stdout, stderr = execute(
                profile, api, verify_env,
                verify_argv(
                    profile, consumer, stale_verify_output,
                    proof_artifact_id, proof_artifact_digest,
                    host_tools_sha="81869daa58b785de336b2e6646b9426785d18827",
                ),
            )
            assert_fixed_refusal(
                result, stdout, stderr, stale_verify_output,
                "previous C verifier pin is rejected",
            )

            def refuse_create(
                label: str,
                *,
                host_mutation=None,
                env_mutation=None,
                api_mutation=None,
                profile_override: incident.FrozenIncidentProfile = profile,
                host_tools_sha: str | None = None,
                incident_source_sha: str | None = None,
                consumer_mutation=None,
            ) -> None:
                with self.subTest(create_refusal=label):
                    case = case_dir(root, f"create-refuse-{label}")
                    host_value = copy.deepcopy(host)
                    if host_mutation is not None:
                        host_mutation(host_value)
                    path = case / "host-proof.json"
                    path.write_bytes(incident._canonical(host_value))
                    path.chmod(0o600)
                    output = case / "proof.json"
                    fake_api = copy.deepcopy(api)
                    if api_mutation is not None:
                        api_mutation(fake_api)
                    selected_env = {**env, "RUNNER_TEMP": str(case)}
                    if env_mutation is not None:
                        env_mutation(selected_env)
                    selected_consumer = dict(consumer)
                    if consumer_mutation is not None:
                        consumer_mutation(selected_consumer)
                    argv = create_argv(
                        profile_override, selected_consumer, path, output,
                        host_tools_sha=host_tools_sha,
                        incident_source_sha=incident_source_sha,
                    )
                    result, stdout, stderr = execute(profile_override, fake_api, selected_env, argv)
                    assert_fixed_refusal(result, stdout, stderr, output, label)

            refuse_create(
                "historical-app-pin-is-not-verifier-pin",
                host_tools_sha=profile.incident_host_tools_sha,
            )
            refuse_create(
                "previous-c-verifier-pin-is-not-current",
                host_tools_sha="81869daa58b785de336b2e6646b9426785d18827",
            )
            refuse_create(
                "incident-source-selector",
                incident_source_sha="9" * 40,
            )
            refuse_create(
                "manual-actor",
                env_mutation=lambda value: value.update({"GITHUB_ACTOR": "operator"}),
            )
            refuse_create(
                "consumer-target-mismatch",
                consumer_mutation=lambda value: value.update({"target_sha": "9" * 40}),
            )
            refuse_create(
                "current-autodeploy-attempt-mismatch",
                consumer_mutation=lambda value: value.update({"autodeploy_run_attempt": "1"}),
            )
            refuse_create(
                "active-previous-release-mismatch",
                host_mutation=lambda value: value.update({"baseline_source_sha": "9" * 40}),
            )
            refuse_create(
                "pending-host-transaction",
                host_mutation=lambda value: value.update({"transaction_pending": True}),
            )
            refuse_create(
                "malformed-host-proof-schema",
                host_mutation=lambda value: value.update({"unexpected": "field"}),
            )

            def wrong_old_attempt(fake: _FakeE61Api) -> None:
                fake.runs[profile.deploy_run_id]["run_attempt"] = 2

            refuse_create("old-deploy-attempt", api_mutation=wrong_old_attempt)

            def wrong_old_host_builder_job(fake: _FakeE61Api) -> None:
                row = next(
                    item for item in fake.jobs[(profile.deploy_run_id, profile.deploy_attempt)]
                    if item["name"] == "Build deterministic host-tools bundle in CI"
                )
                row["id"] += 1

            refuse_create("old-host-builder-job-id", api_mutation=wrong_old_host_builder_job)

            def wrong_old_host_verifier_job(fake: _FakeE61Api) -> None:
                row = next(
                    item for item in fake.jobs[(profile.deploy_run_id, profile.deploy_attempt)]
                    if item["name"] == "Verify immutable production host capabilities"
                )
                row["id"] += 1

            refuse_create("old-host-verifier-job-id", api_mutation=wrong_old_host_verifier_job)

            def receipt_upload_was_created(fake: _FakeE61Api) -> None:
                row = next(
                    item for item in fake.jobs[(profile.deploy_run_id, profile.deploy_attempt)]
                    if item["name"] == profile.failed_job_name
                )
                step = next(item for item in row["steps"] if item["name"] == "Upload exact actual-deployment mode receipt")
                step["conclusion"] = "success"

            refuse_create("unexpected-receipt-upload", api_mutation=receipt_upload_was_created)

            def previous_qa_was_dispatched(fake: _FakeE61Api) -> None:
                row = next(
                    item for item in fake.jobs[(profile.deploy_run_id, profile.deploy_attempt)]
                    if item["name"] == "Dispatch automatic post-deploy live QA"
                )
                row["conclusion"] = "success"

            refuse_create("old-qa-credit", api_mutation=previous_qa_was_dispatched)

            def unexpected_actual_receipt(fake: _FakeE61Api) -> None:
                pin = incident.ArtifactPin(
                    run_id=profile.deploy_run_id,
                    artifact_id=199999999993,
                    name=f"platform-actual-deployment-{profile.deploy_run_id}-{profile.deploy_attempt}",
                    digest=f"sha256:{'0' * 64}",
                    size=1,
                )
                fake.artifacts[profile.deploy_run_id].append(
                    _e61_artifact_row(pin, run_id=profile.deploy_run_id, source_sha=profile.source_sha),
                )

            refuse_create("unexpected-actual-receipt-artifact", api_mutation=unexpected_actual_receipt)

            def nested_proof_wrong_consumer(fake: _FakeE61Api) -> incident.FrozenIncidentProfile:
                pin = profile.nested_proof_pin
                assert pin is not None
                raw_zip = fake.downloads[pin.artifact_id]
                raw = incident._single_zip_member(raw_zip, expected_name=incident.F39_PROOF_MEMBER)
                nested_value = json.loads(raw.decode("ascii"))
                nested_value["consumer"]["target_sha"] = "9" * 40
                mutated_raw = incident._canonical(nested_value)
                mutated_zip = _zip_payload({incident.F39_PROOF_MEMBER: mutated_raw})
                updated_pin = _pin_with_payload(pin, mutated_zip)
                fake.downloads[pin.artifact_id] = mutated_zip
                artifact_row = next(
                    item for item in fake.artifacts[pin.run_id]
                    if item["id"] == pin.artifact_id
                )
                artifact_row["digest"] = updated_pin.digest
                artifact_row["size_in_bytes"] = updated_pin.size
                return replace(profile, nested_proof_pin=updated_pin)

            with self.subTest(create_refusal="nested-f39-proof-wrong-consumer"):
                case = case_dir(root, "create-refuse-nested-wrong-consumer")
                host_path = case / "host-proof.json"
                host_path.write_bytes(incident._canonical(host))
                host_path.chmod(0o600)
                output = case / "proof.json"
                fake_api = copy.deepcopy(api)
                mutated_profile = nested_proof_wrong_consumer(fake_api)
                result, stdout, stderr = execute(
                    mutated_profile, fake_api,
                    {**env, "RUNNER_TEMP": str(case)},
                    create_argv(mutated_profile, consumer, host_path, output),
                )
                assert_fixed_refusal(result, stdout, stderr, output, "nested-f39-proof-wrong-consumer")

            def no_security_marker(fake: _FakeE61Api) -> None:
                fake.statuses[profile.source_sha] = [
                    row for row in fake.statuses[profile.source_sha]
                    if row["context"] != provenance.SECURITY_STATUS_CONTEXT
                ]

            refuse_create("missing-security-status", api_mutation=no_security_marker)

            def wrong_backup_owner(fake: _FakeE61Api) -> None:
                row = fake.artifacts[profile.backup_run_id][0]
                row["workflow_run"]["id"] += 1

            refuse_create("backup-artifact-wrong-owner", api_mutation=wrong_backup_owner)

            def remove_nested_proof(fake: _FakeE61Api) -> None:
                pin = profile.nested_proof_pin
                assert pin is not None
                fake.artifacts[profile.deploy_run_id] = [
                    row for row in fake.artifacts[profile.deploy_run_id]
                    if row["id"] != pin.artifact_id
                ]

            refuse_create("missing-f39-complement-proof", api_mutation=remove_nested_proof)

            def assert_refused_verify(
                label: str,
                *,
                api_mutation=None,
                env_mutation=None,
                artifact_mutation=None,
                argv_mutation=None,
            ) -> None:
                with self.subTest(verify_refusal=label):
                    case = case_dir(root, f"verify-refuse-{label}")
                    fake_api = copy.deepcopy(api)
                    selected_env = {**verify_env, "RUNNER_TEMP": str(case)}
                    selected_id = proof_artifact_id
                    selected_digest = proof_artifact_digest
                    if api_mutation is not None:
                        api_mutation(fake_api)
                    if artifact_mutation is not None:
                        selected_id, selected_digest = artifact_mutation(
                            fake_api, selected_id, selected_digest,
                        )
                        selected_env["E61_BASELINE_PROOF_ARTIFACT_ID"] = str(selected_id)
                        selected_env["E61_BASELINE_PROOF_ARTIFACT_DIGEST"] = selected_digest
                    if env_mutation is not None:
                        env_mutation(selected_env)
                    output = case / "verified-proof.json"
                    argv = verify_argv(profile, consumer, output, selected_id, selected_digest)
                    if argv_mutation is not None:
                        argv_mutation(argv)
                    result, stdout, stderr = execute(profile, fake_api, selected_env, argv)
                    assert_fixed_refusal(result, stdout, stderr, output, label)

            assert_refused_verify(
                "current-autodeploy-attempt-mismatch",
                argv_mutation=lambda argv: argv.__setitem__(
                    argv.index("--consumer-autodeploy-run-attempt") + 1, "1",
                ),
            )
            assert_refused_verify(
                "manual-actor",
                env_mutation=lambda value: value.update({"GITHUB_ACTOR": "operator"}),
            )
            assert_refused_verify(
                "output-artifact-id-mismatch",
                env_mutation=lambda value: value.update({"E61_BASELINE_PROOF_ARTIFACT_ID": "199999999994"}),
            )
            assert_refused_verify(
                "wrong-current-job-attempt",
                api_mutation=lambda fake: fake.jobs[(consumer["deploy_run_id"], consumer["deploy_run_attempt"])][0].update(
                    {"run_attempt": 2},
                ),
            )
            assert_refused_verify(
                "wrong-current-job-head",
                api_mutation=lambda fake: fake.jobs[(consumer["deploy_run_id"], consumer["deploy_run_attempt"])][0].update(
                    {"head_sha": "9" * 40},
                ),
            )

            def reverse_producer_steps(fake: _FakeE61Api) -> None:
                steps = fake.jobs[(consumer["deploy_run_id"], consumer["deploy_run_attempt"])][0]["steps"]
                steps.reverse()

            assert_refused_verify("producer-step-order", api_mutation=reverse_producer_steps)

            def tamper_proof_bytes(fake: _FakeE61Api) -> None:
                fake.downloads[proof_artifact_id] = b"not-a-zip"

            assert_refused_verify("malformed-current-proof-zip", api_mutation=tamper_proof_bytes)

            def wrong_consumer_proof(
                fake: _FakeE61Api, artifact_id: int, _digest: str,
            ) -> tuple[int, str]:
                value = copy.deepcopy(proof)
                value["consumer"]["target_sha"] = "9" * 40
                raw = incident._canonical(value)
                zipped = _zip_payload({profile.proof_member: raw})
                digest = f"sha256:{hashlib.sha256(zipped).hexdigest()}"
                fake.downloads[artifact_id] = zipped
                row = next(
                    item for item in fake.artifacts[consumer["deploy_run_id"]]
                    if item["id"] == artifact_id
                )
                row["digest"] = digest
                row["size_in_bytes"] = len(zipped)
                return artifact_id, digest

            assert_refused_verify(
                "proof-bound-to-different-consumer",
                artifact_mutation=wrong_consumer_proof,
            )

            def add_zip_member(
                fake: _FakeE61Api, artifact_id: int, _digest: str,
            ) -> tuple[int, str]:
                zipped = _zip_payload({profile.proof_member: proof_raw, "extra.json": b"{}"})
                digest = f"sha256:{hashlib.sha256(zipped).hexdigest()}"
                fake.downloads[artifact_id] = zipped
                row = next(
                    item for item in fake.artifacts[consumer["deploy_run_id"]]
                    if item["id"] == artifact_id
                )
                row["digest"] = digest
                row["size_in_bytes"] = len(zipped)
                return artifact_id, digest

            assert_refused_verify(
                "extra-proof-member",
                artifact_mutation=add_zip_member,
            )


if __name__ == "__main__":
    unittest.main()
