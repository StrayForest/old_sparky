from __future__ import annotations

import json
import hashlib
import io
import stat
import unittest
from collections.abc import Mapping, Sequence
from typing import Any
from unittest.mock import patch
from urllib.request import Request
import zipfile

from tools import platform_backup_success_guard as backup_guard
from tools import platform_release_chain_timing as timing
from tools import platform_workflow_provenance as provenance


SOURCE_SHA = "a" * 40
SECURITY_ID, AUTO_ID, DEPLOY_ID, BACKUP_ID = "1001", "2002", "3003", "4004"
SOURCE_STARTED = "2026-12-01T10:01:00Z"
SOURCE_COMPLETED = "2026-12-01T10:10:00Z"
AUTO_STARTED = "2026-12-01T10:11:00Z"
AUTO_COMPLETED = "2026-12-01T10:29:00Z"
DISPATCH_STARTED = "2026-12-01T10:26:00Z"
DISPATCH_COMPLETED = "2026-12-01T10:27:00Z"
BACKUP_STARTED = "2026-12-01T10:14:00Z"
BACKUP_COMPLETED = "2026-12-01T10:25:00Z"
DEPLOY_STARTED = "2026-12-01T10:28:00Z"
DEPLOY_COMPLETED = "2026-12-01T10:45:00Z"


