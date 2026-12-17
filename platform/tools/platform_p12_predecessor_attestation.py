#!/usr/bin/env python3
"""Validate the single recovered P12 release as a baseline predecessor.

P12's production workflow remains failed. This module binds its exact failed
attempt and retained artifacts to the separately successful signed sidecar
retirement action and a fresh C19 host identity. It never rewrites deployment
status or creates an actual-deployment receipt.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import tarfile
import zipfile
from datetime import datetime
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tools.platform_p12_sidecar_disposition import FIELDS as DISPOSITION_FIELDS
from tools.platform_p12_sidecar_disposition import P12 as P12_DISPOSITION
from tools.platform_p9_predecessor_attestation import (
    P9_CURRENT_KEYS,
    classify_predecessor_identity as classify_prior_predecessor,
)
from tools.platform_workflow_provenance import (
    validate_failed_report_deployment,
    validate_workflow_run,
)

P12_SOURCE_SHA = "58834e2eb0c37330e61b5fdab78aac9f7a1d539e"
P12_RUN_ID = "49951423152"
P12_RUN_ATTEMPT = "1"
P12_RELEASE_SLUG = "gha-49951423152-1-58834e2eb0c3"
P12_RELEASE_JSON_SHA256 = "dea71e5337048aa355dbd13fe3de0cd4e21b21ed03dd31a6bea23a9f94f459dc"
P12_RELEASE_DIR_DEV = 2049
P12_RELEASE_DIR_INO = 2047264
P12_ARCHIVE_SHA256 = "23bb7dba1fe2d6d6dce5c39798e92dbe1d45e121423ed15f022596ac0151562f"
P12_CANDIDATE_RECEIPT_SHA256 = "21c9815f3326fc1ae7dac0f11a71c17f752ca525eb524eb8621f23edf8cb7440"
P12_BASELINE_SOURCE_SHA = "7e8168244bda2cbe713f047c9b6273a0f47d8a8c"
P12_BASELINE_RELEASE_SLUG = "gha-49858464650-1-7e8168244bda"
P12_BASELINE_RECEIPT_SHA256 = "02559a8d74ebebf8097e8e7e42d6bea85f7f731dc3ef81ff9979b7bf321bc151"
P12_COMPATIBILITY_RECEIPT_SHA256 = "27645ef4c96705cd6feb688e7720d1e0caef972c6f6548cceaa395b135191984"
P12_DEPLOY_WORKFLOW_ID = 339062690
P12_FAILED_DEPLOY_JOB_ID = 153969642864
P12_FAILED_DEPLOY_JOB_NAME = "Deploy production"
P12_FAILED_DEPLOY_STEP = "Run production preflight or deployment"
P12_DISPOSITION_ACTION = "retire_committed_systemd_sidecar"
P12_DISPOSITION_WORKFLOW_PATH = ".github/workflows/platform-production-release-recover.yml"
P12_DISPOSITION_WORKFLOW_NAME = "Platform production release recovery"
P12_DISPOSITION_JOB_NAME = "Recover pending release transaction"
P12_DISPOSITION_ACTION_STEP = "Recover the pending release and restore runtime"
P12_DISPOSITION_PROVENANCE_STEP = "Validate exact security and recovery provenance before SSH"
P12_DISPOSITION_RECEIPT_STEP = "Upload P12 sidecar disposition receipt"
P12_EVIDENCE_STEP = "Upload exact P12 baseline evidence before host action"
P12_HOST_EVIDENCE_SCOPE = "c19-opened-gate-nginx-systemd-loopback-public-health"

P12_ARTIFACTS: dict[str, dict[str, Any]] = {
    "platform-release-artifact-49951423152-1": {
        "id": 17070540502,
        "digest": "sha256:fa6bfc3b5fb18993c4db6d0e9dce06bb3b1e0842d82395012858dddd1dc515bc",
        "size": 74287132,
    },
    "platform-candidate-acceptance-49951423152-1": {
        "id": 17070800983,
        "digest": "sha256:d75abd715e22e3a0e7950d49725c86fff61ab274e6b51e6f0e0d6e34ba5c994f",
        "size": 1023,
    },
    "platform-baseline-candidate-acceptance-49951423152-1": {
        "id": 17069608159,
        "digest": "sha256:3f0a698a0ee15cb086f3752a1eba27ec473fcc68cc2d1329125396b42d0e8ba3",
        "size": 1847,
    },
}

P12_DEPLOY_JOBS: dict[int, tuple[str, str]] = {
    153964024179: ("Validate deployment dispatch", "success"),
    153964159578: ("Build deterministic host-tools bundle in CI", "success"),
    153964159716: ("Validate exact classifier artifact before build", "success"),
    153964263644: ("Verify immutable production host capabilities", "success"),
    153964270329: ("Build deploy-only immutable release artifact in CI", "success"),
    153966333036: ("Authenticate active production baseline and cumulative route", "skipped"),
    153966333128: ("Production preflight", "skipped"),
    153966333592: ("Publish exact non-runtime no-op source receipt", "skipped"),
    153966333699: ("Authenticate exact report-only failed release and active baseline", "skipped"),
    153966334143: ("Validate exact security provenance", "success"),
    153966335234: ("Dispatch exact-target baseline runtime proof", "skipped"),
    153966335922: ("Validate exact-target baseline runtime proof", "skipped"),
    153966336275: ("Build immutable release artifact in CI", "skipped"),
    153966417731: ("Exact target artifact acceptance", "success"),
    153968034097: ("Exact baseline journeys and migration compatibility", "success"),
    153969608611: ("Candidate acceptance required gate", "success"),
    P12_FAILED_DEPLOY_JOB_ID: (P12_FAILED_DEPLOY_JOB_NAME, "failure"),
    153971794591: ("Dispatch automatic post-deploy live QA", "skipped"),
}

P12_CURRENT_IDENTITY_KEYS = frozenset(P9_CURRENT_KEYS)
P12_PROOF_KEYS = frozenset({
    "schema", "kind", "status", "source_sha", "release_slug", "release_json_sha256",
    "archive_sha256", "deploy_run_id", "deploy_run_attempt", "deploy_attempt_url",
    "deploy_run_conclusion", "deploy_job_id", "deploy_failed_step", "deploy_artifacts", "deployment_workflow_conclusion_attested",
    "disposition_receipt", "disposition_receipt_sha256", "recovery_binding",
    "evidence_archive_sha256", "evidence_artifacts", "current_active_identity", "target_sha",
    "workflow_conclusion_attested",
})
P12_RECOVERY_BINDING_KEYS = frozenset({
    "run_id", "run_attempt", "source_sha", "job_id",
    "disposition_artifact_id", "disposition_artifact_sha256", "disposition_artifact_name",
    "evidence_artifact_id", "evidence_artifact_sha256", "evidence_artifact_name", "receipt_sha256",
    "host_evidence_scope", "host_evidence_passes", "host_evidence_started_at", "host_evidence_completed_at",
})
MAX_PROOF_BYTES = 16_384
MAX_EVIDENCE_ARCHIVE_BYTES = 100_000_000
MAX_ARTIFACT_BYTES = 80_000_000
MAX_JSON_MEMBER_BYTES = 65_536
DECIMAL = re.compile(r"[1-9][0-9]{0,31}\Z")
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
SHA64 = re.compile(r"[0-9a-f]{64}\Z")
UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z\Z")


def _fail(message: str) -> None:
    raise ValueError(message)


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("P12 predecessor JSON has duplicate keys")
        result[key] = value
    return result


def _strict_json(raw: bytes, *, max_bytes: int, label: str) -> dict[str, Any]:
    if not raw or len(raw) > max_bytes:
        _fail(f"{label} is empty or oversized")
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        _fail(f"{label} is malformed")
    if not isinstance(value, dict):
        _fail(f"{label} has the wrong shape")
    return value


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_host_evidence_window(started_at: Any, completed_at: Any) -> tuple[str, str]:
    if (
        not isinstance(started_at, str)
        or not isinstance(completed_at, str)
        or UTC_TIMESTAMP.fullmatch(started_at) is None
        or UTC_TIMESTAMP.fullmatch(completed_at) is None
    ):
        _fail("P12 host evidence interval is malformed")
    try:
        started = datetime.fromisoformat(started_at.removesuffix("Z") + "+00:00")
        completed = datetime.fromisoformat(completed_at.removesuffix("Z") + "+00:00")
    except ValueError:
        _fail("P12 host evidence interval is malformed")
    if completed < started:
        _fail("P12 host evidence interval is reversed")
    return started_at, completed_at


def _validate_host_evidence_binding(binding: Mapping[str, Any], receipt: Mapping[str, Any]) -> None:
    _validate_host_evidence_window(
        binding.get("host_evidence_started_at"),
        binding.get("host_evidence_completed_at"),
    )
    expected_passes = 2 if receipt.get("status") == "archived" else 1
    if (
        binding.get("host_evidence_scope") != P12_HOST_EVIDENCE_SCOPE
        or type(binding.get("host_evidence_passes")) is not int
        or binding["host_evidence_passes"] != expected_passes
    ):
        _fail("P12 signed host evidence scope is invalid")


def _validate_target_ancestry(target_sha: str, first_parent_shas: Sequence[str]) -> None:
    if not isinstance(target_sha, str) or SHA40.fullmatch(target_sha) is None:
        _fail("P12 predecessor target SHA is invalid")
    if (
        not isinstance(first_parent_shas, Sequence)
        or isinstance(first_parent_shas, (str, bytes))
        or not first_parent_shas
        or len(first_parent_shas) > 8192
        or any(not isinstance(sha, str) or SHA40.fullmatch(sha) is None for sha in first_parent_shas)
        or len(set(first_parent_shas)) != len(first_parent_shas)
        or first_parent_shas[0] != target_sha
        or P12_SOURCE_SHA not in first_parent_shas
    ):
        _fail("P12 predecessor is not on the exact bounded first-parent chain")


def validate_live_identity(value: Mapping[str, Any]) -> dict[str, Any]:
    """Require the exact current P12 release and fixed manifest/inode identity."""

    if not isinstance(value, Mapping) or set(value) != P12_CURRENT_IDENTITY_KEYS:
        _fail("P12 active baseline identity schema is invalid")
    if (
        type(value.get("schema")) is not int or value["schema"] != 1
        or value.get("source_sha") != P12_SOURCE_SHA
        or value.get("release_slug") != P12_RELEASE_SLUG
        or value.get("release_json_sha256") != P12_RELEASE_JSON_SHA256
        or value.get("pending_operation") is not False
        or type(value.get("current_link_dev")) is not int or value["current_link_dev"] < 0
        or type(value.get("current_link_ino")) is not int or value["current_link_ino"] <= 0
        or value.get("release_dev") != P12_RELEASE_DIR_DEV
        or value.get("release_ino") != P12_RELEASE_DIR_INO
    ):
        _fail("active baseline is not the fixed current P12 release")
    return dict(value)


def classify_predecessor_identity(value: Mapping[str, Any]) -> str:
    """Classify exact P12 before delegating the unchanged P1/P9 rules."""

    if not isinstance(value, Mapping) or set(value) != P12_CURRENT_IDENTITY_KEYS:
        _fail("active baseline identity schema is invalid")
    slug = value.get("release_slug")
    match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})", str(slug))
    if match is None or match.group(3) != str(value.get("source_sha", ""))[:12]:
        _fail("active baseline release origin is malformed")
    p12_core = (
        value.get("source_sha") == P12_SOURCE_SHA,
        value.get("release_slug") == P12_RELEASE_SLUG,
        match.group(1) == P12_RUN_ID,
    )
    if any(p12_core):
        if not all(p12_core) or match.group(2) != P12_RUN_ATTEMPT:
            _fail("active baseline partially matches the fixed P12 predecessor")
        validate_live_identity(value)
        return "p12"
    return classify_prior_predecessor(value)


def validate_p12_deployment_marker(
    workflow: Mapping[str, Any],
    run: Mapping[str, Any],
    jobs_payload: Mapping[str, Any],
    statuses: Sequence[Mapping[str, Any]],
) -> str:
    """Validate the P12 attempt and its exact failed post-open marker step."""

    if not isinstance(workflow, Mapping) or workflow.get("id") != P12_DEPLOY_WORKFLOW_ID:
        _fail("P12 deployment workflow identity changed")
    if not isinstance(jobs_payload, Mapping):
        _fail("P12 deployment job snapshot is malformed")
    jobs = jobs_payload.get("jobs")
    if (
        not isinstance(jobs, list)
        or type(jobs_payload.get("total_count")) is not int
        or jobs_payload["total_count"] != len(jobs)
        or len(jobs) != len(P12_DEPLOY_JOBS)
    ):
        _fail("P12 exact-attempt job inventory is incomplete")
    by_id: dict[int, Mapping[str, Any]] = {}
    for row in jobs:
        if not isinstance(row, Mapping) or type(row.get("id")) is not int or row["id"] in by_id:
            _fail("P12 deployment job identity is invalid or duplicated")
        by_id[row["id"]] = row
    if set(by_id) != set(P12_DEPLOY_JOBS):
        _fail("P12 deployment job inventory changed")
    for job_id, (expected_name, expected_conclusion) in P12_DEPLOY_JOBS.items():
        job = by_id[job_id]
        if (
            job.get("name") != expected_name
            or job.get("status") != "completed"
            or job.get("conclusion") != expected_conclusion
            or job.get("run_id") != int(P12_RUN_ID)
            or ("run_attempt" in job and job.get("run_attempt") != int(P12_RUN_ATTEMPT))
            or ("head_sha" in job and job.get("head_sha") != P12_SOURCE_SHA)
        ):
            _fail("P12 deployment job result or source binding changed")
    failed_job = by_id[P12_FAILED_DEPLOY_JOB_ID]
    steps = failed_job.get("steps")
    if not isinstance(steps, list):
        _fail("P12 failed Deploy production step list is missing")
    failed_steps = [
        step for step in steps
        if isinstance(step, Mapping) and step.get("status") == "completed" and step.get("conclusion") == "failure"
    ]
    if (
        len(failed_steps) != 1
        or failed_steps[0].get("name") != P12_FAILED_DEPLOY_STEP
        or any(
            not isinstance(step, Mapping)
            or step.get("status") != "completed"
            or step.get("conclusion") not in {"success", "skipped", "failure"}
            for step in steps
        )
    ):
        _fail("P12 deployment did not fail only at its closed post-open marker step")
    return validate_failed_report_deployment(
        workflow,
        run,
        jobs,
        statuses,
        expected_run_id=int(P12_RUN_ID),
        expected_attempt=int(P12_RUN_ATTEMPT),
        expected_target_sha=P12_SOURCE_SHA,
        expected_run_url=f"https://github.com/StrayForest/old_sparky/actions/runs/{P12_RUN_ID}",
    )


def validate_p12_deployment_producer(
    workflow: Mapping[str, Any],
    run: Mapping[str, Any],
    jobs_payload: Mapping[str, Any],
    statuses: Sequence[Mapping[str, Any]],
    artifacts_payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Authenticate the exact P12 failed deploy, sole failed step and artifacts."""

    if not isinstance(jobs_payload, Mapping):
        _fail("P12 deployment job snapshot is malformed")
    attempt_url = validate_p12_deployment_marker(workflow, run, jobs_payload, statuses)
    rows = artifacts_payload.get("artifacts") if isinstance(artifacts_payload, Mapping) else None
    total = artifacts_payload.get("total_count") if isinstance(artifacts_payload, Mapping) else None
    if not isinstance(rows, list) or type(total) is not int or total != len(rows) or len(rows) > 100:
        _fail("P12 artifact listing is malformed")
    artifact_names: dict[str, Mapping[str, Any]] = {}
    artifact_ids: set[int] = set()
    for row in rows:
        if (
            not isinstance(row, Mapping)
            or not isinstance(row.get("name"), str)
            or type(row.get("id")) is not int
            or row["id"] in artifact_ids
            or row["name"] in artifact_names
        ):
            _fail("P12 artifact listing has an invalid or duplicate row")
        artifact_ids.add(row["id"])
        artifact_names[row["name"]] = row
    if f"platform-actual-deployment-{P12_RUN_ID}-{P12_RUN_ATTEMPT}" in artifact_names:
        _fail("P12 has an actual-deployment receipt artifact")
    normalized_artifacts: list[dict[str, Any]] = []
    for name in sorted(P12_ARTIFACTS):
        expected = P12_ARTIFACTS[name]
        row = artifact_names.get(name)
        linked = row.get("workflow_run") if isinstance(row, Mapping) else None
        if (
            row is None
            or row.get("id") != expected["id"]
            or row.get("digest") != expected["digest"]
            or row.get("size_in_bytes") != expected["size"]
            or type(row.get("expired")) is not bool
            or not isinstance(linked, Mapping)
            or linked.get("id") != int(P12_RUN_ID)
            or linked.get("head_sha") != P12_SOURCE_SHA
            or linked.get("head_branch") != "dev"
            or ("run_attempt" in linked and linked.get("run_attempt") != int(P12_RUN_ATTEMPT))
        ):
            _fail("P12 retained source artifact metadata changed")
        normalized_artifacts.append({
            "id": str(expected["id"]), "name": name,
            "digest": expected["digest"], "size": expected["size"],
        })
    return {
        "source_sha": P12_SOURCE_SHA,
        "run_id": P12_RUN_ID,
        "run_attempt": P12_RUN_ATTEMPT,
        "release_slug": P12_RELEASE_SLUG,
        "release_json_sha256": P12_RELEASE_JSON_SHA256,
        "attempt_url": attempt_url,
        "job_id": str(P12_FAILED_DEPLOY_JOB_ID),
        "failed_step": P12_FAILED_DEPLOY_STEP,
        "status": "failure",
        "artifacts": normalized_artifacts,
        "workflow_conclusion_attested": False,
    }


