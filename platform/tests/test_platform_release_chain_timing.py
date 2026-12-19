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
from tools import platform_live_qa_sequence as live_qa_sequence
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
                "2026-12-01T10:40:00Z",
                DEPLOY_ID,
                "1",
            ),
            _job(
                30_003,
                "Dispatch automatic post-deploy live QA",
                "2026-12-01T10:40:00Z",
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
            deploy_jobs[2].update(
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
        self.postdeploy_reader = _FakePostdeployQaApi()
        self.postdeploy_calls = 0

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

    def postdeploy_qa(self, **kwargs: Any) -> Mapping[str, Any]:
        self.postdeploy_calls += 1
        return timing.collect_postdeploy_qa_timing(self.postdeploy_reader, **kwargs)


class _FakePostdeployQaApi:
    sequence_workflow_id = 75
    public_workflow_id = 76
    user_workflow_id = 77

    def __init__(self, *, public_conclusion: str = "success", user_conclusion: str = "failure") -> None:
        self.sequence_id = 5005
        self.public_id = 6006
        self.user_id = 7007
        self.release_slug = f"gha-{DEPLOY_ID}-1-{SOURCE_SHA[:12]}"
        self.receipt_identity = {
            "actual_deployment_receipt_artifact_id": "8008",
            "actual_deployment_receipt_artifact_digest": "sha256:" + "a" * 64,
            "actual_deployment_receipt_sha256": "b" * 64,
            "actual_deployment_receipt_mode": "deploy",
            "actual_deployment_receipt_source_sha": SOURCE_SHA,
            "actual_deployment_receipt_release_slug": self.release_slug,
        }
        self.authorization: dict[str, Any] = {
            "schema": 2,
            "kind": live_qa_sequence.HANDOFF_AUTH_KIND,
            "repository": provenance.REPOSITORY_FULL_NAME,
            "deploy_workflow_path": provenance.DEPLOY_WORKFLOW_PATH,
            "deploy_run_id": DEPLOY_ID,
            "deploy_run_attempt": "1",
            **self.receipt_identity,
            "sequence_workflow_path": live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
            "sequence_workflow_id": self.sequence_workflow_id,
            "sequence_run_id": str(self.sequence_id),
            "sequence_run_attempt": "1",
        }
        self.sequence_title = live_qa_sequence._run_name(DEPLOY_ID, "1", SOURCE_SHA)
        sequence_conclusion = (
            "failure"
            if public_conclusion != "success" or user_conclusion != "success"
            else "success"
        )
        self.sequence_run = _run(
            run_id=str(self.sequence_id),
            attempt="1",
            workflow_id=self.sequence_workflow_id,
            workflow_path=live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
            workflow_name="Platform post-deploy live QA",
            event="workflow_dispatch",
            created="2026-12-01T10:42:00Z",
            started="2026-12-01T10:43:00Z",
            updated="2026-12-01T11:10:00Z",
            title=self.sequence_title,
        )
        self.sequence_run.update(status="completed", conclusion=sequence_conclusion)
        workflow_steps = [
            {"name": name, "status": "completed", "conclusion": "success"}
            for name in timing.POSTDEPLOY_SEQUENCE_STEPS
        ]
        if sequence_conclusion == "failure":
            if public_conclusion != "success":
                workflow_steps[5]["conclusion"] = "failure"
                for step in workflow_steps[6:]:
                    step["conclusion"] = "skipped"
            else:
                workflow_steps[-1]["conclusion"] = "failure"
        self.sequence_steps = [
            {"name": "Set up job", "status": "completed", "conclusion": "success"},
            *workflow_steps,
            {
                "name": "Post Check out trusted default-branch sequencer",
                "status": "completed",
                "conclusion": "success",
            },
            {"name": "Complete job", "status": "completed", "conclusion": "success"},
        ]
        sequence_job = _job(
            50_001,
            live_qa_sequence.SEQUENCE_JOB_NAME,
            "2026-12-01T10:43:00Z",
            "2026-12-01T11:10:00Z",
            str(self.sequence_id),
            "1",
        )
        sequence_job["conclusion"] = sequence_conclusion
        sequence_job["steps"] = self.sequence_steps
        self.jobs = {(self.sequence_id, 1): [sequence_job]}
        self.runs: dict[tuple[int, int], dict[str, Any]] = {
            (self.sequence_id, 1): self.sequence_run,
        }
        self.receipts: dict[str, dict[str, object]] = {}
        self._add_child(
            role="public",
            child_id=self.public_id,
            conclusion=public_conclusion,
            created="2026-12-01T10:44:00Z",
            started="2026-12-01T10:45:00Z",
            updated="2026-12-01T10:57:00Z",
        )
        if public_conclusion == "success":
            self._add_child(
                role="user-qa",
                child_id=self.user_id,
                conclusion=user_conclusion,
                created="2026-12-01T10:58:00Z",
                started="2026-12-01T10:59:00Z",
                updated="2026-12-01T11:05:00Z",
            )

    def _add_child(
        self,
        *,
        role: str,
        child_id: int,
        conclusion: str,
        created: str,
        started: str,
        updated: str,
    ) -> None:
        workflow_path = (
            live_qa_sequence.PUBLIC_WORKFLOW_PATH
            if role == "public"
            else live_qa_sequence.USER_QA_WORKFLOW_PATH
        )
        workflow_id = self.public_workflow_id if role == "public" else self.user_workflow_id
        workflow_name = "Platform live launch sanity" if role == "public" else "Platform live user QA"
        public_run_id = self.public_id if role == "public" else self.public_id
        marker = live_qa_sequence._marker(DEPLOY_ID, "1", SOURCE_SHA)
        self.receipts[role] = {
            "schema": 1,
            "kind": "platform-live-qa-child-dispatch",
            "repository": provenance.REPOSITORY_FULL_NAME,
            "sequence_workflow_path": live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
            "sequence_run_id": str(self.sequence_id),
            "sequence_run_attempt": "1",
            "sequence_source_sha": SOURCE_SHA,
            "deploy_run_id": DEPLOY_ID,
            "deploy_run_attempt": "1",
            "source_sha": SOURCE_SHA,
            "role": role,
            "child_workflow_path": workflow_path,
            "child_workflow_id": workflow_id,
            "child_run_id": str(child_id),
            "child_run_attempt": "1",
            "expected_target_sha": SOURCE_SHA,
            "public_run_id": str(public_run_id),
            "marker": marker,
        }
        run = _run(
            run_id=str(child_id),
            attempt="1",
            workflow_id=workflow_id,
            workflow_path=workflow_path,
            workflow_name=workflow_name,
            event="workflow_dispatch",
            created=created,
            started=started,
            updated=updated,
        )
        run.update(status="completed", conclusion=conclusion)
        self.runs[(child_id, 1)] = run
        expected_jobs = timing.POSTDEPLOY_CHILD_JOBS[role]
        child_jobs = [
            _job(
                child_id * 10 + index,
                name,
                started,
                updated,
                str(child_id),
                "1",
            )
            for index, name in enumerate(expected_jobs, start=1)
        ]
        if conclusion != "success":
            child_jobs[-1]["conclusion"] = "failure"
        self.jobs[(child_id, 1)] = child_jobs

    def workflow_id(self, path: str) -> int:
        return {
            live_qa_sequence.SEQUENCER_WORKFLOW_PATH: self.sequence_workflow_id,
            live_qa_sequence.PUBLIC_WORKFLOW_PATH: self.public_workflow_id,
            live_qa_sequence.USER_QA_WORKFLOW_PATH: self.user_workflow_id,
        }[path]

    def exact_handoff_authorization(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["parent_id"] == int(DEPLOY_ID)
        assert kwargs["attempt"] == 1
        assert kwargs["target_sha"] == SOURCE_SHA
        assert kwargs["timeout_seconds"] == 0
        return dict(self.authorization)

    def exact_deployment_receipt(self, **kwargs: Any) -> dict[str, object]:
        assert kwargs["parent_id"] == int(DEPLOY_ID)
        assert kwargs["attempt"] == 1
        assert kwargs["target_sha"] == SOURCE_SHA
        assert kwargs["expected_identity"] == self.receipt_identity
        return {**self.receipt_identity, "verified_mode": "deploy", "release_slug": self.release_slug}

    def exact_child_receipt(self, **kwargs: Any) -> dict[str, object]:
        role = kwargs["role"]
        assert kwargs["sequence_run_id"] == self.sequence_id
        assert kwargs["sequence_attempt"] == 1
        assert kwargs["target_sha"] == SOURCE_SHA
        assert kwargs["timeout_seconds"] == 0
        if role not in self.receipts:
            raise live_qa_sequence.SequenceError("child_receipt", "artifact_unavailable")
        return dict(self.receipts[role])

    def request(self, method: str, path: str, payload: object | None = None) -> object:
        assert method == "GET"
        assert payload is None
        base = path.split("?", 1)[0]
        parts = base.strip("/").split("/")
        if len(parts) == 5 and parts[0:2] == ["actions", "runs"] and parts[3] == "attempts":
            run_id, attempt = int(parts[2]), int(parts[4])
            if len(parts) == 5:
                return self.runs[(run_id, attempt)]
        if len(parts) == 6 and parts[0:2] == ["actions", "runs"] and parts[3] == "attempts" and parts[5] == "jobs":
            run_id, attempt = int(parts[2]), int(parts[4])
            rows = self.jobs[(run_id, attempt)]
            return {"total_count": len(rows), "jobs": rows}
        raise AssertionError("unexpected fixed GET endpoint")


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
    def _report(
        self,
        *,
        api: _FakeApi | None = None,
        backup: bool = True,
        include_postdeploy_qa: bool = False,
    ) -> dict[str, Any]:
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
            include_postdeploy_qa=include_postdeploy_qa,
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

    def test_optional_postdeploy_qa_measures_exact_failed_userqa_without_pass_credit(self) -> None:
        api = _FakeApi()
        report = self._report(api=api, include_postdeploy_qa=True)
        qa = report["postdeploy_qa"]
        self.assertEqual(report["status"], "complete")
        self.assertEqual(qa["status"], "measured")
        self.assertEqual(qa["workflow_conclusion"], "failure")
        self.assertTrue(qa["measurement_only"])
        self.assertEqual(qa["failure_codes"], [])
        self.assertEqual(qa["seconds"]["security_to_postdeploy_end"], 70 * 60)
        self.assertEqual(qa["seconds"]["production_job_to_postdeploy_end"], 30 * 60)
        self.assertEqual(qa["seconds"]["postdeploy_sequence_wall"], 28 * 60)
        self.assertEqual(qa["seconds"]["public_child_wall"], 13 * 60)
        self.assertEqual(qa["seconds"]["user_qa_child_wall"], 7 * 60)
        self.assertNotIn("qa_credit", qa)
        self.assertEqual(api.postdeploy_calls, 1)

    def test_optional_postdeploy_qa_success_requires_exact_children_and_is_opt_in(self) -> None:
        api = _FakeApi()
        self.assertNotIn("postdeploy_qa", self._report(api=api))
        self.assertEqual(api.postdeploy_calls, 0)

        api.postdeploy_reader = _FakePostdeployQaApi(user_conclusion="success")
        report = self._report(api=api, include_postdeploy_qa=True)
        self.assertEqual(report["postdeploy_qa"]["status"], "measured")
        self.assertEqual(report["postdeploy_qa"]["workflow_conclusion"], "success")
        self.assertEqual(report["postdeploy_qa"]["failure_codes"], [])
        self.assertIsNotNone(report["postdeploy_qa"]["seconds"]["user_qa_child_wall"])

        api = _FakeApi()
        api.postdeploy_reader = _FakePostdeployQaApi(public_conclusion="failure")
        public_failure = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(public_failure["status"], "measured")
        self.assertEqual(public_failure["workflow_conclusion"], "failure")
        self.assertIsNotNone(public_failure["seconds"]["public_child_wall"])
        self.assertIsNone(public_failure["seconds"]["user_qa_child_wall"])

        api = _FakeApi()
        api.postdeploy_reader.authorization["deploy_run_id"] = "9999"
        wrong_parent = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(wrong_parent["status"], "unverified")
        self.assertIsNone(wrong_parent["seconds"]["security_to_postdeploy_end"])
        self.assertEqual(wrong_parent["failure_codes"], ["postdeploy_authorization_invalid"])

        api = _FakeApi()
        api.postdeploy_reader.receipts.pop("user-qa")
        missing_child = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(missing_child["status"], "unverified")
        self.assertIsNone(missing_child["seconds"]["postdeploy_sequence_wall"])
        self.assertEqual(missing_child["failure_codes"], ["postdeploy_userqa_receipt_missing"])

        api = _FakeApi()
        sequence_job = api.postdeploy_reader.jobs[(api.postdeploy_reader.sequence_id, 1)][0]
        sequence_job["steps"].insert(
            -1,
            {"name": "Unrecognized runner step", "status": "completed", "conclusion": "success"},
        )
        unknown_step = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(unknown_step["status"], "unverified")
        self.assertTrue(all(value is None for value in unknown_step["seconds"].values()))
        self.assertEqual(unknown_step["failure_codes"], ["postdeploy_sequence_steps_invalid"])

        api = _FakeApi()
        sequence_job = api.postdeploy_reader.jobs[(api.postdeploy_reader.sequence_id, 1)][0]
        sequence_job["steps"][-2]["name"] = "Post Checkout"
        wrong_post_step = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(wrong_post_step["status"], "unverified")
        self.assertTrue(all(value is None for value in wrong_post_step["seconds"].values()))
        self.assertEqual(wrong_post_step["failure_codes"], ["postdeploy_sequence_steps_invalid"])

        api = _FakeApi(noop=True)
        no_deploy = self._report(api=api, backup=False, include_postdeploy_qa=True)
        self.assertEqual(no_deploy["postdeploy_qa"]["status"], "not_applicable")
        self.assertEqual(api.postdeploy_calls, 0)

    def test_optional_postdeploy_qa_in_progress_and_child_mismatch_never_emit_duration(self) -> None:
        api = _FakeApi()
        reader = api.postdeploy_reader
        reader.sequence_run["status"] = "in_progress"
        reader.sequence_run["conclusion"] = None
        sequence_job = reader.jobs[(reader.sequence_id, 1)][0]
        sequence_job["status"] = "in_progress"
        sequence_job["conclusion"] = None
        pending = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(pending["status"], "in_progress")
        self.assertTrue(all(value is None for value in pending["seconds"].values()))

        api = _FakeApi()
        api.postdeploy_reader.runs[(7007, 1)]["head_sha"] = "c" * 40
        mismatched_child = self._report(api=api, include_postdeploy_qa=True)["postdeploy_qa"]
        self.assertEqual(mismatched_child["status"], "unverified")
        self.assertIsNone(mismatched_child["seconds"]["security_to_postdeploy_end"])

    def test_postdeploy_cli_switch_is_separately_optional(self) -> None:
        common = [
            "--source-sha", SOURCE_SHA,
            "--security-run-id", SECURITY_ID,
            "--security-attempt", "1",
            "--autodeploy-run-id", AUTO_ID,
            "--autodeploy-attempt", "1",
            "--deployment-run-id", DEPLOY_ID,
            "--deployment-attempt", "1",
        ]
        self.assertFalse(timing._parser().parse_args(common).include_postdeploy_qa)
        self.assertTrue(
            timing._parser().parse_args([*common, "--include-postdeploy-qa"]).include_postdeploy_qa
        )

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

        postdeploy_text = json.dumps(
            self._report(api=_FakeApi(), include_postdeploy_qa=True), sort_keys=True
        )
        for value in (
            *timing.POSTDEPLOY_SEQUENCE_STEPS,
            live_qa_sequence.SEQUENCE_JOB_NAME,
            "5005",
            "6006",
            "7007",
        ):
            self.assertNotIn(value, postdeploy_text)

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