def _run(
    *,
    run_id: str,
    attempt: str,
    workflow_id: int,
    workflow_path: str,
    workflow_name: str,
    event: str,
    created: str,
    started: str,
    updated: str,
    name: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    run_name = workflow_name if name is None else name
    result: dict[str, Any] = {
        "id": int(run_id),
        "workflow_id": workflow_id,
        "name": run_name,
        "path": workflow_path,
        "run_attempt": int(attempt),
        "event": event,
        "head_branch": "dev",
        "head_sha": SOURCE_SHA,
        "status": "completed",
        "conclusion": "success",
        "html_url": f"https://github.com/{provenance.REPOSITORY_FULL_NAME}/actions/runs/{run_id}",
        "repository": {
            "full_name": provenance.REPOSITORY_FULL_NAME,
            "name": provenance.REPOSITORY_NAME,
            "owner": {"login": provenance.REPOSITORY_OWNER},
        },
        "created_at": created,
        "run_started_at": started,
        "updated_at": updated,
    }
    if title is not None:
        result["display_title"] = title
    elif workflow_path == provenance.AUTODEPLOY_WORKFLOW_PATH:
        result["display_title"] = workflow_name
    return result


def _job(job_id: int, name: str, started: str, completed: str, run_id: str, attempt: str) -> dict[str, Any]:
    return {
        "id": job_id,
        "name": name,
        "run_id": int(run_id),
        "run_attempt": int(attempt),
        "head_sha": SOURCE_SHA,
        "status": "completed",
        "conclusion": "success",
        "started_at": started,
        "completed_at": completed,
    }


def _status(
    context: str,
    description: str,
    run_id: str,
    attempt: str,
    row_id: int,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "id": row_id,
        "context": context,
        "state": "success",
        "description": description,
        "target_url": (
            f"https://github.com/{provenance.REPOSITORY_FULL_NAME}/actions/runs/{run_id}"
            f"/attempts/{attempt}"
        ),
        "updated_at": updated_at,
        "creator": {
            "login": provenance.ACTIONS_BOT_LOGIN,
            "type": provenance.ACTIONS_BOT_TYPE,
            "id": provenance.ACTIONS_BOT_ID,
        },
    }


class _FakeApi:
    def __init__(self, *, noop: bool = False) -> None:
        self.workflows = {
            provenance.SECURITY_WORKFLOW_PATH: {
                "id": 71,
                "path": provenance.SECURITY_WORKFLOW_PATH,
                "name": provenance.SECURITY_WORKFLOW_NAME,
            },
            provenance.AUTODEPLOY_WORKFLOW_PATH: {
                "id": 72,
                "path": provenance.AUTODEPLOY_WORKFLOW_PATH,
                "name": provenance.AUTODEPLOY_WORKFLOW_NAME,
            },
            provenance.DEPLOY_WORKFLOW_PATH: {
                "id": 73,
                "path": provenance.DEPLOY_WORKFLOW_PATH,
                "name": provenance.DEPLOY_WORKFLOW_NAME,
            },
        }
        security_run = _run(
            run_id=SECURITY_ID,
            attempt="1",
            workflow_id=71,
            workflow_path=provenance.SECURITY_WORKFLOW_PATH,
            workflow_name=provenance.SECURITY_WORKFLOW_NAME,
            event="push",
            created="2026-12-01T10:00:00Z",
            started=SOURCE_STARTED,
            updated=SOURCE_COMPLETED,
        )
        auto_run = _run(
            run_id=AUTO_ID,
            attempt="1",
            workflow_id=72,
            workflow_path=provenance.AUTODEPLOY_WORKFLOW_PATH,
            workflow_name=provenance.AUTODEPLOY_WORKFLOW_NAME,
            event="workflow_run",
            created=AUTO_STARTED,
            started=AUTO_STARTED,
            updated=AUTO_COMPLETED,
        )
        deploy_name = (
            provenance.DEPLOY_WORKFLOW_NAME
            if noop
            else (
                "Platform production deploy mode=baseline-reconcile "
                f"target={SOURCE_SHA} source={SECURITY_ID}.1 auto={AUTO_ID}.1"
            )
        )
        deploy_run = _run(
            run_id=DEPLOY_ID,
            attempt="1",
            workflow_id=73,
            workflow_path=provenance.DEPLOY_WORKFLOW_PATH,
            workflow_name=provenance.DEPLOY_WORKFLOW_NAME,
            event="workflow_dispatch",
            created="2026-12-01T10:27:01Z",
            started=DEPLOY_STARTED,
            updated=DEPLOY_COMPLETED,
            name=deploy_name,
            title=deploy_name if not noop else provenance.DEPLOY_WORKFLOW_NAME,
        )
        dispatch_job = _job(
            20_001,
            provenance.AUTODEPLOY_DISPATCH_JOB_NAME,
            "2026-12-01T10:12:00Z",
            "2026-12-01T10:28:00Z",
            AUTO_ID,
            "1",
        )
        dispatch_job["steps"] = [
            {
                "name": "Revalidate exact successful source-bound backup",
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-12-01T10:25:00Z",
                "completed_at": DISPATCH_STARTED,
            },
            {
                "name": provenance.AUTODEPLOY_DISPATCH_STEP_NAME,
                "status": "completed",
                "conclusion": "success",
                "started_at": DISPATCH_STARTED,
                "completed_at": DISPATCH_COMPLETED,
            },
        ]
        deploy_jobs = [
            _job(30_001, provenance.PREFLIGHT_JOB_NAME, DEPLOY_STARTED, "2026-12-01T10:30:00Z", DEPLOY_ID, "1"),
            _job(
                30_002,
                provenance.DEPLOY_JOB_NAME,
                "2026-12-01T10:30:00Z",
                DEPLOY_COMPLETED,
                DEPLOY_ID,
                "1",
            ),
        ]
        if noop:
            deploy_jobs[1].update(
                status="completed",
                conclusion="skipped",
                started_at=None,
                completed_at=None,
            )
        self.runs = {
            (SECURITY_ID, "1"): security_run,
            (AUTO_ID, "1"): auto_run,
            (DEPLOY_ID, "1"): deploy_run,
        }
        self.job_rows = {
            (SECURITY_ID, "1"): [
                _job(10_001, "backend", SOURCE_STARTED, "2026-12-01T10:08:00Z", SECURITY_ID, "1"),
                _job(10_002, "web", "2026-12-01T10:03:00Z", "2026-12-01T10:09:00Z", SECURITY_ID, "1"),
            ],
            (AUTO_ID, "1"): [
                _job(20_000, "route-preflight", AUTO_STARTED, "2026-12-01T10:20:00Z", AUTO_ID, "1"),
                dispatch_job,
            ],
            (DEPLOY_ID, "1"): deploy_jobs,
        }
        self.status_rows = [
            _status(
                provenance.SECURITY_STATUS_CONTEXT,
                provenance.SECURITY_SUCCESS_DESCRIPTION,
                SECURITY_ID,
                "1",
                40_001,
                "2026-12-01T10:10:30Z",
            ),
        ]
        if not noop:
            self.status_rows.append(
                _status(
                    provenance.DEPLOY_STATUS_CONTEXT,
                    provenance.DEPLOY_SUCCESS_DESCRIPTION,
                    DEPLOY_ID,
                    "1",
                    40_002,
                    "2026-12-01T10:44:30Z",
                )
            )
        self.noop = noop
        self.backup_run = _run(
            run_id=BACKUP_ID,
            attempt="1",
            workflow_id=74,
            workflow_path=".github/workflows/platform-production-backup.yml",
            workflow_name="Platform production backup",
            event="workflow_dispatch",
            created="2026-12-01T10:13:00Z",
            started=BACKUP_STARTED,
            updated=BACKUP_COMPLETED,
            name=f"Platform backup/probe create s{SECURITY_ID}.1 {SOURCE_SHA}",
            title=f"Platform backup/probe create s{SECURITY_ID}.1 {SOURCE_SHA}",
        )
        self.backup_jobs = [
            _job(
                40_001,
                "Create restore-verified backup",
                BACKUP_STARTED,
                BACKUP_COMPLETED,
                BACKUP_ID,
                "1",
            )
        ]

    def workflow(self, path: str) -> Mapping[str, Any]:
        return self.workflows[path]

    def attempt(self, run_id: str, attempt: str) -> Mapping[str, Any]:
        return self.runs[(run_id, attempt)]

    def jobs(self, run_id: str, attempt: str) -> Sequence[Mapping[str, Any]]:
        return self.job_rows[(run_id, attempt)]

    def statuses(self, source_sha: str) -> Sequence[Mapping[str, Any]]:
        return self.status_rows

    def backup_success(
        self,
        source_security_run_id: str,
        source_security_attempt: str,
        source_sha: str,
        backup_run_id: str,
        backup_attempt: str,
    ) -> tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]:
        if (source_security_run_id, source_security_attempt, source_sha) != (SECURITY_ID, "1", SOURCE_SHA):
            raise timing.TimingError("backup_provenance_invalid")
        if (backup_run_id, backup_attempt) != (BACKUP_ID, "1"):
            raise timing.TimingError("backup_provenance_invalid")
        return self.backup_run, self.backup_jobs