def validate_p12_disposition_receipt(
    raw: bytes,
    active_identity: Mapping[str, Any],
    *,
    expected_recovery_run_id: str,
    expected_recovery_attempt: str,
) -> dict[str, Any]:
    """Validate the closed success receipt emitted only by the signed P12 action."""

    active = validate_live_identity(active_identity)
    receipt = _strict_json(raw, max_bytes=MAX_PROOF_BYTES, label="P12 disposition receipt")
    canonical = (canonical_json(receipt) + "\n").encode("ascii")
    if raw != canonical:
        _fail("P12 disposition receipt encoding is not canonical")
    if set(receipt) != set(DISPOSITION_FIELDS):
        _fail("P12 disposition receipt schema is not closed")
    if (
        type(receipt.get("schema")) is not int or receipt["schema"] != 1
        or receipt.get("kind") != "platform-p12-sidecar-disposition"
        or receipt.get("status") not in {"archived", "already_archived"}
        or type(receipt.get("write_performed")) is not bool
        or (receipt["status"], receipt["write_performed"]) not in {("archived", True), ("already_archived", False)}
        or receipt.get("reason") != "committed_p12_resume"
        or receipt.get("action") != P12_DISPOSITION_ACTION
        or receipt.get("confirmation") != "RETIRE-P12-COMMITTED-SYSTEMD-SIDECAR"
        or receipt.get("workflow_conclusion_attested") != "false"
        or receipt.get("recovery_run_id") != expected_recovery_run_id
        or receipt.get("recovery_run_attempt") != expected_recovery_attempt
    ):
        _fail("P12 disposition receipt identity or outcome changed")
    for key, expected in P12_DISPOSITION.items():
        receipt_key = "deploy_run_id" if key == "deploy_run_id" else "deploy_run_attempt" if key == "deploy_run_attempt" else key
        if receipt.get(receipt_key) != expected:
            _fail("P12 disposition receipt incident tuple changed")
    if (
        receipt.get("source_sha") != active["source_sha"]
        or receipt.get("release_slug") != active["release_slug"]
        or not SHA40.fullmatch(str(receipt.get("recovery_source_sha", "")))
        or not SHA64.fullmatch(str(receipt.get("disposition_sha256", "")))
        or not SHA64.fullmatch(str(receipt.get("baseline_evidence_artifact_sha256", "")))
        or not DECIMAL.fullmatch(str(receipt.get("baseline_evidence_artifact_id", "")))
        or receipt.get("baseline_evidence_artifact_name") != (
            f"platform-p12-baseline-evidence-{expected_recovery_run_id}-{expected_recovery_attempt}"
        )
    ):
        _fail("P12 disposition receipt does not bind current release and evidence")
    for key in (
        "recovery_run_id", "recovery_run_attempt", "security_run_id", "security_run_attempt", "recovery_build_run_id",
        "recovery_build_run_attempt", "recovery_build_job_id", "publisher_run_id",
        "publisher_run_attempt", "publisher_job_id", "publisher_bundle_artifact_id",
    ):
        if not isinstance(receipt.get(key), str) or DECIMAL.fullmatch(receipt[key]) is None:
            _fail("P12 disposition recovery provenance is malformed")
    for key in ("publisher_bundle_artifact_sha256", "bundle_artifact_sha256"):
        if not isinstance(receipt.get(key), str) or SHA64.fullmatch(receipt[key]) is None:
            _fail("P12 disposition bundle digest is malformed")
    expected_bundle_name = (
        f"platform-recovery-bootstrap-{receipt['recovery_source_sha']}-{receipt['security_run_id']}-"
        f"{receipt['security_run_attempt']}-{receipt['recovery_build_run_id']}-"
        f"{receipt['recovery_build_run_attempt']}.zip"
    )
    if receipt.get("bundle_name") != expected_bundle_name:
        _fail("P12 disposition recovery bundle name is invalid")
    return receipt


