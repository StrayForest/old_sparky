"""Validate the one retained P9 release that may serve as a baseline predecessor.

P9's deployment workflow remains failed.  This module carries only the exact
read-only C17 attestation and immutable GitHub producer facts needed to prove
that its already-opened release is the current baseline.  It never creates a
deployment-success receipt or changes the historical workflow conclusion.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
import zipfile
from pathlib import Path
from typing import Any, Mapping

P9_SOURCE_SHA = "7e8168244bda2cbe713f047c9b6273a0f47d8a8c"
P9_RUN_ID = "49858464650"
P9_RUN_ATTEMPT = "1"
P9_RELEASE_SLUG = "gha-49858464650-1-7e8168244bda"
P9_RELEASE_JSON_SHA256 = "47af161118de5fde9dbeba9f3b65ad58f1034edbc589d02bca638980c580336d"
P9_ARCHIVE_SHA256 = "45cd36784be80cce8271b12c5cb8dd97156a54d1ceef45171cacae7a38aa5865"
P9_CANDIDATE_RECEIPT_SHA256 = "cbc5b3e7e9d2ee19cd34cd99b5ed25970d7b06e11d0d092f48f04d678aab1ad6"
P9_CANDIDATE_UNIT_CONFIG_SHA256 = "12b26e2e175e5e6b61dd6c7bca8ff9b242415d3fd9bbd03c92317a5f16c78b80"
P9_BASELINE_SOURCE_SHA = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
P9_BASELINE_RELEASE_SLUG = "gha-49409072065-1-1b3b150bd0b6"
P9_BASELINE_RELEASE_JSON_SHA256 = "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c"
P9_BASELINE_ARCHIVE_SHA256 = "9d6a544832c716ab78d6dd9b9f11fd8abff6eec68cb207f14904608674cd859a"
P9_BASELINE_OUTER_ARTIFACT_ID = "16818251297"
P9_BASELINE_OUTER_ARTIFACT_DIGEST = "sha256:ecbe8c39a84ead0b97473e00aac4d8c9e33959ca236792be985f58a603476276"
P9_BASELINE_RECEIPT_SHA256 = "4c7aa4a2590354d442101a57911ae0cc6328566072402131b70a09001db566c0"
P9_COMPATIBILITY_RECEIPT_SHA256 = "b4804f1780673bdadf82f049cacc9eb36e5109588e97f8677be8cf4898967b2e"
P9_OPENED_RECEIPT_SHA256 = "045182709b6b76f71d83a5c87705ef9a3551f9b762f5a0e1c231d002e803e2c1"
P9_HOST_PROOF_SHA256 = "4167ad2aa252a46412e31c0a64c1b6ec37a7a9045ba36c37e90bc8dea35ee8de"

# P9 was produced with the historical C17 generation.  P12 verifies these
# immutable producer facts in GitHub and independently reads today's active
# tuple using its authenticated C19 host-tools generation.
C17_HOST_TOOLS_SHA = "d1131864d97a95de4e05e39c4329feabeb0d2d0e"
C17_HOST_TOOLS_BUNDLE_ARTIFACT_ID = "17025984752"
C17_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST = "sha256:fe3e6ec76e78750c70ac2bce078e916526e7651fa8a54cb651089c6b482f1b05"
C17_HOST_TOOLS_MANIFEST_SHA256 = "7abe719fa68a34dd500c4ecb93e8998421c2d5180c21fdbd9fc40340ef12300f"
C17_HOST_TOOLS_CAPABILITIES_SHA256 = "89686d9e8f2620ab52ebe0a9e630f41e688b3a67806f3b1cfe1f8fede2169295"
C17_HOST_TOOLS_HANDOFF_ARTIFACT_ID = "17029655204"
C17_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST = "sha256:43c3e7aa2e6f38199e29951da4b7bd1a3983366aa7b6cdb66a05afebef0f5fda"

P9_ARTIFACTS: dict[str, dict[str, Any]] = {
    "platform-production-deploy-input-49858464650-1": {
        "id": 17028182894,
        "digest": "sha256:f67eb7b3a6ac02157fb768d4880b5ad190642ce68f18c26226c65fac8ba77bbb",
        "size": 420,
    },
    "platform-host-tools-bundle-49858464650-1": {
        "id": 17025984752,
        "digest": C17_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "size": 507079,
    },
    "platform-host-tools-handoff-49858464650-1": {
        "id": 17029655204,
        "digest": C17_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "size": 745,
    },
    "platform-release-artifact-49858464650-1": {
        "id": 17028336865,
        "digest": "sha256:c1740cbd789e76065d894454d6e10f73e29aff50acd4887567ef88d8bfcd37aa",
        "size": 74280259,
    },
    "platform-baseline-candidate-acceptance-49858464650-1": {
        "id": 17028747946,
        "digest": "sha256:d1bbf4ac2d4fe9bc93a1f3f6ff9a643b2679a1c033b2d66e21072e1a446753d5",
        "size": 1851,
    },
    "platform-candidate-acceptance-49858464650-1": {
        "id": 17030025837,
        "digest": "sha256:679f8df1e5867bcc216042a216aa540ce2b38c88291787ba653465883c280f77",
        "size": 1023,
    },
    "platform-candidate-acceptance-inputs-49858464650-1": {
        "id": 17030030827,
        "digest": "sha256:4e3a2730d09b81ed23e86ddd55882e8c974387b1da716fb62f4f6bf0e8cbb520",
        "size": 148491053,
    },
}

P9_SUCCESSFUL_JOBS = {
    153636619614: "Build deterministic host-tools bundle in CI",
    153636619628: "Validate exact classifier artifact before build",
    153636790528: "Build deploy-only immutable release artifact in CI",
    153636832959: "Verify immutable production host capabilities",
    153639511183: "Validate exact security provenance",
    153639729098: "Exact target artifact acceptance",
    153642786831: "Exact baseline journeys and migration compatibility",
    153646205587: "Candidate acceptance required gate",
}
P9_FAILED_DEPLOY_JOB_ID = 153646334832
P9_FAILED_DEPLOY_JOB_NAME = "Deploy production"
P9_FAILED_DEPLOY_STEP = "Run production preflight or deployment"

P9_CURRENT_KEYS = {
    "schema", "source_sha", "release_slug", "release_json_sha256",
    "current_link_dev", "current_link_ino", "release_dev", "release_ino",
    "pending_operation",
}
P1_SOURCE_SHA = "1b3b150bd0b6ff2f68b5a78e05b15715ed9ab91c"
P1_RUN_ID = "49409072065"
P1_RUN_ATTEMPT = "1"
P1_RELEASE_SLUG = "gha-49409072065-1-1b3b150bd0b6"
P1_RELEASE_JSON_SHA256 = "97939583340f031fcc605df8a52da46d628880967f703bfd9546040ec0d7012c"


def _fail(message: str) -> None:
    raise ValueError(message)


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail("duplicate JSON key")
        result[key] = value
    return result


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))


def validate_live_identity(value: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the current C19 `host-release-baseline` closed response."""

    if not isinstance(value, Mapping) or set(value) != P9_CURRENT_KEYS:
        _fail("active baseline identity schema is invalid")
    if (
        type(value.get("schema")) is not int or value["schema"] != 1
        or value.get("source_sha") != P9_SOURCE_SHA
        or value.get("release_slug") != P9_RELEASE_SLUG
        or value.get("release_json_sha256") != P9_RELEASE_JSON_SHA256
        or type(value.get("pending_operation")) is not bool
        or value["pending_operation"] is not False
        or any(type(value.get(key)) is not int or value[key] < 0 for key in ("current_link_dev", "release_dev"))
        or any(type(value.get(key)) is not int or value[key] <= 0 for key in ("current_link_ino", "release_ino"))
    ):
        _fail("active baseline does not match the exact P9 C19 host identity")
    return dict(value)


