#!/usr/bin/env python3
"""Read-only, source-bound timing report for one automatic release chain."""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import json
import os
import re
import time
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

try:  # Imported as ``tools.platform_release_chain_timing`` in contract tests.
    from . import platform_workflow_provenance as provenance
    from . import platform_backup_success_guard as backup_guard
    from . import platform_live_qa_sequence as live_qa_sequence
except ImportError:  # Executed directly from a runner checkout.
    import platform_workflow_provenance as provenance  # type: ignore[no-redef]
    import platform_backup_success_guard as backup_guard  # type: ignore[no-redef]
    import platform_live_qa_sequence as live_qa_sequence  # type: ignore[no-redef]


REPOSITORY = provenance.REPOSITORY_FULL_NAME
API_BASE = "https://api.github.com"
RUN_ID_RE = re.compile(r"[1-9][0-9]{0,31}\Z")
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
API_DIGEST_RE = re.compile(r"sha256:([0-9a-f]{64})\Z")
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_JOB_ROWS = 2_000
MAX_STATUS_ROWS = 10_000
MAX_INTERVAL_SECONDS = 30 * 24 * 60 * 60
JOB_TIMESTAMP_ROUNDING_TOLERANCE_SECONDS = 1
POSTDEPLOY_SEQUENCE_STEPS = (
    "Check out trusted default-branch sequencer",
    "Require the trusted dev default branch",
    "Dispatch public production QA",
    "Create exact public child receipt",
    "Upload exact public child receipt",
    "Require exact public success and dispatch UserQA",
    "Create exact UserQA child receipt",
    "Upload exact UserQA child receipt",
    "Require exact UserQA and cleanup success",
)
POSTDEPLOY_SEQUENCE_RUNNER_STEPS = (
    ("Set up job", "success"),
    ("Post Check out trusted default-branch sequencer", "success"),
    ("Complete job", "success"),
)
POSTDEPLOY_CHILD_JOBS = {
    "public": (
        "Validate live-launch handoff",
        "live-sanity",
        "Sanitize live-launch report",
    ),
    "user-qa": (
        "Validate live-user QA handoff",
        "Automated live-user QA on production server",
    ),
}
POSTDEPLOY_COMPLETED_CONCLUSIONS = frozenset(
    {
        "success", "failure", "cancelled", "timed_out", "action_required",
        "neutral", "skipped", "stale", "startup_failure",
    }
)