def _read_zip_members(raw: bytes, expected_names: set[str], *, member_limit: int) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw), allowZip64=False) as archive:
            infos = archive.infolist()
            names = [item.filename for item in infos]
            if len(names) != len(expected_names) or set(names) != expected_names or len(set(names)) != len(names):
                _fail("P12 evidence ZIP member set is not closed")
            members: dict[str, bytes] = {}
            for item in infos:
                kind = (item.external_attr >> 16) & 0o170000
                if item.is_dir() or kind not in (0, stat.S_IFREG) or item.flag_bits & 0x1 or item.file_size > member_limit:
                    _fail("P12 evidence ZIP contains an unsafe member")
                members[item.filename] = archive.read(item)
            return members
    except (OSError, zipfile.BadZipFile, RuntimeError):
        _fail("P12 evidence ZIP is malformed")


def validate_p12_evidence_archive(path: Path) -> dict[str, bytes]:
    """Verify the long-lived copy and return its exact three original API ZIPs."""

    path = Path(path)
    try:
        metadata = path.lstat()
    except OSError:
        _fail("P12 baseline evidence artifact metadata is unsafe")
    if not stat.S_ISREG(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode) or metadata.st_nlink != 1 or not 1 <= metadata.st_size <= MAX_EVIDENCE_ARCHIVE_BYTES:
        _fail("P12 baseline evidence artifact metadata is unsafe")
    raw = path.read_bytes()
    names = {f"{name}.zip" for name in P12_ARTIFACTS}
    members = _read_zip_members(raw, names, member_limit=MAX_ARTIFACT_BYTES)
    for name, expected in P12_ARTIFACTS.items():
        member = members[f"{name}.zip"]
        if len(member) != expected["size"] or _sha256(member) != expected["digest"].removeprefix("sha256:"):
            _fail("P12 copied source artifact differs from its fixed API digest")
    release_name = f"platform-release-artifact-{P12_RUN_ID}-{P12_RUN_ATTEMPT}.zip"
    release_members = _read_zip_members(
        members[release_name],
        {f"{P12_RELEASE_SLUG}.tar.gz", f"{P12_RELEASE_SLUG}.tar.gz.sha256", "RELEASE.provenance.json"},
        member_limit=MAX_ARTIFACT_BYTES,
    )
    archive_name = f"{P12_RELEASE_SLUG}.tar.gz"
    archive_raw = release_members[archive_name]
    archive_digest = _sha256(archive_raw)
    if archive_digest != P12_ARCHIVE_SHA256 or release_members[f"{archive_name}.sha256"] != f"{archive_digest}  {archive_name}\n".encode("ascii"):
        _fail("P12 release archive checksum is invalid")
    provenance = _strict_json(release_members["RELEASE.provenance.json"], max_bytes=MAX_JSON_MEMBER_BYTES, label="P12 archive provenance")
    if provenance != {
        "schema": 1,
        "artifact_file": archive_name,
        "artifact_sha256": P12_ARCHIVE_SHA256,
        "source_git_commit": P12_SOURCE_SHA,
    }:
        _fail("P12 release archive provenance does not match the fixed source")
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_raw), mode="r:gz") as archive:
            member = archive.getmember(f"{P12_RELEASE_SLUG}/RELEASE.json")
            if not member.isfile() or member.size > MAX_JSON_MEMBER_BYTES:
                _fail("P12 release manifest member is unsafe")
            stream = archive.extractfile(member)
            manifest_raw = stream.read(MAX_JSON_MEMBER_BYTES + 1) if stream is not None else b""
    except (OSError, tarfile.TarError, KeyError):
        _fail("P12 release archive manifest is unavailable")
    manifest = _strict_json(manifest_raw, max_bytes=MAX_JSON_MEMBER_BYTES, label="P12 release manifest")
    if (
        _sha256(manifest_raw) != P12_RELEASE_JSON_SHA256
        or manifest.get("source_git_commit") != P12_SOURCE_SHA
        or manifest.get("release_slug") != P12_RELEASE_SLUG
    ):
        _fail("P12 release manifest does not match the fixed live identity")
    candidate_name = f"platform-candidate-acceptance-{P12_RUN_ID}-{P12_RUN_ATTEMPT}.zip"
    baseline_name = f"platform-baseline-candidate-acceptance-{P12_RUN_ID}-{P12_RUN_ATTEMPT}.zip"
    candidate_receipts = _read_zip_members(members[candidate_name], {"gate-receipt.json"}, member_limit=MAX_JSON_MEMBER_BYTES)
    baseline_receipts = _read_zip_members(
        members[baseline_name], {"gate-receipt.json", "compatibility-receipt.json"}, member_limit=MAX_JSON_MEMBER_BYTES
    )
    if (
        _sha256(candidate_receipts["gate-receipt.json"]) != P12_CANDIDATE_RECEIPT_SHA256
        or _sha256(baseline_receipts["gate-receipt.json"]) != P12_BASELINE_RECEIPT_SHA256
        or _sha256(baseline_receipts["compatibility-receipt.json"]) != P12_COMPATIBILITY_RECEIPT_SHA256
    ):
        _fail("P12 candidate or baseline receipt member digest changed")
    return members


