"""Pure contract tests for the fixed incident baseline-input attribution."""

from __future__ import annotations

import io
from types import SimpleNamespace
import unittest
import zipfile

from tools import platform_incident_deploy_baseline as incident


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


class IncidentDeployBaselineContractTests(unittest.TestCase):
    def test_host_proof_accepts_exact_active_release_with_distinct_previous_release(self) -> None:
        value = _host_proof()
        result = incident.validate_host_readonly_proof(value, host_tools_sha=incident.HOST_TOOLS_SHA)
        self.assertEqual(result["source_sha"], incident.INCIDENT_SOURCE_SHA)
        self.assertNotEqual(result["baseline_source_sha"], result["source_sha"])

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

    def test_deploy_history_rejects_wrong_skipped_mode_or_missing_job(self) -> None:
        rows = _deploy_jobs()
        rows[0]["conclusion"] = "skipped"
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_incident_deploy_jobs(rows)
        rows = _deploy_jobs()[:-1]
        with self.assertRaises(incident.IncidentBaselineError):
            incident._validate_incident_deploy_jobs(rows)


if __name__ == "__main__":
    unittest.main()