class TimingError(RuntimeError):
    """A closed, value-free diagnostic failure."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ReleaseTimingApi(Protocol):
    """Read-only API boundary used by the report and its hermetic tests."""

    def workflow(self, path: str) -> Mapping[str, Any]: ...

    def attempt(self, run_id: str, attempt: str) -> Mapping[str, Any]: ...

    def jobs(self, run_id: str, attempt: str) -> Sequence[Mapping[str, Any]]: ...

    def statuses(self, source_sha: str) -> Sequence[Mapping[str, Any]]: ...

    def backup_success(
        self,
        source_security_run_id: str,
        source_security_attempt: str,
        source_sha: str,
        backup_run_id: str,
        backup_attempt: str,
    ) -> tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]: ...

    def postdeploy_qa(
        self,
        *,
        source_sha: str,
        security_created: datetime,
        deployment_run_id: str,
        deployment_attempt: str,
        deployment_run: Mapping[str, Any],
        deployment_jobs: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]: ...


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise TimingError("api_json_invalid")
        result[key] = value
    return result


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise TimingError("api_redirect_refused")


class GitHubReleaseTimingApi:
    """Fetch bounded GitHub records with GET only and no credential redirects."""

    def __init__(self, token: str, *, api_base: str = API_BASE) -> None:
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8_192
            or token != token.strip()
            or "\n" in token
            or "\r" in token
            or api_base != API_BASE
        ):
            raise TimingError("credentials_or_endpoint_invalid")
        self._token = token
        self._opener = build_opener(_NoRedirect())
        self._workflows: dict[str, Mapping[str, Any]] = {}

    def _json(self, endpoint: str) -> object:
        if (
            not isinstance(endpoint, str)
            or not endpoint.startswith("/repos/StrayForest/old_sparky/")
            or ".." in endpoint.split("/")
            or len(endpoint) > 2_048
        ):
            raise TimingError("api_endpoint_invalid")
        request = Request(
            API_BASE + endpoint,
            method="GET",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "OldSparky-release-chain-timing",
            },
        )
        try:
            with self._opener.open(request, timeout=15) as response:
                if response.status != 200:
                    raise TimingError("api_error")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except TimingError:
            raise
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise TimingError("api_error") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TimingError("api_response_oversized")
        try:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
        except (UnicodeError, json.JSONDecodeError, RecursionError, TimingError) as exc:
            raise TimingError("api_json_invalid") from exc

    def workflow(self, path: str) -> Mapping[str, Any]:
        cached = self._workflows.get(path)
        if cached is not None:
            return cached
        if path not in {
            provenance.SECURITY_WORKFLOW_PATH,
            provenance.AUTODEPLOY_WORKFLOW_PATH,
            provenance.DEPLOY_WORKFLOW_PATH,
        }:
            raise TimingError("workflow_path_invalid")
        filename = quote(path.rsplit("/", 1)[-1], safe="")
        payload = self._json(f"/repos/{REPOSITORY}/actions/workflows/{filename}")
        if not isinstance(payload, Mapping):
            raise TimingError("workflow_payload_invalid")
        self._workflows[path] = payload
        return payload

    def attempt(self, run_id: str, attempt: str) -> Mapping[str, Any]:
        if RUN_ID_RE.fullmatch(run_id) is None or RUN_ID_RE.fullmatch(attempt) is None:
            raise TimingError("run_identity_invalid")
        payload = self._json(f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}")
        if not isinstance(payload, Mapping):
            raise TimingError("run_payload_invalid")
        return payload

    def jobs(self, run_id: str, attempt: str) -> Sequence[Mapping[str, Any]]:
        if RUN_ID_RE.fullmatch(run_id) is None or RUN_ID_RE.fullmatch(attempt) is None:
            raise TimingError("run_identity_invalid")
        rows = provenance.collect_github_api_pages(
            lambda page: self._json(
                f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}/jobs?"
                + urlencode({"per_page": 100, "page": page})
            ),
            collection_key="jobs",
            rows_limit=MAX_JOB_ROWS,
            page_limit=MAX_JOB_ROWS // 100,
            page_size=100,
        )
        if any(not isinstance(row, Mapping) for row in rows):
            raise TimingError("job_payload_invalid")
        return rows

    def statuses(self, source_sha: str) -> Sequence[Mapping[str, Any]]:
        if SHA_RE.fullmatch(source_sha) is None:
            raise TimingError("source_sha_invalid")
        rows = provenance.collect_github_api_pages(
            lambda page: self._json(
                f"/repos/{REPOSITORY}/commits/{source_sha}/statuses?"
                + urlencode({"per_page": 100, "page": page})
            ),
            collection_key="statuses",
            rows_limit=MAX_STATUS_ROWS,
            page_limit=MAX_STATUS_ROWS // 100,
            page_size=100,
        )
        if any(not isinstance(row, Mapping) for row in rows):
            raise TimingError("status_payload_invalid")
        return rows

    def backup_success(
        self,
        source_security_run_id: str,
        source_security_attempt: str,
        source_sha: str,
        backup_run_id: str,
        backup_attempt: str,
    ) -> tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]:
        api = backup_guard.GitHubBackupProofApi(REPOSITORY, API_BASE, self._token)
        deadline = time.monotonic() + 180
        api.set_deadline(deadline, time.monotonic)
        expected = backup_guard.BackupBinding(
            repository=REPOSITORY,
            ref="refs/heads/dev",
            source_security_run_id=source_security_run_id,
            source_security_run_attempt=source_security_attempt,
            source_sha=source_sha,
        )
        return validate_historical_backup_success(
            api,
            expected,
            backup_run_id=backup_run_id,
            backup_run_attempt=backup_attempt,
        )

    def postdeploy_qa(
        self,
        *,
        source_sha: str,
        security_created: datetime,
        deployment_run_id: str,
        deployment_attempt: str,
        deployment_run: Mapping[str, Any],
        deployment_jobs: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Any]:
        api = live_qa_sequence.GitHubActions(
            API_BASE,
            REPOSITORY,
            self._token,
        )
        return collect_postdeploy_qa_timing(
            api,
            source_sha=source_sha,
            security_created=security_created,
            deployment_run_id=deployment_run_id,
            deployment_attempt=deployment_attempt,
            deployment_run=deployment_run,
            deployment_jobs=deployment_jobs,
        )


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise TimingError("timestamp_invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimingError("timestamp_invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TimingError("timestamp_invalid")
    return parsed.astimezone(timezone.utc)


def validate_historical_backup_success(
    api: Any,
    expected: backup_guard.BackupBinding,
    *,
    backup_run_id: str,
    backup_run_attempt: str,
) -> tuple[Mapping[str, Any], Sequence[Mapping[str, Any]]]:
    """Validate one closed receipt for an exact historical source-bound backup.

    This read-only diagnostic intentionally does not require the source SHA to
    remain the current dev head. It still authenticates the exact Security
    source, backup run/attempt, successful job and API-bound receipt archive.
    """

    try:
        expected.validate()
        backup_id_value, backup_attempt_value = _identity(
            backup_run_id, backup_run_attempt
        )
        backup_id = str(backup_id_value)
        backup_try = str(backup_attempt_value)
        if backup_try != "1":
            raise TimingError("backup_attempt_invalid")
        workflow = api.backup_workflow(backup_guard.BACKUP_WORKFLOW_PATH)
        if (
            not isinstance(workflow, Mapping)
            or workflow.get("path") != backup_guard.BACKUP_WORKFLOW_PATH
            or type(workflow.get("id")) is not int
            or workflow["id"] <= 0
        ):
            raise TimingError("backup_workflow_invalid")
        runs = api.backup_runs(
            workflow["id"], "dev", "workflow_dispatch", expected.source_sha
        )
        if not isinstance(runs, Sequence) or isinstance(runs, (str, bytes)) or len(runs) > 10_000:
            raise TimingError("backup_run_list_invalid")
        candidates = [
            run for run in runs
            if isinstance(run, Mapping)
            and type(run.get("id")) is int
            and run.get("id") == int(backup_id)
        ]
        if len(candidates) != 1:
            raise TimingError("backup_run_identity_invalid")
        run = candidates[0]
        expected_title = (
            f"Platform backup/probe create s{expected.source_security_run_id}."
            f"{expected.source_security_run_attempt} {expected.source_sha}"
        )
        if (
            run.get("workflow_id") != workflow["id"]
            or type(run.get("run_attempt")) is not int
            or run.get("run_attempt") != int(backup_try)
            or run.get("path") != backup_guard.BACKUP_WORKFLOW_PATH
            or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "dev"
            or run.get("head_sha") != expected.source_sha
            or run.get("display_title") != expected_title
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
        ):
            raise TimingError("backup_run_provenance_invalid")
        created = _parse_time(run.get("created_at"))
        started = _parse_time(run.get("run_started_at"))
        updated = _parse_time(run.get("updated_at"))
        if created > started or started > updated or (updated - created).total_seconds() > MAX_INTERVAL_SECONDS:
            raise TimingError("backup_run_timestamps_invalid")

        jobs = api.backup_jobs(backup_id, backup_try)
        if not isinstance(jobs, Sequence) or isinstance(jobs, (str, bytes)) or not 1 <= len(jobs) <= 1_000:
            raise TimingError("backup_jobs_invalid")
        matching_jobs = [
            job for job in jobs
            if isinstance(job, Mapping) and job.get("name") == backup_guard.BACKUP_JOB_NAME
        ]
        if len(matching_jobs) != 1:
            raise TimingError("backup_job_identity_invalid")
        job = matching_jobs[0]
        if (
            type(job.get("id")) is not int
            or job["id"] <= 0
            or type(job.get("run_id")) is not int
            or job["run_id"] != int(backup_id)
            or (
                "run_attempt" in job
                and (type(job["run_attempt"]) is not int or job["run_attempt"] != int(backup_try))
            )
            or ("head_sha" in job and job.get("head_sha") != expected.source_sha)
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
        ):
            raise TimingError("backup_job_provenance_invalid")
        job_started = _parse_time(job.get("started_at"))
        job_completed = _parse_time(job.get("completed_at"))
        if not started <= job_started <= job_completed <= updated:
            raise TimingError("backup_job_timestamps_invalid")

        artifacts = api.backup_artifacts(backup_id)
        if not isinstance(artifacts, Sequence) or isinstance(artifacts, (str, bytes)) or len(artifacts) > 10_000:
            raise TimingError("backup_artifacts_invalid")
        artifact_name = f"{backup_guard.BACKUP_ARTIFACT_PREFIX}{backup_id}-{backup_try}"
        matching_artifacts = [
            artifact for artifact in artifacts
            if isinstance(artifact, Mapping) and artifact.get("name") == artifact_name
        ]
        if len(matching_artifacts) != 1:
            raise TimingError("backup_artifact_identity_invalid")
        artifact = matching_artifacts[0]
        workflow_run = artifact.get("workflow_run")
        if (
            type(artifact.get("id")) is not int
            or artifact["id"] <= 0
            or artifact.get("expired") is not False
            or type(artifact.get("size_in_bytes")) is not int
            or not 1 <= artifact["size_in_bytes"] <= backup_guard.MAX_ARTIFACT_ZIP_BYTES
            or not isinstance(artifact.get("digest"), str)
            or API_DIGEST_RE.fullmatch(artifact["digest"]) is None
            or not isinstance(workflow_run, Mapping)
            or type(workflow_run.get("id")) is not int
            or workflow_run["id"] != int(backup_id)
            or workflow_run.get("head_sha") != expected.source_sha
        ):
            raise TimingError("backup_artifact_provenance_invalid")
        artifact_created = _parse_time(artifact.get("created_at"))
        if not job_started <= artifact_created <= job_completed:
            raise TimingError("backup_artifact_timestamps_invalid")
        archive = api.download_artifact(
            backup_id,
            artifact["id"],
            backup_guard.MAX_ARTIFACT_ZIP_BYTES,
        )
        if not isinstance(archive, bytes) or len(archive) != artifact["size_in_bytes"]:
            raise TimingError("backup_artifact_size_invalid")
        backup_guard.validate_receipt_archive(
            archive,
            artifact["digest"],
            expected,
            backup_run_id=backup_id,
            backup_run_attempt=backup_try,
        )
        return run, jobs
    except TimingError:
        raise
    except Exception as exc:
        raise TimingError("backup_provenance_invalid") from exc


def _run_interval(run: Mapping[str, Any]) -> tuple[datetime, datetime, datetime]:
    created = _parse_time(run.get("created_at"))
    started = _parse_time(run.get("run_started_at"))
    ended = _parse_time(run.get("updated_at"))
    if (
        created > started
        or started > ended
        or (ended - created).total_seconds() > MAX_INTERVAL_SECONDS
    ):
        raise TimingError("run_timestamps_invalid")
    return created, started, ended


def _job_intervals(
    jobs: Sequence[Mapping[str, Any]],
    *,
    run: Mapping[str, Any],
    run_id: str,
    attempt: str,
    source_sha: str,
) -> list[tuple[datetime, datetime]]:
    _, run_started, run_ended = _run_interval(run)
    seen_ids: set[int] = set()
    intervals: list[tuple[datetime, datetime]] = []
    if not isinstance(jobs, Sequence) or isinstance(jobs, (str, bytes)) or not jobs:
        raise TimingError("job_payload_invalid")
    for job in jobs:
        if not isinstance(job, Mapping):
            raise TimingError("job_payload_invalid")
        job_id = job.get("id")
        if (
            type(job_id) is not int
            or job_id <= 0
            or job_id in seen_ids
            or not isinstance(job.get("name"), str)
        ):
            raise TimingError("job_identity_invalid")
        seen_ids.add(job_id)
        if "run_id" in job and (type(job["run_id"]) is not int or job["run_id"] != int(run_id)):
            raise TimingError("job_run_binding_invalid")
        if "run_attempt" in job and (
            type(job["run_attempt"]) is not int or job["run_attempt"] != int(attempt)
        ):
            raise TimingError("job_attempt_binding_invalid")
        if "head_sha" in job and job.get("head_sha") != source_sha:
            raise TimingError("job_source_binding_invalid")
        conclusions = {
            "success", "failure", "cancelled", "skipped", "timed_out",
            "action_required", "neutral", "stale", "startup_failure",
        }
        if job.get("status") != "completed" or job.get("conclusion") not in conclusions:
            raise TimingError("job_not_terminal")
        start_raw, end_raw = job.get("started_at"), job.get("completed_at")
        if start_raw is None and end_raw is None and job.get("conclusion") == "skipped":
            continue
        start, end = _parse_time(start_raw), _parse_time(end_raw)
        if start > end:
            rounding_gap = (start - end).total_seconds()
            if rounding_gap > JOB_TIMESTAMP_ROUNDING_TOLERANCE_SECONDS:
                raise TimingError("job_timestamps_invalid")
            # GitHub exposes whole-second timestamps. A one-second reversed
            # pair is bounded by the source precision; represent it as a
            # zero-length interval rather than inventing negative work time.
            end = start
        if start < run_started or end > run_ended:
            raise TimingError("job_timestamps_invalid")
        intervals.append((start, end))
    return intervals


def _union_seconds(intervals: Sequence[tuple[datetime, datetime]]) -> int:
    if not intervals:
        return 0
    ordered = sorted(intervals)
    start, end = ordered[0]
    total = 0.0
    for next_start, next_end in ordered[1:]:
        if next_start > end:
            total += (end - start).total_seconds()
            start, end = next_start, next_end
        elif next_end > end:
            end = next_end
    total += (end - start).total_seconds()
    return int(round(total))


def _overlap_seconds(
    first: tuple[datetime, datetime],
    second: tuple[datetime, datetime],
) -> int:
    start, end = max(first[0], second[0]), min(first[1], second[1])
    return max(0, int(round((end - start).total_seconds())))


def _dispatch_step_interval(
    auto_jobs: Sequence[Mapping[str, Any]],
    *,
    auto_started: datetime,
    auto_ended: datetime,
) -> tuple[datetime, datetime]:
    dispatch_jobs = [
        job for job in auto_jobs
        if job.get("name") == provenance.AUTODEPLOY_DISPATCH_JOB_NAME
    ]
    if len(dispatch_jobs) != 1:
        raise TimingError("autodeploy_dispatch_job_invalid")
    steps = dispatch_jobs[0].get("steps")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)):
        raise TimingError("autodeploy_dispatch_step_invalid")
    matching = [
        step for step in steps
        if isinstance(step, Mapping)
        and step.get("name") == provenance.AUTODEPLOY_DISPATCH_STEP_NAME
    ]
    if len(matching) != 1:
        raise TimingError("autodeploy_dispatch_step_invalid")
    step = matching[0]
    if step.get("status") != "completed" or step.get("conclusion") != "success":
        raise TimingError("autodeploy_dispatch_step_invalid")
    started, ended = _parse_time(step.get("started_at")), _parse_time(step.get("completed_at"))
    if started > ended or started < auto_started or ended > auto_ended:
        raise TimingError("autodeploy_dispatch_step_invalid")
    return started, ended


def _identity(run_id: str, attempt: str) -> tuple[int, int]:
    if RUN_ID_RE.fullmatch(run_id) is None or RUN_ID_RE.fullmatch(attempt) is None:
        raise TimingError("input_invalid")
    return int(run_id), int(attempt)


def _deployment_correlation(
    run: Mapping[str, Any],
    *,
    source_run_id: str,
    source_attempt: str,
    auto_run_id: str,
    auto_attempt: str,
) -> str:
    if run.get("name") == provenance.DEPLOY_WORKFLOW_NAME:
        return "source_sha_and_dispatch_order"
    title = run.get("display_title")
    match = (
        provenance.DEPLOY_BASELINE_RUN_NAME_RE.fullmatch(title)
        if isinstance(title, str) else None
    )
    if (
        match is None
        or match.group("source_id") != source_run_id
        or match.group("source_attempt") != source_attempt
        or match.group("auto_id") != auto_run_id
        or match.group("auto_attempt") != auto_attempt
    ):
        raise TimingError("deployment_source_correlation_invalid")
    return "exact_source_and_autodeploy_ids"


def _postdeploy_result(
    status: str,
    *,
    seconds: Mapping[str, int | None] | None = None,
    failure_code: str | None = None,
    workflow_conclusion: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "measurement_only": True,
        "workflow_conclusion": workflow_conclusion,
        "seconds": dict(seconds or {
            "security_to_postdeploy_end": None,
            "production_job_to_postdeploy_end": None,
            "postdeploy_sequence_wall": None,
            "public_child_wall": None,
            "user_qa_child_wall": None,
        }),
        "failure_codes": [failure_code] if failure_code else [],
    }


def _postdeploy_sequence_steps(job: Mapping[str, Any]) -> dict[str, str]:
    steps = job.get("steps")
    if (
        not isinstance(steps, Sequence)
        or isinstance(steps, (str, bytes))
        or len(steps) != len(POSTDEPLOY_SEQUENCE_STEPS) + len(POSTDEPLOY_SEQUENCE_RUNNER_STEPS)
    ):
        raise TimingError("postdeploy_sequence_steps_invalid")
    if (
        not isinstance(steps[0], Mapping)
        or not isinstance(steps[-2], Mapping)
        or not isinstance(steps[-1], Mapping)
    ):
        raise TimingError("postdeploy_sequence_steps_invalid")
    runner_rows = (steps[0], steps[-2], steps[-1])
    for (expected_name, expected_conclusion), step in zip(
        POSTDEPLOY_SEQUENCE_RUNNER_STEPS, runner_rows, strict=True
    ):
        if (
            step.get("name") != expected_name
            or step.get("status") != "completed"
            or step.get("conclusion") != expected_conclusion
        ):
            raise TimingError("postdeploy_sequence_steps_invalid")
    results: dict[str, str] = {}
    workflow_steps = steps[1:-2]
    for expected_name, step in zip(POSTDEPLOY_SEQUENCE_STEPS, workflow_steps, strict=True):
        if (
            not isinstance(step, Mapping)
            or step.get("name") != expected_name
            or step.get("status") != "completed"
            or step.get("conclusion") not in POSTDEPLOY_COMPLETED_CONCLUSIONS
        ):
            raise TimingError("postdeploy_sequence_steps_invalid")
        results[expected_name] = str(step["conclusion"])
    return results


def _postdeploy_run_interval(
    run: object,
    *,
    run_id: int,
    attempt: int,
    workflow_id: int,
    workflow_path: str,
    expected_head_sha: str | None,
    expected_title: str | None = None,
) -> tuple[str, datetime, datetime | None, datetime | None, str | None, str | None]:
    if not isinstance(run, Mapping):
        raise TimingError("postdeploy_run_invalid")
    head_sha = run.get("head_sha")
    if (
        run.get("id") != run_id
        or type(run.get("id")) is not int
        or run.get("run_attempt") != attempt
        or type(run.get("run_attempt")) is not int
        or run.get("workflow_id") != workflow_id
        or type(run.get("workflow_id")) is not int
        or run.get("path") != workflow_path
        or run.get("event") != "workflow_dispatch"
        or run.get("head_branch") != "dev"
        or not isinstance(head_sha, str)
        or SHA_RE.fullmatch(head_sha) is None
        or (expected_head_sha is not None and head_sha != expected_head_sha)
        or (expected_title is not None and run.get("display_title") != expected_title)
    ):
        raise TimingError("postdeploy_run_identity_invalid")
    created = _parse_time(run.get("created_at"))
    status = run.get("status")
    conclusion = run.get("conclusion")
    if status in live_qa_sequence.CHILD_PENDING and conclusion is None:
        return str(status), created, None, None, head_sha, None
    if status != "completed" or conclusion not in POSTDEPLOY_COMPLETED_CONCLUSIONS:
        raise TimingError("postdeploy_run_state_invalid")
    started = _parse_time(run.get("run_started_at"))
    ended = _parse_time(run.get("updated_at"))
    if created > started or started > ended or (ended - created).total_seconds() > MAX_INTERVAL_SECONDS:
        raise TimingError("postdeploy_run_timestamps_invalid")
    return str(status), created, started, ended, head_sha, str(conclusion)


def _postdeploy_jobs_page(
    api: Any,
    *,
    run_id: int,
    attempt: int,
) -> Sequence[Mapping[str, Any]]:
    payload = api.request(
        "GET",
        f"/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page=1",
    )
    if not isinstance(payload, Mapping):
        raise TimingError("postdeploy_jobs_invalid")
    rows = payload.get("jobs")
    total = payload.get("total_count")
    if (
        not isinstance(rows, list)
        or type(total) is not int
        or total != len(rows)
        or total >= 100
        or any(not isinstance(row, Mapping) for row in rows)
    ):
        raise TimingError("postdeploy_jobs_invalid")
    return rows


def _postdeploy_job_identity(
    job: Mapping[str, Any],
    *,
    expected_name: str,
    run_id: int,
    attempt: int,
    source_sha: str,
) -> None:
    job_id = job.get("id")
    if (
        type(job_id) is not int
        or job_id <= 0
        or job.get("name") != expected_name
        or ("run_id" in job and (type(job.get("run_id")) is not int or job["run_id"] != run_id))
        or (
            "run_attempt" in job
            and (type(job.get("run_attempt")) is not int or job["run_attempt"] != attempt)
        )
        or ("head_sha" in job and job.get("head_sha") != source_sha)
    ):
        raise TimingError("postdeploy_job_identity_invalid")


def _successful_job_interval(
    jobs: Sequence[Mapping[str, Any]],
    *,
    expected_name: str,
    run: Mapping[str, Any],
    run_id: str,
    attempt: str,
    source_sha: str,
) -> tuple[datetime, datetime]:
    matching = [job for job in jobs if job.get("name") == expected_name]
    if len(matching) != 1:
        raise TimingError("postdeploy_job_invalid")
    job = matching[0]
    _postdeploy_job_identity(
        job,
        expected_name=expected_name,
        run_id=int(run_id),
        attempt=int(attempt),
        source_sha=source_sha,
    )
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise TimingError("postdeploy_job_not_successful")
    _, run_started, run_ended = _run_interval(run)
    started, ended = _parse_time(job.get("started_at")), _parse_time(job.get("completed_at"))
    if started > ended or started < run_started or ended > run_ended:
        raise TimingError("postdeploy_job_timestamps_invalid")
    return started, ended


def _validate_sequence_job(
    jobs: Sequence[Mapping[str, Any]],
    *,
    sequence_run_id: int,
    sequence_attempt: int,
    sequence_source_sha: str,
    run_status: str,
    run_conclusion: str | None,
) -> tuple[Mapping[str, Any], dict[str, str] | None]:
    if len(jobs) != 1:
        raise TimingError("postdeploy_sequence_jobs_invalid")
    job = jobs[0]
    _postdeploy_job_identity(
        job,
        expected_name=live_qa_sequence.SEQUENCE_JOB_NAME,
        run_id=sequence_run_id,
        attempt=sequence_attempt,
        source_sha=sequence_source_sha,
    )
    if run_status != "completed":
        if (
            job.get("status") not in live_qa_sequence.CHILD_PENDING
            or job.get("conclusion") is not None
        ):
            raise TimingError("postdeploy_sequence_jobs_invalid")
        return job, None
    if (
        job.get("status") != "completed"
        or job.get("conclusion") != run_conclusion
    ):
        raise TimingError("postdeploy_sequence_jobs_invalid")
    return job, _postdeploy_sequence_steps(job)


def _validate_postdeploy_child_jobs(
    api: Any,
    *,
    run_id: int,
    attempt: int,
    source_sha: str,
    role: str,
    run_conclusion: str,
) -> None:
    rows = _postdeploy_jobs_page(api, run_id=run_id, attempt=attempt)
    expected = POSTDEPLOY_CHILD_JOBS[role]
    names = [row.get("name") for row in rows]
    if len(rows) != len(expected) or set(names) != set(expected) or len(set(names)) != len(names):
        raise TimingError("postdeploy_child_jobs_invalid")
    conclusions: list[str] = []
    seen_ids: set[int] = set()
    for row in rows:
        job_id = row.get("id")
        if type(job_id) is not int or job_id <= 0 or job_id in seen_ids:
            raise TimingError("postdeploy_child_jobs_invalid")
        seen_ids.add(job_id)
        _postdeploy_job_identity(
            row,
            expected_name=str(row.get("name")),
            run_id=run_id,
            attempt=attempt,
            source_sha=source_sha,
        )
        if (
            row.get("status") != "completed"
            or row.get("conclusion") not in POSTDEPLOY_COMPLETED_CONCLUSIONS
        ):
            raise TimingError("postdeploy_child_jobs_invalid")
        conclusions.append(str(row["conclusion"]))
    if run_conclusion == "success":
        if any(conclusion != "success" for conclusion in conclusions):
            raise TimingError("postdeploy_child_jobs_invalid")
    elif all(conclusion == "success" for conclusion in conclusions):
        raise TimingError("postdeploy_child_jobs_invalid")


def _load_postdeploy_child(
    api: Any,
    *,
    sequence_run_id: int,
    sequence_attempt: int,
    sequence_source_sha: str,
    deployment_run_id: int,
    deployment_attempt: int,
    target_sha: str,
    role: str,
    expected_public_run_id: str | None = None,
) -> tuple[dict[str, object] | None, str | None, datetime | None, datetime | None]:
    try:
        document = api.exact_child_receipt(
            sequence_run_id=sequence_run_id,
            sequence_attempt=sequence_attempt,
            role=role,
            target_sha=sequence_source_sha,
            timeout_seconds=0,
        )
    except live_qa_sequence.SequenceError as exc:
        if exc.stage == "child_receipt" and exc.reason == "artifact_unavailable":
            return None, None, None, None
        raise TimingError("postdeploy_child_receipt_invalid") from None
    if not isinstance(document, dict):
        raise TimingError("postdeploy_child_receipt_invalid")
    child_id_text = document.get("child_run_id")
    child_attempt_text = document.get("child_run_attempt")
    child_id = int(child_id_text) if isinstance(child_id_text, str) and RUN_ID_RE.fullmatch(child_id_text) else 0
    child_attempt = int(child_attempt_text) if isinstance(child_attempt_text, str) and RUN_ID_RE.fullmatch(child_attempt_text) else 0
    if not child_id or child_attempt != 1:
        raise TimingError("postdeploy_child_receipt_invalid")
    workflow_path = (
        live_qa_sequence.PUBLIC_WORKFLOW_PATH
        if role == "public"
        else live_qa_sequence.USER_QA_WORKFLOW_PATH
    )
    workflow_id = api.workflow_id(workflow_path)
    try:
        live_qa_sequence.validate_child_receipt(
            document,
            repository=live_qa_sequence.REPO,
            role=role,
            sequence_run_id=sequence_run_id,
            sequence_attempt=sequence_attempt,
            sequence_source_sha=sequence_source_sha,
            deploy_run_id=deployment_run_id,
            deploy_attempt=deployment_attempt,
            child_run_id=child_id,
            child_attempt=child_attempt,
            child_workflow_id=workflow_id,
            target_sha=target_sha,
            expected_public_run_id=expected_public_run_id,
        )
    except live_qa_sequence.SequenceError:
        raise TimingError("postdeploy_child_receipt_invalid") from None
    run = api.request("GET", f"/actions/runs/{child_id}/attempts/{child_attempt}")
    status, created, started, ended, _head_sha, conclusion = _postdeploy_run_interval(
        run,
        run_id=child_id,
        attempt=child_attempt,
        workflow_id=workflow_id,
        workflow_path=workflow_path,
        expected_head_sha=target_sha,
    )
    if status != "completed" or conclusion is None or started is None or ended is None:
        return dict(document), "in_progress", created, None
    if conclusion not in {"success", "failure", "cancelled", "timed_out", "startup_failure"}:
        raise TimingError("postdeploy_child_state_invalid")
    _validate_postdeploy_child_jobs(
        api,
        run_id=child_id,
        attempt=child_attempt,
        source_sha=target_sha,
        role=role,
        run_conclusion=conclusion,
    )
    return dict(document), ("success" if conclusion == "success" else "failed"), created, ended


def collect_postdeploy_qa_timing(
    api: Any,
    *,
    source_sha: str,
    security_created: datetime,
    deployment_run_id: str,
    deployment_attempt: str,
    deployment_run: Mapping[str, Any],
    deployment_jobs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Measure an exact sequencer and its dispatched children, read-only.

    This is a timing diagnostic only. The existing handoff and deployment
    workflows remain the authority for deployment and QA outcomes.
    """

    try:
        deploy_id, deploy_try = _identity(deployment_run_id, deployment_attempt)
        prod_started, prod_ended = _successful_job_interval(
            deployment_jobs,
            expected_name=provenance.DEPLOY_JOB_NAME,
            run=deployment_run,
            run_id=deployment_run_id,
            attempt=deployment_attempt,
            source_sha=source_sha,
        )
        handoff_started, _handoff_ended = _successful_job_interval(
            deployment_jobs,
            expected_name="Dispatch automatic post-deploy live QA",
            run=deployment_run,
            run_id=deployment_run_id,
            attempt=deployment_attempt,
            source_sha=source_sha,
        )
        if prod_ended > handoff_started:
            raise TimingError("postdeploy_job_order_invalid")

        sequence_workflow_id = api.workflow_id(live_qa_sequence.SEQUENCER_WORKFLOW_PATH)
        authorization = api.exact_handoff_authorization(
            parent_id=deploy_id,
            attempt=deploy_try,
            target_sha=source_sha,
            release_slug=None,
            sequence_run_id=None,
            sequence_attempt=None,
            sequence_workflow_id=sequence_workflow_id,
            timeout_seconds=0,
        )
        if not isinstance(authorization, Mapping):
            raise TimingError("postdeploy_authorization_invalid")
        sequence_id_text = authorization.get("sequence_run_id")
        sequence_attempt_text = authorization.get("sequence_run_attempt")
        if (
            not isinstance(sequence_id_text, str)
            or RUN_ID_RE.fullmatch(sequence_id_text) is None
            or sequence_attempt_text != "1"
        ):
            raise TimingError("postdeploy_authorization_invalid")
        sequence_id, sequence_attempt = int(sequence_id_text), int(sequence_attempt_text)
        receipt_identity = {
            key: authorization.get(key)
            for key in live_qa_sequence.HANDOFF_RECEIPT_FIELDS
        }
        receipt = api.exact_deployment_receipt(
            parent_id=deploy_id,
            attempt=deploy_try,
            target_sha=source_sha,
            expected_identity=receipt_identity,
        )
        if (
            not isinstance(receipt, Mapping)
            or receipt.get("verified_mode") not in live_qa_sequence.NORMAL_DEPLOYMENT_MODES
        ):
            raise TimingError("postdeploy_deployment_receipt_invalid")
        try:
            authorization = live_qa_sequence.validate_handoff_authorization(
                authorization,
                repository=live_qa_sequence.REPO,
                parent_run_id=deploy_id,
                parent_attempt=deploy_try,
                target_sha=source_sha,
                release_slug=str(receipt["release_slug"]),
                sequence_run_id=sequence_id,
                sequence_attempt=sequence_attempt,
                sequence_workflow_id=sequence_workflow_id,
                receipt_identity=receipt_identity,
            )
        except live_qa_sequence.SequenceError:
            raise TimingError("postdeploy_authorization_invalid") from None

        sequence_title = live_qa_sequence._run_name(
            str(deploy_id), str(deploy_try), source_sha
        )
        sequence_run = api.request(
            "GET", f"/actions/runs/{sequence_id}/attempts/{sequence_attempt}"
        )
        sequence_status, sequence_created, sequence_started, sequence_ended, sequence_source_sha, sequence_conclusion = (
            _postdeploy_run_interval(
                sequence_run,
                run_id=sequence_id,
                attempt=sequence_attempt,
                workflow_id=sequence_workflow_id,
                workflow_path=live_qa_sequence.SEQUENCER_WORKFLOW_PATH,
                expected_head_sha=None,
                expected_title=sequence_title,
            )
        )
        if sequence_created < prod_ended or sequence_created < handoff_started:
            raise TimingError("postdeploy_sequence_order_invalid")
        sequence_jobs = _postdeploy_jobs_page(
            api, run_id=sequence_id, attempt=sequence_attempt
        )
        sequence_job, steps = _validate_sequence_job(
            sequence_jobs,
            sequence_run_id=sequence_id,
            sequence_attempt=sequence_attempt,
            sequence_source_sha=sequence_source_sha,
            run_status=sequence_status,
            run_conclusion=sequence_conclusion,
        )
        if steps is None:
            return _postdeploy_result("in_progress")
        if sequence_source_sha is None or sequence_ended is None or sequence_conclusion is None:
            raise TimingError("postdeploy_sequence_invalid")

        public_run_step = steps["Dispatch public production QA"]
        user_dispatch_step = steps["Require exact public success and dispatch UserQA"]
        user_receipt_step = steps["Upload exact UserQA child receipt"]
        if public_run_step != "success":
            raise TimingError("postdeploy_public_not_dispatched")

        public_receipt, public_status, public_created, public_ended = _load_postdeploy_child(
            api,
            sequence_run_id=sequence_id,
            sequence_attempt=sequence_attempt,
            sequence_source_sha=sequence_source_sha,
            deployment_run_id=deploy_id,
            deployment_attempt=deploy_try,
            target_sha=source_sha,
            role="public",
        )
        if public_receipt is None or public_status is None or public_created is None or public_ended is None:
            raise TimingError("postdeploy_public_receipt_missing")
        public_id = public_receipt.get("child_run_id")
        if public_created < sequence_created or public_ended > sequence_ended:
            raise TimingError("postdeploy_child_order_invalid")

        user_receipt, user_status, user_created, user_ended = _load_postdeploy_child(
            api,
            sequence_run_id=sequence_id,
            sequence_attempt=sequence_attempt,
            sequence_source_sha=sequence_source_sha,
            deployment_run_id=deploy_id,
            deployment_attempt=deploy_try,
            target_sha=source_sha,
            role="user-qa",
            expected_public_run_id=str(public_id),
        )
        if user_receipt is not None:
            if (
                user_status is None
                or user_created is None
                or user_ended is None
                or user_created < public_ended
                or user_ended > sequence_ended
                or user_dispatch_step != "success"
                or user_receipt_step != "success"
            ):
                raise TimingError("postdeploy_userqa_receipt_invalid")
        elif user_dispatch_step == "success" or user_receipt_step == "success":
            raise TimingError("postdeploy_userqa_receipt_missing")

        if sequence_conclusion == "success":
            if (
                any(value != "success" for value in steps.values())
                or public_status != "success"
                or user_status != "success"
                or user_receipt is None
            ):
                raise TimingError("postdeploy_success_evidence_invalid")
            status = "passed"
        elif sequence_conclusion == "failure":
            failures = [name for name, result in steps.items() if result == "failure"]
            if len(failures) != 1:
                raise TimingError("postdeploy_failure_evidence_invalid")
            failure_step = failures[0]
            if failure_step == "Require exact public success and dispatch UserQA":
                if (
                    any(value != "success" for name, value in steps.items()
                        if POSTDEPLOY_SEQUENCE_STEPS.index(name) < POSTDEPLOY_SEQUENCE_STEPS.index(failure_step))
                    or any(value != "skipped" for name, value in steps.items()
                        if POSTDEPLOY_SEQUENCE_STEPS.index(name) > POSTDEPLOY_SEQUENCE_STEPS.index(failure_step))
                    or user_receipt is not None
                ):
                    raise TimingError("postdeploy_failure_evidence_invalid")
            elif failure_step == "Require exact UserQA and cleanup success":
                if (
                    any(value != "success" for name, value in steps.items() if name != failure_step)
                    or public_status != "success"
                    or user_receipt is None
                    or user_status is None
                ):
                    raise TimingError("postdeploy_failure_evidence_invalid")
            else:
                raise TimingError("postdeploy_failure_evidence_invalid")
            status = "failed"
        else:
            raise TimingError("postdeploy_sequence_conclusion_invalid")

        if sequence_ended < security_created:
            raise TimingError("postdeploy_timeline_invalid")
        seconds = {
            "security_to_postdeploy_end": int(round((sequence_ended - security_created).total_seconds())),
            "production_job_to_postdeploy_end": int(round((sequence_ended - prod_ended).total_seconds())),
            "postdeploy_sequence_wall": int(round((sequence_ended - sequence_created).total_seconds())),
            "public_child_wall": int(round((public_ended - public_created).total_seconds())),
            "user_qa_child_wall": (
                int(round((user_ended - user_created).total_seconds()))
                if user_created is not None and user_ended is not None
                else None
            ),
        }
        if any(value is not None and value < 0 for value in seconds.values()):
            raise TimingError("postdeploy_timeline_invalid")
        return _postdeploy_result(
            "measured",
            seconds=seconds,
            workflow_conclusion="success" if status == "passed" else "failure",
        )
    except TimingError as exc:
        return _postdeploy_result("unverified", failure_code=exc.code)
    except live_qa_sequence.SequenceError as exc:
        reason = (
            "postdeploy_handoff_unavailable"
            if exc.stage == "authorization" and exc.reason == "artifact_unavailable"
            else "postdeploy_child_receipt_unavailable"
            if exc.stage == "child_receipt" and exc.reason == "artifact_unavailable"
            else "postdeploy_evidence_invalid"
        )
        return _postdeploy_result("unverified", failure_code=reason)
    except Exception:
        return _postdeploy_result("unverified", failure_code="postdeploy_evidence_invalid")


