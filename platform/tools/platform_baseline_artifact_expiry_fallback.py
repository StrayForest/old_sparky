#!/usr/bin/env python3
"""Verify the one pinned GH acceptance chain used after original E expiry."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile
import zipfile

REPO = "StrayForest/old_sparky"
REPO_ID = 1341308177
WORKFLOW = ".github/workflows/platform-production-deploy.yml"
WORKFLOW_ID = 339062690
PRIOR_RUN = "49182526112"
PRIOR_ATTEMPT = "1"
PRIOR_SHA = "80faa7b07a3ee2dce2fec6ea6185b57d2eb0e491"
E_RUN = "46333083805"
E_ATTEMPT = "1"
E_SHA = "e587696c3e320ae32484d5b3ba826b94745af5ec"
E_SLUG = "gha-46333083805-1-e587696c3e32"
E_ARTIFACT = "15339066072"
E_OUTER = "sha256:1697e2cb258359a1b500a819a4f97382f15dc40bd3ddf09c07a5aee8b1d13388"
E_INNER = "8f79ea09cd5fdda5cae0f812fa7ded6a5ede7d03893037dc1b6112a63e0610c2"
E_RELEASE_JSON = "631afaec8fbd33a0908597dab1f6b345f325c89fe54b0fac589f3ca40dfb72b5"
E_EXPIRES_AT = "2026-12-14T01:10:52Z"
CLASSIFIER_RUN = "49180997101"
SECURITY_DIGEST = "3fe02782af40a084918bf2db7eeb1074459858f8a4bd9a60eb317906b355fdd8"
INPUT_ID = 16705003191
INPUT_DIGEST = "sha256:3b1e9ba2615306ee88be4dc5d222257c990bc1cc03d71c68a97c2bdc24c006f0"
INPUT_SIZE = 148234522
BASELINE_RECEIPT_ID = 16705521147
BASELINE_RECEIPT_DIGEST = "sha256:0c09d5bf1b088be224fcd9f9dde6776ee2d5d0d378b40777ed49e7d8222618a1"
BASELINE_RECEIPT_SIZE = 1846
TARGET_RECEIPT_ID = 16704658881
TARGET_RECEIPT_DIGEST = "sha256:0841b9e23cc6fa74909c6620addc9a6fdcbbdec7b3d3f121c7ca616a16b29c70"
TARGET_RECEIPT_SIZE = 1019
TARGET_ARTIFACT_ID = "16704673484"
TARGET_ARTIFACT_DIGEST = "sha256:0e57a7a59af4370104db2578e9741feee9c6a048d1a558ed1bfb66a9dfa19681"
HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class FallbackError(ValueError):
    pass


def _fail(code: str) -> None:
    raise FallbackError(code)


def _gh(args: list[str], *, output: Path | None = None) -> bytes:
    cmd = ["gh", *args]
    try:
        if output is None:
            result = subprocess.run(cmd, check=False, capture_output=True, timeout=45)
            if result.returncode != 0:
                _fail("github_api_request_failed")
            return result.stdout
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(output, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                result = subprocess.run(cmd, check=False, stdout=stream, stderr=subprocess.DEVNULL, timeout=180)
                if result.returncode != 0:
                    _fail("github_artifact_download_failed")
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return b""
    except subprocess.TimeoutExpired:
        _fail("github_api_timeout")
    except OSError:
        _fail("github_api_unavailable")


def _json_api(path: str) -> dict:
    try:
        value = json.loads(_gh(["api", path]))
    except (ValueError, UnicodeError):
        _fail("github_api_json_invalid")
    if not isinstance(value, dict):
        _fail("github_api_shape_invalid")
    return value


def _api_status(path: str) -> tuple[int, dict | None]:
    """Return only HTTP status and parsed body; never print response headers/body."""
    try:
        result = subprocess.run(["gh", "api", "--include", path], check=False,
                                capture_output=True, timeout=45)
    except subprocess.TimeoutExpired:
        _fail("github_api_timeout")
    except OSError:
        _fail("github_api_unavailable")
    lines = result.stdout.split(b"\r\n\r\n", 1)
    if len(lines) != 2:
        _fail("github_api_status_unavailable")
    header_lines = lines[0].splitlines()
    match = re.fullmatch(rb"HTTP/[0-9.]+ ([0-9]{3}) [^\r\n]*", header_lines[0] if header_lines else b"")
    if match is None:
        _fail("github_api_status_invalid")
    status = int(match.group(1))
    if status != 200:
        return status, None
    if result.returncode != 0:
        _fail("github_api_request_failed")
    try:
        value = json.loads(lines[1])
    except (ValueError, UnicodeError):
        _fail("github_api_json_invalid")
    if not isinstance(value, dict):
        _fail("github_api_shape_invalid")
    return status, value


def _after_pinned_expiry() -> bool:
    try:
        cutoff = datetime.strptime(E_EXPIRES_AT, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        _fail("pinned_E_expiry_invalid")
    return datetime.now(timezone.utc) >= cutoff


def _pre_expiry_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        cutoff = datetime.strptime(E_EXPIRES_AT, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.astimezone(timezone.utc) < cutoff


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _artifact_meta(artifact_id: int, name: str, digest: str, size: int) -> dict:
    value = _json_api(f"repos/{REPO}/actions/artifacts/{artifact_id}")
    linked = value.get("workflow_run")
    if (value.get("id") != artifact_id or value.get("name") != name
            or value.get("digest") != digest or value.get("size_in_bytes") != size
            or value.get("expired") is not False or not _pre_expiry_timestamp(value.get("created_at"))
            or not isinstance(linked, dict)
            or linked.get("id") != int(PRIOR_RUN) or linked.get("head_sha") != PRIOR_SHA
            or linked.get("repository_id") != REPO_ID or linked.get("head_repository_id") != REPO_ID
            or linked.get("head_branch") != "dev"
            or (linked.get("run_attempt") is not None and linked["run_attempt"] != int(PRIOR_ATTEMPT))):
        _fail("pinned_prior_artifact_identity_invalid")
    return value


def _closed_zip(path: Path, expected: set[str], limit: int) -> dict[str, bytes]:
    try:
        with zipfile.ZipFile(path, allowZip64=False) as archive:
            infos = archive.infolist()
            if len(infos) != len(expected) or {i.filename for i in infos} != expected:
                _fail("pinned_prior_artifact_members_invalid")
            output = {}
            for item in infos:
                kind = (item.external_attr >> 16) & 0o170000
                if (item.is_dir() or kind not in (0, stat.S_IFREG) or item.flag_bits & 1
                        or item.file_size < 0 or item.file_size > limit):
                    _fail("pinned_prior_artifact_member_unsafe")
                output[item.filename] = archive.read(item)
            return output
    except (OSError, zipfile.BadZipFile, RuntimeError):
        _fail("pinned_prior_artifact_zip_invalid")


def _strict_json(raw: bytes, *, require_canonical: bool = True) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                _fail("pinned_prior_receipt_duplicate_key")
            result[key] = value
        return result
    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=pairs)
    except (UnicodeError, ValueError):
        _fail("pinned_prior_receipt_json_invalid")
    if not isinstance(value, dict):
        _fail("pinned_prior_receipt_shape_invalid")
    if require_canonical and (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii") != raw:
        _fail("pinned_prior_receipt_encoding_invalid")
    return value


def _run_chain(root: Path) -> tuple[dict, dict, dict]:
    run = _json_api(f"repos/{REPO}/actions/runs/{PRIOR_RUN}/attempts/{PRIOR_ATTEMPT}")
    workflow = _json_api(f"repos/{REPO}/actions/workflows/platform-production-deploy.yml")
    if (run.get("id") != int(PRIOR_RUN) or run.get("run_attempt") != int(PRIOR_ATTEMPT)
            or not isinstance(run.get("repository"), dict) or run["repository"].get("id") != REPO_ID
            or not isinstance(run.get("head_repository"), dict) or run["head_repository"].get("id") != REPO_ID
            or run.get("name") != "Platform production deploy" or run.get("path") != WORKFLOW
            or run.get("workflow_id") != WORKFLOW_ID or workflow.get("id") != WORKFLOW_ID
            or workflow.get("path") != WORKFLOW or run.get("event") != "workflow_dispatch"
            or run.get("head_branch") != "dev" or run.get("head_sha") != PRIOR_SHA
            or not _pre_expiry_timestamp(run.get("created_at"))
            or not _pre_expiry_timestamp(run.get("run_started_at"))
            or run.get("status") != "completed" or run.get("conclusion") != "failure"):
        _fail("pinned_prior_run_identity_invalid")
    jobs = _json_api(f"repos/{REPO}/actions/runs/{PRIOR_RUN}/attempts/{PRIOR_ATTEMPT}/jobs?per_page=100")
    rows = jobs.get("jobs")
    if not isinstance(rows, list) or jobs.get("total_count") != len(rows):
        _fail("pinned_prior_jobs_incomplete")
    if any(not isinstance(row, dict) for row in rows) or any(
            row.get("status") != "completed" or row.get("conclusion") not in {"success", "skipped", "failure"}
            for row in rows):
        _fail("pinned_prior_jobs_nonterminal")
    required = {
        "Validate deployment dispatch", "Build deterministic host-tools bundle in CI",
        "Validate exact classifier artifact before build", "Build deploy-only immutable release artifact in CI",
        "Verify immutable production host capabilities", "Validate exact security provenance",
        "Exact target artifact acceptance", "Exact baseline journeys and migration compatibility",
        "Candidate acceptance required gate",
    }
    matched = {}
    for row in rows:
        if isinstance(row, dict) and row.get("name") in required:
            if row["name"] in matched:
                _fail("pinned_prior_job_ambiguous")
            matched[row["name"]] = row
    if set(matched) != required or any(row.get("status") != "completed" or row.get("conclusion") != "success"
                                       or not _pre_expiry_timestamp(row.get("started_at"))
                                       or not _pre_expiry_timestamp(row.get("completed_at"))
                                       for row in matched.values()):
        _fail("pinned_prior_acceptance_jobs_failed")
    failures = [row for row in rows if isinstance(row, dict) and row.get("conclusion") == "failure"]
    deploy_failure = [row for row in failures if row.get("name") == "Deploy production"]
    if len(failures) != 1 or len(deploy_failure) != 1:
        _fail("pinned_prior_failure_boundary_invalid")
    try:
        deploy_started = datetime.fromisoformat(deploy_failure[0]["started_at"].replace("Z", "+00:00"))
        acceptance_finished = datetime.fromisoformat(matched["Candidate acceptance required gate"]["completed_at"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        _fail("pinned_prior_failure_timing_invalid")
    if deploy_started <= acceptance_finished:
        _fail("pinned_prior_failure_precedes_acceptance")
    listing = _json_api(f"repos/{REPO}/actions/runs/{PRIOR_RUN}/artifacts?per_page=100")
    artifacts = listing.get("artifacts")
    if not isinstance(artifacts, list) or listing.get("total_count") != len(artifacts):
        _fail("pinned_prior_artifact_list_incomplete")
    by_name = {row.get("name"): row for row in artifacts if isinstance(row, dict)}
    expected = {
        f"platform-candidate-acceptance-inputs-{PRIOR_RUN}-{PRIOR_ATTEMPT}": (INPUT_ID, INPUT_DIGEST, INPUT_SIZE),
        f"platform-baseline-candidate-acceptance-{PRIOR_RUN}-{PRIOR_ATTEMPT}": (BASELINE_RECEIPT_ID, BASELINE_RECEIPT_DIGEST, BASELINE_RECEIPT_SIZE),
        f"platform-candidate-acceptance-{PRIOR_RUN}-{PRIOR_ATTEMPT}": (TARGET_RECEIPT_ID, TARGET_RECEIPT_DIGEST, TARGET_RECEIPT_SIZE),
    }
    if len(by_name) != len(artifacts):
        _fail("pinned_prior_artifact_name_duplicate")
    for name, (artifact_id, digest, size) in expected.items():
        rows = [row for row in artifacts if isinstance(row, dict) and row.get("name") == name]
        if (len(rows) != 1 or rows[0].get("id") != artifact_id or rows[0].get("digest") != digest
                or rows[0].get("size_in_bytes") != size or rows[0].get("expired") is not False
                or not _pre_expiry_timestamp(rows[0].get("created_at"))):
            _fail("pinned_prior_artifact_list_binding_invalid")
        _artifact_meta(artifact_id, name, digest, size)
    return run, matched, by_name


def _validate_original_E_producer() -> None:
    run = _json_api(f"repos/{REPO}/actions/runs/{E_RUN}/attempts/{E_ATTEMPT}")
    workflow = _json_api(f"repos/{REPO}/actions/workflows/platform-production-deploy.yml")
    if (run.get("id") != int(E_RUN) or run.get("run_attempt") != int(E_ATTEMPT)
            or not isinstance(run.get("repository"), dict) or run["repository"].get("id") != REPO_ID
            or not isinstance(run.get("head_repository"), dict) or run["head_repository"].get("id") != REPO_ID
            or run.get("path") != WORKFLOW or run.get("workflow_id") != WORKFLOW_ID
            or workflow.get("id") != WORKFLOW_ID or workflow.get("path") != WORKFLOW
            or run.get("name") != "Platform production deploy" or run.get("head_branch") != "dev"
            or run.get("head_sha") != E_SHA or run.get("event") != "workflow_dispatch"
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or not _pre_expiry_timestamp(run.get("created_at"))
            or not _pre_expiry_timestamp(run.get("run_started_at"))):
        _fail("original_E_producer_run_invalid")
    jobs = _json_api(f"repos/{REPO}/actions/runs/{E_RUN}/attempts/{E_ATTEMPT}/jobs?per_page=100")
    rows = jobs.get("jobs")
    required = {"Build deploy-only immutable release artifact in CI", "Validate exact security provenance", "Deploy production"}
    found = {}
    if not isinstance(rows, list) or jobs.get("total_count") != len(rows):
        _fail("original_E_producer_jobs_incomplete")
    for row in rows:
        if isinstance(row, dict) and row.get("name") in required:
            if row["name"] in found:
                _fail("original_E_producer_job_ambiguous")
            found[row["name"]] = row
    if set(found) != required or any(row.get("status") != "completed" or row.get("conclusion") != "success"
                                     or not _pre_expiry_timestamp(row.get("started_at"))
                                     or not _pre_expiry_timestamp(row.get("completed_at"))
                                     for row in found.values()):
        _fail("original_E_producer_jobs_failed")
    listing = _json_api(f"repos/{REPO}/actions/runs/{E_RUN}/artifacts?per_page=100")
    artifacts = listing.get("artifacts")
    if not isinstance(artifacts, list) or listing.get("total_count") != len(artifacts):
        _fail("original_E_artifact_list_incomplete")
    matches = [row for row in artifacts if isinstance(row, dict) and row.get("name") == f"platform-release-artifact-{E_RUN}-{E_ATTEMPT}"]
    if len(matches) > 1:
        _fail("original_E_artifact_list_ambiguous")
    if matches:
        item = matches[0]
        linked = item.get("workflow_run")
        if (item.get("id") != int(E_ARTIFACT) or item.get("digest") != E_OUTER
                or type(item.get("expired")) is not bool or not _pre_expiry_timestamp(item.get("created_at"))
                or not isinstance(linked, dict)
                or linked.get("id") != int(E_RUN) or linked.get("head_sha") != E_SHA
                or linked.get("repository_id") != REPO_ID or linked.get("head_repository_id") != REPO_ID
                or linked.get("head_branch") != "dev"
                or (linked.get("run_attempt") is not None and linked.get("run_attempt") != int(E_ATTEMPT))):
            _fail("original_E_artifact_list_binding_invalid")


def _download_prior(root: Path) -> tuple[dict[str, bytes], dict[str, bytes], dict[str, bytes]]:
    _run_chain(root)
    zips = []
    for artifact_id, digest, size in (
        (INPUT_ID, INPUT_DIGEST, INPUT_SIZE),
        (BASELINE_RECEIPT_ID, BASELINE_RECEIPT_DIGEST, BASELINE_RECEIPT_SIZE),
        (TARGET_RECEIPT_ID, TARGET_RECEIPT_DIGEST, TARGET_RECEIPT_SIZE),
    ):
        path = root / f"prior-{artifact_id}.zip"
        _gh(["api", f"repos/{REPO}/actions/artifacts/{artifact_id}/zip"], output=path)
        if path.stat().st_size != size or _sha(path) != digest.removeprefix("sha256:"):
            _fail("pinned_prior_artifact_bytes_invalid")
        zips.append(path)
    inputs = _closed_zip(zips[0], {f"{E_SLUG}.tar.gz", f"gha-{PRIOR_RUN}-{PRIOR_ATTEMPT}-{PRIOR_SHA[:12]}.tar.gz", "origins.json"}, 2_000_000_000)
    baseline = _closed_zip(zips[1], {"gate-receipt.json", "compatibility-receipt.json"}, 1_000_000)
    target = _closed_zip(zips[2], {"gate-receipt.json"}, 1_000_000)
    return inputs, baseline, target


def _verify_receipts(inputs: dict[str, bytes], baseline_zip: dict[str, bytes], target_zip: dict[str, bytes]) -> tuple[dict, dict]:
    origins = _strict_json(inputs["origins.json"])
    if set(origins) != {"schema_version", "baseline", "candidate"} or origins.get("schema_version") != 1:
        _fail("pinned_prior_origins_schema_invalid")
    baseline_expected = {
        "source_sha": E_SHA, "release_slug": E_SLUG, "artifact_sha256": E_INNER,
        "release_json_sha256": E_RELEASE_JSON, "outer_artifact_id": E_ARTIFACT,
        "outer_artifact_digest": E_OUTER, "run_id": E_RUN, "run_attempt": E_ATTEMPT,
    }
    candidate_expected = {
        "source_sha": PRIOR_SHA, "release_slug": f"gha-{PRIOR_RUN}-{PRIOR_ATTEMPT}-{PRIOR_SHA[:12]}",
        "artifact_sha256": "daf730efc16ca1cad21e30713d4bb83be0fdfb68ed1bdd3412e725f37d90c359",
        "release_json_sha256": "0b3a980691d781b6601516611244afe2891bb5090332fea613f4ff6f5c4d5637",
        "outer_artifact_id": TARGET_ARTIFACT_ID, "outer_artifact_digest": TARGET_ARTIFACT_DIGEST,
        "run_id": PRIOR_RUN, "run_attempt": PRIOR_ATTEMPT,
    }
    journeys = [f"candidate:{journey}@{project}" for project in ("desktop-chromium", "pixel-5-chromium", "iphone-13-webkit")
                for journey in ("artifact-identity", "anonymous-public-routes", "public-content-rendering")]
    journeys.append("candidate:user-workflow@desktop-chromium")
    fields = {"source_sha", "release_slug", "artifact_sha256", "release_json_sha256", "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt"}
    for role, expected in (("baseline", baseline_expected), ("candidate", candidate_expected)):
        row = origins.get(role)
        if not isinstance(row, dict) or set(row) != fields or row != expected:
            _fail("pinned_prior_origin_binding_invalid")
        filename = f"{row['release_slug']}.tar.gz"
        if hashlib.sha256(inputs.get(filename, b"")).hexdigest() != row["artifact_sha256"]:
            _fail("pinned_prior_inner_archive_digest_invalid")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from platform_candidate_acceptance_receipt import validate_receipt
        for raw, source, slug, archive_sha, outer_id, outer_digest, origin_run in (
            (baseline_zip["gate-receipt.json"], E_SHA, E_SLUG, E_INNER, E_ARTIFACT, E_OUTER, E_RUN),
            (target_zip["gate-receipt.json"], PRIOR_SHA, candidate_expected["release_slug"],
             candidate_expected["artifact_sha256"], TARGET_ARTIFACT_ID, TARGET_ARTIFACT_DIGEST, PRIOR_RUN),
        ):
            validate_receipt(raw, expected={
                "source_sha": source, "release_slug": slug, "archive_sha256": archive_sha,
                "outer_artifact_id": outer_id, "outer_artifact_digest": outer_digest,
                "archive_origin_run_id": origin_run, "archive_origin_run_attempt": "1",
                "workflow_run_id": PRIOR_RUN, "workflow_run_attempt": PRIOR_ATTEMPT,
                "classifier_run_id": CLASSIFIER_RUN, "classifier_run_attempt": "1",
                "security_provenance_digest": SECURITY_DIGEST, "baseline_proof_digest": "none",
                "candidate_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            })
    except Exception:
        _fail("pinned_prior_acceptance_receipt_invalid")
    compatibility = _strict_json(baseline_zip["compatibility-receipt.json"])
    alembic = compatibility.get("alembic")
    expected_compat_checks = {"authenticated_archive_metadata": "passed", "release_manifest_identity": "passed",
                              "single_alembic_head": "passed", "exact_revision_inventory": "passed"}
    if (set(compatibility) != {"schema_version", "kind", "status", "baseline", "candidate", "alembic", "checks"}
            or type(compatibility.get("schema_version")) is not int or compatibility.get("schema_version") != 1
            or compatibility.get("kind") != "platform-candidate-baseline-compatibility"
            or compatibility.get("status") != "passed" or compatibility.get("baseline") != baseline_expected
            or compatibility.get("candidate") != candidate_expected
            or not isinstance(alembic, dict)
            or set(alembic) != {"baseline_head", "candidate_head", "baseline_revisions_sha256", "candidate_revisions_sha256", "revision_count"}
            or not isinstance(alembic.get("baseline_head"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alembic["baseline_head"])
            or alembic.get("baseline_head") != alembic.get("candidate_head")
            or not HEX64.fullmatch(str(alembic.get("baseline_revisions_sha256", "")))
            or alembic.get("baseline_revisions_sha256") != alembic.get("candidate_revisions_sha256")
            or type(alembic.get("revision_count")) is not int or alembic["revision_count"] < 0
            or compatibility.get("checks") != expected_compat_checks):
        _fail("pinned_prior_compatibility_receipt_invalid")
    target = _strict_json(target_zip["gate-receipt.json"])
    if (target.get("kind") != "platform-candidate-acceptance" or target.get("status") != "passed"
            or target.get("source_sha") != PRIOR_SHA or target.get("release_slug") != candidate_expected["release_slug"]
            or target.get("artifact_sha256") != candidate_expected["artifact_sha256"]
            or target.get("outer_artifact_id") != TARGET_ARTIFACT_ID
            or target.get("outer_artifact_digest") != TARGET_ARTIFACT_DIGEST
            or target.get("workflow_run_id") != PRIOR_RUN or target.get("workflow_run_attempt") != PRIOR_ATTEMPT
            or target.get("journeys") != journeys
            or target.get("test_counts") != {"total": 10, "passed": 10, "failed": 0, "skipped": 0, "flaky": 0}
            or not isinstance(target.get("checks"), dict) or set(target["checks"].values()) != {"passed"}):
        _fail("pinned_prior_target_receipt_invalid")
    return origins, baseline_expected


def _validate_current_handoff_origins(origins: dict) -> None:
    fields = {"source_sha", "release_slug", "artifact_sha256", "release_json_sha256",
              "outer_artifact_id", "outer_artifact_digest", "run_id", "run_attempt"}
    if (set(origins) != {"schema_version", "baseline", "candidate"}
            or type(origins.get("schema_version")) is not int or origins["schema_version"] != 1):
        _fail("expired_E_handoff_identity_not_pinned")
    baseline_expected = {
        "source_sha": E_SHA, "release_slug": E_SLUG, "artifact_sha256": E_INNER,
        "release_json_sha256": E_RELEASE_JSON, "outer_artifact_id": E_ARTIFACT,
        "outer_artifact_digest": E_OUTER, "run_id": E_RUN, "run_attempt": E_ATTEMPT,
    }
    if origins.get("baseline") != baseline_expected:
        _fail("expired_E_handoff_identity_not_pinned")

    candidate = origins.get("candidate")
    if not isinstance(candidate, dict) or set(candidate) != fields:
        _fail("expired_E_handoff_candidate_invalid")
    if any(not isinstance(value, str) for value in candidate.values()):
        _fail("expired_E_handoff_candidate_invalid")
    source_sha = candidate["source_sha"]
    run_id = candidate["run_id"]
    run_attempt = candidate["run_attempt"]
    if (re.fullmatch(r"[0-9a-f]{40}", source_sha) is None
            or re.fullmatch(r"[1-9][0-9]{0,31}", run_id) is None
            or re.fullmatch(r"[1-9][0-9]{0,31}", run_attempt) is None
            or candidate["release_slug"] != f"gha-{run_id}-{run_attempt}-{source_sha[:12]}"
            or HEX64.fullmatch(candidate["artifact_sha256"]) is None
            or HEX64.fullmatch(candidate["release_json_sha256"]) is None
            or re.fullmatch(r"sha256:[0-9a-f]{64}", candidate["outer_artifact_digest"]) is None
            or re.fullmatch(r"[1-9][0-9]{0,31}", candidate["outer_artifact_id"]) is None):
        _fail("expired_E_handoff_candidate_invalid")


def verify_expired_fallback(*, root: Path, expected: dict, archive_path: Path | None = None) -> dict:
    """Use only the exact expired E identity and one authenticated GH chain."""
    if (expected != {"source_sha": E_SHA, "release_slug": E_SLUG, "release_json_sha256": E_RELEASE_JSON,
                     "artifact_id": E_ARTIFACT, "artifact_digest": E_OUTER, "run_id": E_RUN, "run_attempt": E_ATTEMPT}):
        _fail("expired_fallback_active_identity_not_pinned")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not stat.S_ISDIR(root.lstat().st_mode) or stat.S_IMODE(root.lstat().st_mode) != 0o700:
        _fail("expired_fallback_work_directory_unsafe")
    status, original = _api_status(f"repos/{REPO}/actions/artifacts/{E_ARTIFACT}")
    if not _after_pinned_expiry():
        _fail("original_E_expiry_time_not_reached")
    if status == 200 and original is not None:
        linked = original.get("workflow_run")
        if (original.get("id") != int(E_ARTIFACT) or original.get("name") != f"platform-release-artifact-{E_RUN}-{E_ATTEMPT}"
                or original.get("digest") != E_OUTER or original.get("expired") is not True
                or original.get("size_in_bytes") != 74032583 or not isinstance(linked, dict)
                or linked.get("id") != int(E_RUN) or linked.get("head_sha") != E_SHA
                or linked.get("repository_id") != REPO_ID or linked.get("head_repository_id") != REPO_ID
                or linked.get("head_branch") != "dev"
                or (linked.get("run_attempt") is not None and linked.get("run_attempt") != int(E_ATTEMPT))):
            _fail("original_E_expiry_metadata_invalid")
    elif status != 404:
        _fail("original_E_artifact_not_explicitly_expired_or_deleted")
    _validate_original_E_producer()
    inputs, baseline_zip, target_zip = _download_prior(root)
    origins, identity = _verify_receipts(inputs, baseline_zip, target_zip)
    archive_name = f"{E_SLUG}.tar.gz"
    archive_bytes = inputs[archive_name]
    archive_sha = hashlib.sha256(archive_bytes).hexdigest()
    if archive_sha != E_INNER:
        _fail("expired_E_archive_digest_invalid")
    try:
        with tarfile.open(fileobj=__import__("io").BytesIO(archive_bytes), mode="r:gz") as archive:
            member = archive.extractfile(f"{E_SLUG}/RELEASE.json")
            raw_manifest = member.read(65537) if member else b""
    except (KeyError, OSError, tarfile.TarError):
        _fail("expired_E_manifest_unreadable")
    if len(raw_manifest) > 65536 or hashlib.sha256(raw_manifest).hexdigest() != E_RELEASE_JSON:
        _fail("expired_E_manifest_digest_invalid")
    manifest = _strict_json(raw_manifest, require_canonical=False)
    if manifest.get("source_git_commit") != E_SHA or manifest.get("release_slug") != E_SLUG:
        _fail("expired_E_manifest_identity_invalid")
    if archive_path is not None:
        if not archive_path.is_file() or archive_path.is_symlink() or _sha(archive_path) != E_INNER:
            _fail("expired_E_handoff_archive_mismatch")
    else:
        target = root / archive_name
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(archive_bytes)
    return {"archive_sha256": E_INNER, "archive_path": str(archive_path or (root / archive_name)),
            "origins": origins, "baseline": identity}


def _main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--active-json")
    parser.add_argument("--origins-json")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    expected = {"source_sha": E_SHA, "release_slug": E_SLUG, "release_json_sha256": E_RELEASE_JSON,
                "artifact_id": E_ARTIFACT, "artifact_digest": E_OUTER, "run_id": E_RUN, "run_attempt": E_ATTEMPT}
    try:
        if args.active_json is not None:
            active = json.loads(args.active_json)
            active_fields = {"schema", "source_sha", "release_slug", "release_json_sha256", "current_link_dev",
                             "current_link_ino", "release_dev", "release_ino", "pending_operation"}
            if (not isinstance(active, dict) or set(active) != active_fields
                    or type(active.get("schema")) is not int or active.get("schema") != 1
                    or active.get("source_sha") != E_SHA
                    or active.get("release_slug") != E_SLUG
                    or active.get("release_json_sha256") != E_RELEASE_JSON
                    or active.get("pending_operation") is not False
                    or args.archive is not None or args.origins_json is not None):
                _fail("active_E_identity_not_pinned")
            if args.github_output is None:
                _fail("expired_fallback_invocation_invalid")
        else:
            if args.archive is None or args.origins_json is None or args.github_output is not None:
                _fail("expired_fallback_invocation_invalid")
            supplied = _strict_json((args.origins_json + "\n").encode("ascii"))
            _validate_current_handoff_origins(supplied)
        result = verify_expired_fallback(root=args.root, expected=expected, archive_path=args.archive)
        if args.origins_json:
            if supplied["baseline"] != result["origins"].get("baseline"):
                _fail("expired_E_handoff_origin_mismatch")
        if args.github_output:
            values = (("baseline_archive_path", result["archive_path"]), ("baseline_archive_sha256", E_INNER),
                      ("baseline_outer_artifact_id", E_ARTIFACT), ("baseline_outer_artifact_digest", E_OUTER),
                      ("baseline_run_id", E_RUN), ("baseline_run_attempt", E_ATTEMPT),
                      ("source_sha", E_SHA), ("release_slug", E_SLUG), ("release_json_sha256", E_RELEASE_JSON))
            with args.github_output.open("a", encoding="utf-8") as output:
                for key, value in values:
                    output.write(f"{key}={value}\n")
        print("EXPIRED_E_FALLBACK status=verified source=github_pinned_acceptance_chain")
        return 0
    except FallbackError as error:
        print(f"EXPIRED_E_FALLBACK status=blocked reason={error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