def classify_predecessor_identity(value: Mapping[str, Any]) -> str:
    """Classify only the exact P1/P9 tuples; reject partial matches.

    The attempt number is checked only after source, slug and run identity
    identify one of the fixed predecessors.  It must never make an ordinary
    first-attempt release look like P1.
    """

    if not isinstance(value, Mapping) or set(value) != P9_CURRENT_KEYS:
        _fail("active baseline identity schema is invalid")
    slug = value.get("release_slug")
    match = re.fullmatch(r"gha-([1-9][0-9]{0,31})-([1-9][0-9]{0,31})-([0-9a-f]{12})", str(slug))
    if match is None:
        _fail("active baseline release origin is malformed")
    if match.group(3) != value.get("source_sha", "")[:12]:
        _fail("active baseline release origin is malformed")
    candidates = (
        ("p1", P1_SOURCE_SHA, P1_RELEASE_SLUG, P1_RUN_ID, P1_RUN_ATTEMPT, P1_RELEASE_JSON_SHA256),
        ("p9", P9_SOURCE_SHA, P9_RELEASE_SLUG, P9_RUN_ID, P9_RUN_ATTEMPT, P9_RELEASE_JSON_SHA256),
    )
    for label, source, expected_slug, run_id, attempt, release_digest in candidates:
        core = (
            value.get("source_sha") == source,
            value.get("release_slug") == expected_slug,
            match.group(1) == run_id,
        )
        if any(core):
            if not all(core) or match.group(2) != attempt or value.get("release_json_sha256") != release_digest:
                _fail(f"active baseline partially matches the fixed {label.upper()} predecessor")
            return label
    return "ordinary"