def validate_p12_disposition_archive(
    raw: bytes,
    active_identity: Mapping[str, Any],
    *,
    expected_recovery_run_id: str,
    expected_recovery_attempt: str,
) -> dict[str, Any]:
    """Extract and validate the one closed disposition receipt member."""

    members = _read_zip_members(
        raw,
        {"public-open-receipt.json"},
        member_limit=MAX_PROOF_BYTES,
    )
    return validate_p12_disposition_receipt(
        members["public-open-receipt.json"],
        active_identity,
        expected_recovery_run_id=expected_recovery_run_id,
        expected_recovery_attempt=expected_recovery_attempt,
    )


def validate_recovery_attempt(
    receipt: Mapping[str, Any],
    recovery_workflow: Mapping[str, Any],
    recovery_run: Mapping[str, Any],
    jobs_payload: Mapping[str, Any],
    artifact_payload: Mapping[str, Any],
    disposition_artifact_metadata: Mapping[str, Any],
    disposition_artifact_zip: bytes,
    evidence_artifact_metadata: Mapping[str, Any],
    evidence_artifact_zip: bytes,
) -> dict[str, Any]:
    """Bind the receipt to one completed successful signed recovery attempt."""

    run_id = receipt.get("recovery_run_id")
    attempt = receipt.get("recovery_run_attempt")
    source_sha = receipt.get("recovery_source_sha")
    validate_workflow_run(
        recovery_workflow,
        recovery_run,
        expected_run_id=int(run_id),
        expected_attempt=int(attempt),
        expected_target_sha=str(source_sha),
        expected_event="workflow_dispatch",
        expected_branch="dev",
        expected_path=P12_DISPOSITION_WORKFLOW_PATH,
        expected_name=P12_DISPOSITION_WORKFLOW_NAME,
    )
    rows = jobs_payload.get("jobs") if isinstance(jobs_payload, Mapping) else None
    if not isinstance(rows, list) or type(jobs_payload.get("total_count")) is not int or jobs_payload["total_count"] != len(rows) or len(rows) != 1:
        _fail("P12 sidecar recovery job inventory is incomplete")
    job = rows[0]
    if (
        not isinstance(job, Mapping)
        or type(job.get("id")) is not int
        or job.get("name") != P12_DISPOSITION_JOB_NAME
        or job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or job.get("run_id") != int(run_id)
        or ("run_attempt" in job and job.get("run_attempt") != int(attempt))
        or job.get("head_sha") not in {None, source_sha}
    ):
        _fail("P12 signed recovery job is not the exact successful attempt")
    steps = job.get("steps")
    if not isinstance(steps, list):
        _fail("P12 signed recovery step inventory is malformed")
    matched_steps: dict[str, Mapping[str, Any]] = {}
    for expected_name in (
        P12_DISPOSITION_PROVENANCE_STEP,
        P12_EVIDENCE_STEP,
        P12_DISPOSITION_ACTION_STEP,
        P12_DISPOSITION_RECEIPT_STEP,
    ):
        matches = [step for step in steps if isinstance(step, Mapping) and step.get("name") == expected_name]
        if len(matches) != 1 or matches[0].get("status") != "completed" or matches[0].get("conclusion") != "success":
            _fail("P12 signed recovery step is missing or unsuccessful")
        matched_steps[expected_name] = matches[0]
    action_step = matched_steps[P12_DISPOSITION_ACTION_STEP]
    host_evidence_started_at, host_evidence_completed_at = _validate_host_evidence_window(
        action_step.get("started_at"), action_step.get("completed_at"),
    )
    artifact_rows = artifact_payload.get("artifacts") if isinstance(artifact_payload, Mapping) else None
    total = artifact_payload.get("total_count") if isinstance(artifact_payload, Mapping) else None
    if not isinstance(artifact_rows, list) or type(total) is not int or total != len(artifact_rows) or len(artifact_rows) > 100:
        _fail("P12 recovery artifact inventory is incomplete")
    by_name: dict[str, Mapping[str, Any]] = {}
    by_id: dict[int, Mapping[str, Any]] = {}
    for row in artifact_rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("name"), str) or type(row.get("id")) is not int or row["name"] in by_name or row["id"] in by_id:
            _fail("P12 recovery artifact inventory is invalid")
        by_name[row["name"]] = row
        by_id[row["id"]] = row
    disposition_name = f"platform-p12-sidecar-disposition-{run_id}-{attempt}"
    evidence_name = f"platform-p12-baseline-evidence-{run_id}-{attempt}"
    if set(by_name) != {disposition_name, evidence_name}:
        _fail("P12 recovery artifact inventory contains an unexpected artifact")
    if (
        receipt.get("baseline_evidence_artifact_name") != evidence_name
        or receipt.get("baseline_evidence_artifact_id") != str(evidence_artifact_metadata.get("id"))
        or receipt.get("baseline_evidence_artifact_sha256") != str(evidence_artifact_metadata.get("digest", "")).removeprefix("sha256:")
    ):
        _fail("P12 baseline evidence artifact metadata differs from the receipt")
    evidence_digest = str(evidence_artifact_metadata.get("digest", ""))
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", evidence_digest)
        or _sha256(evidence_artifact_zip) != evidence_digest.removeprefix("sha256:")
        or len(evidence_artifact_zip) != evidence_artifact_metadata.get("size_in_bytes")
        or evidence_digest.removeprefix("sha256:") != receipt.get("baseline_evidence_artifact_sha256")
    ):
        _fail("P12 baseline evidence ZIP does not match its API metadata and receipt")
    evidence_row = by_name.get(evidence_name)
    if (
        evidence_row is None
        or evidence_row.get("id") != evidence_artifact_metadata.get("id")
        or evidence_row.get("digest") != evidence_artifact_metadata.get("digest")
        or evidence_row.get("size_in_bytes") != evidence_artifact_metadata.get("size_in_bytes")
        or evidence_row.get("expired") is not False
    ):
        _fail("P12 baseline evidence artifact is absent or changed")
    disposition_row = by_name.get(disposition_name)
    if (
        disposition_row is None
        or disposition_row.get("id") != disposition_artifact_metadata.get("id")
        or disposition_row.get("digest") != disposition_artifact_metadata.get("digest")
        or disposition_row.get("size_in_bytes") != disposition_artifact_metadata.get("size_in_bytes")
        or disposition_row.get("expired") is not False
    ):
        _fail("P12 disposition artifact is absent or changed")
    for row in (evidence_row, disposition_row):
        linked = row.get("workflow_run")
        if (
            not isinstance(linked, Mapping)
            or linked.get("id") != int(run_id)
            or linked.get("head_sha") != source_sha
            or linked.get("head_branch") != "dev"
            or ("run_attempt" in linked and linked.get("run_attempt") != int(attempt))
        ):
            _fail("P12 recovery artifact producer binding changed")
    disposition_zip_digest = str(disposition_artifact_metadata.get("digest", ""))
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", disposition_zip_digest)
        or _sha256(disposition_artifact_zip) != disposition_zip_digest.removeprefix("sha256:")
        or len(disposition_artifact_zip) != disposition_artifact_metadata.get("size_in_bytes")
    ):
        _fail("P12 disposition artifact ZIP does not match its API metadata")
    disposition_members = _read_zip_members(disposition_artifact_zip, {"public-open-receipt.json"}, member_limit=MAX_PROOF_BYTES)
    if _sha256(disposition_members["public-open-receipt.json"]) != _sha256(canonical_json(dict(receipt)).encode("ascii") + b"\n"):
        _fail("P12 disposition artifact receipt differs from the validated receipt")
    recovery_binding = {
        "run_id": str(run_id), "run_attempt": str(attempt), "source_sha": source_sha,
        "job_id": str(job["id"]), "disposition_artifact_id": str(disposition_artifact_metadata["id"]),
        "disposition_artifact_sha256": disposition_zip_digest.removeprefix("sha256:"),
        "disposition_artifact_name": disposition_name,
        "evidence_artifact_id": str(evidence_artifact_metadata["id"]),
        "evidence_artifact_sha256": receipt["baseline_evidence_artifact_sha256"],
        "evidence_artifact_name": evidence_name,
        "receipt_sha256": _sha256(canonical_json(dict(receipt)).encode("ascii") + b"\n"),
        "host_evidence_scope": P12_HOST_EVIDENCE_SCOPE,
        "host_evidence_passes": 2 if receipt["status"] == "archived" else 1,
        "host_evidence_started_at": host_evidence_started_at,
        "host_evidence_completed_at": host_evidence_completed_at,
    }
    _validate_host_evidence_binding(recovery_binding, receipt)
    return recovery_binding