def build_report(
    api: ReleaseTimingApi,
    *,
    source_sha: str,
    security_run_id: str,
    security_attempt: str,
    autodeploy_run_id: str,
    autodeploy_attempt: str,
    deployment_run_id: str,
    deployment_attempt: str,
    backup_run_id: str | None = None,
    backup_attempt: str | None = None,
    include_postdeploy_qa: bool = False,
) -> dict[str, Any]:
    """Authenticate one source chain and return only bounded timing fields."""

    try:
        if SHA_RE.fullmatch(source_sha) is None:
            raise TimingError("input_invalid")
        security_id, security_try = _identity(security_run_id, security_attempt)
        auto_id, auto_try = _identity(autodeploy_run_id, autodeploy_attempt)
        deploy_id, deploy_try = _identity(deployment_run_id, deployment_attempt)
        if len({security_id, auto_id, deploy_id}) != 3:
            raise TimingError("input_invalid")
        if (backup_run_id is None) != (backup_attempt is None):
            raise TimingError("input_invalid")
        if backup_run_id is not None and backup_attempt is not None:
            backup_id, backup_try = _identity(backup_run_id, backup_attempt)
            if backup_id in {security_id, auto_id, deploy_id}:
                raise TimingError("input_invalid")
        else:
            backup_id = backup_try = None

        security_workflow = api.workflow(provenance.SECURITY_WORKFLOW_PATH)
        security_run = api.attempt(security_run_id, security_attempt)
        security_statuses = api.statuses(source_sha)
        try:
            provenance.validate_security_marker(
                security_workflow,
                security_run,
                security_statuses,
                expected_run_id=security_id,
                expected_attempt=security_try,
                expected_target_sha=source_sha,
                max_age=None,
            )
        except provenance.ProvenanceError as exc:
            raise TimingError("security_provenance_invalid") from exc
        security_jobs = api.jobs(security_run_id, security_attempt)

        auto_workflow = api.workflow(provenance.AUTODEPLOY_WORKFLOW_PATH)
        auto_run = api.attempt(autodeploy_run_id, autodeploy_attempt)
        auto_jobs = api.jobs(autodeploy_run_id, autodeploy_attempt)
        try:
            provenance.validate_autodeploy_dispatch(
                auto_workflow,
                auto_run,
                auto_jobs,
                expected_run_id=auto_id,
                expected_attempt=auto_try,
                expected_target_sha=source_sha,
            )
        except provenance.ProvenanceError as exc:
            raise TimingError("autodeploy_provenance_invalid") from exc

        deploy_workflow = api.workflow(provenance.DEPLOY_WORKFLOW_PATH)
        deploy_run = api.attempt(deployment_run_id, deployment_attempt)
        deploy_jobs = api.jobs(deployment_run_id, deployment_attempt)
        deploy_statuses = api.statuses(source_sha)
        try:
            deployed = provenance.validate_deployment_event(
                deploy_workflow,
                deploy_run,
                deploy_jobs,
                deploy_statuses,
                expected_run_id=deploy_id,
                expected_attempt=deploy_try,
                expected_target_sha=source_sha,
                max_age=None,
            )
        except provenance.ProvenanceError as exc:
            raise TimingError("deployment_provenance_invalid") from exc
        correlation = _deployment_correlation(
            deploy_run,
            source_run_id=security_run_id,
            source_attempt=security_attempt,
            auto_run_id=autodeploy_run_id,
            auto_attempt=autodeploy_attempt,
        )

        backup_run: Mapping[str, Any] | None = None
        backup_jobs: Sequence[Mapping[str, Any]] = ()
        backup_verified = False
        if backup_id is not None and backup_try is not None:
            try:
                backup_run, backup_jobs = api.backup_success(
                    security_run_id,
                    security_attempt,
                    source_sha,
                    str(backup_run_id),
                    str(backup_attempt),
                )
            except TimingError:
                raise
            except Exception as exc:
                raise TimingError("backup_provenance_invalid") from exc
            backup_verified = True

        security_created, security_started, security_ended = _run_interval(security_run)
        auto_created, auto_started, auto_ended = _run_interval(auto_run)
        deploy_created, deploy_started, deploy_ended = _run_interval(deploy_run)
        dispatch_started, dispatch_ended = _dispatch_step_interval(
            auto_jobs, auto_started=auto_started, auto_ended=auto_ended
        )
        if not (
            security_ended <= auto_created <= auto_started <= auto_ended
            and auto_started <= dispatch_started <= dispatch_ended <= auto_ended
            # workflow_dispatch can create the child before its POST step
            # receives the response, or expose it after that step completes.
            # The exact successful dispatch step still bounds the earliest
            # permissible child creation; no response-time upper bound exists.
            and dispatch_started <= deploy_created <= deploy_started <= deploy_ended
        ):
            raise TimingError("chain_order_invalid")
        intervals = []
        for rows, run, run_id, attempt in (
            (security_jobs, security_run, security_run_id, security_attempt),
            (auto_jobs, auto_run, autodeploy_run_id, autodeploy_attempt),
            (deploy_jobs, deploy_run, deployment_run_id, deployment_attempt),
        ):
            intervals.extend(_job_intervals(
                rows,
                run=run,
                run_id=run_id,
                attempt=attempt,
                source_sha=source_sha,
            ))

        backup_wall = backup_overlap = backup_deploy_overlap = None
        if backup_verified and backup_run is not None:
            backup_created, backup_started, backup_ended = _run_interval(backup_run)
            if not security_ended <= backup_created <= backup_started <= backup_ended <= dispatch_started:
                raise TimingError("backup_chain_order_invalid")
            backup_wall = int(round((backup_ended - backup_created).total_seconds()))
            backup_overlap = _overlap_seconds((backup_started, backup_ended), (auto_started, auto_ended))
            backup_deploy_overlap = (
                _overlap_seconds((backup_started, backup_ended), (deploy_started, deploy_ended))
                if deployed else None
            )
            intervals.extend(_job_intervals(
                backup_jobs,
                run=backup_run,
                run_id=str(backup_run_id),
                attempt=str(backup_attempt),
                source_sha=source_sha,
            ))

        job_runtime = int(round(sum((end - start).total_seconds() for start, end in intervals)))
        job_active = _union_seconds(intervals)
        report = {
            "schema": 1,
            "status": "complete",
            "source_sha": source_sha,
            "outcome": "actual_deploy" if deployed else "successful_noop",
            "correlation": correlation,
            "runs": {
                "security": {"run_id": security_run_id, "attempt": security_attempt},
                "autodeploy": {"run_id": autodeploy_run_id, "attempt": autodeploy_attempt},
                "backup": (
                    {"run_id": backup_run_id, "attempt": backup_attempt}
                    if backup_verified else None
                ),
                "deployment": {"run_id": deployment_run_id, "attempt": deployment_attempt},
            },
            "backup_evidence": "verified" if backup_verified else "not_supplied",
            "seconds": {
                "security_workflow_wall": int(round((security_ended - security_created).total_seconds())),
                "autodeploy_workflow_wall": int(round((auto_ended - auto_created).total_seconds())),
                "backup_workflow_wall": backup_wall,
                "deployment_workflow_wall": int(round((deploy_ended - deploy_created).total_seconds())),
                "security_to_resolution_wall": int(round((deploy_ended - security_created).total_seconds())),
                "security_to_actual_deploy_critical_path": (
                    int(round((deploy_ended - security_started).total_seconds())) if deployed else None
                ),
                "security_complete_to_deploy_start": (
                    int(round((deploy_started - security_ended).total_seconds())) if deployed else None
                ),
                "backup_autodeploy_overlap": backup_overlap,
                "backup_deploy_overlap": backup_deploy_overlap,
                "job_runtime_sum": job_runtime,
                "job_active_wall": job_active,
                "job_parallel_overlap": max(0, job_runtime - job_active),
            },
            "diagnostic_codes": [
                *(["backup_evidence_not_supplied"] if not backup_verified else []),
                *(["backup_deploy_overlap"] if backup_deploy_overlap is not None and backup_deploy_overlap > 0 else []),
            ],
            "failure_codes": [],
        }
        if include_postdeploy_qa:
            if not deployed:
                report["postdeploy_qa"] = _postdeploy_result("not_applicable")
            else:
                try:
                    report["postdeploy_qa"] = api.postdeploy_qa(
                        source_sha=source_sha,
                        security_created=security_created,
                        deployment_run_id=deployment_run_id,
                        deployment_attempt=deployment_attempt,
                        deployment_run=deploy_run,
                        deployment_jobs=deploy_jobs,
                    )
                except Exception:
                    report["postdeploy_qa"] = _postdeploy_result(
                        "unverified", failure_code="postdeploy_evidence_invalid"
                    )
        return report
    except TimingError as exc:
        return {"schema": 1, "status": "incomplete", "failure_codes": [exc.code]}
    except Exception:
        return {"schema": 1, "status": "incomplete", "failure_codes": ["report_invalid"]}