def build_predecessor_proof(active_identity: Mapping[str, Any]) -> dict[str, Any]:
    """Bind fixed C17 P9 evidence to a fresh, exact C19 active identity."""

    live = validate_live_identity(active_identity)
    proof = {
        "schema": 1,
        "kind": "fixed-p9-baseline-predecessor",
        "historical_status": "opened_release_verified",
        "source_sha": P9_SOURCE_SHA,
        "release_slug": P9_RELEASE_SLUG,
        "release_json_sha256": P9_RELEASE_JSON_SHA256,
        "archive_sha256": P9_ARCHIVE_SHA256,
        "candidate_receipt_sha256": P9_CANDIDATE_RECEIPT_SHA256,
        "candidate_unit_config_sha256": P9_CANDIDATE_UNIT_CONFIG_SHA256,
        "baseline_source_sha": P9_BASELINE_SOURCE_SHA,
        "baseline_release_slug": P9_BASELINE_RELEASE_SLUG,
        "baseline_release_json_sha256": P9_BASELINE_RELEASE_JSON_SHA256,
        "baseline_archive_sha256": P9_BASELINE_ARCHIVE_SHA256,
        "baseline_outer_artifact_id": P9_BASELINE_OUTER_ARTIFACT_ID,
        "baseline_outer_artifact_digest": P9_BASELINE_OUTER_ARTIFACT_DIGEST,
        "baseline_receipt_sha256": P9_BASELINE_RECEIPT_SHA256,
        "baseline_compatibility_receipt_sha256": P9_COMPATIBILITY_RECEIPT_SHA256,
        "opened_receipt_sha256": P9_OPENED_RECEIPT_SHA256,
        "host_proof_sha256": P9_HOST_PROOF_SHA256,
        "run_id": P9_RUN_ID,
        "run_attempt": P9_RUN_ATTEMPT,
        "historical_host_tools_sha": C17_HOST_TOOLS_SHA,
        "historical_host_tools_bundle_artifact_id": C17_HOST_TOOLS_BUNDLE_ARTIFACT_ID,
        "historical_host_tools_bundle_artifact_digest": C17_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST,
        "historical_host_tools_manifest_sha256": C17_HOST_TOOLS_MANIFEST_SHA256,
        "historical_host_tools_capabilities_sha256": C17_HOST_TOOLS_CAPABILITIES_SHA256,
        "historical_host_tools_handoff_artifact_id": C17_HOST_TOOLS_HANDOFF_ARTIFACT_ID,
        "historical_host_tools_handoff_artifact_digest": C17_HOST_TOOLS_HANDOFF_ARTIFACT_DIGEST,
        "historical_transaction_pending": False,
        "historical_systemd_runtime_policy_validated": True,
        "historical_http_health_validated": True,
        "historical_write_performed": False,
        "historical_workflow_conclusion_attested": False,
        "current_active_identity": live,
    }
    return proof