def build_predecessor_proof(
    active_identity: Mapping[str, Any],
    disposition_receipt: Mapping[str, Any],
    evidence_archive_sha256: str,
    *,
    current_dev_sha: str,
    first_parent_shas: Sequence[str],
    deployment_producer: Mapping[str, Any],
    recovery_binding: Mapping[str, Any],
) -> dict[str, Any]:
    """Build the exact P12-only proof after all producer/artifact checks pass."""

    active = validate_live_identity(active_identity)
    if current_dev_sha != first_parent_shas[0]:
        _fail("P12 predecessor target is not the current dev head")
    _validate_target_ancestry(current_dev_sha, first_parent_shas)
    if disposition_receipt.get("recovery_source_sha") not in first_parent_shas:
        _fail("P12 retirement source is not on the current dev first-parent chain")
    if deployment_producer.get("status") != "failure" or deployment_producer.get("source_sha") != P12_SOURCE_SHA or deployment_producer.get("run_id") != P12_RUN_ID:
        _fail("P12 producer validation result is not the exact failed deployment")
    if recovery_binding.get("source_sha") != disposition_receipt.get("recovery_source_sha") or recovery_binding.get("run_id") != disposition_receipt.get("recovery_run_id"):
        _fail("P12 recovery proof binding differs from the disposition receipt")
    if (
        recovery_binding.get("run_attempt") != disposition_receipt.get("recovery_run_attempt")
        or recovery_binding.get("receipt_sha256") != _sha256((canonical_json(dict(disposition_receipt)) + "\n").encode("ascii"))
        or recovery_binding.get("evidence_artifact_id") != disposition_receipt.get("baseline_evidence_artifact_id")
        or recovery_binding.get("evidence_artifact_sha256") != disposition_receipt.get("baseline_evidence_artifact_sha256")
        or recovery_binding.get("evidence_artifact_name") != disposition_receipt.get("baseline_evidence_artifact_name")
    ):
        _fail("P12 recovery evidence binding differs from the disposition receipt")
    _validate_host_evidence_binding(recovery_binding, disposition_receipt)
    if not SHA64.fullmatch(evidence_archive_sha256):
        _fail("P12 retained evidence archive digest is invalid")
    if evidence_archive_sha256 != disposition_receipt.get("baseline_evidence_artifact_sha256"):
        _fail("P12 retained evidence archive digest differs from its upload receipt")
    receipt_raw = (canonical_json(dict(disposition_receipt)) + "\n").encode("ascii")
    proof: dict[str, Any] = {
        "schema": 1,
        "kind": "fixed-p12-recovered-baseline-predecessor",
        "status": "committed_p12_resume",
        "source_sha": P12_SOURCE_SHA,
        "release_slug": P12_RELEASE_SLUG,
        "release_json_sha256": P12_RELEASE_JSON_SHA256,
        "archive_sha256": P12_ARCHIVE_SHA256,
        "deploy_run_id": P12_RUN_ID,
        "deploy_run_attempt": P12_RUN_ATTEMPT,
        "deploy_run_conclusion": "failure",
        "deploy_attempt_url": deployment_producer["attempt_url"],
        "deploy_job_id": str(P12_FAILED_DEPLOY_JOB_ID),
        "deploy_failed_step": P12_FAILED_DEPLOY_STEP,
        "deploy_artifacts": deployment_producer["artifacts"],
        "deployment_workflow_conclusion_attested": False,
        "disposition_receipt": dict(disposition_receipt),
        "disposition_receipt_sha256": _sha256(receipt_raw),
        "recovery_binding": dict(recovery_binding),
        "evidence_archive_sha256": evidence_archive_sha256,
        "evidence_artifacts": [
            {"id": str(P12_ARTIFACTS[name]["id"]), "name": name,
             "digest": P12_ARTIFACTS[name]["digest"], "size": P12_ARTIFACTS[name]["size"]}
            for name in sorted(P12_ARTIFACTS)
        ],
        "current_active_identity": active,
        "target_sha": current_dev_sha,
        "workflow_conclusion_attested": False,
    }
    return proof