class _HistoricalBackupApi:
    def __init__(self) -> None:
        self.run = {
            "id": int(BACKUP_ID),
            "workflow_id": 74,
            "run_attempt": 1,
            "path": backup_guard.BACKUP_WORKFLOW_PATH,
            "event": "workflow_dispatch",
            "head_branch": "dev",
            "head_sha": SOURCE_SHA,
            "display_title": f"Platform backup/probe create s{SECURITY_ID}.1 {SOURCE_SHA}",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-12-01T10:13:00Z",
            "run_started_at": BACKUP_STARTED,
            "updated_at": BACKUP_COMPLETED,
        }
        receipt = {
            "schema": 1,
            "kind": "platform_source_bound_backup_success",
            "repository": provenance.REPOSITORY_FULL_NAME,
            "ref": "refs/heads/dev",
            "operation": "create",
            "source_security_run_id": SECURITY_ID,
            "source_security_run_attempt": "1",
            "source_sha": SOURCE_SHA,
            "backup_workflow_path": backup_guard.BACKUP_WORKFLOW_PATH,
            "backup_run_id": BACKUP_ID,
            "backup_run_attempt": "1",
            "backup_head_sha": SOURCE_SHA,
            "archive_name": "platformdb-20261201T101500Z.dump",
            "format_version": 2,
            "archive_sha256": "b" * 64,
            "archive_size_bytes": 8192,
            "created": True,
            "restore_verified": True,
            "alembic_revision_verified": True,
            "restored_table_count": 137,
            "retained_pair_count": 1,
            "rotation_mode": "rotate-existing",
        }
        receipt_bytes = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
        archive_buffer = io.BytesIO()
        with zipfile.ZipFile(archive_buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            member = zipfile.ZipInfo(backup_guard.BACKUP_RECEIPT_NAME)
            member.external_attr = (stat.S_IFREG | 0o600) << 16
            archive.writestr(member, receipt_bytes)
        self.archive = archive_buffer.getvalue()
        digest = hashlib.sha256(self.archive).hexdigest()
        self.job = _job(
            40_001,
            backup_guard.BACKUP_JOB_NAME,
            BACKUP_STARTED,
            BACKUP_COMPLETED,
            BACKUP_ID,
            "1",
        )
        self.artifact = {
            "id": 90_001,
            "name": f"{backup_guard.BACKUP_ARTIFACT_PREFIX}{BACKUP_ID}-1",
            "expired": False,
            "size_in_bytes": len(self.archive),
            "digest": f"sha256:{digest}",
            "created_at": BACKUP_COMPLETED,
            "workflow_run": {"id": int(BACKUP_ID), "head_sha": SOURCE_SHA},
        }
        self.current_dev_reads = 0

    def backup_workflow(self, path: str) -> Mapping[str, Any]:
        return {"id": 74, "path": path}

    def backup_runs(
        self, workflow_id: int, branch: str, event: str, head_sha: str
    ) -> Sequence[Mapping[str, Any]]:
        assert (workflow_id, branch, event, head_sha) == (
            74,
            "dev",
            "workflow_dispatch",
            SOURCE_SHA,
        )
        return [self.run]

    def backup_jobs(self, run_id: str, run_attempt: str) -> Sequence[Mapping[str, Any]]:
        assert (run_id, run_attempt) == (BACKUP_ID, "1")
        return [self.job]

    def backup_artifacts(self, run_id: str) -> Sequence[Mapping[str, Any]]:
        assert run_id == BACKUP_ID
        return [self.artifact]

    def download_artifact(self, run_id: str, artifact_id: int, max_bytes: int) -> bytes:
        assert (run_id, artifact_id, max_bytes) == (
            BACKUP_ID,
            90_001,
            backup_guard.MAX_ARTIFACT_ZIP_BYTES,
        )
        return self.archive

    def current_dev_sha(self) -> str:
        self.current_dev_reads += 1
        return "c" * 40


class ReleaseChainTimingTests(unittest.TestCase):
    def _report(self, *, api: _FakeApi | None = None, backup: bool = True) -> dict[str, Any]:
        return timing.build_report(
            api or _FakeApi(),
            source_sha=SOURCE_SHA,
            security_run_id=SECURITY_ID,
            security_attempt="1",
            autodeploy_run_id=AUTO_ID,
            autodeploy_attempt="1",
            deployment_run_id=DEPLOY_ID,
            deployment_attempt="1",
            backup_run_id=BACKUP_ID if backup else None,
            backup_attempt="1" if backup else None,
        )

    def test_exact_actual_chain_reports_wall_critical_path_and_overlap_separately(self) -> None:
        report = self._report()
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["outcome"], "actual_deploy")
        self.assertEqual(report["correlation"], "exact_source_and_autodeploy_ids")
        self.assertEqual(report["backup_evidence"], "verified")
        self.assertEqual(report["seconds"]["security_to_actual_deploy_critical_path"], 44 * 60)
        self.assertEqual(report["seconds"]["backup_autodeploy_overlap"], 11 * 60)
        self.assertEqual(report["seconds"]["backup_deploy_overlap"], 0)
        self.assertEqual(
            report["seconds"]["job_parallel_overlap"],
            report["seconds"]["job_runtime_sum"] - report["seconds"]["job_active_wall"],
        )

        # GitHub can make the exact child visible while the successful
        # workflow_dispatch POST step is still waiting for its response.
        api = _FakeApi()
        api.runs[(DEPLOY_ID, "1")] = {
            **api.runs[(DEPLOY_ID, "1")],
            "created_at": "2026-12-01T10:26:30Z",
        }
        inside_dispatch = self._report(api=api)
        self.assertEqual(inside_dispatch["status"], "complete")

        # Preserve the accepted case where the child becomes visible after
        # the POST step has completed; only creation before POST start fails.
        api = _FakeApi()
        api.runs[(DEPLOY_ID, "1")] = {
            **api.runs[(DEPLOY_ID, "1")],
            "created_at": "2026-12-01T10:25:59Z",
        }
        before_dispatch = self._report(api=api)
        self.assertEqual(before_dispatch["status"], "incomplete")
        self.assertEqual(before_dispatch["failure_codes"], ["chain_order_invalid"])
        self.assertNotIn("seconds", before_dispatch)

    def test_successful_noop_is_excluded_from_actual_deploy_timing(self) -> None:
        report = self._report(api=_FakeApi(noop=True), backup=False)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["outcome"], "successful_noop")
        self.assertIsNone(report["seconds"]["security_to_actual_deploy_critical_path"])
        self.assertIsNone(report["seconds"]["security_complete_to_deploy_start"])
        self.assertIsNone(report["seconds"]["backup_deploy_overlap"])
        self.assertIn("backup_evidence_not_supplied", report["diagnostic_codes"])

    def test_wrong_source_and_wrong_baseline_parent_are_closed_fixed_codes(self) -> None:
        api = _FakeApi()
        api.runs[(AUTO_ID, "1")] = {**api.runs[(AUTO_ID, "1")], "head_sha": "b" * 40}
        report = self._report(api=api)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["failure_codes"], ["autodeploy_provenance_invalid"])

        api = _FakeApi()
        bad_deploy = dict(api.runs[(DEPLOY_ID, "1")])
        bad_deploy["name"] = bad_deploy["name"].replace(f"auto={AUTO_ID}.1", "auto=9999.1")
        bad_deploy["display_title"] = bad_deploy["name"]
        api.runs[(DEPLOY_ID, "1")] = bad_deploy
        report = self._report(api=api)
        self.assertEqual(report["failure_codes"], ["deployment_source_correlation_invalid"])

    def test_reversed_timestamps_and_backup_failures_do_not_emit_partial_metrics(self) -> None:
        api = _FakeApi()
        api.runs[(DEPLOY_ID, "1")] = {**api.runs[(DEPLOY_ID, "1")], "created_at": "2026-12-01T10:05:00Z"}
        report = self._report(api=api, backup=False)
        self.assertEqual(report["failure_codes"], ["chain_order_invalid"])
        self.assertNotIn("seconds", report)

        api = _FakeApi()
        first_security_job = api.job_rows[(SECURITY_ID, "1")][0]
        first_security_job["started_at"] = "2026-12-01T10:01:00Z"
        first_security_job["completed_at"] = "2026-12-01T10:00:59Z"
        rounded = self._report(api=api, backup=False)
        self.assertEqual(rounded["status"], "complete")
        self.assertGreaterEqual(rounded["seconds"]["job_active_wall"], 0)

        api = _FakeApi()
        first_security_job = api.job_rows[(SECURITY_ID, "1")][0]
        first_security_job["started_at"] = "2026-12-01T10:01:00Z"
        first_security_job["completed_at"] = "2026-12-01T10:00:58Z"
        report = self._report(api=api, backup=False)
        self.assertEqual(report["failure_codes"], ["job_timestamps_invalid"])
        self.assertNotIn("seconds", report)

        api = _FakeApi()
        api.backup_success = lambda *_args: (_ for _ in ()).throw(timing.TimingError("backup_provenance_invalid"))
        report = self._report(api=api)
        self.assertEqual(report["failure_codes"], ["backup_provenance_invalid"])

    def test_historical_backup_proof_validates_closed_receipt_without_current_dev_gate(self) -> None:
        api = _HistoricalBackupApi()
        binding = backup_guard.BackupBinding(
            repository=provenance.REPOSITORY_FULL_NAME,
            ref="refs/heads/dev",
            source_security_run_id=SECURITY_ID,
            source_security_run_attempt="1",
            source_sha=SOURCE_SHA,
        )
        run, jobs = timing.validate_historical_backup_success(
            api,
            binding,
            backup_run_id=BACKUP_ID,
            backup_run_attempt="1",
        )
        self.assertEqual(run["id"], int(BACKUP_ID))
        self.assertEqual(jobs, [api.job])
        self.assertEqual(api.current_dev_reads, 0)

        api = _HistoricalBackupApi()
        api.set_deadline = lambda *_args: None
        with patch.object(
            timing.backup_guard,
            "GitHubBackupProofApi",
            return_value=api,
        ):
            run, jobs = timing.GitHubReleaseTimingApi("fixture-token").backup_success(
                SECURITY_ID,
                "1",
                SOURCE_SHA,
                BACKUP_ID,
                "1",
            )
        self.assertEqual(run["id"], int(BACKUP_ID))
        self.assertEqual(jobs, [api.job])
        self.assertEqual(api.current_dev_reads, 0)

        api = _HistoricalBackupApi()
        api.run["head_sha"] = "c" * 40
        with self.assertRaises(timing.TimingError) as caught:
            timing.validate_historical_backup_success(
                api,
                binding,
                backup_run_id=BACKUP_ID,
                backup_run_attempt="1",
            )
        self.assertEqual(caught.exception.code, "backup_run_provenance_invalid")

        api = _HistoricalBackupApi()
        api.artifact["digest"] = "sha256:" + "d" * 64
        with self.assertRaises(timing.TimingError) as caught:
            timing.validate_historical_backup_success(
                api,
                binding,
                backup_run_id=BACKUP_ID,
                backup_run_attempt="1",
            )
        self.assertEqual(caught.exception.code, "backup_provenance_invalid")

    def test_job_names_and_api_failure_text_never_enter_report(self) -> None:
        api = _FakeApi()
        api.job_rows[(SECURITY_ID, "1")].append(
            _job(10_003, "untrusted step token=not-for-report", SOURCE_STARTED, SOURCE_COMPLETED, SECURITY_ID, "1")
        )
        report_text = json.dumps(self._report(api=api), sort_keys=True)
        self.assertNotIn("untrusted step", report_text)
        self.assertNotIn("token=", report_text)
        self.assertNotIn("AUTODEPLOY_DISPATCH_STEP_NAME", report_text)

    def test_api_client_uses_only_authenticated_get_and_rejects_redirects(self) -> None:
        class _Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _limit: int) -> bytes:
                return b"{\"id\":1}"

        class _Opener:
            request: Request | None = None

            def open(self, request: Request, timeout: int):
                self.request = request
                return _Response()

        opener = _Opener()
        with patch.object(timing, "build_opener", return_value=opener):
            api = timing.GitHubReleaseTimingApi("private-token")
            self.assertEqual(api._json("/repos/StrayForest/old_sparky/actions/runs/1"), {"id": 1})
        self.assertIsNotNone(opener.request)
        self.assertEqual(opener.request.get_method(), "GET")
        self.assertEqual(opener.request.get_header("Authorization"), "Bearer private-token")
        with self.assertRaises(timing.TimingError) as caught:
            timing._NoRedirect().redirect_request(
                Request("https://api.github.com/"), None, 302, "Found", {}, "https://example.invalid/"
            )
        self.assertEqual(caught.exception.code, "api_redirect_refused")


if __name__ == "__main__":
    unittest.main()