def validate_predecessor_proof(raw: str, active_identity: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw or len(raw) > 16_384:
        _fail("P9 host predecessor proof is missing or oversized")
    try:
        proof = json.loads(raw, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        _fail("P9 host predecessor proof is malformed")
    expected = build_predecessor_proof(active_identity)
    if not isinstance(proof, dict) or proof != expected or raw != canonical_json(proof):
        _fail("P9 host predecessor proof does not match the closed C17/C19 evidence")
    return proof


def _optional_run_binding(value: Mapping[str, Any], run_id: int) -> bool:
    linked = value.get("workflow_run")
    if not isinstance(linked, Mapping):
        return False
    return (
        linked.get("id") == run_id
        and linked.get("head_sha") == P9_SOURCE_SHA
        and linked.get("head_branch") == "dev"
        and (linked.get("run_attempt") is None or linked.get("run_attempt") == int(P9_RUN_ATTEMPT))
    )


def validate_github_producer(
    run: Mapping[str, Any],
    workflow: Mapping[str, Any],
    jobs_payload: Mapping[str, Any],
    artifacts_payload: Mapping[str, Any],
) -> None:
    """Require the exact P9 failed attempt, successful evidence producers, and artifacts."""

    if (
        not isinstance(run, Mapping)
        or run.get("id") != int(P9_RUN_ID)
        or run.get("run_attempt") != int(P9_RUN_ATTEMPT)
        or run.get("head_sha") != P9_SOURCE_SHA
        or run.get("head_branch") != "dev"
        or run.get("event") != "workflow_dispatch"
        or run.get("status") != "completed"
        or run.get("conclusion") != "failure"
        or not isinstance(workflow, Mapping)
        or run.get("workflow_id") != workflow.get("id")
        or workflow.get("path") != ".github/workflows/platform-production-deploy.yml"
    ):
        _fail("P9 deployment producer identity or failed conclusion changed")

    rows = jobs_payload.get("jobs") if isinstance(jobs_payload, Mapping) else None
    if (
        not isinstance(rows, list)
        or type(jobs_payload.get("total_count")) is not int
        or jobs_payload["total_count"] != len(rows)
        or len(rows) > 100
    ):
        _fail("P9 exact-attempt job listing is malformed")
    by_id: dict[int, Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or type(row.get("id")) is not int or row["id"] in by_id:
            _fail("P9 exact-attempt job listing contains an invalid or duplicate job")
        if (
            row.get("status") != "completed"
            or row.get("conclusion") not in {"success", "skipped", "failure"}
            or (row.get("conclusion") == "failure" and row.get("id") != P9_FAILED_DEPLOY_JOB_ID)
            or (row.get("conclusion") == "failure" and row.get("name") != P9_FAILED_DEPLOY_JOB_NAME)
            or (row.get("run_attempt") is not None and row.get("run_attempt") != int(P9_RUN_ATTEMPT))
            or (row.get("head_sha") is not None and row.get("head_sha") != P9_SOURCE_SHA)
            or (row.get("head_branch") is not None and row.get("head_branch") != "dev")
        ):
            _fail("P9 attempt contains an additional failed or incomplete job")
        by_id[row["id"]] = row
    for job_id, job_name in P9_SUCCESSFUL_JOBS.items():
        job = by_id.get(job_id)
        if (
            not isinstance(job, Mapping)
            or job.get("name") != job_name
            or job.get("run_id") != int(P9_RUN_ID)
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
            or (job.get("run_attempt") is not None and job.get("run_attempt") != int(P9_RUN_ATTEMPT))
            or (job.get("head_sha") is not None and job.get("head_sha") != P9_SOURCE_SHA)
            or (job.get("head_branch") is not None and job.get("head_branch") != "dev")
        ):
            _fail("P9 acceptance or provenance producer job is not the exact successful job")
    deploy_job = by_id.get(P9_FAILED_DEPLOY_JOB_ID)
    if (
        not isinstance(deploy_job, Mapping)
        or deploy_job.get("name") != P9_FAILED_DEPLOY_JOB_NAME
        or deploy_job.get("run_id") != int(P9_RUN_ID)
        or deploy_job.get("status") != "completed"
        or deploy_job.get("conclusion") != "failure"
        or (deploy_job.get("run_attempt") is not None and deploy_job.get("run_attempt") != int(P9_RUN_ATTEMPT))
        or (deploy_job.get("head_sha") is not None and deploy_job.get("head_sha") != P9_SOURCE_SHA)
        or (deploy_job.get("head_branch") is not None and deploy_job.get("head_branch") != "dev")
    ):
        _fail("P9 failed Deploy production job is not the exact source-bound producer")
    steps = deploy_job.get("steps")
    failed_steps = [
        step for step in steps
        if isinstance(step, Mapping) and step.get("status") == "completed" and step.get("conclusion") == "failure"
    ] if isinstance(steps, list) else []
    if len(failed_steps) != 1 or failed_steps[0].get("name") != P9_FAILED_DEPLOY_STEP:
        _fail("P9 failure was not isolated to the expected production dispatch step")

    artifact_rows = artifacts_payload.get("artifacts") if isinstance(artifacts_payload, Mapping) else None
    total = artifacts_payload.get("total_count") if isinstance(artifacts_payload, Mapping) else None
    if not isinstance(artifact_rows, list) or type(total) is not int or total != len(artifact_rows) or len(artifact_rows) > 100:
        _fail("P9 artifact listing is malformed")
    names: dict[str, Mapping[str, Any]] = {}
    ids: dict[int, Mapping[str, Any]] = {}
    for row in artifact_rows:
        if (
            not isinstance(row, Mapping)
            or not isinstance(row.get("name"), str)
            or type(row.get("id")) is not int
            or row["name"] in names
            or row["id"] in ids
        ):
            _fail("P9 artifact listing contains an invalid or duplicate artifact")
        names[row["name"]] = row
        ids[row["id"]] = row
    for name, expected in P9_ARTIFACTS.items():
        row = names.get(name)
        if (
            not isinstance(row, Mapping)
            or row.get("id") != expected["id"]
            or row.get("digest") != expected["digest"]
            or row.get("size_in_bytes") != expected["size"]
            or row.get("expired") is not False
            or not _optional_run_binding(row, int(P9_RUN_ID))
        ):
            _fail(f"P9 artifact identity is missing or changed: {name}")


def _zip_members(path: Path, expected: set[str]) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(path, allowZip64=False) as archive:
            infos = archive.infolist()
            names = [item.filename for item in infos]
            if len(names) != len(expected) or set(names) != expected or len(set(names)) != len(names):
                _fail("P9 receipt artifact member set is not closed")
            output: dict[str, bytes] = {}
            for item in infos:
                kind = (item.external_attr >> 16) & 0o170000
                if (
                    item.is_dir()
                    or kind not in (0, stat.S_IFREG)
                    or item.flag_bits & 0x1
                    or item.file_size > 65_536
                ):
                    _fail("P9 receipt artifact contains an unsafe member")
                output[item.filename] = archive.read(item)
            return output
    except (OSError, zipfile.BadZipFile, RuntimeError):
        _fail("P9 receipt artifact archive is malformed")


def validate_receipt_artifact_archives(candidate_zip: Path, baseline_zip: Path) -> None:
    """Verify historical receipt bytes against the exact C17-attested digests."""

    from tools.platform_workflow_input_guard import (
        validate_baseline_compatibility_receipt,
        validate_candidate_gate_envelope,
    )

    candidate_zip = Path(candidate_zip)
    baseline_zip = Path(baseline_zip)
    verify_artifact_zip_digest(candidate_zip, "platform-candidate-acceptance-49858464650-1")
    verify_artifact_zip_digest(baseline_zip, "platform-baseline-candidate-acceptance-49858464650-1")
    candidate_outer_sha = hashlib.sha256(candidate_zip.read_bytes()).hexdigest()
    baseline_outer_sha = hashlib.sha256(baseline_zip.read_bytes()).hexdigest()
    if candidate_outer_sha != P9_ARTIFACTS["platform-candidate-acceptance-49858464650-1"]["digest"].removeprefix("sha256:"):
        _fail("P9 candidate receipt artifact digest differs from its authenticated API record")
    if baseline_outer_sha != P9_ARTIFACTS["platform-baseline-candidate-acceptance-49858464650-1"]["digest"].removeprefix("sha256:"):
        _fail("P9 baseline receipt artifact digest differs from its authenticated API record")
    candidate_members = _zip_members(candidate_zip, {"gate-receipt.json"})
    baseline_members = _zip_members(baseline_zip, {"gate-receipt.json", "compatibility-receipt.json"})
    candidate_raw = candidate_members["gate-receipt.json"]
    baseline_raw = baseline_members["gate-receipt.json"]
    compatibility_raw = baseline_members["compatibility-receipt.json"]
    if (
        hashlib.sha256(candidate_raw).hexdigest() != P9_CANDIDATE_RECEIPT_SHA256
        or hashlib.sha256(baseline_raw).hexdigest() != P9_BASELINE_RECEIPT_SHA256
        or hashlib.sha256(compatibility_raw).hexdigest() != P9_COMPATIBILITY_RECEIPT_SHA256
    ):
        _fail("P9 receipt member digest differs from the C17 read-only attestation")
    try:
        candidate = json.loads(candidate_raw.decode("ascii"), object_pairs_hook=_unique_object)
        baseline = json.loads(baseline_raw.decode("ascii"), object_pairs_hook=_unique_object)
        compatibility = json.loads(compatibility_raw.decode("ascii"), object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, ValueError):
        _fail("P9 receipt artifact JSON is malformed")
    if not isinstance(candidate, dict) or not isinstance(baseline, dict) or not isinstance(compatibility, dict):
        _fail("P9 receipt artifact JSON has the wrong shape")
    if candidate.get("security_provenance_digest") != baseline.get("security_provenance_digest") or candidate.get(
        "baseline_runtime_proof_digest"
    ) != baseline.get("baseline_runtime_proof_digest"):
        _fail("P9 candidate and baseline receipts disagree on exact source provenance")
    classifier_run_id = candidate.get("classifier_run_id")
    classifier_run_attempt = candidate.get("classifier_run_attempt")
    security_digest = candidate.get("security_provenance_digest") or "none"
    baseline_proof_digest = candidate.get("baseline_runtime_proof_digest") or "none"
    p9_origin = {
        "source_sha": P9_SOURCE_SHA,
        "release_slug": P9_RELEASE_SLUG,
        "release_json_sha256": P9_RELEASE_JSON_SHA256,
        "artifact_sha256": P9_ARCHIVE_SHA256,
        "outer_artifact_id": "17028336865",
        "outer_artifact_digest": P9_ARTIFACTS["platform-release-artifact-49858464650-1"]["digest"],
        "run_id": P9_RUN_ID,
        "run_attempt": P9_RUN_ATTEMPT,
    }
    p1_origin = {
        "source_sha": P9_BASELINE_SOURCE_SHA,
        "release_slug": P9_BASELINE_RELEASE_SLUG,
        "release_json_sha256": P9_BASELINE_RELEASE_JSON_SHA256,
        "artifact_sha256": P9_BASELINE_ARCHIVE_SHA256,
        "outer_artifact_id": P9_BASELINE_OUTER_ARTIFACT_ID,
        "outer_artifact_digest": P9_BASELINE_OUTER_ARTIFACT_DIGEST,
        "run_id": "49409072065",
        "run_attempt": "1",
    }
    candidate_envelope = {
        "schema_version": 1,
        "receipt": candidate,
        "receipt_sha256": P9_CANDIDATE_RECEIPT_SHA256,
        "receipt_artifact_id": "17030025837",
        "receipt_artifact_digest": P9_ARTIFACTS["platform-candidate-acceptance-49858464650-1"]["digest"],
        "workflow_run_id": P9_RUN_ID,
        "workflow_run_attempt": P9_RUN_ATTEMPT,
        "archive_origin": p9_origin,
    }
    baseline_envelope = {
        "schema_version": 1,
        "receipt": baseline,
        "receipt_sha256": P9_BASELINE_RECEIPT_SHA256,
        "receipt_artifact_id": "17028747946",
        "receipt_artifact_digest": P9_ARTIFACTS["platform-baseline-candidate-acceptance-49858464650-1"]["digest"],
        "workflow_run_id": P9_RUN_ID,
        "workflow_run_attempt": P9_RUN_ATTEMPT,
        "archive_origin": p1_origin,
    }
    try:
        validate_candidate_gate_envelope(
            candidate_envelope,
            expected_source_sha=P9_SOURCE_SHA,
            expected_release_slug=P9_RELEASE_SLUG,
            classifier_run_id=classifier_run_id,
            classifier_run_attempt=classifier_run_attempt,
            workflow_run_id=P9_RUN_ID,
            workflow_run_attempt=P9_RUN_ATTEMPT,
            security_provenance_digest=security_digest,
            baseline_runtime_proof_digest=baseline_proof_digest,
        )
        validate_candidate_gate_envelope(
            baseline_envelope,
            expected_source_sha=P9_BASELINE_SOURCE_SHA,
            expected_release_slug=P9_BASELINE_RELEASE_SLUG,
            classifier_run_id=classifier_run_id,
            classifier_run_attempt=classifier_run_attempt,
            workflow_run_id=P9_RUN_ID,
            workflow_run_attempt=P9_RUN_ATTEMPT,
            security_provenance_digest=security_digest,
            baseline_runtime_proof_digest=baseline_proof_digest,
        )
        validate_baseline_compatibility_receipt(
            compatibility,
            P9_COMPATIBILITY_RECEIPT_SHA256,
            baseline_archive=p1_origin,
            candidate_archive=p9_origin,
        )
    except (TypeError, ValueError, KeyError) as exc:
        _fail(f"P9 receipt envelope failed closed validation: {exc}")


def validate_preflight_input_archive(path: Path) -> None:
    """Prove the old `production-deploy-input` artifact is only the P9 preflight bootstrap."""

    from tools.platform_workflow_input_guard import validate_deployment_payload

    verify_artifact_zip_digest(Path(path), "platform-production-deploy-input-49858464650-1")
    members = _zip_members(Path(path), {"platform-production-deploy-input.json"})
    try:
        value = json.loads(members["platform-production-deploy-input.json"].decode("ascii"), object_pairs_hook=_unique_object)
        validated = validate_deployment_payload(value)
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError):
        _fail("P9 dispatch bootstrap artifact is malformed")
    if (
        validated.get("schema") != "1"
        or validated.get("mode") != "preflight"
        or validated.get("target_sha") != P9_SOURCE_SHA
        or validated.get("release_slug") != P9_RELEASE_SLUG
    ):
        _fail("P9 deploy-input artifact is not the original preflight-only bootstrap")


def verify_artifact_zip_digest(path: Path, artifact_name: str) -> None:
    expected = P9_ARTIFACTS.get(artifact_name)
    if expected is None:
        _fail("P9 artifact name is not allowlisted")
    try:
        candidate = Path(path)
        info = candidate.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size != expected["size"]:
            _fail("P9 artifact archive size or file identity is invalid")
        actual = hashlib.sha256(candidate.read_bytes()).hexdigest()
    except OSError:
        _fail("P9 artifact archive is unavailable")
    if actual != expected["digest"].removeprefix("sha256:"):
        _fail("P9 artifact archive differs from its fixed producer digest")


def validate_host_tools_handoff_archive(path: Path) -> None:
    from tools.platform_workflow_input_guard import validate_host_tools_payload

    verify_artifact_zip_digest(path, "platform-host-tools-handoff-49858464650-1")
    members = _zip_members(Path(path), {"platform-host-tools-handoff.json"})
    try:
        handoff = json.loads(members["platform-host-tools-handoff.json"].decode("ascii"), object_pairs_hook=_unique_object)
        value = validate_host_tools_payload(handoff)
    except (UnicodeError, json.JSONDecodeError, ValueError, TypeError):
        _fail("P9 C17 host-tools handoff is malformed")
    if (
        value.get("target_sha") != P9_SOURCE_SHA
        or value.get("host_tools_sha") != C17_HOST_TOOLS_SHA
        or value.get("artifact_id") != C17_HOST_TOOLS_BUNDLE_ARTIFACT_ID
        or value.get("artifact_name") != "platform-host-tools-bundle-49858464650-1"
        or value.get("artifact_digest") != C17_HOST_TOOLS_BUNDLE_ARTIFACT_DIGEST.removeprefix("sha256:")
        or value.get("manifest_sha256") != C17_HOST_TOOLS_MANIFEST_SHA256
        or value.get("capabilities_sha256") != C17_HOST_TOOLS_CAPABILITIES_SHA256
        or value.get("producer_workflow_path") != ".github/workflows/platform-production-deploy.yml"
        or value.get("source_ref") != "refs/heads/dev"
        or value.get("source_digest") != P9_SOURCE_SHA
        or value.get("producer_run_id") != P9_RUN_ID
        or value.get("producer_run_attempt") != P9_RUN_ATTEMPT
        or value.get("producer_job_id") != "153636619614"
    ):
        _fail("P9 C17 handoff does not bind the historical host-tools generation")