class _TimingArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> None:
        raise TimingError("arguments_invalid")


def _parser() -> argparse.ArgumentParser:
    parser = _TimingArgumentParser(description=__doc__)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--security-run-id", required=True)
    parser.add_argument("--security-attempt", required=True)
    parser.add_argument("--autodeploy-run-id", required=True)
    parser.add_argument("--autodeploy-attempt", required=True)
    parser.add_argument("--deployment-run-id", required=True)
    parser.add_argument("--deployment-attempt", required=True)
    parser.add_argument("--backup-run-id")
    parser.add_argument("--backup-attempt")
    parser.add_argument(
        "--include-postdeploy-qa",
        action="store_true",
        help="also measure the exact automatic post-deploy QA sequence and children",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if not token:
            raise TimingError("credentials_missing")
        repository_context = os.environ.get("GITHUB_REPOSITORY")
        if repository_context is not None and repository_context != REPOSITORY:
            raise TimingError("repository_context_invalid")
        api = GitHubReleaseTimingApi(token)
        result = build_report(
            api,
            source_sha=args.source_sha,
            security_run_id=args.security_run_id,
            security_attempt=args.security_attempt,
            autodeploy_run_id=args.autodeploy_run_id,
            autodeploy_attempt=args.autodeploy_attempt,
            deployment_run_id=args.deployment_run_id,
            deployment_attempt=args.deployment_attempt,
            backup_run_id=args.backup_run_id,
            backup_attempt=args.backup_attempt,
            include_postdeploy_qa=args.include_postdeploy_qa,
        )
    except TimingError as exc:
        result = {"schema": 1, "status": "incomplete", "failure_codes": [exc.code]}
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result.get("status") == "complete" else 2


if __name__ == "__main__":
    raise SystemExit(main())