def validate_predecessor_proof(
    raw: str,
    active_identity: Mapping[str, Any],
    *,
    target_sha: str,
    first_parent_shas: Sequence[str],
    expected_recovery_binding: Mapping[str, Any],
) -> dict[str, Any]:
    """Revalidate a canonical proof in each downstream baseline consumer."""

    if not isinstance(raw, str) or not raw or len(raw.encode("utf-8")) > MAX_PROOF_BYTES:
        _fail("P12 predecessor proof is missing or oversized")
    try:
        proof = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        _fail("P12 predecessor proof is malformed")
    active = validate_live_identity(active_identity)
    _validate_target_ancestry(target_sha, first_parent_shas)
    if (
        not isinstance(proof, dict)
        or set(proof) != P12_PROOF_KEYS
        or type(proof.get("schema")) is not int or proof["schema"] != 1
        or proof.get("kind") != "fixed-p12-recovered-baseline-predecessor"
        or proof.get("status") != "committed_p12_resume"
        or proof.get("source_sha") != P12_SOURCE_SHA
        or proof.get("release_slug") != P12_RELEASE_SLUG
        or proof.get("release_json_sha256") != P12_RELEASE_JSON_SHA256
        or proof.get("archive_sha256") != P12_ARCHIVE_SHA256
        or proof.get("deploy_run_id") != P12_RUN_ID
        or proof.get("deploy_run_attempt") != P12_RUN_ATTEMPT
        or proof.get("deploy_run_conclusion") != "failure"
        or proof.get("deploy_job_id") != str(P12_FAILED_DEPLOY_JOB_ID)
        or proof.get("deploy_failed_step") != P12_FAILED_DEPLOY_STEP
        or proof.get("deployment_workflow_conclusion_attested") is not False
        or proof.get("workflow_conclusion_attested") is not False
        or proof.get("current_active_identity") != active
        or proof.get("target_sha") != target_sha
        or not SHA64.fullmatch(str(proof.get("evidence_archive_sha256", "")))
    ):
        _fail("P12 predecessor proof does not match the exact recovered active release")
    receipt = proof.get("disposition_receipt")
    if not isinstance(receipt, Mapping) or proof.get("evidence_archive_sha256") != receipt.get("baseline_evidence_artifact_sha256"):
        _fail("P12 predecessor proof disposition is malformed")
    receipt_raw = (canonical_json(dict(receipt)) + "\n").encode("ascii")
    if _sha256(receipt_raw) != proof.get("disposition_receipt_sha256"):
        _fail("P12 predecessor proof disposition digest is invalid")
    validate_p12_disposition_receipt(
        receipt_raw,
        active,
        expected_recovery_run_id=str(receipt.get("recovery_run_id", "")),
        expected_recovery_attempt=str(receipt.get("recovery_run_attempt", "")),
    )
    if receipt.get("recovery_source_sha") not in first_parent_shas:
        _fail("P12 retirement source is not on the current dev first-parent chain")
    producer = proof.get("deploy_artifacts")
    if producer != [
        {"id": str(P12_ARTIFACTS[name]["id"]), "name": name,
         "digest": P12_ARTIFACTS[name]["digest"], "size": P12_ARTIFACTS[name]["size"]}
        for name in sorted(P12_ARTIFACTS)
    ]:
        _fail("P12 predecessor artifact bindings changed")
    if proof.get("evidence_artifacts") != producer:
        _fail("P12 predecessor retained evidence binding changed")
    recovery_binding = proof.get("recovery_binding")
    if (
        not isinstance(recovery_binding, Mapping)
        or not isinstance(expected_recovery_binding, Mapping)
        or dict(recovery_binding) != dict(expected_recovery_binding)
        or set(recovery_binding) != P12_RECOVERY_BINDING_KEYS
        or not DECIMAL.fullmatch(str(recovery_binding.get("run_id", "")))
        or not DECIMAL.fullmatch(str(recovery_binding.get("run_attempt", "")))
        or not SHA40.fullmatch(str(recovery_binding.get("source_sha", "")))
        or not DECIMAL.fullmatch(str(recovery_binding.get("job_id", "")))
        or not DECIMAL.fullmatch(str(recovery_binding.get("disposition_artifact_id", "")))
        or not SHA64.fullmatch(str(recovery_binding.get("disposition_artifact_sha256", "")))
        or recovery_binding.get("disposition_artifact_name") != (
            f"platform-p12-sidecar-disposition-{receipt.get('recovery_run_id')}-"
            f"{receipt.get('recovery_run_attempt')}"
        )
        or not DECIMAL.fullmatch(str(recovery_binding.get("evidence_artifact_id", "")))
        or not SHA64.fullmatch(str(recovery_binding.get("evidence_artifact_sha256", "")))
        or recovery_binding.get("evidence_artifact_name") != receipt.get("baseline_evidence_artifact_name")
        or not SHA64.fullmatch(str(recovery_binding.get("receipt_sha256", "")))
        or recovery_binding.get("receipt_sha256") != proof.get("disposition_receipt_sha256")
        or recovery_binding.get("run_id") != receipt.get("recovery_run_id")
        or recovery_binding.get("run_attempt") != receipt.get("recovery_run_attempt")
        or recovery_binding.get("source_sha") != receipt.get("recovery_source_sha")
        or recovery_binding.get("evidence_artifact_id") != receipt.get("baseline_evidence_artifact_id")
        or recovery_binding.get("evidence_artifact_sha256") != receipt.get("baseline_evidence_artifact_sha256")
        or recovery_binding.get("evidence_artifact_name") != receipt.get("baseline_evidence_artifact_name")
        or proof.get("evidence_archive_sha256") != receipt.get("baseline_evidence_artifact_sha256")
    ):
        _fail("P12 recovery binding does not contain the exact disposition receipt")
    _validate_host_evidence_binding(recovery_binding, receipt)
    if raw != canonical_json(proof):
        _fail("P12 predecessor proof encoding is not canonical")
    return proof
